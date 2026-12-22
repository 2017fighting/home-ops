"""sizing-audit: the direction of a request's drift, and the exit codes that carry it (#618).

Two properties are worth a case apiece, and both are about the judgement rather than the query: a
request BELOW its measured need is a finding (exit 1) while one ABOVE by less than 1.5× is a clean
run that says so on stderr (exit 0) — the two must not collapse into one another — and an
unreadable store is exit 2, never a clean audit of nothing. The queries themselves are not
exercised here: they are verbatim PromQL against a series this repo does not mock, and asserting a
string against a string would prove nothing about whether the store honours it.

THE WORLD IS ROWS, NOT OBJECTS. This was the member the shared harness could not reach: its read
is a PromQL answer through the apiserver proxy, so `member.metrics_read` makes a case's world
`query -> rows` and the harness feeds the same world to the in-process recorder and to the real
CLI (through the store's own envelope and the stub's `get --raw`). That is what let it join
`SharedContract` instead of asserting the three answers by hand — and it is why the double-prefix
defect this suite now covers went unseen for as long as it did.

`classify()` stays pure over the five reads, which is what lets the judgement cases run with no
store at all.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auditharness import REPO, AuditCase, Member, SharedContract, load_audit  # noqa: E402
import outcome  # noqa: E402

SCRIPTS = os.path.join(REPO, "scripts")
sizing = load_audit("sizing_audit", os.path.join(SCRIPTS, "sizing-audit.py"))


def _row(namespace: str, pod: str, container: str, value: float) -> dict:
    return {"metric": {"namespace": namespace, "pod": pod, "container": container}, "value": [0, str(value)]}


def reads(
    *,
    cpu_request: float | None,
    cpu_p99: float,
    mem_request: float | None = None,
    mem_p99: float = 0.0,
    samples: int = 2016,
) -> dict:
    """One container's five reads, keyed by the query that asks for them; `None` drops a series."""
    pod = ("app", "app-0", "main")
    return {
        sizing.QUERIES["cpu_request"]: [_row(*pod, cpu_request)] if cpu_request is not None else [],
        sizing.QUERIES["mem_request"]: [_row(*pod, mem_request)] if mem_request is not None else [],
        sizing.QUERIES["cpu_p99"]: [_row(*pod, cpu_p99)],
        sizing.QUERIES["mem_p99"]: [_row(*pod, mem_p99)] if mem_p99 else [],
        sizing.QUERIES["cpu_samples"]: [_row(*pod, samples)],
    }


# A request inside the burst band (0.1 cores of p99 × 1.15 = 0.115; 0.12 is over the need and
# under 1.5×), and exactly 7 days of series so no sample debt is owed: the clean case is the one
# line and nothing else, which is what makes its golden a claim about the OK line's spelling.
CLEAN = reads(cpu_request=0.12, cpu_p99=0.1)

# A request below its measured need: 0.1 cores asked for against a p99 of 0.2 → ×1.15 = 0.23.
FINDING = reads(cpu_request=0.1, cpu_p99=0.2)

EMPTY = {expr: [] for expr in sizing.QUERIES.values()}

MEMBER = Member(
    program="sizing-audit",
    script=os.path.join(SCRIPTS, "sizing-audit.py"),
    # The call whose failure stands for "the store is unreachable". In the subprocess run it is
    # the stub's `--raw` switch; in-process it is the recorder's metrics verb.
    primary="metrics",
    clean=CLEAN,
    finding=FINDING,
    finding_name="app/app-0/main",
    empty_read=EMPTY,
    empty_exit=2,
    empty_expects="the cluster returned no container requests",
    metrics_read=True,
)


class SizingAuditContract(SharedContract, AuditCase):
    member = MEMBER

    def test_the_ok_line_carries_its_prefix_once(self):
        """The defect this member shipped: `sizing-audit: sizing-audit: OK …`.

        It happened because the member built its own line WITH the prefix and handed it to
        `Outcome.clean`, which the family prefixes again — a member keeping half of a contract it
        had opted out of. The shared golden asserts the line now; this asserts the spelling the
        defect broke, so a regression names the bug rather than a moved file.
        """
        proc = self.run_in_process(self.member, self.member.clean)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "sizing-audit: OK — no under-requested container across 1 checked; 0 over-requested\n")
        self.assertNotIn("sizing-audit: sizing-audit", proc.stdout)


def by_name(world: dict) -> dict:
    """The harness's world (keyed by the QUERY text) as `classify` reads it (keyed by NAMES).

    The two keys are the same five reads; the translation happens here rather than in the member
    because `classify`'s keys are semantic (`cpu_request`) and the recorder's are the PromQL the
    store is asked. One direction only: no second spelling of a query in the production code.
    """
    return {name: world[expr] for name, expr in sizing.QUERIES.items()}


class Classify(unittest.TestCase):
    """The judgement, as a pure function: rows in, an Answer out; no store, no process."""

    def judge(self, world: dict):
        return sizing.classify(by_name(world))

    def test_a_request_below_p99_is_a_finding(self) -> None:
        judged = self.judge(FINDING)
        self.assertIsInstance(judged, outcome.Outcome)
        self.assertIs(judged.status, outcome.Status.FOUND)
        self.assertIn("below p99", "\n".join(judged.findings))

    def test_a_request_far_above_p99_is_reported_but_clean(self) -> None:
        judged = self.judge(reads(cpu_request=1.0, cpu_p99=0.1))
        self.assertIsInstance(judged, outcome.Outcome)
        self.assertIs(judged.status, outcome.Status.CLEAN)
        self.assertIn("× the measured need", "\n".join(judged.warnings))

    def test_a_request_inside_the_burst_band_is_silent(self) -> None:
        judged = self.judge(CLEAN)
        self.assertIsInstance(judged, outcome.Outcome)
        self.assertIs(judged.status, outcome.Status.CLEAN)
        self.assertEqual(judged.warnings, ())
        self.assertEqual(judged.notes, ())

    def test_a_short_window_is_labelled_not_averaged_in(self) -> None:
        judged = self.judge(reads(cpu_request=0.5, cpu_p99=0.05, samples=336))  # 28h
        self.assertIsInstance(judged, outcome.Outcome)
        self.assertIs(judged.status, outcome.Status.CLEAN)
        self.assertIn("sample debt", "\n".join(judged.notes))
        self.assertIn("window=28h", "\n".join(judged.warnings))

    def test_an_empty_read_is_a_refusal_not_a_clean_audit(self) -> None:
        judged = self.judge(EMPTY)
        self.assertIsInstance(judged, outcome.Refusal)
        self.assertIn("the cluster returned no container requests", judged.reason)

    def test_requests_with_no_usage_series_are_a_refusal_not_a_clean_audit(self) -> None:
        """The input was reached and cannot size anything — the second kind of `Refusal`."""
        no_usage = reads(cpu_request=0.5, cpu_p99=0.05)
        no_usage[sizing.QUERIES["cpu_p99"]] = []
        no_usage[sizing.QUERIES["mem_p99"]] = []
        no_usage[sizing.QUERIES["mem_request"]] = []

        judged = self.judge(no_usage)
        self.assertIsInstance(judged, outcome.Refusal)
        self.assertIn("no container had a matching usage series", judged.reason)


if __name__ == "__main__":
    unittest.main()
