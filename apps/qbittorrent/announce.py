#!/usr/bin/env python3
"""Announce-port sync sidecar for qBittorrent — the punch is a FILE now (ADR-0044, #355).

The public port comes from the `qbittorrent-punch` ConfigMap, which the punch
controller writes beside the Punch CR (`<name>-punch`, natmap's schema:
{"ip","port","inner_port","protocol"}) and this pod mounts OPTIONALLY at /punch.
Read once per INTERVAL_SECONDS; `/punch/punch.json` is the ONLY source:

  * file present, `port` > 0 -> apply via the three-step WebUI sequence below.
  * file present, `port` == 0 -> the punch SAYS DOWN: NOTHING is applied, nothing is
                    counted as a failure, and `qbt_punch_up` is exported as 0 so an
                    alert can tell "down, expected" from "up, not applied". The
                    object is never deleted, so this document — not a missing file —
                    is how the punch speaks (ADR-0044's 2026-11-26 amendment: a
                    deletion never reaches a mounted volume).
  * file absent  -> nothing applied, `qbt_punch_file_present` 0, `qbt_punch_up` 0,
                    and `/punch` directory contents are logged once per change.
  * file unreadable/corrupt/out-of-range -> failure counted on `qbt_punch_failures_total`.

Applying a changed port is THREE steps, and the middle one is the whole reason this
script exists (ADR-0044 fact 5). `setAnnouncePort()` only calls
`configureDeferred()`, so the new port becomes live but NOTHING is re-announced to
the trackers on its own — only a listen-interface change or a system wake would do
that, and neither happens here (the listen port stays fixed at 6881).

  1. POST /api/v2/app/setPreferences   {"announce_port": N}
  2. poll /api/v2/app/preferences until announce_port reads back N, bounded by
     APPLY_WAIT_SECONDS and logged — this is the deferred configure landing, and
     re-announcing before it lands would publish the OLD port again;
  3. POST /api/v2/torrents/reannounce  hashes=all — the WebUI's "all" branch runs
     forceReannounce() + forceDHTAnnounce() on every torrent, which is what tells
     the trackers and the DHT the new port.

THE APPLIED PORT IS A CACHE, NEVER THE SOURCE OF TRUTH, AND A START THAT ALREADY AGREES IS
CONFIRMED RATHER THAN RE-ANNOUNCED (#742). Every tick reads `announce_port` back from
qBittorrent and compares it with the declared port, so the app still has the last word: a
`qbittorrent-nox` that restarted INSIDE the pod WITHOUT the setting (first boot, a restored
config) reports nothing and is re-applied and fully re-announced on the next tick —
trusting a process-local `applied` variable there would leave `last_success` advancing on a
port the app no longer announces, which is the one shape the alert cannot see.

The opposite shape is the common one now. qBittorrent PERSISTS the applied
`Session\\AnnouncePort` in `qBittorrent.conf` and applies it to libtorrent at session load
(`initializeNativeSession()` -> `loadLTSettings()` -> `settings_pack.announce_port`), and
`init_conf.py` no longer deletes it — so after any pod restart the first successful tick
finds the punch port already in effect. Those startup announces already carry that port, so
`hashes=all` there would be ~7,900 tracker + DHT announces for a port that never moved; that
tick confirms instead, and `qbt_punch_reannounce_total` stays where it was. A re-announce now
means the port CHANGED — a re-punch mid-run, or a punch that moved while the pod was down —
which is exactly the case ADR-0044 fact 5 describes.

Nothing here ever restarts qBittorrent: a restart costs the fastresume recheck of
~6900 torrents that the 90m startup-probe budget in helmrelease.yaml exists for.

/metrics (a stdlib http.server on its own thread; the container's limit is 64Mi and
this costs a few hundred KiB) is what the alerts in vmrule.yaml read:

  qbt_punch_file_present                   1 while punch.json exists (including down
                                           documents and unreadable files);
  qbt_punch_up                             1 while punch.json parses cleanly and
                                           carries 1 <= port <= 65535;
  qbt_punch_last_success_timestamp_seconds  last tick whose port was confirmed in
                                           effect — advances in STEADY STATE too,
                                           otherwise a healthy punch would look stale;
  qbt_punch_applied_port                   the port qBittorrent is confirmed to be
                                           announcing (0 before the first apply);
  qbt_punch_failures_total                 failed ticks since this container started;
  qbt_punch_reannounce_total               `reannounce hashes=all` calls since this
                                           container started — one per PORT CHANGE, so a
                                           restart that finds the port in effect leaves 0.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol

USER_AGENT = "home-ops-qb-announce"
SET_PREFERENCES_PATH = "/api/v2/app/setPreferences"
PREFERENCES_PATH = "/api/v2/app/preferences"
REANNOUNCE_PATH = "/api/v2/torrents/reannounce"

METRIC_TYPES = {
    "qbt_punch_file_present": "gauge",
    "qbt_punch_up": "gauge",
    "qbt_punch_last_success_timestamp_seconds": "gauge",
    "qbt_punch_applied_port": "gauge",
    "qbt_punch_failures_total": "counter",
    "qbt_punch_reannounce_total": "counter",
}
METRIC_HELP = {
    "qbt_punch_file_present": "1 while the mounted punch ConfigMap file exists (a punch is declared for this app)",
    "qbt_punch_up": "1 while the punch document carries a public tuple for this app (0: the punch says down, or there is no document)",
    "qbt_punch_last_success_timestamp_seconds": "unix time of the last tick whose punch port was confirmed to be in effect",
    "qbt_punch_applied_port": "the announce_port qBittorrent is confirmed to be announcing; 0 before the first apply",
    "qbt_punch_failures_total": "ticks that failed to read a port or to apply it, since this container started",
    "qbt_punch_reannounce_total": "`hashes=all` re-announcements issued since this container started; only a port change (or a qBittorrent that lost the port) increments it",
}


def log(msg: str):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    print(f"[{timestamp}] [announce] {msg}", flush=True)


class WebUIPort(Protocol):
    """Port to qBittorrent's WebUI API."""

    def read_announce_port(self) -> int: ...

    def set_announce_port(self, port: int) -> None: ...

    def reannounce_all(self) -> None: ...


class HttpWebUI:
    """Production qBittorrent WebUI HTTP adapter."""

    def __init__(self, endpoint: str, timeout: float):
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout

    def _post(self, path: str, payload: dict) -> str:
        # Referer/Origin are required: qBittorrent's WebUI rejects POSTs without
        # them. Status >= 400 raises HTTPError out of urlopen.
        req = urllib.request.Request(
            f"{self.endpoint}{path}",
            data=urllib.parse.urlencode(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": USER_AGENT,
                "Referer": f"{self.endpoint}/",
                "Origin": self.endpoint,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.read().decode("utf-8", "replace")

    def read_announce_port(self) -> int:
        req = urllib.request.Request(
            f"{self.endpoint}{PREFERENCES_PATH}",
            headers={"User-Agent": USER_AGENT, "Referer": f"{self.endpoint}/"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            prefs = json.loads(resp.read().decode("utf-8", "replace"))
        if not isinstance(prefs, dict):
            raise ValueError("preferences response is not a JSON object")
        return int(prefs.get("announce_port", 0) or 0)

    def set_announce_port(self, port: int) -> None:
        self._post(SET_PREFERENCES_PATH, {"json": json.dumps({"announce_port": port})})

    def reannounce_all(self) -> None:
        self._post(REANNOUNCE_PATH, {"hashes": "all"})


class AnnounceSyncer:
    """Pure sync state machine over the punch file path and an injected WebUIPort."""

    def __init__(
        self,
        webui: WebUIPort,
        punch_file: str = "/punch/punch.json",
        apply_wait_seconds: float = 20.0,
        clock=time.time,
        monotonic=time.monotonic,
        sleep=time.sleep,
        log_fn=log,
    ):
        self.webui = webui
        self.punch_file = punch_file
        self.apply_wait_seconds = apply_wait_seconds
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._log = log_fn
        self._lock = threading.Lock()
        self._metrics = {name: 0.0 for name in METRIC_TYPES}
        self._absent_shape = None
        self._applied = 0
        self._apply_attempted = False
        self._last_source = None

    def metrics_snapshot(self) -> dict[str, float]:
        with self._lock:
            return dict(self._metrics)

    def render_metrics(self) -> str:
        snap = self.metrics_snapshot()
        lines = []
        for name, kind in METRIC_TYPES.items():
            lines.append(f"# HELP {name} {METRIC_HELP[name]}")
            lines.append(f"# TYPE {name} {kind}")
            lines.append(
                f"{name} {snap[name]:.3f}" if kind == "gauge" else f"{name} {int(snap[name])}"
            )
        return "\n".join(lines) + "\n"

    def _set_metric(self, name: str, value: float) -> None:
        with self._lock:
            self._metrics[name] = value

    def _inc_failures(self) -> None:
        with self._lock:
            self._metrics["qbt_punch_failures_total"] += 1.0

    def _inc_reannounce(self) -> None:
        with self._lock:
            self._metrics["qbt_punch_reannounce_total"] += 1.0

    def _note_absent_punch_dir(self) -> None:
        """Log what /punch holds while punch.json is absent — once per change."""
        punch_dir = os.path.dirname(self.punch_file)
        try:
            entries = sorted(os.listdir(punch_dir)) if punch_dir else []
        except OSError:
            entries = []
        if entries == self._absent_shape:
            return
        self._absent_shape = entries
        if entries:
            self._log(
                f"WARN {self.punch_file} is absent but {punch_dir} holds "
                f"{entries} — the ConfigMap key must be {os.path.basename(self.punch_file)}"
            )
        else:
            self._log(
                f"No punch file at {self.punch_file} — no punch declared (or its ConfigMap is gone)"
            )

    def _read_punch(self) -> tuple[int | None, str]:
        """Read /punch/punch.json and update file_present / up gauges.

        Returns `(port, source_description)` where `port` is None if absent or
        explicitly down (`port == 0`), and raises on read/parse/range errors.
        """
        self._set_metric("qbt_punch_up", 0.0)
        try:
            with open(self.punch_file, encoding="utf-8") as f:
                raw = f.read()
        except FileNotFoundError:
            self._set_metric("qbt_punch_file_present", 0.0)
            self._note_absent_punch_dir()
            return None, f"no punch file at {self.punch_file} — applying nothing"
        except OSError as e:
            self._set_metric("qbt_punch_file_present", 1.0)
            raise RuntimeError(f"cannot read {self.punch_file}: {e}") from e

        self._set_metric("qbt_punch_file_present", 1.0)
        self._absent_shape = None
        doc = json.loads(raw)
        if not isinstance(doc, dict) or "port" not in doc:
            raise ValueError(
                f"{self.punch_file} is not a punch document (no 'port'): {raw[:100]!r}"
            )
        raw_port = doc["port"]
        if isinstance(raw_port, bool):
            raise ValueError(f"{self.punch_file} carries an invalid boolean port: {doc!r}")
        port = int(raw_port)
        if port == 0:
            return None, (
                f"file {self.punch_file} says the punch is down (port 0) — "
                "keeping the last announced port"
            )
        if not 1 <= port <= 65535:
            raise ValueError(f"{self.punch_file} carries an out-of-range port: {doc!r}")
        self._set_metric("qbt_punch_up", 1.0)
        return port, (
            f"file {self.punch_file} "
            f"({doc.get('ip')}:{doc.get('inner_port')}/{doc.get('protocol')})"
        )

    def _wait_for_announce_port(self, port: int) -> float:
        started = self._monotonic()
        deadline = started + self.apply_wait_seconds
        while True:
            seen = self.webui.read_announce_port()
            if seen == port:
                return self._monotonic() - started
            if self._monotonic() >= deadline:
                raise TimeoutError(
                    f"announce_port still reads {seen} after {self.apply_wait_seconds:.0f}s "
                    f"(wanted {port}) — not re-announcing"
                )
            self._sleep(1.0)

    def _apply_port(self, port: int) -> None:
        """Three-step apply of ADR-0044 fact 5: set -> poll landing -> reannounce."""
        self._apply_attempted = True
        self.webui.set_announce_port(port)
        waited = self._wait_for_announce_port(port)
        self._log(
            f"announce_port={port} in effect after {waited:.1f}s; re-announcing all torrents"
        )
        self.webui.reannounce_all()
        self._inc_reannounce()
        self._log(f"Re-announced every torrent with hashes=all (announce_port={port})")

    def tick(self) -> bool:
        """Run one sync cycle; return True on clean tick, False on failure."""
        try:
            port, source = self._read_punch()
            if source != self._last_source:
                self._log(f"Punch port source: {source}")
                self._last_source = source
            if port is None:
                return True
            live = self.webui.read_announce_port()
            if live == port and self._applied == port:
                self._set_metric("qbt_punch_last_success_timestamp_seconds", self._clock())
                return True
            if live == port and not self._apply_attempted:
                # Boot confirm (#742). This sidecar has not tried to apply anything yet and
                # qBittorrent already reports the punch port: it kept `Session\AnnouncePort`
                # across its own boot, and libtorrent got it at session load (init_conf.py no
                # longer deletes it). Those startup announces carry that port already, so
                # `hashes=all` here would be a full re-announce for a port that never moved.
                self._log(
                    f"announce_port={port} already in effect at the first tick; "
                    "not re-announcing (qBittorrent kept it from its config)"
                )
                self._applied = port
                self._set_metric("qbt_punch_applied_port", float(port))
                self._set_metric("qbt_punch_last_success_timestamp_seconds", self._clock())
                return True
            if live != port:
                self._log(
                    f"qBittorrent reports announce_port={live or 'none'}, the punch "
                    f"wants {port} (last confirmed: {self._applied or 'none'}); applying"
                )
            else:
                self._log(
                    f"announce_port already reads {port} but an earlier apply of it never "
                    f"completed (last confirmed: {self._applied or 'none'}); re-applying"
                )
            self._apply_port(port)
            self._applied = port
            self._set_metric("qbt_punch_applied_port", float(port))
            self._set_metric("qbt_punch_last_success_timestamp_seconds", self._clock())
            return True
        except urllib.error.HTTPError as e:
            self._inc_failures()
            body = ""
            try:
                body = e.read().decode("utf-8", "replace").strip()
            except Exception:
                pass
            self._log(f"HTTP error during announce sync: {e} - body: {body}")
            return False
        except Exception as e:  # noqa: BLE001 - one bad tick must not end the sidecar
            self._inc_failures()
            self._log(f"Failure during announce sync: {type(e).__name__}: {e}")
            return False


def start_metrics_server(syncer: AnnounceSyncer, port: int):
    """Serve /metrics in a daemon thread. A failure here must not stop the sync."""

    class MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's spelling
            if self.path.split("?")[0] != "/metrics":
                self.send_error(404)
                return
            body = syncer.render_metrics().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass  # a scrape every 30s must not fill the log

    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), MetricsHandler)
    except OSError as e:
        log(f"WARN cannot serve /metrics on :{port} ({e}); announce sync continues")
        return None
    thread = threading.Thread(target=server.serve_forever, name="metrics", daemon=True)
    thread.start()
    log(f"Serving /metrics on :{port}")
    return server


def main():
    punch_file = os.environ.get("PUNCH_FILE", "/punch/punch.json")
    endpoint = os.environ.get("QB_WEBUI_ENDPOINT", "http://127.0.0.1:8082").rstrip("/")
    interval = float(os.environ.get("INTERVAL_SECONDS", "30"))
    timeout = float(os.environ.get("FETCH_TIMEOUT_SECONDS", "10"))
    apply_wait = float(os.environ.get("APPLY_WAIT_SECONDS", "20"))
    metrics_port = int(os.environ.get("METRICS_PORT", "9101"))

    syncer = AnnounceSyncer(
        webui=HttpWebUI(endpoint=endpoint, timeout=timeout),
        punch_file=punch_file,
        apply_wait_seconds=apply_wait,
    )
    start_metrics_server(syncer, metrics_port)
    log(
        f"Starting announce sidecar: punch file {punch_file} (only source), "
        f"endpoint {endpoint}, interval {interval}s"
    )
    while True:
        syncer.tick()
        time.sleep(interval)


if __name__ == "__main__":
    main()
