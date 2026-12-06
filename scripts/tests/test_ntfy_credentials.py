"""ntfy-credentials-check: ntfy's own parsers, applied to what is committed (#355, ADR-0043).

The member that joined the family on 2026-12-02 because it needed no cluster, no credential and no
environment to be judged — so its rules are asserted as DATA and its reads through one stubbed
seam. Three layers:

  * the JUDGEMENT (`problems`), which is pure: a username, a token, a bcrypt hash and an ACL table
    checked against ntfy's real regexes and costs, copied here with their source line. A credential
    ntfy's own startup parsers reject takes the server down, and it happened (2026-11-25, a token one
    character too long, ~20 minutes of outage, `validate.sh` green).
  * the `SKIP` answer, which is not a pass: no age key on this machine prints one STDERR line and
    exits 0, so `ntfy-credentials-check` can ride the pre-push hook where CI has no key.
  * the READ, `git show HEAD:<file>` piped into `sops -d` with `GIT_*` poisoned exactly as a hook
    poisons it — the subject is what is being pushed, not what is on the disk.

The shared harness — the contract, the stubs, the fixtures — is `scripts/tests/auditharness.py`.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

from auditharness import (  # noqa: E402
    NTFY,
    TESTS_DIR,
    hermetic_git_env,
    in_process,
    load_ntfy,
)
import audit_common  # noqa: E402

SOPS_STUB = os.path.join(TESTS_DIR, "sops-stub.py")


class NtfyCredentialsTest(unittest.TestCase):
    """Deep-seam and CLI contract tests for `ntfy-credentials-check.py` (ADR-0043).

    Tests the pure judgement (`judge` / `render`), PyYAML `read_access_from_yaml`, and the real
    `git show HEAD:` + `sops -d` + poisoned `GIT_*` hook seam using a temp git checkout and
    `scripts/tests/sops-stub.py`.
    """

    HASH = "$2a$10$" + "a" * 53

    def setUp(self):
        self.ntfy = load_ntfy()

    def secret(self, **overrides) -> dict:
        data = {
            "NTFY_AUTH_USERS": f"publisher:{self.HASH}:user",
            "NTFY_AUTH_TOKENS": "publisher:tk_" + "b" * 29,
        }
        data.update(overrides)
        return data

    def make_ntfy_repo(
        self,
        access_yaml: str = '  NTFY_AUTH_ACCESS: "publisher:alerts:write-only"\n',
        commit: bool = True,
    ) -> pathlib.Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = pathlib.Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True, env=hermetic_git_env())
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
            check=True,
            capture_output=True,
            env=hermetic_git_env(),
        )
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.name", "Test"],
            check=True,
            capture_output=True,
            env=hermetic_git_env(),
        )
        ntfy_dir = repo / "apps/ntfy"
        ntfy_dir.mkdir(parents=True)
        (ntfy_dir / "configmap.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: ntfy-env\ndata:\n" + access_yaml,
            encoding="utf-8",
        )
        (ntfy_dir / "ntfy-secret.sops.yaml").write_text(
            "apiVersion: v1\nkind: Secret\nstringData:\n  NTFY_AUTH_USERS: enc\n",
            encoding="utf-8",
        )
        if commit:
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True, env=hermetic_git_env())
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-q", "-m", "init"],
                check=True,
                capture_output=True,
                env=hermetic_git_env(),
            )
        return repo

    def run_cli_repo(
        self,
        repo: pathlib.Path,
        *,
        sops_values: dict | None = None,
        sops_fail: str | None = None,
        with_age_key: bool = True,
        with_sops: bool = True,
        poison_git_env: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        bindir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, bindir, True)
        fake_home = bindir / "home"
        fake_home.mkdir()

        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "STUB_SOPS_", "SOPS_"))}
        if with_sops:
            sops_bin = bindir / "sops"
            shutil.copy(SOPS_STUB, sops_bin)
            sops_bin.chmod(0o755)
            # The stub is `#!/usr/bin/env python3` and the kernel runs it, so this PATH needs an
            # interpreter of its own — the suite's, not whatever the host has (#537: mise
            # installs none). Only in this branch: the no-sops case deliberately exposes `git`
            # alone, and that case never reaches the stub.
            (bindir / "python3").symlink_to(sys.executable)
            env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
        else:
            # Expose only `git` on PATH so a system-installed `/usr/bin/sops` never masks
            # the missing-sops error path.
            real_git = shutil.which("git")
            if real_git is None:
                self.skipTest("git not found in PATH")
            (bindir / "git").symlink_to(real_git)
            env["PATH"] = str(bindir)
        env["HOME"] = str(fake_home)
        if with_age_key:
            key_file = bindir / "age.key"
            key_file.write_text("AGE-SECRET-KEY-TEST\n", encoding="utf-8")
            env["SOPS_AGE_KEY_FILE"] = str(key_file)
        if sops_values is not None:
            env["STUB_SOPS_VALUES"] = json.dumps(sops_values)
        if sops_fail is not None:
            env["STUB_SOPS_FAIL"] = sops_fail
        if poison_git_env:
            # Simulate `git push` hook env vars pointing elsewhere.
            env["GIT_DIR"] = str(bindir / "wrong-hook.git")
            env["GIT_WORK_TREE"] = str(bindir / "wrong-worktree")
            env["GIT_INDEX_FILE"] = str(bindir / "wrong-index")

        return subprocess.run(
            [sys.executable, NTFY, "--repo", str(repo)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    # -- the judgement, over two literals ----------------------------------

    def test_a_good_secret_has_no_problems(self):
        assessed = self.ntfy.judge(self.secret(), "publisher:alerts:write-only")
        self.assertEqual(assessed.problems, ())
        self.assertEqual(assessed.users, {"publisher": "user"})
        outcome = self.ntfy.render(assessed)
        self.assertEqual(outcome.status, audit_common.Status.CLEAN)
        self.assertEqual(outcome.ok_line, "OK (1 users match ntfy's startup rules)")

        users, found = self.ntfy.problems(self.secret(), "publisher:alerts:write-only")
        self.assertEqual(found, [])
        self.assertEqual(users, {"publisher": "user"})

    def test_a_token_one_character_too_long_is_named(self):
        """The 2026-11-25 outage: `tk_` + 30 was generated where ntfy wants `tk_` + 29."""
        assessed = self.ntfy.judge(
            self.secret(NTFY_AUTH_TOKENS="publisher:tk_" + "b" * 30), ""
        )
        self.assertEqual(len(assessed.problems), 1, assessed.problems)
        self.assertIn("NTFY_AUTH_TOKENS", assessed.problems[0])
        self.assertIn("exactly 32", assessed.problems[0])
        outcome = self.ntfy.render(assessed)
        self.assertEqual(outcome.status, audit_common.Status.FOUND)
        self.assertIn("FAIL — ntfy would refuse to start on this:", outcome.summary)

    def test_both_texts_are_judged_in_one_call(self):
        """A case that had to call three functions would not pin the ordering contract."""
        assessed = self.ntfy.judge(
            self.secret(), "publisher:alerts:write-only,publisher:bad topic!:rw"
        )
        self.assertEqual(len(assessed.problems), 1, assessed.problems)
        self.assertIn("topic pattern", assessed.problems[0])

    def test_a_broken_users_table_is_the_whole_answer(self):
        """Tokens and access are checked AGAINST it, so its failure short-circuits the judgement."""
        assessed = self.ntfy.judge(
            self.secret(NTFY_AUTH_USERS="publisher:not-a-bcrypt-hash:user"), "publisher:alerts:rw"
        )
        self.assertEqual(assessed.users, {})
        self.assertEqual(len(assessed.problems), 1, assessed.problems)
        self.assertIn("bcrypt", assessed.problems[0])

    # -- YAML ConfigMap parsing --------------------------------------------

    def test_read_access_from_yaml_handles_yaml_forms_and_errors(self):
        single_quoted = (
            "kind: ConfigMap\ndata:\n    NTFY_AUTH_ACCESS: 'publisher:alerts:ro' # comment\n"
        )
        self.assertEqual(self.ntfy.read_access_from_yaml(single_quoted), "publisher:alerts:ro")

        folded = (
            "kind: ConfigMap\ndata:\n  NTFY_AUTH_ACCESS: >-\n    publisher:alerts:wo\n"
        )
        self.assertEqual(self.ntfy.read_access_from_yaml(folded), "publisher:alerts:wo")

        empty = "kind: ConfigMap\ndata:\n  NTFY_AUTH_ACCESS: null\n"
        self.assertEqual(self.ntfy.read_access_from_yaml(empty), "")

        with self.assertRaises(audit_common.AuditError):
            self.ntfy.read_access_from_yaml("kind: ConfigMap\ndata:\n  OTHER: value\n")
        with self.assertRaises(audit_common.AuditError):
            self.ntfy.read_access_from_yaml("kind: ConfigMap\ndata:\n  NTFY_AUTH_ACCESS: [a, b]\n")
        with self.assertRaises(audit_common.AuditError):
            self.ntfy.read_access_from_yaml("not: [valid: yaml")

    # -- real git HEAD: + sops-stub + hook isolation -----------------------

    def test_cli_reads_committed_head_under_poisoned_git_hook_env_and_passes(self):
        repo = self.make_ntfy_repo(
            access_yaml="  NTFY_AUTH_ACCESS: >-\n    publisher:alerts:wo\n"
        )
        # Dirty uncommitted worktree must be ignored; only HEAD: is checked before push.
        (repo / "apps/ntfy/configmap.yaml").write_text(
            'apiVersion: v1\nkind: ConfigMap\ndata:\n  NTFY_AUTH_ACCESS: "unknown:topic:rw"\n',
            encoding="utf-8",
        )

        proc = self.run_cli_repo(
            repo, sops_values={"stringData": self.secret()}, poison_git_env=True
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout,
            "ntfy-credentials-check: OK (1 users match ntfy's startup rules)\n",
        )
        self.assertEqual(proc.stderr, "")

    def run_in_process(
        self,
        *,
        secret: dict | None = None,
        access_yaml: str = '  NTFY_AUTH_ACCESS: "publisher:alerts:write-only"\n',
        sops_rc: int = 0,
        sops_stderr: bytes = b"",
        sops_stdout: bytes | None = None,
        with_age_key: bool = True,
        with_sops: bool = True,
        secret_exists: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        payload = {"stringData": self.secret()} if secret is None else {"stringData": secret}
        cm_bytes = (
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: ntfy-env\ndata:\n" + access_yaml
        ).encode("utf-8")

        def fake_read_blob(_repo: pathlib.Path, rev_path: str) -> bytes:
            if rev_path == "HEAD:apps/ntfy/configmap.yaml":
                return cm_bytes
            return b"apiVersion: v1\nkind: Secret\n"

        def fake_run_sops(_blob: bytes) -> tuple[int, bytes, bytes]:
            if not with_sops:
                raise audit_common.AuditError("sops is not installed (mise install provides it)")
            raw_out = json.dumps(payload).encode("utf-8") if sops_stdout is None else sops_stdout
            return sops_rc, raw_out, sops_stderr

        with in_process() as (out, err):
            rc = audit_common.run_cli(
                self.ntfy.PROGRAM,
                lambda: self.ntfy.main(
                    pathlib.Path("/repo"),
                    read_blob=fake_read_blob,
                    run_sops=fake_run_sops,
                    has_age_key=lambda: with_age_key,
                    secret_exists=secret_exists,
                ),
            )
        return subprocess.CompletedProcess(
            args=[NTFY],
            returncode=rc,
            stdout=out.getvalue(),
            stderr=err.getvalue(),
        )

    def test_cli_reports_bad_committed_credential_via_port_with_exit_1(self):
        proc = self.run_in_process(
            secret=self.secret(NTFY_AUTH_TOKENS="publisher:tk_" + "b" * 30),
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("FAIL — ntfy would refuse to start on this:", proc.stderr)
        self.assertIn("exactly 32", proc.stderr)
        self.assertIn("parseTokens rejects the WHOLE list", proc.stderr)

    def test_cli_exits_2_on_sops_failure_or_missing_binary(self):
        failed = self.run_in_process(sops_rc=1, sops_stderr=b"Failed to get the data key")
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertEqual(failed.stdout, "")
        self.assertIn("sops could not decrypt", failed.stderr)
        self.assertNotIn("would refuse to start", failed.stderr)

        bad_json = self.run_in_process(sops_stdout=b"not-json")
        self.assertEqual(bad_json.returncode, 2, bad_json.stderr)
        self.assertIn("not a Secret with stringData", bad_json.stderr)

        missing = self.run_in_process(with_sops=False)
        self.assertEqual(missing.returncode, 2, missing.stderr)
        self.assertEqual(missing.stdout, "")
        self.assertIn("sops is not installed", missing.stderr)

    def test_cli_skips_cleanly_without_age_key_or_checkout_file(self):
        no_key = self.run_in_process(with_age_key=False)
        self.assertEqual(no_key.returncode, 0, no_key.stderr)
        self.assertEqual(no_key.stdout, "")
        self.assertIn("SKIP (no age key on this machine", no_key.stderr)

        no_file = self.run_in_process(with_age_key=True, secret_exists=False)
        self.assertEqual(no_file.returncode, 0, no_file.stderr)
        self.assertEqual(no_file.stdout, "")
        self.assertIn("SKIP (apps/ntfy is not in this checkout)", no_file.stderr)


if __name__ == "__main__":
    unittest.main()
