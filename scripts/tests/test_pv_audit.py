"""pv-audit: PersistentVolumes that are unclaimed and declared nowhere (#75).

The member whose own header records the bug this family's fixtures exist for: `safe_load` instead of
`safe_load_all` swallowed one ResourceSet's `ComposerError`, every volume that document declares
vanished from the derivation, and every one of them was then reported as an orphan. So the
derivation is asserted on its own (a temporary checkout, a ResourceSet with a `{{ .inputs.name }}`
template, a literal PV document) as well as through the CLI, and `KEEP` — the repo's record of a
volume a human chose to retain — is asserted to still name something and still say why: a decision
log that outlives its reason is how the next reader deletes the wrong dataset.

The shared harness — the contract, the stubs, the fixtures — is `scripts/tests/auditharness.py`.
"""

from __future__ import annotations

import os
import pathlib
import tempfile
import unittest

from auditharness import (  # noqa: E402
    AuditCase,
    CheckoutCase,
    Member,
    REPO,
    SharedContract,
    fixtures_for,
    in_process,
    library,
    load_pv_audit,
    unclaim,
)
import outcome  # noqa: E402
import pvshape  # noqa: E402
import sources  # noqa: E402
from harness import init_git_repo  # noqa: E402


# pv-audit reads the repo's manifests as well as the cluster, so its clean case is the
# captured volumes (all Bound) and its finding case is one volume with the claim gone.
# An empty volume read is exit 2: nothing guarantees a cluster has volumes, but this one
# has a hardlink substrate, so zero means the read broke.
MEMBER = Member(
    program="pv-audit",
    script=os.path.join(REPO, "scripts", "pv-audit.py"),
    primary="pv",
    clean=fixtures_for("pv", "ns"),
    finding={
        "pv": [unclaim(library("pv")["items"][1])],
        "ns": library("ns")["items"],
    },
    finding_name=library("pv")["items"][1]["metadata"]["name"],
    empty_read={"pv": [], "ns": library("ns")["items"]},
    empty_exit=2,
    empty_expects="no PersistentVolumes",
)


class PvAuditContract(SharedContract, AuditCase):
    member = MEMBER

    def test_ok_line_reports_the_breakdown(self):
        proc = self.run_in_process(self.member, self.member.clean)

        self.assertEqual(
            proc.stdout.splitlines(),
            [
                "pv-audit: OK — 9 PersistentVolumes, 9 in use, 0 declared-but-unclaimed, "
                "0 kept by decision, no orphans"
            ],
        )

    def test_a_declared_but_unclaimed_substrate_volume_is_not_an_orphan(self):
        """The rule that makes this audit useful rather than noisy (ADR-0016).

        The hardlink-substrate volumes are declared by template even while unclaimed, so
        releasing one must stay silent. Reporting it would train the reader to ignore the
        audit — which is how the volumes this check exists for went unnoticed.
        """
        substrate = next(
            p for p in library("pv")["items"] if p["metadata"]["name"].startswith("media-hardlink-substrate-")
        )

        proc = self.run_in_process(
            self.member,
            {"pv": [unclaim(substrate)], "ns": library("ns")["items"]},
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("unclaimed but declared", proc.stderr)
        # Silent, and accounted for in the counts: the distinction ADR-0016 calls the thing
        # that makes this check useful rather than noisy.
        self.assertIn("1 declared-but-unclaimed", proc.stdout)

    def test_the_member_reaches_the_cluster_only_through_the_source_record(self):
        pv = load_pv_audit()

        self.assertIs(pv.SOURCES, sources.SOURCES)
        self.assertFalse(hasattr(pv, "subprocess"), "pv-audit must not reach anything but its Sources")

    def test_an_empty_derivation_is_a_broken_script_and_reads_nothing(self):
        """The blank-derivation guard, with both halves real: an empty checkout and a blind port.

        `root` is an EMPTY git checkout, so the derivation answers nothing for itself; every verb
        of the recorder raises if called, so "no read happens when there is nothing to judge" is
        proved rather than assumed. Before the Source port this case bound `declared_pv_names` and
        `kubectl_json` on the module — a substitution that also hid whether a read had happened.
        """
        pv = load_pv_audit()

        def no_read(*args):
            raise AssertionError("a blank derivation must not read the cluster")

        blind = sources.Sources(
            kubectl=no_read,
            talosctl=lambda address, path: None,
            metrics=lambda expr: [],
            appliance=lambda path: None,
        )
        with tempfile.TemporaryDirectory() as empty:
            init_git_repo(pathlib.Path(empty))
            with in_process() as (out, err):
                rc = outcome.run_cli(pv.PROGRAM, lambda: pv.main(root=empty, reads=blind))

        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "", "could-not-look must never print OK")
        self.assertIn("this script is broken, not the cluster", err.getvalue())
        self.assertTrue(err.getvalue().startswith("pv-audit: "), err.getvalue())

    def test_a_root_that_is_not_a_checkout_is_exit_2_not_a_finding(self):
        """An unreadable index is a could-not-look: `root` is the parameter that asks."""
        pv = load_pv_audit()
        with tempfile.TemporaryDirectory() as plain:
            with in_process() as (out, err):
                rc = outcome.run_cli(pv.PROGRAM, lambda: pv.main(root=plain))

        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "", "could-not-look must never print OK")
        self.assertIn("git's index", err.getvalue())
        self.assertTrue(err.getvalue().startswith("pv-audit: "), err.getvalue())


class PvAuditDerivation(CheckoutCase):
    """The offline half: which PersistentVolumes git's index declares via ResourceSets or literal docs."""

    def setUp(self):
        super().setUp()
        self.pv = load_pv_audit()

    def test_pv_backing_resolves_csi_nfs_static_nfs_and_handle_fallbacks(self):
        self.assertEqual(pvshape.pv_backing(None), "-")
        self.assertEqual(
            pvshape.pv_backing(
                {
                    "spec": {
                        "csi": {
                            "volumeHandle": "nova/k8s/pvc-1",
                            "volumeAttributes": {"nfsServer": "nas.local", "nfsPath": "/mnt/nova/pvc-1"},
                        }
                    }
                }
            ),
            "nas.local:/mnt/nova/pvc-1",
        )
        self.assertEqual(
            pvshape.pv_backing({"spec": {"nfs": {"server": "nas.local", "path": "/exports/app"}}}),
            "nas.local:/exports/app",
        )
        self.assertEqual(
            pvshape.pv_backing({"spec": {"csi": {"volumeHandle": "nova/k8s/pvc-2"}}}),
            "nova/k8s/pvc-2",
        )
        self.assertEqual(pvshape.pv_backing({"spec": {}}), "-")

    def test_resourceset_templates_expand_per_row_and_ignore_non_pv_resources(self):
        self.write(
            "clusters/home/hardlink-substrate.yaml",
            """\
            apiVersion: fluxcd.controlplane.io/v1
            kind: ResourceSet
            spec:
              inputs:
                - name: plex
                - name: radarr
              resources:
                - apiVersion: v1
                  kind: Namespace
                  metadata:
                    name: << inputs.name >>
                - apiVersion: v1
                  kind: PersistentVolume
                  metadata:
                    name: media-hardlink-substrate-<< inputs.name >>
                - apiVersion: v1
                  kind: PersistentVolume
                  metadata:
                    name: static-shared-volume
            """,
        )

        self.assertEqual(
            self.pv.declared_pv_names(str(self.root)),
            {
                "media-hardlink-substrate-plex",
                "media-hardlink-substrate-radarr",
                "static-shared-volume",
            },
        )

    def test_multidoc_yaml_and_literal_pvs_under_manifest_roots_are_included(self):
        self.write(
            "infrastructure/storage/pvs.yaml",
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: storage
            ---
            apiVersion: v1
            kind: PersistentVolume
            metadata:
              name: literal-infra-pv
            """,
        )
        self.write(
            "apps/demo/pv.yaml",
            """\
            apiVersion: v1
            kind: PersistentVolume
            metadata:
              name: literal-app-pv
            """,
        )
        self.write(
            "docs/example-pv.yaml",
            """\
            apiVersion: v1
            kind: PersistentVolume
            metadata:
              name: doc-only-pv
            """,
        )

        self.assertEqual(
            self.pv.declared_pv_names(str(self.root)),
            {"literal-infra-pv", "literal-app-pv"},
        )

    def test_an_untracked_declaration_hides_no_live_volume(self):
        """Untracked PVs on disk do not exist in git's index (#330/#334 contract)."""
        pv_rel = "apps/demo/pv.yaml"
        self.write(
            pv_rel,
            "apiVersion: v1\nkind: PersistentVolume\nmetadata:\n  name: ghost-pv\n",
            stage=False,
        )
        self.assertNotIn("ghost-pv", self.pv.declared_pv_names(str(self.root)))

        self.stage(pv_rel)
        self.assertIn("ghost-pv", self.pv.declared_pv_names(str(self.root)))

        self.unstage(pv_rel)
        self.assertTrue((self.root / pv_rel).is_file())
        self.assertNotIn("ghost-pv", self.pv.declared_pv_names(str(self.root)))

    def test_a_root_that_is_not_a_checkout_is_a_broken_run_not_a_walk(self):
        with tempfile.TemporaryDirectory() as plain:
            path = pathlib.Path(plain) / "apps" / "demo"
            path.mkdir(parents=True)
            (path / "pv.yaml").write_text(
                "apiVersion: v1\nkind: PersistentVolume\nmetadata:\n  name: leaked-pv\n",
                encoding="utf-8",
            )
            with self.assertRaises(outcome.CouldNotLook):
                self.pv.declared_pv_names(plain)

    def test_an_unparseable_manifest_is_skipped_and_never_fatal(self):
        self.write("apps/broken/pv.yaml", "apiVersion: v1\nkind: PersistentVolume\nmetadata: [unclosed\n")
        self.write(
            "apps/fine/pv.yaml",
            "apiVersion: v1\nkind: PersistentVolume\nmetadata:\n  name: fine-pv\n",
        )

        self.assertEqual(self.pv.declared_pv_names(str(self.root)), {"fine-pv"})

    def test_live_repo_declares_hardlink_substrate_volumes(self):
        declared = self.pv.declared_pv_names(self.pv.REPOSITORY)
        self.assertTrue(
            any(name.startswith("media-hardlink-substrate-") for name in declared),
            f"expected hardlink substrate PVs in {sorted(declared)}",
        )


class PvAuditInProcess(unittest.TestCase):
    """The offline seam: `judge` over volumes, live namespaces and the declared set."""

    def test_pv_judge(self):
        pv = load_pv_audit()
        declared = pv.declared_pv_names()
        pv_items = library("pv")["items"]
        live_ns = {n["metadata"]["name"] for n in library("ns")["items"]}

        assessed = pv.judge(pv_items, live_ns, declared)
        self.assertEqual((assessed.orphans, assessed.unclaimed, assessed.kept), ((), (), ()))
        self.assertEqual(assessed.total, len(pv_items))

        assessed = pv.judge([unclaim(pv_items[1])], live_ns, declared)
        self.assertEqual([r["name"] for r in assessed.orphans], [pv_items[1]["metadata"]["name"]])

        self.assertIsInstance(pv.judge([], live_ns, declared), outcome.Refusal)


if __name__ == "__main__":
    unittest.main()
