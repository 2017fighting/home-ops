"""The DB Sets Model: the three declarations of "which app has a database" must agree.

PURE INPUTS IN, DIAGNOSTICS OUT — `diagnose(...)` takes the file names under the CNPG
directory, the registered rows' deps, and the Cluster document, and returns formatted
sentences. It opens no files, holds no `Snapshot` or `Finding`, and imports nothing beyond the
standard library and `yamlshape`.

THE THREE LEGS, and why each needs asserting (check 3):

  * `pg-<app>.yaml` declares the Database CR and `role-<app>.sops.yaml` the role Secret. The
    two file sets are one fact stated twice.
  * A registered app's ROW must declare `infra-database-cluster` in its deps — the Database CR
    is applied by that Kustomization, so a row without the dep deploys an app whose database
    does not exist yet. `reflector` is the second dep for the same reason: the app reads the
    mirrored role Secret.
  * The Cluster's `spec.managed.roles` is the ONLY leg no other check can see. A Database CR
    names an `owner` role that cnpg will NOT create — the role must pre-exist from the
    Cluster's managed list, or the CR fails in-cluster with `role "<app>" does not exist`.
    That broke multica's first deploy (commit 2f86a0d), passing render + kubeconform + lint.

NAMING EXCEPTIONS, stated here because the invariants must not assume role == namespace
(CONTEXT.md Role-Password Mirror):

  * `NON_APP_DB_STEMS` — a database that belongs to no APP's lifecycle: pg-ops.yaml declares
    `ops` so pg_stat_statements has a home that outlives every app (#310), and pg-javdb.yaml
    declares `javdb`, legacy data carried over from the old cluster with no consumer yet, so
    the dump stops being its only copy. Neither has a role Secret, a row or a managed role,
    and every rule below is about APPS.
  * `INFRA_DB_APPS` — pg- consumers that are not App Registry apps.
  * `DB_STEM_OVERRIDES` — a role name that differs from its namespace (`hapi-hub` holds
    `hapi`). Compared on the DB side (role name ↔ pg-<stem>.yaml) rather than against app
    namespaces, so the rule does not assume they match.
  * `NON_APP_ROLES` — a Cluster `managed.roles` entry that owns NO database and has no pg-<x>.yaml,
    because its job is not an app's. ADR-0057: `pgbootstrap` is the REPLICATION login that one
    Cluster's `pg_basebackup` connects as; it must be in `managed.roles` (so the copied catalog keeps
    it and the password stays rotated) and it must NOT be in the pg-* set (nothing to own). ADR-0076:
    `agent-swarm-reader` is the login `db-query` runs as, and owning nothing is part of its contract
    rather than an omission — the API's boot probe refuses a reader that owns any relation, schema
    or function, and CronJob/database/agent-swarm-reader-grants is where its SELECTs come from. The
    rule for these is the mirror of the others: role-password-<x>.sops.yaml must exist, and the
    Secret it names is `<x>-role-password` like every other — only the pg-<x>.yaml half is absent.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence

import yamlshape

# Databases under the cnpg directory that are not an app's, exempt from the role-Secret, row
# and managed-role legs. Adding a name here is the ONLY way to declare such a database: the
# three legs have no "not yet" state, so a pg-<x>.yaml without an app would read as a broken
# app rather than a deliberate parking lot. ADR-0080 is the worked example (`javdb`: legacy
# data carried over from the old cluster, with no consumer and no role).
NON_APP_DB_STEMS = {"ops", "javdb"}
INFRA_DB_APPS = {"grafana"}
DB_STEM_OVERRIDES: dict[str, str] = {"hapi-hub": "hapi"}
# Cluster roles that own no database (ADR-0057: the pg_basebackup source login; ADR-0076: the
# `db-query` reader, which must own nothing for the API's probe to accept it). They are held to the
# role-Secret half of the model and exempt from the pg-<x>.yaml half.
NON_APP_ROLES = {"agent-swarm-reader", "pgbootstrap"}

DB_CLUSTER_DEP = "infra-database-cluster"
REFLECTOR_DEP = "reflector"

PG_FILE_RE = re.compile(r"pg-(.+)\.yaml$")
ROLE_FILE_RE = re.compile(r"role-password-(.+)\.sops\.yaml$")


def db_stem(app_name: str) -> str:
    """The database stem for an app: itself unless CONTEXT.md documents an override."""
    return DB_STEM_OVERRIDES.get(app_name, app_name)


def pg_apps(file_names: Sequence[str]) -> set[str]:
    """The app-database set: the apps named by `pg-*.yaml` under the CNPG directory."""
    return {
        m.group(1)
        for name in file_names
        for m in [PG_FILE_RE.match(name)]
        if m
    } - NON_APP_DB_STEMS


def role_secret_apps(file_names: Sequence[str]) -> set[str]:
    """The apps named by the CNPG directory's role-Secret files.

    A NON_APP_ROLES Secret is deliberately NOT in this set: it names a Cluster role that owns no
    database, so counting it here would make it look like an app missing its pg-<x>.yaml. Whether
    that file exists is asserted separately, from the model, in `diagnose`.
    """
    return {
        m.group(1)
        for name in file_names
        for m in [ROLE_FILE_RE.match(name)]
        if m
    } - NON_APP_ROLES


def diagnose(
    *,
    pg_files: Sequence[str],
    role_files: Sequence[str],
    deps: Mapping[str, Collection[str]],
    cluster_doc: object,
    cluster_path: str,
) -> tuple[str, ...]:
    """Compare the pg-* set, the role-Secret set, registered deps and the Cluster's roles.

    `deps` maps every registered row name to the dep names it declares (both ResourceSets, so
    a name registered in either answers); a name it does not hold has no deps, which is what
    `checks._common.deps_of` answered. `cluster_path` is the finding's subject — the file the
    Cluster document was read from, quoted by the shape sentence.
    """
    out: list[str] = []
    pg = pg_apps(pg_files)
    rp = role_secret_apps(role_files)
    if pg != rp:
        out.append(
            f"pg-* set != role-password-* set: only-pg={sorted(pg - rp)} "
            f"only-rp={sorted(rp - pg)}"
        )

    expected = {db_stem(n) for n in deps if DB_CLUSTER_DEP in deps[n]}
    if pg != (expected | INFRA_DB_APPS):
        out.append(
            f"pg-* set != registry DB apps: only-pg={sorted(pg - expected - INFRA_DB_APPS)} "
            f"only-dep={sorted(expected - pg)}"
        )
    for name in sorted(pg - INFRA_DB_APPS - set(DB_STEM_OVERRIDES.values())):
        row_deps = deps.get(name, ())
        if DB_CLUSTER_DEP not in row_deps:
            out.append(
                f"pg-{name}.yaml exists but registry row lacks dep {DB_CLUSTER_DEP}"
            )
        if REFLECTOR_DEP not in row_deps:
            out.append(f"pg-{name}.yaml exists but registry row lacks dep {REFLECTOR_DEP}")

    # A malformed role entry must fail the lint, not traceback: this module's contract is a
    # named violation, never a KeyError. Both shapes below were reachable — a role with no
    # `name` raised KeyError, and `passwordSecret: <string>` (the scalar form, which YAML
    # accepts) raised AttributeError on `.get`.
    role_list, err = yamlshape.listing(cluster_doc, "spec", "managed", "roles")
    if err is not None:
        out.append(
            err.format(
                cluster_path,
                "the managed roles cnpg creates at cluster start cannot be read, so neither the "
                "pg-* comparison nor the duplicate-name and role-Secret assertions are weighed here",
            )
        )
        return tuple(out)
    assert role_list is not None
    # `ensure: absent` is the operator's drop path (ADR-0057 retires the pg_basebackup
    # login this way). Such a role has NO password Secret — its Secret was deleted with
    # the reason for the role — so demanding one would force a fake. Everything else
    # about the entry (it must be a named dict, and must not collide with another role)
    # is still asserted below.
    def _absent(r) -> bool:
        return isinstance(r, dict) and r.get("ensure") == "absent"

    malformed = [
        r
        for r in role_list
        if not isinstance(r, dict)
        or not isinstance(r.get("name"), str)
        or (
            not _absent(r)
            and (
                not isinstance(r.get("passwordSecret"), dict)
                or not isinstance(r["passwordSecret"].get("name"), str)
            )
        )
    ]
    if malformed:
        out.append(
            f"Cluster spec.managed.roles entry malformed (each needs name + "
            f"passwordSecret.name as strings): "
            f"{[r.get('name') if isinstance(r, dict) else r for r in malformed]}"
        )
        return tuple(out)

    # Only reached when every entry has the shape the checks below walk, so a malformed file
    # reports ONE violation instead of cascading into a misleading 'only-pg=<all of them>'.
    names = [r["name"] for r in role_list]
    if len(names) != len(set(names)):
        dupes = sorted(n for n in set(names) if names.count(n) > 1)
        out.append(f"Cluster spec.managed.roles has duplicate role name(s): {dupes}")
    absent_roles = {r["name"] for r in role_list if _absent(r)}
    role_specs = {
        r["name"]: r["passwordSecret"]["name"]
        for r in role_list
        if not _absent(r)
    }
    managed_roles = set(r["name"] for r in role_list)
    # NON_APP_ROLES are PERMITTED in managed.roles without a pg-<x>.yaml — permitted, not
    # required: the model is global, and a Cluster (or a test fixture) that has never heard of
    # one must stay green. So the comparison is "every app role present, and nothing else":
    #   - a pg-* app missing from managed.roles          -> only-pg
    #   - a role that is neither an app nor an exception  -> only-role
    # and an exception present on the Cluster with no Secret file is caught by the loop below.
    extra = managed_roles - pg - absent_roles
    if (pg - managed_roles) or (extra - NON_APP_ROLES):
        out.append(
            f"Cluster spec.managed.roles != pg-* set (+ optional {sorted(NON_APP_ROLES)}): "
            f"only-role={sorted(extra - NON_APP_ROLES)} "
            f"only-pg={sorted(pg - managed_roles)}"
        )
    # Each role must point at its OWN role Secret, and that Secret must be one the cluster
    # actually ships. A typo here is invisible at render time and surfaces as a failed sync.
    # `role_secret_apps` leaves NON_APP_ROLES out of `rp` on purpose (they are not apps), so the
    # Secret-file existence of a declared non-app role is asked of the raw file list here — the
    # same sentence, once, for every managed role.
    secret_files = set(role_files)
    for role in sorted(managed_roles):
        if role in absent_roles:
            continue
        declared = role_specs[role]
        if declared != f"{role}-role-password":
            out.append(
                f"Cluster role {role!r} declares passwordSecret {declared!r}, "
                f"expected {role + '-role-password'!r}"
            )
        elif f"role-password-{role}.sops.yaml" not in secret_files:
            out.append(
                f"Cluster role {role!r} declares Secret {declared!r} but no "
                f"role-password-{role}.sops.yaml exists to create it"
            )
    return tuple(out)
