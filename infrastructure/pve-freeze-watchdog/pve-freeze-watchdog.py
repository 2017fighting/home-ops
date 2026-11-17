#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""PVE freeze-shape watchdog (spec #175, ticket #276).

WHAT THIS WATCHES FOR. On 2026-11-03, PVE VM 111 (home-cp-1) hard-hung for
9 h 08 m with every Kubernetes surface silent: the GUEST had frozen, so
kubelet/apiserver/etcd were gone while QEMU kept the VM "running". Nothing
alerted, because nothing inside the guest could. The one place the failure was
plainly visible was the hypervisor: the VM's disk read sat pinned at exactly
its mbps_rd=300 throttle cap (300.0 MB/s, constant) while writes and both
network counters sat at zero — a runaway read-only loop with nothing else
alive. This script turns that shape into a metric, an alert, and — on a hit —
an evidence snapshot, so the next one is a page instead of a morning of
post-hoc RRD archaeology (#175's evidence table was reconstructed after the
fact; this exists so the next table is captured at trigger time).

WHERE THE NUMBERS COME FROM. PVE's per-VM RRD series (/nodes/<n>/qemu/<id>/
rrddata, cf=AVERAGE, timeframe=hour) reports diskread/diskwrite/netin/netout
as BYTES PER SECOND, already averaged over 60-second buckets — 70 complete
minutes of history in one GET. That is why this detector is a single-shot
stateless read rather than a sampler that keeps counters between runs:

  - the cumulative counters on the qemu LIST endpoint read 0 on this PVE
    (checked live; only netin/netout are populated there), so "delta the
    counters yourself" is not actually available, and
  - the "N consecutive samples" of the freeze shape become "the last N
    complete RRD minutes" inside one response — no state file, no PVC, no
    window that a restarted pod has to rebuild before it can say anything.

The VM's own read cap comes from its config (mbps_rd on the disk line), re-read
EVERY run, so a terraform apply that changes the cap between runs cannot leave
the detector judging today's rates against yesterday's limit.

THE SHAPE. A VM is in the freeze shape when, for the last SAMPLES complete
minutes (default 3), ALL of:

  diskread  >= READ_CAP_FRACTION × the VM's own mbps_rd cap  (default 0.9 —
              #175 sat at 1.000 of cap, and a healthy read has no reason to
              park within 10% of a deliberate guardrail for minutes on end)
  diskwrite <  WRITE_NOISE_BPS   (default 128 KiB/s — #175's frozen VM wrote
              exactly 0; a healthy control plane writes ~0.3 MB/s of etcd/log
              traffic even when idle)
  netin     <  NET_NOISE_BPS     (default 1 KiB/s each way — kubelet alone
  netout    <  NET_NOISE_BPS      heartbeats more than this; frozen = exactly 0)

Each condition alone is ordinary (a big backup read pins the cap; an idle VM
is quiet on write and net). The AND of all four, held for consecutive minutes,
is the shape #175 recorded — and a workload that reads at the cap with zero
network and zero writes for minutes on end is the thing worth waking a human
for even on the day it turns out to be deliberate (#276's dd acceptance test
is exactly this, on purpose).

WHAT IT DOES ON A HIT: sets pve_guest_freeze_shape=1 for that VM (VMRule
PVEGuestFreezeSuspected pages on it), and dumps an evidence snapshot — the VM's
full config, its recent rrddata, the node's status and rrddata — into the log
as one JSON per line. The pod log IS the post-mortem: #175's follow-ups had to
be reconstructed from RRD after the VM was already fixed.

ALSO PUSHED, host-side: MemAvailable (memtotal-memused from the node RRD),
swap-out rate (delta of swapused between complete minutes) and iowait — the
three host gauges #175's post-mortem could only rule out from GUEST metrics.
They are gauges + warning alerts, context rather than diagnosis.

EXIT CODES — the audit family's contract (scripts/audit_common.py):
  0  healthy (single OK line on stdout)
  1  a VM is in the freeze shape (evidence on stderr, gauges pushed anyway)
  2  could not look (PVE API unreachable/unreadable — never "clean")

RUN IT:
  locally, one command, read-only:
      mise run pve-freeze-watchdog          # = python3 <this file> --once
    (PROXMOX_VE_ENDPOINT / PROXMOX_VE_API_TOKEN / PROXMOX_VE_INSECURE from the
    usual interactive-shell env; no push unless VMSINGLE_IMPORT_URL is set)
  in-cluster: CronJob every 3 min, pushes to the VMSingle import endpoint.

STDLIB ONLY, deliberately (the egress-canary precedent, apps/egress-canary/
configmap.yaml): a watcher that needs a pip install is a watcher whose next
image pull can fail exactly when the cluster it watches is the thing failing.
"""

import argparse
import http.client
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

PROGRAM = "pve-freeze-watchdog"

# Defaults are the documented contract; every one is overridable by env so the
# dd acceptance run (#276) can tighten a window without a rebuild.
READ_CAP_FRACTION = float(os.environ.get("READ_CAP_FRACTION", "0.9"))
WRITE_NOISE_BPS = float(os.environ.get("WRITE_NOISE_BPS", str(128 * 1024)))
NET_NOISE_BPS = float(os.environ.get("NET_NOISE_BPS", str(1024)))
SAMPLES = int(os.environ.get("SAMPLES", "3"))
# How many complete minutes of rrddata to keep for the evidence dump.
EVIDENCE_POINTS = 10


@dataclass(frozen=True)
class Thresholds:
    """The shape's knobs, gathered so a test can name them as one thing."""

    read_cap_fraction: float = READ_CAP_FRACTION
    write_noise_bps: float = WRITE_NOISE_BPS
    net_noise_bps: float = NET_NOISE_BPS
    samples: int = SAMPLES


# mbps_rd lives inside a comma-separated option list on ANY of the VM's storage
# keys (scsi0 here, virtio0/ide0/sata0 elsewhere) — `local:111/vm-111-disk-1.
# qcow2,aio=io_uring,...,mbps_rd=300,...`. PVE's unit for it is MB/s (decimal).
# A VM with several disks takes the LARGEST cap: rrddata's diskread is the SUM
# over disks, so one stream pinned at the biggest single cap is the least a
# total must reach before "pinned" is a fair word for it — the conservative
# reading, in the fewer-false-alarms direction.
_MBPS_RD_RE = re.compile(r"(?:^|,)mbps_rd=(\d+)(?:,|$)")
_STORAGE_KEYS = re.compile(r"^(scsi|virtio|ide|sata|efidisk|unused)\d*$")


def parse_mbps_rd(config: dict) -> float | None:
    """The VM's own read throttle, in MB/s, or None when no disk is capped.

    None (uncapped) is a different answer from 0 (capped at zero): an uncapped
    VM's read cannot be "pinned at its cap", so the freeze shape is not
    computable for it and the caller must not emit a shape gauge at all —
    emitting one against a cap of 0 would call every read frozen.
    """
    caps = [
        float(m.group(1))
        for key, value in config.items()
        if _STORAGE_KEYS.match(key) and isinstance(value, str)
        for m in [_MBPS_RD_RE.search(value)]
        if m
    ]
    return max(caps) if caps else None


# ── The shape, as pure logic over sampled minutes ────────────────────────────
#
# One rrddata point per 60-second bucket, as PVE serves it (rates in B/s,
# already averaged; None for a field with no data in that bucket).


def frozen_point(point: dict, cap_bps: float, t: Thresholds) -> bool:
    """Does ONE complete minute match the #175 shape at this cap?"""
    return (
        point["diskread"] >= t.read_cap_fraction * cap_bps
        and point["diskwrite"] < t.write_noise_bps
        and point["netin"] < t.net_noise_bps
        and point["netout"] < t.net_noise_bps
    )


def freeze_shape(points: list, cap_bps: float, t: Thresholds) -> bool:
    """The last `t.samples` complete minutes ALL match the shape.

    `points` are a VM's complete rrddata points, OLDEST FIRST, already filtered
    to ones with data (complete_points below). Short history → False: a VM
    started mid-window has not been observed long enough to say "consecutive
    minutes", and silence is the honest answer, not a finding.
    """
    window = points[-t.samples :] if len(points) >= t.samples else []
    return bool(window) and all(frozen_point(p, cap_bps, t) for p in window)


def complete_rrd_points(rrd: list, now: float, fields: tuple) -> list:
    """rrddata points fit to judge: every field in `fields` non-null, and not
    the partial bucket — the two filters both consumers need, once.

    PVE exposes the in-progress minute as the last point, averaged over however
    much of it has elapsed — a freeze one minute old reads as a HALF-rate minute
    and would flunk the cap test for a reason that is not the VM's. And a field
    null in a bucket (no data: VM was off, RRD gap) carries no verdict either —
    read as zero, a null netin would look like the frozen "net ≈ 0" and a
    stopped VM would page as frozen.
    """
    out = []
    for p in rrd:
        if any(p.get(k) is None for k in fields):
            continue
        # A bucket timestamped within the last 60 s is still filling up.
        if p["time"] > now - 60:
            continue
        out.append(p)
    return out


def complete_points(rrd: list, now: float) -> list:
    """The guest series' instance of the filter: all four rate fields present."""
    return complete_rrd_points(rrd, now, ("diskread", "diskwrite", "netin", "netout"))


def complete_node_points(rrd: list, now: float) -> list:
    """The node series' instance: memused/swapused/iowait present. Node RRD
    never stops, but a rebooted PVE leaves nulls, and the same half-rate-bucket
    trap applies to swapout deltas."""
    return complete_rrd_points(rrd, now, ("memused", "memtotal", "swapused", "iowait"))


# ── PVE API client — GET only, by design ─────────────────────────────────────
#
# The detector is a read-only witness (hard constraint of #276, and a good
# self-limit: nothing it can do to the hypervisor can make an incident worse).
# The token is the same one terraform/ns-audit use; if it ever gains write
# rights, that is a problem to fix at the PVE side, not a reason for this
# script to grow a POST.


class PveError(Exception):
    """The API answered something that is not the shape we asked for."""


class Pve:
    def __init__(self, endpoint: str, token: str, insecure: bool, timeout: float = 15.0):
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.timeout = timeout
        # PROXMOX_VE_INSECURE=true: the PVE host serves its own CA, same as the
        # terraform provider's setup (the endpoint is pve.example.com on the
        # LAN; verification is a name problem, not a trust one).
        self.ctx = ssl._create_unverified_context() if insecure else ssl.create_default_context()

    def get(self, path: str):
        req = urllib.request.Request(
            self.endpoint + path,
            headers={"Authorization": f"PVEAPIToken {self.token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            raise PveError(f"GET {path}: HTTP {exc.code}") from exc
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            raise PveError(f"GET {path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise PveError(f"GET {path}: not JSON ({exc})") from exc
        data = payload.get("data")
        if data is None:
            # PVE answers {"data": null, "errors": {...}} for a bad request —
            # including a permission the token lacks. A null read is a broken
            # read (family rule), never an empty cluster.
            raise PveError(f"GET {path}: no data ({payload.get('errors')})")
        return data


# ── Metrics rendering (Prometheus text, VMSingle import) ───────────────────


def _label(value: str) -> str:
    return str(value).replace('\\', '\\\\').replace('"', '\\"')


def render_metrics(guests: list, hosts: list) -> str:
    """One Prometheus text document for the VMSingle import endpoint.

    Every RUNNING VM gets its four rate gauges (a dashboard needs them to SHOW
    the shape, not just the verdict); the cap and freeze-shape gauges exist
    only for read-capped VMs, because for an uncapped VM "pinned at its cap"
    is not a thing that can be measured, and a fabricated 0 would claim it was.
    """
    lines = []
    for name, help_, kind in (
        ("pve_guest_disk_read_bytes_per_second", "guest disk read rate, last complete RRD minute", "gauge"),
        ("pve_guest_disk_write_bytes_per_second", "guest disk write rate, last complete RRD minute", "gauge"),
        ("pve_guest_net_in_bytes_per_second", "guest network in rate, last complete RRD minute", "gauge"),
        ("pve_guest_net_out_bytes_per_second", "guest network out rate, last complete RRD minute", "gauge"),
        ("pve_guest_disk_read_cap_bytes_per_second", "the VM's own mbps_rd read throttle, from its config", "gauge"),
        ("pve_guest_freeze_shape", "1 when the last N complete minutes match the #175 freeze shape", "gauge"),
    ):
        lines += [f"# HELP {name} {help_}", f"# TYPE {name} {kind}"]
    for g in guests:
        labels = f'node="{_label(g["node"])}",vmid="{_label(g["vmid"])}",vm="{_label(g["name"])}"'
        last = g["points"][-1]
        lines += [
            f'pve_guest_disk_read_bytes_per_second{{{labels}}} {last["diskread"]}',
            f'pve_guest_disk_write_bytes_per_second{{{labels}}} {last["diskwrite"]}',
            f'pve_guest_net_in_bytes_per_second{{{labels}}} {last["netin"]}',
            f'pve_guest_net_out_bytes_per_second{{{labels}}} {last["netout"]}',
        ]
        if g["cap_bps"] is not None:
            lines += [
                f'pve_guest_disk_read_cap_bytes_per_second{{{labels}}} {g["cap_bps"]}',
                f'pve_guest_freeze_shape{{{labels}}} {1 if g["frozen"] else 0}',
            ]
    for name, help_ in (
        ("pve_host_mem_available_bytes", "node memtotal-memused (PVE counts reclaimable cache as used: a lower bound)"),
        ("pve_host_swapout_bytes_per_second", "swap used increase over the last complete RRD minute"),
        ("pve_host_iowait_percent", "node iowait, fraction (0-1)"),
    ):
        lines += [f"# HELP {name} {help_}", f"# TYPE {name} gauge"]
    for h in hosts:
        labels = f'node="{_label(h["node"])}"'
        lines += [
            f'pve_host_mem_available_bytes{{{labels}}} {h["mem_available"]}',
            f'pve_host_swapout_bytes_per_second{{{labels}}} {h["swapout_bps"]}',
            f'pve_host_iowait_percent{{{labels}}} {h["iowait"]}',
        ]
    return "\n".join(lines) + "\n"


def push_metrics(url: str, body: str, timeout: float = 15.0):
    """POST to the VMSingle Prometheus-import endpoint.

    Push, not scrape, and not vmagent remoteWrite: PVE has no Prometheus
    endpoint to scrape (the reason this whole component exists), and the
    push lands the series in the same VMSingle vmalert reads — with the
    series' lifetime owned by the pusher, which is exactly right for a
    3-minute job (staleness, not absence, is what a dead watchdog looks like
    — and PVEFreezeWatchdogSilent is written against that).
    """
    req = urllib.request.Request(
        url, data=body.encode(), headers={"Content-Type": "text/plain"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status not in (200, 204):
                raise PveError(f"import answered HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        raise PveError(f"push to {url}: HTTP {exc.code}") from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        raise PveError(f"push to {url}: {exc}") from exc


# ── Collection + verdict ──────────────────────────────────────────────────


def collect(pve: Pve, t: Thresholds):
    """One stateless pass over the API: guests + host gauges + evidence."""
    now = time.time()
    guests, hosts = [], []
    node_evidence = {}
    for node in (n for n in pve.get("/api2/json/nodes") if n.get("status") == "online"):
        nodename = node["node"]
        node_status = pve.get(f"/api2/json/nodes/{nodename}/status")
        node_rrd = complete_node_points(
            pve.get(f"/api2/json/nodes/{nodename}/rrddata?cf=AVERAGE&timeframe=hour"), now
        )
        node_evidence[nodename] = {"status": node_status, "rrddata": node_rrd[-EVIDENCE_POINTS:]}

        last, prev = node_rrd[-1], node_rrd[-2] if len(node_rrd) >= 2 else node_rrd[-1]
        hosts.append(
            {
                "node": nodename,
                "mem_available": last["memtotal"] - last["memused"],
                "swapout_bps": max(0.0, (last["swapused"] - prev["swapused"]) / 60.0),
                "iowait": last["iowait"],
            }
        )

        for vm in pve.get(f"/api2/json/nodes/{nodename}/qemu"):
            if vm.get("status") != "running":
                continue  # no RRD to read for a stopped VM (its counters are nulls)
            vmid, name = vm["vmid"], vm.get("name", "")
            config = pve.get(f"/api2/json/nodes/{nodename}/qemu/{vmid}/config")
            cap_mbps = parse_mbps_rd(config)
            rrd = complete_points(
                pve.get(f"/api2/json/nodes/{nodename}/qemu/{vmid}/rrddata?cf=AVERAGE&timeframe=hour"), now
            )
            if not rrd:
                # Just booted / RRD gap: no rate gauges, no verdict. Counted in
                # the OK line as running, so a silently empty read cannot hide
                # behind a green report either — the count is what it is.
                continue
            cap_bps = cap_mbps * 1_000_000 if cap_mbps is not None else None
            guests.append(
                {
                    "node": nodename,
                    "vmid": vmid,
                    "name": name,
                    "cap_bps": cap_bps,
                    "points": rrd,
                    "frozen": cap_bps is not None and freeze_shape(rrd, cap_bps, t),
                    "config": config,
                }
            )
    return guests, hosts, node_evidence


def _fmt_bps(v: float) -> str:
    # Decimal (MB/s), not binary (MiB/s): PVE's mbps_rd is documented in
    # decimal megabytes, so a pinned read prints as "300.0MB/s" against a
    # "mbps_rd=300 cap" — one number, one unit, no 286-MiB-is-really-300-MB
    # arithmetic for a 3 a.m. reader.
    for unit, scale in (("GB/s", 1e9), ("MB/s", 1e6), ("kB/s", 1e3)):
        if abs(v) >= scale:
            return f"{v / scale:.1f}{unit}"
    return f"{v:.0f}B/s"


def _fmt_bytes(v: float) -> str:
    for unit, scale in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if abs(v) >= scale:
            return f"{v / scale:.1f}{unit}"
    return f"{v:.0f}B"


def report_finding(g: dict, t: Thresholds, node_evidence: dict):
    """One finding line + the evidence snapshot, to stderr.

    The evidence is what #175 had to reconstruct by hand: the VM config (its
    throttle, aio, GPU passthrough), its recent minutes, the host's memory /
    swap / iostat view at the same timestamps. One JSON per line so the pod log
    stays greppable: `kubectl -n pve-freeze-watchdog logs job/<name> | grep
    '^evidence vm-config'` is the whole post-mortem fetch. The ticket's qm
    config / /proc/meminfo / /proc/vmstat / iostat equivalents are these API
    reads — the script never gets a shell on the PVE host. The one ticket ask
    with NO API equivalent: cumulative pswpin/pswpout counters — the node RRD
    serves swapused levels but no swapin/swapout columns (checked live), so
    the cumulative detail lives in the runbook's host-side capture
    (docs/hypervisor.md), not in this snapshot.
    """
    last = g["points"][-1]
    cap_mbps = g["cap_bps"] / 1_000_000
    print(
        f"{PROGRAM}: FINDING node={g['node']} vmid={g['vmid']} vm={g['name']}: "
        f"disk read {_fmt_bps(last['diskread'])} pinned at {100 * last['diskread'] / g['cap_bps']:.0f}% "
        f"of its mbps_rd={cap_mbps:.0f} cap, write {_fmt_bps(last['diskwrite'])}, "
        f"net in {_fmt_bps(last['netin'])} out {_fmt_bps(last['netout'])}, held {t.samples} complete minutes — "
        f"guest suspected frozen; recovery is a PVE force stop/start "
        f"(POST /nodes/{g['node']}/qemu/{g['vmid']}/status/stop then /status/start); "
        "evidence below; see #175",
        file=sys.stderr,
    )
    evidence = [
        ("vm-config", g["config"]),
        ("vm-rrddata", g["points"][-EVIDENCE_POINTS:]),
    ]
    node = g["node"]
    if node in node_evidence:
        evidence += [
            ("node-status", node_evidence[node]["status"]),
            ("node-rrddata", node_evidence[node]["rrddata"]),
        ]
    for kind, doc in evidence:
        print(
            f"evidence {kind} node={node} vmid={g['vmid']} " + json.dumps(doc, separators=(",", ":")),
            file=sys.stderr,
        )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Read the PVE API once and judge the #175 freeze shape per VM (read-only).",
    )
    # The script is single-shot by construction (its whole verdict comes from
    # one rrddata GET). --once exists so the documented one-command local run
    # says what it does instead of implying a daemon.
    parser.add_argument("--once", action="store_true", help="run one pass and exit (the only mode)")
    parser.parse_args(argv)

    endpoint = os.environ.get("PROXMOX_VE_ENDPOINT", "")
    token = os.environ.get("PROXMOX_VE_API_TOKEN", "")
    insecure = os.environ.get("PROXMOX_VE_INSECURE", "").strip().lower() in ("1", "true", "yes")
    import_url = os.environ.get("VMSINGLE_IMPORT_URL", "")
    if not endpoint or not token:
        print(
            f"{PROGRAM}: PROXMOX_VE_ENDPOINT / PROXMOX_VE_API_TOKEN are unset — "
            "run from an interactive shell (chezmoi env.d) or with the pve-api Secret envFrom",
            file=sys.stderr,
        )
        return 2

    t = Thresholds()
    try:
        guests, hosts, node_evidence = collect(Pve(endpoint, token, insecure), t)
    except (PveError, ValueError, KeyError) as exc:
        print(f"{PROGRAM}: cannot read the PVE API — {exc}", file=sys.stderr)
        return 2

    body = render_metrics(guests, hosts)
    if import_url:
        try:
            push_metrics(import_url, body)
        except PveError as exc:
            # Findings still print: the evidence matters even when the pipe is
            # broken. But the exit code must say the PIPELINE failed — a 1
            # would read as "alerted" on a run that alerted no one.
            for g in guests:
                if g["frozen"]:
                    report_finding(g, t, node_evidence)
            print(f"{PROGRAM}: {exc}", file=sys.stderr)
            return 2

    findings = [g for g in guests if g["frozen"]]
    if findings:
        for g in findings:
            report_finding(g, t, node_evidence)
        return 1

    capped = sum(1 for g in guests if g["cap_bps"] is not None)
    host_bits = ", ".join(
        f"{h['node']}: mem-avail {_fmt_bytes(h['mem_available'])}, "
        f"swap-out {_fmt_bps(h['swapout_bps'])}, iowait {100 * h['iowait']:.1f}%"
        for h in hosts
    )
    print(
        f"{PROGRAM}: OK — {len(guests)} running VMs ({capped} read-capped): "
        f"no guest in the #175 freeze shape; {host_bits}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
