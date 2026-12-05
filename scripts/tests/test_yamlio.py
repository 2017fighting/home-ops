#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Contract tests for `scripts/yamlio.py` — the one door every YAML read goes through.

The module's whole claim is PARITY: "exactly what `yaml.safe_load*` answers, 5-8x faster". A
claim like that rots in the one direction nobody tests — the fast parser is a different build
of the same grammar, so the interesting question is not "does it work" (every suite in the repo
would notice) but "does it answer the SAME thing", and the shapes where a libyaml binding is
most likely to differ are exactly the ones this repo carries: empty documents between `---`
lines, 300+ files including 42 ciphertext blobs, timestamps, duplicate keys.

So the parity case runs over EVERY tracked manifest (`reporead.tracked_yaml` — the same git
index the lint reads), not over a fixture corpus somebody imagined: a corpus proves what its
author thought of, and 307 real files proved more on the first run than four cases would have.
The rest of the suite pins the two halves the parity test cannot see:

  * an EMPTY document stays `None` — filtering it here would silently delete the lint's
    `[shape]` finding ("a manifest must be a YAML mapping"), which is the bug this module
    exists not to introduce (see yamlio's docstring, WHAT IT DOES NOT DO);
  * the no-libyaml FALLBACK is `SafeLoader` — an interpreter whose PyYAML wheel lacks libyaml
    must be slower and identical, never different, and `with_libyaml()` must say so instead of
    letting a 5x regression happen invisibly;
  * text and a file handle read the same documents, because callers pass both.

WHAT "SAME" MEANS, and what it deliberately does not: the DOCUMENTS, and the CLASS of a parse
error. NOT the message — the two builds word the same scanner error differently ("mapping
values are not allowed here" against "...in this context", measured 2026-12-05), so a suite
that compared text would pin CPython's argparse of libyaml rather than this repo's behaviour.
A `CannotRun` line can therefore word a broken manifest's reason differently on a machine
without libyaml; the exit code, the file it names and the class do not move.

`scripts/checks/loader.py` (check 22) exempts this file BY PATH: it is the one place that must
write `yaml.safe_load*` down, and comparing `yamlio` with `yamlio` would assert nothing.

Usage: uv run --script scripts/tests/test_yamlio.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
import unittest.mock

import yaml

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
REPO = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import reporead  # noqa: E402
import yamlio  # noqa: E402

# The shapes a libyaml binding is most likely to answer differently. Kept small on purpose:
# the real tree below is the corpus that matters, and this one names WHAT it is looking for so
# a failure says which shape broke rather than "one of 307 files disagrees".
SHAPES = {
    "empty documents": "---\n---\n",
    "empty then mapping": "---\n---\nkind: Namespace\n",
    "mapping then empty": "kind: Namespace\n---\n",
    "timestamp": "when: 2026-12-05T14:08:43Z\n",
    "duplicate key": "a: 1\na: 2\n",
    "block scalar": "body: |\n  line one\n  line two\n",
    "non-ascii": "message: 検証は緑、ゲートは速い\n",
    "anchors": "base: &b {a: 1}\nuse: *b\n",
    "explicit null": "value: ~\n",
    "a scanner error": "a: b: c\n",
    "unclosed flow sequence": "a: [unclosed\n",
    "a tab where an indent belongs": "\t- x\n",
}


def outcome(read, text: str) -> tuple[str, object]:
    """What a reader answers as a comparable value: its documents, or the error CLASS.

    Families of difference this ignores on purpose, stated in the module docstring: the error's
    WORDING (the two builds disagree) and its line/column detail.
    """
    try:
        return ("documents", list(read(text)))
    except yaml.YAMLError as err:
        return ("error", type(err).__name__)


class ParityTest(unittest.TestCase):
    """The claim in the module docstring, judged over the repository itself."""

    def test_every_tracked_manifest_parses_to_the_same_documents(self) -> None:
        """307 real files, both parsers, compared on the documents themselves."""
        rels = reporead.tracked_yaml(REPO)
        self.assertGreater(len(rels), 100, "the tree stopped looking like the corpus this claims")
        differed: list[str] = []
        for rel in rels:
            text = (REPO / rel).read_text(encoding="utf-8")
            if outcome(yaml.safe_load_all, text) != outcome(yamlio.load_all, text):
                differed.append(rel)
        self.assertEqual(differed, [], "libyaml and PyYAML disagreed — do NOT ship the fast loader")

    def test_the_shapes_most_likely_to_differ_also_agree(self) -> None:
        """A named case per shape, so a regression says WHICH shape moved."""
        for name, text in SHAPES.items():
            with self.subTest(shape=name):
                self.assertEqual(outcome(yaml.safe_load_all, text), outcome(yamlio.load_all, text))

    def test_empty_documents_are_not_filtered(self) -> None:
        """`None` is a DOCUMENT, not nothing: `lintrepo` turns a `None` FIRST doc into a finding."""
        self.assertEqual(list(yamlio.load_all("---\n---\n")), [None, None])
        self.assertEqual(list(yamlio.load_all("")), [])

    def test_a_stream_and_text_read_the_same_documents(self) -> None:
        """Callers pass both (`audit_common` a handle, `lintrepo` a string)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "one.yaml"
            path.write_text(SHAPES["block scalar"], encoding="utf-8")
            with path.open(encoding="utf-8") as handle:
                self.assertEqual(list(yamlio.load_all(handle)), list(yamlio.load_all(SHAPES["block scalar"])))

    def test_a_parse_error_is_the_yaml_error_the_callers_catch(self) -> None:
        """`lintrepo` wraps it in `CannotRun`, `audit_common` in `AuditError` — same class.

        `load_all` is LAZY, like `safe_load_all`: the error is raised while iterating, which is
        why the `list(...)` is load-bearing rather than decoration.
        """
        with self.assertRaises(yaml.YAMLError):
            yamlio.load(SHAPES["a scanner error"])
        with self.assertRaises(yaml.YAMLError):
            list(yamlio.load_all(SHAPES["a scanner error"]))


class LoaderTest(unittest.TestCase):
    """Which loader is live, and what happens on an interpreter without libyaml."""

    def test_with_libyaml_agrees_with_the_loader_it_returned(self) -> None:
        """The two must never disagree: `with_libyaml()` is how a slow path becomes visible."""
        if yaml.__with_libyaml__:
            self.assertIs(yamlio.loader(), yaml.CSafeLoader)
            self.assertTrue(yamlio.with_libyaml())
        else:
            self.assertIs(yamlio.loader(), yaml.SafeLoader)
            self.assertFalse(yamlio.with_libyaml())

    def test_the_fallback_is_safe_loader_when_libyaml_is_absent(self) -> None:
        """The shape an interpreter without libyaml presents: no `CSafeLoader` attribute at all.

        Patched to `None` rather than deleted: `getattr(..., None) or SafeLoader` is the same
        branch, and `mock` can express it without reaching into the module's `__dict__`.
        """
        with unittest.mock.patch.object(yaml, "CSafeLoader", None):
            self.assertIs(yamlio.loader(), yaml.SafeLoader)
            self.assertEqual(list(yamlio.load_all("k: v\n")), [{"k": "v"}], "the fallback must still read")

    def test_every_name_the_check_forbids_is_here(self) -> None:
        """One door means one list of the readers it replaces — `checks/loader.py` derives from it."""
        self.assertEqual(set(yamlio.READERS), {"load", "load_all", "safe_load", "safe_load_all"})


if __name__ == "__main__":
    unittest.main()
