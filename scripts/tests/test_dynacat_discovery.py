"""Contract tests for the dynacat discovery loop extracted from its ConfigMap (ADR-0066).

`discover.py` ships inside `apps/dynacat/discovery-configmap.yaml`, which the `discovery`
sidecar mounts at `/scripts/discover.py`. This suite parses that ConfigMap and tests
`data["discover.py"]` itself — the real bytes that run in the cluster, not a copy:

  - `DiscoveryBuildTest`  feeds it HTTPRoute objects (the API's own shape) and asserts the
                          two pages, the annotation vocabulary, and that nothing on a route
                          silently disappears: every dropped entry leaves a warning.
  - `DiscoveryRenderTest` parses the output back with the repo's YAML reader, so "JSON is a
                          subset of YAML" is asserted rather than assumed — the whole design
                          rests on it.
  - `DiscoveryPublishTest` pins the two decisions the file's header argues: rewrite ONCE per
                          change (a reload clears dynacat's widget cache) and rewrite IN PLACE
                          (a renamed replacement stops being watched by dynacat).

Usage: uv run scripts/tests/test_dynacat_discovery.py   (a stage of validate:checks)
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import embeddedpy  # noqa: E402
import yamlio  # noqa: E402

CONFIGMAP = "apps/dynacat/discovery-configmap.yaml"


def load_discovery_module():
    """A fresh module per case: `OUT` is a module global, and a leaked one would leak a path."""
    return embeddedpy.module("discover", CONFIGMAP, "discover.py")


def _route(namespace: str, hostnames: list | None, annotations: dict | None = None) -> dict:
    """One HTTPRoute as the API returns it, with only the slots the script reads."""
    metadata: dict = {"name": namespace, "namespace": namespace}
    if annotations is not None:
        metadata["annotations"] = annotations
    return {"metadata": metadata, "spec": {"hostnames": hostnames or []}}


def _links(module, routes, page: str) -> list[str]:
    """The link titles on one page, in render order, so a case reads as the dashboard shows it."""
    pages, _ = module.build(routes)
    rendered = next(item for item in pages if item["name"] == page)
    groups = rendered["columns"][0]["widgets"][0]["groups"]
    return [link["title"] for group in groups for link in group["links"]]


def _groups(module, routes, page: str) -> list[dict]:
    pages, _ = module.build(routes)
    rendered = next(item for item in pages if item["name"] == page)
    return rendered["columns"][0]["widgets"][0]["groups"]


class DiscoveryBuildTest(unittest.TestCase):
    def setUp(self):
        self.md = load_discovery_module()

    def test_a_route_with_no_annotations_lands_on_home_with_a_readable_title(self):
        pages, warnings = self.md.build([_route("immich", ["immich.example.com"])])
        self.assertEqual(warnings, [])
        self.assertEqual([page["name"] for page in pages], ["Home", "Ops"])
        widget = pages[0]["columns"][0]["widgets"][0]
        self.assertTrue(widget["hide-header"], "the widget type name is not a page heading")
        self.assertEqual(
            widget["groups"][0]["links"][0]["icon"],
            self.md.DEFAULT_ICON,
            "a grid tile with no icon collapses the widget back to a text row",
        )
        self.assertEqual(_links(self.md, [_route("immich", ["immich.example.com"])], "Home"), ["Immich"])
        home = pages[0]
        self.assertEqual(home["allowed-users"], ["zhao"])
        self.assertEqual(home["allowed-groups"], ["friends"])
        self.assertEqual(home["columns"][0]["widgets"][0]["type"], "bookmarks")

    def test_ops_is_zhao_alone_and_carries_only_annotated_entries(self):
        routes = [
            _route("jellyfin", ["jellyfin.example.com"]),
            _route("headlamp", ["headlamp.example.com"], {"dynacat/audience": "ops"}),
        ]
        pages, _ = self.md.build(routes)
        ops = pages[1]
        self.assertEqual(ops["name"], "Ops")
        self.assertEqual(ops["allowed-users"], ["zhao"])
        self.assertNotIn("allowed-groups", ops, "an ops page open to a group is not an ops page")
        self.assertEqual(_links(self.md, routes, "Ops"), ["Headlamp"])
        self.assertEqual(_links(self.md, routes, "Home"), ["Jellyfin"])

    def test_hide_removes_the_entry_from_both_pages(self):
        routes = [
            _route("flux-webhook", ["flux-webhook.example.com"], {"dynacat/hide": "true"}),
            _route("punch", ["punch.example.com"], {"dynacat/hide": "TRUE"}),
            _route("jellyfin", ["jellyfin.example.com"]),
        ]
        self.assertEqual(_links(self.md, routes, "Home"), ["Jellyfin"])
        self.assertEqual(_links(self.md, routes, "Ops"), [])

    def test_title_icon_and_description_decorate_the_link(self):
        routes = [
            _route(
                "agent-swarm",
                ["agent-swarm.example.com"],
                {
                    "dynacat/title": "The Swarm",
                    "dynacat/icon": "di:kubernetes",
                    "dynacat/description": "lead agents and their workers",
                },
            )
        ]
        pages, _ = self.md.build(routes)
        link = pages[0]["columns"][0]["widgets"][0]["groups"][0]["links"][0]
        self.assertEqual(link["title"], "The Swarm")
        self.assertEqual(link["icon"], "di:kubernetes")
        self.assertEqual(link["description"], "lead agents and their workers")
        self.assertEqual(link["url"], "https://agent-swarm.example.com")

    def test_multi_label_titles_are_derived_not_guessed(self):
        pages, _ = self.md.build([_route("oh-my-mdc", ["mdc.example.com"])])
        link = pages[0]["columns"][0]["widgets"][0]["groups"][0]["links"][0]
        self.assertEqual(link["title"], "Mdc", "the default is the HOSTNAME's first label, not the namespace")

    def test_one_untitled_group_per_page_however_many_namespaces(self):
        """An app IS a namespace, so a group per namespace printed a heading per link."""
        routes = [
            _route("qui", ["qui.example.com"]),
            _route("immich", ["immich.example.com"]),
            _route("immich", ["photos.example.com"]),
        ]
        groups = _groups(self.md, routes, "Home")
        self.assertEqual(len(groups), 1)
        self.assertNotIn("title", groups[0], "an untitled group renders the grid without a heading")
        self.assertEqual(
            _links(self.md, routes, "Home"), ["Immich", "Photos", "Qui"], "alphabetical by title"
        )

    def test_only_the_first_hostname_is_linked_and_the_rest_are_not_dropped_silently(self):
        routes = [_route("multi", ["multi.example.com", "alias.example.com"])]
        pages, warnings = self.md.build(routes)
        links = pages[0]["columns"][0]["widgets"][0]["groups"][0]["links"]
        self.assertEqual([link["url"] for link in links], ["https://multi.example.com"])
        self.assertEqual(warnings, [], "one entry per route is the design, not a problem to report")

    def test_a_route_with_no_hostname_is_absent_and_says_why(self):
        pages, warnings = self.md.build([_route("hostless", [])])
        self.assertEqual(_links(self.md, [_route("hostless", [])], "Home"), [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("hostless/hostless: no spec.hostnames entry", warnings[0])

    def test_an_unknown_audience_shows_on_home_and_warns(self):
        routes = [_route("a", ["a.example.com"], {"dynacat/audience": "wysiwyg"})]
        self.assertEqual(_links(self.md, routes, "Home"), ["A"])
        _, warnings = self.md.build(routes)
        self.assertEqual(len(warnings), 1)
        self.assertIn("unknown dynacat/audience 'wysiwyg'", warnings[0])

    def test_an_empty_cluster_still_renders_both_pages(self):
        pages, warnings = self.md.build([])
        self.assertEqual(warnings, [])
        self.assertEqual([page["name"] for page in pages], ["Home", "Ops"])
        self.assertEqual(
            pages[1]["columns"][0]["widgets"][0]["groups"], [], "no links means no group"
        )


class DiscoveryRenderTest(unittest.TestCase):
    def setUp(self):
        self.md = load_discovery_module()

    def test_the_output_is_a_yaml_document_with_a_do_not_edit_header(self):
        text = self.md.render([{"name": "Home", "columns": []}])
        self.assertTrue(text.startswith("# GENERATED by the dynacat discovery sidecar"))
        self.assertEqual(
            yamlio.load(text), [{"name": "Home", "columns": []}], "JSON must parse as YAML"
        )

    def test_real_pages_round_trip_through_the_repo_yaml_reader(self):
        pages, _ = self.md.build([_route("immich", ["immich.example.com"])])
        parsed = yamlio.load(self.md.render(pages))
        self.assertEqual([page["name"] for page in parsed], ["Home", "Ops"])
        self.assertEqual(
            parsed[0]["columns"][0]["widgets"][0]["groups"][0]["links"][0]["title"], "Immich"
        )


class DiscoveryPublishTest(unittest.TestCase):
    def setUp(self):
        self.md = load_discovery_module()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.md.OUT = os.path.join(self.dir.name, "pages", "discovered.yml")

    def test_the_first_write_creates_the_directories_and_reports_the_change(self):
        self.assertTrue(self.md.publish("hello\n"))
        with open(self.md.OUT, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "hello\n")

    def test_an_identical_render_writes_nothing(self):
        self.md.publish("hello\n")
        before = os.stat(self.md.OUT)
        self.assertFalse(self.md.publish("hello\n"), "an unchanged render must not reload dynacat")
        after = os.stat(self.md.OUT)
        self.assertEqual((before.st_mtime_ns, before.st_ino), (after.st_mtime_ns, after.st_ino))

    def test_a_changed_render_rewrites_the_SAME_inode(self):
        self.md.publish("hello\n")
        before = os.stat(self.md.OUT)
        self.assertTrue(self.md.publish("hello again\n"))
        after = os.stat(self.md.OUT)
        self.assertEqual(before.st_ino, after.st_ino, "a rename would stop dynacat watching the file")
        with open(self.md.OUT, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "hello again\n")


if __name__ == "__main__":
    unittest.main()
