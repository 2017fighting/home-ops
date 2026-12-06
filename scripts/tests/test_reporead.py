"""Contract tests for the shared git reader (`scripts/reporead.py`).

WHAT THIS SEAM IS FOR, and why it has a suite of its own. Five tools that are not the lint read
the index — `audit_common` (for `ns`/`pv`), `buildroots`, `ns-audit`, `pv-audit`,
`ntfy-credentials-check` — and until 2026-12-05 they imported the reader from
`scripts/lintrepo.py`, a module that also owns the lint's scope and its `CannotRun` vocabulary.
That made one module the home of two questions, so `audit_common` had to import it from INSIDE a
function and translate its exception. The reader is now `reporead`, and the properties below are
the ones the split has to keep true — a case here names a SHAPE OF GIT'S ANSWER, so a failure
lands in the reader rather than in a check's wording or an audit's report.

  * an empty index is an ANSWER (``frozenset()``), not a failure — the callers decide what "no
    files" means, and check 16's "a tombstone that guards nothing asserts nothing" depends on
    being the one who decides;
  * a path with a space is ONE path (`git ls-files -z`) — the default output quotes and escapes,
    and splitting it invents two paths that do not exist;
  * a tree that is not a checkout is `RepoReadError`, never an empty answer — "I could not look"
    and "there is nothing" are the two statuses this whole family exists to keep apart;
  * `GIT_*` inherited from a caller (the pre-push hook exports `GIT_DIR`) cannot redirect the
    read: `-C` must mean the directory it names;
  * `git_show` returns COMMITTED bytes — the rule `ntfy-credentials-check` runs on, so a
    working-tree edit after the commit is deliberately invisible to it;
  * `resourceset_inputs` answers rows, and an unreadable `spec` is an empty row list rather than
    an exception (#416: `spec: 7` used to raise out of the gate).

THE REACH IS ASSERTED, not assumed. `TheSplit` reads the AST of every tool that reads the tree and
fails if one of them imports `lintrepo` again — a re-import would pass every case above while
putting the two questions back in one module.

pyyaml is declared above for the same reason the audit suites declare it: one case reaches
`lintrepo` to assert the lint's side of the translation, and `lintrepo` imports yaml at module
load. The READER does not — `test_the_reader_imports_no_repository_module` is what holds that,
and it is the property the zero-dependency audits depend on.

DELIBERATELY NOT HERE: what the lint or an audit DOES with the answer (their own suites), and the
`Snapshot`/`Index` seam above this one (`SnapshotContractTest`, `ScopeMatcherTest` and
`GitScopeTest` in `scripts/tests/test_lint.py`, which are about the lint's scope — this module
has no opinion about it).

Usage: uv run scripts/tests/test_reporead.py   (a stage of validate:checks)
"""

import ast
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

TESTS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parent
sys.path.insert(0, str(SCRIPTS))

import reporead  # noqa: E402

# The reader's own env strip, not a fourth copy: `clean_git_env` is the rule these cases are
# testing, and a suite that restated it could pass while the production one drifted. `test_lint`
# and `test_render_root` still carry their own long-form copies; folding those into one harness
# is its own change (they predate this module).
GIT = ["git"]
GIT_ENV = reporead.clean_git_env()


def run(root: pathlib.Path, *args: str) -> None:
    subprocess.run([*GIT, "-C", str(root), *args], check=True, capture_output=True, env=GIT_ENV)


def checkout(root: pathlib.Path) -> pathlib.Path:
    """A real repository at `root` with nothing staged — `git init` and nothing else."""
    subprocess.run([*GIT, "init", "-q", str(root)], check=True, capture_output=True, env=GIT_ENV)
    return root


def outside(test: unittest.TestCase, name: str = "outside") -> pathlib.Path:
    """A directory that is NOT inside the case's repository.

    Git walks UP to find a repository, so a "not a checkout" fixture placed inside one would
    answer for its parent — the failure this helper exists to avoid, and the reason the reader's
    `-C` root is never a subdirectory of another repo in production.
    """
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    path = pathlib.Path(tmp.name) / name
    path.mkdir()
    return path


def write(root: pathlib.Path, rel: str, body: str = "kind: ConfigMap\n") -> pathlib.Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


class GitLsFiles(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = checkout(pathlib.Path(self.tmp.name))

    def test_an_empty_index_is_an_answer_not_a_failure(self):
        """The callers decide what "no files" means; the reader must not decide for them."""
        self.assertEqual(reporead.git_ls_files(self.root), frozenset())

    def test_a_path_with_a_space_is_one_path(self):
        """`-z`: git's default output quotes and escapes, and splitting it invents two paths."""
        write(self.root, "apps/jellyfin/scratch copy.yaml")
        write(self.root, "apps/jellyfin/照会.yaml")
        run(self.root, "add", "-A")
        self.assertEqual(
            reporead.git_ls_files(self.root),
            frozenset({"apps/jellyfin/scratch copy.yaml", "apps/jellyfin/照会.yaml"}),
        )

    def test_a_tree_that_is_not_a_checkout_is_could_not_look(self):
        """Not an empty answer: "there are no files" and "I could not look" are different."""
        plain = outside(self, "not-a-repo")
        with self.assertRaises(reporead.RepoReadError) as err:
            reporead.git_ls_files(plain)
        self.assertEqual(err.exception.where, str(plain))
        self.assertIn("not a git repository", str(err.exception.err))

    def test_an_inherited_git_dir_cannot_redirect_the_read(self):
        """A pre-push hook exports `GIT_DIR`; without the strip, `-C` would mean the hook's repo.

        This is the bug `test_lint.py` records at length (fixture writes landing in the REAL
        index), stated here at the reader — the one place every tool now goes through.
        """
        decoy = checkout(outside(self, "decoy"))
        write(decoy, "decoy.yaml")
        run(decoy, "add", "-A")
        write(self.root, "apps/real/manifest.yaml")
        run(self.root, "add", "-A")

        with unittest.mock.patch.dict(
            os.environ,
            {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy), "GIT_INDEX_FILE": str(decoy / ".git" / "index")},
        ):
            self.assertEqual(reporead.git_ls_files(self.root), frozenset({"apps/real/manifest.yaml"}))


class TrackedYaml(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = checkout(pathlib.Path(self.tmp.name))
        for rel in (
            "apps/two/helmrelease.yaml",
            "apps/two/notes.txt",
            "apps/two/sub/deep.yml",
            "infrastructure/cilium/ippool.yaml",
            "clusters/home/app-registry.yaml",
        ):
            write(self.root, rel)
        run(self.root, "add", "-A")

    def test_every_yaml_is_returned_sorted_and_nothing_else(self):
        self.assertEqual(
            reporead.tracked_yaml(self.root),
            [
                "apps/two/helmrelease.yaml",
                "apps/two/sub/deep.yml",
                "clusters/home/app-registry.yaml",
                "infrastructure/cilium/ippool.yaml",
            ],
        )

    def test_roots_filter_on_the_first_segment(self):
        """`apps` means the tree, not every path with "apps" in it."""
        self.assertEqual(
            reporead.tracked_yaml(self.root, ("apps",)), ["apps/two/helmrelease.yaml", "apps/two/sub/deep.yml"]
        )

    def test_a_non_checkout_propagates_the_read_failure(self):
        plain = outside(self, "not-a-repo")
        with self.assertRaises(reporead.RepoReadError):
            reporead.tracked_yaml(plain, ("apps",))


class GitShow(unittest.TestCase):
    """The committed bytes, which is what `ntfy-credentials-check` runs on in the pre-push hook."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = checkout(pathlib.Path(self.tmp.name))
        path = write(self.root, "apps/ntfy/configmap.yaml", "committed: true\n")
        run(self.root, "add", "-A")
        subprocess.run(
            [
                *GIT,
                "-C",
                str(self.root),
                "-c",
                "user.name=reporead",
                "-c",
                "user.email=reporead@example.invalid",
                "commit",
                "-qm",
                "one",
            ],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        path.write_text("committed: false\n", encoding="utf-8")

    def test_it_returns_the_committed_bytes_not_the_working_tree(self):
        """The one property that makes the pre-push check mean "what Flux will apply"."""
        self.assertEqual(reporead.git_show(self.root, "HEAD:apps/ntfy/configmap.yaml"), b"committed: true\n")

    def test_a_path_the_commit_does_not_have_is_could_not_look(self):
        with self.assertRaises(reporead.RepoReadError) as err:
            reporead.git_show(self.root, "HEAD:apps/ntfy/absent.yaml")
        self.assertIn("absent.yaml", str(err.exception.err))


class ResourceSetInputs(unittest.TestCase):
    def test_named_rows_are_returned_in_document_order(self):
        doc = {
            "spec": {
                "inputs": [
                    {"name": "one", "edge": "sso"},
                    {"name": "two"},
                ]
            }
        }
        self.assertEqual([row["name"] for row in reporead.resourceset_inputs(doc)], ["one", "two"])

    def test_rows_without_a_string_name_are_dropped(self):
        """A malformed row must not crash a caller with a KeyError three checks later.

        An EMPTY name survives: it is a string, and filtering blank rows is the caller's
        (`ns-audit` does `if row["name"]`). Dropping it here would make the reader the one place
        that decides what a blank row means, which is the domain opinion this module does not hold.
        """
        doc = {"spec": {"inputs": [{"name": ""}, {"name": 7}, {"edge": "sso"}, "row", {"name": "kept"}]}}
        self.assertEqual([row["name"] for row in reporead.resourceset_inputs(doc)], ["", "kept"])

    def test_an_unreadable_spec_is_an_empty_row_list(self):
        """#416: `spec: 7` reached `.get` on an int and raised out of the gate."""
        for doc in ({"spec": 7}, {"spec": None}, {"spec": []}, {}, [], "doc", None):
            self.assertEqual(reporead.resourceset_inputs(doc), [], doc)

    def test_a_spec_inputs_that_is_not_a_list_is_an_empty_row_list(self):
        for raw in ("one", 7, None, {}):
            self.assertEqual(reporead.resourceset_inputs({"spec": {"inputs": raw}}), [], raw)


class TheSplit(unittest.TestCase):
    """The reader is the only place these tools reach git, and the lint is not a dependency.

    A re-import of `lintrepo` here would pass every case above and put the two questions back in
    one module, so the reach is read off the source rather than trusted.
    """

    NON_LINT_TOOLS = (
        "reporead.py",
        "audit_common.py",
        "clusterread.py",
        "buildroots.py",
        "ns-audit.py",
        "pv-audit.py",
        "ntfy-credentials-check.py",
    )

    def imports_of(self, name: str) -> set[str]:
        tree = ast.parse((SCRIPTS / name).read_text(encoding="utf-8"))
        return {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            (node.module or "").split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level == 0
        }

    def test_no_non_lint_tool_imports_the_lint(self):
        for name in self.NON_LINT_TOOLS:
            with self.subTest(tool=name):
                self.assertNotIn("lintrepo", self.imports_of(name), f"{name} reads the tree through reporead")

    def test_the_reader_imports_no_repository_module(self):
        """Stdlib only: the audits that use it run with an empty PEP 723 dependency list."""
        self.assertEqual(self.imports_of("reporead.py") - set(sys.stdlib_module_names), set())

    def test_the_lint_translates_the_readers_failure_into_its_own(self):
        """The one translation the lint does, at one line, in the gate's established wording."""
        plain = outside(self, "not-a-repo")
        import lintrepo

        with self.assertRaises(lintrepo.CannotRun) as err:
            lintrepo.git_ls_files(plain)
        self.assertEqual(err.exception.where, str(plain))
        self.assertIn("cannot read/parse", str(err.exception))


class ConfigReadersTest(unittest.TestCase):
    def test_mise_task_names_and_tool_version(self):
        doc = reporead.load_mise_config(
            '[tools]\nterraform = "v1.17.3"\n'
            '[tasks.render]\nrun = "echo ok"\n'
            '[tasks.audit]\nalias = ["a", "audit-test"]\n'
        )
        self.assertEqual(reporead.mise_tool_version(doc, "terraform"), "1.17.3")
        self.assertIsNone(reporead.mise_tool_version(doc, "missing"))
        self.assertEqual(reporead.mise_task_names(doc), {"render", "audit", "a", "audit-test"})

    def test_read_mise_config_raises_reporead_error_on_missing_or_invalid(self):
        missing = outside(self, "no-mise")
        with self.assertRaises(reporead.RepoReadError):
            reporead.read_mise_config(missing)
        with self.assertRaises(reporead.RepoReadError):
            reporead.load_mise_config("[tools\n")

    def test_sops_age_recipients_and_strip_yaml_comments(self):
        self.assertEqual(
            reporead.sops_age_recipients(
                "creation_rules:\n  - path_regex: a\n    age: age1pq1first\n  - path_regex: b\n    age: age1second\n"
            ),
            ["age1pq1first", "age1second"],
        )
        stripped = reporead.strip_yaml_comments(
            'url: "https://example.test/#anchor" # trailing\n# whole line\nexpr: << "a # b" >> # c\n'
        )
        self.assertIn('"https://example.test/#anchor"', stripped)
        self.assertIn('<< "a # b" >>', stripped)
        self.assertNotIn("trailing", stripped)
        self.assertNotIn("whole line", stripped)


if __name__ == "__main__":
    unittest.main()
