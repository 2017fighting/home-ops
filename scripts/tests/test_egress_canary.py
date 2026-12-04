#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Contract tests for the egress canary extracted from its ConfigMap.

`canary.py` ships inside `apps/egress-canary/configmap.yaml`, which the DaemonSet mounts
at `/app/canary.py`. This suite parses `configmap.yaml` and runs tests against
`data["canary.py"]` itself:
  - `EgressCanaryCoreTest` exercises `parse_ip` and `EgressCanary` in-process over a fake
    fetch adapter and deterministic clock, verifying every `vmrule.yaml` state-machine
    invariant (initial quietness, echo fallback, direct vs proxied exit, black-hole
    `exit_absent == 1` freezing `is_direct` so `EgressCanaryNotDirect` retires, recovery,
    and dead-natmap blindness).
  - `EgressCanarySubprocessSmokeTest` runs the extracted script once as a real subprocess
    against a local HTTP double to verify CLI wiring, `/healthz`, `/metrics`, and `404`.

Usage: uv run --script scripts/tests/test_egress_canary.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import embeddedpy  # noqa: E402

# The location, not the parse: one extraction for the suites and the ruff gate (#477).
CONFIGMAP = "apps/egress-canary/configmap.yaml"
CANARY_PY = embeddedpy.source(CONFIGMAP, "canary.py")


def load_canary_module():
    """`canary.py` as a fresh module object — a new one per case, so no state survives."""
    return embeddedpy.module("canary", CONFIGMAP, "canary.py")


class FakeFetcher:
    """In-memory URL router returning canned bodies or raising on failure."""

    def __init__(self, responses: dict[str, str | Exception]):
        self.responses = dict(responses)
        self.calls: list[str] = []

    def __call__(self, url: str) -> str:
        self.calls.append(url)
        val = self.responses.get(url)
        if val is None:
            raise OSError(f"no stub for {url}")
        if isinstance(val, Exception):
            raise val
        return val


class EgressCanaryCoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = load_canary_module()
        self.now = 1_700_000_000.0
        self.logs: list[str] = []

    def _clock(self) -> float:
        return self.now

    def test_parse_ip_handles_bare_and_html_wrapped_responses(self):
        self.assertEqual(self.mod.parse_ip("198.51.100.42\n"), "198.51.100.42")
        self.assertEqual(
            self.mod.parse_ip("<html><body>Current IP: 203.0.113.9</body></html>"),
            "203.0.113.9",
        )
        self.assertIsNone(self.mod.parse_ip("no ip here"))

    def test_initial_metrics_omit_is_direct_and_exit_absent_and_zero_last_success(self):
        canary = self.mod.EgressCanary(
            ["http://echo1"],
            "http://natmap",
            fetch_fn=FakeFetcher({}),
            clock=self._clock,
            log_fn=self.logs.append,
        )
        metrics = canary.render_metrics()
        sample_lines = [line for line in metrics.splitlines() if not line.startswith("#")]
        self.assertFalse(any(line.startswith("egress_canary_exit_is_direct ") for line in sample_lines))
        self.assertFalse(any(line.startswith("egress_canary_exit_absent ") for line in sample_lines))
        self.assertIn("egress_canary_last_success_timestamp_seconds 0\n", metrics)

    def test_echo_fallback_and_direct_match_export_expected_gauges(self):
        fetcher = FakeFetcher(
            {
                "http://echo1": OSError("timeout"),
                "http://echo2": "198.51.100.10\n",
                "http://natmap": json.dumps({"ip": "198.51.100.10"}),
            }
        )
        canary = self.mod.EgressCanary(
            ["http://echo1", "http://echo2"],
            "http://natmap",
            fetch_fn=fetcher,
            clock=self._clock,
            log_fn=self.logs.append,
        )
        snap = canary.probe_once()
        self.assertEqual(snap["is_direct"], 1)
        self.assertEqual(snap["exit_absent"], 0)
        self.assertEqual(snap["observed"], "198.51.100.10")
        self.assertEqual(snap["direct"], "198.51.100.10")
        self.assertEqual(snap["last_success"], self.now)

        metrics = canary.render_metrics()
        self.assertIn("egress_canary_exit_is_direct 1\n", metrics)
        self.assertIn("egress_canary_exit_absent 0\n", metrics)
        self.assertIn('egress_canary_exit_ip_info{ip="198.51.100.10"} 1\n', metrics)
        self.assertIn('egress_canary_direct_ip_info{ip="198.51.100.10"} 1\n', metrics)
        self.assertTrue(any("echo http://echo1" in line for line in self.logs))

    def test_proxied_leak_then_black_hole_freezes_is_direct_and_flips_exit_absent(self):
        """Pins the `vmrule.yaml` #268 invariant: black hole retires NotDirect via exit_absent==1."""
        fetcher = FakeFetcher(
            {
                "http://echo1": "203.0.113.77",
                "http://natmap": json.dumps({"ip": "198.51.100.10"}),
            }
        )
        canary = self.mod.EgressCanary(
            ["http://echo1"],
            "http://natmap",
            fetch_fn=fetcher,
            clock=self._clock,
            log_fn=self.logs.append,
        )
        canary.probe_once()
        self.assertEqual(canary.state_snapshot()["is_direct"], 0)
        self.assertEqual(canary.state_snapshot()["exit_absent"], 0)

        # Now egress drops completely: all echo hosts fail, natmap still answers.
        fetcher.responses["http://echo1"] = OSError("network unreachable")
        self.now += 60.0
        snap = canary.probe_once()
        self.assertEqual(snap["exit_absent"], 1)
        self.assertEqual(snap["is_direct"], 0, "is_direct freezes; vmrule retires via exit_absent == 0")
        self.assertEqual(snap["failures"], 1)
        self.assertEqual(snap["last_success"], 1_700_000_000.0, "last_success does not advance on drop")

        # Recovery restores directness and clears exit_absent.
        fetcher.responses["http://echo1"] = "198.51.100.10"
        self.now += 60.0
        recovered = canary.probe_once()
        self.assertEqual(recovered["exit_absent"], 0)
        self.assertEqual(recovered["is_direct"], 1)
        self.assertEqual(recovered["last_success"], self.now)

    def test_dead_natmap_leaves_is_direct_absent_while_echo_keeps_exit_absent_zero(self):
        fetcher = FakeFetcher(
            {
                "http://echo1": "198.51.100.10",
                "http://natmap": OSError("router down"),
            }
        )
        canary = self.mod.EgressCanary(
            ["http://echo1"],
            "http://natmap",
            fetch_fn=fetcher,
            clock=self._clock,
            log_fn=self.logs.append,
        )
        snap = canary.probe_once()
        self.assertEqual(snap["exit_absent"], 0)
        self.assertIsNone(snap["is_direct"])
        self.assertEqual(snap["last_success"], self.now)
        self.assertTrue(any("natmap http://natmap" in line for line in self.logs))


class _StubOriginHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's spelling
        if self.path == "/echo":
            body = b"198.51.100.10\n"
        elif self.path == "/natmap":
            body = b'{"ip": "198.51.100.10"}\n'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def sample(metrics: str, name: str) -> str | None:
    """The SAMPLE line's value for one metric, or None while the exporter has not emitted it.

    The name is not enough to search for: the exposition writes `# HELP egress_canary_exit_is_direct
    1 when the exit IP …`, so a bare substring test matches the HELP line on the very first scrape —
    before any probe cycle has run — and the wait below then exits with `checks_total 0` and no
    samples at all. That was a real gate flake (1 run in ~4, reproduced on the commit before #477:
    `'egress_canary_exit_absent 0' not found`). A sample line starts with the name and is followed by
    its value, which is what this reads.
    """
    for line in metrics.splitlines():
        if line.startswith(f"{name} "):
            return line.split(None, 1)[1].strip()
    return None


class EgressCanarySubprocessSmokeTest(unittest.TestCase):
    def test_subprocess_serves_healthz_metrics_and_404(self):
        stub = ThreadingHTTPServer(("127.0.0.1", 0), _StubOriginHandler)
        threading.Thread(target=stub.serve_forever, daemon=True).start()
        self.addCleanup(stub.shutdown)
        self.addCleanup(stub.server_close)

        metrics_port = _free_port()
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        script = tmp / "canary.py"
        script.write_text(CANARY_PY, encoding="utf-8")

        origin_port = stub.server_address[1]
        env = {
            **os.environ,
            "ECHO_URLS": f"http://127.0.0.1:{origin_port}/echo",
            "NATMAP_URL": f"http://127.0.0.1:{origin_port}/natmap",
            "INTERVAL_SECONDS": "0.1",
            "FETCH_TIMEOUT_SECONDS": "2",
            "LISTEN_ADDR": f"127.0.0.1:{metrics_port}",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.Popen(
            [sys.executable, str(script)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            metrics_body = ""
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{metrics_port}/metrics", timeout=0.5
                    ) as resp:
                        metrics_body = resp.read().decode("utf-8")
                    if sample(metrics_body, "egress_canary_exit_is_direct") == "1":
                        break
                except Exception:
                    time.sleep(0.05)
            self.assertEqual(sample(metrics_body, "egress_canary_exit_is_direct"), "1", metrics_body)
            self.assertEqual(sample(metrics_body, "egress_canary_exit_absent"), "0", metrics_body)

            with urllib.request.urlopen(f"http://127.0.0.1:{metrics_port}/healthz", timeout=1.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b"ok\n")

            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(f"http://127.0.0.1:{metrics_port}/nope", timeout=1.0)
            self.assertEqual(err.exception.code, 404)
            err.exception.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            if proc.stdout:
                proc.stdout.close()


if __name__ == "__main__":
    unittest.main()
