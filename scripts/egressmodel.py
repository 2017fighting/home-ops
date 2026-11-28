#!/usr/bin/env python3
"""The Egress Model: Terraform's direct-egress node table and Cilium policies, in one deep module.

PURE INPUTS IN, DIAGNOSTICS OUT — `diagnose(tf_text, policy_files, lb_ranges, *, paths=...)`
reads the Terraform variable declarations (`cluster_name`, `egress_pool`, `nodes`), checks pool
bounds and Cilium LB pool disjointness, evaluates every parsed `CiliumEgressGatewayPolicy`
document, compares the two declarations when both were read cleanly, and returns formatted
diagnostic sentences. It opens no file, holds no `Snapshot` or `Finding`, and imports nothing
beyond the standard library and `tfread`.

WHY ONE ENTRY POINT. `scripts/checks.py` (`egress`, check 17) is the sole caller in the
repository. Returning `Problem(Reason, where, met)` forced a 27-member `Reason` enum, untyped
positional `met` unpacking, and a 190-line `if/elif` wording switch across the seam. Collapsing
detection and phrasing behind `diagnose()` keeps invariant logic and explanation together while
letting callers inject path labels via `EgressPaths`.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence
from dataclasses import dataclass

import tfread

HOSTNAME_LABEL = "kubernetes.io/hostname"

_VAR_CANNOT = {
    "cluster_name": "check 17 cannot turn node keys into hostnames",
    "egress_pool": "check 17 cannot bound the node table's egress_ip addresses",
    "nodes": "refusing to compare a half-read node table",
}

_SHAPE_WORDS = {dict: "a mapping", list: "a list"}


@dataclass(frozen=True)
class EgressPaths:
    """Caller-supplied file labels inserted into diagnostic messages."""

    variables: str = "variables.tf"
    policy_dir: str = "egress-gateway"
    lb_pool: str = "ippool.yaml"


@dataclass(frozen=True)
class _PolicyRow:
    """One `CiliumEgressGatewayPolicy` document as read from a policy file."""

    name: str
    gateway_host: str | None
    egress_ip: str | None
    source: str = ""


def _read_quoted_var(text: str, name: str, paths: EgressPaths, out: list[str]) -> str | None:
    read = tfread.quoted_default(text, name)
    if read.reason is tfread.Reason.ABSENT:
        if name == "egress_pool":
            out.append(
                f"{paths.variables}: no `variable \"egress_pool\"` block — the direct-egress "
                f"pool itself is gone, so nothing bounds the node table (ADR-0032 D2)"
            )
        else:
            out.append(f"{paths.variables}: no `variable \"{name}\"` block — {_VAR_CANNOT[name]}")
        return None
    if read.reason is tfread.Reason.EMPTY:
        if name == "cluster_name":
            out.append(
                f"{paths.variables}: cluster_name's default is empty — node hostnames would be "
                f"keys with a bare `-` glued on, which no Node answers to"
            )
        else:
            out.append(
                f"{paths.variables}: egress_pool's default is empty — every address in the table "
                f"would then be unjudged, not in bounds"
            )
        return None
    if not read.ok:
        if read.reason is tfread.Reason.UNRECOGNISED:
            out.append(
                f"{paths.variables}: {name}'s default is {read.detail}, not a quoted string — "
                f"{_VAR_CANNOT[name]}"
            )
        else:
            out.append(
                f"{paths.variables}: `variable \"{name}\"` braces do not balance — "
                f"{_VAR_CANNOT[name]}"
            )
        return None
    return read.value


def _read_pool(
    text: str,
    lb_ranges: Sequence[tuple[str, str]],
    paths: EgressPaths,
    out: list[str],
) -> ipaddress.IPv4Network | None:
    raw = _read_quoted_var(text, "egress_pool", paths, out)
    if raw is None:
        return None
    try:
        parsed = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        out.append(
            f"{paths.variables}: egress_pool is {raw!r}, not a CIDR block — check 17 "
            f"cannot bound the node table"
        )
        return None
    if parsed.version != 4:
        out.append(
            f"{paths.variables}: egress_pool is {raw!r}, not an IPv4 CIDR block — "
            f"the node table's egress_ip addresses are IPv4, so check 17 cannot bound them"
        )
        return None
    if str(parsed) != raw:
        out.append(
            f"{paths.variables}: egress_pool is {raw!r}, which is not a network address "
            f"— its network is {parsed}, and that is the one check 17 bounds the table by"
        )

    for start_raw, stop_raw in lb_ranges:
        try:
            first = ipaddress.ip_address(start_raw)
            last = ipaddress.ip_address(stop_raw)
        except ValueError:
            continue
        if first.version != 4 or last.version != 4:
            continue
        if parsed.network_address <= last and first <= parsed.broadcast_address:
            first_s, last_s = str(first), str(last)
            fp, _, fo = first_s.rpartition(".")
            lp, _, lo = last_s.rpartition(".")
            lb_range = f".{fo}–.{lo}" if fp == lp else f"{first_s}–{last_s}"
            out.append(
                f"{paths.variables}: egress_pool {parsed} overlaps the Cilium load-balancer "
                f"pool {lb_range} ({paths.lb_pool}) — one address cannot be both a node's SNAT "
                f"source and a service VIP (ADR-0010, ADR-0032); the two pools have to "
                f"stay disjoint"
            )
            break
    return parsed


def _read_nodes(text: str, paths: EgressPaths, out: list[str]) -> dict[str, dict[str, str]] | None:
    read = tfread.hcl_map_default(text, "nodes")
    if read.reason is tfread.Reason.ABSENT:
        out.append(
            f"{paths.variables}: no `variable \"nodes\"` block — the direct-pool node table "
            f"itself is gone (ADR-0032 D2)"
        )
        return None
    if read.reason is tfread.Reason.EMPTY:
        out.append(
            f"{paths.variables}: nodes default: ZERO node rows readable — refusing to compare "
            f"against what would look like an empty table"
        )
        return None
    if read.reason is tfread.Reason.UNBALANCED:
        if read.detail and read.detail != 'variable "nodes"':
            out.append(
                f"{paths.variables}: nodes {read.detail} braces do not balance — refusing to "
                f"compare a half-read table"
            )
        else:
            out.append(
                f"{paths.variables}: `variable \"nodes\"` braces do not balance — "
                f"{_VAR_CANNOT['nodes']}"
            )
        return None
    if not read.ok:
        out.append(f"{paths.variables}: nodes default: {read.detail} — fix the shape or teach check 17")
        return None
    return read.value


def _check_node_bounds(
    nodes: dict[str, dict[str, str]],
    pool: ipaddress.IPv4Network,
    cluster_prefix: str | None,
    paths: EgressPaths,
    out: list[str],
) -> None:
    if len(nodes) > pool.num_addresses:
        plural = "" if pool.num_addresses == 1 else "es"
        out.append(
            f"{paths.variables}: {len(nodes)} nodes but `egress_pool` holds "
            f"{pool.num_addresses} address{plural} ({pool}) — a node beyond the pool has "
            f"nowhere to get an `egress_ip`, and every node is meant to carry one "
            f"(ADR-0032 D2): widen the pool, or retire a node"
        )
    seen: dict[str, str] = {}
    for key, attrs in nodes.items():
        value = tfread.unquote(attrs.get("egress_ip", '""'))
        if not value:
            continue
        host = f"{cluster_prefix}-{key}" if cluster_prefix else key
        if value in seen:
            out.append(
                f"{paths.variables}: {seen[value]} and {host} both declare egress_ip {value} — "
                f"one address, one node (ADR-0032 D2); two nodes announcing one address on "
                f"this segment is an ARP fight, and which of them the router sees is "
                f"whichever spoke last"
            )
        else:
            seen[value] = host
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            out.append(
                f"{paths.variables}: node {host}: egress_ip {value!r} is not an IP address — "
                f"check 17 cannot place it in the pool {pool}"
            )
            continue
        if address not in pool:
            out.append(
                f"{paths.variables}: node {host} has egress_ip {value}, outside the pool "
                f"{pool} declared by `egress_pool` — the router's direct rule covers only "
                f"that pool, so traffic from this address is PROXIED, not direct: the "
                f"silent leak ADR-0032 D5 exists to prevent"
            )


def _read_level(
    block: object,
    field: str,
    source: str,
    kind: type,
    out: list[str],
    *,
    is_name: bool = False,
) -> dict | list | None:
    """Read ONE level of a policy document as `kind`, recording a shape refusal if wrong.

    ABSENT is a fact, so the level below reads as empty (`kind()`); ANOTHER SHAPE is recorded
    and returns None so any policy row that depended on it is declined from table comparison.
    """
    if block is None:
        return kind()
    if not isinstance(block, kind):
        got = type(block).__name__
        want = _SHAPE_WORDS[kind]
        if is_name:
            out.append(
                f"{source}: `{field}` is {got}, not {want} — the name this policy is "
                f"reported under cannot be read, so it is quoted by document number here"
            )
        else:
            out.append(
                f"{source}: `{field}` is {got}, not {want} — the fields inside it cannot be "
                f"read, so which node this policy gates and which address it egresses through are "
                f"not weighed here"
            )
        return None
    return block


def _hostname_label(
    block: dict, field: str, source: str, out: list[str]
) -> tuple[object, bool]:
    """The node hostname under `block.nodeSelector.matchLabels`, and whether that read."""
    ns = _read_level(block.get("nodeSelector"), f"{field}.nodeSelector", source, dict, out)
    if ns is None:
        return None, False
    ml = _read_level(
        ns.get("matchLabels"), f"{field}.nodeSelector.matchLabels", source, dict, out
    )
    if ml is None:
        return None, False
    return ml.get(HOSTNAME_LABEL), True


def _read_policies(
    policy_files: Sequence[tuple[str, Sequence[object]]],
    paths: EgressPaths,
    out: list[str],
) -> tuple[list[_PolicyRow], bool]:
    """Every policy document's row, and whether every document below `metadata` was readable."""
    rows: list[_PolicyRow] = []
    if not policy_files:
        out.append(
            f"{paths.policy_dir}/ holds no *.yaml or *.yml — the per-node direct-egress "
            f"policies are gone (ADR-0032 D1)"
        )
    unreadable_documents = 0
    for source, docs in policy_files:
        for pi, doc in enumerate(docs, 1):
            if not (isinstance(doc, dict) and doc.get("kind") == "CiliumEgressGatewayPolicy"):
                continue
            md = _read_level(doc.get("metadata"), "metadata", source, dict, out, is_name=True)
            raw_name = md.get("name") if md is not None else None
            pname = raw_name if isinstance(raw_name, str) and raw_name else f"document #{pi}"
            field = f"policy {pname}: "
            spec = _read_level(doc.get("spec"), f"{field}spec", source, dict, out)
            if spec is None:
                unreadable_documents += 1
                continue
            gw = _read_level(spec.get("egressGateway"), f"{field}spec.egressGateway", source, dict, out)
            if gw is None:
                unreadable_documents += 1
                continue
            gw_host, gw_labels_read = _hostname_label(gw, f"{field}spec.egressGateway", source, out)
            if not gw_labels_read:
                unreadable_documents += 1
                continue
            ip = gw.get("egressIP")
            selectors = _read_level(spec.get("selectors"), f"{field}spec.selectors", source, list, out)
            if selectors is None:
                unreadable_documents += 1
            src_hosts: list[object] = []
            for si, selector in enumerate(selectors or []):
                sel = _read_level(selector, f"{field}spec.selectors[{si}]", source, dict, out)
                if sel is None:
                    unreadable_documents += 1
                    continue
                host, readable = _hostname_label(sel, f"{field}spec.selectors[{si}]", source, out)
                if not readable:
                    unreadable_documents += 1
                    continue
                src_hosts.append(host)

            if not selectors:
                out.append(f"{source}: policy {pname}: spec.selectors is empty — it gates nothing")
            if any(h is None for h in src_hosts):
                out.append(
                    f"{source}: policy {pname}: a selectors[].nodeSelector names no "
                    f"{HOSTNAME_LABEL} — check 17 cannot read which node it gates"
                )
            if not (isinstance(gw_host, str) and gw_host):
                out.append(
                    f"{source}: policy {pname}: egressGateway.nodeSelector names no "
                    f"{HOSTNAME_LABEL} — check 17 cannot read its gateway node"
                )
            if not (isinstance(ip, str) and ip):
                out.append(
                    f"{source}: policy {pname}: egressGateway.egressIP is missing or empty — "
                    f"an address-less policy SNATs to nothing"
                )

            sane_src = sorted({h for h in src_hosts if isinstance(h, str) and h})
            if sane_src and isinstance(gw_host, str) and gw_host and (len(sane_src) != 1 or sane_src[0] != gw_host):
                out.append(
                    f"{source}: policy {pname}: gates pods on {sane_src} but egresses through "
                    f"gateway node {gw_host!r} — the selectors must name exactly ONE hostname, "
                    f"the gateway's own (ADR-0032 D1); the gateway node does not own the other "
                    f"nodes' egressIPs, so Cilium DROPS the traffic"
                )

            rows.append(
                _PolicyRow(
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
            names = by_host[host]
            out.append(
                f"{paths.policy_dir}: hostname {host!r} is named by {len(names)} policies "
                f"({names}) — an endpoint would match two and Cilium's choice between them is "
                f"undefined"
            )
    for ip in sorted(by_ip):
        if len(by_ip[ip]) > 1:
            out.append(
                f"{paths.policy_dir}: egressIP {ip} is claimed by policies for "
                f"{sorted(by_ip[ip])} — one address, one node (ADR-0032 D2); two nodes "
                f"announcing one address on this segment is an ARP fight"
            )
    return rows, unreadable_documents == 0


def _compare(
    cluster_prefix: str,
    nodes: dict[str, dict[str, str]],
    policies: Sequence[_PolicyRow],
    paths: EgressPaths,
    out: list[str],
) -> None:
    policies_by_host: dict[str, list[_PolicyRow]] = {}
    for row in policies:
        if row.gateway_host and row.egress_ip:
            policies_by_host.setdefault(row.gateway_host, []).append(row)

    table_by_host: dict[str, str] = {}
    for key, attrs in nodes.items():
        raw = attrs.get("egress_ip", '""')
        value = tfread.unquote(raw)
        if value is None:
            out.append(
                f"{paths.variables}: node {key!r}: egress_ip is {raw!r}, not a quoted "
                f"string — check 17 cannot read it"
            )
            continue
        table_by_host[f"{cluster_prefix}-{key}"] = value

    for host in sorted(table_by_host):
        tip = table_by_host[host]
        if not tip:
            out.append(
                f"{paths.variables}: node {host} declares an EMPTY egress_ip — every node "
                f"carries one pool address (ADR-0032 D2); add egress_ip or the node's "
                f"gated pods are silently proxied"
            )
            continue
        mine = policies_by_host.get(host, [])
        if not mine:
            out.append(
                f"{paths.variables}: {host} declares egress_ip {tip} but no "
                f"CiliumEgressGatewayPolicy in {paths.policy_dir}/ names {host} — its "
                f"gated pods match no policy, masquerade to their node IP and are "
                f"PROXIED, and nothing in the cluster goes red (ADR-0032 D6); the canary "
                f"would only say so a quarter of the hour late"
            )
        else:
            for row in mine:
                if row.egress_ip != tip:
                    assert row.egress_ip is not None
                    out.append(
                        f"egress mismatch for {host}: the node table ({paths.variables}) says "
                        f"{tip}, policy {row.name} says {row.egress_ip} — one address, one node "
                        f"(ADR-0032 D2)"
                    )

    for host in sorted(set(policies_by_host) - set(table_by_host)):
        policy = policies_by_host[host][0]
        out.append(
            f"{paths.policy_dir}: policy {policy.name} names hostname "
            f"{host}, which is not in the node table ({paths.variables}) — the orphan's "
            f"selectors match nothing and nothing in the cluster says so; delete a retired "
            f"node's policy in the same change (ADR-0032, trap 9)"
        )


def diagnose(
    tf_text: str,
    policy_files: Sequence[tuple[str, Sequence[object]]],
    lb_ranges: Sequence[tuple[str, str]] = (),
    *,
    paths: EgressPaths = EgressPaths(),
) -> tuple[str, ...]:
    """Evaluate Terraform direct-egress variables and policy docs, returning diagnostic messages."""
    out: list[str] = []
    stripped = tfread.hcl_without_comments(tf_text)
    cluster_prefix = _read_quoted_var(stripped, "cluster_name", paths, out)
    pool = _read_pool(stripped, lb_ranges, paths, out)
    nodes = _read_nodes(stripped, paths, out)

    if pool is not None and nodes:
        _check_node_bounds(nodes, pool, cluster_prefix, paths, out)

    rows, policies_readable = _read_policies(policy_files, paths, out)
    if cluster_prefix and nodes and policies_readable:
        _compare(cluster_prefix, nodes, rows, paths, out)

    return tuple(out)
