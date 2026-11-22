#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Tests for the PVE freeze-shape watchdog (infrastructure/pve-freeze-watchdog/).

Two seams, both offline — same posture as scripts/tests/test_audits.py, whose
header explains the family's rule: a live run proves the day it ran, while these
pin the surface that a live run can never keep honest on its own.

SEAM 1 — THE SHAPE, AS PURE LOGIC. The detector's whole reason to exist is one
judgement: "these sampled rates are the #175 freeze shape". That judgement is a
function of numbers, so it is tested as one — against the numbers #175 actually
recorded (read pinned at the mbps_rd cap, write and network at zero) plus the
neighbouring shapes it must NOT match (healthy VM, read-pinned-but-talking,
stale cap after a terraform edit). None of that needs a PVE, which is the point:
the next refactor of the HTTP client must not be able to move the verdict.

SEAM 2 — THE CLI CONTRACT, AGAINST A STUBBED PVE API. The detector's public
interface is the audit family's three-code contract (0 healthy / 1 finding /
2 could not look), the single OK line on stdout, and — the part this component
adds to the family — the evidence snapshot and the metrics push. The stub is an
in-process http.server speaking the five GET shapes the real API serves here
(nodes, the qemu list, one config, two rrddata endpoints), wired from the same
captured shapes the pure-logic cases use; the detector cannot tell it from the
real thing because the endpoint comes from PROXMOX_VE_ENDPOINT, which is exactly
how the real one arrives.

DELIBERATELY OUT OF SCOPE: whether the thresholds are the right ones (the #175
evidence table is the argument, and it is re-stated where the constants live),
and whether the live cluster is healthy (that is `mise run pve-freeze-watchdog`,
the one-command local run the ticket's acceptance names). What is not out of
scope is that a freeze is reported as a finding and not as a crash, and that a
broken read never reads as a clean run.

SEAM 3 — THE MANIFEST'S OWN BOUNDS. The two things the pod cannot state about
itself: how long a failed run survives, and whether that is compatible with the
alert it feeds. KubeJobFailed is SILENCED for this namespace (vmalertmanager-config,
2026-11-22 — a failed Job here is a record, not a page: PVEGuestFreezeSuspected and
PVEFreezeWatchdogSilent own the paging), so the TTL's job is now the EVIDENCE
window, not the alert's lifetime. It was the alert's lifetime before that: measured
2026-11-19, one transient exit 2 (a single `Errno -3 Try again`) held the page open
for 26 h on a healthy watchdog — and on 2026-11-21/22, after the chart's rule gained
`for: 15m`, a burst of three consecutive failures still mailed once it settled. The
assertion below is that history, pinned where it can be checked offline.

Usage: uv run --script scripts/tests/test_pve_freeze_watchdog.py   (also in validate.sh)
"""

import importlib.util
import json
import os
import subprocess
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

import yaml

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(TESTS_DIR))
COMPONENT = os.path.join(REPO, "infrastructure", "pve-freeze-watchdog")
SCRIPT = os.path.join(COMPONENT, "pve-freeze-watchdog.py")


def load_module():
    """The detector as a module, for the pure-logic seam.

    importlib rather than a package import: the script lives in its component
    directory (one source of truth, mounted into the pod by configMapGenerator),
    which is not a package and must not become one — Flux builds that directory.
    """
    spec = importlib.util.spec_from_file_location("pve_freeze_watchdog", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The scsi0 line of PVE VM 111 (home-cp-1), captured from the live API — the VM
# the #175 incident froze. It is the real string the cap parser runs against,
# not a cleaned-up sketch of one, because parsing PVE's comma-separated option
# soup is exactly where a tidy fixture would lie.
VM111_CONFIG = {
    "scsi0": "local:111/vm-111-disk-1.qcow2,aio=io_uring,backup=1,cache=writethrough,"
    "discard=ignore,iothread=0,mbps_rd=300,replicate=1,size=50G,ssd=0",
    "efidisk0": "local:111/vm-111-disk-0.qcow2,efitype=4m,pre-enrolled-keys=0,size=528K",
    "ide3": "local:iso/talos-v1.14.5-metal-amd64.iso,media=cdrom,size=355660K",
    "name": "home-cp-1",
    "memory": "15360",
}


class CapParsing(unittest.TestCase):
    """Reading a VM's own read throttle out of its disk config lines.

    The cap is the detector's baseline — "read pinned" only means something
    against the VM's OWN mbps_rd — and it arrives as an option inside a
    comma-separated storage string on whichever disk key the VM happens to use.
    """

    def setUp(self):
        self.wd = load_module()

    def test_the_incident_vm_s_cap_is_300(self):
        self.assertEqual(self.wd.parse_mbps_rd(VM111_CONFIG), 300.0)

    def test_an_uncapped_vm_has_no_cap(self):
        """No mbps_rd anywhere → None, never 0.

        0 would mean "capped at zero" and make every read look pinned; None
        means the shape is not computable for this VM, which is a different
        answer (and the reason the shape gauge does not exist for it).
        """
        uncapped = dict(VM111_CONFIG)
        uncapped["scsi0"] = VM111_CONFIG["scsi0"].replace(",mbps_rd=300", "")
        self.assertIsNone(self.wd.parse_mbps_rd(uncapped))

    def test_the_cap_is_found_whichever_disk_key_carries_it(self):
        moved = dict(VM111_CONFIG)
        moved["virtio0"] = moved.pop("scsi0")
        self.assertEqual(self.wd.parse_mbps_rd(moved), 300.0)


# ── The shape, as rrddata fixtures ─────────────────────────────────────────
#
# The #175 evidence table, as rrddata points: read pinned at exactly the
# mbps_rd=300 cap (300 MB/s decimal), write 0, net 0/0, three consecutive
# minutes. Built by a helper so the CLI-contract cases below can make windows
# of any length out of the same minutes — the frozen tail every case shares.


def minute(ts: float, read_bps: float, write_bps: float, netin: float, netout: float) -> dict:
    return {
        "time": ts,
        "diskread": read_bps,
        "diskwrite": write_bps,
        "netin": netin,
        "netout": netout,
        # fields the real response also carries; kept so the dict is the real
        # shape, not a sketch of it
        "cpu": 1.024,
        "maxcpu": 4,
        "mem": 12953660967,
        "maxmem": 16106127360,
    }


def frozen_minutes(ts: list) -> list:
    """Consecutive #175-shaped minutes at the timestamps given (ascending)."""
    return [minute(ts, 300_000_000.0, 0.0, 0.0, 0.0) for ts in ts]


def healthy_minutes(ts: list) -> list:
    """The same VM healthy: #175's BEFORE row (0.1 MB/s read, 0.3 MB/s write)
    plus the net rates a control plane cannot help producing (kubelet, etcd)."""
    return [minute(ts, 100_000.0, 300_000.0, 4_000_000.0, 3_500_000.0) for ts in ts]


class FreezeShape(unittest.TestCase):
    """The judgement this component exists to make, on #175's own numbers."""

    def setUp(self):
        self.wd = load_module()
        self.t = self.wd.Thresholds()
        # mbps_rd=300 → decimal MB/s, the unit PVE documents for the option.
        self.cap = 300.0 * 1_000_000

    def test_the_incident_shape_is_a_freeze(self):
        """read at cap, write 0, net 0 — three consecutive minutes: True."""
        ts = [1_794_894_000, 1_794_894_060, 1_794_894_120]
        self.assertTrue(self.wd.freeze_shape(frozen_minutes(ts), self.cap, self.t))

    def test_a_healthy_control_plane_is_not_a_freeze(self):
        """The BEFORE row of the #175 table must stay silent.

        Healthy reads sit ~0.03% of cap; the shape needs ≥90%. This is the
        guard that keeps the watchdog quiet on every ordinary day.
        """
        ts = [1_794_894_000, 1_794_894_060, 1_794_894_120]
        self.assertFalse(self.wd.freeze_shape(healthy_minutes(ts), self.cap, self.t))

    def test_read_pinned_but_still_talking_is_not_a_freeze(self):
        """The false-positive guard: a big LEGIT read (backup, image pull from
        a cached disk) pins the cap with write/net quiet — but a guest that is
        still answering its network is not frozen, and paging for it would
        teach the operator to ignore this alert. Net is the discriminator."""
        ts = [1_794_894_000, 1_794_894_060, 1_794_894_120]
        pinned_but_alive = [
            minute(t, 300_000_000.0, 0.0, 5_000_000.0, 2_000_000.0) for t in ts
        ]
        self.assertFalse(self.wd.freeze_shape(pinned_but_alive, self.cap, self.t))

    def test_pinned_read_with_writes_going_is_not_a_freeze(self):
        """The other half: a read-pinned guest that is still WRITING (a copy
        job, a scrub) is doing work, not spinning. #175's frozen VM wrote 0."""
        ts = [1_794_894_000, 1_794_894_060, 1_794_894_120]
        pinned_and_writing = [
            minute(t, 300_000_000.0, 20_000_000.0, 0.0, 0.0) for t in ts
        ]
        self.assertFalse(self.wd.freeze_shape(pinned_and_writing, self.cap, self.t))

    def test_two_minutes_then_health_is_not_three_consecutive(self):
        """`samples` is a real window, not a majority vote: a freeze that ENDED
        one minute before the read must not page — recovery already happened,
        and the resolved alert would arrive after the incident it names."""
        pts = frozen_minutes([1_794_894_000, 1_794_894_060])
        pts += healthy_minutes([1_794_894_120])
        self.assertFalse(self.wd.freeze_shape(pts, self.cap, self.t))

    def test_health_then_two_frozen_minutes_is_not_enough_either(self):
        """The window is the LAST N minutes — an old freeze plus recent health
        is health. (Freeze onset lands here first: the first fully-frozen
        bucket makes it 2-of-3, and the next run's window completes.)"""
        pts = healthy_minutes([1_794_894_000])
        pts += frozen_minutes([1_794_894_060, 1_794_894_120])
        self.assertFalse(self.wd.freeze_shape(pts, self.cap, self.t))

    def test_a_stale_cap_cannot_relabel_a_healthy_read_as_pinned(self):
        """The cap-changed-mid-window case: terraform bumps mbps_rd 300→500,
        the guest keeps reading at its old 300 MB/s pace. Against the OLD cap
        that is 100% pinned; against the cap the config re-read THIS run says,
        it is 60% — ordinary. The detector re-reads config every run for
        exactly this, and this test pins the arithmetic half of that promise."""
        new_cap = 500.0 * 1_000_000
        ts = [1_794_894_000, 1_794_894_060, 1_794_894_120]
        self.assertFalse(self.wd.freeze_shape(frozen_minutes(ts), new_cap, self.t))

    def test_short_history_is_silence_not_a_freeze(self):
        """Fewer complete minutes than `samples` → False (see freeze_shape)."""
        pts = frozen_minutes([1_794_894_000, 1_794_894_060])
        self.assertFalse(self.wd.freeze_shape(pts, self.cap, self.t))


class CompletePoints(unittest.TestCase):
    """Which rrddata minutes a verdict may be judged on."""

    def setUp(self):
        self.wd = load_module()

    def test_the_in_progress_bucket_is_dropped(self):
        """The freshest point is the filling-up minute: a freeze ONE minute
        old reads as a half-rate bucket here, and counting it would demand a
        4th minute of freeze before the first 3 count — silent extra latency
        that favours no one."""
        now = 1_794_894_270  # 30 s into the bucket stamped ...240
        pts = [
            minute(1_794_894_060, 300_000_000.0, 0, 0, 0),
            minute(1_794_894_120, 300_000_000.0, 0, 0, 0),
            minute(1_794_894_180, 300_000_000.0, 0, 0, 0),
            minute(1_794_894_240, 150_000_000.0, 0, 0, 0),  # half-elapsed
        ]
        kept = self.wd.complete_points(pts, now=now)
        self.assertEqual([p["time"] for p in kept], [1_794_894_060, 1_794_894_120, 1_794_894_180])
        # The shape must already be verdict-able on the complete minutes — the
        # partial bucket must not be needed for the window to fill.
        self.assertTrue(self.wd.freeze_shape(kept, 300_000_000.0, self.wd.Thresholds()))

    def test_null_fields_are_dropped_not_read_as_zero(self):
        """PVE emits null for a field with no data in a bucket (VM off, rrd
        gap). Read as zero, a null netin would look like the frozen "net ≈ 0"
        and a stopped VM would page as frozen — the null must be no verdict."""
        pts = [
            minute(1_794_894_060, 300_000_000.0, 0, 0, 0),
            {"time": 1_794_894_120, "diskread": None, "diskwrite": None, "netin": None, "netout": None},
            minute(1_794_894_180, 300_000_000.0, 0, 0, 0),
        ]
        kept = self.wd.complete_points(pts, now=1_794_894_300)
        self.assertEqual([p["time"] for p in kept], [1_794_894_060, 1_794_894_180])


# ── The CLI contract, against a stubbed PVE API ───────────────────────────
#
# The five GET shapes the real API serves here (captured live, 2026-12-16),
# served by an in-process http.server so the detector's whole public interface
# — exit code, single OK line, finding wording, evidence lines, push payload —
# is observable offline. Same posture as kubectl-stub.py: the double must be
# able to say "no fixture for that" so a path the tests never taught it cannot
# read as an empty cluster.


def vm_rrd(now: float, tail: list) -> list:
    """70 vm rrddata points ending in `tail`, at fresh minute timestamps.

    The real series carries an hour of history; the detector only ever reads
    the last few complete minutes, so the bulk is healthy filler and the tail
    is what each case is about.
    """
    filler = healthy_minutes(sorted(now - 60 * (i + len(tail) + 1) for i in range(67)))
    return filler + tail


def node_rrd(now: float) -> list:
    """Node rrddata: the live host's shape (memused ~60.9G of 67.2G, iowait
    ~1.2%, swap draining slowly) at fresh minute timestamps."""
    return [
        {
            "time": now - 60 * (i + 1),
            "memtotal": 67229257728,
            "memused": 60920098816 - 1000 * i,  # gently declining → swapout 0
            "swaptotal": 8589930496,
            "swapused": 6602105514.666666,
            "iowait": 0.0122564568827134,
            "cpu": 0.215225689079478,
            "maxcpu": 16,
            "loadavg": 3.886,
            "netin": 220598.1,
            "netout": 4115854.21666667,
            "roottotal": 493948329984,
            "rootused": 283946351274.667,
        }
        for i in range(70)
    ]


NODE_STATUS = {
    "memory": {"total": 67229257728, "used": 60907552768},
    "swap": {"total": 8589930496, "used": 6567896405, "free": 2022034091},
    "cpu": 0.203269685165081,
    "uptime": 1474298,
    "loadavg": ["4.69", "3.88", "3.72"],
    "kversion": "Linux 6.14.8-2-pve",
    "rootfs": {"total": 493948329984, "used": 283947073536, "free": 210001256448, "avail": 210001256448},
}


def qemu_list():
    """The live cluster's VM roster shape: three CP nodes + haos running, one
    stopped (stopped VMs are skipped — rrddata carries nothing for them)."""
    return [
        {"vmid": 102, "name": "haos", "status": "running", "uptime": 1474282},
        {"vmid": 111, "name": "home-cp-1", "status": "running", "uptime": 227382},
        {"vmid": 110, "name": "home-cp-0", "status": "running", "uptime": 17107},
        {"vmid": 101, "name": "openwrt-test", "status": "stopped", "uptime": 0},
    ]


def haos_config():
    """An UNCAPPED running VM (no mbps_rd anywhere on its disk line)."""
    return {
        "scsi0": "local:102/vm-102-disk-1.qcow2,iothread=1,size=32G",
        "name": "haos",
        "memory": 4096,
    }


def cp0_config():
    """home-cp-0's disk line — same cap as 111, for the multi-VM walk."""
    return dict(VM111_CONFIG, name="home-cp-0")


class StubPVE:
    """A one-case PVE API: serves the fixtures and records metric pushes.

    `routes` maps the path the detector will GET to a zero-arg builder, so
    timestamps are fresh at request time (the partial-bucket filter would drop
    a stale fixture's whole tail). The import endpoint is served only when the
    case provides `import_ok`; pushes are recorded for assertion either way.
    """

    def __init__(self, routes: dict, import_ok: bool = True):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's contract
                path = self.path.split("?", 1)[0]
                builder = routes.get(path)
                if builder is None:
                    body = json.dumps({"data": None, "errors": {path: "no fixture"}}).encode()
                    self.send_response(500)
                else:
                    body = json.dumps({"data": builder()}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):  # noqa: N802 - the VMSingle import endpoint
                length = int(self.headers.get("Content-Length", 0))
                outer.pushes.append(self.path + "\n" + self.rfile.read(length).decode())
                self.send_response(204 if import_ok else 503)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.pushes = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class CliContract(unittest.TestCase):
    """The detector's public interface, the audit family's three-code shape."""

    maxDiff = None

    def setUp(self):
        self.now = time.time()

    def run_watchdog(self, routes: dict, import_ok: bool = True, push: bool = True, endpoint=None):
        stub = StubPVE(routes, import_ok=import_ok)
        self.addCleanup(stub.stop)
        env = dict(os.environ)
        env["PROXMOX_VE_ENDPOINT"] = endpoint or f"http://127.0.0.1:{stub.port}"
        env["PROXMOX_VE_API_TOKEN"] = "audit@pve!fixture=00000000-0000-0000-0000-000000000000"
        if push:
            env["VMSINGLE_IMPORT_URL"] = f"http://127.0.0.1:{stub.port}/api/v1/import/prometheus"
        else:
            env.pop("VMSINGLE_IMPORT_URL", None)
        return subprocess.run(
            ["python3", SCRIPT, "--once"],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO,
            check=False,
            timeout=60,
        ), stub

    def routes(self, vm111_tail: list) -> dict:
        now = self.now
        return {
            "/api2/json/nodes": lambda: [{"node": "pve", "status": "online", "cpu": 0.20, "maxcpu": 16}],
            "/api2/json/nodes/pve/qemu": qemu_list,
            "/api2/json/nodes/pve/qemu/111/config": lambda: VM111_CONFIG,
            "/api2/json/nodes/pve/qemu/110/config": cp0_config,
            "/api2/json/nodes/pve/qemu/102/config": haos_config,
            "/api2/json/nodes/pve/qemu/111/rrddata": lambda: vm_rrd(now, vm111_tail),
            "/api2/json/nodes/pve/qemu/110/rrddata": lambda: vm_rrd(now, healthy_minutes([now - 180, now - 120, now - 60])),
            "/api2/json/nodes/pve/qemu/102/rrddata": lambda: vm_rrd(now, healthy_minutes([now - 180, now - 120, now - 60])),
            "/api2/json/nodes/pve/status": lambda: NODE_STATUS,
            "/api2/json/nodes/pve/rrddata": lambda: node_rrd(now),
        }

    def frozen_tail(self) -> list:
        """Three complete #175 minutes, then the filling-up bucket.

        An rrddata bucket stamped T covers [T, T+60): the one stamped `now` is
        still filling up and must be dropped by complete_points — the verdict
        has to come from the three minutes before it, so a freeze one minute
        old cannot be hidden by its own half-averaged bucket.
        """
        now = self.now
        tail = frozen_minutes([now - 240, now - 180, now - 120, now - 60, now])
        tail[-1]["diskread"] = 150_000_000.0  # half-elapsed: the filling-up minute
        return tail

    def healthy_tail(self) -> list:
        now = self.now
        return healthy_minutes([now - 240, now - 180, now - 120, now - 60])

    def test_a_healthy_cluster_exits_zero_with_a_single_ok_line(self):
        proc, _ = self.run_watchdog(self.routes(self.healthy_tail()))

        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, proc.stdout)
        self.assertTrue(lines[0].startswith("pve-freeze-watchdog: OK"), proc.stdout)

    def test_a_frozen_guest_exits_one_names_the_vm_and_snapshots_evidence(self):
        proc, _ = self.run_watchdog(self.routes(self.frozen_tail()))

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        self.assertIn("home-cp-1", proc.stderr)
        # The message must say the two things the ticket demands: what this is
        # (guest suspected frozen) and what recovery is (PVE force stop/start,
        # #175) — a reader at 3 a.m. must not need the issue tracker to act.
        self.assertIn("suspected frozen", proc.stderr)
        self.assertIn("force stop", proc.stderr)
        self.assertIn("#175", proc.stderr)
        # The evidence snapshot: the VM config and both rrddata series, one
        # JSON per line, greppable out of the pod log.
        self.assertIn("evidence vm-config", proc.stderr)
        self.assertIn("mbps_rd=300", proc.stderr)
        self.assertIn("evidence node-status", proc.stderr)

    def test_metrics_are_pushed_with_the_shape_gauge_per_capped_vm(self):
        """The push is how the alert fires — this pins what vmsingle receives.

        The frozen VM's gauge reads 1, the healthy capped VM's 0, and the
        UNCAPPED VM has no shape series at all (its shape is not computable,
        and a fake 0 would claim it was measured).
        """
        proc, stub = self.run_watchdog(self.routes(self.frozen_tail()))

        self.assertEqual(proc.returncode, 1, proc.stderr)
        body = "\n".join(stub.pushes)
        self.assertIn('pve_guest_freeze_shape{node="pve",vmid="111",vm="home-cp-1"} 1', body)
        self.assertIn('pve_guest_freeze_shape{node="pve",vmid="110",vm="home-cp-0"} 0', body)
        self.assertIn('pve_guest_disk_read_bytes_per_second{node="pve",vmid="111",vm="home-cp-1"}', body)
        self.assertNotIn('pve_guest_freeze_shape{node="pve",vmid="102"', body)
        # Host gauges ride the same push.
        self.assertIn('pve_host_mem_available_bytes{node="pve"}', body)

    def test_no_push_url_means_no_push_not_a_failure(self):
        """Local runs have no VMSingle to reach (ClusterIP); the run must stay
        a verdict about the CLUSTER, not about the push target."""
        proc, stub = self.run_watchdog(self.routes(self.healthy_tail()), push=False)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stub.pushes, [])

    def test_a_dead_api_is_exit_2_not_a_finding(self):
        """Could-not-look is never clean and never a detection (family rule).
        A refused connection is the whole case: no fixture can express it."""
        proc, _ = self.run_watchdog(self.routes(self.healthy_tail()), endpoint="http://127.0.0.1:9")

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "", "could-not-look must never print OK")
        self.assertTrue(proc.stderr.strip())
        self.assertTrue(proc.stderr.startswith("pve-freeze-watchdog: "), proc.stderr)

    def test_a_failed_read_is_exit_2_not_a_finding(self):
        """A 500 from one endpoint (here: a config the token cannot read) is a
        broken read — an unread VM has NOT been observed healthy."""
        routes = self.routes(self.healthy_tail())
        routes["/api2/json/nodes/pve/qemu/111/config"] = lambda: (_ for _ in ()).throw(RuntimeError("unreachable"))

        proc, _ = self.run_watchdog(routes)

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")

    def test_a_failed_push_is_exit_2_even_with_a_finding(self):
        """Precedence, pinned: finding found + push failed → 2. The page never
        went out, so the loud code is the one that says the pipeline is broken —
        a 1 would read as "alerted" on a run that alerted no one."""
        proc, _ = self.run_watchdog(self.routes(self.frozen_tail()), import_ok=False)

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("home-cp-1", proc.stderr)

    def test_missing_credentials_is_exit_2(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("PROXMOX_VE_")}
        proc = subprocess.run(
            ["python3", SCRIPT, "--once"], capture_output=True, text=True, env=env, cwd=REPO, check=False, timeout=60
        )

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")


class Manifest(unittest.TestCase):
    """The component's bounds, asserted where they live — in the YAML, before a cluster."""

    def test_a_failed_run_stops_paging_once_it_is_reaped(self):
        """A failed Job here is a RECORD, not a page: KubeJobFailed is silenced for this
        namespace in vmalertmanager-config (a finding pages via PVEGuestFreezeSuspected, a broken
        read or push via PVEFreezeWatchdogSilent), so the TTL sizes the EVIDENCE window. It WAS the
        alert's lifetime on 2026-11-19 (`for:` was absent then), when one transient exit 2 held the
        page 26 h on a watchdog whose next run was already green."""
        with open(os.path.join(COMPONENT, "cronjob.yaml"), encoding="utf-8") as fh:
            spec = next(doc for doc in yaml.safe_load_all(fh) if doc)["spec"]
        job_spec = spec["jobTemplate"]["spec"]
        self.assertIn("ttlSecondsAfterFinished", job_spec, "a failed Job must age out; the alert cannot")
        self.assertLessEqual(job_spec["ttlSecondsAfterFinished"], 3600)

    def test_a_zero_backoff_job_keeps_a_short_evidence_window(self):
        """The header's arithmetic, pinned: three failed pods ≈ 9 minutes of incident is the
        history this component asks for, and the schedule is every third minute — a retry
        (`backoffLimit`) would just re-log the same RRD."""
        with open(os.path.join(COMPONENT, "cronjob.yaml"), encoding="utf-8") as fh:
            spec = next(doc for doc in yaml.safe_load_all(fh) if doc)["spec"]
        self.assertEqual(spec["schedule"], "*/3 * * * *")
        self.assertEqual(spec["concurrencyPolicy"], "Forbid")
        self.assertEqual(spec["jobTemplate"]["spec"]["backoffLimit"], 0)
        self.assertLessEqual(spec["failedJobsHistoryLimit"], 3)
        self.assertLessEqual(spec["successfulJobsHistoryLimit"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
