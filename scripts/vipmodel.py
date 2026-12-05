"""The VIP Ownership Model: Cilium LB pool bounds, comment table sync, and consumer ownership (ADR-0010).

PURE INPUTS IN, DIAGNOSTICS OUT — `diagnose(pool_doc, pool_text, scan_files, *, pool_path=...)`
parses the CiliumLoadBalancerIPPool `spec.blocks` and `home-ops.example.com/vip-ownership` table,
cross-checks it against the human comment table, and verifies every pool-address occurrence in
manifests and markdown files. `parse_ippool_blocks(pool_doc, *, pool_path=...)` is shared with
check 17 (`egressmodel`). It opens no files, holds no `Snapshot` or `Finding`, and imports
nothing beyond the standard library, PyYAML, and `yamlshape`.
"""

from __future__ import annotations

from collections.abc import Sequence
import re

import yaml
import yamlio

import yamlshape

DEFAULT_POOL_PATH = "infrastructure/cilium/ippool.yaml"
VIP_TABLE_ANNOTATION = "home-ops.example.com/vip-ownership"
POOL_PREFIX = "192.168.9."
COMMENT_ROW_RE = re.compile(r"^\s*#\s*\.(\d{1,3})\s+(?:-\s*\.?(\d{1,3})\s+)?(.*)$")
COMMENT_OWNER_RE = re.compile(r"^(\S+ VIP)\s+(\S+)\b")
_POOL_ADDR_RE = re.compile(r"\b192\.168\.9\.\d{1,3}\b")


def parse_ippool_blocks(
    pool_doc: object,
    *,
    pool_path: str = DEFAULT_POOL_PATH,
) -> tuple[list[dict], tuple[str, ...]]:
    """Read valid `spec.blocks` mappings from a pool document, returning `(blocks, diagnostics)`."""
    out: list[str] = []
    spec, spec_err = yamlshape.mapping(pool_doc, "spec")
    if spec_err is not None:
        out.append(
            spec_err.format(
                pool_path,
                "the pool's own address blocks cannot be read, so nothing on this file is bounded or "
                "weighed here",
            )
        )
        return [], tuple(out)
    block_list = spec.get("blocks") if spec is not None else None
    if not isinstance(block_list, list) or not block_list:
        out.append(f"{pool_path}: spec.blocks is missing or empty — cannot bound the pool")
        return [], tuple(out)
    blocks: list[dict] = []
    for block in block_list:
        if not (isinstance(block, dict) and "start" in block and "stop" in block):
            out.append(f"{pool_path}: block {block!r} is not a mapping with start/stop")
            continue
        blocks.append(block)
    return blocks, tuple(out)


def pool_bounds(
    pool_doc: object,
    *,
    pool_path: str = DEFAULT_POOL_PATH,
) -> tuple[list[tuple[int, int]], tuple[str, ...]]:
    """Extract numeric `(start_octet, stop_octet)` bounds from a pool document."""
    blocks, msgs = parse_ippool_blocks(pool_doc, pool_path=pool_path)
    out = list(msgs)
    bounds: list[tuple[int, int]] = []
    for block in blocks:
        try:
            bounds.append(
                (
                    int(str(block["start"]).rsplit(".", 1)[1]),
                    int(str(block["stop"]).rsplit(".", 1)[1]),
                )
            )
        except (ValueError, IndexError):
            out.append(f"{pool_path}: block {block!r} has non-numeric start/stop")
    return bounds, tuple(out)


def diagnose(
    pool_doc: object,
    pool_text: str,
    scan_files: Sequence[tuple[str, str]],
    *,
    pool_path: str = DEFAULT_POOL_PATH,
) -> tuple[str, ...]:
    """Return ADR-0010 VIP ownership diagnostics across `pool_doc`, `pool_text`, and `scan_files`."""
    bounds, bounds_msgs = pool_bounds(pool_doc, pool_path=pool_path)
    out = list(bounds_msgs)

    def in_pool(addr: str) -> bool:
        if not addr.startswith(POOL_PREFIX):
            return False
        try:
            last = int(addr[len(POOL_PREFIX) :])
        except ValueError:
            return False
        return any(lo <= last <= hi for lo, hi in bounds)

    pool_rows: list[dict] = []
    unreadable_consumers: set[str] = set()

    annot, annot_err = yamlshape.mapping(pool_doc, "metadata", "annotations")
    if annot_err is not None:
        out.append(
            annot_err.format(
                pool_path,
                "the annotations that carry the ownership table cannot be read, so no address is "
                "weighed against it here",
            )
        )
        return tuple(out)

    raw_table = annot.get(VIP_TABLE_ANNOTATION) if annot is not None else None
    if not isinstance(raw_table, str):
        out.append(
            f"{pool_path}: missing the {VIP_TABLE_ANNOTATION} annotation — the ownership table "
            f"must exist as data for this check to read (ADR-0010)"
        )
        return tuple(out)
    try:
        parsed = yamlio.load(raw_table)
    except yaml.YAMLError as err:
        out.append(f"{pool_path}: {VIP_TABLE_ANNOTATION} is not valid YAML: {err}")
        parsed = None
    if not isinstance(parsed, list):
        out.append(f"{pool_path}: {VIP_TABLE_ANNOTATION} must be a list of rows")
        parsed = []
    for row in parsed:
        if not isinstance(row, dict) or not isinstance(row.get("address"), str):
            out.append(f"{pool_path}: table row is not a mapping with an `address`: {row!r}")
            continue
        consumers, consumers_err = yamlshape.listing(
            row, "consumers", prefix=f"row {row['address']}: "
        )
        if consumers_err is not None:
            out.append(
                consumers_err.format(
                    pool_path,
                    "the files that may use this address cannot be read, so which of them "
                    "owns it is not weighed here",
                )
            )
            unreadable_consumers.add(row["address"])
        pool_rows.append(row)

    declared = {r["address"]: r for r in pool_rows}
    if len(declared) != len(pool_rows):
        dupes = sorted(a for a in declared if [r["address"] for r in pool_rows].count(a) > 1)
        out.append(f"{pool_path}: address declared more than once in the table: {dupes}")
    for addr in sorted(a for a in declared if not in_pool(a)):
        out.append(
            f"{pool_path}: table declares {addr}, outside the pool range(s) {bounds} — not a VIP "
            f"the pool can hand out"
        )

    comment_rows: dict[str, str] = {}
    for line in pool_text.splitlines():
        m = COMMENT_ROW_RE.match(line)
        if m:
            comment_rows[f"{POOL_PREFIX}{m.group(1)}"] = m.group(3).strip()
    free_rows = {a for a, txt in comment_rows.items() if "free" in txt.lower()}
    for addr in sorted(set(comment_rows) - set(declared) - free_rows):
        out.append(
            f"{pool_path}: the comment table names {addr}, which is not in the "
            f"{VIP_TABLE_ANNOTATION} data table ({sorted(declared)})"
        )
    for addr in sorted(set(declared) - set(comment_rows)):
        out.append(
            f"{pool_path}: the {VIP_TABLE_ANNOTATION} table declares {addr}, which the comment "
            f"table above it does not render — the two must agree"
        )
    for addr in sorted(set(declared) & set(comment_rows) - free_rows):
        row = declared[addr]
        owner = row.get("owner")
        m = COMMENT_OWNER_RE.match(comment_rows[addr])
        if not m:
            out.append(
                f"{pool_path}: comment row for {addr} does not carry a `<kind> VIP  <owner>` "
                f"column pair: {comment_rows[addr]!r}"
            )
            continue
        c_owner = m.group(2)
        if isinstance(owner, str) and c_owner != owner:
            out.append(
                f"{pool_path}: {addr} is owned by {owner!r} in the data table, but its comment "
                f"row says {c_owner!r} — the two must agree"
            )

    allowed_by_addr: dict[str, set[str]] = {}
    for r in pool_rows:
        consumers = r.get("consumers")
        files = {r.get("pinned_in")} | set(consumers if isinstance(consumers, list) else [])
        allowed_by_addr[r["address"]] = {f for f in files if f}

    for rel, text in scan_files:
        if rel == pool_path:
            continue
        is_markdown = rel.endswith(".md")
        for lineno, line in enumerate(text.splitlines(), 1):
            code = line.split("#", 1)[0]
            found = {a for a in _POOL_ADDR_RE.findall(line) if in_pool(a)}
            for addr in sorted(found):
                # Safe: `declared` is built from `pool_rows`, and every entry of it is a mapping.
                owner = (declared.get(addr) or {}).get("owner")
                in_comment = is_markdown or not _POOL_ADDR_RE.search(code)
                if addr not in declared:
                    out.append(
                        f"{rel}:{lineno}: {'comment names' if in_comment else 'uses'} VIP "
                        f"{addr}, which the ownership table ({pool_path}) does not declare — "
                        + (
                            "this is how a stale address misleads a reader (ADR-0010)"
                            if in_comment
                            else "declare it or correct it (ADR-0010)"
                        )
                    )
                elif not in_comment and rel not in allowed_by_addr.get(addr, set()):
                    if addr in unreadable_consumers:
                        continue
                    out.append(
                        f"{rel}:{lineno}: VIP {addr} is owned by {owner!r} and belongs to "
                        f"{sorted(allowed_by_addr.get(addr, set()))} — this file is not one "
                        f"of its pinned_in/consumers entries (ADR-0010: one owner per address)"
                    )
    return tuple(out)
