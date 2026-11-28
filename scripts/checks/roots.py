"""Checks 10, 10b, 11, 12: build roots, plain roots, namespaces, and HTTPRoute backends."""

from __future__ import annotations

import os
import pathlib
import re

from lintrepo import Finding
from lintrepo import Snapshot

from ._common import (
    OPERATOR_PRUNE_KEY,
    PRUNE_DISABLED_KEY,
    PRUNE_DISABLED_VALUE,
    REGISTRY,
    _find,
    _read_level,
    _unreadable_shape,
    helmreleases,
    route_files,
)

# ------------------------------------------- 10. build-root file boundaries
# A build root can contain a manifest its kustomization never lists. Nothing
# applies that file, and nothing goes red: the validation pass checks what
# RENDERS, not what exists on disk, so an unlisted manifest is invisible to it.
# One sat unapplied for hundreds of commits (a one-time data-copy Job whose own
# header said to delete it once run) — no check could see it.
#
# Treat each build root as a module with a boundary: every manifest in it is
# either referenced by the kustomization, or declares itself hand-applied. The
# walk is RECURSIVE — a manifest in a subdirectory that has no kustomization of
# its own is just as unapplied as one at the top level, and just as invisible
# (verified: an orphan placed in infrastructure/database/<newdir>/ went unflagged
# while the check was top-level-only). Subdirectories that DO carry a
# kustomization are build roots in their own right, so the walk stops there and
# leaves them to their own pass.
#
# Root discovery mirrors validate.sh (kustomization.yaml dirs, minus Components).
# PLAIN dirs (no kustomization.yaml) need no check by construction: Flux
# synthesizes a kustomization from the directory's YAML files, so every manifest
# there applies and there is nothing to omit.
#
# References are read from the keys that can name a FILE. Explicit rather than a
# blanket string scan: `patches` holds inline patch bodies (no filename), and a
# blanket scan would silently start treating some future unrelated string as a
# file reference. Only `resources`, `configMapGenerator[].files` and
# `secretGenerator[].files` name files in this repo (verified across all roots).
#
# References are matched as PATHS relative to the root, never by basename.
# `infrastructure/database` references `redis/helmrelease.yaml`, so a basename
# comparison let an unrelated unlisted top-level `helmrelease.yaml` in that root
# pass as referenced (verified reachable — that exact file went unflagged before
# this was fixed). Matching the full relative path means a reference vouches only
# for the one path it names.
REFERENCE_KEYS = ("resources",)  # list[str], each a file path
GENERATOR_KEYS = ("configMapGenerator", "secretGenerator")  # list[{files:[...]}]
# Marker: a manifest that is deliberately applied by hand, not by Flux. A comment
# rather than a kustomization field because kustomize REJECTS unknown top-level
# keys (`unknown field "handApplied"` — verified), so the marker cannot live
# there. Self-describing and greppable.
# Case-insensitive: a directive that only works in one casing is a trap, and the
# marker exists to capture human intent, not to test typography.
HAND_APPLIED_RE = re.compile(r"^\s*#\s*hand-applied\b", re.M | re.IGNORECASE)


def referenced_files(kdoc, out: list[Finding], where: str) -> set[str] | None:
    """Paths the kustomization references, normalised relative to its own root.

    A reference names a PATH, so it vouches for that path and nothing else. Every level it
    walks is a shape a YAML file can put something else in — `resources: 7` raised
    `TypeError: 'int' object is not iterable` out of the pre-push gate, one layer under the
    class #416 closed — so each is read with `_read_level` and each non-string entry / non-
    mapping generator is named here. The label and the file are the caller's (`[root]`,
    the kustomization): one subject, one sentence.

    None means the reference list cannot be read, and the caller DECLINES the whole boundary
    rule for that root: over an unreadable list it would accuse every manifest the root
    contains of never applying.
    """
    if not isinstance(kdoc, dict):
        return set()  # the caller reports a kustomization that is not a mapping
    raw: list[str] = []
    for key in REFERENCE_KEYS:
        entries = _read_level(
            out,
            "root",
            where,
            key,
            kdoc.get(key),
            list,
            "the files this root lists cannot be read, so whether a manifest here ever "
            "applies is not weighed",
        )
        if entries is None:
            return None
        for i, entry in enumerate(entries):
            if not isinstance(entry, str):
                out.append(
                    _find(
                        "root",
                        _unreadable_shape(
                            where,
                            f"{key}[{i}]",
                            entry,
                            "a file path",
                            "an entry that names no file vouches for nothing, so whether the "
                            "manifest it meant ever applies is not weighed",
                        ),
                    )
                )
                continue
            raw.append(entry)
    for key in GENERATOR_KEYS:
        generators = _read_level(
            out,
            "root",
            where,
            key,
            kdoc.get(key),
            list,
            "the files this root's generators read cannot be read, so whether a manifest here "
            "ever applies is not weighed",
        )
        if generators is None:
            return None
        for gi, gen in enumerate(generators):
            if not isinstance(gen, dict):
                out.append(
                    _find(
                        "root",
                        _unreadable_shape(
                            where,
                            f"{key}[{gi}]",
                            gen,
                            "a mapping",
                            "a generator that is not a mapping names no `files` list, so the "
                            "files it would read are not weighed",
                        ),
                    )
                )
                return None
            files = _read_level(
                out,
                "root",
                where,
                f"{key}[{gi}].files",
                gen.get("files"),
                list,
                "the files this generator reads cannot be read, so whether they apply is not "
                "weighed",
            )
            if files is None:
                return None
            for f in files:
                # Kustomize's `files` entry is `[key=]source`: the RIGHT side is the
                # file, the left is the ConfigMap/Secret key it is stored under.
                # Verified against kustomize itself — `mykey=realfile.txt` stores
                # the contents OF realfile.txt under key `mykey`, and the repo's
                # `envoy-proxy-global.json=dashboards/envoy-proxy-global.json` only
                # resolves because the right side is the path. Taking the LEFT side
                # (as this first did) extracts the key, which both false-positives
                # (a key rarely matches a file) and false-negatives (a key that
                # happens to equal some filename vouches for it).
                # split("=", 1) — a filename may itself contain "=".
                if not isinstance(f, str):
                    # Stringified below until #416, so a number became a path nobody could
                    # match and the file it meant was accused of never applying.
                    out.append(
                        _find(
                            "root",
                            _unreadable_shape(
                                where,
                                f"{key}[{gi}].files",
                                f,
                                "a file path",
                                "an entry that is not a path vouches for no file, so whether the "
                                "file it meant ever applies is not weighed",
                            ),
                        )
                    )
                    return None
                entry = f
                raw.append(entry.split("=", 1)[1] if "=" in entry else entry)
    # `./name` and `name` are the same reference; normpath settles both plus any
    # redundant separators, so the comparison below is a plain path equality.
    return {os.path.normpath(str(e).strip().removeprefix("./")) for e in raw}


def build_roots(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    for kf in sorted(p for p in snap.docs if p.name == "kustomization.yaml"):
        root = kf.parent
        kdoc = snap.first_doc(kf)
        # This check reads EVERY kustomization, so a malformed one reaches it
        # before any other check would. Report it as a violation rather than dying
        # on a traceback: the file's contract is exit 1 with a [check] message, and
        # a crash here would take the whole lint — and the pre-push gate — with it.
        if not isinstance(kdoc, dict):
            out.append(
                _find(
                    "root",
                    f"{snap.rel(kf)}: not a mapping (a kustomization must be a "
                    "single YAML document with apiVersion/kind/resources)",
                )
            )
            continue
        # Components are includes, not build roots — kustomize build refuses them
        # (same exclusion validate.sh makes).
        if kdoc.get("kind") == "Component":
            continue
        refs = referenced_files(kdoc, out, snap.rel(kf))
        if refs is None:
            # The reference list is unreadable and was named above: over it this rule would
            # accuse every manifest in the root of never applying.
            continue
        for path in sorted(p for p in snap.text if p.is_relative_to(root)):
            if path == kf or path.suffix not in (".yaml", ".yml"):
                continue
            # A nested kustomization is a build root of its own: stop here so its tree
            # is judged by its own pass, not treated as an orphan of this one.
            nested = [
                parent
                for parent in path.parents
                if parent != root and parent.is_relative_to(root) and (parent / "kustomization.yaml") in snap.docs
            ]
            if nested:
                continue
            rel_in_root = os.path.normpath(str(path.relative_to(root)))
            if rel_in_root in refs:
                continue
            if HAND_APPLIED_RE.search(snap.read_text(path)):
                continue
            out.append(
                _find(
                    "root",
                    f"{snap.rel(path)}: in a build root but not listed in its kustomization "
                    f"resources (so it never applies) — add it, delete it, or mark it "
                    f"`# hand-applied: <why>`",
                )
            )
    return out


# -------------------------------------- 10b. plain build roots (app dirs)
# App directories are PLAIN build roots since 2026-10-12 (#72): their
# kustomization.yaml held only boilerplate plus a list of the directory's own
# files, so the 31 files were deleted and Flux's directory autodetection supplies
# the equivalent.
#
# That INVERTS check 10's rule above. There, an unlisted file "never applies" and
# is a finding. Here nothing can be unlisted — Flux applies every *.yaml it
# recognises — so the boundary has to be asserted the other way round:
#   * a *.yaml that is NOT a Kubernetes manifest is silently DROPPED by autodetect
#     (verified: `kustomize create --autodetect` excludes a file with no
#     apiVersion/kind, and excludes every non-.yaml file too). Silently dropped is
#     exactly the failure check 10 exists to prevent, so it is a finding here.
#   * a *.yaml that IS a manifest is applied unconditionally, so anything that must
#     not apply has no way to opt out — the `# hand-applied:` escape hatch is
#     meaningless in a plain root and is therefore rejected.
# Note validate.sh renders these roots by listing every *.yaml explicitly, which is
# STRICTER than Flux (Flux skips non-manifests; kustomize errors on them) — so a
# non-manifest .yaml fails the validation pass as well as this check, not instead.
def plain_roots(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    for name in snap.apps:
        for f in snap.files_under(f"apps/{name}"):
            base = f.name
            if base == "kustomization.yaml":
                # NOT a skip: the per-app loop that used to report this had its
                # duplicate block removed, so nothing else asserts it. Leaving it
                # out made this the single silent hole in the plain-root rules — a
                # realistic reappearing kustomization.yaml (listing exactly the real
                # manifests, so check 10 sees a satisfied root) exited 0 with no
                # finding at all. Verified reachable and silent before fixing.
                out.append(
                    _find(
                        "root",
                        f"apps/{name}/{base}: a kustomization.yaml reappeared — app dirs are "
                        f"PLAIN build roots now (no such file; Flux autodetects every *.yaml). "
                        f"If one is genuinely needed that is a change of mechanism, not a "
                        f"local fix",
                    )
                )
                continue
            docs = [doc for doc in snap.docs.get(f, []) if doc is not None]
            if not docs:
                out.append(
                    _find("root", f"apps/{name}/{base}: empty YAML — autodetection would drop it silently")
                )
                continue
            for doc in docs:
                if not isinstance(doc, dict) or "apiVersion" not in doc or "kind" not in doc:
                    out.append(
                        _find(
                            "root",
                            f"apps/{name}/{base}: not a Kubernetes manifest (no apiVersion/kind) "
                            f"— this is a PLAIN build root now, so autodetection DROPS the file: "
                            f"it would neither apply nor be reported. Move it out of the app "
                            f"dir, or name it so it is not a .yaml",
                        )
                    )
                    break
                # A Component IS a manifest as far as autodetection is concerned (it has
                # apiVersion+kind), so it gets listed — and kustomize then refuses the
                # build with "cannot be absolute" (verified). validate.sh catches that,
                # but lint is the fast authority and must too. Same reasoning for a
                # Kustomization or a namespace-transformer reappearing as its own file.
                if doc.get("kind") == "Component":
                    out.append(
                        _find(
                            "root",
                            f"apps/{name}/{base}: a kustomize Component in an app dir — app "
                            f"dirs are PLAIN build roots (no components list), so "
                            f"autodetection lists this file and kustomize refuses the build; "
                            f"the retired workload-profile and edge-parentref components are "
                            f"gone from apps",
                        )
                    )
                if doc.get("kind") == "Kustomization" and "namespace" in doc:
                    out.append(
                        _find(
                            "root",
                            f"apps/{name}/{base}: a kustomization setting namespace: — "
                            f"autodetection would apply it, and the kustomize namespace "
                            f"transformer corrupts SOPS metadata pre-decryption "
                            f"(2026-08-21 incident)",
                        )
                    )
            if HAND_APPLIED_RE.search(snap.read_text(f)):
                out.append(
                    _find(
                        "root",
                        f"apps/{name}/{base}: `# hand-applied:` in a plain build root — the "
                        f'marker means "do not apply this", but autodetection applies every '
                        f"manifest in the directory, so the file applies regardless and the "
                        f"marker only misleads. Move it out of the app dir",
                    )
                )

        # Two divergences between what Flux autodetects and what this repo's tooling
        # renders, both currently empty but silent if they ever appear (a file the
        # cluster applies and the offline pass never sees, or vice versa):
        #   - Flux accepts .yml; validate.sh and `mise run render` glob only *.yaml.
        #   - Flux autodetects with --recursive; both renderers list flat. A nested
        #     directory would be applied in-cluster and ignored offline.
        # Asserted as findings rather than "fixed" by widening the globs: the repo is
        # deliberately all-.yaml and flat, so an exception should be a decision someone
        # makes on purpose (and the renderers updated with it), not drift that passes.
        for f in snap.files_under(f"apps/{name}", ".yml"):
            out.append(
                _find(
                    "root",
                    f"apps/{name}/{f.name}: .yml in an app dir — Flux autodetects .yml but the "
                    f"validation pass and `mise run render` glob only *.yaml, so this file "
                    f"would apply in the cluster and never be rendered offline. Rename it to "
                    f".yaml",
                )
            )
        for sub in snap.subdirs(f"apps/{name}"):
            out.append(
                _find(
                    "root",
                    f"apps/{name}/{sub.name}/: subdirectory in an app dir — Flux autodetects "
                    f"--recursive (it would apply manifests inside), while the validation pass "
                    f"and `mise run render` list the directory flat and would ignore them. Keep "
                    f"app dirs flat",
                )
            )
    return out


# -------------------------------------- 11. namespace prune protection
# Every namespace this repo declares — app and infrastructure alike — must carry
# the prune-disabled marker. Without it the namespace is a legitimate GC target,
# and deleting one takes everything inside it: the app's PVCs and secrets, or for
# `database` the shared cluster and every role password.
#
# The marker is a LABEL here. The rendered Kustomizations use an ANNOTATION for the
# same key, and the split is principled rather than drift: the operator stamps its
# OWN labels on those Kustomizations (resourceset.fluxcd.controlplane.io/*), so the
# marker has to ride the annotation there — whereas a namespace is author-owned, so
# a label is available. Labels are also the only AUDITABLE form: `kubectl get ns -l
# kustomize.toolkit.fluxcd.io/prune=disabled` is the one query that answers "is
# anything unprotected?", and a label selector cannot see annotations at all.
#
# (kustomize-controller itself accepts either — fluxcd/pkg ssa/utils/meta.go
# AnyInMetadata reads GetLabels() AND GetAnnotations() case-insensitively. So this
# is a repo-convention check, not a correctness one: an annotated namespace WOULD
# work, which is exactly why the convention needs asserting rather than assuming.)
#
# Scoped to namespaces THIS REPO DECLARES, found by what a manifest says rather
# than by filename. The app side is structural (the app dir IS its namespace), but
# infrastructure has no such mapping: two of the protected namespaces are not
# `namespace.yaml` at all — `truenas-csi` is declared inside the storage driver's
# manifest, and `networking` lives with the edge component's. A check that globbed
# for a conventional filename would have missed both.
#
# History: the app-only scope was deliberate in the ticket that introduced this
# check, and it left six infrastructure namespaces unprotected — including
# `database`, which holds the shared database cluster and every application's role
# password. The reasoning then was that an infrastructure namespace "is governed by
# its own kustomization's lifecycle"; that is true of the Kustomization, not of the
# namespace, which the pruner treats like any other object it once applied.
# Defined in `_common.py` so check 1b and check 11 share the same prune markers.


def has_prune_marker(ns_doc) -> bool:
    """True when a Namespace document carries a prune-disabling LABEL.

    Either key counts, because they protect against different controllers and a
    namespace may be owned by either: the kustomize key guards against
    kustomize-controller (anything a Flux Kustomization once applied), the
    operator key against flux-operator's GC (anything a ResourceSet renders).
    Both are accepted here so the check tests the OUTCOME — is this namespace
    protected from what can delete it? — rather than which controller happens to
    own it. A namespace rendered by the registry carries BOTH.

    Labels only, deliberately. kustomize-controller itself accepts a label OR an
    annotation (fluxcd/pkg ssa/utils/meta.go AnyInMetadata reads both), so an
    annotated namespace WOULD be protected — but it would be invisible to
    `kubectl get ns -l <key>=disabled`, which is the single query that answers
    "is anything unprotected?". A first version of this helper accepted either
    and let an annotation-only namespace pass; verified, and it silently broke
    that audit. Labels are the convention here because they are the only
    SELECTABLE form.
    """
    md = ns_doc.get("metadata")
    if not isinstance(md, dict):
        return False
    labels = md.get("labels")
    if not isinstance(labels, dict):
        return False
    return any(
        isinstance(labels.get(k), str) and labels[k].lower() == PRUNE_DISABLED_VALUE
        for k in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY)
    )


def declared_namespaces(snap: Snapshot) -> dict[str, list[tuple[str, dict]]]:
    """Every Namespace this repo declares: name -> [(declaring file, document)]."""
    found: dict[str, list[tuple[str, dict]]] = {}
    for path in snap.manifest_files():
        for doc in snap.docs.get(path, []):
            if isinstance(doc, dict) and doc.get("kind") == "Namespace":
                md = doc.get("metadata")
                name = md.get("name") if isinstance(md, dict) else None
                if isinstance(name, str) and name:
                    found.setdefault(name, []).append((snap.rel(path), doc))
                else:
                    found.setdefault("", []).append((snap.rel(path), doc))
    return found


def namespaces(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    # App namespaces are no longer a file in the app dir: the App Registry renders
    # them, in its own step, so that a first deploy has a namespace to build into.
    # That is WHY the file is gone — assert the new ownership rather than the old
    # shape, or this check would describe a mechanism the repo no longer uses.
    #
    # What is asserted HERE is the registry's structure: every app row must render
    # a namespace for its own name, in the step that runs before the app. NOTE: the
    # declared-namespaces loop below does NOT cover these — PyYAML parses the
    # registry as one ResourceSet document and does not evaluate the Go template
    # inside spec.steps, so no kind: Namespace docs are collected from it (verified:
    # safe_load_all returns exactly one ResourceSet). Their protection is instead
    # asserted HERE, via the template's unconditional marker lines — which is why
    # those literals are load-bearing, not cosmetic.
    reg = snap.first_doc(snap.abs(REGISTRY))
    # The ResourceSet document's `spec` is check 1b's shape (it names it once, for both
    # ResourceSets), and the steps this check asserts live inside it: an unreadable `spec`
    # is DECLINED here rather than reported as a missing steps list, because "spec.steps is
    # missing" would be a sentence about a file whose `spec` nobody read.
    reg_spec = reg.get("spec")
    spec_readable = reg_spec is None or isinstance(reg_spec, dict)
    # `steps` itself is THIS check's (6 reads the same list for the edge patch and declines
    # on it): an ABSENT one keeps the old sentence below, and one written in another shape is
    # named — `steps: 7` iterated a number in both readers before #416.
    steps = _read_level(
        out,
        "namespace",
        REGISTRY,
        "spec.steps",
        reg_spec.get("steps") if isinstance(reg_spec, dict) else None,
        list,
        "the steps that render the app namespaces — and the prune markers they carry — cannot "
        "be read, so neither they nor the markers are weighed here",
    )
    if spec_readable and steps is not None and not steps:
        out.append(
            _find(
                "namespace",
                "clusters/home/app-registry.yaml: spec.steps is missing — app namespaces are "
                "rendered from it, and a flat `resources` list cannot order the namespace "
                "before the app's own Kustomization builds into it",
            )
        )
    elif spec_readable and steps is not None:
        step_names = [s.get("name") for s in steps if isinstance(s, dict)]
        for required in ("namespace", "app"):
            if required not in step_names:
                out.append(
                    _find(
                        "namespace",
                        f"clusters/home/app-registry.yaml: no {required!r} step (found "
                        f"{step_names}) — the steps exist so the namespace is created before "
                        f"the app's own Kustomization builds into it",
                    )
                )
        ns_step = next((s for s in steps if isinstance(s, dict) and s.get("name") == "namespace"), None)
        if ns_step is not None:
            tpl = ns_step.get("resourcesTemplate")
            if not isinstance(tpl, str):
                out.append(
                    _find(
                        "namespace",
                        "clusters/home/app-registry.yaml: the 'namespace' step must use "
                        "resourcesTemplate — the template owns the mandatory prune labels so a "
                        "row cannot omit them",
                    )
                )
            else:
                # The markers must be UNCONDITIONAL literal lines in the template, not
                # merged from row data: `merge` is unavailable in metadata.labels
                # (verified against the pinned operator), so a row-supplied label map
                # would be the only source and a row that omitted it would render an
                # unprotected namespace.
                for key in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY):
                    if f"{key}: {PRUNE_DISABLED_VALUE}" not in tpl:
                        out.append(
                            _find(
                                "namespace",
                                f"clusters/home/app-registry.yaml: the namespace template lacks "
                                f"the literal `{key}: {PRUNE_DISABLED_VALUE}` line — both markers "
                                f"are required, and they must be unconditional so no row can "
                                f"render an unprotected namespace",
                            )
                        )
        # The rendered Kustomization must carry BOTH prune annotations, or row
        # removal misbehaves in opposite directions: without the operator key the
        # operator's GC DELETES it (empirically verified 2026-10-10 — the kustomize
        # key does not stay the operator's GC) and the KS deletion finalizer prunes
        # the app's objects, the exact destruction the manual-runbook documents exist
        # to prevent; without the kustomize key, root-sync-era prune is rearmed.
        app_step = next((s for s in steps if isinstance(s, dict) and s.get("name") == "app"), None)
        if app_step is not None:
            # A `resources` list in another shape is a namespace this check cannot see the
            # prune annotations of, and the sentence below already says what that costs: a
            # reshaped list "would silently stop asserting the prune annotations". Check 6
            # reads the same list for the HTTPRoute patch and declines on it likewise.
            app_resources = app_step.get("resources")
            found_ks = False
            for res in app_resources if isinstance(app_resources, list) else []:
                if not (isinstance(res, dict) and res.get("kind") == "Kustomization"):
                    continue  # not a rendered Kustomization: no prune annotations to read
                found_ks = True
                # The rendered Kustomization's `metadata` and its annotations are shapes too,
                # and they are THIS check's (the prune annotations are the subject):
                # `metadata: 7` was an `AttributeError`, and an annotations map nobody can read
                # declines the two assertions below rather than reporting a marker per key.
                metadata = _read_level(
                    out,
                    "namespace",
                    f"{REGISTRY} app step",
                    "resources[].metadata",
                    res.get("metadata"),
                    dict,
                    "the annotations that decide whether removing a row prunes this app "
                    "cannot be read, so neither marker is weighed here",
                )
                if metadata is None:
                    continue
                ann = _read_level(
                    out,
                    "namespace",
                    f"{REGISTRY} app step",
                    "resources[].metadata.annotations",
                    metadata.get("annotations"),
                    dict,
                    "the annotations that decide whether removing a row prunes this app "
                    "cannot be read, so neither marker is weighed here",
                )
                if ann is None:
                    continue
                for key in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY):
                    if ann.get(key) != PRUNE_DISABLED_VALUE:
                        out.append(
                            _find(
                                "namespace",
                                f"clusters/home/app-registry.yaml: the 'app' step's Kustomization "
                                f"lacks annotation {key}: {PRUNE_DISABLED_VALUE} — without BOTH, "
                                f"removing a row either GCs the Kustomization and prunes the app "
                                f"(operator key missing) or rearms kustomize-controller prune "
                                f"(kustomize key missing)",
                            )
                        )
            if not found_ks:
                out.append(
                    _find(
                        "namespace",
                        "clusters/home/app-registry.yaml: the 'app' step renders no Kustomization "
                        "— every row's Kustomization is rendered here, and an empty or reshaped "
                        "resources list would silently stop asserting the prune annotations",
                    )
                )

    # A bridge file back in an app dir is the exact regression this layout removed:
    # the registry renders the namespace, so a second declaration in the app build
    # means two owners of one namespace (and, before the registry did it, was the
    # hand-written workaround for the first-deploy race). Verified silent: a bridge
    # file passes kustomize, passes kubeconform, and only the DIFFERENCE between two
    # declarations drifts — nothing else notices.
    for name in sorted(snap.apps):
        bridge = snap.abs(f"apps/{name}/namespace.yaml")
        if snap.exists(bridge):
            out.append(
                _find(
                    "namespace",
                    f"apps/{name}/namespace.yaml: bridge file — app namespaces are rendered by "
                    f"the App Registry (clusters/home/app-registry.yaml, 'namespace' step), not "
                    f"declared in the app build. Delete this file; the registry already applies "
                    f"the namespace before this app's Kustomization exists",
                )
            )

    declared = declared_namespaces(snap)
    if "" in declared:
        for src, _doc in declared[""]:
            out.append(
                _find(
                    "namespace",
                    f"{src}: Namespace document has no usable metadata.name — cannot tell which "
                    f"namespace it declares",
                )
            )

    # Every OTHER namespace this repo declares must carry the marker too. No
    # directory mapping exists here, so the finding names the DECLARING FILE.
    #
    # NOT scoped to a directory: an earlier version skipped anything outside
    # infrastructure/, which was a fail-open guard — a Namespace declared under
    # clusters/ (the ResourceSets) would have been silently unchecked, because the
    # app loop cannot see it either. Verified: dropping an unlabelled Namespace into
    # clusters/home/ passed green. The only exclusion is a namespace the app loop
    # already covered, so nothing is missed by construction.
    # EVERY declared Namespace document, individually. The first version skipped any
    # name that was also an app, on the assumption that the app loop covered it — but
    # the app check only read `apps/<name>/namespace.yaml`, so a SECOND declaration
    # of the same name elsewhere went unchecked (verified: an unlabelled `qui`
    # Namespace dropped into clusters/ passed green). Every declaring file is now
    # judged on its own, and a name declared in two places is reported per file.
    # App namespaces themselves live in the registry's template string (invisible
    # here — see the registry-structure check above); the app-dir half of this loop
    # only fires if a bridge file reappears.
    for ns_name in sorted(n for n in declared if n):
        for src, doc in declared[ns_name]:
            if src == f"apps/{ns_name}/namespace.yaml":
                continue  # already failed above as a bridge file; don't double-report
            if not has_prune_marker(doc):
                out.append(
                    _find(
                        "namespace",
                        f"{src}: Namespace {ns_name!r} lacks the {PRUNE_DISABLED_KEY}: "
                        f"{PRUNE_DISABLED_VALUE} label — this repo declares it, so the pruner "
                        f"may delete it and cascade. Use a label, not an annotation, so "
                        f"`kubectl get ns -l {PRUNE_DISABLED_KEY}=disabled` sees it",
                    )
                )
    return out


# -------------------------------------- 12. HTTPRoute backend vs HelmRelease
# A route names the service and port its traffic reaches. Neither is free-form:
# app-template derives the service name from the release, so a route can name a
# service that does not exist and nothing notices until traffic arrives as a
# 404/503 with no hint that the manifest was wrong.
#
# The naming rule, verified against the LIVE cluster rather than inferred from
# docs or the chart source:
#   ONE service  => `<releaseName>`            (qbittorrent-private's is
#                                               `qbittorrent`, its releaseName,
#                                               NOT its directory)
#   TWO or more  => `<releaseName>-<key>`      (immich-main + immich-machine-learning,
#                                               syncthing-main + syncthing-p2p,
#                                               authelia-... + vaultwarden-...)
# `kubectl get svc -A` was the ground truth: every service name in this repo is
# what the cluster actually created, not what the chart docs suggested.
#
# Both sides of the disagreement are reported (the route's claim and what the
# release declares), because "service not found" alone sends the reader hunting.
#
# Three shape facts taken from authority rather than assumed:
#  - `enabled: false` on a service key means it does NOT render. Verified against
#    the chart's own instance schema (bjw-s-labs/helm-charts common-5.2.1
#    charts/library/common/schemas/service.json, $ref'd by app-template 5.3.0's
#    values.schema.json): `enabled`, boolean, default true, "Set to false to
#    disable the Service". So disabled keys are excluded BEFORE the
#    single-vs-multi decision — otherwise one disabled service would rename the
#    rendered one to `<rel>-<key>` and flag a route that is actually correct.
#  - an OMITTED backendRef `port` is asserted here, because nothing downstream
#    catches it: the Gateway API schema treats `port` as optional, and kubeconform
#    answers "HTTPRoute ... is valid" with the port deleted (verified).
#  - EVERY helmrelease.yaml in the app dir contributes, not just the first: an app
#    with a second release would otherwise be checked against an incomplete set of
#    names. No app has two today; aggregating costs one loop and the failure mode
#    it prevents is a false accusation.
def routes(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    # THE ROUTE DOCUMENT'S SHAPE IS THIS CHECK'S (#416), and it is taken over EVERY route
    # file, not only the app ones: `first_doc` guarantees the top document is a mapping and
    # nothing below it, while `spec`, `hostnames`, `rules` and each rule are shapes a YAML
    # file can put something else in. Three other readers walk the same documents — 6's
    # parentRefs rule, the retired-filter check, and `route_hosts`, whose map 4b, 4c and 18
    # all derive from — so the shape is named ONCE here and those readers decline on it.
    # A rule entry that is not a mapping is named by INDEX (`spec.rules[2]`), the way
    # `_header_names` names a bad header: "rule 2 is a number" and "no rule carries a
    # backendRef" are different facts, and only the first one is unreadable.
    readable_rules: dict[pathlib.Path, list[dict]] = {}
    for path in route_files(snap):
        rel = snap.rel(path)
        spec = _read_level(
            out,
            "route",
            rel,
            "spec",
            snap.first_doc(path).get("spec"),
            dict,
            "the hostnames this route serves and the backendRefs it sends cannot be read "
            "here, so neither is weighed",
        )
        if spec is None:
            continue
        hostnames = _read_level(
            out,
            "route",
            rel,
            "spec.hostnames",
            spec.get("hostnames"),
            list,
            "the names this route serves cannot be read, so which rows and gate classes "
            "they are judged against is not weighed here",
        )
        for i, host in enumerate(hostnames if isinstance(hostnames, list) else []):
            if not isinstance(host, str):
                out.append(
                    _find(
                        "route",
                        _unreadable_shape(
                            rel,
                            f"spec.hostnames[{i}]",
                            host,
                            "a hostname",
                            "a hostname is a string, and the name this entry claims to serve "
                            "cannot be read — so which row's Gate Class it is judged against is "
                            "not weighed here",
                        ),
                    )
                )
        rules = _read_level(
            out,
            "route",
            rel,
            "spec.rules",
            spec.get("rules"),
            list,
            "the backendRefs this route sends cannot be read, so which service it reaches is "
            "not weighed here",
        )
        if rules is None:
            continue
        kept: list[dict] = []
        for i, rule in enumerate(rules):
            if not isinstance(rule, dict):
                out.append(
                    _find(
                        "route",
                        _unreadable_shape(
                            rel,
                            f"spec.rules[{i}]",
                            rule,
                            "a mapping",
                            "a rule that is not a mapping carries no backendRefs, so which "
                            "service this route reaches is not weighed here",
                        ),
                    )
                )
                continue
            refs = rule.get("backendRefs")
            if refs is not None and not isinstance(refs, list):
                out.append(
                    _find(
                        "route",
                        _unreadable_shape(
                            rel,
                            f"spec.rules[{i}].backendRefs",
                            refs,
                            "a list",
                            "the services this rule reaches cannot be read, so whether they "
                            "exist is not weighed here",
                        ),
                    )
                )
                continue
            kept.append(rule)
        readable_rules[path] = kept

    for name in sorted(snap.apps):
        route_file = snap.abs(f"apps/{name}/httproute.yaml")
        if not snap.exists(route_file):
            continue
        route = snap.first_doc(route_file)
        if not isinstance(route, dict):
            out.append(_find("route", f"apps/{name}/httproute.yaml: not a mapping"))
            continue
        hr_files = helmreleases(snap, name)
        if not hr_files:
            out.append(
                _find(
                    "route",
                    f"apps/{name}: has an HTTPRoute but no *helmrelease.yaml to derive its "
                    f"service from",
                )
            )
            continue
        declared: dict[str, set[int]] = {}
        for hr_file in hr_files:
            hr = snap.first_doc(hr_file)
            # A HelmRelease's `spec` is check 6's shape (the chart source is the field it
            # asserts), and so is `values`: 6 reads it for EVERY HelmRelease, while this loop
            # only reaches the ones with a route. So both are 6's findings and this check
            # declines them here — the shape arrives once, where every file is weighed.
            hr_spec = hr.get("spec") if isinstance(hr, dict) else {}
            if not isinstance(hr_spec, dict):
                continue  # check 6 owns a HelmRelease `spec` that is not a mapping
            release = hr_spec.get("releaseName")
            # The derivation depends on releaseName existing at all; without it the
            # service name is whatever the chart defaults to, which is not `name`.
            if not isinstance(release, str) or not release:
                out.append(
                    _find(
                        "route",
                        f"apps/{name}/{hr_file.name}: missing spec.releaseName — the route's "
                        f"backend service name is derived from it",
                    )
                )
                continue
            values = hr_spec.get("values")
            if not isinstance(values, dict):
                continue  # check 6 owns a `values` that is not a mapping (absent reads as none)
            # `values.service` is THIS check's: no other reader looks inside `values`, and a
            # `service` in another shape is a value the file WROTE — so "no enabled
            # values.service" is the one thing that cannot be said about it.
            services = _read_level(
                out,
                "route",
                f"apps/{name}/{hr_file.name}",
                "spec.values.service",
                values.get("service"),
                dict,
                "the services the chart renders — and so the name this route must send to — "
                "cannot be read here, so its backend is not weighed",
            )
            if services is None:
                continue
            global_vals = _read_level(
                out,
                "route",
                f"apps/{name}/{hr_file.name}",
                "spec.values.global",
                values.get("global"),
                dict,
                "the chart's name-affecting `global` flags cannot be read here, so whether this "
                "check's `<releaseName>` rule still holds is not weighed",
            )
            if global_vals is None:
                continue
            if global_vals.get("alwaysAppendIdentifierToResourceName"):
                out.append(
                    _find(
                        "route",
                        f"apps/{name}/{hr_file.name}: "
                        f"global.alwaysAppendIdentifierToResourceName is set, which appends the "
                        f"identifier to EVERY service name — check 12 derives bare `<releaseName>` "
                        f"for single-service releases and would be wrong",
                    )
                )
                continue
            active = {
                k: v for k, v in services.items() if isinstance(v, dict) and v.get("enabled", True) is not False
            }
            if not active:
                out.append(
                    _find(
                        "route",
                        f"apps/{name}/{hr_file.name}: no enabled values.service, so the route's "
                        f"backend cannot be derived",
                    )
                )
                continue

            for key, svc in active.items():
                # The chart's naming function (determineResourceNameFromValues) has
                # escape hatches that OVERRIDE the release-name derivation:
                # forceRename, prefix, suffix, and the global
                # alwaysAppendIdentifierToResourceName flag. None is used in this repo
                # today (verified across all apps), but if one appears the expected
                # name below would be wrong and the check would accuse a correct
                # route. Refuse to guess instead.
                for field in ("forceRename", "prefix", "suffix"):
                    if svc.get(field):
                        out.append(
                            _find(
                                "route",
                                f"apps/{name}/{hr_file.name}: service.{key}.{field} is set, which "
                                f"overrides the `<releaseName>` name rule this check derives "
                                f"from — teach check 12 the override before relying on it",
                            )
                    )
                svc_name = release if len(active) == 1 else f"{release}-{key}"
                ports = {
                    p.get("port")
                    for p in ((svc.get("ports") or {}).values())
                    if isinstance(p, dict) and isinstance(p.get("port"), int)
                }
                declared[svc_name] = ports
        if not declared:
            continue
        for rule in readable_rules.get(route_file, []):
            for ref in rule.get("backendRefs") or []:
                if not isinstance(ref, dict):
                    # not a mapping: it names no service, so there is no name to compare with
                    # the release's (the LIST's own shape was read above).
                    continue
                ref_name, ref_port = ref.get("name"), ref.get("port")
                if ref_name not in declared:
                    out.append(
                        _find(
                            "route",
                            f"apps/{name}/httproute.yaml: backendRef names service {ref_name!r}, "
                            f"but the release declares {sorted(declared)}",
                        )
                    )
                elif ref_port is None:
                    out.append(
                        _find(
                            "route",
                            f"apps/{name}/httproute.yaml: backendRef {ref_name!r} has no port, "
                            f"but that service exposes {sorted(declared[ref_name])}",
                        )
                    )
                elif isinstance(ref_port, int) and ref_port not in declared[ref_name]:
                    out.append(
                        _find(
                            "route",
                            f"apps/{name}/httproute.yaml: backendRef {ref_name!r} uses port "
                            f"{ref_port}, but that service exposes {sorted(declared[ref_name])}",
                        )
                    )
    return out


