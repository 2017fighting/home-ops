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

Check 3 compares role names against the DB-side sets (pg-<stem>.yaml /
role-password-<stem>.sops.yaml), never against app namespaces: role name and
namespace are allowed to differ — CONTEXT.md Role-Password Mirror documents the
override pattern, where hapi-hub's namespace holds role `hapi`.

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


def first_doc(path):
    docs = [d for d in load(path) if d]
    return docs[0] if docs else {}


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

# ------------------------------------------------------------------ report
if FAILURES:
    print(f"CONSISTENCY LINT: {len(FAILURES)} violation(s)")
    print("\n".join(FAILURES))
    sys.exit(1)
print(
    f"CONSISTENCY LINT: OK ({len(APPS)} apps, {len(substrate)} substrate rows, {len(pg_apps)} databases)"
)
