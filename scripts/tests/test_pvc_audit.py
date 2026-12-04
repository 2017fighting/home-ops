#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""pvc-audit: PersistentVolumeClaims nothing accounts for (#85).

The claim half of the gap pv-audit covers for volumes, which cannot see it by construction ("a
Bound claim is in use; not this audit's business"). A claim is accounted for when it carries a Flux
inventory label, an ownerReference, or matches a live StatefulSet's `volumeClaimTemplates`; anything
else looks hand-made, and two were found that way (`default/storage-test`, an earlier smoke test's
debris, and `openlist/openlist-old-data` — the finding this suite's fixture case is named after).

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
    drop,
    fixtures_for,
    library,
    load_audit,
)
import audit_common  # noqa: E402


MEMBER = Member(
    program="pvc-audit",
    script=os.path.join(REPO, "scripts", "pvc-audit.py"),
    primary="pvc",
    clean={
        "pvc": drop(library("pvc")["items"], "openlist-old-data"),
        "pv": library("pv")["items"],
        "statefulset": library("statefulset")["items"],
    },
    finding=fixtures_for("pvc", "pv", "statefulset"),
    finding_name="openlist/openlist-old-data",
    empty_read={
        "pvc": [],
        "pv": library("pv")["items"],
        "statefulset": library("statefulset")["items"],
    },
    empty_exit=2,
    empty_expects="no PersistentVolumeClaims",
)


class PvcAuditContract(SharedContract, AuditCase):
    member = MEMBER

    def test_ok_line_reports_the_breakdown(self):
        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(
            proc.stdout.splitlines(),
            [
                "pvc-audit: OK — 7 PersistentVolumeClaims: 3 applied by Flux, 2 owned by a "
                "controller, 2 from a StatefulSet template, 0 kept by decision, 0 unexplained"
            ],
        )

    def test_an_unrecognised_managed_by_label_is_still_a_finding(self):
        """A managed-by label is not an acceptance path.

        It used to be — remote-agent's per-ticket claims were accepted on
        `app.kubernetes.io/managed-by: remote-agent` alone (ADR-0011), and that path went
        with the app (ADR-0036). What remains is the rule it always implied: only a marker
        this repo can trace to a declaring source counts, so a claim managed by something
        we do not know stays unexplained.
        """
        stranger = library("pvc")["items"][0]
        stranger = json.loads(json.dumps(stranger))
        stranger["metadata"] = {
            "namespace": "somewhere",
            "name": "somewhere-else",
            "labels": {"app.kubernetes.io/managed-by": "some-other-operator"},
        }

        proc = self.run_audit(
            self.member,
            {
                "pvc": [stranger],
                "pv": library("pv")["items"],
                "statefulset": library("statefulset")["items"],
            },
        )

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("somewhere/somewhere-else", proc.stderr)

    def test_statefulset_claims_are_not_findings(self):
        """The two that would be false positives: no labels, no ownerReferences.

        Tested on its own because the whole design rests on it — a check keyed on
        "carries a marker" reports every StatefulSet-created claim, and this cluster has
        two (valkey, vmalertmanager) out of eight captured.
        """
        only_sts = [
            p
            for p in library("pvc")["items"]
            if p["metadata"]["name"].startswith(("valkey-data-", "vmalertmanager-"))
        ]
        self.assertEqual(len(only_sts), 2, "fixture precondition: two StatefulSet claims")

        proc = self.run_audit(
            self.member,
            {
                "pvc": only_sts,
                "pv": library("pv")["items"],
                "statefulset": library("statefulset")["items"],
            },
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("2 from a StatefulSet template", proc.stdout)

    def test_a_claim_nothing_accounts_for_is_a_finding(self):
        """The live case from #85: in use, but nothing declares or manages it.

        The shared finding test covers the exit code, the clean stdout and the object's
        name; this is about what the finding has to *say* for a reader to act on it — the
        storage class, and the backing path, which is what names the dataset now that the
        claim is the only thing pointing at it (pv-audit prints the same for static volumes).
        """
        proc = self.run_audit(self.member, self.member.finding)

        self.assertIn("truenas-nfs-retain", proc.stderr)
        self.assertIn("/mnt/nova/k8s/", proc.stderr)
        self.assertIn("nothing here is deleted", proc.stderr)
        self.assertIn("delete the PVC and then its PV", proc.stderr)


class PvcAuditInProcess(unittest.TestCase):
    """The offline seam: `judge` over claims, their volumes and the live StatefulSets."""

    def test_pvc_judge(self):
        pvc = load_audit("pvc_audit", MEMBER.script)
        clean = MEMBER.clean
        assessed = pvc.judge(clean["pvc"], clean["pv"], clean["statefulset"])
        self.assertEqual(assessed.unexplained, ())
        self.assertEqual(assessed.kept, ())
        self.assertGreater(sum(assessed.counts.values()), 0)

        finding = MEMBER.finding
        assessed = pvc.judge(finding["pvc"], finding["pv"], finding["statefulset"])
        self.assertIn("openlist/openlist-old-data", [r["name"] for r in assessed.unexplained])
        self.assertIsInstance(
            pvc.judge([], clean["pv"], clean["statefulset"]), audit_common.Refusal
        )


if __name__ == "__main__":
    unittest.main()
