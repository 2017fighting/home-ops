#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The Namespace Model's contract (`scripts/namespacesmodel.py`): declarations in, sentences out.

SEAM — `namespacesmodel.bridge_problems(apps)` and `namespacesmodel.declared_problems(declared)`,
plus `has_prune_marker(doc)` as the one predicate both depend on. The input is the collection a
`Snapshot` walk would produce (name → `[(declaring file, document)]`), so a case states a
declaration rather than a repository. The real tree's declarations are check 11's adapter and
are pinned in `test_lint.py`.

Usage: uv run --script scripts/tests/test_namespacesmodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import namespacesmodel  # noqa: E402

KUSTOMIZE = namespacesmodel.PRUNE_DISABLED_KEY
OPERATOR = namespacesmodel.OPERATOR_PRUNE_KEY


def ns(name: str, labels: dict | None = None) -> dict:
    md: dict = {"name": name}
    if labels is not None:
        md["labels"] = labels
    return {"apiVersion": "v1", "kind": "Namespace", "metadata": md}


def labelled(name: str, key: str = KUSTOMIZE) -> dict:
    return ns(name, {key: "disabled"})


class PruneMarkerTest(unittest.TestCase):
    def test_either_key_protects_a_namespace(self):
        """The keys guard different controllers, and a namespace may be owned by either."""
        self.assertTrue(namespacesmodel.has_prune_marker(labelled("a", KUSTOMIZE)))
        self.assertTrue(namespacesmodel.has_prune_marker(labelled("a", OPERATOR)))

    def test_the_value_is_read_case_insensitively(self):
        self.assertTrue(namespacesmodel.has_prune_marker(ns("a", {KUSTOMIZE: "DISABLED"})))

    def test_a_label_that_is_not_disabled_is_not_the_marker(self):
        self.assertFalse(namespacesmodel.has_prune_marker(ns("a", {KUSTOMIZE: "enabled"})))

    def test_an_ANNOTATION_does_not_count(self):
        """kustomize-controller would honour it, but `kubectl get ns -l` cannot see it."""
        self.assertFalse(
            namespacesmodel.has_prune_marker(
                {"metadata": {"name": "a", "annotations": {KUSTOMIZE: "disabled"}}}
            )
        )

    def test_metadata_or_labels_in_another_shape_is_not_the_marker(self):
        self.assertFalse(namespacesmodel.has_prune_marker({"metadata": 7}))
        self.assertFalse(namespacesmodel.has_prune_marker({"metadata": {"labels": 7}}))
        self.assertFalse(namespacesmodel.has_prune_marker("Namespace"))


class BridgeProblemsTest(unittest.TestCase):
    def test_one_sentence_per_bridge_file_in_app_order(self):
        msgs = namespacesmodel.bridge_problems(["spine", "authelia"])
        self.assertEqual(len(msgs), 2)
        self.assertTrue(msgs[0].startswith("apps/authelia/namespace.yaml: bridge file"), msgs[0])
        self.assertIn("(clusters/home/app-registry.yaml, 'namespace' step)", msgs[0])

    def test_the_registry_path_is_an_argument(self):
        (msg,) = namespacesmodel.bridge_problems(["spine"], registry_path="clusters/x/registry.yaml")
        self.assertIn("clusters/x/registry.yaml", msg)

    def test_no_bridge_files_is_no_sentence(self):
        self.assertEqual(namespacesmodel.bridge_problems([]), ())


class DeclaredProblemsTest(unittest.TestCase):
    def test_a_labelled_declaration_is_green(self):
        self.assertEqual(
            namespacesmodel.declared_problems(
                {"database": [("infrastructure/database/namespace.yaml", labelled("database"))]}
            ),
            (),
        )

    def test_an_unlabelled_declaration_names_the_file_and_the_remedy(self):
        (msg,) = namespacesmodel.declared_problems(
            {"networking": [("infrastructure/edge/namespace.yaml", ns("networking"))]}
        )
        self.assertIn("infrastructure/edge/namespace.yaml: Namespace 'networking' lacks", msg)
        self.assertIn(f"kubectl get ns -l {KUSTOMIZE}=disabled", msg)

    def test_a_document_with_no_usable_name_is_named_by_its_file(self):
        (msg,) = namespacesmodel.declared_problems(
            {"": [("infrastructure/edge/stray.yaml", {"kind": "Namespace", "metadata": {}})]}
        )
        self.assertIn("infrastructure/edge/stray.yaml: Namespace document has no usable", msg)

    def test_an_excused_source_is_not_reported_twice(self):
        """A bridge file already failed as the duplicate it is; one file gets one sentence."""
        self.assertEqual(
            namespacesmodel.declared_problems(
                {"spine": [("apps/spine/namespace.yaml", ns("spine"))]},
                excused={"apps/spine/namespace.yaml"},
            ),
            (),
        )

    def test_a_name_declared_twice_is_judged_per_file(self):
        """Both files declare one namespace: an unlabelled second one is its own finding."""
        msgs = namespacesmodel.declared_problems(
            {
                "qui": [
                    ("infrastructure/edge/namespace.yaml", labelled("qui")),
                    ("clusters/home/stray.yaml", ns("qui")),
                ]
            }
        )
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("clusters/home/stray.yaml", msgs[0])

    def test_unnamed_documents_lead_then_names_in_order(self):
        msgs = namespacesmodel.declared_problems(
            {
                "zeta": [("z.yaml", ns("zeta"))],
                "": [("a.yaml", {"kind": "Namespace"})],
                "alpha": [("a2.yaml", ns("alpha"))],
            }
        )
        self.assertEqual(
            [m.split(":")[0] for m in msgs],
            ["a.yaml", "a2.yaml", "z.yaml"],
        )


if __name__ == "__main__":
    unittest.main()
