#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Fail when a rendered object that lives in a namespace does not name one.

WHY THIS EXISTS. `sorting.instructions.md` has said since it was written that every
namespaced resource we own sets `metadata.namespace`. Nothing enforced it. `kustomize
build` renders happily without one, and kubeconform cannot complain because
`metadata.namespace` is optional in every schema — so the first object to notice was
Flux's server-side apply, in the cluster, at deploy time:

    ConfigMap/pve-freeze-watchdog-622g6c624d namespace not specified:
    the server could not find the requested resource

That was `configMapGenerator` without a `namespace:` key (2026-11-17). The generator is
the usual carrier precisely because its output has no other place to get one: a plain
manifest file usually has the field written out, a generated one inherits it from the
generator entry or not at all. Every offline check in the repo passed.

So this reads the renders validate.sh already produced, not the sources: a plain app
directory is a Flux-synthesised root with no kustomization to inspect, and the field's
presence in the *render* is the exact thing Flux will send.

CLUSTER_SCOPED is a deliberate allowlist, and its failure mode is the safe one. A kind
missing from it fails the pass, and the fix is to add the kind — with the argument that
it is cluster-scoped — in review. The reverse (silently tolerating a missing namespace)
would be a guardrail that answers "clean" about the thing it cannot see.

Usage:  bash scripts/validate.sh            (runs this over its own renders)
        uv run --script scripts/render-namespace-check.py <rendered-dir>
Exit:   0 clean — 1 a namespaced object has no namespace — 2 could not look (no dir, no
        renders, unparseable YAML). Same three codes as the audits, for the same reason:
        "found nothing" and "could not see" must not look alike. See scripts/audit_common.py.
"""

import os
import re
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from audit_common import AuditError, ok_line, report, run_cli  # noqa: E402

PROGRAM = "render-namespace-check"

# Kinds that are cluster-scoped and therefore legitimately carry no namespace. Grouped
# by why they are here, so the next addition has an obvious shelf to sit on. Anything
# absent from this set is REQUIRED to set metadata.namespace.
CLUSTER_SCOPED = {
    # core / rbac / admission
    "Namespace",
    "Node",
    "PersistentVolume",
    "ComponentStatus",
    "CustomResourceDefinition",
    "APIService",
    "PriorityClass",
    "RuntimeClass",
    "StorageClass",
    "VolumeAttachment",
    "CSIDriver",
    "CSINode",
    "ClusterRole",
    "ClusterRoleBinding",
    "ValidatingWebhookConfiguration",
    "MutatingWebhookConfiguration",
    "ValidatingAdmissionPolicy",
    "ValidatingAdmissionPolicyBinding",
    "IngressClass",
    "FlowSchema",
    "PriorityLevelConfiguration",
    "TokenReview",
    "SelfSubjectAccessReview",
    "SelfSubjectRulesReview",
    "SubjectAccessReview",
    # snapshot.storage
    "VolumeSnapshotClass",
    "VolumeSnapshotContent",
    # gateway API
    "GatewayClass",
    # Cilium
    "CiliumClusterwideNetworkPolicy",
    "CiliumEgressGatewayPolicy",
    "CiliumLoadBalancerIPPool",
    "CiliumL2AnnouncementPolicy",
    "CiliumBGPClusterConfig",
    "CiliumBGPAdvertisement",
    "CiliumBGPPeerConfig",
    "CiliumNode",
    "CiliumEndpointSlice",
    "CiliumIdentity",
    "CiliumCIDRGroup",
    # cert-manager / external-secrets / sops
    "ClusterIssuer",
    "ClusterExternalSecret",
    "ClusterSecretStore",
    "ClusterPushSecret",
    # Flux operator
    "ResourceSetInputProvider",
    # Kyverno (retired, but a leftover manifest should still be checked, not crash)
    "ClusterPolicy",
    "ClusterCleanupPolicy",
}

# A List wrapping other objects (kustomize does not emit these, but a hand-written one
# would otherwise pass as "a resource with no namespace" and mask its items).
LIST_KINDS = {"List", "SecretList", "ConfigMapList"}

# kustomize's generated-name suffix (`-622g6c624d`). Only used to sharpen the message.
GENERATED_NAME = re.compile(r"-[a-z0-9]{9,10}$")


def documents(path: str):
    try:
        with open(path, encoding="utf-8") as fh:
            return [d for d in yaml.safe_load_all(fh) if d]
    except yaml.YAMLError as e:
        raise AuditError(f"{path}: unparseable YAML ({e})") from e


def evaluate(root: str) -> tuple[list[str], int, list[str], list[str]]:
    """Validate rendered YAML files under `root`: `(renders, checked, warnings, findings)`."""
    if not os.path.isdir(root):
        raise AuditError(f"no such directory: {root}")

    renders = sorted(f for f in os.listdir(root) if f.endswith(".yaml"))
    if not renders:
        raise AuditError(f"no renders in {root} — an empty pass is not a clean one")

    checked = 0
    warnings: list[str] = []
    findings: list[str] = []
    for name in renders:
        for doc in documents(os.path.join(root, name)):
            if not isinstance(doc, dict):
                continue
            kind = doc.get("kind")
            if kind in LIST_KINDS:
                for item in doc.get("items") or []:
                    checked += 1
                    if isinstance(item, dict):
                        findings += missing(item, name)
                continue
            if not kind:
                warnings.append(f"{name}: object with no kind — cannot classify it")
                findings.append(f"{name}: object with no kind")
                continue
            checked += 1
            findings += missing(doc, name)
    return renders, checked, warnings, findings


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        raise AuditError("usage: render-namespace-check.py <rendered-dir>")
    renders, checked, warnings, findings = evaluate(argv[1])
    for warning in warnings:
        report(warning, program=PROGRAM)
    for finding in findings:
        report(finding, program=PROGRAM)
    if findings:
        report(
            f"{len(findings)} object(s) live in a namespace but do not name one; "
            "kustomize and kubeconform both accept this and Flux's apply is where it breaks",
            program=PROGRAM,
        )
        return 1
    ok_line(
        f"OK — {checked} rendered object(s) in {len(renders)} render(s), every namespaced one names its namespace",
        program=PROGRAM,
    )
    return 0


def missing(doc: dict, render: str) -> list[str]:
    kind = doc.get("kind", "<no kind>")
    if kind in CLUSTER_SCOPED:
        return []
    meta = doc.get("metadata") or {}
    name = meta.get("name", "<no name>")
    if meta.get("namespace"):
        return []
    # kustomize appends a 9-10 char hash to generated names (`pve-freeze-watchdog-622g6c624d`),
    # which is the one hint a reader needs: the field had to come from the generator entry.
    hint = ""
    if GENERATED_NAME.search(str(name)):
        hint = " (generated name — look for a configMapGenerator/secretGenerator without `namespace:`)"
    return [f"{render}: {kind}/{name} has no metadata.namespace{hint}"]


if __name__ == "__main__":
    sys.exit(run_cli(PROGRAM, lambda: main(sys.argv)))
