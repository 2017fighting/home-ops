"""Checks 3, 13, 14, 17: DB sets, VIP ownership, storage classes, and direct egress."""

from __future__ import annotations

import pathlib
from lintrepo import Finding
from lintrepo import Snapshot

import dbsetsmodel
import egressmodel
import storagemodel
import vipmodel
from ._common import (
    CNPG_DIR,
    EGRESS_POLICY_DIR,
    POOL,
    TF_VARIABLES,
    _find,
    all_rows,
    dep_names,
)

# ------------------------------------------------------------- 3. DB sets
# The DB Sets Model is `scripts/dbsetsmodel.py` (#476): the pg-* set, the role-Secret set,
# the registered rows' deps and the Cluster's managed roles are compared there, with the
# naming exceptions (the ops database, infra db consumers, CONTEXT.md's role-stem overrides, and
# the non-app roles) stated beside the invariants they qualify. This check hands it the four
# declarations and files every sentence under `[db]`.
#
# EVERY Cluster document under the cnpg directory is judged, not a fixed filename. For one
# merge (ADR-0057's pg_cluster → pg copy) two Clusters are declared and both must satisfy the
# model on their own — a hardcoded `cluster.yaml` would have judged the old Cluster and said
# nothing about the one that replaces it. Which files hold a Cluster is read from the index.
DB_CLUSTER_PREFIX = "cluster"


def pg_apps(snap: Snapshot) -> set[str]:
    """The app-database set: names of the pg-* files under the cnpg directory."""
    return dbsetsmodel.pg_apps([p.name for p in snap.files_under(CNPG_DIR, ".yaml")])


def cluster_files(snap: Snapshot) -> list[pathlib.Path]:
    """Every file under the cnpg directory whose first document is a `Cluster`.

    `cluster*.yaml`, judged by kind rather than trusted by name: a file that matches the
    prefix but holds something else is skipped, and the index-not-having-one case is the
    reader's finding, never a silent pass here.
    """
    found = []
    for path in snap.files_under(CNPG_DIR, ".yaml"):
        if not path.name.startswith(DB_CLUSTER_PREFIX):
            continue
        doc = snap.first_doc(path)
        if doc.get("kind") == "Cluster":
            found.append(path)
    return found


def db_sets(snap: Snapshot) -> list[Finding]:
    """Check 3: adapt Snapshot to `dbsetsmodel.diagnose`, once per declared Cluster."""
    pg_files = [p.name for p in snap.files_under(CNPG_DIR, ".yaml")]
    role_files = [p.name for p in snap.files_under(CNPG_DIR, ".sops.yaml")]
    deps = {name: dep_names(row) for name, row in all_rows(snap).items()}
    messages: list[str] = []
    for path in cluster_files(snap):
        messages.extend(
            dbsetsmodel.diagnose(
                pg_files=pg_files,
                role_files=role_files,
                deps=deps,
                cluster_doc=snap.first_doc(path),
                cluster_path=snap.rel(path),
            )
        )
    return [_find("db", msg) for msg in messages]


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


# -------------------------- 24. The protocol boundary (ADR-0075)
# A `ReadWriteMany` claim on a class whose `parameters.protocol` is block (`iscsi`,
# `nvmeof`) is not a tuning mistake — two Nodes mounting one zvol corrupt it, silently,
# with no API-server or driver complaint until the corruption shows. The rule that
# decides which protocol a volume takes is ADR-0075's, and it is a judgment a human
# makes (metadata-dense and single-writer → block; shared or bulk → NFS; rebuildable →
# the Node); what this check can judge is the ONE pairing the judgment must never
# produce, so it judges that and declines everything else — a class that names no
# protocol is skipped rather than guessed at from its name.
#
# It reads the declaration, not the live cluster: a claim already bound keeps its class
# (`storageClassName` is immutable), so the only moment this is fixable cheaply is
# before the merge. `scripts/tests/test_lint.py` pins both directions plus the decline.
def protocol_boundary(snap: Snapshot) -> list[Finding]:
    """Check 24: adapt Snapshot to `storagemodel.protocol_problems`."""
    manifest_docs = [(snap.rel(path), snap.docs.get(path, [])) for path in snap.manifest_files()]
    return [_find("storage", msg) for msg in storagemodel.protocol_problems(manifest_docs)]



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


