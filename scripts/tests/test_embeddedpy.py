"""Contract tests for the ConfigMap-python generator (`scripts/embeddedpy.py`).

The programs that ship inside ConfigMaps live as `.py` source files beside their manifest and
the YAML block is GENERATED from the same-directory source. This suite pins the generator's
contract, not the programs' behaviour (their own suites own that):

  * discovery: a `*.py` key on a `ConfigMap` is a generated block; a `.py` key on any other kind
    is not; unparseable YAML is skipped (the lint owns that finding); the git index is the
    subject, so an untracked manifest contributes nothing;
  * mapping: a block's source is the sibling file named by the key; the reverse direction flags
    a tracked `.py` under `apps/` or `infrastructure/` that no ConfigMap claims (orphan), and
    two blocks claiming one source is a duplicate finding;
  * drift is BYTE-EXACT: rendered body (4-space indent, blank lines empty) + marker + key line
    compared with the manifest's own lines; missing marker, stale body and wrong indentation
    all fail;
  * `--write` replaces only that region, keeps the manifest's header prose and other `data`
    keys, and a second run is clean and idempotent;
  * the audit-family exit contract: 0 one clean line on stdout, 1 findings on stderr, 2 when
    discovery finds nothing at all (never a green run on an empty selector);
  * the real tree's discovery is pinned exhaustively so a new ConfigMap program is noticed
    here the moment it lands.

Usage: uv run scripts/tests/test_embeddedpy.py   (a stage of validate:checks)
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import tempfile
import textwrap
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parent
sys.path.insert(0, str(SCRIPTS))

import embeddedpy  # noqa: E402
from harness import git, init_git_repo  # noqa: E402

SCRIPT = '''\
#!/usr/bin/env python3
def main() -> None:
    print('hi')
'''

EXPECTED_MANIFEST = '''\
---
# manifest header comment
apiVersion: v1
kind: ConfigMap
metadata:
  name: probe
  namespace: probe
data:
  INTERVAL_SECONDS: "30"
  # generated from apps/probe/probe.py by scripts/embeddedpy.py --write — do not edit this block
  probe.py: |
    #!/usr/bin/env python3
    def main() -> None:
        print('hi')
'''

LEGACY_BODY = textwrap.indent("    X = 1\n", "    ")
LEGACY_MANIFEST = '''\
---
# manifest header comment
apiVersion: v1
kind: ConfigMap
metadata:
  name: probe
  namespace: probe
data:
  INTERVAL_SECONDS: "30"
  probe.py: |
''' + LEGACY_BODY


def manifest(
    script: str = SCRIPT,
    *,
    key: str = "probe.py",
    source: str = "apps/probe/probe.py",
    indent: int = 4,
    marker: bool = True,
    header: str = "# manifest header comment\n",
) -> str:
    pad = " " * indent
    body = "".join((pad + line if line else "") + "\n" for line in script.splitlines())
    mark = (
        f"  # generated from {source} by scripts/embeddedpy.py --write — do not edit this block\n"
        if marker
        else ""
    )
    return (
        "---\n"
        f"{header}"
        "apiVersion: v1\n"
        "kind: ConfigMap\n"
        "metadata:\n"
        "  name: probe\n"
        "  namespace: probe\n"
        "data:\n"
        '  INTERVAL_SECONDS: "30"\n'
        f"{mark}"
        f"  {key}: |\n"
        f"{body}"
    )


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

    def test_a_py_data_key_on_a_configmap_is_a_generated_block(self):
        self.write("apps/probe/configmap.yaml", manifest())
        found = embeddedpy.discover(self.root)
        self.assertEqual(
            [(b.program.where, b.program.source) for b in found],
            [("apps/probe/configmap.yaml:data.probe.py", "apps/probe/probe.py")],
        )
        self.assertEqual(found[0].style, "|")
        self.assertEqual(found[0].marker_at, 9)

    def test_a_key_that_is_not_py_is_not_a_block(self):
        self.write("apps/probe/configmap.yaml", manifest().replace("probe.py", "probe.sh"))
        self.assertEqual(embeddedpy.discover(self.root), ())

    def test_a_py_key_on_another_kind_is_not_a_block(self):
        self.write("apps/probe/secret.yaml", manifest().replace("kind: ConfigMap", "kind: Secret"))
        self.assertEqual(embeddedpy.discover(self.root), ())

    def test_an_untracked_configmap_contributes_nothing(self):
        self.write("apps/probe/configmap.yaml", manifest(), stage=False)
        self.assertEqual(embeddedpy.discover(self.root), ())

    def test_a_manifest_nobody_can_parse_is_skipped(self):
        self.write("apps/probe/broken.yaml", "kind: ConfigMap\ndata: [unclosed\n")
        self.write("apps/probe/configmap.yaml", manifest())
        self.assertEqual([b.program.key for b in embeddedpy.discover(self.root)], ["probe.py"])

    def test_a_short_script_with_no_shebang_is_still_found(self):
        body = manifest(script="X = 1\n")
        self.assertNotIn("python", body)
        self.write("apps/probe/configmap.yaml", body)
        self.assertEqual([b.program.key for b in embeddedpy.discover(self.root)], ["probe.py"])

    def test_source_is_the_sibling_named_by_the_key_not_by_the_manifest_name(self):
        self.write("apps/probe/egress-proxy-configmap.yaml", manifest(source="apps/probe/proxy.py").replace("probe.py", "proxy.py"))
        found = embeddedpy.discover(self.root)
        self.assertEqual(
            found[0].program.source,
            "apps/probe/proxy.py",
            "hath's manifest is egress-proxy-configmap.yaml while its key and source are proxy.py",
        )


class Judgement(unittest.TestCase):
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

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = embeddedpy.main(["--root", str(self.root), *args])
        return rc, out.getvalue(), err.getvalue()

    def test_a_matching_manifest_is_clean_one_stdout_line(self):
        self.write("apps/probe/probe.py", SCRIPT)
        self.write("apps/probe/configmap.yaml", manifest())
        self.assertEqual(embeddedpy.plan(self.root).findings, ())
        rc, out, err = self.run_cli()
        self.assertEqual(rc, 0)
        self.assertEqual(out, "embeddedpy: 1 script(s) in 1 ConfigMap(s) match their sources\n")
        self.assertEqual(err, "")

    def test_a_changed_body_is_byte_exact_drift(self):
        self.write("apps/probe/probe.py", SCRIPT)
        self.write("apps/probe/configmap.yaml", manifest().replace("print('hi')", "print('bye')"))
        findings = embeddedpy.plan(self.root).findings
        self.assertEqual([f.kind for f in findings], ["drift"])
        self.assertIn("DRIFT", findings[0].message)
        self.assertIn("apps/probe/configmap.yaml:data.probe.py", findings[0].message)
        rc, out, err = self.run_cli()
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("DRIFT", err)
        self.assertIn("re-run `uv run scripts/embeddedpy.py --write`", err)

    def test_a_missing_marker_is_drift_too(self):
        self.write("apps/probe/probe.py", SCRIPT)
        self.write("apps/probe/configmap.yaml", manifest(marker=False))
        self.assertEqual([f.kind for f in embeddedpy.plan(self.root).findings], ["drift"])

    def test_wrong_indentation_is_drift_even_when_the_parsed_text_matches(self):
        """Byte-exact: YAML strips the block's base indent, the generator fixes it at 4 spaces."""
        self.write("apps/probe/probe.py", SCRIPT)
        self.write("apps/probe/configmap.yaml", manifest(indent=6))
        self.assertEqual([f.kind for f in embeddedpy.plan(self.root).findings], ["drift"])

    def test_a_missing_source_file_is_a_finding(self):
        self.write("apps/probe/configmap.yaml", manifest())
        findings = embeddedpy.plan(self.root).findings
        self.assertEqual([f.kind for f in findings], ["missing"])
        self.assertIn("no source file apps/probe/probe.py", findings[0].message)
        rc, _, err = self.run_cli()
        self.assertEqual(rc, 1)
        self.assertIn("no source file", err)

    def test_an_orphan_source_under_apps_or_infrastructure_is_a_finding(self):
        self.write("apps/probe/probe.py", SCRIPT)
        self.write("apps/probe/configmap.yaml", manifest())
        self.write("apps/probe/unused.py", "X = 1\n")
        findings = embeddedpy.plan(self.root).findings
        self.assertEqual([f.kind for f in findings], ["orphan"])
        self.assertIn("apps/probe/unused.py", findings[0].message)
        self.assertIn("not referenced by any ConfigMap data key", findings[0].message)

    def test_an_orphan_under_infrastructure_is_also_checked(self):
        self.write("infrastructure/thing/configmap.yaml", manifest(source="infrastructure/thing/probe.py"))
        self.write("infrastructure/thing/probe.py", SCRIPT)
        self.write("infrastructure/thing/stray.py", "X = 1\n")
        self.assertEqual([f.kind for f in embeddedpy.plan(self.root).findings], ["orphan"])

    def test_a_python_file_outside_the_source_roots_is_not_an_orphan(self):
        self.write("apps/probe/probe.py", SCRIPT)
        self.write("apps/probe/configmap.yaml", manifest())
        self.write("scripts/tooling.py", "X = 1\n")
        self.assertEqual(embeddedpy.plan(self.root).findings, ())

    def test_two_blocks_claiming_one_source_is_a_duplicate_finding(self):
        self.write("apps/probe/probe.py", SCRIPT)
        self.write("apps/probe/configmap.yaml", manifest())
        self.write("apps/probe/other-configmap.yaml", manifest().replace("name: probe", "name: other"))
        findings = embeddedpy.plan(self.root).findings
        self.assertEqual([f.kind for f in findings], ["duplicate"])
        self.assertIn("claimed by 2 ConfigMap keys", findings[0].message)

    def test_a_non_block_scalar_py_key_is_a_shape_finding(self):
        self.write("apps/probe/probe.py", SCRIPT)
        self.write(
            "apps/probe/configmap.yaml",
            "---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\n  namespace: probe\n"
            "data:\n  probe.py: \"X = 1\"\n",
        )
        findings = embeddedpy.plan(self.root).findings
        self.assertEqual([f.kind for f in findings], ["shape"])
        self.assertIn("literal block scalar", findings[0].message)


class Writing(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = init_git_repo(self.tmp.name)

    def write(self, rel: str, body: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        git(self.root, "add", rel)

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = embeddedpy.main(["--root", str(self.root), *args])
        return rc, out.getvalue(), err.getvalue()

    def test_write_replaces_only_the_block_region_and_is_idempotent(self):
        self.write("apps/probe/probe.py", SCRIPT)
        self.write("apps/probe/configmap.yaml", LEGACY_MANIFEST)
        rc, out, _ = self.run_cli("--write")
        self.assertEqual(rc, 0)
        self.assertIn("wrote 1 block(s) in 1 ConfigMap(s)", out)
        self.assertEqual((self.root / "apps/probe/configmap.yaml").read_text(), EXPECTED_MANIFEST)

        rc, out, _ = self.run_cli("--write")
        self.assertEqual(rc, 0)
        self.assertIn("match their sources", out)
        self.assertEqual((self.root / "apps/probe/configmap.yaml").read_text(), EXPECTED_MANIFEST)

        rc, out, err = self.run_cli()
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn("1 script(s)", out)

    def test_write_keeps_other_data_keys_and_header_prose(self):
        self.write("apps/probe/probe.py", SCRIPT)
        self.write("apps/probe/configmap.yaml", LEGACY_MANIFEST)
        self.run_cli("--write")
        text = (self.root / "apps/probe/configmap.yaml").read_text()
        self.assertIn("# manifest header comment\n", text)
        self.assertIn('  INTERVAL_SECONDS: "30"\n', text)

    def test_write_still_fails_on_an_orphan_while_writing_the_valid_block(self):
        self.write("apps/probe/probe.py", SCRIPT)
        self.write("apps/probe/configmap.yaml", LEGACY_MANIFEST)
        self.write("apps/probe/stray.py", "X = 1\n")
        rc, out, err = self.run_cli("--write")
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("not referenced by any ConfigMap data key", err)
        self.assertEqual((self.root / "apps/probe/configmap.yaml").read_text(), EXPECTED_MANIFEST)

    def test_write_with_a_missing_source_does_not_touch_the_block(self):
        self.write("apps/probe/configmap.yaml", LEGACY_MANIFEST)
        rc, _, err = self.run_cli("--write")
        self.assertEqual(rc, 1)
        self.assertIn("no source file", err)
        self.assertEqual((self.root / "apps/probe/configmap.yaml").read_text(), LEGACY_MANIFEST)


class Cli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = init_git_repo(self.tmp.name)

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = embeddedpy.main(["--root", str(self.root), *args])
        return rc, out.getvalue(), err.getvalue()

    def test_an_empty_discovery_refuses_to_report_green(self):
        rc, out, err = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("no embedded python found", err)

    def test_list_prints_where_and_source_per_script(self):
        path = self.root / "apps/probe/probe.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SCRIPT, encoding="utf-8")
        manifest_path = self.root / "apps/probe/configmap.yaml"
        manifest_path.write_text(manifest(), encoding="utf-8")
        git(self.root, "add", "apps/probe/probe.py", "apps/probe/configmap.yaml")
        rc, out, _ = self.run_cli("--list")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "apps/probe/configmap.yaml:data.probe.py <- apps/probe/probe.py\n")


class RealTree(unittest.TestCase):
    """The anti-vacuous control: discovery over THIS repo, not over a fixture."""

    def test_the_real_tree_ships_the_blocks_this_generator_is_expected_to_see(self):
        self.assertEqual(
            [(b.program.where, b.program.source) for b in embeddedpy.discover(SCRIPTS.parent)],
            [
                ("apps/egress-canary/configmap.yaml:data.canary.py", "apps/egress-canary/canary.py"),
                ("apps/hath/egress-proxy-configmap.yaml:data.proxy.py", "apps/hath/proxy.py"),
                ("apps/qbittorrent/configmap.yaml:data.init_conf.py", "apps/qbittorrent/init_conf.py"),
                ("apps/qbittorrent/configmap.yaml:data.announce.py", "apps/qbittorrent/announce.py"),
                ("apps/qbittorrent/configmap.yaml:data.warm.py", "apps/qbittorrent/warm.py"),
                ("apps/rauthy-pam-sync/configmap.yaml:data.sync.py", "apps/rauthy-pam-sync/sync.py"),
                (
                    "infrastructure/database/cnpg-reaper/configmap.yaml:data.reaper.py",
                    "infrastructure/database/cnpg-reaper/reaper.py",
                ),
            ],
        )


if __name__ == "__main__":
    unittest.main()
