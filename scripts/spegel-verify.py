#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Assert that peer image distribution is wired up on every node, and say so loudly (#239).

WHY THIS EXISTS. Peer distribution fails silently by design: a mirror miss falls back to the
upstream registry, so a node whose containerd has no mirror configured still pulls every image
it is asked for — just from the WAN. Nothing 5xx's, nothing goes NotReady, and the Spegel
DaemonSet reads 3/3 throughout. The one signal that existed before this script
(`SpegelMirrorStale`, infrastructure/monitoring/vmrule-spegel.yaml) waits 7 days by design,
because a genuinely quiet week is normal — so it cannot catch a config that vanished ten
minutes ago.

It did vanish, on 2026-11-13 (the ADR-0029 apply): `/etc/cri/conf.d/hosts` came back EMPTY on
all three nodes and the next pulls cost 8-15s over the WAN instead of 261ms from a peer. The
cause was not Spegel — see ADR-0027's second addendum, corrected — and the fix has two halves:
a mirror configuration Talos itself owns (so the directory stops being recreated empty), and
this check, which is what makes either shape *verifiable* rather than assumed.

WHAT IT ASSERTS, per node (nodes from the cluster API, read through the Talos machine API):

  1. /etc/cri/conf.d/hosts/_default/hosts.toml exists and names THIS node's endpoint
     (http://<that node's InternalIP>:30020). Naming a peer's address is as wrong as naming
     nothing: the pull would leave the node.
  2. /etc/cri/conf.d/cri.toml says discard_unpacked_layers = false (without it Spegel refuses
     to start — ADR-0027 C1) and config_path = '/etc/cri/conf.d/hosts' (without it containerd
     is reading some other directory and assertion 1 is about a file nothing uses).

and once, cluster-side: the Spegel DaemonSet is ready on every node it should be on. A node
with the config in place and no Spegel pod behind the NodePort falls back to the WAN just as
quietly, which is why the two halves share a check rather than a check each.

WHY NOT A VMRULE. Nothing in the cluster can read those files: the init container mounts that
directory, the long-running `registry` container deliberately does not (ADR-0027 D3, upstream
spegel#66). A metric would need a new DaemonSet exporting the contents of a host directory —
a workload to babysit, to answer a question `talosctl read` answers directly.

Usage:   mise run spegel-verify        (also the last step of `mise run tf-apply`)
Exit:    the family's 0/1/2 (scripts/audit_common.py), with this member's caveat: an empty node
         list is 2, and an unreadable node outranks a finding — the nodes that WERE read are
         still reported, but the run cannot be called clean.
Streams: `emit` splits them (scripts/audit_common.py): everything diagnostic on stderr except the
         single OK line, which is the only thing on stdout — so `mise run spegel-verify >
         /dev/null` still shows the report.
Tests:   scripts/tests/test_audits.py holds its CLI contract against stubbed kubectl and
         talosctl (`scripts/tests/talosctl-stub.py`), including the three answers that must
         stay distinct: clean, a node missing its config, and a node that could not be read.
"""

import subprocess
import sys
from dataclasses import dataclass

from audit_common import (
    AuditError,
    Outcome,
    Refusal,
    emit,
    kubectl_json,
    refuse_empty,
    run_cli,
)

PROGRAM = "spegel-verify"

SPEGEL_NAMESPACE = "spegel"
SPEGEL_DAEMONSET = "spegel"

# The mirror config Talos points containerd at (`config_path` in cri.toml, asserted below), and
# the wildcard directory every registry falls into when all registries are mirrored (ADR-0027
# D1). Whoever writes the file — Spegel's init container today, Talos from machine config once
# the native mirror lands — the assertion is the same, and it is about the file containerd
# actually consults.
CRI_CONFIG = "/etc/cri/conf.d/cri.toml"
MIRROR_DIR = "/etc/cri/conf.d/hosts"
HOSTS_FILE = f"{MIRROR_DIR}/_default/hosts.toml"
NODE_PORT = 30020

# The two facts cri.toml has to state for the assertion above to mean anything: the layers have
# to survive the unpack, and the directory being asserted has to be the one containerd reads.
CRI_NEEDLES = (
    ("discard_unpacked_layers", "false"),
    ("config_path", MIRROR_DIR),
)

# talosctl surfaces a missing file as an RPC error carrying the OS error. That is a finding
# (the config is gone); every other failure — a dial timeout, a bad endpoint, a certificate
# error — is "could not look", which is a different answer and must not be folded into one.
MISSING_FILE_MARKERS = ("no such file", "does not exist", "not found")

READ_TIMEOUT_SECONDS = 60


class Node:
    def __init__(self, name: str, address: str):
        self.name = name
        self.address = address


@dataclass(frozen=True)
class Assessment:
    """What the mirror audit found: node findings, the nodes it could not read, and the targets."""

    findings: tuple[str, ...]
    unreadable: tuple[str, ...]
    targets: tuple["Node", ...]


def nodes_from_items(items: list[dict]) -> list[Node] | Refusal:
    """Verified `Node` targets from `get nodes` items — total, so a broken read is a value."""
    found = []
    unaddressable = []
    for item in items:
        name = (item.get("metadata") or {}).get("name") or "?"
        address = next(
            (
                a.get("address")
                for a in (item.get("status") or {}).get("addresses") or []
                if a.get("type") == "InternalIP"
            ),
            None,
        )
        if address:
            found.append(Node(name, address))
        else:
            unaddressable.append(name)
    if unaddressable:
        return Refusal(
            reason=f"node(s) with no InternalIP: {', '.join(unaddressable)} — cannot verify them"
        )
    if not found:
        # Same rule as the rest of the family: an empty read is not a fact about the cluster.
        return refuse_empty("nodes")
    return found


def read(node: Node, path: str):
    """(text, missing, error) for one file on one node.

    Exactly one of `text` and the other two is set: a file that is there, a file that is not
    (a finding), or a node that could not be read (error string).
    """
    try:
        proc = subprocess.run(
            ["talosctl", "-n", node.address, "read", path],
            capture_output=True,
            text=True,
            check=False,
            timeout=READ_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as err:
        raise AuditError("talosctl not found in PATH — run 'mise install'") from err
    except subprocess.TimeoutExpired:
        return None, False, f"talosctl read timed out after {READ_TIMEOUT_SECONDS}s"

    if proc.returncode == 0:
        return proc.stdout, False, None

    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    first = detail[0] if detail else f"exit {proc.returncode}"
    if any(marker in first.lower() for marker in MISSING_FILE_MARKERS):
        return None, True, None
    return None, False, first


def mirror_findings(node: Node, *, read_fn=read) -> tuple[list[str], list[str]]:
    """(findings, could_not_look) for the two file assertions on one node."""
    findings = []
    unreadable = []

    text, missing, error = read_fn(node, HOSTS_FILE)
    endpoint = f"http://{node.address}:{NODE_PORT}"
    if missing:
        findings.append(f"{node.name}: {HOSTS_FILE} is missing — this node has no mirror")
    elif error:
        unreadable.append(f"{node.name}: cannot read {HOSTS_FILE}: {error}")
    elif endpoint not in text:
        # Either nothing is configured or the endpoint names a peer. Both send the pull away
        # from this node, which is the property being verified, so they are one finding.
        findings.append(
            f"{node.name}: {HOSTS_FILE} does not name {endpoint} (mirror target is wrong or absent)"
        )

    text, missing, error = read_fn(node, CRI_CONFIG)
    if missing:
        findings.append(f"{node.name}: {CRI_CONFIG} is missing — no CRI config at all")
    elif error:
        unreadable.append(f"{node.name}: cannot read {CRI_CONFIG}: {error}")
    else:
        for key, want in CRI_NEEDLES:
            line = next((ln.strip() for ln in text.splitlines() if key in ln and not ln.strip().startswith("#")), None)
            if line is None:
                findings.append(f"{node.name}: {CRI_CONFIG} has no {key} (expected {want})")
            elif want not in line:
                findings.append(f"{node.name}: {CRI_CONFIG} sets {line} (expected {key} = {want})")

    return findings, unreadable


def daemonset_findings(data: dict) -> list[str] | Refusal:
    """Findings from the Spegel DaemonSet's readiness, or a `Refusal` when it proves nothing.

    Absence is a finding, not "could not look": this DaemonSet is declared in
    infrastructure/spegel/, so an API that answers without it is reporting drift — the same
    judgement ADR-0016 makes about an undeclared namespace (declared here, missing there).
    """
    daemonset = next(
        (
            item
            for item in data.get("items") or []
            if (item.get("metadata") or {}).get("name") == SPEGEL_DAEMONSET
        ),
        None,
    )
    if daemonset is None:
        return [f"{SPEGEL_NAMESPACE}/{SPEGEL_DAEMONSET}: no such DaemonSet — peer distribution is not deployed"]

    status = daemonset.get("status") or {}
    desired = status.get("desiredNumberScheduled") or 0
    ready = status.get("numberReady") or 0

    if desired == 0:
        # A DaemonSet scheduled nowhere has not been observed to be healthy — that is not a
        # clean answer, and it is not a finding about a pod either.
        return Refusal(
            reason=(
                f"{SPEGEL_NAMESPACE}/{SPEGEL_DAEMONSET} is scheduled on 0 nodes — "
                f"refusing to call that clean"
            )
        )
    if ready != desired:
        return [
            f"{SPEGEL_NAMESPACE}/{SPEGEL_DAEMONSET}: {ready}/{desired} ready — "
            f"a node without a Spegel pod behind :{NODE_PORT} pulls from the WAN"
        ]
    return []


def judge(
    items: list[dict],
    ds_data: dict,
    *,
    read_fn=read,
) -> Assessment | Refusal:
    """Pure node + DaemonSet verification — total, so an empty or broken read is a value."""
    targets = nodes_from_items(items)
    if isinstance(targets, Refusal):
        return targets
    findings: list[str] = []
    unreadable: list[str] = []
    for node in targets:
        node_findings, node_unreadable = mirror_findings(node, read_fn=read_fn)
        findings.extend(node_findings)
        unreadable.extend(node_unreadable)
    ds = daemonset_findings(ds_data)
    if isinstance(ds, Refusal):
        return ds
    findings.extend(ds)
    return Assessment(
        findings=tuple(findings),
        unreadable=tuple(unreadable),
        targets=tuple(targets),
    )


def render(assessment: Assessment) -> Outcome:
    """The mirror audit's report: unreadable nodes outrank findings, and the recovery notes."""
    if assessment.unreadable:
        # A finding is certain; an unread node is a hole in the answer. Everything found so far
        # is still printed — the run is not wasted, it just cannot be called clean.
        return Outcome.could_not_look(
            (
                f"and {len(assessment.findings)} finding(s) on the nodes that could be read:"
                if assessment.findings
                else None
            ),
            warnings=assessment.unreadable,
            details=tuple(f"    {line}" for line in assessment.findings),
        )

    if not assessment.findings:
        addresses = ", ".join(n.address for n in assessment.targets)
        return Outcome.clean(
            f"OK — {len(assessment.targets)} node(s) mirror to their own Spegel on :{NODE_PORT} ({addresses}), "
            f"cri.toml keeps unpacked layers and points at {MIRROR_DIR}, "
            f"{SPEGEL_NAMESPACE}/{SPEGEL_DAEMONSET} ready on all of them",
        )

    return Outcome.found(
        summary=f"{len(assessment.findings)} finding(s) — peer distribution is off or degraded:",
        details=tuple(f"    {line}" for line in assessment.findings),
        epilogue=(
            "\n  Nothing failed: a mirror miss falls back to the upstream registry by design, so the\n"
            "  symptom is WAN pulls at 8-15s instead of peer pulls at ~0.3s. What to do depends on\n"
            "  which line above you got:\n"
            "\n"
            "  - hosts.toml missing: the file is written by Spegel's init container today and by\n"
            "    Talos machine config once the native mirror lands (ADR-0027 addendum 3). Recreating\n"
            "    the pods re-runs the init container — `kubectl -n spegel rollout restart ds/spegel`\n"
            "    — which is the recovery until then; do not hand-write the file.\n"
            "  - endpoint names a peer or nothing: the machine config (native) and the init\n"
            "    container's --mirror-targets (today) disagree with this node's address.\n"
            "  - discard_unpacked_layers / config_path: the machine config's CRI customization\n"
            "    stopped reaching the plugin (ADR-0027 D2) — Spegel exits, or it serves a directory\n"
            "    containerd never reads.\n"
            "  - DaemonSet not ready: that is an ordinary pod problem first (kubectl -n spegel\n"
            "    describe), and the mirror config being fine does not help the pulls.\n"
            "\n"
            "  See issue #239. ADR-0027 D5's 7-day staleness rule is the backstop, not this check."
        ),
    )


def main() -> int:
    items = kubectl_json("get", "nodes").get("items") or []
    ds_data = kubectl_json("-n", SPEGEL_NAMESPACE, "get", "daemonset")
    judged = judge(items, ds_data)
    if isinstance(judged, Refusal):
        return emit(PROGRAM, Outcome.from_refusal(judged))
    return emit(PROGRAM, render(judged))


if __name__ == "__main__":
    sys.exit(run_cli(PROGRAM, main))
