"""Contract tests for the qBittorrent announce sidecar extracted from its ConfigMap (#355).

`announce.py` ships inside `apps/qbittorrent-private/configmap.yaml`, which is what the
pod mounts at `/scripts/announce.py`. So this suite parses `configmap.yaml` and runs tests
against `data["announce.py"]` itself:
  - `AnnounceCoreTest` executes the extracted module's `AnnounceSyncer` in-process over
    an in-memory `WebUIPort` stub and deterministic fake clock/sleeper (zero sockets,
    zero wall-clock sleeps), covering steady state, deferred-configure landing order,
    `port == 0` down documents and recovery, qbt restarts, landing timeouts, corrupt
    files, and absent directory warnings.
  - `AnnounceSubprocessSmokeTest` runs the extracted script once as a real subprocess
    against `HttpWebUI` + a localhost WebUI stub to verify CLI wiring, `/metrics`
    exposition, and SIGTERM handling.

Usage: uv run scripts/tests/test_announce.py   (also a stage of validate:checks)
"""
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
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import embeddedpy  # noqa: E402

FIRST_PORT, SECOND_PORT = 31001, 31002
# WHERE the script lives, not how to get it out of the YAML: `scripts/embeddedpy.py` is the one
# extraction (the same one `validate:ruff` lints through), so this suite cannot drift from the
# gate over what "the script" is — it was one of three copies of the same four lines (#477).
CONFIGMAP = "apps/qbittorrent-private/configmap.yaml"
ANNOUNCE_PY = embeddedpy.source(CONFIGMAP, "announce.py")
EXPECTED_METRICS = {
    "qbt_punch_file_present",
    "qbt_punch_up",
    "qbt_punch_last_success_timestamp_seconds",
    "qbt_punch_applied_port",
    "qbt_punch_failures_total",
    "qbt_punch_reannounce_total",
}


def load_announce_module():
    """`announce.py` as a fresh module object — a new one per case, so no state survives."""
    return embeddedpy.module("announce", CONFIGMAP, "announce.py")


class FakeClock:
    """Deterministic wall + monotonic clock for in-process `AnnounceSyncer` tests."""

    def __init__(self, wall=1_700_000_000.0, mono=100.0):
        self.wall = wall
        self.mono = mono

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def sleep(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += seconds

    def advance(self, seconds: float) -> None:
        self.sleep(seconds)


class MemoryWebUI:
    """In-memory `WebUIPort` modeling qBittorrent's deferred configure landing."""

    def __init__(self, pending_polls: int = 2, land_ever: bool = True):
        self.pending_polls = pending_polls
        self.land_ever = land_ever
        self.port = 0
        self.pending = None
        self.polls = 0
        self.events = []

    def read_announce_port(self) -> int:
        if self.pending is not None:
            self.polls += 1
            if self.land_ever and self.polls >= self.pending_polls:
                self.port, self.pending = self.pending, None
        self.events.append(("get", self.port))
        return self.port

    def set_announce_port(self, port: int) -> None:
        self.pending = port
        self.polls = 0
        self.events.append(("set", port))

    def reannounce_all(self) -> None:
        self.events.append(("reannounce", "all", self.port))

    def forget(self) -> None:
        """Simulate `qbittorrent-nox` restarting inside the pod and dropping `announce_port`."""
        self.port = 0
        self.pending = None
        self.polls = 0

    def reannounces(self):
        return [e for e in self.events if e[0] == "reannounce"]


class AnnounceCoreTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_announce_module()
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.punch = self.dir / "punch.json"
        self.clock = FakeClock()
        self.webui = MemoryWebUI()
        self.logs = []
        self.syncer = self.mod.AnnounceSyncer(
            webui=self.webui,
            punch_file=str(self.punch),
            apply_wait_seconds=5.0,
            clock=self.clock.time,
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
            log_fn=self.logs.append,
        )

    def write_punch(self, port: int, ip: str = "120.244.157.23") -> None:
        self.punch.write_text(
            json.dumps({"ip": ip, "port": port, "inner_port": 6881, "protocol": "TCP"}),
            encoding="utf-8",
        )

    def test_first_apply_orders_set_landing_before_reannounce_and_exports_metrics(self):
        self.write_punch(FIRST_PORT)
        self.assertTrue(self.syncer.tick())

        events = self.webui.events
        set_at = events.index(("set", FIRST_PORT))
        landed_at = next(
            (i for i, e in enumerate(events) if i > set_at and e == ("get", FIRST_PORT)),
            None,
        )
        self.assertIsNotNone(landed_at, events)
        self.assertIn(("reannounce", "all", FIRST_PORT), events)
        self.assertLess(landed_at, events.index(("reannounce", "all", FIRST_PORT)))

        snap = self.syncer.metrics_snapshot()
        self.assertEqual(set(snap), EXPECTED_METRICS)
        self.assertEqual(snap["qbt_punch_file_present"], 1.0)
        self.assertEqual(snap["qbt_punch_up"], 1.0)
        self.assertEqual(snap["qbt_punch_applied_port"], float(FIRST_PORT))
        self.assertEqual(snap["qbt_punch_failures_total"], 0.0)
        self.assertEqual(snap["qbt_punch_reannounce_total"], 1.0)
        self.assertGreater(snap["qbt_punch_last_success_timestamp_seconds"], 0.0)
        self.assertNotIn("qbt_punch_file_seen", self.syncer.render_metrics())

    def test_first_tick_with_port_already_in_effect_confirms_without_reannouncing(self):
        # #742: qBittorrent keeps `Session\AnnouncePort` across its boot and applies it to
        # libtorrent at session load, so the sidecar's first successful read sees the punch
        # port in effect — its startup announces already carry it, and nothing is re-announced.
        self.webui.port = FIRST_PORT
        self.write_punch(FIRST_PORT)
        self.assertTrue(self.syncer.tick())

        self.assertEqual(
            self.webui.events, [("get", FIRST_PORT)], "confirm must not set or re-announce"
        )
        snap = self.syncer.metrics_snapshot()
        self.assertEqual(snap["qbt_punch_applied_port"], float(FIRST_PORT))
        self.assertEqual(snap["qbt_punch_reannounce_total"], 0.0)
        self.assertGreater(snap["qbt_punch_last_success_timestamp_seconds"], 0.0)
        self.assertTrue(
            any("already in effect at the first tick" in line for line in self.logs), self.logs
        )

        # A confirmation, not a one-shot: steady state keeps advancing quietly afterwards.
        self.clock.advance(30.0)
        self.assertTrue(self.syncer.tick())
        self.assertEqual(self.webui.events, [("get", FIRST_PORT), ("get", FIRST_PORT)])
        self.assertEqual(self.syncer.metrics_snapshot()["qbt_punch_reannounce_total"], 0.0)

    def test_steady_state_advances_timestamp_without_reannouncing(self):
        self.write_punch(FIRST_PORT)
        self.assertTrue(self.syncer.tick())
        t1 = self.syncer.metrics_snapshot()["qbt_punch_last_success_timestamp_seconds"]
        calls_after_apply = len(self.webui.events)

        self.clock.advance(30.0)
        self.assertTrue(self.syncer.tick())
        t2 = self.syncer.metrics_snapshot()["qbt_punch_last_success_timestamp_seconds"]
        self.assertEqual(t2, t1 + 30.0)
        self.assertEqual(
            self.webui.events[calls_after_apply:],
            [("get", FIRST_PORT)],
            "steady state only verifies live announce_port; no set or reannounce",
        )

    def test_port_change_mid_run_applies_new_port(self):
        self.write_punch(FIRST_PORT)
        self.assertTrue(self.syncer.tick())

        self.write_punch(SECOND_PORT)
        self.clock.advance(30.0)
        self.assertTrue(self.syncer.tick())

        self.assertEqual(self.webui.reannounces(), [("reannounce", "all", FIRST_PORT), ("reannounce", "all", SECOND_PORT)])
        self.assertEqual(self.syncer.metrics_snapshot()["qbt_punch_applied_port"], float(SECOND_PORT))

    def test_qbt_restart_losing_announce_port_reapplies_and_reannounces(self):
        self.write_punch(FIRST_PORT)
        self.assertTrue(self.syncer.tick())

        self.webui.forget()
        self.clock.advance(30.0)
        self.assertTrue(self.syncer.tick())

        self.assertEqual(self.webui.events.count(("set", FIRST_PORT)), 2)
        self.assertEqual(len(self.webui.reannounces()), 2)
        self.assertEqual(self.webui.reannounces()[-1], ("reannounce", "all", FIRST_PORT))
        # Only the qbt that LOST the port re-announces; a start that keeps it confirms (#742).
        self.assertEqual(self.syncer.metrics_snapshot()["qbt_punch_reannounce_total"], 2.0)

    def test_port_zero_down_document_clears_up_without_failing_and_recovers_cleanly(self):
        self.write_punch(FIRST_PORT)
        self.assertTrue(self.syncer.tick())
        last_ok = self.syncer.metrics_snapshot()["qbt_punch_last_success_timestamp_seconds"]
        events_before_down = len(self.webui.events)

        # Controller marks punch down via `{"ip": "", "port": 0, ...}` (ADR-0044 2026-11-26 amendment).
        self.write_punch(0, ip="")
        self.clock.advance(30.0)
        self.assertTrue(self.syncer.tick(), "port == 0 is an expected state, not a failure")

        down = self.syncer.metrics_snapshot()
        self.assertEqual(down["qbt_punch_file_present"], 1.0)
        self.assertEqual(down["qbt_punch_up"], 0.0)
        self.assertEqual(down["qbt_punch_failures_total"], 0.0)
        self.assertEqual(down["qbt_punch_applied_port"], float(FIRST_PORT))
        self.assertEqual(down["qbt_punch_last_success_timestamp_seconds"], last_ok)
        self.assertEqual(len(self.webui.events), events_before_down, "down document must not touch WebUI")

        # Recovery back to the same port restores `up=1` and timestamp without extra reannounce.
        self.write_punch(FIRST_PORT)
        self.clock.advance(30.0)
        self.assertTrue(self.syncer.tick())
        recovered = self.syncer.metrics_snapshot()
        self.assertEqual(recovered["qbt_punch_up"], 1.0)
        self.assertGreater(recovered["qbt_punch_last_success_timestamp_seconds"], last_ok)
        self.assertEqual(len(self.webui.reannounces()), 1)

        # Recovery to a different port performs the full 3-step apply.
        self.write_punch(SECOND_PORT)
        self.clock.advance(30.0)
        self.assertTrue(self.syncer.tick())
        self.assertEqual(len(self.webui.reannounces()), 2)
        self.assertEqual(self.syncer.metrics_snapshot()["qbt_punch_applied_port"], float(SECOND_PORT))

    def test_landing_timeout_counts_failure_and_never_reannounces_stale_port(self):
        self.webui.land_ever = False
        self.write_punch(FIRST_PORT)
        self.assertFalse(self.syncer.tick())

        snap = self.syncer.metrics_snapshot()
        self.assertEqual(self.webui.reannounces(), [])
        self.assertEqual(snap["qbt_punch_failures_total"], 1.0)
        self.assertEqual(snap["qbt_punch_applied_port"], 0.0)
        self.assertEqual(snap["qbt_punch_last_success_timestamp_seconds"], 0.0)
        self.assertTrue(any("still reads 0 after 5s" in line for line in self.logs), self.logs)

    def test_corrupt_or_invalid_punch_files_count_failures_with_file_present(self):
        for payload in ("{ not json", json.dumps({"port": 70000}), json.dumps({"port": True})):
            self.punch.write_text(payload, encoding="utf-8")
            self.assertFalse(self.syncer.tick())
            snap = self.syncer.metrics_snapshot()
            self.assertEqual(snap["qbt_punch_file_present"], 1.0)
            self.assertEqual(snap["qbt_punch_up"], 0.0)
        self.assertEqual(self.syncer.metrics_snapshot()["qbt_punch_failures_total"], 3.0)
        self.assertEqual(self.webui.events, [])

    def test_absent_punch_file_and_wrong_key_warn_once_per_dir_shape_change(self):
        self.assertTrue(self.syncer.tick())
        self.assertTrue(self.syncer.tick())
        snap = self.syncer.metrics_snapshot()
        self.assertEqual(snap["qbt_punch_file_present"], 0.0)
        self.assertEqual(snap["qbt_punch_up"], 0.0)
        self.assertEqual(snap["qbt_punch_failures_total"], 0.0)
        no_file_logs = [m for m in self.logs if "No punch file" in m]
        self.assertEqual(len(no_file_logs), 1, self.logs)

        (self.dir / "wrong-key.json").write_text("{}", encoding="utf-8")
        self.assertTrue(self.syncer.tick())
        self.assertTrue(self.syncer.tick())
        wrong_key_logs = [m for m in self.logs if "wrong-key.json" in m]
        self.assertEqual(len(wrong_key_logs), 1, self.logs)


class _StubWebUIState:
    def __init__(self):
        self.lock = threading.Lock()
        self.port = 0
        self.pending = None
        self.events = []


class _StubWebUIHandler(BaseHTTPRequestHandler):
    def _reply(self, body: bytes):
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler's spelling
        st = self.server.state
        form = urllib.parse.parse_qs(
            self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        )
        with st.lock:
            if self.path == "/api/v2/app/setPreferences":
                st.pending = int(json.loads(form["json"][0])["announce_port"])
                st.events.append(("set", st.pending))
            elif self.path == "/api/v2/torrents/reannounce":
                st.events.append(("reannounce", form["hashes"][0], st.port))
            else:
                self.send_error(404)
                return
        self._reply(b"Ok.")

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's spelling
        st = self.server.state
        with st.lock:
            if self.path == "/api/v2/app/preferences":
                if st.pending is not None:
                    st.port, st.pending = st.pending, None
                st.events.append(("get", st.port))
                body = json.dumps({"announce_port": st.port}).encode()
            else:
                self.send_error(404)
                return
        self._reply(body)

    def log_message(self, fmt, *args):
        pass


class AnnounceSubprocessSmokeTest(unittest.TestCase):
    """End-to-end smoke check of the deployed ConfigMap script, HTTP adapter, and /metrics."""

    def test_deployed_script_applies_port_over_http_and_serves_metrics(self):
        tmpdir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmpdir, True)

        state = _StubWebUIState()
        server = ThreadingHTTPServer(("127.0.0.1", 0), _StubWebUIHandler)
        server.state = state
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        punch = tmpdir / "punch.json"
        punch.write_text(
            json.dumps({"ip": "120.244.157.23", "port": FIRST_PORT, "inner_port": 6881, "protocol": "TCP"}),
            encoding="utf-8",
        )
        script = tmpdir / "announce.py"
        script.write_text(ANNOUNCE_PY, encoding="utf-8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            metrics_port = sock.getsockname()[1]

        log_path = tmpdir / "sidecar.log"
        log_file = log_path.open("w", encoding="utf-8")
        self.addCleanup(log_file.close)
        proc = subprocess.Popen(
            [sys.executable, "-u", str(script)],
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHONUNBUFFERED": "1",
                "PUNCH_FILE": str(punch),
                "QB_WEBUI_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                "INTERVAL_SECONDS": "0.1",
                "FETCH_TIMEOUT_SECONDS": "5",
                "APPLY_WAIT_SECONDS": "5",
                "METRICS_PORT": str(metrics_port),
            },
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )

        def stop_proc():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()

        self.addCleanup(stop_proc)

        deadline = time.monotonic() + 10.0
        metrics = {}
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{metrics_port}/metrics", timeout=2) as resp:
                    body = resp.read().decode()
                metrics = {
                    line.split()[0]: float(line.split()[1])
                    for line in body.splitlines()
                    if line and not line.startswith("#")
                }
                if metrics.get("qbt_punch_applied_port") == float(FIRST_PORT):
                    break
            except OSError:
                pass
            time.sleep(0.05)

        self.assertEqual(set(metrics), EXPECTED_METRICS, metrics)
        self.assertEqual(metrics["qbt_punch_file_present"], 1.0)
        self.assertEqual(metrics["qbt_punch_up"], 1.0)
        self.assertEqual(metrics["qbt_punch_applied_port"], float(FIRST_PORT))
        self.assertEqual(metrics["qbt_punch_failures_total"], 0.0)
        self.assertEqual(metrics["qbt_punch_reannounce_total"], 1.0)
        with state.lock:
            self.assertIn(("reannounce", "all", FIRST_PORT), state.events)

        stop_proc()
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        self.assertIn("(only source)", log_text)


if __name__ == "__main__":
    unittest.main()
