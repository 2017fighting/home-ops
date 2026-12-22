"""spegel-verify: peer image distribution is wired up on every node (#239).

THE ONE MEMBER WITH A SECOND SEAM, which is why the family has a second stub. It asserts things
about files ON the nodes — `/etc/cri/conf.d/…`, which only the Talos machine API can read — because
nothing in the cluster mounts that directory (the init container does; the long-running `registry`
container deliberately does not, upstream spegel#66). Stubbing `talosctl` beside `kubectl` keeps this
member inside the offline pass rather than leaving its contract to a live run, and its three codes
turn on exactly that surface: clean, a node missing its mirror config (1), a node that could not be
read (2).

The failure it exists for is silent by construction: Talos's CRI config controller empties that
directory on every machine-config apply, and a mirror miss falls back upstream by design — the cluster
keeps pulling every image and merely pays the WAN for them. 2026-11-13: 8-15s pulls instead of 261ms,
DaemonSet 3/3 ready throughout (ADR-0027, second addendum corrected; the cause is addendum 3).

The shared harness — the contract, the stubs, the fixtures — is `scripts/tests/auditharness.py`.
"""

from __future__ import annotations

import json
import os
import unittest

from auditharness import (  # noqa: E402
    AuditCase,
    Member,
    REPO,
    SharedContract,
    fixtures_for,
    library,
    load_audit,
)
import outcome  # noqa: E402

# spegel-verify's two node-side files, and clean contents for them. `{{NODE}}` is the talosctl
# stub's substitution: the real hosts.toml names the node's OWN address, so a fixture that
# hardcoded one node would be a fixture no other node could pass — and "names a peer" is the
# finding case below, not the clean one.
SPEGEL_HOSTS = "/etc/cri/conf.d/hosts/_default/hosts.toml"
SPEGEL_CRI = "/etc/cri/conf.d/cri.toml"
SPEGEL_NODE_FILES = {
    SPEGEL_HOSTS: "[host.'http://{{NODE}}:30020']\ncapabilities = ['pull', 'resolve']\ndial_timeout = '200ms'\n",
    SPEGEL_CRI: (
        "version = 3\n"
        "[plugins.'io.containerd.cri.v1.images']\n"
        "  discard_unpacked_layers = false\n"
        "  [plugins.'io.containerd.cri.v1.images'.registry]\n"
        "    config_path = '/etc/cri/conf.d/hosts'\n"
    ),
}

# spegel-verify (#239). The only member that reads the nodes, so the only one with `talos`
# fixtures, and the only one whose subject is a file rather than an object: peer image
# distribution is silently off when that file is missing, because mirror misses fall back
# upstream by design — the shaped-like-a-healthy-system trap ADR-0027 D5 is about.
#
# Its clean case is the captured cluster (nodes.json + daemonset.json) plus the two node
# files as they actually read on a configured node. Its finding case drops hosts.toml — the
# exact 2026-11-13 state, when Talos's CRI config controller pruned the directory and every
# pull went over the WAN — which is why this member also carries `talos_finding`: for it the
# missing file IS the finding, and no fixture set on the cluster side can express that.
MEMBER = Member(
    program="spegel-verify",
    script=os.path.join(REPO, "scripts", "spegel-verify.py"),
    primary="nodes",
    clean=fixtures_for("nodes", "daemonset"),
    finding=fixtures_for("nodes", "daemonset"),
    finding_name="home-cp-0",
    empty_read={"nodes": [], "daemonset": library("daemonset")["items"]},
    empty_exit=2,
    empty_expects="no nodes",
    talos=SPEGEL_NODE_FILES,
    talos_finding={SPEGEL_CRI: SPEGEL_NODE_FILES[SPEGEL_CRI]},
)


class SpegelVerifyContract(SharedContract, AuditCase):
    member = MEMBER

    def test_ok_line_names_every_node_and_both_halves(self):
        """The line has to say what was verified, because that is the whole output.

        Derived from the fixture rather than hardcoded: the node set is a fact about the
        cluster (three today), and pinning a literal would fail on the day a node is added —
        a false alarm about the check rather than about the cluster.
        """
        addresses = [
            a["address"] for n in library("nodes")["items"] for a in n["status"]["addresses"] if a["type"] == "InternalIP"
        ]

        proc = self.run_in_process(self.member, self.member.clean)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)
        for address in addresses:
            self.assertIn(address, proc.stdout)
        self.assertIn("cri.toml keeps unpacked layers", proc.stdout)
        self.assertIn("spegel/spegel ready", proc.stdout)

    def test_a_missing_mirror_config_is_a_finding_that_says_how_to_recover(self):
        """The 2026-11-13 state, and the minimum a reader needs to undo it.

        Two things are pinned beyond the shared contract: that the finding names the file and
        the node (a bare "not configured" would not tell a reader where to look), and that
        the recovery is printed — recreating the pods re-runs the init container, which is the
        one action that restores the file until the native mirror config owns it.
        """
        proc = self.run_in_process(self.member, self.member.clean, talos=self.member.talos_finding)

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        self.assertIn(SPEGEL_HOSTS, proc.stderr)
        self.assertIn("home-cp-0:", proc.stderr)
        self.assertIn("rollout restart ds/spegel", proc.stderr)
        self.assertIn("do not hand-write the file", proc.stderr)

    def test_an_endpoint_naming_a_peer_is_not_a_clean_node(self):
        """The leg a bare "does the file exist" check would miss.

        A hosts.toml naming another node's address is as wrong as none at all: the pull leaves
        this node and, if that peer is down, falls back to the WAN — the exact silent
        degradation, with a file in place to make it look configured.
        """
        peer = {SPEGEL_HOSTS: "[host.'http://192.168.9.99:30020']\ncapabilities = ['pull', 'resolve']\n"}

        proc = self.run_in_process(self.member, self.member.clean, talos={**self.member.talos, **peer})

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("does not name http://", proc.stderr)

    def test_losing_the_unpacked_layer_flip_is_a_finding(self):
        """ADR-0027 C1's precondition, which reads as a healthy mirror until Spegel is restarted.

        With `discard_unpacked_layers = true` the mirror config is fine and the DaemonSet is
        ready — Spegel simply cannot serve what the node no longer keeps, so containment
        depends on noticing the flip rather than on any pull failing.
        """
        flipped = {
            SPEGEL_HOSTS: self.member.talos[SPEGEL_HOSTS],
            SPEGEL_CRI: self.member.talos[SPEGEL_CRI].replace(
                "discard_unpacked_layers = false", "discard_unpacked_layers = true"
            ),
        }

        proc = self.run_in_process(self.member, self.member.clean, talos=flipped)

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("discard_unpacked_layers", proc.stderr)
        self.assertIn("false", proc.stderr)

    def test_a_config_path_pointing_somewhere_else_is_a_finding(self):
        """The assertion above is only meaningful if containerd reads that directory.

        If config_path moves (a Talos default change, a customization edit), the file check
        would go on passing over a path nothing consults — the shape of a check that reports
        clean about the wrong object.
        """
        moved = {
            SPEGEL_HOSTS: self.member.talos[SPEGEL_HOSTS],
            SPEGEL_CRI: self.member.talos[SPEGEL_CRI].replace(
                "config_path = '/etc/cri/conf.d/hosts'", "config_path = '/etc/containerd/certs.d'"
            ),
        }

        proc = self.run_in_process(self.member, self.member.clean, talos=moved)

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("config_path", proc.stderr)

    def test_a_daemonset_that_is_not_ready_is_a_finding(self):
        """The other half of "peer distribution works": the pod behind the NodePort.

        Configured nodes with a Spegel pod missing from one of them fall back to the WAN just
        as quietly as an unconfigured node — which is why the two live in one check.
        """
        daemonsets = json.loads(json.dumps(library("daemonset")["items"]))
        daemonsets[0]["status"]["numberReady"] = 2

        proc = self.run_in_process(self.member, {"nodes": library("nodes")["items"], "daemonset": daemonsets})

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("2/3 ready", proc.stderr)

    def test_a_missing_daemonset_is_a_finding_not_a_broken_read(self):
        """Declared in infrastructure/spegel/, so absent from the API is drift (ADR-0016).

        The shared empty-read rule ("never report clean over nothing") pushes the other way,
        and this is where the two meet: an API that answers, in a namespace that exists, with
        no Spegel DaemonSet is reporting a removal — not a read that failed.
        """
        proc = self.run_in_process(self.member, {"nodes": library("nodes")["items"], "daemonset": []})

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("no such DaemonSet", proc.stderr)

    def test_an_unreachable_node_is_exit_2_not_a_finding(self):
        """The distinction this member's whole contract turns on.

        A node the machine API cannot reach has NOT been observed to be unconfigured — those
        are different answers, and folding them together is exactly the regression the
        family's three codes were split to prevent (see outcome.py). The run is not
        wasted: whatever the readable nodes said is printed before the exit code.
        """
        proc = self.run_in_process(self.member, self.member.clean, fail=("192.168.9.11",))

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "", "could-not-look must never print OK")
        self.assertIn("cannot read", proc.stderr)
        self.assertIn("192.168.9.11", proc.stderr)

    def test_a_node_without_an_internal_ip_is_exit_2(self):
        """An unaddressable node cannot be verified, and must not be skipped into a green run."""
        nodes = json.loads(json.dumps(library("nodes")["items"]))
        nodes[0]["status"]["addresses"] = [a for a in nodes[0]["status"]["addresses"] if a["type"] != "InternalIP"]

        proc = self.run_in_process(self.member, {"nodes": nodes, "daemonset": library("daemonset")["items"]})

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("no InternalIP", proc.stderr)


class SpegelAuditInProcess(unittest.TestCase):
    """The offline seam: `judge` over the nodes read, with the file read injected."""

    def test_spegel_judge(self):
        sp = load_audit("spegel_verify", MEMBER.script)
        items = MEMBER.clean["nodes"]
        ds_data = {"items": MEMBER.clean["daemonset"]}

        def fake_read(address, path):
            return SPEGEL_NODE_FILES[path].replace("{{NODE}}", address)

        assessed = sp.judge(items, ds_data, read=fake_read)
        self.assertIsInstance(assessed, sp.Assessment)
        self.assertEqual((assessed.findings, assessed.unreadable), ((), ()))

        assessed = sp.judge(
            items,
            ds_data,
            read=lambda address, path: None if path == sp.HOSTS_FILE else fake_read(address, path),
        )
        self.assertEqual(len(assessed.findings), len(assessed.targets))

        def unreachable(address, path):
            raise outcome.CouldNotLook(f"talosctl -n {address} read timed out after 60s")

        self.assertIsInstance(sp.judge([], ds_data, read=fake_read), outcome.Refusal)
        # A node that cannot answer is a HOLE, not a finding: the port's second answer.
        holes = sp.judge([items[0]], ds_data, read=unreachable)
        self.assertEqual((holes.findings, len(holes.unreadable)), ((), 2))


if __name__ == "__main__":
    unittest.main()
