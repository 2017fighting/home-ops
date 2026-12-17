#!/usr/bin/env python3
"""Egress canary (spec #206, ADR-0025; per-node since ADR-0032): does
`egress: direct` traffic still leave from this node's pool address?

Exposes /metrics (Prometheus text) and /healthz. Stdlib only, no CA bundle
needed (every probe is plain HTTP), no state outside this process.

The program ships as `apps/egress-canary/canary.py` and is mounted from the
ConfigMap at `/app/canary.py`; the ConfigMap's `data.canary.py` block is generated
from this file by `scripts/embeddedpy.py --write`. A canary that needs its own
image, registry push and digest pin costs more to keep alive than the thing it
watches, which is why it is still a ConfigMap-mounted script (spec #206 / ADR-0025).

WHAT IT MEASURES. Two facts, every INTERVAL_SECONDS:
  · the exit IP an internet echo sees for THIS pod — the pod carries
    `home-ops.internal/egress: direct`, so Cilium should be sending it out
    through the node it runs on and SNATing it to that node's pool address
    (192.168.9.80 / .81 / .82, one per node — ADR-0032);
  · the direct-path WAN address, read from the router's natmap JSON (the same
    endpoint hath's natmap-sync uses, over the LAN, no credentials).
`egress_canary_exit_is_direct` is 1 exactly when those agree. They agree only
when the router matched the packet's source against its direct pool
(`sip(<pool>) -> direct` over `egress_pool` in terraform/variables.tf, in the
router repo), i.e. when the packet really left from a pool address — so the
series answers "is this node's direct egress still in effect?", which is the one
thing ADR-0025 says must be alerted rather than discovered.

WHY THE COMPARISON AND NOT THE LITERAL .8x. A pool address is a LAN address;
an internet echo can never return it. What it returns is the WAN address of
whichever path was taken — the home line for DIRECT, the VPS for the proxy —
and all three pool addresses share the one PPPoE link, so from outside they
are indistinguishable. Comparing against a literal address would also make
this canary fail on every reschedule, now that the address follows the pod
(ADR-0032, "What a future reader would otherwise break" 6).
What this series records as a leak is a gated pod leaving from OUTSIDE the
pool: no policy for its node, or its node's address missing — then it
masquerades to the node IP, stops matching the pool rule and is PROXIED, so
the observed IP becomes the VPS's while the natmap baseline stays the home
line. Losing a whole node is not that shape: its gated pods lose egress
entirely, which is a different signal and a different rule (#263).

`egress_canary_exit_absent` is that rule's fact (#263, ADR-0032 D5/D7): 1
when the last cycle fetched NO exit IP at all — every echo host failed — 0
after any successful fetch, direct or not. It exists because a DROP freezes
`exit_is_direct` at its last value (likely 1), so the 2026-11-16 black hole
looked exactly like health to the old gauge: "cannot leave at all" is a fact
in its own right, not a frozen verdict. The natmap side is deliberately not
part of it — a dead router blinds the COMPARISON while the exit stays
observable, so absence is an echo-side fact alone.

THE ECHO HOSTS ARE US-HOSTED ON PURPOSE. A China-hosted echo (ipw.cn and
friends) would be matched by the router's China-direct rule even for a node-IP
source, and the canary would report "direct" while the pool was dead — a canary
that cannot fail is worse than none. Hosts called out here
must stay on the non-CN side of the routing table, and must speak plain HTTP:
`library/python:*-alpine` ships no CA bundle, and this probe has no business
needing one.

Liveness is separate from correctness: a probe CYCLE in which every echo
host fails (a single host failing while another answers changes nothing)
bumps `egress_canary_failures_total`, sets `egress_canary_exit_absent`
(named in minutes by VMRule EgressCanaryNoEgress) and lets
`egress_canary_last_success_timestamp_seconds` age (VMRule EgressCanaryBlind,
the 15-minute escalation), but it never restarts the pod — a restart would
erase the very evidence someone is looking for.
"""
import http.server
import ipaddress
import json
import os
import threading
import time
import urllib.request
from typing import Callable

USER_AGENT = "home-ops-egress-canary"


def parse_ip(text: str) -> str | None:
    """First IPv4 address in `text`; the echo endpoints answer a bare IP,
    some of them with a trailing newline or HTML around it."""
    for token in text.replace("<", " ").replace(">", " ").split():
        try:
            return str(ipaddress.IPv4Address(token.strip()))
        except ValueError:
            continue
    return None


class HttpFetcher:
    """Production plain-HTTP GET adapter for echo endpoints and router natmap JSON."""

    def __init__(self, timeout: float = 10.0):
        self.timeout = timeout

    def __call__(self, url: str) -> str:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.read(4096).decode("utf-8", "replace").strip()


class EgressCanary:
    """Direct-egress probe state machine behind injected HTTP fetch and clock seams."""

    def __init__(
        self,
        echo_urls: list[str] | tuple[str, ...],
        natmap_url: str = "",
        *,
        fetch_fn: Callable[[str], str],
        clock: Callable[[], float] = time.time,
        log_fn: Callable[[str], None] = lambda msg: print(msg, flush=True),
    ):
        self.echo_urls = tuple(echo_urls)
        self.natmap_url = natmap_url
        self._fetch = fetch_fn
        self._clock = clock
        self._log = log_fn
        self._lock = threading.Lock()
        self._state: dict[str, object] = {
            "observed": None,     # exit IP as the internet echo saw it
            "direct": None,       # direct-path WAN IP (natmap baseline)
            "is_direct": None,    # 1/0, None while either side is unknown
            "exit_absent": None,  # 1/0, None until the first cycle completes
            "checks": 0,
            "failures": 0,
            "last_success": 0.0,
        }

    def state_snapshot(self) -> dict[str, object]:
        with self._lock:
            return dict(self._state)

    def probe_once(self) -> dict[str, object]:
        observed = None
        for url in self.echo_urls:
            try:
                observed = parse_ip(self._fetch(url))
            except Exception as exc:  # noqa: BLE001 - any failure = try the next echo
                self._log(f"echo {url}: {exc}")
                observed = None
            if observed:
                break

        direct = None
        if self.natmap_url:
            try:
                direct = parse_ip(json.loads(self._fetch(self.natmap_url)).get("ip") or "")
            except Exception as exc:  # noqa: BLE001 - a blind baseline is its own alert
                self._log(f"natmap {self.natmap_url}: {exc}")

        with self._lock:
            self._state["checks"] = int(self._state["checks"]) + 1  # type: ignore[arg-type]
            if observed is None:
                self._state["failures"] = int(self._state["failures"]) + 1  # type: ignore[arg-type]
                self._state["exit_absent"] = 1
                return dict(self._state)
            self._state["exit_absent"] = 0
            self._state["last_success"] = self._clock()
            self._state["observed"] = observed
            if direct:
                self._state["direct"] = direct
            if observed and self._state["direct"]:
                self._state["is_direct"] = 1 if observed == self._state["direct"] else 0
            return dict(self._state)

    def render_metrics(self) -> str:
        s = self.state_snapshot()
        lines = [
            "# HELP egress_canary_exit_is_direct 1 when the exit IP equals the direct-path WAN IP",
            "# TYPE egress_canary_exit_is_direct gauge",
        ]
        if s["is_direct"] is not None:
            lines.append(f"egress_canary_exit_is_direct {s['is_direct']}")
        lines += [
            "# HELP egress_canary_exit_absent 1 when the last cycle fetched no exit IP at all",
            "# TYPE egress_canary_exit_absent gauge",
        ]
        if s["exit_absent"] is not None:
            lines.append(f"egress_canary_exit_absent {s['exit_absent']}")
        lines += [
            "# HELP egress_canary_exit_ip_info Exit IP as an internet echo saw it",
            "# TYPE egress_canary_exit_ip_info gauge",
        ]
        if s["observed"]:
            lines.append(f'egress_canary_exit_ip_info{{ip="{s["observed"]}"}} 1')
        lines += [
            "# HELP egress_canary_direct_ip_info Direct-path WAN IP (router natmap baseline)",
            "# TYPE egress_canary_direct_ip_info gauge",
        ]
        if s["direct"]:
            lines.append(f'egress_canary_direct_ip_info{{ip="{s["direct"]}"}} 1')
        lines += [
            "# HELP egress_canary_checks_total Probe rounds attempted",
            "# TYPE egress_canary_checks_total counter",
            f"egress_canary_checks_total {s['checks']}",
            "# HELP egress_canary_failures_total Probe rounds that learned nothing",
            "# TYPE egress_canary_failures_total counter",
            f"egress_canary_failures_total {s['failures']}",
            "# HELP egress_canary_last_success_timestamp_seconds Last round that observed an exit IP",
            "# TYPE egress_canary_last_success_timestamp_seconds gauge",
            f"egress_canary_last_success_timestamp_seconds {float(s['last_success']):.0f}",  # type: ignore[arg-type]
        ]
        return "\n".join(lines) + "\n"


def make_handler(canary: EgressCanary) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's contract
            path = self.path.split("?", 1)[0]
            if path == "/metrics":
                body = canary.render_metrics().encode()
                ctype = "text/plain; version=0.0.4; charset=utf-8"
            elif path == "/healthz":
                body = b"ok\n"
                ctype = "text/plain; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # keep stdout for probe failures only
            pass

    return Handler


def main() -> None:
    echo_urls = [
        u.strip()
        for u in os.environ.get("ECHO_URLS", "http://api.ipify.org").split(",")
        if u.strip()
    ]
    natmap_url = os.environ.get("NATMAP_URL", "")
    interval = float(os.environ.get("INTERVAL_SECONDS", "60"))
    timeout = float(os.environ.get("FETCH_TIMEOUT_SECONDS", "10"))
    listen_addr, listen_port = os.environ.get("LISTEN_ADDR", "0.0.0.0:9113").rsplit(":", 1)

    canary = EgressCanary(
        echo_urls=echo_urls,
        natmap_url=natmap_url,
        fetch_fn=HttpFetcher(timeout=timeout),
    )

    def loop() -> None:
        while True:
            canary.probe_once()
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True).start()
    server = http.server.ThreadingHTTPServer((listen_addr, int(listen_port)), make_handler(canary))
    print(f"egress-canary listening on {listen_addr}:{listen_port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
