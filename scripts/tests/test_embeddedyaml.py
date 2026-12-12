"""Contract tests for the ConfigMap YAML parser (`scripts/embeddedyaml.py`, 2026-12-12).

WHAT THIS PINS: that a ConfigMap key named like a YAML file is parsed AS YAML on its own, and
that parseability is the whole contract. The outer document being valid and the formatter
reporting the file clean say nothing about the string inside it — that is the gap this gate
fills, and each case here is a shape that gap let through or would wrongly report.

  * a `*.yml`/`*.yaml` key on a `ConfigMap` is an embedded document; a `.yml` key on any other
    kind is not (a Secret's `stringData` is ciphertext here, and this gate refuses to claim it
    parsed something it could not read);
  * a key with another extension is not read, however much it looks like YAML —
    `infrastructure/dns`'s `Corefile` is a CoreDNS DSL, and a content guess would report that
    correct file broken. The KEY NAME is the discovery, never the value;
  * the 2026-12-12 breakage, verbatim: a list item two columns shallower than its siblings
    inside the embedded document. The outer file parses, `oxfmt --check` is clean, and this
    gate says so with the EMBEDDED document's own line and column;
  * a document whose top level is a LIST parses. dynacat's `discovered.yml` is a list of pages
    by its own format — a type assertion in this gate reported it broken on the gate's first
    run, which is exactly the consumer's judgement this module must not make;
  * a manifest nobody can parse is SKIPPED, not fatal: the outer file's validity is the lint's
    finding, and a traceback out of this stage would read as a gate bug;
  * discovery is the git INDEX, so an untracked ConfigMap contributes nothing (#330);
  * an empty discovery is exit 2, never a pass: a selector that stopped matching must not
    report the embedded YAML clean — but only on the whole-tree walk. An explicit file list is
    a scope, not a discovery ("none of THESE carries one" is an answer), so the pre-commit row
    stays green on a commit that touched an ordinary ConfigMap;
  * `--check -- <files>` reads exactly those paths (the pre-commit row's shape), and a path
    that is not a manifest or is ciphertext contributes nothing to it.

DELIBERATELY NOT HERE: whether the tree's embedded documents are clean (the `validate:ruff`
stage runs the real check over the real tree — a suite asserting that would be a second gate
that could pass while the first failed), and what any document SHOULD contain.

Usage: uv run scripts/tests/test_embeddedyaml.py   (a stage of validate:checks)
"""

import contextlib
import io
import pathlib
import sys
import tempfile
import textwrap
import unittest
import unittest.mock
from typing import Iterator

TESTS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parent
sys.path.insert(0, str(SCRIPTS))

import embeddedyaml  # noqa: E402
import yamlio  # noqa: E402
from harness import git, init_git_repo  # noqa: E402

POLICY = """\
access_control:
  default_policy: deny
  rules:
    - domain:
        - 'a.example.com'
        - 'b.example.com'
      policy: bypass
"""


def configmap(key: str, body: str) -> str:
    return (
        "---\n"
        "apiVersion: v1\n"
        "kind: ConfigMap\n"
        "metadata:\n"
        "  name: probe\n"
        "  namespace: probe\n"
        "data:\n"
        '  TZ: "Asia/Shanghai"\n'
        f"  {key}: |\n"
        f"{textwrap.indent(body, '    ')}"
    )


# The breakage as it happened: the formatter moved every line of one multi-line edit block but
# the first by two columns. Comments do not care about their column; the list ITEM under them
# does — shallower than its siblings, it starts a new sequence where the mapping expected a key.
BROKEN_POLICY = """\
access_control:
  default_policy: deny
  rules:
    - domain:
        - 'a.example.com'
        # `machine` — a comment whose continuation lines the formatter moved
      # by two columns
      - 'c.example.com'
        - 'd.example.com'
      policy: bypass
"""


class Discovery(unittest.TestCase):
    """A temporary checkout, so the walk is the index rather than this tree."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = init_git_repo(self.tmp.name)

    def write(self, rel: str, body: str, *, stage: bool = True) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        if stage:
            git(self.root, "add", rel)

    def test_a_yaml_named_key_on_a_configmap_is_an_embedded_document(self):
        self.write("apps/probe/configmap.yaml", configmap("configuration.yml", POLICY))
        found = embeddedyaml.discover(self.root)
        self.assertEqual([d.where for d in found], ["apps/probe/configmap.yaml:data.configuration.yml"])
        self.assertEqual(found[0].source, POLICY)
        self.assertEqual(embeddedyaml.problems(found[0]), ())

    def test_both_yaml_suffixes_count(self):
        self.write("apps/probe/a.yaml", configmap("values.yaml", "driver: {}\n"))
        self.write("apps/probe/b.yaml", configmap("agent.yml", "data_dir: /var/lib\n"))
        self.assertEqual(
            sorted(d.key for d in embeddedyaml.discover(self.root)), ["agent.yml", "values.yaml"]
        )

    def test_a_key_with_another_extension_is_not_read_however_much_it_looks_like_yaml(self):
        """`Corefile` is a CoreDNS DSL. The key name is the discovery, never the value."""
        self.write("apps/probe/configmap.yaml", configmap("Corefile", ".:53 {\n    errors\n}\n"))
        self.assertEqual(embeddedyaml.discover(self.root), ())

    def test_a_yaml_key_on_another_kind_is_not_read(self):
        self.write("apps/probe/secret.yaml", configmap("configuration.yml", POLICY).replace("kind: ConfigMap", "kind: Secret"))
        self.assertEqual(embeddedyaml.discover(self.root), ())

    def test_an_untracked_configmap_contributes_nothing(self):
        self.write("apps/probe/configmap.yaml", configmap("configuration.yml", POLICY), stage=False)
        self.assertEqual(embeddedyaml.discover(self.root), ())

    def test_a_manifest_nobody_can_parse_is_skipped(self):
        self.write("apps/probe/broken.yaml", "kind: ConfigMap\ndata: [unclosed\n")
        self.write("apps/probe/configmap.yaml", configmap("configuration.yml", POLICY))
        self.assertEqual([d.key for d in embeddedyaml.discover(self.root)], ["configuration.yml"])


class Problems(unittest.TestCase):
    """The verdict on one document, independent of where it was found."""

    def at(self, rel: str, key: str, body: str) -> embeddedyaml.EmbeddedYaml:
        return embeddedyaml.EmbeddedYaml(rel=rel, key=key, source=body)

    def test_the_2026_12_12_breakage_is_a_finding_with_the_embedded_coordinates(self):
        """The outer file parsed and oxfmt was clean; only this parse could have said so."""
        bad = self.at("apps/authelia/configmap.yaml", "configuration.yml", BROKEN_POLICY)
        # The outer document is valid — this is the premise of the whole gate (through the one
        # door, `yamlio`, like every other read in this tree).
        yamlio.load(configmap("configuration.yml", BROKEN_POLICY))
        problems = embeddedyaml.problems(bad)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("apps/authelia/configmap.yaml:data.configuration.yml", problems[0])
        self.assertIn("EMBEDDED document", problems[0])
        # PyYAML names where it noticed, not where the culprit is: `line 8` is the `policy:` of
        # the rule the shallow item broke out of (the 2026-12-12 error said `line 123` for the
        # same reason, 40 lines below the item). The column is the tell — 7, a mapping value.
        self.assertIn("line 8, column 7 of the EMBEDDED document", problems[0])

    def test_a_list_at_the_top_level_parses(self):
        """dynacat's `discovered.yml` is a list of pages by its own format; a type assertion
        reported it broken on this gate's first run."""
        pages = self.at("apps/dynacat/configmap.yaml", "discovered.yml", "- name: Home\n  allowed-users:\n    - zhao\n")
        self.assertEqual(embeddedyaml.problems(pages), ())
        self.assertEqual(embeddedyaml.problems(self.at("x.yaml", "discovered.yml", "[]\n")), ())

    def test_an_empty_document_and_a_comment_only_one_parse(self):
        self.assertEqual(embeddedyaml.problems(self.at("x.yaml", "a.yml", "")), ())
        self.assertEqual(embeddedyaml.problems(self.at("x.yaml", "a.yml", "# nothing yet\n")), ())

    def test_a_duplicate_key_is_the_loader_s_not_this_gate_s_business(self):
        """Parseability only: what a well-formed document SHOULD say is its consumer's question."""
        dup = self.at("x.yaml", "a.yml", "a: 1\na: 2\n")
        self.assertEqual(embeddedyaml.problems(dup), ())


class Check(unittest.TestCase):
    """The CLI's exit contract, on a temporary checkout."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = init_git_repo(self.tmp.name)

    def write(self, rel: str, body: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        git(self.root, "add", rel)

    @contextlib.contextmanager
    def quiet(self) -> Iterator[tuple[io.StringIO, io.StringIO]]:
        """Capture main()'s real stdout and stderr; yields them for the assertions to read."""
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch("sys.stdout", out), unittest.mock.patch("sys.stderr", err):
            yield out, err

    def run_check(self, docs: list[embeddedyaml.EmbeddedYaml]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch("sys.stdout", out), unittest.mock.patch("sys.stderr", err):
            code = embeddedyaml.check(docs, out=out)
        return code, out.getvalue(), err.getvalue()

    def test_nothing_found_is_exit_2_never_a_pass(self):
        code, _, err = self.run_check([])
        self.assertEqual(code, 2)
        self.assertIn("no embedded YAML found", err)

    def test_clean_is_exit_0_and_names_every_document(self):
        doc = embeddedyaml.EmbeddedYaml(rel="apps/a/configmap.yaml", key="a.yml", source="x: 1\n")
        code, out, err = self.run_check([doc])
        self.assertEqual((code, err), (0, ""))
        self.assertIn(":: embedded yaml: 1 document(s) in 1 ConfigMap(s)", out)
        self.assertIn("apps/a/configmap.yaml:data.a.yml", out)

    def test_one_broken_document_is_exit_1_and_the_rest_still_parse(self):
        good = embeddedyaml.EmbeddedYaml(rel="apps/a/configmap.yaml", key="a.yml", source="x: 1\n")
        bad = embeddedyaml.EmbeddedYaml(rel="apps/b/configmap.yaml", key="b.yml", source=BROKEN_POLICY)
        code, _, err = self.run_check([good, bad])
        self.assertEqual(code, 1)
        self.assertIn("apps/b/configmap.yaml:data.b.yml", err)
        self.assertNotIn("apps/a/configmap.yaml", err)

    def test_main_with_explicit_files_reads_exactly_those(self):
        """The pre-commit row's shape: `--check -- <staged paths>`, no walk."""
        self.write("apps/a/configmap.yaml", configmap("a.yml", "x: 1\n"))
        self.write("apps/b/configmap.yaml", configmap("b.yml", BROKEN_POLICY))
        with unittest.mock.patch.object(embeddedyaml, "REPO", self.root):
            with self.quiet() as (out, err):
                self.assertEqual(embeddedyaml.main(["--check", "--", "apps/a/configmap.yaml"]), 0)
                self.assertEqual(err.getvalue(), "", "the broken file was not named, so it is not read")
            with self.quiet() as (out, err):
                code = embeddedyaml.main(["--check", "--", "apps/b/configmap.yaml", "README.md"])
                self.assertEqual(code, 1, "a non-manifest path is skipped; the named broken one is not")
                self.assertIn("apps/b/configmap.yaml:data.b.yml", err.getvalue())
            # A scoped run that finds nothing is GREEN: the pre-commit row must not redden on
            # every commit that touches an ordinary ConfigMap. The zero-match guard is for the
            # whole-tree walk, where a selector that stopped matching must not look like a pass.
            with self.quiet() as (out, err):
                self.assertEqual(embeddedyaml.main(["--check", "--", "README.md"]), 0, "scoped: nothing to read")
                self.assertEqual(err.getvalue(), "")
            with self.quiet() as (out, err):
                self.assertEqual(embeddedyaml.main(["--list", "--", "README.md"]), 0, "scoped --list too")
                self.assertEqual(out.getvalue(), "")

    def test_main_over_a_clean_tree_is_exit_0(self):
        self.write("apps/a/configmap.yaml", configmap("a.yml", "x: 1\n"))
        with unittest.mock.patch.object(embeddedyaml, "REPO", self.root):
            with self.quiet() as (out, err):
                self.assertEqual(embeddedyaml.main(["--check"]), 0)
                self.assertIn("apps/a/configmap.yaml:data.a.yml", out.getvalue())
            with self.quiet() as (out, err):
                self.assertEqual(embeddedyaml.main(["--list"]), 0)
                self.assertEqual(out.getvalue().strip(), "apps/a/configmap.yaml:data.a.yml")
                self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
