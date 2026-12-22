"""The repository read's contract: which manifests, whose documents, and what a broken one means.

`manifests.py` is the half of a check that reads the TREE — git's index, then the YAML in it. It is
not a Source (`sources.py`): the environment failing is a `CouldNotLook` raised at the read, while a
manifest this cannot parse is the LINT's finding and is skipped here on purpose, so an audit does
not report the same file twice and hide the cluster question it was asked. An empty derivation is
therefore possible, and every member that derives asserts it non-empty (`refuse_blank_derivation`).

The cases below pin both directions of that decision, plus the one thing the split bought: the
parser is imported at the point of use, so a member that only reads a cluster never loads it.
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import manifests  # noqa: E402
import outcome  # noqa: E402
from harness import init_git_repo  # noqa: E402

MANIFEST = """\
apiVersion: v1
kind: Namespace
metadata:
  name: declared-here
---
# a document that is only a comment parses to None and must not survive
---
apiVersion: v1
kind: PersistentVolume
metadata:
  name: pv-here
"""


class LoadOneFile(unittest.TestCase):
    def setUp(self):
        import tempfile

        holder = tempfile.TemporaryDirectory(prefix="manifests-")
        self.addCleanup(holder.cleanup)
        self.tmp = pathlib.Path(holder.name)

    def write(self, body: str, name: str = "doc.yaml") -> str:
        path = self.tmp / name
        path.write_text(body, encoding="utf-8")
        return str(path)

    def test_empty_documents_are_dropped(self):
        docs = manifests.load_yaml_docs(self.write(MANIFEST))

        self.assertEqual([d["kind"] for d in docs], ["Namespace", "PersistentVolume"])

    def test_a_broken_file_is_a_could_not_look_by_default(self):
        with self.assertRaises(outcome.CouldNotLook):
            manifests.load_yaml_docs(self.write("kind: [unclosed\n"))

    def test_a_broken_file_is_skipped_when_the_caller_says_so(self):
        """The audit's rule: an unparseable manifest is the lint's finding, not an audit refusal."""
        self.assertEqual(manifests.load_yaml_docs(self.write("kind: [unclosed\n"), skip_unreadable=True), [])

    def test_a_missing_file_is_the_same_answer_either_way(self):
        with self.assertRaises(outcome.CouldNotLook):
            manifests.load_yaml_docs(str(self.tmp / "absent.yaml"))
        self.assertEqual(manifests.load_yaml_docs(str(self.tmp / "absent.yaml"), skip_unreadable=True), [])


class TrackedYaml(unittest.TestCase):
    """The read that walks git's INDEX, in a temporary checkout."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        init_git_repo(self.root)

    def write(self, rel: str, body: str, *, stage: bool = True) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        if stage:
            os.system(f"cd {self.root} && git add {rel} >/dev/null 2>&1")

    def test_a_tracked_manifest_under_a_root_is_read_with_its_documents(self):
        self.write("apps/qui/helmrelease.yaml", MANIFEST)

        read = manifests.tracked_yaml_docs(str(self.root), ("apps",))

        self.assertEqual([rel for rel, _ in read], ["apps/qui/helmrelease.yaml"])
        self.assertEqual(len(read[0][1]), 2)

    def test_an_untracked_manifest_does_not_exist(self):
        """The index is the file set, so a file that was never staged cannot hide a live object."""
        self.write("apps/qui/helmrelease.yaml", MANIFEST, stage=False)

        self.assertEqual(manifests.tracked_yaml_docs(str(self.root), ("apps",)), [])

    def test_a_root_outside_the_named_roots_is_not_read(self):
        self.write("apps/qui/helmrelease.yaml", MANIFEST)
        self.write("infrastructure/x/manifest.yaml", MANIFEST)

        read = manifests.tracked_yaml_docs(str(self.root), ("apps",))

        self.assertEqual([rel for rel, _ in read], ["apps/qui/helmrelease.yaml"])

    def test_one_broken_manifest_does_not_stop_the_walk(self):
        """Skipping is the whole reason a tree can derive nothing: it is asserted, not trusted."""
        self.write("apps/a/broken.yaml", "kind: [unclosed\n")
        self.write("apps/b/fine.yaml", MANIFEST)

        read = manifests.tracked_yaml_docs(str(self.root), ("apps",))

        self.assertEqual({rel for rel, _ in read}, {"apps/a/broken.yaml", "apps/b/fine.yaml"})
        self.assertEqual(dict(read)["apps/a/broken.yaml"], [])

    def test_a_root_that_is_not_a_checkout_is_a_broken_run_not_a_walk(self):
        with tempfile.TemporaryDirectory() as plain:
            with self.assertRaises(outcome.CouldNotLook) as caught:
                manifests.tracked_yaml_docs(plain, ("apps",))

        self.assertIn("not a git checkout", str(caught.exception))


class TheParserIsLazy(unittest.TestCase):
    def test_a_missing_parser_is_a_could_not_look_that_names_the_row(self):
        """The message teaches how to run it, because the cause is an environment, not a bug."""
        with mock.patch.dict(sys.modules, {"yaml": None}), self.assertRaises(
            outcome.CouldNotLook
        ) as caught:
            manifests.yaml("pv-audit")

        self.assertIn("pyyaml is not available", str(caught.exception))
        self.assertIn("mise run pv-audit", str(caught.exception))

    def test_this_module_imports_the_parser_only_inside_its_functions(self):
        """The floor: importing the reader must not load PyYAML (a cluster-only member pays it)."""
        from harness import module_imports

        self.assertNotIn("yaml", module_imports(pathlib.Path(manifests.__file__), top_level_only=True))


if __name__ == "__main__":
    unittest.main()
