#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The App Registry Template's contract (`scripts/registrytemplate.py`).

TWO SEAMS — `read(doc)` projects the ResourceSet document once, and the two subjects read it:
`namespace_problems(t)` (check 11's half) and `edge_problems(t)` (check 6's half). A case
states a document, so a template bug fails here rather than as a finding about a repository
that is internally consistent. The real `clusters/home/app-registry.yaml` is check 11's
adapter and is pinned in `test_lint.py`.

Usage: uv run --script scripts/tests/test_registrytemplate.py   (a stage of validate:checks)
"""

from __future__ import annotations

import copy
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import registrytemplate  # noqa: E402

KUSTOMIZE = registrytemplate.PRUNE_DISABLED_KEY
OPERATOR = registrytemplate.OPERATOR_PRUNE_KEY

NS_TEMPLATE = """\
---
apiVersion: v1
kind: Namespace
metadata:
  name: << inputs.name >>
  labels:
    kustomize.toolkit.fluxcd.io/prune: disabled
    fluxcd.controlplane.io/prune: disabled
"""

EDGE_PATCH = """\
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: edge-parentref-patch-target
spec:
  parentRefs:
    - name: edge
      namespace: networking
      sectionName: websecure
"""


def green_doc() -> dict:
    """The smallest App Registry that satisfies both subjects."""
    return {
        "apiVersion": "fluxcd.controlplane.io/v1",
        "kind": "ResourceSet",
        "metadata": {"name": "app-registry", "namespace": "flux-system"},
        "spec": {
            "inputs": [{"name": "spine", "path": "apps/spine"}],
            "steps": [
                {"name": "namespace", "resourcesTemplate": NS_TEMPLATE},
                {
                    "name": "app",
                    "resources": [
                        {
                            "apiVersion": "kustomize.toolkit.fluxcd.io/v1",
                            "kind": "Kustomization",
                            "metadata": {
                                "name": "<< inputs.name >>",
                                "namespace": "flux-system",
                                "annotations": {
                                    "kustomize.toolkit.fluxcd.io/prune": "disabled",
                                    "fluxcd.controlplane.io/prune": "disabled",
                                },
                            },
                            "spec": {
                                "path": "./<< inputs.path >>",
                                "patches": [
                                    {"target": {"kind": "HTTPRoute"}, "patch": EDGE_PATCH}
                                ],
                            },
                        }
                    ],
                },
            ],
        },
    }


def doc_with(mutation) -> dict:
    doc = copy.deepcopy(green_doc())
    mutation(doc)
    return doc


def step(doc: dict, name: str) -> dict:
    return next(s for s in doc["spec"]["steps"] if isinstance(s, dict) and s.get("name") == name)


def kustomization(doc: dict) -> dict:
    return step(doc, "app")["resources"][0]


class ReadTest(unittest.TestCase):
    def test_a_green_template_projects_its_slots(self):
        tmpl = registrytemplate.read(green_doc())
        self.assertEqual(tmpl.path, registrytemplate.REGISTRY)
        self.assertEqual(tmpl.step_names, ["namespace", "app"])
        self.assertEqual(len(tmpl.http_route_patches), 1)
        self.assertTrue(tmpl.patch_chain_readable)
        self.assertEqual(tmpl.patch_chain_problems, ())
        self.assertIsNone(tmpl.steps_problem)

    def test_the_path_is_an_argument(self):
        """Every sentence quotes the path the caller read, not a hardcoded one."""
        doc = doc_with(
            lambda d: step(d, "namespace").update(
                {"resourcesTemplate": NS_TEMPLATE.replace(f"{KUSTOMIZE}: disabled\n", "")}
            )
        )
        tmpl = registrytemplate.read(doc, path="clusters/x/registry.yaml")
        self.assertEqual(tmpl.path, "clusters/x/registry.yaml")
        (msg,) = registrytemplate.namespace_problems(tmpl)
        self.assertTrue(msg.startswith("clusters/x/registry.yaml: "), msg)

    def test_an_unreadable_spec_is_noones_finding_here(self):
        """1b owns `spec`'s shape; the template subjects decline rather than guess.

        An ABSENT `spec` is not that case — it reads as empty, so the step list is empty and
        the "spec.steps is missing" sentence fires, which is what check 11 reported before
        this became a model.
        """
        tmpl = registrytemplate.read({"spec": 7})
        self.assertEqual(registrytemplate.namespace_problems(tmpl), ())
        self.assertEqual(registrytemplate.edge_problems(tmpl), ())


class NamespaceProblemsTest(unittest.TestCase):
    def test_a_green_template_is_green(self):
        self.assertEqual(registrytemplate.namespace_problems(registrytemplate.read(green_doc())), ())

    def test_steps_in_another_shape_are_named_once_and_decline_the_rest(self):
        msgs = registrytemplate.namespace_problems(
            registrytemplate.read(doc_with(lambda d: d["spec"].update({"steps": 7})))
        )
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("`spec.steps` is int, not a list", msgs[0])

    def test_an_absent_step_list_keeps_its_old_sentence(self):
        (msg,) = registrytemplate.namespace_problems(
            registrytemplate.read(doc_with(lambda d: d["spec"].pop("steps")))
        )
        self.assertIn("spec.steps is missing", msg)

    def test_a_missing_step_is_named_with_what_was_found(self):
        msgs = registrytemplate.namespace_problems(
            registrytemplate.read(
                doc_with(lambda d: d["spec"].update({"steps": [s for s in d["spec"]["steps"] if s["name"] != "app"]}))
            )
        )
        self.assertIn("no 'app' step (found ['namespace'])", msgs[0])

    def test_the_namespace_step_must_use_a_resources_template(self):
        (msg,) = registrytemplate.namespace_problems(
            registrytemplate.read(doc_with(lambda d: step(d, "namespace").pop("resourcesTemplate")))
        )
        self.assertIn("must use resourcesTemplate", msg)

    def test_both_marker_lines_are_required_literals(self):
        for key in (KUSTOMIZE, OPERATOR):
            with self.subTest(key=key):
                (msg,) = registrytemplate.namespace_problems(
                    registrytemplate.read(
                        doc_with(
                            lambda d: step(d, "namespace").update(
                                {"resourcesTemplate": NS_TEMPLATE.replace(f"{key}: disabled\n", "")}
                            )
                        )
                    )
                )
                self.assertIn(f"lacks the literal `{key}: disabled` line", msg)

    def test_both_annotations_are_required_on_the_rendered_kustomization(self):
        for key in (KUSTOMIZE, OPERATOR):
            with self.subTest(key=key):
                (msg,) = registrytemplate.namespace_problems(
                    registrytemplate.read(
                        doc_with(lambda d: kustomization(d)["metadata"]["annotations"].pop(key))
                    )
                )
                self.assertIn(f"lacks annotation {key}: disabled", msg)

    def test_an_unreadable_annotations_map_is_named(self):
        (msg,) = registrytemplate.namespace_problems(
            registrytemplate.read(doc_with(lambda d: kustomization(d)["metadata"].update({"annotations": 7})))
        )
        self.assertIn("`resources[].metadata.annotations` is int, not a mapping", msg)

    def test_no_rendered_kustomization_is_its_own_sentence(self):
        (msg,) = registrytemplate.namespace_problems(
            registrytemplate.read(doc_with(lambda d: step(d, "app").update({"resources": 7})))
        )
        self.assertIn("renders no Kustomization", msg)


class EdgeProblemsTest(unittest.TestCase):
    def test_a_green_template_is_green(self):
        self.assertEqual(registrytemplate.edge_problems(registrytemplate.read(green_doc())), ())

    def test_no_http_route_patch_is_named(self):
        (msg,) = registrytemplate.edge_problems(
            registrytemplate.read(
                doc_with(
                    lambda d: kustomization(d)["spec"].update(
                        {"patches": [{"target": {"kind": "Service"}, "patch": "a: 1"}]}
                    )
                )
            )
        )
        self.assertIn("has no HTTPRoute patch", msg)

    def test_an_unreadable_patch_chain_is_named_and_the_missing_patch_declined(self):
        msgs = registrytemplate.edge_problems(
            registrytemplate.read(doc_with(lambda d: kustomization(d)["spec"].update({"patches": 7})))
        )
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("`the app step's patches` is int, not a list", msgs[0])
        self.assertNotIn("has no HTTPRoute patch", msgs[0])

    def test_a_patch_entry_that_is_not_a_mapping_is_named_by_index(self):
        (msg,) = registrytemplate.edge_problems(
            registrytemplate.read(doc_with(lambda d: kustomization(d)["spec"].update({"patches": [7]})))
        )
        self.assertIn("`the app step's patches[0]` is int, not a mapping", msg)

    def test_a_patch_target_that_is_not_a_mapping_is_named(self):
        (msg,) = registrytemplate.edge_problems(
            registrytemplate.read(
                doc_with(lambda d: kustomization(d)["spec"].update({"patches": [{"target": 7}]}))
            )
        )
        self.assertIn("`the app step's patches[].target` is int, not a mapping", msg)

    def test_the_patch_body_must_be_a_string_that_parses(self):
        for body, needle in (
            ({"apiVersion": "x"}, "the HTTPRoute patch body is not a string"),
            ("spec: [", "the HTTPRoute patch body does not parse"),
        ):
            with self.subTest(needle=needle):
                (msg,) = registrytemplate.edge_problems(
                    registrytemplate.read(
                        doc_with(
                            lambda d: kustomization(d)["spec"].update(
                                {"patches": [{"target": {"kind": "HTTPRoute"}, "patch": body}]}
                            )
                        )
                    )
                )
                self.assertIn(needle, msg)

    def test_an_empty_or_non_mapping_body_is_a_shape_problem(self):
        for body, needle in (
            ("", "`the HTTPRoute patch body` is NoneType, not a mapping"),
            ("- a\n- b\n", "`the HTTPRoute patch body` is list, not a mapping"),
            ("spec: 7\n", "`the HTTPRoute patch body's spec` is int, not a mapping"),
        ):
            with self.subTest(needle=needle):
                (msg,) = registrytemplate.edge_problems(
                    registrytemplate.read(
                        doc_with(
                            lambda d: kustomization(d)["spec"].update(
                                {"patches": [{"target": {"kind": "HTTPRoute"}, "patch": body}]}
                            )
                        )
                    )
                )
                self.assertIn(needle, msg)

    def test_the_edge_identity_is_asserted_not_inferred(self):
        wrong = EDGE_PATCH.replace("sectionName: websecure", "sectionName: web")
        (msg,) = registrytemplate.edge_problems(
            registrytemplate.read(
                doc_with(
                    lambda d: kustomization(d)["spec"].update(
                        {"patches": [{"target": {"kind": "HTTPRoute"}, "patch": wrong}]}
                    )
                )
            )
        )
        self.assertIn("the HTTPRoute patch parentRefs is", msg)
        self.assertIn(repr(registrytemplate.EDGE_PARENT_REFS), msg)
        self.assertIn("CONTEXT.md 'Edge ParentRef'", msg)


if __name__ == "__main__":
    unittest.main()
