"""Checks 3, 13, 14, 17: DB sets, VIP ownership, storage classes, and direct egress."""

from __future__ import annotations

import re

import yaml
from lintrepo import Finding
from lintrepo import Snapshot

import egressmodel
from ._common import (
    CNPG_DIR,
    EGRESS_POLICY_DIR,
    POOL,
    TF_VARIABLES,
    _find,
    _read_level,
    _unreadable_shape,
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
    # The Cluster document's own shape is this check's — no other check reads cluster.yaml —
    # so each level of the chain is read once: an ABSENT one keeps the old answer (a Cluster
    # declaring no managed role), and one written in another shape is named here with the
    # three assertions below declined rather than answered from an empty list. "No managed
    # role" is a claim about a file that was read, and `spec: 7` is not that file.
    spec = _read_level(
        out,
        "db",
        cluster_file,
        "spec",
        cluster_doc.get("spec"),
        dict,
        "the managed roles below it — the third leg of the Role-Password Mirror — cannot be "
        "read, so no role is weighed here",
    )
    if spec is None:
        return out
    managed = _read_level(
        out,
        "db",
        cluster_file,
        "spec.managed",
        spec.get("managed"),
        dict,
        "the roles cnpg creates at cluster start cannot be read, so no role is weighed here",
    )
    if managed is None:
        return out
    role_list = _read_level(
        out,
        "db",
        cluster_file,
        "spec.managed.roles",
        managed.get("roles"),
        list,
        "the managed role names cannot be read, so neither the pg-* comparison nor the "
        "duplicate-name and password-Secret assertions below are weighed here",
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
POOL_PREFIX = "192.168.9."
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


def pool_bounds(snap: Snapshot) -> tuple[list[tuple[int, int]], list[Finding]]:
    out: list[Finding] = []
    pool_doc = snap.first_doc(snap.abs(POOL))
    # The pool document's shape is check 13's (it is the only reader of ippool.yaml's own
    # fields): `spec: 7` reached `.get` on an int, and a `blocks` list in another shape keeps
    # the old sentence below, which already says what an absent one costs.
    spec = _read_level(
        out,
        "vip",
        POOL,
        "spec",
        pool_doc.get("spec"),
        dict,
        "the pool's own address blocks cannot be read, so nothing on this file is bounded or "
        "weighed here",
    )
    if spec is None:
        return [], out
    block_list = spec.get("blocks")
    if not isinstance(block_list, list) or not block_list:
        out.append(_find("vip", f"{POOL}: spec.blocks is missing or empty — cannot bound the pool"))
    bounds: list[tuple[int, int]] = []
    for block in block_list if isinstance(block_list, list) else []:
        if not (isinstance(block, dict) and "start" in block and "stop" in block):
            out.append(_find("vip", f"{POOL}: block {block!r} is not a mapping with start/stop"))
            continue
        try:
            bounds.append(
                (
                    int(str(block["start"]).rsplit(".", 1)[1]),
                    int(str(block["stop"]).rsplit(".", 1)[1]),
                )
            )
        except (ValueError, IndexError):
            out.append(_find("vip", f"{POOL}: block {block!r} has non-numeric start/stop"))
    return bounds, out


def vip_ownership(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    bounds, bounds_findings = pool_bounds(snap)
    out.extend(bounds_findings)

    def in_pool(addr: str) -> bool:
        """True when addr is one of the pool's own addresses (a VIP)."""
        if not addr.startswith(POOL_PREFIX):
            return False
        try:
            last = int(addr[len(POOL_PREFIX) :])
        except ValueError:
            return False
        return any(lo <= last <= hi for lo, hi in bounds)

    pool_doc = snap.first_doc(snap.abs(POOL))
    pool_rows: list[dict] = []
    # Addresses whose `consumers` list is unreadable: the row is not a complete statement of
    # ownership, so no file is accused of using that address without belonging to it.
    unreadable_consumers: set[str] = set()
    # The ownership table is an ANNOTATION, so the two levels above it are shapes a YAML file
    # can put something else in and this check's to name: `metadata: 7` reached `.get` on an
    # int, and a `metadata` or `annotations` nobody can read leaves no table — which is not
    # the same fact as a file that declares none, so each is named before this check declines.
    metadata = _read_level(
        out,
        "vip",
        POOL,
        "metadata",
        pool_doc.get("metadata"),
        dict,
        "the annotations that carry the ownership table cannot be read, so no address is "
        "weighed against it here",
    )
    if metadata is None:
        return out
    annot = _read_level(
        out,
        "vip",
        POOL,
        "metadata.annotations",
        metadata.get("annotations"),
        dict,
        "the annotations that carry the ownership table cannot be read, so no address is "
        "weighed against it here",
    )
    if annot is None:
        return out
    raw_table = annot.get(VIP_TABLE_ANNOTATION)
    if not isinstance(raw_table, str):
        out.append(
            _find(
                "vip",
                f"{POOL}: missing the {VIP_TABLE_ANNOTATION} annotation — the ownership table "
                f"must exist as data for this check to read (ADR-0010)",
            )
        )
        return out
    try:
        parsed = yaml.safe_load(raw_table)
    except yaml.YAMLError as err:
        out.append(_find("vip", f"{POOL}: {VIP_TABLE_ANNOTATION} is not valid YAML: {err}"))
        parsed = None
    if not isinstance(parsed, list):
        out.append(_find("vip", f"{POOL}: {VIP_TABLE_ANNOTATION} must be a list of rows"))
        parsed = []
    for row in parsed:
        if not isinstance(row, dict) or not isinstance(row.get("address"), str):
            out.append(_find("vip", f"{POOL}: table row is not a mapping with an `address`: {row!r}"))
            continue
        # `consumers` is the row's second half of ownership, and it is read ONCE below as a
        # list of paths. A row that writes it as anything else used to be filtered out in
        # silence, which then accused a consumer file of using an address that is not its own
        # — so the shape is named here and that address's ownership comparison is declined.
        consumers = row.get("consumers")
        if consumers is not None and not isinstance(consumers, list):
            out.append(
                _find(
                    "vip",
                    _unreadable_shape(
                        POOL,
                        f"row {row['address']}: consumers",
                        consumers,
                        "a list",
                        "the files that may use this address cannot be read, so which of them "
                        "owns it is not weighed here",
                    ),
                )
            )
            unreadable_consumers.add(row["address"])
        pool_rows.append(row)
    declared = {r["address"]: r for r in pool_rows}
    if len(declared) != len(pool_rows):
        dupes = sorted(a for a in declared if [r["address"] for r in pool_rows].count(a) > 1)
        out.append(_find("vip", f"{POOL}: address declared more than once in the table: {dupes}"))
    for addr in sorted(a for a in declared if not in_pool(a)):
        out.append(
            _find(
                "vip",
                f"{POOL}: table declares {addr}, outside the pool range(s) {bounds} — not a VIP "
                f"the pool can hand out",
            )
        )

    # (1) the human comment table must agree with the data table on BOTH the
    # address and the owner, so the readable copy cannot drift from the enforced
    # one. Comparing addresses alone (the first version) let an owner change
    # slip through while the check still claimed to verify owners.
    comment_rows: dict[str, str] = {}
    for line in snap.read_text(snap.abs(POOL)).splitlines():
        m = COMMENT_ROW_RE.match(line)
        if m:
            comment_rows[f"{POOL_PREFIX}{m.group(1)}"] = m.group(3).strip()
    # Rows whose text marks a free range are markers, not claims about owners.
    free_rows = {a for a, txt in comment_rows.items() if "free" in txt.lower()}
    for addr in sorted(set(comment_rows) - set(declared) - free_rows):
        out.append(
            _find(
                "vip",
                f"{POOL}: the comment table names {addr}, which is not in the "
                f"{VIP_TABLE_ANNOTATION} data table ({sorted(declared)})",
            )
        )
    for addr in sorted(set(declared) - set(comment_rows)):
        out.append(
            _find(
                "vip",
                f"{POOL}: the {VIP_TABLE_ANNOTATION} table declares {addr}, which the comment "
                f"table above it does not render — the two must agree",
            )
        )
    for addr in sorted(set(declared) & set(comment_rows) - free_rows):
        row = declared[addr]
        owner = row.get("owner")
        m = COMMENT_OWNER_RE.match(comment_rows[addr])
        if not m:
            out.append(
                _find(
                    "vip",
                    f"{POOL}: comment row for {addr} does not carry a `<kind> VIP  <owner>` "
                    f"column pair: {comment_rows[addr]!r}",
                )
            )
            continue
        c_owner = m.group(2)
        if isinstance(owner, str) and c_owner != owner:
            out.append(
                _find(
                    "vip",
                    f"{POOL}: {addr} is owned by {owner!r} in the data table, but its comment "
                    f"row says {c_owner!r} — the two must agree",
                )
            )

    # (2) and (3): every VIP use elsewhere in the repo, data or comment, must not
    # only be a DECLARED address but one this file is allowed to use. A consumer
    # repointed at another component's (valid!) address is the failure AC4 names,
    # and set-membership alone cannot see it.
    #
    # Markdown is scanned too: the incident this ADR responds to was a stale
    # address in PROSE, and docs are where addresses go stale unnoticed.
    scan_files = snap.manifest_files() + sorted(
        p
        for p in snap.text
        if p not in snap.docs and (p.suffix == ".md" or p == snap.abs("CONTEXT.md"))
    )
    for path in scan_files:
        rel = snap.rel(path)
        if rel == POOL:
            continue
        # Per-ADDRESS ownership, not a union across the table. The first version
        # built one `allowed` set from every row, so every file was permitted for
        # every address and the branch below could never fire (verified: pointing
        # lancache at syncthing's .66 passed).
        allowed_by_addr = {}
        for r in pool_rows:
            # `consumers` is a list of paths in the table's own row schema; a row that writes it
            # as anything else names no consumer, which is a table this check cannot read — so
            # it is skipped rather than iterated (a STRING would arrive one letter per entry).
            consumers = r.get("consumers")
            files = {r.get("pinned_in")} | set(consumers if isinstance(consumers, list) else [])
            allowed_by_addr[r["address"]] = {f for f in files if f}
        for lineno, line in enumerate(snap.read_text(path).splitlines(), 1):
            # Markdown is prose by construction: there is no "data" in a .md file
            # for a VIP to be configured in, so an address there is documentation
            # and only has to be a declared one. (Treating it as data flagged every
            # ADR that explains the scheme, which is the opposite of useful.)
            is_markdown = rel.endswith(".md")
            code = line.split("#", 1)[0]
            found = {a for a in re.findall(r"\b192\.168\.9\.\d{1,3}\b", line) if in_pool(a)}
            for addr in sorted(found):
                # Safe: `declared` is built from `pool_rows`, and every entry of it is a mapping
                # with a string `address` (the loop above reports the rows that are not).
                owner = (declared.get(addr) or {}).get("owner")
                in_comment = is_markdown or not re.search(r"\b192\.168\.9\.\d{1,3}\b", code)
                if addr not in declared:
                    out.append(
                        _find(
                            "vip",
                            f"{rel}:{lineno}: {'comment names' if in_comment else 'uses'} VIP "
                            f"{addr}, which the ownership table ({POOL}) does not declare — "
                            + (
                                "this is how a stale address misleads a reader (ADR-0010)"
                                if in_comment
                                else "declare it or correct it (ADR-0010)"
                            ),
                        )
                    )
                elif not in_comment and rel not in allowed_by_addr.get(addr, set()):
                    # Ownership applies to VALUES, not prose. AC4 is about the pin,
                    # the DNS answer and consumer configuration disagreeing — a
                    # comment or an ADR explaining the scheme is not a
                    # configuration that can disagree, so requiring an ownership
                    # entry for every prose mention would flag the documentation
                    # instead of the drift. Prose is still held to "must be a
                    # declared address", above.
                    if addr in unreadable_consumers:
                        continue  # named at the table: an unread list cannot own a file
                    out.append(
                        _find(
                            "vip",
                            f"{rel}:{lineno}: VIP {addr} is owned by {owner!r} and belongs to "
                            f"{sorted(allowed_by_addr.get(addr, set()))} — this file is not one "
                            f"of its pinned_in/consumers entries (ADR-0010: one owner per "
                            f"address)",
                        )
                    )
    return out


# -------------------------------- 14. Storage class references resolve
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
# string, not in a field.
#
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


def storage_refs(node, path="", parent_key="", in_configmap_data=False):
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
                yield from storage_refs(v, here, str(k), True)
            elif k in STORAGE_CLASS_KEYS and isinstance(v, str) and v:
                yield here, v, "storage"
            elif k in SNAPSHOT_CLASS_KEYS and parent_key == SNAPSHOT_CLASS_PARENT and isinstance(v, str) and v:
                yield here, v, "snapshot"
            else:
                yield from storage_refs(v, here, str(k), False)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            yield from storage_refs(item, f"{path}[{i}]", parent_key, in_configmap_data)


def storage_classes(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    declared: set[str] = set()
    declared_snapshot: set[str] = set()
    for path in snap.manifest_files():
        for doc in snap.docs.get(path, []):
            if not isinstance(doc, dict):
                continue  # the reader's shape finding (lintrepo.shape_report), not this check's
            if doc.get("kind") not in ("StorageClass", "VolumeSnapshotClass"):
                continue
            # `metadata` may be a scalar in a malformed file; guard rather than
            # crash, per this file's exit-1-not-a-traceback contract.
            md = doc.get("metadata")
            name = md.get("name") if isinstance(md, dict) else None
            if isinstance(name, str) and name:
                (declared if doc.get("kind") == "StorageClass" else declared_snapshot).add(name)

    declared_by_kind = {"storage": declared, "snapshot": declared_snapshot}
    label_by_kind = {"storage": "storage class", "snapshot": "VolumeSnapshotClass"}

    # A kind with NO declaration at all is itself a finding, not a reason to skip.
    # The first version guarded every comparison with `if _declared and ...`, so
    # destroying the VolumeSnapshotClass manifest silently DISABLED the check for
    # every className reference (verified: rc=0 with no findings). An empty declared
    # set means either the declaration was removed or is unreadable — both worth
    # failing on, and never a licence to stop checking.
    for kind, decl in declared_by_kind.items():
        if not decl:
            out.append(
                _find(
                    "storage",
                    f"no {label_by_kind[kind]} is declared anywhere in the repo, yet references "
                    f"to one exist — the declaration was removed or is unreadable, so this check "
                    f"cannot validate {label_by_kind[kind]} references",
                )
            )

    for path in snap.manifest_files():
        rel = snap.rel(path)
        # Skip the class definitions themselves; they do not reference one.
        for doc in snap.docs.get(path, []):
            if not isinstance(doc, dict) or doc.get("kind") in ("StorageClass", "VolumeSnapshotClass"):
                continue  # the reader's shape finding, and the class definitions themselves
            # A ConfigMap's `data` holds user content, so its keys are not fields.
            refs = list(storage_refs(doc, in_configmap_data=(doc.get("kind") == "ConfigMap")))
            for where, value, kind in refs:
                decl = declared_by_kind[kind]
                if value not in decl:
                    out.append(
                        _find(
                            "storage",
                            f"{rel}: {where} names {label_by_kind[kind]} {value!r}, which the "
                            f"repo does not declare (declared: {sorted(decl)}) — "
                            + (
                                "the claim would never bind"
                                if kind == "storage"
                                else "recovery points would silently not be created"
                            ),
                        )
                    )
            # A ConfigMap consumed via `valuesFrom` carries Helm values as an embedded
            # YAML STRING, so a reference inside it is invisible to the key walk above.
            # Re-parse those payloads and check them the same way.
            if doc.get("kind") == "ConfigMap":
                data = doc.get("data")
                if data is not None and not isinstance(data, dict):
                    # `data: 7` used to be an `AttributeError` out of the pre-push gate, and
                    # a traceback is not an answer: those VALUES are exactly where a class
                    # reference hides from the key walk, so a `data` nobody can read is a
                    # finding that names the file and the shape, not a silence.
                    out.append(
                        _find(
                            "storage",
                            _unreadable_shape(
                                rel,
                                "data",
                                data,
                                "a mapping",
                                "a ConfigMap's values (where a `valuesFrom` payload carries a "
                                "class reference) cannot be read, so nothing inside this one is "
                                "weighed here",
                            ),
                        )
                    )
                    data = None
                for key, payload in ((data or {}).items()):
                    if not isinstance(payload, str) or not any(
                        k in payload for k in STORAGE_CLASS_KEYS + SNAPSHOT_CLASS_KEYS
                    ):
                        # not a string, or naming no class: no embedded document to read here
                        continue
                    try:
                        embedded = yaml.safe_load(payload)
                    except yaml.YAMLError:
                        continue  # not YAML — the render pass owns that failure
                    for where, value, kind in storage_refs(embedded, f"data.{key}", in_configmap_data=False):
                        decl = declared_by_kind[kind]
                        if value not in decl:
                            out.append(
                                _find(
                                    "storage",
                                    f"{rel}: {where} (a ConfigMap value consumed via valuesFrom) "
                                    f"names {label_by_kind[kind]} {value!r}, which the repo does "
                                    f"not declare (declared: {sorted(decl)})",
                                )
                            )
    return out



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
def _lb_ranges(snap: Snapshot) -> list[tuple[str, str]]:
    """Load-balancer pool `(start, stop)` IP strings from `ippool.yaml`."""
    pool_doc = snap.first_doc(snap.abs(POOL))
    spec = pool_doc.get("spec") if isinstance(pool_doc, dict) else None
    blocks = spec.get("blocks") if isinstance(spec, dict) else None
    if not isinstance(blocks, list):
        return []
    return [
        (str(block["start"]), str(block["stop"]))
        for block in blocks
        if isinstance(block, dict) and "start" in block and "stop" in block
    ]


def egress(snap: Snapshot) -> list[Finding]:
    """Check 17: adapt Snapshot to `egressmodel.diagnose`."""
    policy_files = [(snap.rel(pf), snap.docs.get(pf, [])) for pf in snap.files_under(EGRESS_POLICY_DIR)]
    paths = egressmodel.EgressPaths(variables=TF_VARIABLES, policy_dir=EGRESS_POLICY_DIR, lb_pool=POOL)
    messages = egressmodel.diagnose(
        snap.read_text(snap.abs(TF_VARIABLES)),
        policy_files,
        lb_ranges=_lb_ranges(snap),
        paths=paths,
    )
    return [_find("egress", msg) for msg in messages]


