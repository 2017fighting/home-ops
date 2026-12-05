#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Contract tests for `scripts/server-dry-run.py` — the live-API half of the gate (#488 retro).

The stage's whole value is that its verdicts are DIFFERENT from each other in a way a
caller can rely on, so each outcome is asserted by exit code AND by stream:

  finding  exit 1, nothing on stdout   — the API refused something; Flux would refuse it too
  skip     exit 0, stderr only, no OK  — no kubeconfig / no cluster / all-ciphertext; CI's state
  clean    exit 0, ONE `OK` line, and the line SAYS how much was judged and how much skipped

The last one is the subtle contract: a partial judgement (some docs were SOPS ciphertext)
must never read as a full pass, so the OK line carries both counts. A skip must never read
as an OK at all — it goes to stderr and carries no `OK`.

`kubectl` is a fake on PATH: the real check is driven end to end, offline, with the API's
answers supplied as scripts. Nothing here talks to a cluster.

Usage: uv run --script scripts/tests/test_server_dry_run.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
sys.path.insert(0, str(SCRIPTS))

SCRIPT = SCRIPTS / "server-dry-run.py"
PROGRAM = "server-dry-run"

# The exact #519 refusal, verbatim from the live webhook on 2026-12-05. A test that invents a
# tidier message proves nothing about the shape kubectl actually emits.
IMMUTABLE = (
    'The Database "pg-immich" is invalid: spec.cluster: Invalid value: '
    "cluster reference is immutable after creation"
)


def yaml_doc(**obj: object) -> str:
    import yaml

    return yaml.safe_dump(obj, sort_keys=False, explicit_start=True)


CLEAN_DOC = yaml_doc(apiVersion="v1", kind="ConfigMap", metadata={"name": "zz-probe", "namespace": "database"})
CIPHER_DOC = (
    "---\n"
    "apiVersion: ENC[AES256_GCM,data:Fx8=,iv:AAAA,tag:AAAA,type:str]\n"
    "kind: ENC[AES256_GCM,data:eGn8OVGq=,iv:AAAA,tag:AAAA,type:str]\n"
    "metadata:\n"
    "  name: ENC[AES256_GCM,data:gyq=,iv:AAAA,tag:AAAA,type:str]\n"
)


def fake_kubectl(dir: pathlib.Path, *, refuse: bool = False, dead: bool = False) -> str:
    """A `kubectl` that answers `version` and `apply --dry-run=server` the way the API would."""
    path = dir / "kubectl"
    if dead:
        body = "#!/bin/sh\n" "echo 'The connection to the server localhost:1 was refused' >&2\n" "exit 1\n"
    else:
        apply_branch = (
            f"echo '{IMMUTABLE}' >&2\nexit 1\n" if refuse else "cat >/dev/null\necho 'configmap/zz-probe configured (server dry run)'\n"
        )
        body = "#!/bin/sh\n" + textwrap.dedent(
            f"""\
            case "$1" in
              version) echo '{{"server":{{"major":"1"}}}}'; exit 0 ;;
              apply) {apply_branch} ;;
              *) exit 2 ;;
            esac
            """
        )
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


class ServerDryRunTest(unittest.TestCase):
    def run_stage(self, files: dict[str, str], **kubectl: object) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            renders = tmp / "rendered"
            renders.mkdir()
            for name, body in files.items():
                (renders / name).write_text(body)
            kubectl_path = fake_kubectl(tmp, **kubectl)  # type: ignore[arg-type]
            return subprocess.run(
                ["uv", "run", "--quiet", "--script", str(SCRIPT), str(renders), "--kubectl", kubectl_path],
                capture_output=True,
                text=True,
                timeout=120,
            )

    # ---- finding: the #519 class, exit 1, stdout clean ---------------------------

    def test_a_refused_object_is_exit_1_with_nothing_on_stdout(self):
        proc = self.run_stage({"001__cnpg-cluster.yaml": CLEAN_DOC}, refuse=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a refusal must not leak onto stdout")
        self.assertIn("immutable after creation", proc.stderr)
        self.assertIn("001__cnpg-cluster.yaml", proc.stderr, "the refusal must name its render (= its root)")

    # ---- skip: never an OK, always on stderr, exit 0 -----------------------------

    def test_no_cluster_is_a_skip_not_a_finding_and_not_an_ok(self):
        proc = self.run_stage({"001__x.yaml": CLEAN_DOC}, dead=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "", "a skip must not print OK")
        self.assertIn(f"{PROGRAM}: SKIP", proc.stderr)
        self.assertIn("no reachable cluster", proc.stderr)

    def test_no_kubectl_binary_is_a_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            renders = pathlib.Path(tmp)
            (renders / "001__x.yaml").write_text(CLEAN_DOC)
            proc = subprocess.run(
                ["uv", "run", "--quiet", "--script", str(SCRIPT), str(renders), "--kubectl", f"{tmp}/absent"],
                capture_output=True,
                text=True,
                timeout=120,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SKIP", proc.stderr)
        self.assertNotIn("OK", proc.stdout)

    def test_an_all_ciphertext_render_is_a_skip_never_an_ok(self):
        proc = self.run_stage({"001__secret.yaml": CIPHER_DOC})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "", "judging nothing is not a pass")
        self.assertIn("SKIP", proc.stderr)
        self.assertIn("ciphertext", proc.stderr)

    # ---- clean: ONE OK line, and it says what was and was not judged ------------

    def test_a_clean_render_is_one_ok_line_on_stdout_and_notes_go_to_stderr(self):
        proc = self.run_stage({"001__x.yaml": CLEAN_DOC})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)
        self.assertTrue(proc.stdout.startswith(f"{PROGRAM}: OK"), proc.stdout)
        self.assertIn("1 object(s)", proc.stdout)

    def test_a_partial_judgement_says_so_on_the_ok_line(self):
        """The load-bearing case: ciphertext docs were skipped, and the OK must admit it."""
        proc = self.run_stage({"001__x.yaml": CLEAN_DOC, "002__sops.yaml": CIPHER_DOC})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1 ciphertext skipped", proc.stdout, "an OK that hides a skip overstates itself")
        self.assertIn("002__sops.yaml", proc.stderr, "and names which render, on stderr")

    # ---- an empty render dir is never clean --------------------------------------

    def test_an_empty_directory_is_not_clean(self):
        proc = self.run_stage({})
        self.assertNotEqual(proc.stdout.strip(), f"{PROGRAM}: OK", "an empty read is never OK")
        self.assertEqual(proc.returncode, 2, "an empty read is could-not-look, never a finding about the cluster")
        self.assertEqual(proc.stdout, "")


if __name__ == "__main__":
    unittest.main()
