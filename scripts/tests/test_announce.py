#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The announce sidecar as the cluster runs it: extracted from the ConfigMap and driven (#355).

WHY EXTRACTED, NOT IMPORTED. `announce.py` ships INSIDE `apps/qbittorrent-private/configmap.yaml`,
which is what the pod mounts. A test against an imported copy would stay green while the mounted
script drifted, so this suite parses the ConfigMap and runs `data["announce.py"]` as a subprocess:
the artefact under test is the artefact deployed.

BOTH SEAMS ARE STUBBED FOR REAL. A stub WebUI is the only thing that knows the port in effect:
`setPreferences` parks the port as PENDING and it LANDS after two `preferences` polls, so a
`hashes=all` that arrived early is recorded at the OLD port and fails its case. The legacy
`/natmap/qb-private.json` is served by the same stub, so "did it fall back?" is a request count.

PINNED — the five facts the #349 review found unguarded: the three-step order with the re-announce
AFTER the landing; a mid-run port change; a qBittorrent that lost `announce_port` re-applied on the
next tick (`applied` is a cache); `PUNCH_FALLBACK_MODE=never` latching so a deleted ConfigMap
applies NOTHING; a corrupt file failing without a fallback. Last, the contrast `prefer` still owns.

Usage: uv run --script scripts/tests/test_announce.py   (also a stage of validate:checks)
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

import yaml

HERE = pathlib.Path(__file__).resolve().parent
CONFIGMAP = HERE.parent.parent / "apps" / "qbittorrent-private" / "configmap.yaml"
# Port numbers nobody listens on: they only ever travel inside a stub JSON document.
FIRST_PORT, SECOND_PORT, NATMAP_PORT = 31001, 31002, 31999
ANNOUNCE_PY = yaml.safe_load(CONFIGMAP.read_text(encoding="utf-8"))["data"]["announce.py"]
EVENTS_HELP = '("set", n) | ("get", n) | ("reannounce", hashes, port-at-the-time) | ("natmap",)'


class State:
    """qBittorrent's side of the call, and the punch file's stub: everything the cases assert on."""

    PENDING_POLLS = 2  # a setPreferences lands on this `preferences` read, not before

    def __init__(self):
        self.lock = threading.Lock()
        self.port, self.pending, self.polls = 0, None, 0  # announce_port, in flight, polls
        self.events, self.natmap_hits = [], 0  # see EVENTS_HELP; how often the legacy source was asked
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), WebUI)
        self.server.state = self
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def forget(self):
        """A `qbittorrent-nox` restarted inside the pod: announce_port is gone."""
        with self.lock:
            self.port, self.pending, self.polls = 0, None, 0

    def reannounces(self):
        with self.lock:
            return [e for e in self.events if e[0] == "reannounce"]


class WebUI(BaseHTTPRequestHandler):
    """The handler class; its state rides on the server instance (`self.server.state`)."""

    def _reply(self, body):
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler's spelling
        state = self.server.state
        with state.lock:
            form = urllib.parse.parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode())
            if self.path == "/api/v2/app/setPreferences":
                state.pending, state.polls = int(json.loads(form["json"][0])["announce_port"]), 0
                state.events.append(("set", state.pending))
            elif self.path == "/api/v2/torrents/reannounce":
                state.events.append(("reannounce", form["hashes"][0], state.port))
            else:
                self.send_error(404)
                return
        self._reply(b"Ok.")

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's spelling
        state = self.server.state
        with state.lock:
            if self.path == "/api/v2/app/preferences":
                if state.pending is not None:  # the deferred configure landing
                    state.polls += 1
                    if state.polls >= State.PENDING_POLLS:
                        state.port, state.pending = state.pending, None
                state.events.append(("get", state.port))
                body = json.dumps({"announce_port": state.port}).encode()
            elif self.path == "/natmap/qb-private.json":
                state.natmap_hits += 1
                state.events.append(("natmap",))
                body = json.dumps({"port": NATMAP_PORT}).encode()
            else:
                self.send_error(404)
                return
        self._reply(body)

    def log_message(self, fmt, *args):
        pass  # a 0.1s tick would drown the output


class Sidecar:
    """One run of the DEPLOYED script; `mode` is the PUNCH_FALLBACK_MODE under test."""

    def __init__(self, state, punch, mode="prefer"):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        script = self.dir / "announce.py"
        script.write_text(ANNOUNCE_PY, encoding="utf-8")
        with socket.socket() as sock:  # a free port for /metrics, so cases can scrape it
            sock.bind(("127.0.0.1", 0))
            self.metrics_port = sock.getsockname()[1]
        self.log_path = self.dir / "sidecar.log"
        self._log = self.log_path.open("w", encoding="utf-8")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONUNBUFFERED": "1",
            "PUNCH_FILE": str(punch),
            "NATMAP_URL": f"{state.url}/natmap/qb-private.json",
            "QB_WEBUI_ENDPOINT": state.url,
            "INTERVAL_SECONDS": "0.1",
            "FETCH_TIMEOUT_SECONDS": "5",
            "APPLY_WAIT_SECONDS": "10",
            "METRICS_PORT": str(self.metrics_port),
            "PUNCH_FALLBACK_MODE": mode,
        }
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(script)], env=env, stdout=self._log, stderr=subprocess.STDOUT
        )
        for _ in range(200):  # ~10s: the process must import before it can bind
            try:
                self.metrics()
                break
            except OSError:
                time.sleep(0.05)

    def metrics(self):
        """The sidecar's own /metrics — how "nothing was confirmed" is asserted."""
        with urllib.request.urlopen(f"http://127.0.0.1:{self.metrics_port}/metrics", timeout=5) as resp:
            body = resp.read().decode()
        rows = (line.split() for line in body.splitlines() if line and not line.startswith("#"))
        return {name: float(value) for name, value in rows}

    def log(self):
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def stop(self):
        """Terminate, and hand back the log — the mode's startup line is asserted. Idempotent."""
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # a sidecar ignoring SIGTERM is the finding, not the test
            self.proc.kill()
        self._log.close()
        return self.log()


class AnnounceTest(unittest.TestCase):
    def setUp(self):
        self.state = State()
        self.addCleanup(self.state.stop)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.punch = self.dir / "punch.json"

    def write_punch(self, port):
        self.punch.write_text(
            json.dumps({"ip": "120.244.157.23", "port": port, "inner_port": 6881, "protocol": "TCP"}),
            encoding="utf-8",
        )

    def start(self, mode="prefer"):
        sidecar = Sidecar(self.state, self.punch, mode)
        self.addCleanup(sidecar.stop)
        return sidecar

    def first_apply(self, mode="prefer"):
        """A file carrying FIRST_PORT, a running sidecar, and one confirmed apply."""
        self.write_punch(FIRST_PORT)
        sidecar = self.start(mode)
        self.wait(lambda: len(self.state.reannounces()) >= 1, "the first apply")
        return sidecar

    def wait(self, predicate, what, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail(f"timed out after {timeout:.0f}s waiting for {what}; events: {self.state.events}")

    def test_a_file_change_applies_in_three_steps_reannouncing_after_the_landing(self):
        self.first_apply()
        events = self.state.events
        set_at = events.index(("set", FIRST_PORT))
        landed_at = next((i for i, e in enumerate(events) if i > set_at and e == ("get", FIRST_PORT)), None)
        self.assertIsNotNone(landed_at, f"a read-back poll between setPreferences and the re-announce: {events}")
        self.assertIn(("reannounce", "all", FIRST_PORT), events, "hashes=all carries the port in effect then, "
                      "so landing first is what makes it publish the NEW port")
        self.assertLess(landed_at, events.index(("reannounce", "all", FIRST_PORT)), "re-announce must follow the landing")
        self.assertEqual(self.state.natmap_hits, 0, "a present file is the ONLY source")

    def test_a_port_change_mid_run_applies_the_new_port(self):
        sidecar = self.first_apply()
        self.write_punch(SECOND_PORT)
        self.wait(lambda: self.state.reannounces()[-1][2] == SECOND_PORT, "the re-announce of the new port")
        # The gauge is written when the WHOLE three-step apply returns, which is a few
        # statements after the re-announce this stub can see — so reading it immediately
        # races the sidecar (it did, once, in CI: 31001 while the re-announce said 31002).
        # Wait for the signal being asserted, like every other case here.
        self.wait(
            lambda: sidecar.metrics()["qbt_punch_applied_port"] == SECOND_PORT,
            "the gauge of the new port",
        )
        self.assertEqual(sidecar.metrics()["qbt_punch_applied_port"], SECOND_PORT)
        self.assertEqual(self.state.natmap_hits, 0)

    def test_a_qbt_restart_that_lost_the_port_is_re_applied_and_reannounced(self):
        self.first_apply()
        self.state.forget()  # announce_port is 0 again, on the SAME file
        self.wait(lambda: len(self.state.reannounces()) >= 2, "the re-apply after the port was lost")
        self.assertEqual(self.state.reannounces()[-1][2], FIRST_PORT, "re-applied, not only re-announced")
        self.assertGreaterEqual(self.state.events.count(("set", FIRST_PORT)), 2, "a second setPreferences")

    def test_never_applies_nothing_once_the_file_has_been_seen_and_goes(self):
        sidecar = self.first_apply(mode="never")
        self.punch.unlink()  # the controller deleted the ConfigMap: the punch is down
        self.wait(lambda: sidecar.metrics()["qbt_punch_file_present"] == 0, "the sidecar to see the file is gone")
        stale = sidecar.metrics()
        time.sleep(1.0)  # ~10 ticks of INTERVAL_SECONDS=0.1
        after = sidecar.metrics()
        self.assertEqual(self.state.natmap_hits, 0, "`never` must not announce the OTHER punch's port")
        self.assertEqual(len(self.state.reannounces()), 1, "nothing was re-applied")
        self.assertEqual(after["qbt_punch_file_seen"], 1.0, "the latch still says the file was there")
        self.assertEqual(after["qbt_punch_applied_port"], FIRST_PORT, "the last announced port stays")
        self.assertEqual(
            after["qbt_punch_last_success_timestamp_seconds"],
            stale["qbt_punch_last_success_timestamp_seconds"],
            "an unapplied tick is not a success",
        )
        self.assertIn("PUNCH_FALLBACK_MODE=never", sidecar.stop(), "the mode is logged at startup")

    def test_a_corrupt_file_is_a_failure_and_never_falls_back(self):
        self.punch.write_text("{ this is not a punch", encoding="utf-8")
        sidecar = self.start()
        self.wait(lambda: sidecar.metrics()["qbt_punch_failures_total"] >= 1, "a failed tick")
        self.assertEqual(self.state.natmap_hits, 0, "the file is the contract; a broken one is not a fallback")
        self.assertEqual(self.state.reannounces(), [])
        self.assertIn("Failure during announce sync", sidecar.log())

    def test_prefer_still_falls_back_while_no_punch_file_exists(self):
        sidecar = self.start()
        self.wait(lambda: len(self.state.reannounces()) >= 1, "the fallback apply")
        self.assertEqual(self.state.reannounces()[-1][2], NATMAP_PORT)
        self.assertEqual(sidecar.metrics()["qbt_punch_file_present"], 0)
        self.assertEqual(sidecar.metrics()["qbt_punch_file_seen"], 0)


if __name__ == "__main__":
    unittest.main()
