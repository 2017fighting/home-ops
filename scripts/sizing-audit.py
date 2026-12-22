"""Report requests that have drifted from measured use — the **Right-size pass**, executable (#618).

WHY THIS EXISTS. The convention "`request = ceil(p99 × 1.15)`" lived only in scattered inline
comments until 2026-12-09, which meant every change to a request needed the same PromQL
re-derived by hand, and a request could drift arbitrarily far from the workload it describes
without anything noticing. That is how the cluster reached "1.96 cores over the **Survivable
budget**" with three days of nothing having grown: the numbers were never measurements. This
member makes the convention checkable in one command, and `CONTEXT.md` states it once.

TWO DIRECTIONS, TWO SEVERITIES. Over-requested (`request > 1.5 × p99 × 1.15`) is **info**: it is
what pushes the cluster's requests up and is worth knowing, but it costs nothing until a node
fills. Under-requested (`p99 × 1.15 > request`) is a **finding**: that pod is what the scheduler
sorts last and what the kubelet evicts first, and a request below p99 is a claim the workload
itself contradicts. Measured on this cluster, both directions exist simultaneously (lanraragi's
CPU asked 40× what it uses while grafana's memory asked 68 % of its p99), which is why neither
may be silently folded into the other.

A SHORT WINDOW IS SAID OUT LOUD, NOT AVERAGED IN. The rule wants 7 days; a workload younger than
that (agent-swarm on 2026-12-09: 28 h) still gets a report, flagged `window=<n>h`, because a
labelled estimate is useful and a silent one is a trap. The window is derived from the series'
own sample count, so it needs no extra read.

WHERE THE NUMBERS COME FROM. `container_cpu_usage_seconds_total` (via `rate[5m]`) and
`container_memory_working_set_bytes` — never `container_memory_usage_bytes`, which counts
reclaimable page cache and reads 1267Mi where the working set reads 752Mi. That choice is part of
the definition in `CONTEXT.md`; getting it wrong here would make the audit disagree with the
requests it is auditing.

READS GO THROUGH `scripts/lookups.py` (`lookups.prom`), the repo's one seam over the metrics store:
it owns the Service name, the port and the apiserver-proxy path, and the offline suite asserts the
store is named once and only there. Reaching the metrics store from a second place would recreate
the stale-port failure the wizard already paid for. It never gates — nothing consumes the exit
code, and over-requests are a clean run by design.
"""

from __future__ import annotations

from collections.abc import Mapping
import sys

from outcome import Outcome
from outcome import Refusal
from outcome import emit
from outcome import refuse_empty
from outcome import run_cli
from sources import SOURCES
from sources import Sources

PROGRAM = "sizing-audit"
WINDOW_SECONDS = 7 * 24 * 3600
# THE UNIT THAT WAS WRONG. A window is `samples × 5 min`, so it is HOURS once the minutes are
# divided by 60 — and both comparisons below used to divide the seven-day threshold by 60 too,
# which compares hours against minutes: every container looked short of the window, so the sample
# debt note and its `window=<n>h` tag fired for every workload, always. Found by the shared
# harness 2026-12-22, the first time a 7-day fixture was ever run through this member (#44).
WINDOW_HOURS = WINDOW_SECONDS / 3600
BURST = 1.15
OVER_RATIO = 1.5

# One query per series. `by (namespace,pod,container)` — the container is part of the key because a
# pod's request is the sum over containers and a per-pod average would hide the one that is wrong.
QUERIES = {
    "cpu_request": 'sum by (namespace,pod,container) (kube_pod_container_resource_requests{resource="cpu"})',
    "mem_request": 'sum by (namespace,pod,container) (kube_pod_container_resource_requests{resource="memory"})',
    "cpu_p99": (
        "quantile_over_time(0.99, (sum by (namespace,pod,container) "
        "(rate(container_cpu_usage_seconds_total{container!=\"POD\"}[5m])))[7d:5m])"
    ),
    "mem_p99": (
        "quantile_over_time(0.99, (sum by (namespace,pod,container) "
        "(container_memory_working_set_bytes{container!=\"\",container!=\"POD\"}))[7d:5m])"
    ),
    "cpu_samples": (
        "count_over_time((sum by (namespace,pod,container) "
        "(rate(container_cpu_usage_seconds_total{container!=\"POD\"}[5m])))[7d:5m])"
    ),
}


def series(result: list[Mapping[str, object]]) -> dict[tuple[str, str, str], float]:
    """`{(namespace, pod, container): value}`, refusing a series without the full key."""
    out: dict[tuple[str, str, str], float] = {}
    for row in result:
        metric = row.get("metric") or {}
        key = (metric.get("namespace"), metric.get("pod"), metric.get("container"))
        if not all(key):
            continue
        out[key] = float((row.get("value") or [None, "0"])[1])  # type: ignore[index]
    return out


def classify(reads: Mapping[str, list[Mapping[str, object]]]) -> Outcome | Refusal:
    """The whole judgement, pure: reads in, `Outcome` or `Refusal` out. No cluster, no store.

    One pass rather than a judge/render pair, because this member's presentation IS its
    judgement — but the family's other half is honoured all the same: an input that cannot
    support a clean answer is RETURNED as a `Refusal` (`refuse_empty` for the empty read, and
    this member's own sentence for requests that came back with no usage series beside them),
    never raised, so `run_cli` stays the only thing that turns an environment failure into 2.
    """
    cpu_req = series(reads["cpu_request"])
    mem_req = series(reads["mem_request"])
    cpu_p99 = series(reads["cpu_p99"])
    mem_p99 = series(reads["mem_p99"])
    samples = series(reads["cpu_samples"])
    if not cpu_req and not mem_req:
        return refuse_empty("container requests")

    under: list[str] = []
    over: list[str] = []
    windows: list[float] = []
    checked = 0
    for resource, have, used, fmt in (
        ("cpu", cpu_req, cpu_p99, milli),
        ("memory", mem_req, mem_p99, mebi),
    ):
        for key in sorted(have):
            if used.get(key) is None:
                continue  # no usage series: a container that never ran is not a sizing question
            checked += 1
            window = samples.get(key, 0) * 5 / 60
            windows.append(window)
            want = used[key] * BURST
            # The window rides on the line it qualifies, not in a wall of its own: a reader looking
            # at a number decides whether to act on it, and "28h" is the reason to wait.
            tag = f" (window={window:.0f}h)" if 0 < window < WINDOW_HOURS else ""
            where = f"{key[0]}/{key[1]}/{key[2]}"
            # 2 % of slack, not 0.01 %: at Mi granularity the alternative reports a container as
            # "under" by 0.2 Mi (measured on truenas-csi's csi-attacher), which is rounding, not drift.
            if want > have[key] * 1.02:
                under.append(f"{where}: {resource} request {fmt(have[key])} below p99 {fmt(used[key])} × 1.15 = {fmt(want)}{tag}")
            elif have[key] > want * OVER_RATIO:
                ratio = have[key] / max(want, 1e-9)
                over.append(f"{where}: {resource} request {fmt(have[key])} is {ratio:.1f}× the measured need ({fmt(want)}){tag}")

    if not checked:
        # Not an empty read: the requests answered and nothing measures against them, which is
        # a cluster the window cannot size rather than a store that said nothing.
        return Refusal(reason="requests came back but no container had a matching usage series")

    # ONE line of sample debt, not one per container: on 2026-12-09 the metrics store itself was
    # only 4.3 days old (its PVC was recreated on 12-05), so EVERY workload was short of 7 days and
    # a per-container note was 50 lines of the same sentence.
    short = [w for w in windows if w < WINDOW_HOURS]
    notes: tuple[str, ...] = ()
    if short:
        notes = (
            f"sample debt: {len(short)} of {checked} checked container(s) have less than 7d of series "
            f"({min(short):.0f}h–{max(short):.0f}h); a request sized off those is an estimate",
        )
    if under:
        return Outcome.found(
            findings=tuple(under),
            warnings=tuple(over),
            notes=notes,
            summary=f"{len(under)} under-requested, {len(over)} over-requested, across {checked} containers",
            epilogue=(
                "UNDER is what the kubelet evicts first and what the scheduler sorts last; OVER is what "
                "pushes the cluster's requests past its Survivable budget. Raise the first, trim the "
                "second — CONTEXT.md `Right-size pass` states the rule."
            ),
        )
    return Outcome.clean(
        f"OK — no under-requested container across {checked} checked; {len(over)} over-requested",
        notes=notes,
        warnings=tuple(over),
    )


def milli(cores: float) -> str:
    return f"{round(cores * 1000)}m"


def mebi(bytes_: float) -> str:
    return f"{round(bytes_ / 2**20)}Mi"


def main(*, reads: Sources = SOURCES) -> int:
    """Read the five queries through the Source, judge, report. No exit code of its own."""
    judged = classify({name: reads.metrics(expr) for name, expr in QUERIES.items()})
    if isinstance(judged, Refusal):
        return emit(PROGRAM, Outcome.from_refusal(judged))
    return emit(PROGRAM, judged)


if __name__ == "__main__":
    sys.exit(run_cli(PROGRAM, main))
