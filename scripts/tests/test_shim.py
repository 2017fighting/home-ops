#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Contract tests for the terraform shim — the one file that decides which credential terraform sees (#363).

THE SEAM. `scripts/bin/terraform` is a thin adapter over `scripts/tfgate.py shim`: it
decrypts the R2 state credential once via `read_r2_credentials`, resolves the real
binary via `_real_terraform`, maps the pair to `AWS_*`, and `exec`s it. So the whole
contract lives at ONE boundary — the process it launches — and the shim's five answers
can be asserted offline by putting a `sops` stub and a `terraform` stub on PATH
(sops-stub.py, terraform-stub.py beside this file). Nothing here needs a cluster, an age
key, or a provider download, which is why the suite can ride scripts/validate.sh.

THE FIVE ANSWERS, each naming its own cause (a caller has to tell them apart):

  1. the credential file is missing          -> exit 1, the path named
  2. the file cannot be decrypted            -> exit 1, "cannot decrypt"
  3. a credential key is missing or empty    -> exit 1, "missing or empty"
  4. another checkout's copy of THIS SHIM sits earlier on PATH
                                             -> it is SKIPPED, not exec'd; the answer above wins
  5. there is no real terraform on PATH      -> exit 1, "no real terraform on PATH"

WHY CASE 4 EXISTS, in its own words. The shim searches PATH for "the real terraform" and used to
skip only its OWN DIRECTORY. With a second checkout's `scripts/bin` earlier on PATH — a worktree,
or any shell that inherited a PATH — it exec'd that copy, which then read *that* checkout's
credential file and named *that* checkout in its error. Reproduced 2026-11-26 against a clone: the
message pointed at the wrong repository. So the fixture below gives checkout A a credential and
checkout B none, runs B's shim, and requires that B REFUSES: under the old logic A's shim answers
instead and the run succeeds, which is exactly the bug.

WHAT IS DELIBERATELY NOT HERE: that sops really decrypts, that terraform really runs, and whether
the decrypted pair is accepted by R2. This file judges the shim's decisions, not its dependencies'
correctness — a stubbed seam is the only way to assert an error path without inventing an age key
that cannot decrypt.

Usage: uv run --script scripts/tests/test_shim.py   (also a stage of scripts/validate.sh)
"""

import json
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
SHIM = SCRIPTS / "bin" / "terraform"
SOPS_STUB = HERE / "sops-stub.py"
TERRAFORM_STUB = HERE / "terraform-stub.py"

# The "system" half of the controlled PATH: a directory this fixture BUILDS, holding exactly
# the programs a shim run reaches through PATH and nothing else.
#
#   bash       what runs the shim at all — `#!/usr/bin/env bash` is a PATH lookup too
#   dirname    what `scripts/bin/terraform` itself shells out to
#   python3    what the shim adapter and the stubs run with
#
# It used to be the string "/usr/bin:/bin", with a comment asserting no terraform lived there.
# That is a claim about the HOST, and it is false on any machine with a distro terraform: the
# fifth answer's search found /usr/bin/terraform, exec'd it, and the case failed with "expected
# refusal, got 0" — a red gate that said nothing about the shim (#406). Naming the tools makes
# "no terraform on the system PATH" true by construction, on a laptop and in CI alike.
#
# Resolved from THIS process's PATH, which is the ambient one the suite was started with: a
# machine missing any of them cannot run the shim or its stubs at all, so that is the
# environment's failure and says so instead of masquerading as one of the five answers.
SYSTEM_TOOLS = ("bash", "dirname", "python3")


class ShimContract(unittest.TestCase):
    """Two throwaway checkouts of this repo (A and B) plus a stub directory, per case."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.stubs = self.install_stub(SOPS_STUB, "sops", self.root / "stubs")
        self.install_stub(TERRAFORM_STUB, "terraform", self.stubs)
        self.system = self.system_path()
        self.sops_log = self.root / "sops.log"
        self.tf_log = self.root / "terraform.log"
        self.repo_a = self.checkout("repo-a")
        self.repo_b = self.checkout("repo-b")

    # -- the tree ---------------------------------------------------------

    def system_path(self):
        """SYSTEM_TOOLS in a directory nothing else fills — never a directory the host owns."""
        missing = [tool for tool in SYSTEM_TOOLS if shutil.which(tool) is None]
        if missing:
            self.fail(
                f"this machine's PATH has no {', '.join(missing)}: a shim run needs "
                f"{', '.join(SYSTEM_TOOLS)}, so the shim cannot be tested here"
            )
        directory = self.root / "system-bin"
        directory.mkdir()
        for tool in SYSTEM_TOOLS:
            (directory / tool).symlink_to(shutil.which(tool))
        return directory

    def install_stub(self, source, name, directory):
        """Copy a stub onto a directory that will be a PATH entry, and return that directory."""
        directory.mkdir(parents=True, exist_ok=True)
        dest = directory / name
        shutil.copyfile(source, dest)
        dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return directory

    def checkout(self, name):
        """A directory shaped like this repo: scripts/bin/terraform, tfgate.py, tfread.py, and terraform/."""
        repo = self.root / name
        (repo / "scripts" / "bin").mkdir(parents=True)
        shutil.copyfile(SHIM, repo / "scripts" / "bin" / "terraform")
        (repo / "scripts" / "bin" / "terraform").chmod(0o755)
        for mod in ("tfgate.py", "tfread.py"):
            shutil.copyfile(SCRIPTS / mod, repo / "scripts" / mod)
        (repo / "terraform").mkdir()
        return repo

    # A decrypted sops document is a flat `KEY: value` mapping, and the stub reads it — so the
    # default fixture is a valid pair, and a case that wants different values says so.
    DEFAULT_DOCUMENT = "TF_BACKEND_ACCESS_KEY_ID: AK-DEFAULT\nTF_BACKEND_SECRET_ACCESS_KEY: SK-DEFAULT\n"

    def credential(self, repo, body=None):
        body = self.DEFAULT_DOCUMENT if body is None else body
        path = repo / "terraform" / "r2-credentials.sops.yaml"
        path.write_text(body, encoding="utf-8")
        return path

    # -- running it -------------------------------------------------------

    def run_shim(self, repo, path=None, sops_values=None, sops_fail=None):
        """Run `<repo>/scripts/bin/terraform version` with a controlled PATH and stubs."""
        env = {k: v for k, v in os.environ.items() if not k.startswith(("STUB_", "AWS_"))}
        env["PATH"] = path or f"{self.stubs}:{self.system}"
        env["STUB_SOPS_LOG"] = str(self.sops_log)
        env["STUB_TF_LOG"] = str(self.tf_log)
        if sops_values is not None:
            env["STUB_SOPS_VALUES"] = json.dumps(sops_values)
        if sops_fail is not None:
            env["STUB_SOPS_FAIL"] = sops_fail
        return subprocess.run(
            [str(repo / "scripts" / "bin" / "terraform"), "version"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def logged(self, log):
        if not pathlib.Path(log).exists():
            return []
        return [json.loads(line) for line in pathlib.Path(log).read_text(encoding="utf-8").splitlines() if line]

    def sops_calls(self):
        return self.logged(self.sops_log)

    def terraform_calls(self):
        return self.logged(self.tf_log)

    def assert_refused(self, result, needle):
        self.assertEqual(result.returncode, 1, f"expected refusal, got {result.returncode}: {result.stderr}")
        self.assertIn(needle, result.stderr)
        self.assertEqual(self.terraform_calls(), [], "terraform must not run when the credential is refused")

    # -- the PATH the cases run on ----------------------------------------

    def test_the_system_path_holds_the_named_tools_and_nothing_else(self):
        """What makes "no terraform on the system PATH" true rather than assumed (#406).

        The fifth answer is asserted from this directory, so it must contain exactly the
        programs that case needs — a file appearing beside them (a terraform symlink added to
        "make it work", a `/usr/bin` prefix creeping back in) silently re-answers the case.
        """
        self.assertEqual(sorted(entry.name for entry in self.system.iterdir()), sorted(SYSTEM_TOOLS))
        self.assertTrue(all(entry.is_symlink() for entry in self.system.iterdir()), "copies drift, links do not")

    # -- the five answers -------------------------------------------------

    def test_a_missing_credential_file_refuses_and_names_the_path(self):
        result = self.run_shim(self.repo_b)
        self.assert_refused(result, "is missing")
        self.assertIn(str(self.repo_b / "terraform" / "r2-credentials.sops.yaml"), result.stderr)
        self.assertEqual(self.sops_calls(), [], "nothing to decrypt, so sops must not be asked")

    def test_an_undecryptable_file_refuses(self):
        self.credential(self.repo_b)
        result = self.run_shim(self.repo_b, sops_fail="all")
        self.assert_refused(result, "cannot decrypt")
        self.assertIn("age key", result.stderr, "the message must say what to check")

    def test_a_value_that_decrypts_empty_refuses(self):
        self.credential(self.repo_b)
        result = self.run_shim(self.repo_b, sops_values={"TF_BACKEND_ACCESS_KEY_ID": ""})
        self.assert_refused(result, "missing or empty")

    def test_another_checkout_s_shim_earlier_on_path_is_skipped_not_exec_d(self):
        """The bug this suite exists for: A's copy must never answer for B's run.

        Both checkouts hold a credential, with DIFFERENT values, and A's bin is earlier on PATH
        than the stub. Under the directory-only lookup this shim used to have, B's shim exec'd
        A's copy: A read A's file, exported A's pair, and answered. So the assertion is not "it
        refused" but "the values that reached terraform are B's, and sops was asked about B's
        file only" — which is what the run was actually for.
        """
        self.credential(self.repo_a, "TF_BACKEND_ACCESS_KEY_ID: AK-FROM-A\nTF_BACKEND_SECRET_ACCESS_KEY: SK-FROM-A\n")
        creds_b = self.credential(
            self.repo_b, "TF_BACKEND_ACCESS_KEY_ID: AK-FROM-B\nTF_BACKEND_SECRET_ACCESS_KEY: SK-FROM-B\n"
        )
        path = f"{self.repo_a / 'scripts' / 'bin'}:{self.stubs}:{self.system}"
        result = self.run_shim(self.repo_b, path=path)
        self.assertEqual(result.returncode, 0, result.stderr)
        (call,) = self.terraform_calls()
        self.assertEqual(call["env"]["AWS_ACCESS_KEY_ID"], "AK-FROM-B", "A's shim answered for B's run")
        self.assertEqual(call["env"]["AWS_SECRET_ACCESS_KEY"], "SK-FROM-B", "A's shim answered for B's run")
        self.assertEqual([c["file"] for c in self.sops_calls()], [str(creds_b)], "A's file was read")

    def test_no_real_terraform_on_path_refuses(self):
        self.credential(self.repo_b)
        sops_only = self.install_stub(SOPS_STUB, "sops", self.root / "sops-only")
        result = self.run_shim(self.repo_b, path=f"{sops_only}:{self.system}")
        self.assert_refused(result, "no real terraform on PATH")

    # -- and the thing all five protect -----------------------------------

    def test_the_pair_is_mapped_into_terraforms_environment(self):
        """The happy path: the credential reaches the real binary as AWS_*, and nothing else does."""
        creds = self.credential(
            self.repo_b,
            "TF_BACKEND_ACCESS_KEY_ID: AK-FROM-THE-FILE\nTF_BACKEND_SECRET_ACCESS_KEY: SK-FROM-THE-FILE\n",
        )
        result = self.run_shim(self.repo_b)
        self.assertEqual(result.returncode, 0, result.stderr)
        (call,) = self.terraform_calls()
        self.assertEqual(call["argv"], ["version"])
        self.assertEqual(call["env"]["AWS_ACCESS_KEY_ID"], "AK-FROM-THE-FILE")
        self.assertEqual(call["env"]["AWS_SECRET_ACCESS_KEY"], "SK-FROM-THE-FILE")
        self.assertEqual([c["file"] for c in self.sops_calls()], [str(creds)])


if __name__ == "__main__":
    unittest.main()
