#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Consistency lint: the repo's seams, cross-checked (CONTEXT.md vocabulary).

Checks the invariants that today hold only by convention:

  1. App Registry rows <-> apps/ dirs                    (1:1, path shape)
  2. Hardlink Substrate rows ⊆ app dirs; media claim => row
  3. Database sets: pg-* <-> role-password-* <-> registry DB deps
     <-> Cluster spec.managed.roles (the leg no other check can see, and the
     one whose absence fails only in-cluster: `role "<app>" does not exist`)
  4. deps matrix: route => traefik; GPU => gpu-operator
  5. Workload Profile: exactly one profile component per app
  6. Edge ParentRef contract: httproute.yaml <=> edge-parentref component;
     hand-written parentRefs only without the component
  7. Edge SSO: no `namespace:` in ANY app kustomization (retired with the
     component 2026-08-31); route authelia-forward-auth filter <=> edge-sso row
  8. Chart source uniformity: chartRef -> OCIRepository app-template; no
     per-app chart/version blocks
  9. No hand-rolled scheduling under defaultPodOptions (the profile component
     owns nodeSelector/tolerations)
 10. Build-root boundary: every manifest in a kustomization root is either
     referenced by it or marked `# hand-applied` — an unlisted manifest never
     applies and nothing else can see it (walked recursively, stopping at
     nested roots)
 11. App namespace protection: every apps/<app>/namespace.yaml carries the
     prune-disabled LABEL (label, not annotation — the auditable form) and names
     the app dir — the app IS its namespace, and without the marker a prune cycle
     may delete it and everything in it

 12. HTTPRoute backend: the route's service name and port are derived from the
     HelmRelease (releaseName + the service keys), so a route naming a service
     the app does not declare — or the wrong port — fails here instead of
     surfacing as a 404/503 when traffic arrives

Check 3 compares role names against the DB-side sets (pg-<stem>.yaml /
role-password-<stem>.sops.yaml), never against app namespaces: role name and
namespace are allowed to differ — CONTEXT.md Role-Password Mirror documents the
override pattern, where hapi-hub's namespace holds role `hapi`.

Check 12 encodes app-template's service-naming rule (verified against the live
cluster, not inferred): ONE service => the service is named `<releaseName>`;
MORE than one => `<releaseName>-<key>`. So qbittorrent-private's single service is
`qbittorrent` (its releaseName, not its directory), while gitea's two are
`gitea-main` and `gitea-ssh`.

Exit 0 = repo consistent; 1 = violations listed; 2 = unreadable input.
Stdlib + PyYAML only — same dependency posture as the add-app skill's verify
step (kislyuk yq chokes on multi-doc; python yaml is the repo-blessed parser).
pyyaml itself is declared in the PEP 723 header above: `uv run --script
scripts/lint.py` (validate.sh does) provisions and caches it — no pip install.
"""

import glob
import os
import re
import sys
from typing import NoReturn

import yaml

FAILURES = []


def fail(check, msg):
    FAILURES.append(f"  [{check}] {msg}")


def die(path, err) -> NoReturn:
    print(f"LINT ERROR: cannot read/parse {path}: {err}", file=sys.stderr)
    sys.exit(2)


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return list(yaml.safe_load_all(f))
    except (OSError, yaml.YAMLError) as e:
        die(path, e)


# Paths already reported as shape-invalid, so a file read by several checks
# (checks 5 and 8 each walk helmreleases) is named once, not once per reader.
# Keyed on the REAL path: callers reach the same file through different strings
# (os.path.join in one check, a glob in another), and those compare unequal as
# written — verified: qui's helmrelease is read twice and the first version of
# this set reported the same file twice.
SHAPE_REPORTED: set[str] = set()


def first_doc(path):
    """The file's first document, GUARANTEED to be a mapping.

    Returns {} when the file holds no document at all (empty, comment-only).

    A first document that parses to something other than a mapping — a list, a
    scalar, a bare number, or an explicit `null` — cannot be read as a manifest,
    so it is reported as a shape violation and {} is returned. Reporting rather
    than dying is deliberate, and it is what check 10 already decided for the
    same situation: a process that exits on the first malformed file takes the
    whole lint — and the pre-push gate — down with it, hiding every other
    finding in the run. The run continues, so nothing else is masked.

    Cost of that choice, measured rather than guessed: because the other checks
    keep reading, one malformed file also provokes their complaints about the now
    empty result (app-registry.yaml: 83 findings, infra-pivot.yaml: 59, versus
    3-8 for the app-level files). The shape violation is reported FIRST via check
    order, so the cause is findable above the noise. Reporting once per path
    keeps that from doubling when two checks read the same file.

    Validating the RAW first document, not the post-filter one, is what lets
    `null` be named: `[d for d in docs if d]` turns an explicit `null` into zero
    documents, indistinguishable from an empty file, which is exactly the shape
    this function exists to catch.

    History: all eight call sites used to crash here with
    `AttributeError: 'list' object has no attribute 'get'`; the guard belongs at
    this one seam rather than repeated at every caller.
    """
    docs = list(load(path))
    if not docs:
        return {}
    doc = docs[0]
    if not isinstance(doc, dict):
        key = os.path.realpath(path)
        if key not in SHAPE_REPORTED:
            SHAPE_REPORTED.add(key)
            fail(
                "shape",
                f"{os.path.relpath(path, REPO)}: first document is {type(doc).__name__}, "
                f"not a mapping — a manifest must be a YAML mapping",
            )
        return {}
    return doc


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        die(path, e)


def stem_set(directory, pattern, regex):
    """Names extracted from files matching glob `pattern`, via capture in `regex`."""
    names = set()
    for f in glob.glob(os.path.join(directory, pattern)):
        m = re.match(regex, os.path.basename(f))
        if m:
            names.add(m.group(1))
    return names


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIRS = sorted(
    d for d in glob.glob(os.path.join(REPO, "apps", "*")) if os.path.isdir(d)
)
APPS = {os.path.basename(d): d for d in APP_DIRS}


def helmreleases(app_dir):
    return sorted(glob.glob(os.path.join(app_dir, "*helmrelease.yaml")))


# ---------------------------------------------------------------- 1. registry
VALID_PROFILES = {"proxy", "no-proxy", "gpu"}
registry_doc = first_doc(os.path.join(REPO, "clusters/home/app-registry.yaml"))
rows = registry_doc.get("spec", {}).get("inputs", [])
reg_apps = {r["name"]: r for r in rows}

for name, row in reg_apps.items():
    if row.get("path") != f"apps/{name}":
        fail("registry", f"row {name}: path {row.get('path')!r} != 'apps/{name}'")
    prof = row.get("profile")
    if prof not in VALID_PROFILES:
        fail(
            "profile",
            f"registry row {name}: profile must be one of {sorted(VALID_PROFILES)}, got {prof!r}",
        )
for name in sorted(set(APPS) - set(reg_apps)):
    fail("registry", f"apps/{name} exists but has no App Registry row")
for name in sorted(set(reg_apps) - set(APPS)):
    fail("registry", f"App Registry row {name} points at missing apps/{name}")


def deps_of(name):
    return {d["name"] for d in reg_apps.get(name, {}).get("deps", [])}


# ------------------------------------------------------- 2. hardlink substrate
substrate_doc = first_doc(os.path.join(REPO, "clusters/home/hardlink-substrate.yaml"))
substrate = {r["name"] for r in substrate_doc.get("spec", {}).get("inputs", [])}
for name in sorted(substrate - set(APPS)):
    fail("substrate", f"row {name} points at missing apps/{name}")

for name, d in APPS.items():
    text = "".join(read_text(f) for f in helmreleases(d))
    claims_media = re.search(r"claimName:\s*media\b", text)
    if claims_media and name not in substrate:
        fail("substrate", f"apps/{name} mounts PVC 'media' but has no substrate row")
    if name in substrate and not claims_media:
        fail("substrate", f"apps/{name} has a substrate row but mounts no PVC 'media'")

# ------------------------------------------------------------- 3. DB sets
cnpg_dir = os.path.join(REPO, "infrastructure/database/cnpg-cluster")
pg_apps = stem_set(cnpg_dir, "pg-*.yaml", r"pg-(.+)\.yaml$")
rp_apps = stem_set(
    cnpg_dir, "role-password-*.sops.yaml", r"role-password-(.+)\.sops\.yaml$"
)
if pg_apps != rp_apps:
    fail(
        "db",
        f"pg-* set != role-password-* set: only-pg={sorted(pg_apps - rp_apps)} only-rp={sorted(rp_apps - pg_apps)}",
    )

INFRA_DB_APPS = {"grafana"}  # pg- consumers that are infra, not App Registry apps
# Documented naming exceptions (CONTEXT.md Role-Password Mirror: role != ns is fine)
DB_STEM_OVERRIDES: dict[str, str] = {"hapi-hub": "hapi"}


def db_stem(app_name: str) -> str:
    return DB_STEM_OVERRIDES.get(app_name, app_name)


expected_db_apps: set[str] = {
    db_stem(n) for n in reg_apps if "infra-database-cluster" in deps_of(n)
}
if pg_apps != (expected_db_apps | INFRA_DB_APPS):
    only_pg = sorted(pg_apps - expected_db_apps - INFRA_DB_APPS)
    only_dep = sorted(expected_db_apps - pg_apps)
    fail("db", f"pg-* set != registry DB apps: only-pg={only_pg} only-dep={only_dep}")
for name in sorted(pg_apps - INFRA_DB_APPS - set(DB_STEM_OVERRIDES.values())):
    d = deps_of(name)
    if "infra-database-cluster" not in d:
        fail(
            "db",
            f"pg-{name}.yaml exists but registry row lacks dep infra-database-cluster",
        )
    if "reflector" not in d:
        fail("db", f"pg-{name}.yaml exists but registry row lacks dep reflector")

# The Cluster's managed roles are the third leg of the same fact, and the ONLY
# one no other check can see. A Database CR names an `owner` role that cnpg will
# NOT create — the role must pre-exist from `spec.managed.roles` in the Cluster,
# or the CR fails in-cluster with `role "<app>" does not exist`. That is not
# hypothetical: it broke multica's first deploy (commit 2f86a0d). Nothing
# asserted it, so a missing role passed render + kubeconform + this lint and
# surfaced only in the cluster.
#
# Compared on the DB side (role name <-> pg-<stem>.yaml) rather than against app
# namespaces, deliberately: role name and namespace are allowed to differ
# (CONTEXT.md Role-Password Mirror documents the override pattern — hapi-hub's
# namespace holds role `hapi`), so the invariant must not assume they match.
cluster_doc = first_doc(os.path.join(cnpg_dir, "cluster.yaml"))
role_list = (cluster_doc.get("spec", {}).get("managed", {}) or {}).get("roles", [])
# A malformed role entry must fail the lint, not traceback: this file's contract is
# exit 2 for unreadable input and exit 1 with a named violation for a broken
# invariant, never a KeyError. Both shapes below were reachable — a role with no
# `name` raised KeyError, and `passwordSecret: <string>` (the scalar form, which
# YAML accepts) raised AttributeError on `.get`.
malformed = [
    r
    for r in role_list
    if not isinstance(r, dict)
    or not isinstance(r.get("name"), str)
    or not isinstance(r.get("passwordSecret"), dict)
    or not isinstance(r["passwordSecret"].get("name"), str)
]
if malformed:
    fail(
        "db",
        "Cluster spec.managed.roles entry malformed (each needs name + "
        f"passwordSecret.name as strings): {[r.get('name') if isinstance(r, dict) else r for r in malformed]}",
    )
else:
    # Only reached when every entry has the shape the checks below walk, so a
    # malformed file reports ONE violation instead of cascading into a misleading
    # 'only-pg=<all of them>' on top of it.
    if len(role_list) != len({r["name"] for r in role_list}):
        dupes = sorted(
            n for n in {r["name"] for r in role_list} if [r["name"] for r in role_list].count(n) > 1
        )
        fail("db", f"Cluster spec.managed.roles has duplicate role name(s): {dupes}")
    role_specs = {r["name"]: r["passwordSecret"]["name"] for r in role_list}
    managed_roles = set(role_specs)
    if managed_roles != pg_apps:
        fail(
            "db",
            "Cluster spec.managed.roles != pg-* set: "
            f"only-role={sorted(managed_roles - pg_apps)} only-pg={sorted(pg_apps - managed_roles)}",
        )
    # Each role must point at its OWN password Secret, and that Secret must be one
    # the cluster actually ships. A typo here is invisible at render time and
    # surfaces as a failed role sync.
    for role in sorted(managed_roles):
        declared = role_specs[role]
        if declared != f"{role}-role-password":
            fail(
                "db",
                f"Cluster role {role!r} declares passwordSecret {declared!r}, "
                f"expected {role + '-role-password'!r}",
            )
        elif role not in rp_apps:
            fail(
                "db",
                f"Cluster role {role!r} declares Secret {declared!r} but no "
                f"role-password-{role}.sops.yaml exists to create it",
            )

# ------------------------------------------------------------ 4. infra pivot
pivot_doc = first_doc(os.path.join(REPO, "clusters/home/infra-pivot.yaml"))
pivot_rows = pivot_doc.get("spec", {}).get("inputs", [])
pivot_names = {r["name"] for r in pivot_rows}
if len(pivot_names) != len(pivot_rows):
    fail("pivot", "duplicate infra-pivot row names")
for row in pivot_rows:
    for dep in row.get("deps", []):
        if dep["name"] not in pivot_names:
            fail(
                "pivot",
                f"infra-pivot row {row['name']}: dep {dep['name']!r} is not an infra-pivot row",
            )
    if not row.get("source") and not os.path.isdir(os.path.join(REPO, row["path"])):
        fail(
            "pivot",
            f"infra-pivot row {row['name']}: path {row['path']!r} does not exist (external-source rows exempt)",
        )

# every registry dep must resolve to an infra-pivot row or a registered app
known_targets = pivot_names | set(reg_apps)
for name in reg_apps:
    for dep in reg_apps[name].get("deps", []):
        if dep["name"] not in known_targets:
            fail(
                "deps",
                f"registry row {name}: dep {dep['name']!r} is neither an infra-pivot row nor a registered app",
            )

# ------------------------------------------------------------ 4. deps matrix
for name, d in APPS.items():
    has_route = os.path.exists(os.path.join(d, "httproute.yaml"))
    if has_route and "traefik" not in deps_of(name):
        fail("deps", f"apps/{name} has an HTTPRoute but no 'traefik' dep")
    text = "".join(read_text(f) for f in helmreleases(d))
    if "nvidia.com/gpu" in text and "gpu-operator" not in deps_of(name):
        fail("deps", f"apps/{name} requests GPUs but no 'gpu-operator' dep")

# ------------------------------------------------------------- 4b. Edge SSO
edge_sso_doc = first_doc(os.path.join(REPO, "clusters/home/edge-sso.yaml"))
edge_sso = {r["name"] for r in edge_sso_doc.get("spec", {}).get("inputs", [])}

sso_routes: set[str] = set()
route_files = glob.glob(os.path.join(REPO, "apps", "*", "httproute.yaml")) + glob.glob(
    os.path.join(REPO, "infrastructure", "*", "httproute.yaml")
)
for rf in route_files:
    doc = first_doc(rf)
    ns = str((doc.get("metadata") or {}).get("namespace") or "<no-namespace>")
    for rule in (doc.get("spec") or {}).get("rules") or []:
        for flt in rule.get("filters") or []:
            ref = flt.get("extensionRef") or {}
            if ref.get("name") == "authelia-forward-auth":
                sso_routes.add(ns)
for ns in sorted(edge_sso - sso_routes):
    fail(
        "sso",
        f"edge-sso row {ns} but no route there attaches the authelia-forward-auth filter",
    )
for ns in sorted(sso_routes - edge_sso):
    fail(
        "sso",
        f"route in {ns} attaches authelia-forward-auth but no edge-sso row renders the Middleware",
    )

# ------------------------------------------- 5-9. per-app kustomization rules
for name, d in APPS.items():
    ks = first_doc(os.path.join(d, "kustomization.yaml"))
    comps = [os.path.basename(c) for c in ks.get("components", [])]
    has_route = os.path.exists(os.path.join(d, "httproute.yaml"))
    hr_docs = [first_doc(f) for f in helmreleases(d)]

    profiles = [c for c in comps if c.startswith("workload-profile")]
    if profiles:
        fail(
            "profile",
            f"apps/{name}: workload-profile component {profiles} — retired; profile is the registry-row field rendered via valuesFrom",
        )
    vf_refs = [
        v for hr in hr_docs for v in (hr.get("spec", {}).get("valuesFrom") or [])
    ]
    if not any((v or {}).get("name") == f"{name}-workload-profile" for v in vf_refs):
        fail(
            "profile",
            f"apps/{name}: helmrelease lacks valuesFrom -> {name}-workload-profile (scheduling would vanish)",
        )

    if has_route != ("edge-parentref" in comps):
        state = "present" if has_route else "absent"
        comp = "included" if "edge-parentref" in comps else "missing"
        fail(
            "edge",
            f"apps/{name}: httproute.yaml {state} but edge-parentref component {comp}",
        )
    if has_route:
        route = first_doc(os.path.join(d, "httproute.yaml"))
        if route.get("spec", {}).get("parentRefs") and "edge-parentref" in comps:
            fail(
                "edge",
                f"apps/{name}: hand-written parentRefs WITH edge-parentref component (a route wanting its own edge must drop the component)",
            )

    if "namespace" in ks:
        fail(
            "sso",
            f"apps/{name}: kustomization sets namespace: — nothing needs it since Edge SSO rows (2026-08-31); the namespace transformer corrupts SOPS (2026-08-21)",
        )

    for f in helmreleases(d):
        base = os.path.basename(f)
        hr = first_doc(f)
        chart = hr.get("spec", {}).get("chart")
        chart_ref = hr.get("spec", {}).get("chartRef")
        if (
            chart
            or not chart_ref
            or chart_ref.get("kind") != "OCIRepository"
            or chart_ref.get("name") != "app-template"
        ):
            fail(
                "chart",
                f"apps/{name}/{base}: chart source must be chartRef -> OCIRepository 'app-template' (fleet uniformity)",
            )
        dpo = hr.get("spec", {}).get("values", {}).get("defaultPodOptions") or {}
        for key in ("nodeSelector", "affinity", "tolerations"):
            if key in dpo:
                fail(
                    "scheduling",
                    f"apps/{name}/{base}: hand-rolled defaultPodOptions.{key} — the workload-profile component owns scheduling",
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


def referenced_files(kdoc):
    """Paths the kustomization references, normalised relative to its own root.

    A reference names a PATH, so it vouches for that path and nothing else.
    """
    if not isinstance(kdoc, dict):
        return set()
    raw = []
    for key in REFERENCE_KEYS:
        for entry in kdoc.get(key) or []:
            if isinstance(entry, str):
                raw.append(entry)
    for key in GENERATOR_KEYS:
        for gen in kdoc.get(key) or []:
            if not isinstance(gen, dict):
                continue
            for f in gen.get("files") or []:
                # Kustomize's `files` entry is `[key=]source`: the RIGHT side is the
                # file, the left is the ConfigMap/Secret key it is stored under.
                # Verified against kustomize itself — `mykey=realfile.txt` stores
                # the contents OF realfile.txt under key `mykey`, and the repo's
                # `traefik-official.json=dashboards/traefik-official.json` only
                # resolves because the right side is the path. Taking the LEFT side
                # (as this first did) extracts the key, which both false-positives
                # (a key rarely matches a file) and false-negatives (a key that
                # happens to equal some filename vouches for it).
                # split("=", 1) — a filename may itself contain "=".
                entry = str(f)
                raw.append(entry.split("=", 1)[1] if "=" in entry else entry)
    # `./name` and `name` are the same reference; normpath settles both plus any
    # redundant separators, so the comparison below is a plain path equality.
    return {os.path.normpath(str(e).strip().removeprefix("./")) for e in raw}


for kf in sorted(glob.glob(os.path.join(REPO, "**", "kustomization.yaml"), recursive=True)):
    root = os.path.dirname(kf)
    kdoc = first_doc(kf)
    # This check now reads EVERY kustomization, so a malformed one reaches it
    # before any other check would. Report it as a violation rather than dying on
    # a traceback: the file's contract is exit 1 with a [check] message, and a
    # crash here would take the whole lint — and the pre-push gate — with it.
    if not isinstance(kdoc, dict):
        fail(
            "root",
            f"{os.path.relpath(kf, REPO)}: not a mapping (a kustomization must be a "
            "single YAML document with apiVersion/kind/resources)",
        )
        continue
    # Components are includes, not build roots — kustomize build refuses them
    # (same exclusion validate.sh makes).
    if kdoc.get("kind") == "Component":
        continue
    refs = referenced_files(kdoc)
    for dirpath, dirnames, filenames in os.walk(root):
        # A nested kustomization is a build root of its own: stop here so its tree
        # is judged by its own pass, not treated as an orphan of this one.
        if dirpath != root and os.path.isfile(os.path.join(dirpath, "kustomization.yaml")):
            dirnames[:] = []
            continue
        for name in filenames:
            if name == "kustomization.yaml" or not name.endswith((".yaml", ".yml")):
                continue
            path = os.path.join(dirpath, name)
            if os.path.normpath(os.path.relpath(path, root)) in refs:
                continue
            if HAND_APPLIED_RE.search(read_text(path)):
                continue
            rel = os.path.relpath(path, REPO)
            fail(
                "root",
                f"{rel}: in a build root but not listed in its kustomization resources "
                f"(so it never applies) — add it, delete it, or mark it `# hand-applied: <why>`",
            )

# ---------------------------------------- 11. app namespace prune protection
# Every app namespace must carry the prune-disabled marker. The app IS its own
# namespace, and this marker is what keeps it alive through root-sync prune —
# without it the namespace is a legitimate GC target, which would take the app's
# PVCs and secrets with it.
#
# The marker is a LABEL on app namespaces. The rendered Kustomizations use an
# ANNOTATION for the same key, and the split is principled rather than drift: the
# operator stamps its OWN labels on those Kustomizations
# (resourceset.fluxcd.controlplane.io/*), so the marker has to ride the annotation
# there — whereas an app namespace is author-owned, so a label is available. Labels
# are also the only AUDITABLE form: `kubectl get ns -l
# kustomize.toolkit.fluxcd.io/prune=disabled` matches 39 namespaces today, and a
# label selector cannot see annotations at all. Enforcing the label keeps one
# `kubectl -l` answering "is anything unprotected?".
#
# (kustomize-controller itself accepts either — fluxcd/pkg ssa/utils/meta.go
# AnyInMetadata reads GetLabels() AND GetAnnotations() case-insensitively. So this
# is a repo-convention check, not a correctness one: an annotated namespace WOULD
# work, which is exactly why the convention needs asserting rather than assuming.)
#
# Scoped to apps/ by design (the ticket asks for app namespaces): the app dir IS
# the app's namespace, so the mapping is structural. Infrastructure namespaces
# are excluded — several legitimately lack the marker and are owned by their own
# kustomization, where the operator's lifecycle (not a prune cycle) is what
# governs. Sweeping them in would flag namespaces nobody asked about.
PRUNE_DISABLED_KEY = "kustomize.toolkit.fluxcd.io/prune"
PRUNE_DISABLED_VALUE = "disabled"

for name, d in sorted(APPS.items()):
    ns_file = os.path.join(d, "namespace.yaml")
    # A MISSING manifest is a consistency violation, not an I/O error. Calling
    # first_doc() on an absent path runs die() -> exit 2, which the docstring
    # reserves for unreadable input AND which aborts before the report block — so
    # one missing file would suppress every other finding in the run. (Verified:
    # removing apps/qui/namespace.yaml exited 2 and printed nothing else.)
    if not os.path.isfile(ns_file):
        fail("namespace", f"apps/{name}/namespace.yaml: missing (the app dir IS the namespace)")
        continue
    ns_doc = first_doc(ns_file)
    if not isinstance(ns_doc, dict) or ns_doc.get("kind") != "Namespace":
        fail(
            "namespace",
            f"apps/{name}/namespace.yaml: not a Namespace document (the app dir IS the namespace)",
        )
        continue
    md = ns_doc.get("metadata") or {}
    # The name must match the directory: CONTEXT.md has the app dir BE the
    # namespace, so a mismatch means the manifest declares some other namespace
    # while the app's resources are still emitted into `name`. Verified reachable
    # and silent — renaming apps/qui's namespace to `totally-different` passed
    # lint and kustomize both, and would have applied the app into a namespace
    # nothing creates.
    if md.get("name") != name:
        fail(
            "namespace",
            f"apps/{name}/namespace.yaml: metadata.name {md.get('name')!r} != the app dir {name!r} "
            f"(the app dir IS the namespace)",
        )
    # Accept the marker under EITHER key because kustomize-controller does: see
    # the section comment. The repo's own namespaces use labels, so labels are the
    # convention, but the check reads the outcome rather than the spelling.
    # Labels only: see the section comment. An annotation would protect too (Flux
    # accepts both) but would vanish from a label-selector audit, and the repo's
    # convention is labels for app namespaces.
    val = (md.get("labels") or {}).get(PRUNE_DISABLED_KEY)
    if not (isinstance(val, str) and val.lower() == PRUNE_DISABLED_VALUE):
        fail(
            "namespace",
            f"apps/{name}/namespace.yaml: Namespace {name!r} lacks label "
            f"{PRUNE_DISABLED_KEY}: {PRUNE_DISABLED_VALUE} — without it Flux's pruner "
            f"may delete the namespace and everything in it. Use a label, not an "
            f"annotation, so `kubectl get ns -l {PRUNE_DISABLED_KEY}=disabled` sees it",
        )

# --------------------------------------- 12. HTTPRoute backend vs HelmRelease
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
#   TWO or more  => `<releaseName>-<key>`      (gitea-main + gitea-ssh,
#                                               immich-main + immich-machine-learning,
#                                               karakeep-main + karakeep-chrome,
#                                               syncthing-main + syncthing-p2p)
# `kubectl get svc -A` was the ground truth: every service name in this repo is
# what the cluster actually created, not what the chart docs suggested.
#
# Both sides of the disagreement are reported (the route's claim and what the
# release declares), because "service not found" alone sends the reader hunting.
#
# Three shape facts taken from authority rather than assumed:
#  - `enabled: false` on a service key means it does NOT render. Verified against
#    the chart's own instance schema (bjw-s-labs/helm-charts common-5.2.1
#    charts/library/common/schemas/service.json, $ref'd by app-template 4.2.0's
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
for name, d in sorted(APPS.items()):
    route_file = os.path.join(d, "httproute.yaml")
    if not os.path.isfile(route_file):
        continue
    route = first_doc(route_file)
    if not isinstance(route, dict):
        fail("route", f"apps/{name}/httproute.yaml: not a mapping")
        continue
    hr_files = helmreleases(d)
    if not hr_files:
        fail("route", f"apps/{name}: has an HTTPRoute but no *helmrelease.yaml to derive its service from")
        continue
    declared: dict[str, set[int]] = {}
    for hr_file in hr_files:
        hr = first_doc(hr_file)
        hr_spec = hr.get("spec", {}) if isinstance(hr, dict) else {}
        release = hr_spec.get("releaseName")
        # The derivation depends on releaseName existing at all; without it the
        # service name is whatever the chart defaults to, which is not `name`.
        if not isinstance(release, str) or not release:
            fail(
                "route",
                f"apps/{name}/{os.path.basename(hr_file)}: missing spec.releaseName — the "
                f"route's backend service name is derived from it",
            )
            continue
        services = ((hr_spec.get("values") or {}).get("service") or {})
        global_vals = (hr_spec.get("values") or {}).get("global") or {}
        if isinstance(global_vals, dict) and global_vals.get("alwaysAppendIdentifierToResourceName"):
            fail(
                "route",
                f"apps/{name}/{os.path.basename(hr_file)}: global.alwaysAppendIdentifierToResourceName "
                f"is set, which appends the identifier to EVERY service name — check 12 derives "
                f"bare `<releaseName>` for single-service releases and would be wrong",
            )
            continue
        active = {
            k: v
            for k, v in (services.items() if isinstance(services, dict) else [])
            if isinstance(v, dict) and v.get("enabled", True) is not False
        }
        if not active:
            fail(
                "route",
                f"apps/{name}/{os.path.basename(hr_file)}: no enabled values.service, so the "
                f"route's backend cannot be derived",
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
                    fail(
                        "route",
                        f"apps/{name}/{os.path.basename(hr_file)}: service.{key}.{field} is set, "
                        f"which overrides the `<releaseName>` name rule this check derives from — "
                        f"teach check 12 the override before relying on it",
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
    for rule in ((route.get("spec") or {}).get("rules") or []):
        for ref in rule.get("backendRefs") or []:
            if not isinstance(ref, dict):
                continue
            ref_name, ref_port = ref.get("name"), ref.get("port")
            if ref_name not in declared:
                fail(
                    "route",
                    f"apps/{name}/httproute.yaml: backendRef names service {ref_name!r}, "
                    f"but the release declares {sorted(declared)}",
                )
            elif ref_port is None:
                fail(
                    "route",
                    f"apps/{name}/httproute.yaml: backendRef {ref_name!r} has no port, "
                    f"but that service exposes {sorted(declared[ref_name])}",
                )
            elif isinstance(ref_port, int) and ref_port not in declared[ref_name]:
                fail(
                    "route",
                    f"apps/{name}/httproute.yaml: backendRef {ref_name!r} uses port {ref_port}, "
                    f"but that service exposes {sorted(declared[ref_name])}",
                )

# ------------------------------------------------------------------ report
if FAILURES:
    print(f"CONSISTENCY LINT: {len(FAILURES)} violation(s)")
    print("\n".join(FAILURES))
    sys.exit(1)
print(
    f"CONSISTENCY LINT: OK ({len(APPS)} apps, {len(substrate)} substrate rows, {len(pg_apps)} databases)"
)
