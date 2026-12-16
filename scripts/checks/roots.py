"""Checks 10, 10b, 11, 12: build roots, plain roots, namespaces, and HTTPRoute backends."""

from __future__ import annotations

import os
import re

from lintrepo import Finding
from lintrepo import Snapshot

import buildroots
import registrytemplate
import routemodel
import yamlshape
from ._common import (
    _find,
    _read_list,
    _read_mapping,
    _shape_finding,
    helmreleases,
    read_routes,
    registry_template,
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
# Root discovery mirrors validate.sh (kustomization.yaml dirs, minus Components) and comes from
# the SAME model: `buildroots.RootInventory`, which also answers whose tree a file is in. PLAIN
# dirs (no kustomization.yaml) need no check by construction: Flux synthesizes a kustomization from
# the directory's YAML files, so every manifest there applies and there is nothing to omit.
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
        entries = _read_list(
            out,
            "root",
            where,
            kdoc,
            key,
            why="the files this root lists cannot be read, so whether a manifest here ever "
            "applies is not weighed",
        )
        if entries is None:
            return None
        good_entries, errs = yamlshape.items(entries, key, str, want="a file path")
        for err in errs:
            out.append(
                _shape_finding(
                    "root",
                    where,
                    err,
                    "an entry that names no file vouches for nothing, so whether the "
                    "manifest it meant ever applies is not weighed",
                )
            )
        raw.extend(entry for _, entry in good_entries)
    for key in GENERATOR_KEYS:
        generators = _read_list(
            out,
            "root",
            where,
            kdoc,
            key,
            why="the files this root's generators read cannot be read, so whether a manifest here "
            "ever applies is not weighed",
        )
        if generators is None:
            return None
        for gi, gen in enumerate(generators):
            gen_map = _read_mapping(
                out,
                "root",
                where,
                gen,
                prefix=f"{key}[{gi}]",
                why="a generator that is not a mapping names no `files` list, so the "
                "files it would read are not weighed",
            )
            if gen_map is None:
                return None
            files = _read_list(
                out,
                "root",
                where,
                gen_map,
                "files",
                prefix=f"{key}[{gi}]",
                why="the files this generator reads cannot be read, so whether they apply is not "
                "weighed",
            )
            if files is None:
                return None
            for f in files:
                # Kustomize's `files` entry is `[key=]source`: the RIGHT side is the
                # file, the left is the ConfigMap/Secret key it is stored under.
                # split("=", 1) — a filename may itself contain "=".
                if not isinstance(f, str):
                    out.append(
                        _shape_finding(
                            "root",
                            where,
                            yamlshape.ShapeError(f"{key}[{gi}].files", type(f).__name__, "a file path"),
                            "an entry that is not a path vouches for no file, so whether the "
                            "file it meant ever applies is not weighed",
                        )
                    )
                    return None
                raw.append(f.split("=", 1)[1] if "=" in f else f)
    # `./name` and `name` are the same reference; normpath settles both plus any
    # redundant separators, so the comparison below is a plain path equality.
    return {os.path.normpath(str(e).strip().removeprefix("./")) for e in raw}


def _root_inventory(snap: Snapshot) -> buildroots.RootInventory:
    return snap.cached("root_inventory", lambda: buildroots.classify_snapshot(snap))


def build_roots(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    inventory = _root_inventory(snap)
    for rel_dir in inventory.kustomization_roots:
        kf = snap.abs(f"{rel_dir}/kustomization.yaml")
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
        refs = referenced_files(kdoc, out, snap.rel(kf))
        if refs is None:
            # The reference list is unreadable and was named above: over it this rule would
            # accuse every manifest in the root of never applying.
            continue
        for path in snap.files_below(rel_dir):
            if path == kf or path.suffix not in (".yaml", ".yml"):
                continue
            # A nested kustomization is a build root of its own (and a Component's tree belongs to
            # the root that names it): the inventory says which directories those are, so this
            # check no longer walks each path's parents hunting for one.
            if not inventory.owns_file(rel_dir, snap.rel(path)):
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
    for rel_dir, is_app in _root_inventory(snap).plain_roots:
        kind_noun = "an app dir" if is_app else "a plain root"
        for f in snap.files_under(rel_dir):
            base = f.name
            if base == "kustomization.yaml":
                # App dirs are strictly plain (#72): a reappearing kustomization.yaml there is a
                # finding even if it happens to satisfy check 10.
                out.append(
                    _find(
                        "root",
                        f"{rel_dir}/{base}: a kustomization.yaml reappeared — app dirs are "
                        f"PLAIN build roots now (no such file; Flux autodetects every *.yaml). "
                        f"If one is genuinely needed that is a change of mechanism, not a "
                        f"local fix",
                    )
                )
                continue
            docs = [doc for doc in snap.docs.get(f, []) if doc is not None]
            if not docs:
                out.append(
                    _find("root", f"{rel_dir}/{base}: empty YAML — autodetection would drop it silently")
                )
                continue
            for doc in docs:
                if not isinstance(doc, dict) or "apiVersion" not in doc or "kind" not in doc:
                    out.append(
                        _find(
                            "root",
                            f"{rel_dir}/{base}: not a Kubernetes manifest (no apiVersion/kind) "
                            f"— this is a PLAIN build root now, so autodetection DROPS the file: "
                            f"it would neither apply nor be reported. Move it out of {rel_dir}, "
                            f"or name it so it is not a .yaml",
                        )
                    )
                    break
                if doc.get("kind") == "Component":
                    out.append(
                        _find(
                            "root",
                            f"{rel_dir}/{base}: a kustomize Component in {kind_noun} — plain "
                            f"build roots have no components list, so autodetection lists this "
                            f"file and kustomize refuses the build",
                        )
                    )
                if doc.get("kind") == "Kustomization" and "namespace" in doc:
                    out.append(
                        _find(
                            "root",
                            f"{rel_dir}/{base}: a kustomization setting namespace: — "
                            f"autodetection would apply it, and the kustomize namespace "
                            f"transformer corrupts SOPS metadata pre-decryption "
                            f"(2026-08-21 incident)",
                        )
                    )
            if HAND_APPLIED_RE.search(snap.read_text(f)):
                out.append(
                    _find(
                        "root",
                        f"{rel_dir}/{base}: `# hand-applied:` in a plain build root — the "
                        f'marker means "do not apply this", but autodetection applies every '
                        f"manifest in the directory, so the file applies regardless and the "
                        f"marker only misleads. Move it out of {rel_dir}",
                    )
                )

        # Two divergences between what Flux autodetects and what this repo's tooling renders:
        # `.yml` files and nested directories without their own kustomization.yaml.
        for f in snap.files_under(rel_dir, ".yml"):
            out.append(
                _find(
                    "root",
                    f"{rel_dir}/{f.name}: .yml in {kind_noun} — Flux autodetects .yml but the "
                    f"validation pass and `mise run render` glob only *.yaml, so this file "
                    f"would apply in the cluster and never be rendered offline. Rename it to "
                    f".yaml",
                )
            )
        for sub in snap.subdirs(rel_dir):
            if snap.exists(f"{snap.rel(sub)}/kustomization.yaml"):
                continue  # nested kustomization root (e.g. clusters/home/flux-system) builds itself
            out.append(
                _find(
                    "root",
                    f"{rel_dir}/{sub.name}/: subdirectory in {kind_noun} — Flux autodetects "
                    f"--recursive (it would apply manifests inside), while the validation pass "
                    f"and `mise run render` list the directory flat and would ignore them. Keep "
                    f"plain roots flat",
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
#
# The marker vocabulary (`scripts/reporead.py`) and template/namespace checks
# (`scripts/registrytemplate.py`) feed check 11; this check reads declarations and files
# their diagnostics under `[namespace]`.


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
    # App namespaces are no longer a file in the app dir: the App Registry renders them,
    # in its own step, so that a first deploy has a namespace to build into. That is WHY
    # the file is gone — assert the new ownership rather than the old shape, or this check
    # would describe a mechanism the repo no longer uses.
    #
    # The registry's structure is asserted from what its TEMPLATE says, not from a
    # `kind: Namespace` document: PyYAML parses the registry as one ResourceSet and does
    # not evaluate the Go template inside `spec.steps`, so no namespace document is
    # collected from it anywhere. `registrytemplate` owns that half (#476); this check
    # files its sentences under `[namespace]`.
    tmpl = registry_template(snap)
    out.extend(_find("namespace", msg) for msg in registrytemplate.namespace_problems(tmpl))

    # A bridge file back in an app dir is the exact regression this layout removed:
    # the registry renders the namespace, so a second declaration in the app build
    # means two owners of one namespace (and, before the registry did it, was the
    # hand-written workaround for the first-deploy race).
    bridges = [name for name in snap.apps if snap.exists(f"apps/{name}/namespace.yaml")]
    out.extend(_find("namespace", msg) for msg in registrytemplate.bridge_problems(bridges))

    # Every OTHER namespace this repo declares must carry the marker too. No directory
    # mapping exists here, so the finding names the DECLARING FILE — and a name declared
    # twice is reported per file. The bridge files above are excused: they already failed
    # as the duplicate they are, and one file gets one sentence.
    #
    # NOT scoped to a directory: an earlier version skipped anything outside
    # infrastructure/, which was a fail-open guard — a Namespace declared under clusters/
    # (the ResourceSets) would have been silently unchecked, because the app loop cannot
    # see it either. Verified: dropping an unlabelled Namespace into clusters/home/ passed
    # green. App namespaces themselves live in the registry's template string (invisible
    # here — see `registrytemplate`); the app-dir half of this loop only fires when a
    # bridge file reappears.
    declared = declared_namespaces(snap)
    excused = {f"apps/{name}/namespace.yaml" for name in bridges}
    out.extend(
        _find("namespace", msg)
        for msg in registrytemplate.declared_problems(declared, excused=excused)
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
#   ONE service  => `<releaseName>`            (qbittorrent's is `qbittorrent`,
#                                               the releaseName field — never a
#                                               name derived from the directory)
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
# ------------------------------------------------ 12. HTTPRoute <-> HelmRelease
# The Route Model is `scripts/routemodel.py`: route document shape checks and
# HelmRelease backend service/port derivation live behind `routemodel.diagnose`.
def routes(snap: Snapshot) -> list[Finding]:
    """Check 12: adapt Snapshot to `routemodel.diagnose`."""
    route_docs = read_routes(snap)
    app_releases = {
        name: [(hr_file.name, snap.first_doc(hr_file)) for hr_file in helmreleases(snap, name)]
        for name in sorted(snap.apps)
    }
    return [_find("route", msg) for msg in routemodel.diagnose(route_docs, app_releases)]


