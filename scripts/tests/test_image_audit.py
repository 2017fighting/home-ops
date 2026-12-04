#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""image-audit: Running pods still referencing the retired LAN registry (#267).

The git face of the registry retirement was guarded by the lint's tombstone check; the 2026-11-17
drill proved the retired host survived in the three places no git scan can see — images injected at
admission (k8tz's webhook bootstrap), templates of releases Helm had not re-rendered since the flip,
and bootstrap-owned objects. Those exist only in the cluster, so this member reads the cluster, and
`initContainers` first: that is where the injection lands.

Its fixture case is the capture VERBATIM (every retired reference in it was a real finding), and the
clean case is that same capture with the references rewritten to the upstreams the mirror stood in
for — `upstreamed()` below — minus one deliberate exception: the Succeeded vaultwarden pod keeps
its retired refs, because a terminated pod's frozen spec must not be a finding, and the clean case is
where that guard is proven rather than assumed.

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
    library,
    load_audit,
)
import audit_common  # noqa: E402

# The mirror-era prefixes and the upstreams they stood in for, from the live #267
# inventory — the mapping the pod fixture's clean case needs, because the capture
# predates the wash and every retired reference in it is real. It is a fact about
# how the mirror was laid out (ADR-0026: host-rooted path prefixes per upstream),
# not a fact about the audit, which is why it lives here rather than in the script.
MIRROR_PREFIXES = {
    "harbor.example.com:8443/quay/": "quay.io/",
    "harbor.example.com:8443/dockerio/": "docker.io/",
    "harbor.example.com:8443/ghcr/": "ghcr.io/",
    "harbor.example.com:8443/k8s/": "registry.k8s.io/",
}


def upstreamed(objs: list) -> list:
    """Captured pods with their retired references rewritten to the upstream names.

    The wash #267 exists to make real, applied per controller until the live pods
    match it; this is the same edit on the fixture, so the clean case stays a
    captured *shape* (real pod names, real container lists) rather than a
    hand-written pod. Post-wash pods captured since (authelia, with its
    quay.io-injected k8tz init) already look exactly like this.
    """
    out = []
    for obj in objs:
        obj = json.loads(json.dumps(obj))
        for cls in ("initContainers", "containers", "ephemeralContainers"):
            for c in obj.get("spec", {}).get(cls, []) or []:
                for mirror, upstream in MIRROR_PREFIXES.items():
                    if mirror in c["image"]:
                        c["image"] = c["image"].replace(mirror, upstream)
        out.append(obj)
    return out


def with_ephemeral(obj: dict, image: str) -> dict:
    """A captured pod plus one ephemeral container, the class no live pod here has.

    Derived, not captured: ephemeral containers are created ad hoc by kubectl debug
    and none existed at capture time, so no capture can carry the shape. The fields
    are the two image-audit reads (name, image); a real ephemeral container carries
    more, but the audit's contract is about the image walk, not the container class
    schema. `in_namespace` is the same deal for the namespace audit's cases.
    """
    obj = json.loads(json.dumps(obj))
    obj["spec"].setdefault("ephemeralContainers", []).append({"name": "debugger", "image": image})
    return obj

# image-audit (#267). The one member whose capture IS its finding case: the pod
# fixture predates the live wash, so every retired reference in it is a real #267
# finding and the finding case is the capture verbatim. The clean case is the same
# capture with those refs rewritten to the upstreams the mirror stood in for
# (upstreamed()) — the wash, applied to the fixture — minus one deliberate
# exception: the Succeeded vaultwarden pod keeps its retired refs, because a
# terminated pod's frozen spec must not be a finding and the clean case is where
# that guard is proven rather than assumed (see the member's own test for it).
MEMBER = Member(
    program="image-audit",
    script=os.path.join(REPO, "scripts", "image-audit.py"),
    primary="pods",
    clean={
        "pods": upstreamed(
            [p for p in library("pods")["items"] if p["status"]["phase"] == "Running"]
        )
        + [p for p in library("pods")["items"] if p["status"]["phase"] != "Running"],
    },
    finding={"pods": library("pods")["items"]},
    finding_name="truenas-csi/truenas-csi-node-dxg6m/csi-node",
    empty_read={"pods": []},
    empty_exit=2,
    empty_expects="no pods",
)


class ImageAuditContract(SharedContract, AuditCase):
    member = MEMBER

    def test_ok_line_reports_the_running_count(self):
        """Derived from the fixture, for the same reason the ns member derives its count.

        A re-capture that adds or retires pods must not need a second edit here, and a
        hardcoded "3" would be exactly that hidden second edit until the next refresh.
        """
        running = [p for p in library("pods")["items"] if p["status"]["phase"] == "Running"]

        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(
            proc.stdout.splitlines(),
            [
                f"image-audit: OK — {len(running)} Running pods, "
                "no image references into the retired registry"
            ],
        )

    def test_a_finding_carries_all_four_coordinates(self):
        """namespace/pod/container: image — the four things a reader needs to act.

        The object alone does not say where the ref lives (three container classes,
        and the k8tz one is an init container), and the image alone does not say what
        to roll. The line carries all four, which is the brief's own wording of the
        contract.
        """
        proc = self.run_audit(self.member, self.member.finding)

        self.assertIn(
            "truenas-csi/truenas-csi-node-dxg6m/csi-node: "
            "harbor.example.com:8443/ghcr/truenas/truenas-csi:v1.4.0",
            proc.stderr,
        )

    def test_the_injected_init_container_is_a_finding(self):
        """The k8tz leg, and the reason the walk starts at initContainers.

        The app container of this very pod is also a retired reference, so a
        spec.containers-only walk would still have exited 1 — but with half the
        inventory, and this is the half #267 was filed over: a container no manifest
        ever named, written into the spec at admission by a webhook whose bootstrap
        image the repo did not pin. The finding must name the `k8tz` container and
        its image, because "roll the deployment" does not fix this one — the source
        is the webhook.
        """
        proc = self.run_audit(self.member, self.member.finding)

        self.assertIn(
            "metrics-server/metrics-server-98d57c6c-r2qb9/k8tz: "
            "harbor.example.com:8443/quay/k8tz/k8tz:0.21.0",
            proc.stderr,
        )

    def test_a_terminated_pod_is_not_a_finding_even_with_retired_refs(self):
        """The phase guard, proven rather than assumed.

        The clean fixtures deliberately keep the captured Succeeded pod's retired
        references (the only part of the capture upstreamed() does not touch), so this
        is the case where "the specs still exist in the API" meets "nothing to wash":
        a terminated pod's spec is frozen at creation and ages out on its own, and
        counting it would keep the audit red after every controller is clean — the
        ignore-the-audit trap the family's substrate rule exists to avoid.
        """
        terminated = [p for p in library("pods")["items"] if p["status"]["phase"] != "Running"]
        self.assertEqual(len(terminated), 1, "fixture precondition: one terminated pod")
        images = [
            c["image"]
            for cls in ("initContainers", "containers")
            for c in terminated[0]["spec"].get(cls, []) or []
        ]
        self.assertTrue(
            any("harbor.example.com" in i for i in images),
            "fixture precondition: the terminated pod must carry retired refs, or this test proves nothing",
        )

        proc = self.run_audit(self.member, self.member.clean)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no image references into the retired registry", proc.stdout)

    def test_zero_running_pods_is_refused_not_clean(self):
        """The contract leg the shared cases do not cover: pods exist, none Running.

        The phase guard must not turn a de-populated read into a green report. A pod list
        with zero Running pods is a read to distrust (kube-apiserver alone guarantees
        Running pods), and this is the audit refusing to answer, not a finding — the
        same exit-2 posture as an unreachable cluster.
        """
        terminated_only = [p for p in library("pods")["items"] if p["status"]["phase"] != "Running"]
        self.assertTrue(terminated_only, "fixture precondition: a terminated pod must exist to build the case")

        proc = self.run_audit(self.member, {"pods": terminated_only})

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("none Running — refusing to report a clean audit", proc.stderr)

    def test_an_ephemeral_container_is_walked_like_the_others(self):
        """The third container class, which no live pod here can represent.

        Ephemeral containers are created ad hoc by kubectl debug and none existed at
        capture time — so the shape is derived (with_ephemeral), like the namespace
        audit's invented kinds, and for the same reason: a kubectl-debug session into
        any pod in this cluster would produce exactly this object.
        """
        clean = upstreamed(
            [
                p
                for p in library("pods")["items"]
                if p["status"]["phase"] == "Running" and "authelia" in p["metadata"]["name"]
            ]
        )
        self.assertEqual(len(clean), 1, "fixture precondition: one clean Running pod")

        proc = self.run_audit(
            self.member, {"pods": [with_ephemeral(clean[0], "harbor.example.com:8443/dockerio/busybox:1.36")]}
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        self.assertIn("debugger", proc.stderr)
        self.assertIn("harbor.example.com:8443/dockerio/busybox:1.36", proc.stderr)

    def test_the_zot_path_literal_is_retired_even_without_the_host(self):
        """The second literal, which no live pod can ever carry again.

        The tombstone's set is TWO strings (ADR-0026 D4: the host, and the path), and
        the path matters precisely because a ref can carry it without the host — the
        registry's own image lived under ghcr.io/truenas/, so this is the shape a
        host-only match would wave through. Never a captured one: the registry ran as
        a TrueNAS appliance app, not a pod, so the container is derived by rewriting
        a captured clean pod's image.
        """
        clean = upstreamed(
            [
                p
                for p in library("pods")["items"]
                if p["status"]["phase"] == "Running" and "authelia" in p["metadata"]["name"]
            ]
        )
        clean[0]["spec"]["containers"][0]["image"] = "ghcr.io/truenas/zot:v2.1.3"

        proc = self.run_audit(self.member, {"pods": clean})

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("ghcr.io/truenas/zot:v2.1.3", proc.stderr)


class ImageAuditInProcess(unittest.TestCase):
    """The offline seam: `judge` over pod specs, and the terminated-pod guard."""

    def test_image_judge(self):
        img = load_audit("image_audit", MEMBER.script)
        clean_pods = MEMBER.clean["pods"]
        assessed = img.judge(clean_pods)
        self.assertGreater(assessed.running, 0)
        self.assertEqual(assessed.findings, ())

        assessed = img.judge(MEMBER.finding["pods"])
        self.assertTrue(assessed.findings)
        self.assertIsInstance(img.judge([]), audit_common.Refusal)
        self.assertIsInstance(
            img.judge([p for p in library("pods")["items"] if p["status"]["phase"] != "Running"]),
            audit_common.Refusal,
        )


if __name__ == "__main__":
    unittest.main()
