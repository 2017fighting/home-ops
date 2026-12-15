"""Check 26: the Cluster Domain is a substitution, and the pipeline that makes it one is intact.

CONTEXT.md "Cluster Domain" / ADR-0082. The zone is the ONE value a fork has to replace, so it
lives in one encrypted ConfigMap (`clusters/home/flux-system/cluster-settings.sops.yaml`) and
every manifest asks for it as `${cluster_domain}`. Three separate things have to hold for that
to be true at deploy time, and each fails SILENTLY on its own:

  1. THE VALUE EXISTS. The ConfigMap is tracked and declares `data.cluster_domain`. Readable
     from the CIPHERTEXT, the same trick check 25 uses: SOPS encrypts values, never keys.
  2. THE ROOT SYNC DECRYPTS IT. The `flux-system` Kustomization is generated from
     `FluxInstance.spec.sync`, and a generated object has no `spec.decryption` — so without the
     patch this check requires, `cluster-settings` reaches the cluster as `ENC[AES256_GCM,...]`
     and every substitution in the cluster writes that string into a hostname. The failure is
     a wall of rejected HTTPRoutes, not a message saying which file to edit.
  3. BOTH TEMPLATES SUBSTITUTE FROM IT. The App Registry and the Infra Pivot each render the
     Kustomization their rows become; a template without `postBuild.substituteFrom` deploys
     `${cluster_domain}` literally, and the API server refuses `hostname: immich.${...}`.

  4. NO ROUTE NAMES A ZONE OF ITS OWN. Every `spec.hostnames` entry is `<label>.<the token>`.
     This is the assertion the whole rewrite exists for (1096 occurrences; 25 routes), and it
     is stated structurally rather than textually: CI has no age key and must not need one to
     say "this hostname is not a substitution".

WHAT IS NOT HERE. The ConfigMap's own `metadata.name`/`namespace` — SOPS encrypts them, so a
ciphertext reader cannot compare them with the `cluster-settings` the two templates name. That
one comparison is the LOCAL scan's (`scripts/domain-scan.py`, which decrypts), and the split is
deliberate: the CI-side check must run without the key, and a check that reached for one would
skip on every PR.

Findings report under `[domain]`.
"""

from __future__ import annotations

import re

from lintrepo import Finding
from lintrepo import Snapshot

from ._common import _find
from ._common import read_routes

SETTINGS = "clusters/home/flux-system/cluster-settings.sops.yaml"
INSTANCE = "clusters/home/flux-system/flux-instance.yaml"
REGISTRIES = ("clusters/home/app-registry.yaml", "clusters/home/infra-pivot.yaml")

KEY = "cluster_domain"
PLACEHOLDER = "${" + KEY + "}"
CONFIGMAP_NAME = "cluster-settings"

# One DNS label, then the token. `x.${cluster_domain}` and nothing else: a route that grew a
# second label (`api.immich.${...}`) would still resolve through the wildcard, but the name in
# Terraform's public-surface derivation (`hostclasses`, `publicsurface`) and the one in the
# route would then be two different facts, and ADR-0051's allowlist is derived from these.
HOSTNAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.\$\{" + KEY + r"\}$")


def _settings(snap: Snapshot, out: list[Finding]) -> None:
    """Assertion 1: the one ConfigMap, and the one key, without decrypting anything."""
    if SETTINGS not in snap.tracked:
        out.append(
            _find(
                "domain",
                f"{SETTINGS} is missing — the Cluster Domain has no declaration, so every "
                f"{PLACEHOLDER} in the repo substitutes to nothing (kustomize-controller leaves "
                "an unknown variable AS-IS, non-strict, and the API server refuses the result)",
            )
        )
        return
    doc = snap.first_doc(snap.abs(SETTINGS))
    data = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(data, dict):
        out.append(_find("domain", f"{SETTINGS}: no `data:` mapping — the value has nowhere to live"))
        return
    if not isinstance(data.get(KEY), str):
        out.append(
            _find(
                "domain",
                f"{SETTINGS}: `data.{KEY}` is missing — SOPS encrypts values and leaves keys in "
                "plaintext, so this is readable from the ciphertext and its absence is not a "
                f"decryption problem: no file declares the key the manifests ask for as {PLACEHOLDER}",
            )
        )


def _root_decryption(snap: Snapshot, out: list[Finding]) -> None:
    """Assertion 2: the generated root Kustomization carries the SOPS decryption patch."""
    if INSTANCE not in snap.tracked:
        out.append(_find("domain", f"{INSTANCE} is missing — nothing configures the root sync"))
        return
    doc = snap.first_doc(snap.abs(INSTANCE))
    spec = doc.get("spec") if isinstance(doc, dict) else None
    kustomize = spec.get("kustomize") if isinstance(spec, dict) else None
    patches = kustomize.get("patches") if isinstance(kustomize, dict) else None
    found = False
    for entry in patches or []:
        # A patch entry that is not a mapping carries no `target`/`patch` pair to read; the
        # object it should be is the schema's business, not this assertion's.
        if not isinstance(entry, dict):
            continue
        target = entry.get("target")
        target_kind = target.get("kind") if isinstance(target, dict) else None
        patch = entry.get("patch")
        # Not the decryption patch: either the target selects another kind, or the body is not
        # the JSON6902 text this assertion reads.
        if target_kind != "Kustomization" or not isinstance(patch, str):
            continue
        if "/spec/decryption" in patch and "sops" in patch and "sops-age" in patch:
            found = True
            break
    if not found:
        out.append(
            _find(
                "domain",
                f"{INSTANCE}: no patch adds `/spec/decryption` to the ROOT Kustomization. The "
                "sync object is generated from `spec.sync`, so it has no decryption of its own "
                f"and {SETTINGS} would be applied as ciphertext — every substitution then "
                "writes `ENC[AES256_GCM,...]` where a hostname belongs (ADR-0082 D3)",
            )
        )


def _kustomizations(doc: dict) -> list[tuple[str, dict]] | None:
    """Every `kind: Kustomization` a ResourceSet template renders, with its step's name.

    TWO SHAPES, deliberately: the App Registry renders in ORDER and says so with `spec.steps`
    (one step per object, `dependsOn` implied by the order), the Infra Pivot renders ONE flat
    `spec.resources` list because its ordering is the rows' own `deps`. A reader that knew only
    the step shape reported "no template" for the pivot — which is the failure this branch is
    meant to catch, so getting it wrong here would have been a false accusation, not a miss.

    `None` means the shape was UNREADABLE (a `steps` or a `resources` that is not a list), and
    the caller declines: a malformed template is check 10b's finding, and reporting it here as
    well would put two labels on one defect.
    """
    out: list[tuple[str, dict]] = []
    spec = doc.get("spec") if isinstance(doc, dict) else None
    if not isinstance(spec, dict):
        return None
    groups: list[tuple[str, object]] = []
    steps = spec.get("steps")
    if steps is not None:
        if not isinstance(steps, list):
            return None
        for step in steps:
            # A step that is not a mapping is 10b's (it names the step); nothing to read here.
            if not isinstance(step, dict):
                continue
            name = step.get("name") if isinstance(step.get("name"), str) else "?"
            groups.append((name, step.get("resources")))
    groups.append(("", spec.get("resources")))
    for name, resources in groups:
        if resources is None:
            continue
        if not isinstance(resources, list):
            return None
        for resource in resources:
            # A resource that is not a mapping names no kind, so it cannot BE the Kustomization
            # this check is about; 10b reports the shape.
            if not isinstance(resource, dict):
                continue
            if resource.get("kind") == "Kustomization":
                out.append((name, resource))
    return out


def _templates(snap: Snapshot, out: list[Finding]) -> None:
    """Assertion 3: both render templates feed the ConfigMap into `postBuild.substituteFrom`."""
    for rel in REGISTRIES:
        if rel not in snap.tracked:
            out.append(_find("domain", f"{rel} is missing — a ResourceSet the rows live in"))
            continue
        doc = snap.first_doc(snap.abs(rel))
        rows = _kustomizations(doc)
        if rows is None:
            # The template's own shape is unreadable: check 10b names the step or the list, and
            # a second label on the same defect helps nobody.
            continue
        if not rows:
            out.append(
                _find(
                    "domain",
                    f"{rel}: no `kind: Kustomization` under `spec.steps` or `spec.resources` — "
                    "the template that turns rows into reconciliation objects could not be "
                    "read, so whether it substitutes the Cluster Domain is not judged here",
                )
            )
            continue
        for step, rendered in rows:
            spec = rendered.get("spec")
            if not isinstance(spec, dict):
                # No `spec` (or not a mapping): the patch chain is unreadable, not empty — check
                # 6 and 10b name that shape, and this assertion has no list to look at.
                continue
            post = spec.get("postBuild") if isinstance(spec.get("postBuild"), dict) else {}
            sources = post.get("substituteFrom") if isinstance(post.get("substituteFrom"), list) else []
            names = {
                s.get("name")
                for s in sources
                if isinstance(s, dict) and s.get("kind") == "ConfigMap"
            }
            if CONFIGMAP_NAME not in names:
                where = f"step `{step}`" if step else "its `spec.resources` template"
                out.append(
                    _find(
                        "domain",
                        f"{rel}: the Kustomization rendered by {where} has no "
                        f"`postBuild.substituteFrom` naming ConfigMap/{CONFIGMAP_NAME}. An app "
                        f"deployed by it gets {PLACEHOLDER} VERBATIM — kustomize-controller "
                        "substitutes nothing, the API server refuses the hostname, and the "
                        "Kustomization waits forever on a route that cannot be created",
                    )
                )


def _routes(snap: Snapshot, out: list[Finding]) -> None:
    """Assertion 4: no route names a zone of its own."""
    for route in read_routes(snap):
        for host in route.valid_hostnames:
            if HOSTNAME.match(host):
                continue
            out.append(
                _find(
                    "domain",
                    f"{route.rel}: hostname `{host}` is not `<label>{PLACEHOLDER}` — the Cluster "
                    "Domain is a substitution (ADR-0082): a literal zone here is the value the "
                    "whole rewrite removed from the repo, and a fork that only edits "
                    "cluster-settings would serve this name at the old domain",
                )
            )


def cluster_domain(snap: Snapshot) -> list[Finding]:
    """Check 26 — see the module docstring for the four assertions and their failure modes."""
    out: list[Finding] = []
    _settings(snap, out)
    _root_decryption(snap, out)
    _templates(snap, out)
    _routes(snap, out)
    return out
