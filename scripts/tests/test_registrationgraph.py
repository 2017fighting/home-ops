#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The Registration Graph's contract (`scripts/registrationgraph.py`): a graph in, loops out.

SEAM — `registrationgraph.diagnose(edges)`. The input is the graph as data (`{row: [deps]}`),
so a case states a SHAPE of graph and asserts the exact path the finding names, without
`FixtureTree` or `Snapshot`. Which ROWS feed the graph — both ResourceSets, merged, with a
dangling dep still walked — is check 4d's adapter and is pinned in `test_lint.py`
(`RegistrationGraphTest`).

Usage: uv run --script scripts/tests/test_registrationgraph.py   (a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import registrationgraph  # noqa: E402

TRAILER = (
    "— each row on the path renders its deps into spec.dependsOn, so every Kustomization "
    "on it waits for the next to become Ready and none of them ever applies (#332)"
)


class RegistrationGraphTest(unittest.TestCase):
    def test_an_empty_graph_and_a_dag_are_green(self):
        self.assertEqual(registrationgraph.diagnose({}), ())
        self.assertEqual(
            registrationgraph.diagnose({"app": ["edge"], "edge": [], "other": ["app", "edge"]}),
            (),
        )

    def test_a_node_no_row_declares_cannot_close_a_loop(self):
        """A dangling dep is a node with no outgoing edges — walked, never a finding."""
        self.assertEqual(registrationgraph.diagnose({"app": ["ghost"], "edge": []}), ())

    def test_a_self_dependency_names_its_path(self):
        (msg,) = registrationgraph.diagnose({"spine": ["spine"]})
        self.assertEqual(msg, f"cycle: spine → spine {TRAILER}")

    def test_a_two_row_loop_names_its_path(self):
        (msg,) = registrationgraph.diagnose({"alpha": ["beta"], "beta": ["alpha"]})
        self.assertEqual(msg, f"cycle: alpha → beta → alpha {TRAILER}")

    def test_the_same_loop_prints_the_same_path_from_either_end(self):
        """Rotation: the entry point depends on unrelated rows, the printed path must not."""
        self.assertEqual(
            registrationgraph.diagnose({"beta": ["alpha"], "alpha": ["beta"]}),
            registrationgraph.diagnose({"alpha": ["beta"], "beta": ["alpha"]}),
        )

    def test_the_path_is_the_SHORTEST_loop_not_the_walk_order(self):
        """The depth-first walk may reach `c` first; the reader is shown `a → b → a`."""
        edges = {"a": ["b", "x"], "b": ["a"], "x": ["y"], "y": ["a"]}
        (msg,) = registrationgraph.diagnose(edges)
        self.assertIn("cycle: a → b → a", msg)

    def test_one_component_with_several_loops_is_one_finding(self):
        """`a→b→a` and `a→c→a` are one repair, and enumerating cycles grows combinatorially."""
        (msg,) = registrationgraph.diagnose({"a": ["b", "c"], "b": ["a"], "c": ["a"]})
        self.assertIn("cycle: a → b → a", msg)

    def test_two_unrelated_loops_are_two_findings_in_a_stable_order(self):
        msgs = registrationgraph.diagnose({"zeta": ["zeta"], "alpha": ["beta"], "beta": ["alpha"]})
        self.assertEqual(
            [m.split(" — ")[0] for m in msgs],
            ["cycle: alpha → beta → alpha", "cycle: zeta → zeta"],
        )

    def test_a_finding_comes_back_as_the_one_sentence(self):
        (msg,) = registrationgraph.diagnose({"a": ["a"]})
        self.assertTrue(msg.endswith("#332)"), msg)
        self.assertIn("spec.dependsOn", msg)


if __name__ == "__main__":
    unittest.main()
