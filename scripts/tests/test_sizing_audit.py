"""sizing-audit: the direction of a request's drift, and the exit codes that carry it (#618).

Two properties are worth a test apiece, and both are about the judgement rather than the query:
a request BELOW its measured need is a finding (exit 1) while one ABOVE by less than 1.5× is a
clean run that says so on stderr (exit 0) — the two must not collapse into one another — and an
unreadable metrics endpoint is exit 2, never a clean audit of nothing. The queries themselves are
not exercised here: they are verbatim PromQL against a series this repo does not mock, and asserting
a string against a string would prove nothing about whether Prometheus honours it.

`classify()` is pure over the five reads, which is what lets these cases run with no cluster, no
kubectl and no VictoriaMetrics. The CLI's own `main(read=…)` seam is exercised once for the
could-not-look path, since that is the branch a real outage takes.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auditharness import load_audit  # noqa: E402
import audit_common  # noqa: E402

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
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
    """One container's five reads; `None` drops that series, as VictoriaMetrics would for a miss."""
    pod = ("app", "app-0", "main")
    return {
        "cpu_request": [_row(*pod, cpu_request)] if cpu_request is not None else [],
        "mem_request": [_row(*pod, mem_request)] if mem_request is not None else [],
        "cpu_p99": [_row(*pod, cpu_p99)],
        "mem_p99": [_row(*pod, mem_p99)] if mem_p99 else [],
        "cpu_samples": [_row(*pod, samples)],
    }


class Classify(unittest.TestCase):
    def test_a_request_below_p99_is_a_finding(self) -> None:
        outcome = sizing.classify(reads(cpu_request=0.1, cpu_p99=0.2))
        self.assertIs(outcome.status, audit_common.Status.FOUND)
        self.assertIn("below p99", "\n".join(outcome.findings))

    def test_a_request_far_above_p99_is_reported_but_clean(self) -> None:
        outcome = sizing.classify(reads(cpu_request=1.0, cpu_p99=0.1))
        self.assertIs(outcome.status, audit_common.Status.CLEAN)
        self.assertIn("× the measured need", "\n".join(outcome.warnings))

    def test_a_request_inside_the_burst_band_is_silent(self) -> None:
        # 0.1 cores of p99 × 1.15 = 0.115; a 0.12 request is over the need but under 1.5×.
        outcome = sizing.classify(reads(cpu_request=0.12, cpu_p99=0.1))
        self.assertIs(outcome.status, audit_common.Status.CLEAN)
        self.assertNotIn("measured need", "\n".join(outcome.warnings))

    def test_a_short_window_is_labelled_not_averaged_in(self) -> None:
        outcome = sizing.classify(reads(cpu_request=0.5, cpu_p99=0.05, samples=336))  # 28h
        self.assertIs(outcome.status, audit_common.Status.CLEAN)
        self.assertIn("sample debt", "\n".join(outcome.notes))
        self.assertIn("window=28h", "\n".join(outcome.warnings))

    def test_an_empty_read_refuses_rather_than_reporting_clean(self) -> None:
        empty = {name: [] for name in sizing.QUERIES}
        with self.assertRaises(sizing.ReadError):
            sizing.classify(empty)

    def test_no_matching_usage_series_refuses_rather_than_reporting_clean(self) -> None:
        no_usage = reads(cpu_request=0.5, cpu_p99=0.05)
        no_usage["cpu_p99"] = []
        no_usage["mem_p99"] = []
        no_usage["mem_request"] = []
        with self.assertRaises(sizing.ReadError):
            sizing.classify(no_usage)


class Cli(unittest.TestCase):
    def test_an_unreadable_endpoint_is_exit_two(self) -> None:
        def broken(expr: str):
            raise sizing.ReadError("the proxy returned 503")

        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = sizing.main(read=broken)
        self.assertEqual(code, 2)
        self.assertIn("cannot read VictoriaMetrics", err.getvalue())


if __name__ == "__main__":
    unittest.main()
