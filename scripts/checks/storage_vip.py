"""Checks 3, 13, 14, 17: DB sets, VIP ownership, storage classes, and direct egress."""

from __future__ import annotations

import re

from lintrepo import Finding
from lintrepo import Snapshot

import egressmodel
import storagemodel
import vipmodel
from ._common import (
    CNPG_DIR,
    EGRESS_POLICY_DIR,
    POOL,
    TF_VARIABLES,
    _find,
    _read_list,
    deps_of,
    rows,
)

# ------------------------------------------------------------- 3. DB sets
# An ops database, not an app's (#310): pg-ops.yaml declares the `ops` database
# so pg_stat_statements has a home that belongs to no app's lifecycle. It has no
# role-password Secret, no registry row and no managed role — all three
# invariants below are about APPS, and this row would otherwise demand that an
# app called "ops" exist. Excluded here, at the one place every check below
# derives its app-database set from. (It is not pg-postgres because cnpg's
# webhook reserves the database name `postgres`.)
SYSTEM_DB_STEMS = {"ops"}
INFRA_DB_APPS = {"grafana"}  # pg- consumers that are infra, not App Registry apps
# Documented naming exceptions (CONTEXT.md Role-Password Mirror: role != ns is fine)
DB_STEM_OVERRIDES: dict[str, str] = {"hapi-hub": "hapi"}


def db_stem(app_name: str) -> str:
    return DB_STEM_OVERRIDES.get(app_name, app_name)


def pg_apps(snap: Snapshot) -> set[str]:
    """The app-database set: names of the pg-* files under the cnpg directory."""
    return {
        m.group(1)
        for p in snap.files_under(CNPG_DIR, ".yaml")
        for m in [re.match(r"pg-(.+)\.yaml$", p.name)]
        if m
    } - SYSTEM_DB_STEMS


def role_password_apps(snap: Snapshot) -> set[str]:
    return {
        m.group(1)
        for p in snap.files_under(CNPG_DIR, ".sops.yaml")
        for m in [re.match(r"role-password-(.+)\.sops\.yaml$", p.name)]
        if m
    }


def db_sets(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    pg = pg_apps(snap)
    rp = role_password_apps(snap)
    if pg != rp:
        out.append(
            _find(
                "db",
                f"pg-* set != role-password-* set: only-pg={sorted(pg - rp)} "
                f"only-rp={sorted(rp - pg)}",
            )
        )

    expected = {db_stem(n) for n in rows(snap) if "infra-database-cluster" in deps_of(snap, n)}
    if pg != (expected | INFRA_DB_APPS):
        out.append(
            _find(
                "db",
                f"pg-* set != registry DB apps: only-pg={sorted(pg - expected - INFRA_DB_APPS)} "
                f"only-dep={sorted(expected - pg)}",
            )
        )
    for name in sorted(pg - INFRA_DB_APPS - set(DB_STEM_OVERRIDES.values())):
        d = deps_of(snap, name)
        if "infra-database-cluster" not in d:
            out.append(
                _find(
                    "db",
                    f"pg-{name}.yaml exists but registry row lacks dep infra-database-cluster",
                )
            )
        if "reflector" not in d:
            out.append(_find("db", f"pg-{name}.yaml exists but registry row lacks dep reflector"))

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
    cluster_file = f"{CNPG_DIR}/cluster.yaml"
    cluster_doc = snap.first_doc(snap.abs(cluster_file))
    role_list = _read_list(
        out,
        "db",
        cluster_file,
        cluster_doc,
        "spec",
        "managed",
        "roles",
        why="the managed roles cnpg creates at cluster start cannot be read, so neither the pg-* "
        "comparison nor the duplicate-name and password-Secret assertions below are weighed here",
    )
    if role_list is None:
        return out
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
        out.append(
            _find(
                "db",
                "Cluster spec.managed.roles entry malformed (each needs name + "
                f"passwordSecret.name as strings): "
                f"{[r.get('name') if isinstance(r, dict) else r for r in malformed]}",
            )
        )
        return out

    # Only reached when every entry has the shape the checks below walk, so a
    # malformed file reports ONE violation instead of cascading into a misleading
    # 'only-pg=<all of them>' on top of it.
    if len(role_list) != len({r["name"] for r in role_list}):
        dupes = sorted(
            n for n in {r["name"] for r in role_list} if [r["name"] for r in role_list].count(n) > 1
        )
        out.append(_find("db", f"Cluster spec.managed.roles has duplicate role name(s): {dupes}"))
    role_specs = {r["name"]: r["passwordSecret"]["name"] for r in role_list}
    managed_roles = set(role_specs)
    if managed_roles != pg:
        out.append(
            _find(
                "db",
                "Cluster spec.managed.roles != pg-* set: "
                f"only-role={sorted(managed_roles - pg)} only-pg={sorted(pg - managed_roles)}",
            )
        )
    # Each role must point at its OWN password Secret, and that Secret must be one
    # the cluster actually ships. A typo here is invisible at render time and
    # surfaces as a failed role sync.
    for role in sorted(managed_roles):
        declared = role_specs[role]
        if declared != f"{role}-role-password":
            out.append(
                _find(
                    "db",
                    f"Cluster role {role!r} declares passwordSecret {declared!r}, "
                    f"expected {role + '-role-password'!r}",
                )
            )
        elif role not in rp:
            out.append(
                _find(
                    "db",
                    f"Cluster role {role!r} declares Secret {declared!r} but no "
                    f"role-password-{role}.sops.yaml exists to create it",
                )
            )
    return out



# ------------------------------------- 13. VIP ownership (ADR-0010)
# The VIP Ownership Model is `scripts/vipmodel.py`: pool bounds, comment table sync, and
# per-address ownership checks live behind `vipmodel.diagnose`, with `parse_ippool_blocks`
# shared with check 17 (`egress`).
def vip_ownership(snap: Snapshot) -> list[Finding]:
    """Check 13: adapt Snapshot to `vipmodel.diagnose`."""
    pool_abs = snap.abs(POOL)
    pool_doc = snap.first_doc(pool_abs)
    pool_text = snap.read_text(pool_abs)
    scan_paths = snap.manifest_files() + sorted(
        p
        for p in snap.text
        if p not in snap.docs and (p.suffix == ".md" or p == snap.abs("CONTEXT.md"))
    )
    scan_files = [(snap.rel(path), snap.read_text(path)) for path in scan_paths]
    return [_find("vip", msg) for msg in vipmodel.diagnose(pool_doc, pool_text, scan_files, pool_path=POOL)]


# -------------------------------- 14. Storage class references resolve
# The Storage Model is `scripts/storagemodel.py`: StorageClass / VolumeSnapshotClass
# discovery and reference validation (including `valuesFrom` ConfigMap payloads) live
# behind `storagemodel.diagnose`.
def storage_classes(snap: Snapshot) -> list[Finding]:
    """Check 14: adapt Snapshot to `storagemodel.diagnose`."""
    manifest_docs = [(snap.rel(path), snap.docs.get(path, [])) for path in snap.manifest_files()]
    return [_find("storage", msg) for msg in storagemodel.diagnose(manifest_docs)]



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
# The Terraform side is read by `scripts/tfread.py` — an HCL reader, because
# variables.tf is HCL and this file's stdlib+PyYAML posture has no HCL parser. It
# fails LOUD on shape drift: a row it cannot read is a finding, never a silently
# skipped node, and an unreadable table disables the comparison rather than
# comparing against a phantom empty set.
#
# TWO HALVES, as check 18 has, and since #417 they are `egressmodel.read`'s: it reads both
# declarations and reports what each says about its OWN shape (a policy whose document is
# not the shape it reads, a policy with no selectors, two policies on one address, an
# unreadable node table), and it compares them — only when both were read
# (`EgressModel.comparable`). All `egress()` does is hand it the parsed files and phrase
# each `Problem`. The split is #398's, and it exists because the read and the cross-check
# fail differently: "can I judge this at all" and "is it right".
#
# BOUNDED BY THE DECLARATION (#399). The pool the addresses must live in is
# `var.egress_pool` in the same file as the table — read here the way `cluster_name` is,
# so one CIDR serves Terraform's own validation and this check. From it: every
# `egress_ip` must be inside it, no two nodes may declare one address (the table-side
# twin of the policies' ARP-fight finding, which is invisible when a policy is missing),
# the table may not outgrow it, and it must not overlap the Cilium LB pool. All four are
# facts about the DECLARATION, so they live in the read half and are reported whether or

# The Egress Model is `scripts/egressmodel.py`: one entry point (`diagnose`) owning HCL/CIDR/policy
# reading, comparison, and wording with no Snapshot and no Finding. Check 17 stays a thin Snapshot
# adapter injecting repo path labels via `EgressPaths`.
def egress(snap: Snapshot) -> list[Finding]:
    """Check 17: adapt Snapshot to `egressmodel.diagnose`."""
    policy_files = [(snap.rel(pf), snap.docs.get(pf, [])) for pf in snap.files_under(EGRESS_POLICY_DIR)]
    blocks, _ = vipmodel.parse_ippool_blocks(snap.first_doc(snap.abs(POOL)), pool_path=POOL)
    lb_ranges = [(str(block["start"]), str(block["stop"])) for block in blocks]
    paths = egressmodel.EgressPaths(variables=TF_VARIABLES, policy_dir=EGRESS_POLICY_DIR, lb_pool=POOL)
    messages = egressmodel.diagnose(
        snap.read_text(snap.abs(TF_VARIABLES)),
        policy_files,
        lb_ranges=lb_ranges,
        paths=paths,
    )
    return [_find("egress", msg) for msg in messages]


