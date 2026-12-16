"""Contract tests for the ConfigMap python extractor (`scripts/embeddedpy.py`, #477).

WHAT THIS PINS, and why it is not a case in the three suites that USE the extractor. Those
suites (`test_announce`, `test_qbt_init`, `test_egress_canary`) exercise the programs; this one
pins the read — which `data:` keys count as a script, which files are not even looked at, and the
one answer that must never be green. A case here names a SHAPE OF A MANIFEST, so a failure lands
in the extractor rather than in a program's behaviour.

  * a `*.py` key on a `ConfigMap` is a script; a `.py` key on any other kind is not (a Secret's
    `stringData` may hold a program too, but it is ciphertext here, and this gate refuses to
    claim it linted something it could not read);
  * a key that is not `*.py` is not a script — `data:` also carries the env vars the pod reads;
  * a manifest nobody can parse is SKIPPED, not fatal: broken YAML is the lint's finding, and a
    traceback out of a lint stage would read as a gate bug rather than as "your manifest is bad";
  * discovery is the git INDEX, so an untracked ConfigMap contributes nothing — the same rule as
    every other tree read here (#330);
  * an empty discovery is exit 2, never a pass: a selector that stopped matching must not report
    the embedded python linted;
  * `module()` hands back a fresh module whose `__file__` names the ConfigMap AND the key, which
    is what a traceback from a test failure has to say.

DELIBERATELY NOT HERE: what the extracted programs DO (their own suites), and whether the tree's
scripts are lint-clean (the `validate:ruff` stage, which runs the real ruff over the real tree —
a suite asserting that would be a second gate that could pass while the first failed).

Usage: uv run scripts/tests/test_embeddedpy.py   (a stage of validate:checks)
"""

import json
import pathlib
import shutil
import sys
import tempfile
import textwrap
import unittest
import unittest.mock

TESTS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parent
sys.path.insert(0, str(SCRIPTS))

import embeddedpy  # noqa: E402
from harness import git, init_git_repo  # noqa: E402

SCRIPT = '''\
#!/usr/bin/env python3
def main() -> None:
    print("hi")
'''

CONFIGMAP = f'''\
apiVersion: v1
kind: ConfigMap
metadata:
  name: probe
  namespace: probe
data:
  INTERVAL_SECONDS: "30"
  probe.py: |
{textwrap.indent(SCRIPT, "    ")}
'''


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

    def test_a_py_data_key_on_a_configmap_is_a_script(self):
        self.write("apps/probe/configmap.yaml", CONFIGMAP)
        found = embeddedpy.discover(self.root)
        self.assertEqual([s.where for s in found], ["apps/probe/configmap.yaml:data.probe.py"])
        self.assertEqual(found[0].source, SCRIPT)

    def test_a_key_that_is_not_py_is_not_a_script(self):
        """`data:` carries the pod's env vars too; the extension is the whole test."""
        self.write("apps/probe/configmap.yaml", CONFIGMAP.replace("probe.py", "probe.sh"))
        self.assertEqual(embeddedpy.discover(self.root), ())

    def test_a_py_key_on_another_kind_is_not_a_script(self):
        self.write("apps/probe/secret.yaml", CONFIGMAP.replace("kind: ConfigMap", "kind: Secret"))
        self.assertEqual(embeddedpy.discover(self.root), ())

    def test_an_untracked_configmap_contributes_nothing(self):
        """The index is the subject — a script nobody committed cannot reach the cluster either."""
        self.write("apps/probe/configmap.yaml", CONFIGMAP, stage=False)
        self.assertEqual(embeddedpy.discover(self.root), ())

    def test_a_manifest_nobody_can_parse_is_skipped(self):
        """Broken YAML is the lint's finding; a traceback here would read as a gate bug."""
        self.write("apps/probe/broken.yaml", "kind: ConfigMap\ndata: [unclosed\n")
        self.write("apps/probe/configmap.yaml", CONFIGMAP)
        self.assertEqual([s.key for s in embeddedpy.discover(self.root)], ["probe.py"])

    def test_a_short_script_with_no_shebang_is_still_found(self):
        """The prefilter is the `.py` substring, not the word "python": a body may say neither.

        This is the case a `python3` prefilter would silently miss — a two-line helper with no
        shebang — and the reason the marker is the thing being matched rather than a guess at
        what a script contains.
        """
        body = CONFIGMAP.replace(textwrap.indent(SCRIPT, "    "), "    X = 1")
        self.assertNotIn("python", body)
        self.write("apps/probe/configmap.yaml", body)
        self.assertEqual([s.source.strip() for s in embeddedpy.discover(self.root)], ["X = 1"])

    def test_extract_mirrors_the_configmap_path_and_keeps_the_key_as_the_name(self):
        """What makes a ruff message findable without a mapping table."""
        self.write("apps/probe/configmap.yaml", CONFIGMAP)
        with tempfile.TemporaryDirectory() as out:
            written = embeddedpy.extract(list(embeddedpy.discover(self.root)), out)
            self.assertEqual(written, [pathlib.Path(out) / "apps/probe/configmap.yaml/probe.py"])
            self.assertEqual(written[0].read_text(encoding="utf-8"), SCRIPT)


class ModuleLoading(unittest.TestCase):
    """What a suite gets: a fresh module per case, with `__file__` naming the real location."""

    REAL = "apps/egress-canary/configmap.yaml"

    def test_the_real_tree_ships_the_scripts_this_extractor_is_expected_to_see(self):
        """The anti-vacuous control: discovery over THIS repo, not over a fixture.

        The expected list is deliberately exhaustive rather than counted: a new ConfigMap
        script has to be added here, which is the moment someone notices it is now inside
        a gate (and the moment a mistyped `data` key that stops matching gets caught).
        The COUNT is deliberately not in this docstring or the method name any more — it
        said "four" while the list held five, and a name that has to be re-counted is one
        more thing to forget. The newest entry is hath's `proxy.py` (ADR-0086): the
        in-cluster forward proxy its cache-fill downloads leave through, where the
        script is the whole pod. Before that, qbittorrent's `warm.py` (#742): the
        initContainer that reads /config with O_DIRECT to warm the NAS's ARC, where a
        silent no-op would cost ~50 minutes of WebUI downtime and nothing else.
        """
        self.assertEqual(
            [s.where for s in embeddedpy.discover(SCRIPTS.parent)],
            [
                "apps/casdoor/merge-script-configmap.yaml:data.merge.py",
                "apps/egress-canary/configmap.yaml:data.canary.py",
                "apps/hath/egress-proxy-configmap.yaml:data.proxy.py",
                "apps/qbittorrent-private/configmap.yaml:data.init_conf.py",
                "apps/qbittorrent-private/configmap.yaml:data.announce.py",
                "apps/qbittorrent-private/configmap.yaml:data.warm.py",
                "infrastructure/database/cnpg-reaper/configmap.yaml:data.reaper.py",
            ],
        )

    def test_module_files_the_source_location_and_is_fresh_per_call(self):
        first = embeddedpy.module("canary", self.REAL, "canary.py")
        first.MUTATED = True
        second = embeddedpy.module("canary", self.REAL, "canary.py")
        self.assertEqual(first.__file__, f"{self.REAL}:data.canary.py")
        self.assertFalse(hasattr(second, "MUTATED"), "a leaked module would carry state between cases")

    def test_source_is_the_verbatim_data_key(self):
        self.assertTrue(embeddedpy.source(self.REAL, "canary.py").startswith("#!/usr/bin/env python3"))

    def test_an_absent_key_says_so_instead_of_answering_empty(self):
        with self.assertRaises(LookupError) as err:
            embeddedpy.source(self.REAL, "absent.py")
        self.assertIn("data.absent.py", str(err.exception))


class CasdoorMergeScript(unittest.TestCase):
    """merge.py (ADR-0077) against the three mounts it sees in the pod: /skeleton, /secrets,
    /init-data. The paths are module constants, so each case loads a fresh module and
    rewrites them to a tempdir — the same indirection the pod's volumes provide.

    Every case is a contract the HelmRelease's header states: a missing secret stops the
    pod, an unreferenced secret stops the pod, a Secret volume's `..data` symlink directory
    is not a key, and the happy path substitutes every PEM and secret byte-for-byte.
    """

    WHERE = "apps/casdoor/merge-script-configmap.yaml"

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        for d in ("skeleton", "secrets", "init-data"):
            (self.tmp / d).mkdir()
        self.mod = embeddedpy.module("merge", self.WHERE, "merge.py")
        self.mod.SKELETON = self.tmp / "skeleton/init-data.json"
        self.mod.SECRETS = self.tmp / "secrets"
        self.mod.OUT = self.tmp / "init-data/init_data.json"
        self.sk = {"certs": [{"name": "c", "privateKey": "@@SECRET certs.c.privateKey@@"}],
                   "applications": [{"name": "a", "clientSecret": "@@SECRET apps.a.clientSecret@@"}]}

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_skeleton(self, doc) -> None:
        self.mod.SKELETON.write_text(json.dumps(doc), encoding="utf-8")

    def write_secret(self, key: str, value: str) -> None:
        (self.mod.SECRETS / key).write_text(value, encoding="utf-8")

    def run_merge(self) -> int:
        # merge.py exits 1 through `fail`; a plain `SystemExit` is the signal, not an exception
        try:
            self.mod.main()
        except SystemExit as e:
            return int(e.code or 0)
        return 0

    def test_substitutes_every_secret_byte_for_byte(self):
        pem = "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"
        self.write_skeleton(self.sk)
        self.write_secret("certs.c.privateKey", pem)
        self.write_secret("apps.a.clientSecret", "s3cret")
        self.assertEqual(self.run_merge(), 0)
        out = json.loads(self.mod.OUT.read_text(encoding="utf-8"))
        self.assertEqual(out["certs"][0]["privateKey"], pem)
        self.assertEqual(out["applications"][0]["clientSecret"], "s3cret")

    def test_a_placeholder_without_its_secret_stops_the_pod(self):
        self.write_skeleton(self.sk)
        self.write_secret("apps.a.clientSecret", "s3cret")  # certs.c.privateKey absent
        self.assertEqual(self.run_merge(), 1)
        self.assertFalse(self.mod.OUT.exists())

    def test_an_unreferenced_secret_stops_the_pod(self):
        self.write_skeleton(self.sk)
        self.write_secret("certs.c.privateKey", "pem")
        self.write_secret("apps.a.clientSecret", "s3cret")
        self.write_secret("apps.z.clientSecret", "orphan")
        self.assertEqual(self.run_merge(), 1)

    def test_a_secret_volumes_dotdot_dirs_are_not_keys(self):
        """A Secret volume renders each key as a file beside `..data/` and a timestamped
        `..YYYY_...` symlink directory; neither is a key, so neither may count as orphaned."""
        (self.mod.SECRETS / "..data").mkdir()
        (self.mod.SECRETS / "..2026_12_13_00_00_00.123").mkdir()
        self.write_skeleton(self.sk)
        self.write_secret("certs.c.privateKey", "pem")
        self.write_secret("apps.a.clientSecret", "s3cret")
        self.assertEqual(self.run_merge(), 0)


class ZeroMatch(unittest.TestCase):
    def test_an_empty_discovery_refuses_to_report_green(self):
        """The shell gate's rule, for the same reason: a stopped selector must not look clean."""
        with unittest.mock.patch.object(embeddedpy, "discover", return_value=()):
            with unittest.mock.patch("sys.stderr") as err:
                rc = embeddedpy.main(["--check"])
        self.assertEqual(rc, 2)
        self.assertIn("no embedded python", "".join(call.args[0] for call in err.write.call_args_list))

    def test_list_prints_one_location_per_script(self):
        with unittest.mock.patch("sys.stdout") as out:
            rc = embeddedpy.main(["--list"])
        printed = "".join(call.args[0] for call in out.write.call_args_list).splitlines()
        self.assertEqual(rc, 0)
        self.assertEqual(len(printed), len(embeddedpy.discover(SCRIPTS.parent)))
        self.assertTrue(all(":data." in line for line in printed), printed)


if __name__ == "__main__":
    unittest.main()
