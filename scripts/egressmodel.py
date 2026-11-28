#!/usr/bin/env python3
"""The Egress Model: Terraform's direct-egress node table and Cilium policies, as data.

PURE INPUTS IN, A MODEL OUT — and nothing else. `read(tf_text, policy_files, lb_ranges)`
reads the Terraform variable declarations (`cluster_name`, `egress_pool`, `nodes`),
checks pool bounds and Cilium LB pool disjointness, evaluates every parsed
`CiliumEgressGatewayPolicy` document, and compares the two declarations when both were
read cleanly. It opens no file, names no repo path, holds no `Finding`, writes no
sentence, and imports nothing beyond the standard library and `tfread`.

WHY THIS MODULE EXISTS. Check 17 (`egress` in `scripts/checks.py`) used to hold 660 lines
of inline HCL map-literal parsing, CIDR arithmetic, policy inspection, check-13 LB-pool
coupling (`POOL_PREFIX`), and report prose fused together. Extracting the HCL map reader
into `scripts/tfread.py` and the domain evaluation here mirrors `cfmodel.py` and
`autheliamodel.py`: every HCL, CIDR, and policy edge case can be tested over plain inputs
without constructing a repository fixture tree, while `checks.py` stays a thin `Snapshot`
adapter and wording table.

WHAT THIS MODULE DOES NOT DECIDE: where `variables.tf`, `egress-gateway/`, or `ippool.yaml`
live in git, what label a finding carries (`egress`), or how findings are worded.

WHAT IT DOES DECIDE, and states as a `Reason`: which shapes it refuses. A policy document is
YAML, so `metadata`, `spec`, `spec.selectors` and every `nodeSelector`/`matchLabels` under them
can be something other than the mapping or list this model reads. A `Reason` rather than a
`(x or {}).get(...)` fallback, because the two facts that idiom folds are different: a level
that is ABSENT is a fact about the file (the field below reads as nothing and what the check
says about it stays true), while a level that is THERE in another shape is a reason — one
`POLICY_SHAPE_UNMODELLED` naming the field, and the comparison it made unanswerable is
declined (`policies_readable`) rather than answered from an empty default.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

import tfread

HOSTNAME_LABEL = "kubernetes.io/hostname"


class Reason(Enum):
    """Why one piece of the direct-egress declaration or comparison is wrong. Never prose."""

    VAR_ABSENT = "var_absent"
    VAR_UNBALANCED = "var_unbalanced"
    VAR_EMPTY = "var_empty"
    VAR_UNRECOGNISED = "var_unrecognised"
    POOL_NOT_CIDR = "pool_not_cidr"
    POOL_NOT_IPV4 = "pool_not_ipv4"
    POOL_NOT_NETWORK_ADDRESS = "pool_not_network_address"
    POOL_OVERLAPS_LB = "pool_overlaps_lb"
    POOL_CAPACITY_EXCEEDED = "pool_capacity_exceeded"
    NODE_DUPLICATE_IP = "node_duplicate_ip"
    NODE_IP_INVALID = "node_ip_invalid"
    NODE_IP_OUTSIDE_POOL = "node_ip_outside_pool"
    NO_POLICY_FILES = "no_policy_files"
    POLICY_NAME_SHAPE_UNMODELLED = "policy_name_shape_unmodelled"
    POLICY_SHAPE_UNMODELLED = "policy_shape_unmodelled"
    POLICY_NO_SELECTORS = "policy_no_selectors"
    POLICY_SELECTOR_MISSING_HOST = "policy_selector_missing_host"
    POLICY_GATEWAY_MISSING_HOST = "policy_gateway_missing_host"
    POLICY_MISSING_IP = "policy_missing_ip"
    POLICY_SELECTOR_MISMATCH = "policy_selector_mismatch"
    POLICY_DUPLICATE_HOST = "policy_duplicate_host"
    POLICY_DUPLICATE_IP = "policy_duplicate_ip"
    NODE_IP_UNQUOTED = "node_ip_unquoted"
    NODE_IP_EMPTY = "node_ip_empty"
    NODE_MISSING_POLICY = "node_missing_policy"
    NODE_POLICY_IP_MISMATCH = "node_policy_ip_mismatch"
    ORPHAN_POLICY = "orphan_policy"


@dataclass(frozen=True)
class Problem:
    """One structured issue discovered while reading or comparing direct-egress inputs."""

    reason: Reason
    where: str
    met: tuple[str, ...] = ()


@dataclass(frozen=True)
class PolicyRow:
    """One `CiliumEgressGatewayPolicy` document as read from a policy file."""

    name: str
    gateway_host: str | None
    egress_ip: str | None
    source: str = ""


@dataclass(frozen=True)
class EgressModel:
    """The direct-egress declarations and comparison outcome as structured data.

    `policies_readable` is the policy side of "could this be judged at all": False when a
    policy document's own shape stopped this model reading it (see `POLICY_SHAPE_UNMODELLED`),
    because the row that never got built would make the node table's own correct entry read as
    a node no policy gates — the orphanhood accusation the `nodes is None` decline exists to
    prevent, arriving from the other side. It follows the DOCUMENT's shape and nothing else.
    """

    cluster_prefix: str | None
    pool: ipaddress.IPv4Network | None
    nodes: dict[str, dict[str, str]] | None
    policies: tuple[PolicyRow, ...]
    problems: tuple[Problem, ...]
    policies_readable: bool = True

    @property
    def comparable(self) -> bool:
        """Both sides read: cluster_name and nodes non-empty, and no policy shape refused."""
        return bool(self.cluster_prefix) and bool(self.nodes) and self.policies_readable


def _read_quoted_var(text: str, name: str, out: list[Problem]) -> str | None:
    read = tfread.quoted_default(text, name)
    if read.reason is tfread.Reason.ABSENT:
        out.append(Problem(Reason.VAR_ABSENT, name))
        return None
    if read.reason is tfread.Reason.EMPTY:
        out.append(Problem(Reason.VAR_EMPTY, name))
        return None
    if not read.ok:
        reason = (
            Reason.VAR_UNRECOGNISED
            if read.reason is tfread.Reason.UNRECOGNISED
            else Reason.VAR_UNBALANCED
        )
        out.append(Problem(reason, name, (read.detail,)))
        return None
    return read.value


def _read_pool(
    text: str, lb_ranges: Sequence[tuple[str, str]], out: list[Problem]
) -> ipaddress.IPv4Network | None:
    raw = _read_quoted_var(text, "egress_pool", out)
    if raw is None:
        return None
    try:
        parsed = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        out.append(Problem(Reason.POOL_NOT_CIDR, "egress_pool", (raw,)))
        return None
    if parsed.version != 4:
        out.append(Problem(Reason.POOL_NOT_IPV4, "egress_pool", (raw,)))
        return None
    if str(parsed) != raw:
        out.append(Problem(Reason.POOL_NOT_NETWORK_ADDRESS, "egress_pool", (raw, str(parsed))))

    for start_raw, stop_raw in lb_ranges:
        try:
            first = ipaddress.ip_address(start_raw)
            last = ipaddress.ip_address(stop_raw)
        except ValueError:
            continue
        if first.version != 4 or last.version != 4:
            continue
        if parsed.network_address <= last and first <= parsed.broadcast_address:
            out.append(
                Problem(Reason.POOL_OVERLAPS_LB, "egress_pool", (str(parsed), str(first), str(last)))
            )
            break
    return parsed


def _read_nodes(text: str, out: list[Problem]) -> dict[str, dict[str, str]] | None:
    read = tfread.hcl_map_default(text, "nodes")
    if read.reason is tfread.Reason.ABSENT:
        out.append(Problem(Reason.VAR_ABSENT, "nodes"))
        return None
    if read.reason is tfread.Reason.EMPTY:
        out.append(Problem(Reason.VAR_EMPTY, "nodes"))
        return None
    if read.reason is tfread.Reason.UNBALANCED:
        out.append(Problem(Reason.VAR_UNBALANCED, "nodes", (read.detail,)))
        return None
    if not read.ok:
        out.append(Problem(Reason.VAR_UNRECOGNISED, "nodes", (read.detail,)))
        return None
    return read.value


def _check_node_bounds(
    nodes: dict[str, dict[str, str]],
    pool: ipaddress.IPv4Network,
    cluster_prefix: str | None,
    out: list[Problem],
) -> None:
    if len(nodes) > pool.num_addresses:
        out.append(
            Problem(
                Reason.POOL_CAPACITY_EXCEEDED,
                "nodes",
                (str(len(nodes)), str(pool.num_addresses), str(pool)),
            )
        )
    seen: dict[str, str] = {}
    for key, attrs in nodes.items():
        value = tfread.unquote(attrs.get("egress_ip", '""'))
        if not value:
            continue
        host = f"{cluster_prefix}-{key}" if cluster_prefix else key
        if value in seen:
            out.append(Problem(Reason.NODE_DUPLICATE_IP, "nodes", (seen[value], host, value)))
        else:
            seen[value] = host
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            out.append(Problem(Reason.NODE_IP_INVALID, host, (value, str(pool))))
            continue
        if address not in pool:
            out.append(Problem(Reason.NODE_IP_OUTSIDE_POOL, host, (value, str(pool))))


# The phrase a kind is REPORTED as, in `Problem.met`, so the wording stays with the caller.
_SHAPE_WORDS = {dict: "a mapping", list: "a list"}


def _read_level(
    block: object,
    field: str,
    source: str,
    kind: type,
    reason: Reason,
    out: list[Problem],
) -> dict | list | None:
    """Read ONE level of a policy document as the shape this model needs from it.

    ABSENT is a fact, so the level below reads as it always has (`kind()`); ANOTHER SHAPE is a
    reason, so one `Problem(reason, where=source, met=(field, what it met, what was wanted))`
    is recorded and None comes back, which DECLINES the row that depended on it. `field` is the
    path as the check words it (`policy egress-cp-0: spec.selectors[0]`), built here because
    that is where the walk knows it; the SENTENCE stays in the caller.
    """
    if block is None:
        return kind()
    if not isinstance(block, kind):
        out.append(Problem(reason, source, (field, type(block).__name__, _SHAPE_WORDS[kind])))
        return None
    return block


def _hostname_label(
    block: dict, field: str, source: str, out: list[Problem]
) -> tuple[object, bool]:
    """The node hostname under `block.nodeSelector.matchLabels`, and whether that read.

    A missing label is a FACT and comes back None with `True` — the sentences below then say
    the selector names no hostname, which is what the file wrote. A `nodeSelector` or a
    `matchLabels` in another shape is a REASON, named here under `[egress]`, and the `False`
    says the caller must not turn it into that absence sentence: nobody read those labels.
    """
    ns = _read_level(
        block.get("nodeSelector"), f"{field}.nodeSelector", source, dict, Reason.POLICY_SHAPE_UNMODELLED, out
    )
    if ns is None:
        return None, False
    ml = _read_level(
        ns.get("matchLabels"),
        f"{field}.nodeSelector.matchLabels",
        source,
        dict,
        Reason.POLICY_SHAPE_UNMODELLED,
        out,
    )
    if ml is None:
        return None, False
    return ml.get(HOSTNAME_LABEL), True


def _read_policies(
    policy_files: Sequence[tuple[str, Sequence[object]]], out: list[Problem]
) -> tuple[list[PolicyRow], bool]:
    """Every policy document's row, and whether every DOCUMENT was readable.

    The second half is the model's `policies_readable`: any level below `metadata` that is not
    the shape this reads — `spec`, `egressGateway`, a `nodeSelector`/`matchLabels` chain, the
    `selectors` list or one of its entries — leaves NO row (or a row missing the node it gates),
    and that is what makes the node table's own entry read as a node no policy gates. So the
    comparison is declined, while everything about a readable document is still said.

    A policy's NAME is deliberately not part of it (`POLICY_NAME_SHAPE_UNMODELLED`). The name is
    not a field the comparison reads: an unreadable one costs the name, which is then quoted by
    document number, and the row it belongs to still carries the node and the address — so its
    siblings' duplicate-host and duplicate-address findings are still weighed.
    """
    rows: list[PolicyRow] = []
    if not policy_files:
        out.append(Problem(Reason.NO_POLICY_FILES, ""))
    unreadable_documents = 0
    for source, docs in policy_files:
        for pi, doc in enumerate(docs, 1):
            if not (isinstance(doc, dict) and doc.get("kind") == "CiliumEgressGatewayPolicy"):
                continue
            # SHAPE FIRST, one level at a time: an unreadable `metadata` costs the NAME only,
            # and is named here because this model is the only reader of these documents.
            md = _read_level(
                doc.get("metadata"), "metadata", source, dict, Reason.POLICY_NAME_SHAPE_UNMODELLED, out
            )
            raw_name = md.get("name") if md is not None else None
            pname = raw_name if isinstance(raw_name, str) and raw_name else f"document #{pi}"
            field = f"policy {pname}: "
            spec = _read_level(
                doc.get("spec"), f"{field}spec", source, dict, Reason.POLICY_SHAPE_UNMODELLED, out
            )
            if spec is None:
                unreadable_documents += 1
                continue
            gw = _read_level(
                spec.get("egressGateway"),
                f"{field}spec.egressGateway",
                source,
                dict,
                Reason.POLICY_SHAPE_UNMODELLED,
                out,
            )
            if gw is None:
                unreadable_documents += 1
                continue
            gw_host, gw_labels_read = _hostname_label(gw, f"{field}spec.egressGateway", source, out)
            if not gw_labels_read:
                unreadable_documents += 1
                continue
            ip = gw.get("egressIP")
            selectors = _read_level(
                spec.get("selectors"),
                f"{field}spec.selectors",
                source,
                list,
                Reason.POLICY_SHAPE_UNMODELLED,
                out,
            )
            if selectors is None:
                unreadable_documents += 1
            src_hosts: list[object] = []
            for si, selector in enumerate(selectors or []):
                sel = _read_level(
                    selector,
                    f"{field}spec.selectors[{si}]",
                    source,
                    dict,
                    Reason.POLICY_SHAPE_UNMODELLED,
                    out,
                )
                if sel is None:
                    # A selector nobody can read is a node this policy may gate: the walk cannot
                    # say which, so the comparison cannot either.
                    unreadable_documents += 1
                    continue
                host, readable = _hostname_label(sel, f"{field}spec.selectors[{si}]", source, out)
                if not readable:
                    unreadable_documents += 1
                    continue
                src_hosts.append(host)

            # The ABSENCE sentence is about a list that is EMPTY, so it is only sayable about
            # one: a `selectors` nobody could read has its own finding above.
            if not selectors:
                out.append(Problem(Reason.POLICY_NO_SELECTORS, source, (pname,)))
            if any(h is None for h in src_hosts):
                out.append(Problem(Reason.POLICY_SELECTOR_MISSING_HOST, source, (pname,)))
            if not (isinstance(gw_host, str) and gw_host):
                out.append(Problem(Reason.POLICY_GATEWAY_MISSING_HOST, source, (pname,)))
            if not (isinstance(ip, str) and ip):
                out.append(Problem(Reason.POLICY_MISSING_IP, source, (pname,)))

            sane_src = sorted({h for h in src_hosts if isinstance(h, str) and h})
            if sane_src and isinstance(gw_host, str) and gw_host and (len(sane_src) != 1 or sane_src[0] != gw_host):
                out.append(Problem(Reason.POLICY_SELECTOR_MISMATCH, source, (pname, gw_host, *sane_src)))

            rows.append(
                PolicyRow(
                    name=pname,
                    gateway_host=gw_host if isinstance(gw_host, str) and gw_host else None,
                    egress_ip=ip if isinstance(ip, str) and ip else None,
                    source=source,
                )
            )

    readable = [row for row in rows if row.gateway_host and row.egress_ip]
    by_host: dict[str, list[str]] = {}
    by_ip: dict[str, list[str]] = {}
    for row in readable:
        assert row.gateway_host is not None and row.egress_ip is not None
        by_host.setdefault(row.gateway_host, []).append(row.name)
        by_ip.setdefault(row.egress_ip, []).append(row.gateway_host)
    for host in sorted(by_host):
        if len(by_host[host]) > 1:
            out.append(Problem(Reason.POLICY_DUPLICATE_HOST, host, tuple(by_host[host])))
    for ip in sorted(by_ip):
        if len(by_ip[ip]) > 1:
            out.append(Problem(Reason.POLICY_DUPLICATE_IP, ip, tuple(sorted(by_ip[ip]))))
    return rows, unreadable_documents == 0


def _compare(
    cluster_prefix: str,
    nodes: dict[str, dict[str, str]],
    policies: Sequence[PolicyRow],
    out: list[Problem],
) -> None:
    policies_by_host: dict[str, list[PolicyRow]] = {}
    for row in policies:
        if row.gateway_host and row.egress_ip:
            policies_by_host.setdefault(row.gateway_host, []).append(row)

    table_by_host: dict[str, str] = {}
    for key, attrs in nodes.items():
        raw = attrs.get("egress_ip", '""')
        value = tfread.unquote(raw)
        if value is None:
            out.append(Problem(Reason.NODE_IP_UNQUOTED, key, (raw,)))
            continue
        table_by_host[f"{cluster_prefix}-{key}"] = value

    for host in sorted(table_by_host):
        tip = table_by_host[host]
        if not tip:
            out.append(Problem(Reason.NODE_IP_EMPTY, host))
            continue
        mine = policies_by_host.get(host, [])
        if not mine:
            out.append(Problem(Reason.NODE_MISSING_POLICY, host, (tip,)))
        else:
            for row in mine:
                if row.egress_ip != tip:
                    assert row.egress_ip is not None
                    out.append(
                        Problem(Reason.NODE_POLICY_IP_MISMATCH, host, (tip, row.name, row.egress_ip))
                    )

    for host in sorted(set(policies_by_host) - set(table_by_host)):
        policy = policies_by_host[host][0]
        out.append(Problem(Reason.ORPHAN_POLICY, policy.source, (policy.name, host)))


def read(
    tf_text: str,
    policy_files: Sequence[tuple[str, Sequence[object]]],
    lb_ranges: Sequence[tuple[str, str]] = (),
) -> EgressModel:
    """Read Terraform variables and parsed policy files into an `EgressModel`."""
    problems: list[Problem] = []
    stripped = tfread.hcl_without_comments(tf_text)
    cluster_prefix = _read_quoted_var(stripped, "cluster_name", problems)
    pool = _read_pool(stripped, lb_ranges, problems)
    nodes = _read_nodes(stripped, problems)

    if pool is not None and nodes:
        _check_node_bounds(nodes, pool, cluster_prefix, problems)

    rows, policies_readable = _read_policies(policy_files, problems)
    policies = tuple(rows)
    if cluster_prefix and nodes and policies_readable:
        _compare(cluster_prefix, nodes, policies, problems)

    return EgressModel(
        cluster_prefix=cluster_prefix,
        pool=pool,
        nodes=nodes,
        policies=policies,
        problems=tuple(problems),
        policies_readable=policies_readable,
    )
