#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""GPU availability verdict (spec #285, ticket #286): knows the truth, publishes it, writes nothing.

WHAT THIS ANSWERS. "Can this cluster run a pod that requests `nvidia.com/gpu` right now?" That
question is the whole of the on-demand GPU design (#285): the two consumers (`jellyfin`'s
NVENC, `immich`'s CUDA machine-learning) pin themselves to cp-1 BY the resource limit, so when
cp-1 cannot offer the resource they sit `Pending` and both services are down for as long as
cp-1 is. This component is the judge that a later ticket (#288) turns into a mode; here it only
speaks.

THE VERDICT IS ONE SENTENCE WITH FOUR CONJUNCTS (decision 1 of #285), and each conjunct is a
failure this cluster has actually recorded:

  Ready ∧ allocatable[nvidia.com/gpu] > 0 ∧ not cordoned ∧ the latest CUDA canary succeeded

  - `Ready` alone is not enough: during the #175 guest freeze the node OBJECT survives, Ready
    eventually flips to False while `allocatable` keeps its old 4, and "the node says 4" would
    be an outage read as health.
  - `allocatable` alone is not enough — this is the conjunct that costs a whole extra object.
    kubelet zeroes `allocatable` when the device plugin reports unhealthy (keeping `capacity`
    for a 5-minute grace, and never evicting running pods), BUT the device plugin keeps
    reporting its devices healthy for as long as its process lives (fact 4 of #285,
    docs/research/gpu-on-demand-fallback/FINDINGS.md §4.5). In that branch `allocatable: 4` is
    true and permanent while nothing can allocate a device. That is why the CUDA canary exists:
    a real kernel either runs or it does not, and no amount of node metadata can argue with it.
  - `not cordoned` is the one conjunct that is a human decision rather than a failure: a
    cordoned node must not be reported as available, or a drain would be undone by a mode flip.

WHY A CANARY AND NOT A PROBE. `docs/gpu.md` says it plainly ("a manifest that answers 200 proves
nothing"): the P4 that fell off the HOST bus still answered on the guest side — `/proc/driver/
nvidia/gpus/.../information` still printed "Model: Tesla P4" — because that module had loaded
while the device was still there. Only running a kernel asks the device something it cannot
fake. The canary is the GPU Operator's own `vectorAdd` sample (the binary its validator runs at
install time, `/usr/bin/vectorAdd` in the validator image), so it is the same proof the operator
itself accepts, it needs no new image, and its tag is the chart tag this repo already pins.

"CANNOT PROVE" IS NOT "FINE" (decision 14). The canary CronJob bounds every run:
`activeDeadlineSeconds: 120` kills a Pending pod (a GPU-less cluster cannot schedule it), `ttlSecondsAfterFinished`
keeps the finished Job around long enough to be read and then reaps it, and `concurrencyPolicy:
Forbid` means a stuck run cannot pile up. A Pending or in-flight canary therefore reads as
"unproven" — a CPU verdict — never as "a GPU exists".

WHY A CRONJOB THAT PUSHES, NOT AN EXPORTER THAT IS SCRAPED. The same reasoning as
infrastructure/pve-freeze-watchdog/ (read its cronjob.yaml header): the series' lifetime is owned
by the pusher, so a dead judge shows up as staleness; one object, no Service, no always-on pod
for a check that runs for a second a minute; and the verdict has to be COMPUTED in one place —
a scrape target would have to answer "is the cluster usable" on every scrape.

EXIT CODES — the audit family's contract (scripts/audit_common.py):
  0  healthy: verdict=gpu, single OK line on stdout
  1  degraded: verdict=cpu (no GPU this cluster can prove), reason on stderr
  2  could not look (apiserver/RBAC/kubectl) or could not push — never "clean", never a verdict

WHAT IT DOES NOT DO, deliberately, because #286 is the read-only half of #285:
  - it writes NO ConfigMap. Nothing named `<app>-gpu-mode` is created here (that is #288), so no
    app's form can move; the RBAC in rbac.yaml grants `get,list` and nothing else, and the only
    POST this program makes is the metrics push.
  - it holds no debounce ledger (decision 2 belongs with the write path). Every run reports the
    RAW verdict; a sample that is momentarily degraded is reported as such.
  - it deletes no pods (decision 8, write path).
  - the verdict is per RUN, not per node: with one GPU in the cluster that is the same thing, and
    the per-node gauges below still publish what each node claims.

RUN IT:
  locally, one command, read-only (the local transport is `kubectl get --raw <api-path>`, i.e.
  the exact API paths the in-cluster transport fetches, so the two cannot drift):
      mise run gpu-mode            # = python3 <this file> --once
    (no push unless VMSINGLE_IMPORT_URL is set — a local run cannot pollute the real series)
  in-cluster: CronJob every minute, pushes to the VMSingle import endpoint.

STDLIB ONLY, deliberately (the egress-canary and freeze-watchdog precedent): a judge that needs
a pip install is a judge whose next image pull can fail exactly when the cluster it watches is
the thing failing.
"""

import argparse
import http.client
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime

PROGRAM = "gpu-mode"

GPU_RESOURCE = "nvidia.com/gpu"

# The canary runs every minute and its Job reaches a terminal phase within ~2 minutes at worst
# (activeDeadlineSeconds: 120 in canary.yaml). A success older than this is therefore not
# "slightly stale", it is evidence that the canary stopped producing results at all — and an
# unrenewed "it worked once" must not hold the verdict at gpu. 5 minutes = 5 missed runs.
CANARY_MAX_AGE_SECONDS = float(os.environ.get("CANARY_MAX_AGE_SECONDS", "300"))

# Per-request bound. Three reads per run; the CronJob's activeDeadlineSeconds (50 in cronjob.yaml)
# is what actually bounds the pod, so a hung apiserver fails the run rather than the schedule.
HTTP_TIMEOUT_SECONDS = float(os.environ.get("KUBERNETES_TIMEOUT_SECONDS", "10"))

SERVICE_ACCOUNT_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
TOKEN_FILE = os.environ.get("KUBERNETES_TOKEN_FILE", f"{SERVICE_ACCOUNT_DIR}/token")
CA_FILE = os.environ.get("KUBERNETES_CA_FILE", f"{SERVICE_ACCOUNT_DIR}/ca.crt")
NAMESPACE_FILE = f"{SERVICE_ACCOUNT_DIR}/namespace"


# ── The verdict, as pure logic over recorded shapes ───────────────────────
#
# Everything below this line up to the transports is a function of parsed API objects: no HTTP,
# no clock, no environment. That is deliberate — the judgement is the component's reason to
# exist, and the next rewrite of a transport must not be able to move it.


@dataclass(frozen=True)
class Node:
    """One node, reduced to the four facts decision 1 turns on."""

    name: str
    ready: bool
    cordoned: bool
    allocatable: int

    @property
    def offers_gpu(self) -> bool:
        return self.ready and not self.cordoned and self.allocatable > 0


def node_view(doc: dict) -> Node:
    """The GPU facts of one node object.

    `allocatable[nvidia.com/gpu]` arrives as a resource.Quantity STRING ("4"), and is ABSENT
    (not "0") once kubelet deletes a resource that is gone for good — both are equally
    unschedulable, so a missing key reads as 0 rather than as a broken read.
    """
    status = doc.get("status") or {}
    conditions = status.get("conditions") or []
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
    raw = (status.get("allocatable") or {}).get(GPU_RESOURCE, "0")
    return Node(
        name=doc["metadata"]["name"],
        ready=ready,
        cordoned=bool((doc.get("spec") or {}).get("unschedulable")),
        allocatable=int(raw),
    )


@dataclass(frozen=True)
class CanaryResult:
    """What the CUDA canary last proved: `succeeded`, `failed`, or `unproven`."""

    state: str
    job: str | None
    age_seconds: float | None
    detail: str


def _created(job: dict) -> float:
    """The Job's creation time as epoch seconds.

    RFC3339 with a `Z` suffix, which is what the apiserver emits for every object — parsed as
    UTC rather than through the local timezone, because the pod's clock is UTC and the operator's
    is not, and a freshness bound that shifts by the reader's timezone is not a bound.
    """
    stamp = (job.get("metadata") or {}).get("creationTimestamp")
    if not stamp:
        return 0.0
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def job_phase(job: dict) -> str:
    """A Job's phase, from the fields the batch controller actually sets.

    The `Failed` condition is what a Job killed by `activeDeadlineSeconds` carries (reason
    DeadlineExceeded), which is exactly how the canary's Pending branch terminates: one failed
    Job, not a pile of Pending pods. `failed`/`succeeded` counts are the fallback because a Job
    created with `backoffLimit: 0` is terminal on its first trial — there is no retry state to
    confuse them with.
    """
    status = job.get("status") or {}
    for condition in status.get("conditions") or []:
        if condition.get("status") != "True":
            continue
        if condition.get("type") == "Complete":
            return "succeeded"
        if condition.get("type") == "Failed":
            return "failed"
    if status.get("succeeded"):
        return "succeeded"
    if status.get("failed"):
        return "failed"
    return "running"


def _newest(jobs: list) -> dict:
    return max(jobs, key=_created)


def canary_result(jobs: list, pod_phases: dict, now: float, max_age_seconds: float) -> CanaryResult:
    """The last thing the canary PROVED, or `unproven` with the reason.

    The subject is the newest FINISHED Job, not the newest Job: at any instant the minute
    schedule has a fresh Job mid-flight (its pod Pending for a few seconds), and reading that as
    "cannot prove" would report a degraded cluster once a minute on a perfectly healthy one.
    Freshness is what stops the opposite error — a success nobody renews is not evidence.
    """
    finished = [(job_phase(job), job) for job in jobs]
    finished = [(phase, job) for phase, job in finished if phase in ("succeeded", "failed")]
    if not finished:
        return CanaryResult("unproven", None, None, _nothing_finished_detail(jobs, pod_phases))
    phase, job = max(finished, key=lambda pair: _created(pair[1]))
    name = job["metadata"]["name"]
    age = now - _created(job)
    if age > max_age_seconds:
        return CanaryResult(
            "unproven",
            name,
            age,
            f"the newest finished canary Job ({name}) is {age:.0f}s old, past the "
            f"{max_age_seconds:.0f}s freshness bound",
        )
    return CanaryResult(phase, name, age, f"canary Job {name} {phase} {age:.0f}s ago")


def _nothing_finished_detail(jobs: list, pod_phases: dict) -> str:
    """Why nothing has finished: names the in-flight Job and what its pod is doing.

    The `Pending` case is the one that matters (a cluster with no allocatable GPU cannot
    schedule the canary at all) — a reader must be able to tell "the GPU is gone" from "the
    canary is merely between runs".
    """
    if not jobs:
        return "no canary Job exists yet"
    newest = _newest(jobs)
    name = newest["metadata"]["name"]
    phases = sorted(set(pod_phases.get(name) or []))
    where = "/".join(phases) if phases else "no pod"
    return f"the newest canary Job ({name}) has not finished (pod {where})"


@dataclass(frozen=True)
class Verdict:
    """`gpu` or `cpu`, with the reason and (when a node claims the resource) whose claim it is."""

    mode: str
    reason: str
    node: str | None
    allocatable: int | None


def judge(nodes: list, canary: CanaryResult) -> Verdict:
    """Decision 1: the four conjuncts, AND-ed.

    A candidate node is the first three; the canary is the fourth. When a node claims the
    resource but the canary has not proved it, the verdict is `cpu` — the resource is reported
    available and is not usable, which is the state fact 4 describes.
    """
    candidates = [node for node in nodes if node.offers_gpu]
    if not candidates:
        return Verdict(
            "cpu",
            f"no node is Ready, uncordoned and offering allocatable[{GPU_RESOURCE}] > 0",
            None,
            None,
        )
    best = max(candidates, key=lambda node: (node.allocatable, node.name))
    if canary.state == "succeeded":
        return Verdict(
            "gpu",
            f"Ready, uncordoned, {GPU_RESOURCE}={best.allocatable}, CUDA canary succeeded",
            best.name,
            best.allocatable,
        )
    return Verdict(
        "cpu",
        f"{best.name} offers {GPU_RESOURCE}={best.allocatable} but the CUDA canary did not prove "
        f"it: {canary.detail}",
        best.name,
        best.allocatable,
    )


# ── Cluster reads: one path builder, two transports ──────────────────────
#
# The paths are the API's, and both transports fetch the SAME path: in-cluster over HTTPS with
# the pod's service-account token, locally through `kubectl get --raw <path>`. That is the
# freeze watchdog's "one source of truth for the local run and the pod" idea applied to the
# cluster: the local command is not a second implementation, it is the same request.


class ApiError(Exception):
    """The cluster answered something that is not the shape we asked for."""


class NoClusterAccess(LookupError):
    """There is no way to reach an apiserver at all (no env, no kubectl)."""


def items(doc) -> list:
    """The objects of a List response.

    A missing `items` is a BROKEN read, never an empty cluster (family rule): "no nodes" and "I
    could not parse the answer" must not read the same, because one of them is a GPU verdict.
    """
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        raise ApiError(f"not a List response: {str(doc)[:120]}")
    return doc["items"]


class ApiTransport:
    """HTTPS GET with the pod's service-account token (the in-cluster path)."""

    def __init__(self, url: str, token: str = "", ca_file: str = "", timeout: float = HTTP_TIMEOUT_SECONDS):
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout
        # Only https gets a context; a plain-http URL is never TLS and building a client context
        # for it would be a lie about the connection.
        self.context = None
        if self.url.startswith("https://"):
            self.context = ssl.create_default_context(cafile=ca_file) if ca_file and os.path.exists(ca_file) else None

    def get(self, path: str):
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(self.url + path, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=self.context) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            raise ApiError(f"GET {path}: HTTP {exc.code}") from exc
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            raise ApiError(f"GET {path}: {exc}") from exc
        try:
            return json.loads(body.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise ApiError(f"GET {path}: not JSON ({exc})") from exc


class KubectlTransport:
    """`kubectl get --raw <path>` — the local path, and the identical request."""

    def __init__(self, binary: str, timeout: float = HTTP_TIMEOUT_SECONDS * 2):
        self.binary = binary
        self.timeout = timeout

    def get(self, path: str):
        argv = [self.binary, "get", "--raw", path]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=self.timeout, check=False)
        except FileNotFoundError as exc:
            raise NoClusterAccess(f"{self.binary} is not on PATH — run from an interactive shell or set GPU_MODE_KUBECTL") from exc
        except subprocess.TimeoutExpired as exc:
            raise ApiError(f"{' '.join(argv)}: timed out after {self.timeout:.0f}s") from exc
        if proc.returncode != 0:
            raise ApiError(f"{' '.join(argv)}: exit {proc.returncode}: {proc.stderr.strip()[:200]}")
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise ApiError(f"{' '.join(argv)}: not JSON ({exc})") from exc


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def namespace() -> str:
    """The namespace this program runs in: env, then the pod's own, then the repo's."""
    return os.environ.get("GPU_MODE_NAMESPACE") or _read(NAMESPACE_FILE) or "gpu-mode"


def open_cluster(transport: str):
    """`auto` picks the in-cluster API when it is there, and kubectl everywhere else.

    Explicit `api`/`kubectl` exist so a failure can be attributed: "could not look" through a
    transport nobody chose is a worse message than "you asked for the API and there is none".
    """
    url = os.environ.get("KUBERNETES_API_URL", "").strip()
    token_file = os.environ.get("KUBERNETES_TOKEN_FILE", TOKEN_FILE)
    ca_file = os.environ.get("KUBERNETES_CA_FILE", CA_FILE)
    kubectl_binary = os.environ.get("GPU_MODE_KUBECTL", "kubectl")

    in_cluster_url = url
    if not in_cluster_url:
        host = os.environ.get("KUBERNETES_SERVICE_HOST", "").strip()
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "").strip()
        if host and port:
            in_cluster_url = f"https://[{host}]:{port}" if ":" in host else f"https://{host}:{port}"

    if transport == "kubectl":
        return KubectlTransport(kubectl_binary)
    if in_cluster_url:
        return ApiTransport(in_cluster_url, token=_read(token_file), ca_file=ca_file)
    if transport == "api":
        raise NoClusterAccess("--transport api needs KUBERNETES_API_URL or the in-cluster env")
    return KubectlTransport(kubectl_binary)


def read_cluster(cluster) -> tuple:
    """The three Lists the verdict is computed from: nodes, the canary's Jobs, its Pods."""
    space = namespace()
    nodes = [node_view(doc) for doc in items(cluster.get("/api/v1/nodes"))]
    jobs = items(cluster.get(f"/apis/batch/v1/namespaces/{space}/jobs"))
    pods = items(cluster.get(f"/api/v1/namespaces/{space}/pods"))
    pod_phases: dict = {}
    for pod in pods:
        name = ((pod.get("metadata") or {}).get("labels") or {}).get("job-name")
        if name:
            pod_phases.setdefault(name, []).append((pod.get("status") or {}).get("phase") or "Unknown")
    return nodes, jobs, pod_phases


# ── Metrics rendering (Prometheus text, VMSingle import) ─────────────────


def render_metrics(*, blind: bool, nodes=(), canary: CanaryResult | None = None, verdict: Verdict | None = None) -> str:
    """One Prometheus text document for the VMSingle import endpoint.

    A blind run publishes the blind gauge and NOTHING else: a `gpu_available` written from a run
    that could not read the cluster would be a claim about a cluster nobody looked at, and a
    stale 0 is indistinguishable from a real degrade. The per-node gauges exist so the fact-4
    contradiction is visible on one panel: allocatable 4 next to canary 0 is a node that lies.
    """
    lines = []

    def declare(name: str, help_: str):
        lines.extend([f"# HELP {name} {help_}", f"# TYPE {name} gauge"])

    if blind:
        declare("gpu_mode_blind", "1 when this run could not read the cluster (a blind run publishes nothing else)")
        lines.append("gpu_mode_blind 1")
        return "\n".join(lines) + "\n"

    declare(
        "gpu_available",
        "1 when a node is Ready, uncordoned and allocatable[nvidia.com/gpu] > 0 AND the CUDA canary succeeded",
    )
    lines.append(f"gpu_available {1 if verdict and verdict.mode == 'gpu' else 0}")
    declare(
        "gpu_canary_succeeded",
        "1 when the newest finished CUDA canary Job succeeded and is fresh; 0 = failed or unproven",
    )
    lines.append(f"gpu_canary_succeeded {1 if canary and canary.state == 'succeeded' else 0}")
    declare("gpu_node_allocatable", "nvidia.com/gpu allocatable per node, as the node object reports it (0 when absent)")
    for node in nodes:
        lines.append(f'gpu_node_allocatable{{node="{_label(node.name)}"}} {node.allocatable}')
    declare("gpu_node_usable", "1 when the node could satisfy nvidia.com/gpu at all (Ready, uncordoned, allocatable > 0)")
    for node in nodes:
        lines.append(f'gpu_node_usable{{node="{_label(node.name)}"}} {1 if node.offers_gpu else 0}')
    declare("gpu_mode_blind", "1 when this run could not read the cluster (a blind run publishes nothing else)")
    lines.append("gpu_mode_blind 0")
    return "\n".join(lines) + "\n"


def _label(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def push_metrics(url: str, body: str, timeout: float = HTTP_TIMEOUT_SECONDS) -> None:
    """POST to the VMSingle Prometheus-import endpoint.

    Push, not scrape: the verdict is computed once a minute by a Job that exits, and the series'
    lifetime should be owned by the pusher — a dead judge is then staleness, not absence.
    """
    request = urllib.request.Request(
        url, data=body.encode(), headers={"Content-Type": "text/plain"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status not in (200, 204):
                raise ApiError(f"import answered HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        raise ApiError(f"push to {url}: HTTP {exc.code}") from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        raise ApiError(f"push to {url}: {exc}") from exc


# ── Reporting ────────────────────────────────────────────────────────────


def _canary_summary(canary: CanaryResult) -> str:
    if canary.state == "unproven":
        return f"unproven ({canary.detail})"
    return f"{canary.state} (job {canary.job}, {canary.age_seconds:.0f}s old)"


def _node_summary(nodes: list) -> str:
    if not nodes:
        return "no nodes"
    return ", ".join(
        f"{node.name} allocatable={node.allocatable} ready={str(node.ready).lower()} "
        f"cordoned={str(node.cordoned).lower()}"
        for node in sorted(nodes, key=lambda node: node.name)
    )


def report(verdict: Verdict, nodes: list, canary: CanaryResult, stream=sys.stdout) -> None:
    """The one line a human reads: the verdict, and everything a reader needs to disagree."""
    offering = sum(1 for node in nodes if node.offers_gpu)
    if verdict.mode == "gpu":
        print(
            f"{PROGRAM}: OK — verdict=gpu node={verdict.node} allocatable={verdict.allocatable}; "
            f"canary={_canary_summary(canary)}; {len(nodes)} nodes, {offering} offering {GPU_RESOURCE}",
            file=stream,
        )
        return
    print(
        f"{PROGRAM}: DEGRADED — verdict=cpu: {verdict.reason}; canary={_canary_summary(canary)}; "
        f"nodes: {_node_summary(nodes)}",
        file=stream,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Read the cluster once and judge whether it can run a pod that requests nvidia.com/gpu (read-only).",
    )
    # Single-shot by construction: the whole verdict comes from three List reads. --once exists
    # so the documented one-command local run says what it does instead of implying a daemon.
    parser.add_argument("--once", action="store_true", help="run one pass and exit (the only mode)")
    parser.add_argument(
        "--transport",
        choices=("auto", "api", "kubectl"),
        default="auto",
        help="how to reach the apiserver: the in-cluster API, kubectl, or whatever is available (default)",
    )
    args = parser.parse_args(argv)

    import_url = os.environ.get("VMSINGLE_IMPORT_URL", "")

    try:
        cluster = open_cluster(args.transport)
        nodes, jobs, pod_phases = read_cluster(cluster)
    except NoClusterAccess as exc:
        print(f"{PROGRAM}: no cluster access — {exc}", file=sys.stderr)
        return 2
    except (ApiError, KeyError, ValueError) as exc:
        # Decision 13: cannot judge = do nothing but say so. The blind gauge is the whole
        # publication; a blind run must never look like a verdict.
        print(f"{PROGRAM}: cannot read the cluster — {exc}", file=sys.stderr)
        if import_url:
            try:
                push_metrics(import_url, render_metrics(blind=True))
            except ApiError as push_error:
                print(f"{PROGRAM}: {push_error}", file=sys.stderr)
        return 2

    canary = canary_result(jobs, pod_phases, now=time.time(), max_age_seconds=CANARY_MAX_AGE_SECONDS)
    verdict = judge(nodes, canary)

    if import_url:
        body = render_metrics(blind=False, nodes=nodes, canary=canary, verdict=verdict)
        try:
            push_metrics(import_url, body)
        except ApiError as exc:
            # The verdict still prints — the evidence matters even when the pipe is broken. But
            # the exit code must say the PIPELINE failed: a 0/1 would read as "published" on a
            # run that published nothing.
            report(verdict, nodes, canary, stream=sys.stderr)
            print(f"{PROGRAM}: {exc}", file=sys.stderr)
            return 2

    if verdict.mode == "gpu":
        report(verdict, nodes, canary)
        return 0
    report(verdict, nodes, canary, stream=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
