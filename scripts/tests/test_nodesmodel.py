#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The node read's contract: `kubectl get nodes` items in, nodes and holes out (#474).

SEAM — `scripts/nodesmodel.py`'s module interface, over parsed JSON and nothing else. That
is the point of the module: `spegel-verify` and `verify-images` used to answer this question
twice, so the only way to exercise either copy was to stand up that member's whole CLI (a
stubbed `kubectl`, a `talosctl` that answers files, a daemonset document). Here a case names
a SHAPE of API answer and the answer it must produce — four inputs, no cluster, no fixture
repository.

THE FOUR THINGS PINNED HERE, each because a caller's next line depends on it:

  * ORDER AND ADDRESSES — the InternalIPs come out in the order the API listed them. Both
    consumers walk the result serially (one node at a time, so a slow pull or a missing file
    is attributable), and `verify-images` prints them in a plan an operator reads.
  * A NODE WITH NO InternalIP IS A VALUE, never an exception — `NodeRead.unaddressable` and
    the one sentence `reason()` phrases. Both members say that sentence; it is here so it
    cannot drift between them, and a case asserts its exact wording on purpose.
  * THE NAME IS CARRIED even when only the address is used, because `spegel-verify`'s
    findings are per-node sentences. `?` is the name of an item with no `metadata.name` —
    a finding still has to name something.
  * NOTHING IN A `kubectl` ANSWER RAISES — missing `metadata`, missing `status`, an address
    list that is not a list, an address entry that is not an object, an `InternalIP` whose
    `address` is empty or numeric. An unparsed node is a node the run did NOT verify, and a
    crash (or a silent skip) is how a check reports clean over one it never asked about.

WHAT IS DELIBERATELY NOT HERE: what an EMPTY read means. The two members disagree on
purpose — `refuse_empty("nodes")` in the audit, `AuditError("no nodes found — pass --nodes")`
in the upgrade check — so each is asserted in its own suite (`test_spegel_verify.py`,
`test_verify_images.py`) and neither is asserted here.

Usage: uv run --script scripts/tests/test_nodesmodel.py   (a stage of validate:checks)
"""

import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
FIXTURE = HERE / "fixtures" / "nodes.json"

sys.path.insert(0, str(SCRIPTS))

import nodesmodel  # noqa: E402


def item(name: str | None, *addresses: tuple[str, object]) -> dict:
    """One `kubectl get nodes` item, shaped the way the API shapes it."""
    doc: dict = {"status": {"addresses": [{"type": kind, "address": value} for kind, value in addresses]}}
    if name is not None:
        doc["metadata"] = {"name": name}
    return doc


class AddressableTest(unittest.TestCase):
    """The happy path: every node has an InternalIP, in the order the API listed them."""

    def test_the_repository_fixture_reads_in_order(self):
        import json

        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        read = nodesmodel.nodes_from_items(data["items"])
        self.assertEqual(read.addresses, ("192.168.9.10", "192.168.9.11", "192.168.9.12"))
        self.assertEqual([node.name for node in read.nodes], ["home-cp-0", "home-cp-1", "home-cp-2"])
        self.assertEqual(read.unaddressable, ())
        self.assertIsNone(read.reason())

    def test_the_internal_ip_wins_over_other_address_kinds(self):
        read = nodesmodel.nodes_from_items(
            [item("cp-0", ("Hostname", "cp-0"), ("InternalIP", "10.0.0.1"), ("InternalIP", "10.0.0.9"))]
        )
        self.assertEqual(read.addresses, ("10.0.0.1",), "the first InternalIP, not a later one")

    def test_an_address_kind_that_is_not_internal_ip_is_not_an_address(self):
        read = nodesmodel.nodes_from_items([item("cp-0", ("ExternalIP", "203.0.113.7"), ("Hostname", "cp-0"))])
        self.assertEqual(read.nodes, ())
        self.assertEqual(read.unaddressable, ("cp-0",))


class UnaddressableTest(unittest.TestCase):
    """A node with no usable InternalIP: named, refused in one sentence, never dropped."""

    def test_a_node_without_an_internal_ip_is_named_and_the_sentence_is_exact(self):
        read = nodesmodel.nodes_from_items([item("cp-0", ("InternalIP", "10.0.0.1")), item("cp-1")])
        self.assertEqual([node.name for node in read.nodes], ["cp-0"])
        self.assertEqual(read.unaddressable, ("cp-1",))
        self.assertEqual(
            read.reason(),
            "node(s) with no InternalIP: cp-1 — cannot verify them",
            "both verifiers print this sentence; drift between them is what #474 removed",
        )

    def test_several_holes_are_listed_in_one_sentence(self):
        read = nodesmodel.nodes_from_items([item("cp-1"), item("cp-0", ("InternalIP", "10.0.0.1")), item("cp-2")])
        self.assertEqual([node.name for node in read.nodes], ["cp-0"])
        self.assertEqual(read.reason(), "node(s) with no InternalIP: cp-1, cp-2 — cannot verify them")

    def test_an_item_with_no_name_is_still_named_question_mark(self):
        read = nodesmodel.nodes_from_items([item(None, ("Hostname", "x"))])
        self.assertEqual(read.unaddressable, ("?",), "a finding has to name something")


class TotalTest(unittest.TestCase):
    """Nothing a `kubectl` answer can contain raises: a shape this reader cannot use is a hole."""

    def test_malformed_items_are_holes_rather_than_crashes(self):
        shapes: list[object] = [
            {},
            {"metadata": {"name": "a"}},
            {"metadata": {"name": "a"}, "status": None},
            {"metadata": {"name": "a"}, "status": {}},
            {"metadata": {"name": "a"}, "status": {"addresses": None}},
            {"metadata": {"name": "a"}, "status": {"addresses": "not-a-list"}},
            {"metadata": {"name": "a"}, "status": {"addresses": [None]}},
            {"metadata": {"name": "a"}, "status": {"addresses": [{}, {"type": "InternalIP"}]}},
            {"metadata": {"name": "a"}, "status": {"addresses": [{"type": "InternalIP", "address": ""}]}},
            {"metadata": {"name": "a"}, "status": {"addresses": [{"type": "InternalIP", "address": 10}]}},
            {"metadata": None, "status": {"addresses": [{"type": "InternalIP", "address": "10.0.0.1"}]}},
        ]
        for shape in shapes:
            with self.subTest(shape=shape):
                read = nodesmodel.nodes_from_items([shape])
                self.assertEqual(len(read.nodes) + len(read.unaddressable), 1,
                                 "every item lands in exactly one bucket")
                self.assertEqual(read.reason() is not None, bool(read.unaddressable))
                self.assertEqual(read.addresses, tuple(node.address for node in read.nodes))

    def test_an_addressable_item_survives_a_malformed_neighbour(self):
        read = nodesmodel.nodes_from_items([{}, item("cp-0", ("InternalIP", "10.0.0.1"))])
        self.assertEqual(read.addresses, ("10.0.0.1",))
        self.assertEqual(read.unaddressable, ("?",))

    def test_an_empty_item_list_is_two_empty_answers_not_a_failure(self):
        """Emptiness is the callers' to interpret — and they interpret it differently."""
        read = nodesmodel.nodes_from_items([])
        self.assertEqual((read.nodes, read.unaddressable, read.addresses), ((), (), ()))
        self.assertIsNone(read.reason())


if __name__ == "__main__":
    unittest.main()
