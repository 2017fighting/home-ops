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
  4. deps matrix: route => edge; GPU => gpu-operator
  4b. Gate Classes (ADR-0020): every route-bearing app declares `edge:`, the
     Authelia forward-auth bypass list equals the derived set (native/machine
     rows + the portal + the infrastructure routes), the entrypoint middleware
     is actually attached, and no route hand-mounts the retired per-route
     forward-auth filter. This is the assertion the retired per-name tunnel
     allowlist could never make — it mirrored 30 hostnames by convention alone
  4c. Forward-auth SOURCE truth (#153): no `access_control` rule may name a
     hostname no route serves or a CIDR this cluster does not have (the frp-era
     sidecar carve-out named four routes that never existed), and the trust
     boundary that makes those rules mean anything — Traefik
     `forwardedHeaders.trustedIPs` — must stay configured and non-wildcard. A
     wrong value here fails silently: every client collapses to the connector pod
     and per-IP bans/rate limits become one global bucket
  5. Workload Profile retirement: no App Registry row may carry `profile` —
     the field and its whole vocabulary are gone (#217: `proxy` had matched
     every node since #199, `gpu` duplicated the nvidia.com/gpu limit that
     already pins GPU apps). Scheduling is expressed by resource limits alone
  6. Edge ParentRef contract: the edge identity is applied by the App Registry
     TEMPLATE's spec.patches (one place), so no app dir carries a component and no
     hand-written parentRefs may exist — the template patch replaces
     spec.parentRefs wholesale, so a hand-written list is a silent overwrite,
     not an override
  7. App dirs are PLAIN build roots: no kustomization.yaml (Flux autodetects the
     directory), no namespace manifest (the registry renders it — a second
     declaration would be applied into the same namespace), and no Component
  8. Chart source uniformity: chartRef -> OCIRepository app-template; no
     per-app chart/version blocks
  9. No hand-rolled scheduling under defaultPodOptions — scheduling is
     expressed by resource limits alone (nvidia.com/gpu is the GPU pin); no
     nodeSelector/tolerations mechanism exists to override
 10. Build-root boundary for KUSTOMIZATION roots: every manifest is either
     referenced by it or marked `# hand-applied` — an unlisted manifest never
     applies and nothing else can see it (walked recursively, stopping at nested
     roots). App dirs are no longer kustomization roots (see 10b): they are PLAIN
     roots where Flux autodetects every *.yaml, so "unlisted" cannot happen there
     and this rule does not apply to them
 10b. Plain build roots (app dirs): every *.yaml must be a Kubernetes manifest
     (autodetection silently DROPS a file with no apiVersion/kind), no
     kustomization.yaml may reappear, no namespace manifest may sit there (the
     registry renders the namespace, and a second declaration would be applied
     into it), and `# hand-applied` is rejected because autodetection applies
     every manifest regardless — the marker would only mislead
 11. Namespace protection: EVERY namespace this repo declares — app and
     infrastructure alike — carries the prune-disabled LABEL (label, not
     annotation — the auditable form); app namespaces must also name their own
     directory. Without the marker a prune cycle may delete the namespace and
     everything in it. Found by what a manifest DECLARES, so a namespace living
     inside a component's manifest is in scope

 12. HTTPRoute backend: the route's service name and port are derived from the
     HelmRelease (releaseName + the service keys), so a route naming a service
     the app does not declare — or the wrong port — fails here instead of
     surfacing as a 404/503 when traffic arrives

 13. VIP ownership (ADR-0010): every VIP literal in an applyable manifest is
     declared in the pool file's table, the pool file's own prose table agrees
     with its machine-readable one, and no two owners claim one address

 14. Storage class references: every `storageClass` / `storageClassName` value
     names a StorageClass the repository actually declares — a typo there is a
     structurally valid object that never binds, which no schema check can see
 15. Retired-registry tombstone (ADR-0026 D4, #225): the literal
     `harbor.example.com` and the path `truenas/zot` may not appear on the live
     surfaces (apps/, infrastructure/, clusters/, terraform/, renovate.json5,
     .mise/). TRACKED files only, via git grep — NOT a working-tree walk: this
     checkout legitimately carries an ignored terraform/tfplan and an untracked
     stale tfstate full of retired references, so a `grep -r` gate passes in CI
     and fails on the operator's machine. The exemptions live in the selector,
     not a post-filter: docs/ (the record keeps naming the registry), scripts/
     (until the middleware client retires, #228), truenas/ itself (its
     declaration dir dies with #226). Unlike check 14 this greps TEXT on
     purpose — a comment describing the retired rewrite is the prose version
     of the mechanism, and the ban covers comments by design (ADR-0026 C1)
 16. Retired-superpowers record (ADR-0028, #234): docs/superpowers/ is the
     directory of design docs a tool this repo no longer uses wrote, and it may
     not grow. `git ls-files docs/superpowers/` must equal the frozen list
     below IN BOTH DIRECTIONS — an addition is the thing being prevented, and a
     removal breaks the six files outside the tree that reference these paths by
     name. The tree is kept in place rather than moved or deleted for that
     reason; the guard is this check, not the path. The tombstone README's
     marker line is asserted verbatim, so a deleted or gutted tombstone fails
     here instead of leaving a frozen tree nobody explains
 17. Direct egress, node table <-> policy file (ADR-0032 D6): every Terraform
     node with an `egress_ip` has exactly one CiliumEgressGatewayPolicy naming
     that node's hostname with the same address, and every policy names a node
     that still exists with that address. The first direction is the reason
     this check exists: a node with no policy fails NOWHERE in the cluster —
     its gated pods keep the label, match no policy, masquerade to their node
     IP and are PROXIED, with only the canary as a witness (a quarter of an
     hour late) — so it fails offline, in validate.sh, instead. The second
     direction guards node retirement: an orphan policy's selectors match
     nothing and complain about nothing, so a deleted node's policy must be
     deleted in the same change (ADR-0032 trap 9). Also asserted, per D1/D2:
     a policy's source and gateway selectors name the SAME hostname (two
     fields, one meaning — split them and the gateway node does not own the
     egressIP, so Cilium DROPS the traffic), no hostname carries two policies,
     no address is claimed twice, and an EMPTY `egress_ip` is a finding too —
     every node gets one pool address, and without it the node's gated pods
     are silently proxied, not loudly unconfigured. Terraform's map keys
     (`cp-0`) are normalized UP to full hostnames (`home-cp-0`) with
     cluster_name's default, never the policy side down: a policy naming a
     bare `cp-0` matches no Node in-cluster and must stay a finding

Check 3 compares role names against the DB-side sets (pg-<stem>.yaml /
role-password-<stem>.sops.yaml), never against app namespaces: role name and
namespace are allowed to differ — CONTEXT.md Role-Password Mirror documents the
override pattern, where hapi-hub's namespace holds role `hapi`.

Check 14 walks the PARSED yaml rather than the text, so a class name mentioned
in a COMMENT is not treated as a reference. A ConfigMap payload consumed via
`valuesFrom` IS checked, by re-parsing the embedded YAML rather than by matching
text. It also covers `className` under a `volumeSnapshot` block, which references
a VolumeSnapshotClass — the same silence, one resource kind over.

Check 12 encodes app-template's service-naming rule (verified against the live
cluster, not inferred): ONE service => the service is named `<releaseName>`;
MORE than one => `<releaseName>-<key>`. So qbittorrent-private's single service is
`qbittorrent` (its releaseName, not its directory), while syncthing's two are
`syncthing-main` and `syncthing-p2p`.

Exit 0 = repo consistent; 1 = violations listed; 2 = unreadable input.
Stdlib + PyYAML only — same dependency posture as the add-app skill's verify
step (kislyuk yq chokes on multi-doc; python yaml is the repo-blessed parser).
pyyaml itself is declared in the PEP 723 header above: `uv run --script
scripts/lint.py` (validate.sh does) provisions and caches it — no pip install.
"""

import glob
import os
import re
import subprocess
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

# Scoped to the MANIFEST directories, not the whole repo: every walk through
# load() calls die() on a YAML syntax error, so one stray unparseable file
# anywhere would abort the lint instead of reporting a violation. The manifest
# dirs are the ones the validation pass renders. Shared by checks 11 and 14 —
# defined here rather than beside either of them because both need it.
MANIFEST_GLOBS = (
    os.path.join(REPO, "apps", "**", "*.y*ml"),
    os.path.join(REPO, "infrastructure", "**", "*.y*ml"),
    os.path.join(REPO, "clusters", "**", "*.y*ml"),
)


def manifest_files():
    return sorted(f for g in MANIFEST_GLOBS for f in glob.glob(g, recursive=True))


def helmreleases(app_dir):
    return sorted(glob.glob(os.path.join(app_dir, "*helmrelease.yaml")))


# ---------------------------------------------------------------- 1. registry
# `no-proxy` was removed with the taint and node pin it described (#199; the egress
# mechanism it existed for is a pod label now — ADR-0025). A row naming it again is a
# typo or a design reversal, and either way it must fail here rather than render a
# ConfigMap with empty values.
VALID_EDGE = {"gated", "sso", "native", "machine"}
registry_doc = first_doc(os.path.join(REPO, "clusters/home/app-registry.yaml"))
rows = registry_doc.get("spec", {}).get("inputs", [])
reg_apps = {r["name"]: r for r in rows}

for name, row in reg_apps.items():
    if row.get("path") != f"apps/{name}":
        fail("registry", f"row {name}: path {row.get('path')!r} != 'apps/{name}'")
    if "profile" in row:
        fail(
            "profile",
            f"registry row {name}: `profile` is retired (#217, with the whole Workload Profile "
            f"vocabulary) — scheduling is expressed by resource limits alone (nvidia.com/gpu "
            f"is the GPU pin); remove the field",
        )
    # `edge` is required only where a route exists (checked in 4b), so a
    # route-less app (hath, autosubs, ...) may omit it — but never misspell it.
    if "edge" in row and row["edge"] not in VALID_EDGE:
        fail(
            "edge",
            f"registry row {name}: edge must be one of {sorted(VALID_EDGE)}, got {row['edge']!r}",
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
# An ops database, not an app's (#310): pg-ops.yaml declares the `ops` database
# so pg_stat_statements has a home that belongs to no app's lifecycle. It has no
# role-password Secret, no registry row and no managed role — all three
# invariants below are about APPS, and this row would otherwise demand that an
# app called "ops" exist. Excluded here, at the one place every check below
# derives its app-database set from. (It is not pg-postgres because cnpg's
# webhook reserves the database name `postgres`.)
SYSTEM_DB_STEMS = {"ops"}
pg_apps = stem_set(cnpg_dir, "pg-*.yaml", r"pg-(.+)\.yaml$") - SYSTEM_DB_STEMS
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
# The text match below is deliberately loose (the HelmReleases mention the resource in prose to
# explain why it is NOT in inline `spec.values`): all this rule needs is "this app uses the GPU".
# The two facts that text cannot see — no `nvidia.com/gpu` anywhere under `spec.values`, and every
# app whose forms declare one reading its form back through `spec.valuesFrom` on the SINGULAR
# `<app>-gpu-mode` — live in the gpu-mode contract suite (scripts/tests/test_gpu_mode.py, class
# Manifests), where the app YAML is parsed rather than grepped. Same gate, nearest owner.
for name, d in APPS.items():
    has_route = os.path.exists(os.path.join(d, "httproute.yaml"))
    if has_route and "edge" not in deps_of(name):
        fail("deps", f"apps/{name} has an HTTPRoute but no 'edge' dep")
    text = "".join(read_text(f) for f in helmreleases(d))
    if "nvidia.com/gpu" in text and "gpu-operator" not in deps_of(name):
        fail("deps", f"apps/{name} requests GPUs but no 'gpu-operator' dep")

# ------------------------------------------------------- 4b. Gate Classes
# ADR-0020. Two gates: Cloudflare Access (Edge Gate, owned by Terraform) and
# Authelia's entrypoint forward-auth. Which of them applies is per app, and that is
# the `edge:` field on the App Registry row — CONTEXT.md "Gate Class".
#
# The Authelia side is checkable HERE; the Cloudflare side is not. Terraform derives
# its bypass applications from the same rows, so the rows stay the one input, and
# this check is what keeps the hand-written bypass list honest against them.
AUTHELIA_CONFIG = os.path.join(REPO, "apps/authelia/configmap.yaml")
# Rules that bypass forward-auth without being an app row: the portal itself (a
# forward-auth in front of the page that issues forward-auth sessions is a redirect
# loop) and the routes that are not App Registry rows at all.
NON_APP_BYPASS = {"authelia.example.com", "flux-webhook.example.com", "grafana.example.com"}

route_hosts: dict[str, set[str]] = {}  # app name -> hostnames on its route(s)
legacy_filter: set[str] = set()
for rf in glob.glob(os.path.join(REPO, "apps", "*", "httproute.yaml")) + glob.glob(
    os.path.join(REPO, "infrastructure", "*", "httproute.yaml")
):
    doc = first_doc(rf)
    spec = doc.get("spec") or {}
    owner = os.path.basename(os.path.dirname(rf))
    route_hosts.setdefault(owner, set()).update(spec.get("hostnames") or [])
    for rule in spec.get("rules") or []:
        for flt in rule.get("filters") or []:
            if (flt.get("extensionRef") or {}).get("name") == "authelia-forward-auth":
                legacy_filter.add(os.path.relpath(rf, REPO))

# Every route-bearing app says which gates it passes through.
for name in sorted(APPS):
    if route_hosts.get(name) and "edge" not in reg_apps.get(name, {}):
        fail(
            "edge",
            f"apps/{name} has an HTTPRoute but its registry row declares no `edge:` "
            f"Gate Class (gated | sso | native | machine)",
        )

# The Authelia bypass list, read from the single policy table.
_config_text = first_doc(AUTHELIA_CONFIG).get("data", {}).get("configuration.yml", "")
try:
    authelia_cfg = yaml.safe_load(_config_text) or {}
except yaml.YAMLError as e:
    die(AUTHELIA_CONFIG, e)
bypass_domains: set[str] = set()
ac_rules = (authelia_cfg.get("access_control") or {}).get("rules") or []

# Every OIDC client_secret digest must decode under go-crypt's ALPHABET — crypt(3)
# style (A-Za-z0-9 plus . and /), NOT standard base64 (+ and /). A hand-minted
# digest with '+' crashed the new authelia replica at config load ("salt value
# that can't be decoded: illegal base64 data at input byte 6") while the old
# replica kept serving a config without the client — surfacing as invalid_client
# at the app, 15 minutes late (2026-11-13, homarr first login). Generate with the
# recipe in this file's header comment, never by hand.
_PBKDF2_CRYPT_ALPHABET = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789./")
for _client in ((authelia_cfg.get("identity_providers") or {}).get("oidc") or {}).get("clients") or []:
    _secret = str(_client.get("client_secret") or "")
    _parts = _secret.split("$")
    _cid = _client.get("client_id")
    if not _secret.startswith("$pbkdf2-"):
        fail("edge", f"authelia oidc client {_cid}: client_secret is not a $pbkdf2-$ digest")
        continue
    if (
        len(_parts) != 5
        or _parts[1] != "pbkdf2-sha512"
        or not _parts[2].isdigit()
        or not _parts[3]
        or not _parts[4]
    ):
        fail("edge", f"authelia oidc client {_cid}: digest {_secret[:40]}… is not $pbkdf2-sha512$<iter>$<salt>$<key>")
        continue
    for _label, _part, _nbytes in (("salt", _parts[3], 16), ("key", _parts[4], 64)):
        _chars = len(_part) * 6 // 8  # raw (unpadded) base64: 4 chars per 3 bytes
        if set(_part) - _PBKDF2_CRYPT_ALPHABET:
            fail(
                "edge",
                f"authelia oidc client {_cid}: digest {_label} has characters outside the "
                f"crypt(3) base64 alphabet (A-Za-z0-9./ — go-crypt, NOT standard +/); "
                f"authelia will crashloop on this config. Regenerate with the header recipe",
            )
        elif _chars != _nbytes:
            fail(
                "edge",
                f"authelia oidc client {_cid}: digest {_label} is {len(_part)} chars "
                f"({_chars}B decoded), expected the {_nbytes}B encoding — regenerate",
            )

for rule in ac_rules:
    if rule.get("policy") != "bypass" or rule.get("networks"):
        continue  # a network-scoped bypass is the LAN carve-out, not an app gate
    dom = rule.get("domain")
    for d in [dom] if isinstance(dom, str) else (dom or []):
        bypass_domains.add(str(d))

derived = set(NON_APP_BYPASS)
# Everything except `gated` bypasses forward-auth — `sso` because the app runs its
# own OIDC login, `native`/`machine` because the client cannot answer a browser
# gate at all. (The Cloudflare side is narrower: only native/machine get an Access
# bypass application, which is Terraform's derivation, not checkable here.)
for name, row in reg_apps.items():
    if row.get("edge") in {"sso", "native", "machine"}:
        derived.update(route_hosts.get(name, set()))
for host in sorted(bypass_domains - derived):
    fail(
        "edge",
        f"authelia bypasses {host} but no registry row classifies it sso/native/machine "
        f"(and it is not a non-app route) — a `gated` app listed here is ungated",
    )
for host in sorted(derived - bypass_domains):
    fail(
        "edge",
        f"{host} is sso/native/machine but authelia has no bypass rule for it — "
        f"forward-auth will block a client that cannot answer it",
    )

# The gate itself: the SecurityPolicy — Gateway-scoped, fail-closed, the ext-authz
# endpoint, and the header sets a decision depends on (ADR-0030 D3).
#
# This replaced a string match: the Traefik gate WAS one `--entryPoints.websecure
# .http.middlewares=…@kubernetescrd` argument, so the check had to scrape a Helm
# values blob to prove the edge was gated. The object is now the assertion, and the
# checks below are the ones whose failure is SILENT rather than red: an omitted
# `cookie` logs everybody out with no error, an omitted `x-forwarded-for` hides
# every client behind the connector's pod address, and a `failOpen` that is merely
# absent is a default nobody reads.
EDGE = "infrastructure/edge"
SP_FILE = os.path.join(EDGE, "securitypolicy.yaml")
if not os.path.exists(os.path.join(REPO, SP_FILE)):
    fail("edge", f"{SP_FILE} is missing — nothing gates the edge")
else:
    _sp = first_doc(os.path.join(REPO, SP_FILE))
    _sp_spec = _sp.get("spec") or {}
    if _sp.get("kind") != "SecurityPolicy" or ((_sp.get("metadata") or {}).get("namespace") != "networking"):
        fail("edge", f"{SP_FILE} must declare a SecurityPolicy in `networking`")
    if not any(
        (t or {}).get("kind") == "Gateway" and (t or {}).get("name") == "edge"
        for t in (_sp_spec.get("targetRefs") or [])
    ):
        fail(
            "edge",
            f"{SP_FILE}: targetRefs must name Gateway `edge` — a route-scoped gate makes every app "
            f"opt IN again, which is the regression ADR-0020 removed (5 hand-mounted routes of 28)",
        )
    _ext = _sp_spec.get("extAuth") or {}
    if _ext.get("failOpen") is not False:
        fail(
            "edge",
            f"{SP_FILE}: extAuth.failOpen must be present and false — `false` is Envoy Gateway's "
            f"default AND the switch that keeps a broken Authelia from becoming an OPEN edge; an "
            f"absent key is a decision nobody can read",
        )
    _http = _ext.get("http") or {}
    if _http.get("path") != "/api/authz/ext-authz/":
        fail(
            "edge",
            f"{SP_FILE}: extAuth.http.path is {_http.get('path')!r} — the ext_authz endpoint is "
            f"/api/authz/ext-authz/ (the forward-auth endpoint answers a different request shape)",
        )
    if not any(
        isinstance(b, dict) and b.get("name") == "authelia" and str(b.get("port")) == "9091"
        for b in (_http.get("backendRefs") or [])
    ):
        fail("edge", f"{SP_FILE}: extAuth.http.backendRefs must reach authelia:9091")
    _to_auth = {str(h).lower() for h in (_ext.get("headersToExtAuth") or [])}
    for _need in ("cookie", "authorization", "x-forwarded-for", "x-forwarded-proto"):
        if _need not in _to_auth:
            fail(
                "edge",
                f"{SP_FILE}: extAuth.headersToExtAuth is missing {_need!r}. Envoy Gateway's HTTP "
                f"ext-authz forwards ONLY Host/Method/Path/Content-Length/Authorization unless this "
                f"list says otherwise: no `cookie` = no session ever, no `x-forwarded-for` = Authelia "
                f"sees the connector pod instead of the client. Neither errors.",
            )
    _to_backend = {str(h).lower() for h in (_http.get("headersToBackend") or [])}
    for _need in ("remote-user", "remote-groups", "remote-email", "remote-name"):
        if _need not in _to_backend:
            fail("edge", f"{SP_FILE}: extAuth.http.headersToBackend is missing {_need!r}")

# The per-route distribution is retired (2026-10-29): a leftover filter names a
# Middleware that no longer exists in any namespace, which Traefik answers with 500.
for rf in sorted(legacy_filter):
    fail("edge", f"{rf} still mounts the retired per-route authelia-forward-auth filter")

# ------------------------------------ 4c. forward-auth source truth (#153)
# Every rule above is decided from a CLIENT IP, and Authelia never validates it:
# v4.39 has no trusted-proxy option (the image's binary has no `trusted_proxies`
# key — grepped, not assumed), it takes the FIRST X-Forwarded-For entry and trusts
# it. Traefik is therefore the whole boundary: `forwardedHeaders.trustedIPs`
# decides whose XFF survives, and every other peer has XFF rewritten with the
# address Traefik saw (ADR-0019 §4a is the measurement record). Three assertions
# keep that from rotting offline:
#   a) no rule names a hostname the cluster cannot serve — the deleted sidecar
#      carve-out listed four names with no HTTPRoute, so it gated nothing while
#      reading like policy, and would have bypassed SILENTLY had a route appeared;
#   b) the LAN-carve-out shape (domain + networks) may only use a network this
#      cluster actually has — `10.42.0.0/16` matched nothing and said nothing;
#   c) the boundary itself stays stated and non-wildcard — an empty trustedIPs
#      collapses every client to the connector pod, and `insecure` lets any peer
#      forge its own source address.
# KNOWN_NETWORKS is the ONE place a network may be named, for BOTH questions a CIDR
# answers (which peer Traefik trusts, which network an Authelia rule may scope to).
# It is measured, never derived: the terraform root once declared `pod_cidr`
# (10.42.0.0/16), which is NOT what the Nodes report, and reading a declared CIDR is
# exactly how the dead rule got its value — #165 deleted those variables rather than
# teach anyone to trust them again. A LAN-only app (ADR-0020 §6) needs its client
# network added here first — that friction is the point.
KNOWN_NETWORKS = {
    "10.244.0.0/16": "the pod network — `kubectl get nodes -o jsonpath='{.spec.podCIDR}'` reports 10.244.{0,1,2}.0/24",
}


def known_networks_help() -> str:
    """The allowlist WITH its justifications — the why is what a reader needs."""
    return "; ".join(f"{cidr} ({why})" for cidr, why in KNOWN_NETWORKS.items())


def require_known_network(cidr: str, where: str) -> None:
    """Reject a wildcard, then reject any network this cluster does not have."""
    if cidr in {"0.0.0.0/0", "::/0"}:
        fail(
            "edge",
            f"{where} uses {cidr} — every peer may then forge X-Forwarded-For (the frp-era "
            f"PROXY-protocol rule this repo deleted for exactly that reason)",
        )
        return  # one finding per bad network: the wildcard message already says it all
    if cidr not in KNOWN_NETWORKS:
        fail(
            "edge",
            f"{where} uses {cidr}, which is not a network this cluster has — a CIDR that "
            f"matches nothing fails silently (authelia logs no unmatched rule). Known: "
            f"{known_networks_help()}",
        )


servable_names = {h for hosts in route_hosts.values() for h in hosts} | NON_APP_BYPASS
for _idx, _rule in enumerate(ac_rules, 1):
    _policy = _rule.get("policy")
    _dom = _rule.get("domain")
    _domains = [_dom] if isinstance(_dom, str) else list(_dom or [])
    _nets = [str(n) for n in (_rule.get("networks") or [])]
    for _host in _domains:
        if str(_host) not in servable_names:
            fail(
                "edge",
                f"authelia access_control rule #{_idx} ({_policy}) names {_host}, which no "
                f"HTTPRoute serves (and is not one of the non-route names in NON_APP_BYPASS) — "
                f"it guards no real object today, and the day a route with that name appears it "
                f"exempts it without a word",
            )
    if _nets and not _domains:
        fail(
            "edge",
            f"authelia access_control rule #{_idx} ({_policy}) scopes a policy to {_nets} but "
            f"names no literal `domain` — a `domain_regex` is not accepted for network scoping: "
            f"the rule must name the object it guards, and 'whatever matches the regex' is the "
            f"operator fallback's job (which takes no networks)",
        )
    for _net in _nets:
        require_known_network(_net, f"authelia access_control rule #{_idx} ({_policy})")

# The boundary those rules are only as good as: the edge's client-IP trust
# (ADR-0030 D4). Authelia never validates the address it reads, so this policy is
# the whole boundary — and its two failure modes are silent. An empty CIDR list
# collapses every client into the connector pod's address (per-IP bans, rate
# limits and every `networks:` rule become one global bucket); a hop count instead
# of the CIDR encodes a fixed proxy depth, which THIS edge does not have (the
# Cloudflare connector is one hop, a LAN client is none).
CTP_FILE = os.path.join(EDGE, "clienttrafficpolicy.yaml")
if not os.path.exists(os.path.join(REPO, CTP_FILE)):
    fail("edge", f"{CTP_FILE} is missing — the edge states no client-IP trust at all")
else:
    _ctp = first_doc(os.path.join(REPO, CTP_FILE))
    _ctp_spec = _ctp.get("spec") or {}
    if _ctp.get("kind") != "ClientTrafficPolicy" or ((_ctp.get("metadata") or {}).get("namespace") != "networking"):
        fail("edge", f"{CTP_FILE} must declare a ClientTrafficPolicy in `networking`")
    if not any(
        (t or {}).get("kind") == "Gateway" and (t or {}).get("name") == "edge"
        for t in (_ctp_spec.get("targetRefs") or [])
    ):
        fail("edge", f"{CTP_FILE}: targetRefs must name Gateway `edge`")
    _xff = (_ctp_spec.get("clientIPDetection") or {}).get("xForwardedFor") or {}
    if "numTrustedHops" in _xff:
        fail(
            "edge",
            f"{CTP_FILE}: numTrustedHops is set AND trustedCIDRs is the right shape here — a hop "
            f"count assumes one fixed proxy depth, while the tunnel path has one proxy in front of "
            f"the edge and the LAN path has none. They are mutually exclusive fields",
        )
    _trusted_ips = [str(n) for n in (_xff.get("trustedCIDRs") or [])]
    if not _trusted_ips:
        fail(
            "edge",
            f"{CTP_FILE}: clientIPDetection.xForwardedFor.trustedCIDRs is empty or absent — the "
            f"edge then treats every peer as the client and/or rewrites the chain, so every request "
            f"reaches Authelia as the connector's pod address with nothing red anywhere",
        )
    for _net in _trusted_ips:
        require_known_network(_net, f"{CTP_FILE} clientIPDetection.xForwardedFor.trustedCIDRs")

# ------------------------------------------- 5-9. per-app kustomization rules
for name, d in APPS.items():
    # There is no app kustomization.yaml any more (2026-10-12, #72): the file held
    # only boilerplate plus a list of the directory's own files, so it was deleted
    # and Flux's directory autodetection supplies the equivalent. The two facts it
    # used to carry are asserted differently now — see the component and namespace
    # checks below, which read the DIRECTORY rather than a manifest.
    #
    # Reading the old path here would call die() -> exit 2 on a missing file, which
    # aborts before the report block and hides every other finding in the run (the
    # trap #64 documented). So nothing in this loop opens it.
    has_route = os.path.exists(os.path.join(d, "httproute.yaml"))

    # The edge identity is applied by the App Registry template's spec.patches, so no
    # app may carry the component or hand-write parentRefs (the template patch owns
    # spec.parentRefs wholesale — a hand-written list is a silent overwrite, not an
    # override). Both are asserted on the documents that DO exist in the dir.
    if has_route:
        route = first_doc(os.path.join(d, "httproute.yaml"))
        if route.get("spec", {}).get("parentRefs"):
            fail(
                "edge",
                f"apps/{name}: httproute.yaml hand-writes parentRefs — the app-registry template's "
                f"HTTPRoute patch owns spec.parentRefs (it replaces the list wholesale, so these would "
                f"be silently overwritten). There is no per-app edge override any more",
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

# The template patch is now the ONLY source of the edge identity, and it is applied
# cluster-side — so unlike the component it replaced, it does NOT flow through the
# offline kustomize render (kustomize build apps/<app> no longer injects parentRefs).
# Assert its CONTENT here, or a typo in the template (wrong listener, wrong
# namespace) would reach the cluster with nothing having checked it.
_reg_template = first_doc(os.path.join(REPO, "clusters/home/app-registry.yaml"))
_reg_app_step = next(
    (
        st
        for st in ((_reg_template.get("spec") or {}).get("steps") or [])
        if isinstance(st, dict) and st.get("name") == "app"
    ),
    None,
)
_edge_patches = [
    pt
    for res in ((_reg_app_step or {}).get("resources") or [])
    if isinstance(res, dict) and res.get("kind") == "Kustomization"
    for pt in (res.get("spec", {}).get("patches") or [])
    if isinstance(pt, dict) and (pt.get("target") or {}).get("kind") == "HTTPRoute"
]
if not _edge_patches:
    fail(
        "edge",
        "clusters/home/app-registry.yaml: the app step's Kustomization has no HTTPRoute patch — the "
        "edge identity is applied from there now (no app carries an edge-parentref component), so "
        "without it every route reaches the cluster with NO parentRefs and never attaches",
    )
for _pt in _edge_patches:
    _body = _pt.get("patch")
    if not isinstance(_body, str):
        fail("edge", "clusters/home/app-registry.yaml: the HTTPRoute patch body is not a string")
        continue
    try:
        _doc = yaml.safe_load(_body)
    except Exception as _e:
        fail("edge", f"clusters/home/app-registry.yaml: the HTTPRoute patch body does not parse: {_e}")
        continue
    _pr = ((_doc or {}).get("spec") or {}).get("parentRefs")
    _want = [{"name": "edge", "namespace": "networking", "sectionName": "websecure"}]
    if _pr != _want:
        fail(
            "edge",
            f"clusters/home/app-registry.yaml: the HTTPRoute patch parentRefs is {_pr!r}, expected "
            f"{_want!r} — this is the single source of the edge identity for every app route "
            f"(CONTEXT.md 'Edge ParentRef'); the values are asserted, not inferred",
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
                # `envoy-proxy-global.json=dashboards/envoy-proxy-global.json` only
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
for name, d in sorted(APPS.items()):
    for f in sorted(glob.glob(os.path.join(d, "*.yaml")) + glob.glob(os.path.join(d, "*.yml"))):
        base = os.path.basename(f)
        if base == "kustomization.yaml":
            # NOT a `continue`: the per-app loop that used to report this had its
            # duplicate block removed, so nothing else asserts it. Leaving the skip
            # here made this the single silent hole in the plain-root rules — a
            # realistic reappearing kustomization.yaml (listing exactly the real
            # manifests, so check 10 sees a satisfied root) exited 0 with no
            # finding at all. Verified reachable and silent before fixing.
            fail(
                "root",
                f"apps/{name}/{base}: a kustomization.yaml reappeared — app dirs are PLAIN build "
                f"roots now (no such file; Flux autodetects every *.yaml). If one is genuinely "
                f"needed that is a change of mechanism, not a local fix",
            )
            continue
        # Parse with yaml directly, NOT via load(): load() calls die() -> exit 2 on bad
        # YAML, and exit 2 aborts before the report block, hiding every other finding
        # (the trap documented at the top of this file). SystemExit derives from
        # BaseException, so `except Exception` would NOT have caught it.
        #
        # In practice check 11 below reaches these same files first via
        # manifest_files() and dies there, so an unparseable app-dir YAML still
        # exits 2 rather than reporting — VERIFIED pre-existing on the commit before
        # this change, not introduced here. Parsing locally anyway keeps this check
        # correct on its own terms and makes that ordering the only remaining reason;
        # the `except Exception` is deliberately NOT relied on.
        try:
            with open(f, encoding="utf-8") as fh:
                docs = [doc for doc in yaml.safe_load_all(fh) if doc is not None]
        except (OSError, yaml.YAMLError) as e:
            fail(
                "root",
                f"apps/{name}/{base}: unreadable as YAML ({str(e).splitlines()[0]}) — autodetection "
                f"would DROP it, and the validation pass cannot render the directory either",
            )
            continue
        if not docs:
            fail("root", f"apps/{name}/{base}: empty YAML — autodetection would drop it silently")
            continue
        for doc in docs:
            if not isinstance(doc, dict) or "apiVersion" not in doc or "kind" not in doc:
                fail(
                    "root",
                    f"apps/{name}/{base}: not a Kubernetes manifest (no apiVersion/kind) — this is a "
                    f"PLAIN build root now, so autodetection DROPS the file: it would neither apply "
                    f"nor be reported. Move it out of the app dir, or name it so it is not a .yaml",
                )
                break
            # A Component IS a manifest as far as autodetection is concerned (it has
            # apiVersion+kind), so it gets listed — and kustomize then refuses the
            # build with "cannot be absolute" (verified). validate.sh catches that,
            # but lint is the fast authority and must too. Same reasoning for a
            # Kustomization or a namespace-transformer reappearing as its own file.
            if doc.get("kind") == "Component":
                fail(
                    "root",
                    f"apps/{name}/{base}: a kustomize Component in an app dir — app dirs are PLAIN "
                    f"build roots (no components list), so autodetection lists this file and kustomize "
                    f"refuses the build; the retired workload-profile and edge-parentref components "
                    f"are gone from apps",
                )
            if doc.get("kind") == "Kustomization" and "namespace" in doc:
                fail(
                    "root",
                    f"apps/{name}/{base}: a kustomization setting namespace: — autodetection would "
                    f"apply it, and the kustomize namespace transformer corrupts SOPS metadata "
                    f"pre-decryption (2026-08-21 incident)",
                )
        if HAND_APPLIED_RE.search(read_text(f)):
            fail(
                "root",
                f"apps/{name}/{base}: `# hand-applied:` in a plain build root — the marker means \"do "
                f"not apply this\", but autodetection applies every manifest in the directory, so "
                f"the file applies regardless and the marker only misleads. Move it out of the app dir",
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
    for f in sorted(glob.glob(os.path.join(d, "*.yml"))):
        fail(
            "root",
            f"apps/{name}/{os.path.basename(f)}: .yml in an app dir — Flux autodetects .yml but the "
            f"validation pass and `mise run render` glob only *.yaml, so this file would apply in the "
            f"cluster and never be rendered offline. Rename it to .yaml",
        )
    for sub in sorted(p for p in glob.glob(os.path.join(d, "*")) if os.path.isdir(p)):
        fail(
            "root",
            f"apps/{name}/{os.path.basename(sub)}/: subdirectory in an app dir — Flux autodetects "
            f"--recursive (it would apply manifests inside), while the validation pass and "
            f"`mise run render` list the directory flat and would ignore them. Keep app dirs flat",
        )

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
PRUNE_DISABLED_KEY = "kustomize.toolkit.fluxcd.io/prune"
# The operator's OWN prune marker, a different key on a different API group.
# Two controllers read two keys: kustomize-controller prunes what a Flux
# Kustomization applied (PRUNE_DISABLED_KEY above), while flux-operator garbage
# collects what IT owns and filters on this one (verified in the operator source:
# `PruneAnnotation = <group>/prune`). A namespace rendered BY the operator needs
# this one to survive the operator's GC — the ownership trap ADR-0013 documents
# for recovery points, in a different guise.
OPERATOR_PRUNE_KEY = "fluxcd.controlplane.io/prune"
PRUNE_DISABLED_VALUE = "disabled"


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
    and therefore let an annotation-only namespace pass; verified, and it silently
    broke that audit. Labels are the convention here because they are the only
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


# Every Namespace this repo declares, mapped to the file(s) declaring it.
# name -> [(declaring file, the document)] so the loop below needs no re-parse.
declared_namespaces: dict[str, list[tuple[str, dict]]] = {}
for _kf in manifest_files():
    _kr = os.path.relpath(_kf, REPO)
    for _kdoc in load(_kf):
        if isinstance(_kdoc, dict) and _kdoc.get("kind") == "Namespace":
            _kmd = _kdoc.get("metadata")
            _name = _kmd.get("name") if isinstance(_kmd, dict) else None
            if isinstance(_name, str) and _name:
                declared_namespaces.setdefault(_name, []).append((_kr, _kdoc))
            else:
                # A Namespace with no usable name is a malformed declaration, not
                # something to drop silently — it would otherwise escape the check.
                fail(
                    "namespace",
                    f"{_kr}: Namespace document has no usable metadata.name "
                    f"({type(_name).__name__}) — cannot tell which namespace it declares",
                )

# App namespaces are no longer a file in the app dir: the App Registry renders
# them, in its own step, so that a first deploy has a namespace to build into.
# That is WHY the file is gone — assert the new
# ownership rather than the old shape, or this check would describe a mechanism
# the repo no longer uses (the same trap the add-app guidance had).
#
# What is asserted HERE is the registry's structure: every app row must render
# a namespace for its own name, in the step that runs before the app. NOTE: the declared-namespaces loop below does NOT cover these —
# PyYAML parses the registry as one ResourceSet document and does not evaluate
# the Go template inside spec.steps, so no kind: Namespace docs are collected
# from it (verified: safe_load_all returns exactly one ResourceSet). Their
# protection is instead asserted HERE, via the template's unconditional marker
# lines — which is why those literals are load-bearing, not cosmetic.
pool_doc_registry = first_doc(os.path.join(REPO, "clusters/home/app-registry.yaml"))
_reg_steps = (pool_doc_registry.get("spec") or {}).get("steps")
if not isinstance(_reg_steps, list) or not _reg_steps:
    fail(
        "namespace",
        "clusters/home/app-registry.yaml: spec.steps is missing — app namespaces are rendered "
        "from it, and a flat `resources` list cannot order the namespace before the app's "
        "own Kustomization builds into it",
    )
else:
    _step_names = [s.get("name") for s in _reg_steps if isinstance(s, dict)]
    for _required in ("namespace", "app"):
        if _required not in _step_names:
            fail(
                "namespace",
                f"clusters/home/app-registry.yaml: no {_required!r} step (found {_step_names}) — "
                f"the steps exist so the namespace is created before the app's own "
                f"Kustomization builds into it",
            )
    _ns_step = next((s for s in _reg_steps if isinstance(s, dict) and s.get("name") == "namespace"), None)
    if _ns_step is not None:
        _tpl = _ns_step.get("resourcesTemplate")
        if not isinstance(_tpl, str):
            fail(
                "namespace",
                "clusters/home/app-registry.yaml: the 'namespace' step must use resourcesTemplate — "
                "the template owns the mandatory prune labels so a row cannot omit them",
            )
        else:
            # The markers must be UNCONDITIONAL literal lines in the template, not
            # merged from row data: `merge` is unavailable in metadata.labels
            # (verified against the pinned operator), so a row-supplied label map
            # would be the only source and a row that omitted it would render an
            # unprotected namespace.
            for _key in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY):
                if f"{_key}: {PRUNE_DISABLED_VALUE}" not in _tpl:
                    fail(
                        "namespace",
                        f"clusters/home/app-registry.yaml: the namespace template lacks the literal "
                        f"`{_key}: {PRUNE_DISABLED_VALUE}` line — both markers are required, and "
                        f"they must be unconditional so no row can render an unprotected namespace",
                    )
    # The rendered Kustomization must carry BOTH prune annotations, or row
    # removal misbehaves in opposite directions: without the operator key the
    # operator's GC DELETES it (empirically verified 2026-10-10 — the kustomize
    # key does not stay the operator's GC) and the KS deletion finalizer prunes
    # the app's objects, the exact destruction the manual-runbook documents exist
    # to prevent; without the kustomize key, root-sync-era prune is rearmed.
    _app_step = next((s for s in _reg_steps if isinstance(s, dict) and s.get("name") == "app"), None)
    if _app_step is not None:
        _found_ks = False
        for _res in _app_step.get("resources") or []:
            if not (isinstance(_res, dict) and _res.get("kind") == "Kustomization"):
                continue
            _found_ks = True
            _ann = ((_res.get("metadata") or {}).get("annotations")) or {}
            for _key in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY):
                if _ann.get(_key) != PRUNE_DISABLED_VALUE:
                    fail(
                        "namespace",
                        f"clusters/home/app-registry.yaml: the 'app' step's Kustomization lacks "
                        f"annotation {_key}: {PRUNE_DISABLED_VALUE} — without BOTH, removing a row "
                        f"either GCs the Kustomization and prunes the app (operator key missing) or "
                        f"rearms kustomize-controller prune (kustomize key missing)",
                    )
        if not _found_ks:
            fail(
                "namespace",
                "clusters/home/app-registry.yaml: the 'app' step renders no Kustomization — every "
                "row's Kustomization is rendered here, and an empty or reshaped resources list "
                "would silently stop asserting the prune annotations",
            )

# A bridge file back in an app dir is the exact regression this layout removed:
# the registry renders the namespace, so a second declaration in the app build
# means two owners of one namespace (and, before the registry did it, was the
# hand-written workaround for the first-deploy race). Verified silent: a bridge
# file passes kustomize, passes kubeconform, and only the DIFFERENCE between two
# declarations drifts — nothing else notices.
for name, d in sorted(APPS.items()):
    _bridge = os.path.join(d, "namespace.yaml")
    if os.path.isfile(_bridge):
        fail(
            "namespace",
            f"apps/{name}/namespace.yaml: bridge file — app namespaces are rendered by the App "
            f"Registry (clusters/home/app-registry.yaml, 'namespace' step), not declared in the "
            f"app build. Delete this file; the registry already "
            f"applies the namespace before this app's Kustomization exists",
        )

# Every OTHER namespace this repo declares must carry the marker too. No directory
# mapping exists here, so the finding names the DECLARING FILE.
#
# NOT scoped to a directory: an earlier version skipped anything outside
# infrastructure/, which was a fail-open guard — a Namespace declared under
# clusters/ (the ResourceSets) would have been silently unchecked, because the app
# loop cannot see it either. Verified: dropping an unlabelled Namespace into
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
for _ns_name in sorted(declared_namespaces):
    for _src, _doc in declared_namespaces[_ns_name]:
        if _src == os.path.join("apps", _ns_name, "namespace.yaml"):
            continue  # already failed above as a bridge file; don't double-report
        if not has_prune_marker(_doc):
            fail(
                "namespace",
                f"{_src}: Namespace {_ns_name!r} lacks the {PRUNE_DISABLED_KEY}: "
                f"{PRUNE_DISABLED_VALUE} label — this repo declares it, so the pruner may "
                f"delete it and cascade. Use a label, not an annotation, so "
                f"`kubectl get ns -l {PRUNE_DISABLED_KEY}=disabled` sees it",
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

# ------------------------------------- 13. VIP ownership (ADR-0010)
# ADR-0010 requires every VIP in the pool to have exactly one owner and to be
# written down in ONE place, and the incident behind it was a STALE ADDRESS LEFT
# IN A COMMENT after the address had moved — which made an operator misread their
# own cluster. That failure mode is invisible to every other check here, because
# prose was never parsed and nothing compared an address against a declared one.
#
# The table now exists twice in the pool file, deliberately:
#   - the comment block, which humans read;
#   - the `home-ops.example.com/vip-ownership` annotation, which this check reads.
# Both live in ippool.yaml so "the pool file is the one place" stays literally
# true (AC1), and this check keeps them agreeing so the human copy cannot go
# stale in silence. A separate ConfigMap was tried first and rejected: it would
# have been an APPLYABLE manifest outside the pool file carrying VIP literals,
# which is what AC1 forbids, and a second place to edit.
#
# THREE things are asserted, and the third is the one that catches the original
# incident:
#   1. the comment table and the annotation list the same addresses and owners
#   2. every VIP literal in any applyable manifest is a DECLARED address
#   3. every VIP literal appearing in a COMMENT (outside the pool file) is either
#      declared or explicitly marked as illustrative — a comment naming an
#      address that is not in the table is how the last outage of confidence
#      happened
VIP_TABLE_ANNOTATION = "home-ops.example.com/vip-ownership"
POOL_FILE = os.path.join("infrastructure", "cilium", "ippool.yaml")

pool_doc = first_doc(os.path.join(REPO, POOL_FILE))

# Scope: ADR-0010 governs the LOADBALANCER POOL, not every address on the LAN.
# The pool's own start/stop bound what counts as a VIP, so the router (.1), the
# nodes (.10-.12), kubePrism (.20) and the TrueNAS box (.163) are correctly out
# of scope — an earlier revision flagged all of those by scanning for any
# 192.168.9.x, which is not what the ADR is about.
#
# Bounds are read FROM the blocks, with no hardcoded fallback. The first version
# seeded pool_lo/pool_hi with 64/79 and min/max'd the real values against them,
# which silently pinned the range: the pool could never shrink, and a malformed
# or absent blocks list fell back to a guess instead of failing. Every other
# check in this file reports malformed input rather than inventing a default.
_block_list = pool_doc.get("spec", {}).get("blocks")
if not isinstance(_block_list, list) or not _block_list:
    fail("vip", f"{POOL_FILE}: spec.blocks is missing or empty — cannot bound the pool")
pool_bounds = []
for _b in _block_list if isinstance(_block_list, list) else []:
    if not (isinstance(_b, dict) and "start" in _b and "stop" in _b):
        fail("vip", f"{POOL_FILE}: block {_b!r} is not a mapping with start/stop")
        continue
    try:
        pool_bounds.append((int(str(_b["start"]).rsplit(".", 1)[1]), int(str(_b["stop"]).rsplit(".", 1)[1])))
    except (ValueError, IndexError):
        fail("vip", f"{POOL_FILE}: block {_b!r} has non-numeric start/stop")
POOL_PREFIX = "192.168.9."


def in_pool(addr: str) -> bool:
    """True when addr is one of the pool's own addresses (a VIP)."""
    if not addr.startswith(POOL_PREFIX):
        return False
    try:
        last = int(addr[len(POOL_PREFIX):])
    except ValueError:
        return False
    return any(lo <= last <= hi for lo, hi in pool_bounds)

# Comment rows are written as `#   .67  Service VIP  lancache  ...` — a LEADING
# dot. Matching a bare `\.(\d+)` anywhere in a comment also matched the `.168`
# inside `192.168.x` and the `.9` inside `192.168.9`, inventing addresses that
# appear nowhere; anchor on the row shape instead. The optional range form
# (`#   .69-.79  free`) is matched separately so the bounds row is recognised as
# a marker rather than a claim about every address in it.
COMMENT_ROW_RE = re.compile(r"^\s*#\s*\.(\d{1,3})\s+(?:-\s*\.?(\d{1,3})\s+)?(.*)$")
# `#   .66  Service VIP  syncthing-p2p  L4 name syncthing-p2p.example.com` — the owner
# is a POSITIONAL column: after the kind ("Edge VIP" / "Service VIP"), before the
# free-text note. A containment test is too loose — renaming the owner to
# `someone-else` still leaves `syncthing-p2p` in the note, so the row would look
# consistent (verified: that exact mutation passed).
COMMENT_OWNER_RE = re.compile(r"^(\S+ VIP)\s+(\S+)\b")

pool_rows = []
annot = (pool_doc.get("metadata") or {}).get("annotations") or {}
raw_table = annot.get(VIP_TABLE_ANNOTATION)
if not isinstance(raw_table, str):
    fail(
        "vip",
        f"{POOL_FILE}: missing the {VIP_TABLE_ANNOTATION} annotation — the ownership "
        f"table must exist as data for this check to read (ADR-0010)",
    )
else:
    try:
        parsed = yaml.safe_load(raw_table)
    except yaml.YAMLError as e:
        fail("vip", f"{POOL_FILE}: {VIP_TABLE_ANNOTATION} is not valid YAML: {e}")
        parsed = None
    if not isinstance(parsed, list):
        fail("vip", f"{POOL_FILE}: {VIP_TABLE_ANNOTATION} must be a list of rows")
        parsed = []
    for row in parsed:
        if not isinstance(row, dict) or not isinstance(row.get("address"), str):
            fail("vip", f"{POOL_FILE}: table row is not a mapping with an `address`: {row!r}")
            continue
        pool_rows.append(row)
    declared = {r["address"]: r for r in pool_rows}
    if len(declared) != len(pool_rows):
        dupes = sorted(a for a in declared if [r["address"] for r in pool_rows].count(a) > 1)
        fail("vip", f"{POOL_FILE}: address declared more than once in the table: {dupes}")
    for addr in sorted(a for a in declared if not in_pool(a)):
        fail(
            "vip",
            f"{POOL_FILE}: table declares {addr}, outside the pool range(s) {pool_bounds} — "
            f"not a VIP the pool can hand out",
        )

    # (1) the human comment table must agree with the data table on BOTH the
    # address and the owner, so the readable copy cannot drift from the enforced
    # one. Comparing addresses alone (the first version) let an owner change
    # slip through while the check still claimed to verify owners.
    comment_rows = {}
    for line in read_text(os.path.join(REPO, POOL_FILE)).splitlines():
        m = COMMENT_ROW_RE.match(line)
        if m:
            comment_rows[f"{POOL_PREFIX}{m.group(1)}"] = m.group(3).strip()
    # Rows whose text marks a free range are markers, not claims about owners.
    free_rows = {a for a, txt in comment_rows.items() if "free" in txt.lower()}
    for addr in sorted(set(comment_rows) - set(declared) - free_rows):
        fail(
            "vip",
            f"{POOL_FILE}: the comment table names {addr}, which is not in the "
            f"{VIP_TABLE_ANNOTATION} data table ({sorted(declared)})",
        )
    for addr in sorted(set(declared) - set(comment_rows)):
        fail(
            "vip",
            f"{POOL_FILE}: the {VIP_TABLE_ANNOTATION} table declares {addr}, which the "
            f"comment table above it does not render — the two must agree",
        )
    for addr in sorted(set(declared) & set(comment_rows) - free_rows):
        row = declared[addr]
        owner = row.get("owner")
        m = COMMENT_OWNER_RE.match(comment_rows[addr])
        if not m:
            fail(
                "vip",
                f"{POOL_FILE}: comment row for {addr} does not carry a "
                f"`<kind> VIP  <owner>` column pair: {comment_rows[addr]!r}",
            )
            continue
        c_owner = m.group(2)
        if isinstance(owner, str) and c_owner != owner:
            fail(
                "vip",
                f"{POOL_FILE}: {addr} is owned by {owner!r} in the data table, but its "
                f"comment row says {c_owner!r} — the two must agree",
            )

    # (2) and (3): every VIP use elsewhere in the repo, data or comment, must not
    # only be a DECLARED address but one this file is allowed to use. A consumer
    # repointed at another component's (valid!) address is the failure AC4 names,
    # and set-membership alone cannot see it.
    scan_files = sorted(
        glob.glob(os.path.join(REPO, "apps", "**", "*.y*ml"), recursive=True)
        + glob.glob(os.path.join(REPO, "infrastructure", "**", "*.y*ml"), recursive=True)
        + glob.glob(os.path.join(REPO, "clusters", "**", "*.y*ml"), recursive=True)
        # Markdown is scanned too: the incident this ADR responds to was a stale
        # address in PROSE, and docs are where addresses go stale unnoticed.
        + glob.glob(os.path.join(REPO, "docs", "adr", "*.md"))
        + [os.path.join(REPO, "CONTEXT.md")]
    )
    for path in scan_files:
        rel = os.path.relpath(path, REPO)
        if rel == POOL_FILE or not os.path.isfile(path):
            continue
        # Per-ADDRESS ownership, not a union across the table. The first version
        # built one `allowed` set from every row, so every file was permitted for
        # every address and the branch below could never fire (verified: pointing
        # lancache at syncthing's .66 passed).
        allowed_by_addr = {}
        for r in pool_rows:
            files = {r.get("pinned_in")} | set(r.get("consumers") or [])
            allowed_by_addr[r["address"]] = {f for f in files if f}
        for lineno, line in enumerate(read_text(path).splitlines(), 1):
            # Markdown is prose by construction: there is no "data" in a .md file
            # for a VIP to be configured in, so an address there is documentation
            # and only has to be a declared one. (Treating it as data flagged every
            # ADR that explains the scheme, which is the opposite of useful.)
            is_markdown = rel.endswith(".md")
            code = line.split("#", 1)[0]
            found = {a for a in re.findall(r"\b192\.168\.9\.\d{1,3}\b", line) if in_pool(a)}
            for addr in sorted(found):
                owner = (declared.get(addr) or {}).get("owner")
                in_comment = is_markdown or not re.search(r"\b192\.168\.9\.\d{1,3}\b", code)
                if addr not in declared:
                    fail(
                        "vip",
                        f"{rel}:{lineno}: {'comment names' if in_comment else 'uses'} VIP {addr}, "
                        f"which the ownership table ({POOL_FILE}) does not declare — "
                        + (
                            "this is how a stale address misleads a reader (ADR-0010)"
                            if in_comment
                            else "declare it or correct it (ADR-0010)"
                        ),
                    )
                elif not in_comment and rel not in allowed_by_addr.get(addr, set()):
                    # Ownership applies to VALUES, not prose. AC4 is about the pin,
                    # the DNS answer and consumer configuration disagreeing — a
                    # comment or an ADR explaining the scheme is not a
                    # configuration that can disagree, so requiring an ownership
                    # entry for every prose mention would flag the documentation
                    # instead of the drift. Prose is still held to "must be a
                    # declared address", above.
                    fail(
                        "vip",
                        f"{rel}:{lineno}: VIP {addr} is owned by {owner!r} and belongs to "
                        f"{sorted(allowed_by_addr.get(addr, set()))} — this file is not one "
                        f"of its pinned_in/consumers entries (ADR-0010: one owner per address)",
                    )

# --------------------------------- 14. Storage class references resolve
# A PVC may name a storage class that does not exist. Kubernetes accepts the
# object — it is structurally perfect — and the claim simply never binds, so the
# workload mounts nothing and no check goes red. Verified: misspelling
# `truenas-nfs-retain` as `truenas-nfs-retian` left this lint reporting success
# and the schema validation reporting the manifest valid.
#
# The classes are DISCOVERED from their definitions (every `kind: StorageClass`
# in the tree), not hardcoded, so renaming a class updates what is accepted
# without touching this check.
#
# The scan walks PARSED documents rather than text, so a storage class named in a
# COMMENT is not mistaken for a reference — the hardlink-substrate template
# mentions `storageClassName` in prose. Payloads consumed via `valuesFrom` ARE
# checked, but by re-parsing the embedded YAML rather than by matching text; see
# the note below.
#
# `""` is a legitimate value, not a typo: it selects the static/no-provisioner
# path, which the hardlink-substrate PV/PVC pair relies on. Empty is skipped by
# construction rather than by a special case.
#
# ConfigMap PAYLOADS consumed as Helm values are checked too. Three HelmReleases
# here read their values from a ConfigMap (`valuesFrom`), so a storageClass
# inside one of those payloads is a real reference that a walk over the
# ConfigMap's own keys cannot see — the reference lives in the embedded YAML
# string, not in a field. Verified absent in all three today (no persistence in
# cert-manager, gpu-operator or envoy-gateway), which is exactly why it is worth
# covering before it appears: the failure would be silent, and the chart's own
# PVCs would not exist until someone enabled them.
# The same silence applies one resource-kind over: a `className` referencing a
# VolumeSnapshotClass that does not exist is equally valid-looking and equally
# unchecked. Verified by typo — renaming the snapshot class in the database
# Cluster's backup spec left this lint green AND kubeconform Valid. That one
# guards the backup path ADR-0013 depends on, so a broken reference means
# recovery points quietly stop being created.
STORAGE_CLASS_KEYS = ("storageClass", "storageClassName")
# `className` is deliberately NOT merged into the tuple above: it is a generic
# name that other CRDs use for unrelated purposes, so it is matched only where the
# schema says it IS a snapshot class — under a `volumeSnapshot` block.
SNAPSHOT_CLASS_KEYS = ("className",)
SNAPSHOT_CLASS_PARENT = "volumeSnapshot"


declared_classes: set[str] = set()
for _f in manifest_files():
    for _doc in load(_f):
        if isinstance(_doc, dict) and _doc.get("kind") == "StorageClass":
            # `metadata` may be a scalar in a malformed file; guard rather than
            # crash, per this file's exit-1-not-a-traceback contract.
            _md = _doc.get("metadata")
            _name = _md.get("name") if isinstance(_md, dict) else None
            if isinstance(_name, str) and _name:
                declared_classes.add(_name)

def _storage_refs(node, path="", parent_key="", in_configmap_data=False):
    """Yield (dotted-path, value, kind) for every class reference in a parsed doc.

    `kind` is "storage" or "snapshot" so the caller can check the value against
    the right set of declared classes — a storage class and a snapshot class are
    different resources that happen to share the name `truenas-csi` here.

    `in_configmap_data` suppresses the key match inside a ConfigMap's own `data`:
    those keys are ARBITRARY user content, not Kubernetes fields, so a config that
    happens to use the key `storageClass` is not a claim about storage — verified
    that matching it produced a false "the claim would never bind". Genuine
    references inside a ConfigMap are in the embedded YAML payload, which the
    caller re-parses separately with this flag reset.
    """
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{path}.{k}" if path else str(k)
            if in_configmap_data:
                # Still descend: a payload may be nested, but keys here are user data.
                yield from _storage_refs(v, here, str(k), True)
            elif k in STORAGE_CLASS_KEYS and isinstance(v, str) and v:
                yield here, v, "storage"
            elif k in SNAPSHOT_CLASS_KEYS and parent_key == SNAPSHOT_CLASS_PARENT and isinstance(v, str) and v:
                yield here, v, "snapshot"
            else:
                yield from _storage_refs(v, here, str(k), False)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            yield from _storage_refs(item, f"{path}[{i}]", parent_key, in_configmap_data)


declared_snapshot_classes: set[str] = set()
for _f in manifest_files():
    for _doc in load(_f):
        if isinstance(_doc, dict) and _doc.get("kind") == "VolumeSnapshotClass":
            _md = _doc.get("metadata")
            _name = _md.get("name") if isinstance(_md, dict) else None
            if isinstance(_name, str) and _name:
                declared_snapshot_classes.add(_name)

_DECLARED_BY_KIND = {"storage": declared_classes, "snapshot": declared_snapshot_classes}
_LABEL_BY_KIND = {"storage": "storage class", "snapshot": "VolumeSnapshotClass"}

# A kind with NO declaration at all is itself a finding, not a reason to skip.
# The first version guarded every comparison with `if _declared and ...`, so
# destroying the VolumeSnapshotClass manifest silently DISABLED the check for
# every className reference (verified: rc=0 with no findings). An empty declared
# set means either the declaration was removed or is unreadable — both worth
# failing on, and never a licence to stop checking.
for _kind, _declared in _DECLARED_BY_KIND.items():
    if not _declared:
        fail(
            "storage",
            f"no {_LABEL_BY_KIND[_kind]} is declared anywhere in the repo, yet references to "
            f"one exist — the declaration was removed or is unreadable, so this check cannot "
            f"validate {_LABEL_BY_KIND[_kind]} references",
        )
for _f in manifest_files():
    _rel = os.path.relpath(_f, REPO)
    # Skip the class definitions themselves; they do not reference one.
    for _doc in load(_f):
        if not isinstance(_doc, dict) or _doc.get("kind") in ("StorageClass", "VolumeSnapshotClass"):
            continue
        # A ConfigMap's `data` holds user content, so its keys are not fields.
        _refs = list(_storage_refs(_doc, in_configmap_data=(_doc.get("kind") == "ConfigMap")))
        for _where, _value, _kind in _refs:
            _declared = _DECLARED_BY_KIND[_kind]
            if _value not in _declared:
                fail(
                    "storage",
                    f"{_rel}: {_where} names {_LABEL_BY_KIND[_kind]} {_value!r}, which the repo "
                    f"does not declare (declared: {sorted(_declared)}) — "
                    + (
                        "the claim would never bind"
                        if _kind == "storage"
                        else "recovery points would silently not be created"
                    ),
                )
        # A ConfigMap consumed via `valuesFrom` carries Helm values as an embedded
        # YAML STRING, so a reference inside it is invisible to the key walk above.
        # Re-parse those payloads and check them the same way.
        if _doc.get("kind") == "ConfigMap":
            for _key, _payload in ((_doc.get("data") or {}).items()):
                if not isinstance(_payload, str) or not any(
                    k in _payload for k in STORAGE_CLASS_KEYS + SNAPSHOT_CLASS_KEYS
                ):
                    continue
                try:
                    _embedded = yaml.safe_load(_payload)
                except yaml.YAMLError:
                    continue  # not YAML — the render pass owns that failure
                for _where, _value, _kind in _storage_refs(_embedded, f"data.{_key}", in_configmap_data=False):
                    _declared = _DECLARED_BY_KIND[_kind]
                    if _value not in _declared:
                        fail(
                            "storage",
                            f"{_rel}: {_where} (a ConfigMap value consumed via valuesFrom) "
                            f"names {_LABEL_BY_KIND[_kind]} {_value!r}, which the repo does not "
                            f"declare (declared: {sorted(_declared)})",
                        )

# --------------------------------------------------- 16. retired superpowers
# The tombstone (ADR-0028, #234): docs/superpowers/ is where the design docs a
# tool this repo no longer uses were written, and it must not grow. Kept IN
# PLACE rather than moved or deleted because six files outside it reference
# these paths by name — clusters/home/app-registry.yaml,
# clusters/home/hardlink-substrate.yaml, infrastructure/sources/cilium.yaml,
# renovate.json5, docs/research/dscp-egress/03-hath-and-platform.md and
# ADR-0026's body — and because the signal that matters is this check, not the
# directory's name.
#
# Both directions, deliberately. An ADDITION is the failure being prevented; a
# REMOVAL breaks those six references silently, which is the one mistake this
# frozen record can still make for you. A deliberate change edits the tuples
# below, in a commit that says why.
#
# The tombstone's marker line is asserted verbatim (its first prose line), so a
# deleted or gutted README fails here rather than leaving a frozen tree nobody
# explains — a tombstone that scans nothing asserts nothing. (The check numbered
# 15 was the retired-registry tombstone; it left with that subject's last
# artefact in #228, ADR-0026. The number is not reused: docs reference it.)
SUPERPOWERS_DIR = "docs/superpowers"
SUPERPOWERS_TOMBSTONE = f"{SUPERPOWERS_DIR}/README.md"
SUPERPOWERS_MARKER = (
    "**RETIRED** — frozen history. Nothing new is written here; see [ADR-0028](../adr/0028-superpowers-retired.md)."
)
SUPERPOWERS_PLANS = (
    "plans/2026-07-09-app-foundation.md",
    "plans/2026-07-09-storage-foundation.md",
    "plans/2026-07-10-cnpg-iscsi-migration.md",
    "plans/2026-07-16-gitea-secrets-sops.md",
    "plans/2026-07-16-grafana-cnpg-migration.md",
    "plans/2026-07-21-authelia-lldap-backend.md",
    "plans/2026-07-21-flux-notifier.md",
    "plans/2026-08-16-flux-notifier-v2.md",
    "plans/2026-08-22-workload-profile-patch-components.md",
    "plans/2026-08-27-app-registry-resourceset.md",
    "plans/2026-08-28-hardlink-substrate-resourceset.md",
    "plans/2026-08-29-cnpg-role-password-mirror.md",
    "plans/2026-08-29-edge-parentref-component.md",
    "plans/2026-09-08-cnpg-official-image-imagevolume.md",
    "plans/2026-09-09-k8s-1-35-talos-1-14-upgrade.md",
    "plans/2026-09-23-meilisearch-1-54-upgrade.md",
)
SUPERPOWERS_SPECS = (
    "specs/2026-06-26-new-api-deploy-design.md",
    "specs/2026-07-09-app-foundation-design.md",
    "specs/2026-07-09-storage-foundation-design.md",
    "specs/2026-07-10-cnpg-iscsi-migration-design.md",
    "specs/2026-07-11-wave4-media-pipeline-design.md",
    "specs/2026-07-13-glance-configmap-annotations-design.md",
    "specs/2026-07-16-gitea-secrets-sops-design.md",
    "specs/2026-07-16-grafana-cnpg-migration-design.md",
    "specs/2026-07-18-renovate-selfhost-design.md",
    "specs/2026-07-18-talos-disk-read-throttle-design.md",
    "specs/2026-07-21-authelia-lldap-backend-design.md",
    "specs/2026-07-21-flux-bark-notifier-design.md",
    "specs/2026-08-16-flux-notifier-v2-notification-controller-design.md",
    "specs/2026-08-22-workload-profile-patch-components-design.md",
    "specs/2026-08-27-app-registry-resourceset-design.md",
    "specs/2026-08-28-hardlink-substrate-resourceset-design.md",
    "specs/2026-08-29-cnpg-role-password-mirror-design.md",
    "specs/2026-08-29-edge-parentref-component-design.md",
)

_sp = subprocess.run(
    ["git", "-C", REPO, "ls-files", "--", f"{SUPERPOWERS_DIR}/"],
    capture_output=True,
    text=True,
)
if _sp.returncode != 0:
    die("git ls-files (superpowers)", _sp.stderr.strip() or f"git exited {_sp.returncode}")
# git ls-files already answers repo-root-relative paths (the tuples below are
# stored the same way, minus the leading directory) — verified, not assumed.
_sp_live = set(_sp.stdout.split())
_sp_frozen = (
    {f"{SUPERPOWERS_DIR}/{p}" for p in SUPERPOWERS_PLANS}
    | {f"{SUPERPOWERS_DIR}/{p}" for p in SUPERPOWERS_SPECS}
    | {SUPERPOWERS_TOMBSTONE}
)
if not _sp_live:
    fail(
        "superpowers",
        f"selector matched ZERO tracked files under {SUPERPOWERS_DIR}/ — the frozen record "
        f"vanished (checked out at the wrong ref?), and a tombstone that guards nothing asserts nothing",
    )
else:
    for _path in sorted(_sp_live - _sp_frozen):
        fail(
            "superpowers",
            f"{_path}: the superpowers record is frozen (ADR-0028, #234) — nothing new goes here. "
            f"A design is a GitHub issue (docs/agents/issue-tracker.md), a decision is docs/adr/, "
            f"a domain term is CONTEXT.md",
        )
    for _path in sorted(_sp_frozen - _sp_live):
        fail(
            "superpowers",
            f"{_path}: listed in the frozen record but no longer tracked — six files reference this "
            f"tree by path, so a removal is not silent maintenance; a deliberate change edits "
            f"SUPERPOWERS_PLANS/SUPERPOWERS_SPECS in scripts/lint.py (ADR-0028)",
        )
    if SUPERPOWERS_MARKER not in read_text(os.path.join(REPO, SUPERPOWERS_TOMBSTONE)):
        fail(
            "superpowers",
            f"{SUPERPOWERS_TOMBSTONE}: the tombstone's marker line is missing — it must read "
            f"verbatim {SUPERPOWERS_MARKER!r} (ADR-0028); a frozen tree with no explanation is read "
            f"as an active one",
        )


# --------------- 17. direct egress: Terraform node table <-> policy file
# ADR-0032 D6. The address an `egress: direct` pod leaves from is a function of
# its node: one pool address per node in terraform/variables.tf (`egress_ip`,
# D2), one CiliumEgressGatewayPolicy per node in infrastructure/egress-gateway/.
# Neither side can see the other — Terraform renders machine configs, the
# policy file is plain YAML — and the failure this check exists for is SILENT
# in the cluster: a node whose policy is missing raises no event anywhere, its
# gated pods simply match no policy, masquerade to their node IP and are
# PROXIED. Only the canary on that node ever says so, 15 minutes late, so the
# missing-policy direction fails offline, here. The reverse direction guards
# node RETIREMENT (ADR-0032 "what a future reader would otherwise break" 9): a
# policy whose hostname left the node table matches nothing and complains
# about nothing, so deleting a node without deleting its policy would
# otherwise be invisible too.
#
# HOSTNAME NORMALIZATION, one way on purpose: Terraform's map keys are `cp-0`..
# while the policies (and the Nodes themselves — main.tf renders
# `name = "${var.cluster_name}-${each.key}"`) say `home-cp-0`. The keys are
# normalized UP to full hostnames with cluster_name's own default, read from
# the same file — never the policy side DOWN to bare keys, because a policy
# naming a bare `cp-0` must stay a FINDING: its label would match no Node
# in-cluster (the Node's hostname label is `home-cp-0`), which is the silent
# direction again.
#
# The Terraform side is parsed with a small purpose-built reader over the HCL
# map literal (variables.tf is HCL, and this file's stdlib+PyYAML posture has
# no HCL parser). It fails LOUD on shape drift: a row it cannot read is a
# finding, never a silently skipped node, and an unreadable table disables the
# comparison rather than comparing against a phantom empty set.
TF_VARIABLES = "terraform/variables.tf"
EGRESS_POLICY_DIR = os.path.join("infrastructure", "egress-gateway")
HOSTNAME_LABEL = "kubernetes.io/hostname"


def _hcl_without_comments(text: str) -> str:
    """HCL text with line (`#`, `//`) and block (`/* */`) comments removed.

    A character walk, not a regex: a `#` or `//` inside a quoted value is DATA
    (a URL fragment, a MAC), and the brace matcher below runs on the result, so
    a comment containing a brace must not be allowed to unbalance it. Strings
    are copied verbatim, with escapes skipped so `\"` cannot end one early.
    """
    out = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:] if j >= n else text[i : j + 1])
            i = n if j >= n else j + 1
        elif c == "#" or text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j  # the newline itself stays
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _hcl_block_end(text: str, open_idx: int) -> int:
    """Index of the `}` closing the `{` at open_idx, or -1 when unbalanced.

    Comments must already be stripped by the caller; quoted strings are
    skipped so a brace inside a value can neither open nor close a block.
    """
    depth = 0
    i, n = open_idx, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _hcl_variable_body(text: str, name: str) -> str | None:
    """Body of `variable "<name>" { ... }` in comment-stripped HCL text.

    None when the variable is absent; "" when its braces do not balance. The
    caller fails loud on both, with different words.
    """
    m = re.search(rf'variable\s+"{re.escape(name)}"\s*\{{', text)
    if not m:
        return None
    end = _hcl_block_end(text, m.end() - 1)
    return "" if end < 0 else text[m.end() : end]


_HCL_ATTR_RE = re.compile(r"([A-Za-z_]\w*)\s*=\s*")


def _hcl_attrs(body: str) -> dict[str, str] | None:
    """`attr = value` pairs of a flat HCL object body, values kept RAW.

    None on any shape this reader cannot attribute — a heredoc, or residue
    left between attributes — so the caller reports shape drift instead of
    guessing at a value it never read. There is no upfront gate on value
    shape: a nested object is mis-captured as a bare literal (the bare scan
    stops at the first `,`/`}`/newline it meets inside the braces) and is
    rejected only downstream, when its orphaned closing brace turns up as
    residue. Scalars (quoted strings and bare literals) are all the node
    table uses, and widening the reader must be a deliberate act rather than
    a silent fallback.
    """
    attrs: dict[str, str] = {}
    pos = 0
    while True:
        while pos < len(body) and body[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(body):
            return attrs
        m = _HCL_ATTR_RE.match(body, pos)
        if not m:
            return None
        i = m.end()
        if i < len(body) and body[i] == '"':
            j = body.find('"', i + 1)
            if j < 0:
                return None
            attrs[m.group(1)] = body[i : j + 1]
            pos = j + 1
        else:
            j = i
            while j < len(body) and body[j] not in ",}\n":
                j += 1
            attrs[m.group(1)] = body[i:j].strip()
            pos = j


_HCL_MAP_ROW_RE = re.compile(r'(?:"([^"]*)"|([A-Za-z_][-\w]*))\s*=\s*\{')

_tf_text = _hcl_without_comments(read_text(os.path.join(REPO, TF_VARIABLES)))

# The hostname prefix (see the normalization note above): cluster_name's own
# default, so renaming the cluster fails HERE with a named finding rather than
# making every policy look like an orphan.
_cluster_body = _hcl_variable_body(_tf_text, "cluster_name")
_cluster_prefix = None
if _cluster_body is None:
    fail(
        "egress",
        f"{TF_VARIABLES}: no `variable \"cluster_name\"` block — check 17 cannot turn node keys into hostnames",
    )
elif _cluster_body == "":
    fail(
        "egress",
        f"{TF_VARIABLES}: `variable \"cluster_name\"` braces do not balance — check 17 cannot turn node keys into hostnames",
    )
else:
    _cdef = (_hcl_attrs(_cluster_body) or {}).get("default")
    if not (isinstance(_cdef, str) and len(_cdef) >= 2 and _cdef.startswith('"') and _cdef.endswith('"')):
        fail(
            "egress",
            f"{TF_VARIABLES}: cluster_name's default is {_cdef!r}, not a quoted string — check 17 cannot "
            f"turn node keys into hostnames",
        )
    else:
        _cluster_prefix = _cdef[1:-1]
        if not _cluster_prefix:
            fail(
                "egress",
                f"{TF_VARIABLES}: cluster_name's default is empty — node hostnames would be keys with a "
                f"bare `-` glued on, which no Node answers to",
            )
            _cluster_prefix = None

# The node table: `"cp-0" = { vmid = ..., egress_ip = "..." }` rows. Consumed
# left-to-right with balanced braces, so a nested object inside one row is that
# row's shape drift (reported via _hcl_attrs) rather than a phantom row.
_node_rows: dict[str, dict[str, str]] = {}
_tf_readable = True
_nodes_body = _hcl_variable_body(_tf_text, "nodes")
if _nodes_body is None:
    fail(
        "egress",
        f"{TF_VARIABLES}: no `variable \"nodes\"` block — the direct-pool node table itself is gone (ADR-0032 D2)",
    )
    _tf_readable = False
elif _nodes_body == "":
    fail(
        "egress",
        f"{TF_VARIABLES}: `variable \"nodes\"` braces do not balance — refusing to compare a half-read node table",
    )
    _tf_readable = False
else:
    _dm = re.search(r"default\s*=\s*\{", _nodes_body)
    if not _dm:
        fail(
            "egress",
            f"{TF_VARIABLES}: the nodes variable has no `default = {{ ... }}` map literal to read",
        )
        _tf_readable = False
    else:
        _dend = _hcl_block_end(_nodes_body, _dm.end() - 1)
        if _dend < 0:
            fail(
                "egress",
                f"{TF_VARIABLES}: the nodes default map's braces do not balance — refusing to compare a half-read table",
            )
            _tf_readable = False
        else:
            _dbody = _nodes_body[_dm.end() : _dend]
            _pos = 0
            while True:
                while _pos < len(_dbody) and _dbody[_pos] in " \t\r\n,":
                    _pos += 1
                if _pos >= len(_dbody):
                    break
                _rm = _HCL_MAP_ROW_RE.match(_dbody, _pos)
                if not _rm:
                    fail(
                        "egress",
                        f"{TF_VARIABLES}: nodes default: unrecognized content where a `\"name\" = {{ ... }}` row "
                        f"should be: {_dbody[_pos : _pos + 40]!r}… — fix the shape or teach check 17",
                    )
                    _tf_readable = False
                    break
                _key = _rm.group(1) or _rm.group(2)
                _rend = _hcl_block_end(_dbody, _rm.end() - 1)
                if _rend < 0:
                    fail(
                        "egress",
                        f"{TF_VARIABLES}: nodes default: row {_key!r} braces do not balance — refusing to read past it",
                    )
                    _tf_readable = False
                    break
                _rattrs = _hcl_attrs(_dbody[_rm.end() : _rend])
                if _rattrs is None:
                    # The row is UNKNOWABLE, not policy-less: stop reading the
                    # table here, like the sibling shape failures above — the
                    # loop must not `continue` on an unmoved cursor (it would
                    # rematch this row forever), and comparing against a table
                    # with a hole in it would accuse the row's own (correct)
                    # policy of orphanhood. Skipping it silently would be the
                    # empty-set trap in miniature.
                    fail(
                        "egress",
                        f"{TF_VARIABLES}: nodes default: row {_key!r} is not a flat `attr = value` object this "
                        f"reader can parse — fix the shape or teach check 17",
                    )
                    _tf_readable = False
                    break
                _node_rows[_key] = _rattrs
                _pos = _rend + 1
            if not _node_rows:
                fail(
                    "egress",
                    f"{TF_VARIABLES}: nodes default: ZERO node rows readable — refusing to compare against "
                    f"what would look like an empty table",
                )
                _tf_readable = False

# The policy side: every CiliumEgressGatewayPolicy document in the dedicated
# build root (the whole directory is globbed, not just today's one file — the
# dir is a plain root Flux autodetects, so a second policy file would apply
# just as silently as a second document in this one).
_pols_by_host: dict[str, list[tuple[str, str]]] = {}  # hostname -> [(policy name, egressIP)]
_pols_by_ip: dict[str, list[str]] = {}  # egressIP -> [hostname]
_policy_files = sorted(
    glob.glob(os.path.join(REPO, EGRESS_POLICY_DIR, "*.yaml"))
    + glob.glob(os.path.join(REPO, EGRESS_POLICY_DIR, "*.yml"))
)
if not _policy_files:
    fail(
        "egress",
        f"{EGRESS_POLICY_DIR}/ holds no *.yaml or *.yml — the per-node direct-egress policies are gone "
        f"(ADR-0032 D1)",
    )
for _pf in _policy_files:
    _prel = os.path.relpath(_pf, REPO)
    for _pi, _doc in enumerate(load(_pf), 1):
        if not (isinstance(_doc, dict) and _doc.get("kind") == "CiliumEgressGatewayPolicy"):
            continue  # the build root may carry other manifests; policies are this check's subject
        _pname = ((_doc.get("metadata") or {}).get("name")) or f"document #{_pi}"
        _spec = _doc.get("spec") or {}
        _gw = _spec.get("egressGateway") or {}
        _gw_host = ((_gw.get("nodeSelector") or {}).get("matchLabels") or {}).get(HOSTNAME_LABEL)
        _ip = _gw.get("egressIP")
        _src_hosts = [
            ((((_s or {}).get("nodeSelector") or {}).get("matchLabels") or {}).get(HOSTNAME_LABEL))
            for _s in (_spec.get("selectors") or [])
        ]
        # Shape first: a document missing its hostname or address cannot be
        # judged on content, and must not be silently dropped from the
        # comparison either — each unreadable piece is its own finding.
        if not _src_hosts:
            fail("egress", f"{_prel}: policy {_pname}: spec.selectors is empty — it gates nothing")
        if any(_h is None for _h in _src_hosts):
            fail(
                "egress",
                f"{_prel}: policy {_pname}: a selectors[].nodeSelector names no {HOSTNAME_LABEL} — check 17 "
                f"cannot read which node it gates",
            )
        if not (isinstance(_gw_host, str) and _gw_host):
            fail(
                "egress",
                f"{_prel}: policy {_pname}: egressGateway.nodeSelector names no {HOSTNAME_LABEL} — check 17 "
                f"cannot read its gateway node",
            )
        if not (isinstance(_ip, str) and _ip):
            fail(
                "egress",
                f"{_prel}: policy {_pname}: egressGateway.egressIP is missing or empty — an address-less "
                f"policy SNATs to nothing",
            )
        # D1 / trap 2: the source and gateway selectors are two fields with one
        # meaning, and the assertion is EQUALITY, not membership — exactly one
        # distinct source hostname, and it the gateway's own. Split them and the
        # gateway node does not own the egressIP, so Cilium DROPS the traffic
        # (`No Egress IP configured`) — loud on the wire, but nothing offline
        # ever compares the two fields. A second source hostname (cp-1's policy
        # also gating cp-2's pods) is the same split wearing a list: the gateway
        # does not own that node's address either, and the extra node's pods
        # match this policy AS WELL AS their own — the two-policy endpoint
        # match whose winner Cilium never defined.
        _sane_src = sorted({_h for _h in _src_hosts if isinstance(_h, str) and _h})
        if _sane_src and _gw_host and (len(_sane_src) != 1 or _sane_src[0] != _gw_host):
            fail(
                "egress",
                f"{_prel}: policy {_pname}: gates pods on {_sane_src} but egresses through gateway node "
                f"{_gw_host!r} — the selectors must name exactly ONE hostname, the gateway's own "
                f"(ADR-0032 D1); the gateway node does not own the other nodes' egressIPs, so Cilium DROPS "
                f"the traffic",
            )
        if (isinstance(_gw_host, str) and _gw_host) and (isinstance(_ip, str) and _ip):
            _pols_by_host.setdefault(_gw_host, []).append((_pname, _ip))
            _pols_by_ip.setdefault(_ip, []).append(_gw_host)

for _host in sorted(_pols_by_host):
    if len(_pols_by_host[_host]) > 1:
        _names = [p for p, _ in _pols_by_host[_host]]
        fail(
            "egress",
            f"{EGRESS_POLICY_DIR}: hostname {_host!r} is named by {len(_names)} policies ({_names}) — an "
            f"endpoint would match two and Cilium's choice between them is undefined",
        )
for _ip in sorted(_pols_by_ip):
    if len(_pols_by_ip[_ip]) > 1:
        fail(
            "egress",
            f"{EGRESS_POLICY_DIR}: egressIP {_ip} is claimed by policies for {sorted(_pols_by_ip[_ip])} — one "
            f"address, one node (ADR-0032 D2); two nodes announcing one address on this segment is an ARP fight",
        )

# The cross-check itself. Skipped (with a finding already emitted) when either
# side could not be read: a comparison against a half-parsed table would accuse
# correct policies of orphanhood.
if _cluster_prefix and _tf_readable and _node_rows:
    _table: dict[str, str] = {}  # full hostname -> egress_ip ("" when none)
    for _key, _attrs in _node_rows.items():
        # A missing egress_ip is the type's own default (`optional(string, "")`),
        # so absent and `""` mean the same thing here: no pool address.
        _raw = _attrs.get("egress_ip", '""')
        if not (isinstance(_raw, str) and len(_raw) >= 2 and _raw.startswith('"') and _raw.endswith('"')):
            fail(
                "egress",
                f"{TF_VARIABLES}: node {_key!r}: egress_ip is {_raw!r}, not a quoted string — check 17 cannot read it",
            )
            continue
        _table[f"{_cluster_prefix}-{_key}"] = _raw[1:-1]
    for _host in sorted(_table):
        _tip = _table[_host]
        if not _tip:
            fail(
                "egress",
                f"{TF_VARIABLES}: node {_host} declares an EMPTY egress_ip — every node carries one pool address "
                f"(ADR-0032 D2); add egress_ip or the node's gated pods are silently proxied",
            )
            continue
        _mine = _pols_by_host.get(_host, [])
        if not _mine:
            fail(
                "egress",
                f"{TF_VARIABLES}: {_host} declares egress_ip {_tip} but no CiliumEgressGatewayPolicy in "
                f"{EGRESS_POLICY_DIR}/ names {_host} — its gated pods match no policy, masquerade to their "
                f"node IP and are PROXIED, and nothing in the cluster goes red (ADR-0032 D6); the canary "
                f"would only say so a quarter of an hour late",
            )
        else:
            for _pname, _pip in _mine:
                if _pip != _tip:
                    fail(
                        "egress",
                        f"egress mismatch for {_host}: the node table ({TF_VARIABLES}) says {_tip}, policy "
                        f"{_pname} says {_pip} — one address, one node (ADR-0032 D2)",
                    )
    for _host in sorted(set(_pols_by_host) - set(_table)):
        fail(
            "egress",
            f"{EGRESS_POLICY_DIR}: policy {_pols_by_host[_host][0][0]} names hostname {_host}, which is not in "
            f"the node table ({TF_VARIABLES}) — the orphan's selectors match nothing and nothing in the "
            f"cluster says so; delete a retired node's policy in the same change (ADR-0032, trap 9)",
        )


# ------------------------------------------------------------------ report
if FAILURES:
    print(f"CONSISTENCY LINT: {len(FAILURES)} violation(s)")
    print("\n".join(FAILURES))
    sys.exit(1)
print(
    f"CONSISTENCY LINT: OK ({len(APPS)} apps, {len(substrate)} substrate rows, {len(pg_apps)} databases)"
)
