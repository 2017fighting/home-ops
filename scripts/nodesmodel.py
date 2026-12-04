#!/usr/bin/env python3
"""The node read both verifiers ask: `kubectl get nodes` items in, nodes and holes out (#474).

WHY THIS MODULE EXISTS. `spegel-verify` and `verify-images` answered the same question from
the same input — "which nodes should I verify, and which of them can I not address?" — with
the same walk over `status.addresses`, the same choice (`InternalIP`), the same refusal
sentence (`node(s) with no InternalIP: … — cannot verify them`, character for character) and
the same `… .get("items") or []` at the call site. Two copies of one rule drift in the
direction nobody watches: the copy that is not being edited. One rule, one place, two
consumers is the whole reason the file is here.

WHAT IT DECIDES: which items are addressable, in what order, and what a node with no
`InternalIP` is called. Nothing else.

WHAT IT DELIBERATELY DOES NOT DECIDE — the empty read. The two callers answer it differently
and both are right for their own subject. `spegel-verify` renders it as
`refuse_empty("nodes")`: an audit that cannot see the cluster has nothing to report.
`verify-images` raises an `AuditError` naming its own `--nodes` override, because the upgrade
check HAS an escape hatch to offer and the mirror audit does not. Folding those two sentences
together would make one of them lie about what the caller can do next, so the module carries
only the sentence both of them actually share (`NodeRead.reason`).

WHY `Node` CARRIES THE NAME as well as the address. `verify-images` only needs the address
(talosctl takes `-n <ip>`), but `spegel-verify`'s findings name the node — "home-cp-1:
/etc/cri/conf.d/hosts is missing" is the line an operator acts on, and an IP alone would send
them looking up the mapping by hand. Returning addresses alone would put the name walk back
in the caller that needs it, which is exactly the duplication this file removes.

WHAT IT REFUSES TO RAISE ON. A `kubectl` answer can surprise in four places: no `metadata`,
no `status`, an address entry that is not an object, and an `InternalIP` whose `address` is
missing or not a non-empty string. Every one of them is "this node has no usable InternalIP"
— the answer both callers have a sentence for — and none is an exception: an item this reader
cannot parse is a node the run never verified, and turning that into a crash (or, worse, into
silence) is how a check reports clean over a node it never asked about.
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass

INTERNAL_IP = "InternalIP"


@dataclass(frozen=True)
class Node:
    """One node the cluster API named, with the address `talosctl -n` is pointed at."""

    name: str
    address: str


@dataclass(frozen=True)
class NodeRead:
    """What the item list held: the addressable nodes, and the names of the rest.

    Total by construction — `nodes` and `unaddressable` are both answers, never an
    exception — so a caller's next line is a decision about the data rather than a
    `try` block around a parser.
    """

    nodes: tuple[Node, ...] = ()
    unaddressable: tuple[str, ...] = ()

    @property
    def addresses(self) -> tuple[str, ...]:
        """The InternalIPs, in the order the API listed them — what a pull loop walks."""
        return tuple(node.address for node in self.nodes)

    def reason(self) -> str | None:
        """The one sentence both verifiers say about a node with no InternalIP, or `None`.

        Here rather than in each caller because it is the SAME sentence in both: the two
        modules were written independently and produced it word for word, which is what
        made the duplication visible in the first place (#474). The empty answer is not
        here — it is not the same sentence, and it should not be (see the header).
        """
        if not self.unaddressable:
            return None
        return f"node(s) with no InternalIP: {', '.join(self.unaddressable)} — cannot verify them"


def _name(item: Mapping[str, object]) -> str:
    """The node's name, or `?` — a finding still has to say which node it is about."""
    meta = item.get("metadata")
    name = meta.get("name") if isinstance(meta, Mapping) else None
    return name if isinstance(name, str) and name else "?"


def _internal_ip(item: Mapping[str, object]) -> str | None:
    """The first usable `InternalIP` in `status.addresses`, or `None`."""
    status = item.get("status")
    raw = status.get("addresses") if isinstance(status, Mapping) else None
    for entry in raw or ():
        if not isinstance(entry, Mapping) or entry.get("type") != INTERNAL_IP:
            continue
        address = entry.get("address")
        if isinstance(address, str) and address:
            return address
    return None


def nodes_from_items(items: Sequence[Mapping[str, object]]) -> NodeRead:
    """Read `kubectl get nodes -o json` items into addressable nodes plus the rest.

    Takes anything shaped like the API's `items` array — a parsed response, a fixture, a
    literal in a test — because that is exactly the shape both callers have: one hands over
    `kubectl_json(...).get("items") or []`, the other a JSON fixture from `scripts/tests/`.
    """
    nodes: list[Node] = []
    unaddressable: list[str] = []
    for item in items:
        address = _internal_ip(item)
        name = _name(item)
        if address is None:
            unaddressable.append(name)
        else:
            nodes.append(Node(name, address))
    return NodeRead(nodes=tuple(nodes), unaddressable=tuple(unaddressable))
