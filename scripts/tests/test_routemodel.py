"""The Route Model's contract (`scripts/routemodel.py`): pure inputs in, diagnostics out.

TWO SEAMS — `routemodel.read(rel, doc) -> RouteDoc`, the one walk of an HTTPRoute document,
and `routemodel.diagnose(docs, app_releases)`, which emits the problems that read collected
and derives the backend service/port from each HelmRelease. Both are exercised without
`FixtureTree` or `Snapshot`: a case states a document and asserts the projection or the
diagnostic, never a repository.

Usage: uv run scripts/tests/test_routemodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import routemodel  # noqa: E402


def _route(name: str = "spine", *, svc: str = "spine", port: int | None = 8080) -> dict:
    ref: dict = {"name": svc}
    if port is not None:
        ref["port"] = port
    return {
        "kind": "HTTPRoute",
        "spec": {
            "hostnames": [f"{name}.example.com"],
            "rules": [{"backendRefs": [ref]}],
        },
    }


def _hr(release: str = "spine", services: dict | None = None, global_vals: dict | None = None) -> dict:
    values: dict = {
        "service": services
        if services is not None
        else {"main": {"ports": {"http": {"port": 8080}}}},
    }
    if global_vals is not None:
        values["global"] = global_vals
    return {"kind": "HelmRelease", "spec": {"releaseName": release, "values": values}}


def _read(rel: str, doc: object, *, owner: str = "") -> routemodel.RouteDoc:
    """One route document through the reader the adapter uses — the model's input type."""
    return routemodel.read(rel, doc, owner=owner)


class RouteReadTest(unittest.TestCase):
    """`read` is the ONE walk: the projection and the problems come back together.

    Before #476 the projection lived in `checks._common.read_routes` (silent) and the shape
    problems in `diagnose` (reported), two readers of the same three levels. A case here
    states what the single walk keeps, so a consumer that needs a new slot adds it to the
    projection rather than re-deriving it from the raw document.
    """

    def test_a_readable_document_keeps_its_slots_and_reports_nothing(self):
        doc = _read(
            "apps/spine/httproute.yaml",
            _route("spine", svc="spine", port=8080),
            owner="spine",
        )
        self.assertEqual(doc.problems, ())
        self.assertEqual(doc.owner, "spine")
        self.assertEqual(doc.valid_hostnames, ["spine.example.com"])
        self.assertEqual(doc.rule_mappings, [(0, doc.rules[0])])
        self.assertEqual(doc.readable_rules, (doc.rules[0],))
        self.assertIsNone(doc.parent_refs)

    def test_a_readable_spec_that_is_not_a_mapping_declines_every_slot(self):
        doc = _read("apps/broken/httproute.yaml", {"spec": 7})
        self.assertEqual(doc.spec, None)
        self.assertEqual(doc.hostnames, None)
        self.assertEqual(doc.readable_rules, ())
        self.assertEqual(len(doc.problems), 1)
        self.assertIn("`spec` is int, not a mapping", doc.problems[0])

    def test_an_absent_spec_reads_as_empty_rather_than_a_finding(self):
        """Absent is a fact about the file (`yamlshape`'s rule), so no problem is raised."""
        doc = _read("apps/bare/httproute.yaml", {})
        self.assertEqual(doc.problems, ())
        self.assertEqual(doc.hostnames, [])
        self.assertEqual(doc.rules, [])
        self.assertEqual(doc.valid_hostnames, [])

    def test_a_rule_whose_backend_refs_are_unreadable_keeps_its_mapping_but_not_its_edges(self):
        """`rule_mappings` is the wider set: `retired_route_filters` walks `filters`, not refs."""
        doc = _read(
            "apps/spine/httproute.yaml",
            {"spec": {"rules": [{"filters": [], "backendRefs": 7}]}},
        )
        self.assertEqual(len(doc.problems), 1)
        self.assertIn("`spec.rules[0].backendRefs` is int, not a list", doc.problems[0])
        self.assertEqual(len(doc.rule_mappings), 1)
        self.assertEqual(doc.readable_rules, ())

    def test_the_problems_read_in_report_order(self):
        doc = _read(
            "apps/a/httproute.yaml",
            {"spec": {"hostnames": [7], "rules": [7, {"backendRefs": 7}]}},
        )
        self.assertEqual(
            [p.split(": ", 1)[1].split(" — ")[0] for p in doc.problems],
            [
                "`spec.hostnames[0]` is int, not a hostname",
                "`spec.rules[0]` is int, not a mapping",
                "`spec.rules[1].backendRefs` is int, not a list",
            ],
        )


class RouteModelTest(unittest.TestCase):
    def test_green_single_and_multi_service_releases(self):
        routes = [
            _read("apps/spine/httproute.yaml", _route("spine", svc="spine", port=8080)),
            _read("apps/multi/httproute.yaml", _route("multi", svc="multi-web", port=3000)),
        ]
        apps = {
            "spine": [("helmrelease.yaml", _hr("spine"))],
            "multi": [
                (
                    "helmrelease.yaml",
                    _hr(
                        "multi",
                        services={
                            "web": {"ports": {"http": {"port": 3000}}},
                            "metrics": {"ports": {"http": {"port": 9090}}},
                        },
                    ),
                )
            ],
        }
        self.assertEqual(routemodel.diagnose(routes, apps), ())

    def test_route_document_shape_errors(self):
        msgs = routemodel.diagnose(
            [
                _read("infrastructure/fw/httproute.yaml", {"spec": 7}),
                _read("apps/a/httproute.yaml", {"spec": {"hostnames": [7], "rules": 7}}),
                _read(
                    "apps/b/httproute.yaml",
                    {"spec": {"hostnames": ["b.example.com"], "rules": [7, {"backendRefs": 7}]}},
                ),
            ],
            {},
        )
        joined = "\n".join(msgs)
        self.assertIn("infrastructure/fw/httproute.yaml: `spec` is int, not a mapping", joined)
        self.assertIn("apps/a/httproute.yaml: `spec.hostnames[0]` is int, not a hostname", joined)
        self.assertIn("apps/a/httproute.yaml: `spec.rules` is int, not a list", joined)
        self.assertIn("apps/b/httproute.yaml: `spec.rules[0]` is int, not a mapping", joined)
        self.assertIn("apps/b/httproute.yaml: `spec.rules[1].backendRefs` is int, not a list", joined)

    def test_backend_service_and_port_mismatches(self):
        msgs = routemodel.diagnose(
            [
                _read("apps/a/httproute.yaml", _route("a", svc="a-web", port=8080)),
                _read("apps/b/httproute.yaml", _route("b", svc="b", port=9090)),
                _read("apps/c/httproute.yaml", _route("c", svc="c", port=None)),
            ],
            {
                "a": [("helmrelease.yaml", _hr("a"))],
                "b": [("helmrelease.yaml", _hr("b"))],
                "c": [("helmrelease.yaml", _hr("c"))],
            },
        )
        self.assertEqual(len(msgs), 3, msgs)
        self.assertIn("backendRef names service 'a-web'", msgs[0])
        self.assertIn("uses port 9090", msgs[1])
        self.assertIn("has no port", msgs[2])

    def test_helmrelease_naming_escapes_and_shape_errors(self):
        msgs = routemodel.diagnose(
            [
                _read("apps/a/httproute.yaml", _route("a")),
                _read("apps/b/httproute.yaml", _route("b")),
                _read("apps/c/httproute.yaml", _route("c")),
                _read("apps/d/httproute.yaml", _route("d")),
            ],
            {
                "a": [],
                "b": [("helmrelease.yaml", {"spec": {"releaseName": "b", "values": {"service": 7}}})],
                "c": [("helmrelease.yaml", _hr("c", global_vals={"alwaysAppendIdentifierToResourceName": True}))],
                "d": [("helmrelease.yaml", _hr("d", services={"main": {"forceRename": "x"}}))],
            },
        )
        joined = "\n".join(msgs)
        self.assertIn("no *helmrelease.yaml to derive its service from", joined)
        self.assertIn("`spec.values.service` is int, not a mapping", joined)
        self.assertIn("alwaysAppendIdentifierToResourceName is set", joined)
        self.assertIn("service.main.forceRename is set", joined)


class DynacatAnnotationTest(unittest.TestCase):
    """ADR-0066's vocabulary: the annotations a route uses to enter the dashboard.

    The generator that reads them is a sidecar in another language, so this model is the only
    place a typo can be caught before it renders as "the dashboard did not change" — which is
    also why every case below asserts the sentence and not just the count.
    """

    def _annotated(self, annotations: object, *, hostnames: list | None = None) -> dict:
        doc: dict = {
            "metadata": {"name": "a", "annotations": annotations},
            "spec": {"hostnames": ["a.example.com"] if hostnames is None else hostnames},
        }
        return doc

    def _messages(self, annotations: object, *, hostnames: list | None = None) -> list[str]:
        return list(
            routemodel.diagnose(
                [_read("apps/a/httproute.yaml", self._annotated(annotations, hostnames=hostnames))],
                {},
            )
        )

    def test_the_projection_keeps_the_annotations_and_a_valid_set_reports_nothing(self):
        doc = _read(
            "apps/a/httproute.yaml",
            self._annotated(
                {
                    "dynacat/audience": "ops",
                    "dynacat/hide": "false",
                    "dynacat/title": "Agent Swarm",
                    "dynacat/icon": "di:kubernetes",
                    "dynacat/description": "the swarm's console",
                    "example.com/foreign": "ignored by this vocabulary",
                }
            ),
        )
        self.assertEqual(doc.problems, ())
        self.assertEqual(doc.annotations["dynacat/audience"], "ops")
        self.assertIn("example.com/foreign", doc.annotations)
        self.assertEqual(routemodel.diagnose([doc], {}), ())

    def test_a_route_with_no_annotations_projects_an_empty_mapping(self):
        doc = _read("apps/a/httproute.yaml", _route("a"))
        self.assertEqual(doc.annotations, {})

    def test_an_unknown_dynacat_key_is_named_with_the_vocabulary(self):
        msgs = self._messages({"dynacat/audiance": "ops"})
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("unknown annotation 'dynacat/audiance'", msgs[0])
        self.assertIn("dynacat/audience, dynacat/hide", msgs[0])

    def test_an_audience_outside_the_vocabulary_is_a_finding_not_a_fallback(self):
        msgs = self._messages({"dynacat/audience": "private"})
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("'private' is not an audience", msgs[0])
        self.assertIn("shown to friends", msgs[0])

    def test_hide_must_be_the_string_true_or_false(self):
        msgs = self._messages({"dynacat/hide": "yes"})
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("does nothing", msgs[0])

    def test_a_placing_annotation_on_a_hostnameless_route_names_itself(self):
        msgs = self._messages({"dynacat/audience": "ops"}, hostnames=[])
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("'dynacat/audience' names no hostname to place", msgs[0])

    def test_an_unreadable_annotations_map_is_a_shape_problem(self):
        doc = _read("apps/a/httproute.yaml", self._annotated(7))
        self.assertEqual(len(doc.problems), 1, doc.problems)
        self.assertIn("annotations this route carries cannot be read", doc.problems[0])
        self.assertEqual(doc.annotations, {})

    def test_a_non_string_annotation_is_dropped_and_reported(self):
        doc = _read("apps/a/httproute.yaml", self._annotated({"dynacat/hide": True}))
        self.assertEqual(len(doc.problems), 1, doc.problems)
        self.assertIn("not a string key/value pair", doc.problems[0])
        self.assertEqual(doc.annotations, {})


if __name__ == "__main__":
    unittest.main()
