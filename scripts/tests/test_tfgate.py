#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Contract tests for `scripts/tfgate.py`, `scripts/tf-apply.sh`, and `scripts/tf-snapshot.sh` (offline).

Exercises the deep Terraform gate & R2 archive module across its real seams:
  * `read_backend`: `tfread`-backed parsing of `terraform { backend "s3" { ... } }`;
  * `read_sops_json`: single-pass `sops -d --output-type json` + non-empty & atomic-pair rules
    against `scripts/tests/sops-stub.py`;
  * `plan_has_non_exempt_delete`: fail-closed plan JSON destroy guard;
  * `run_snapshot` / `tf-snapshot.sh`: `curl --aws-sigv4` against an in-process S3 HTTP double
    (GET retry, 404 fail-fast, binary `sops -e`, lost PUT response HEAD recovery, 403 refusal,
    and post-upload `Content-Length` verification);
  * `run_apply` / `tf-apply.sh`: git cleanliness/ff-only remote, R2 preflight, `mise` version
    pin, mirror retry, plan/guard/prompt/apply through the real `scripts/bin/terraform` shim,
    and non-fatal snapshot post-check.

Usage: uv run --quiet --script scripts/tests/test_tfgate.py   (stage `validate:test-tfgate`)
"""

from __future__ import annotations

import datetime
import http.server
import io
import json
import os
import pathlib
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from contextlib import redirect_stdout

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
SHIM = SCRIPTS / "bin" / "terraform"
SOPS_STUB = HERE / "sops-stub.py"
APPLY_SH = SCRIPTS / "tf-apply.sh"
SNAPSHOT_SH = SCRIPTS / "tf-snapshot.sh"

sys.path.insert(0, str(SCRIPTS))
import tfgate  # noqa: E402

SYSTEM_TOOLS = ("bash", "cmp", "curl", "dirname", "git", "python3")

FAKE_TERRAFORM_PY = """#!/usr/bin/env python3
import json
import os
import pathlib
import sys

log_path = os.environ.get("TEST_TF_LOG")
if log_path:
    entry = {
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "env": {
            k: os.environ.get(k)
            for k in (
                "AWS_ACCESS_KEY_ID",
                "AWS_SECRET_ACCESS_KEY",
                "TF_VAR_ghcr_username",
                "TF_VAR_ghcr_token",
                "TF_VAR_dockerhub_username",
                "TF_VAR_dockerhub_token",
                "CLOUDFLARE_API_TOKEN",
                "TF_VAR_authelia_oidc_client_secret",
                "TF_CLI_CONFIG_FILE",
            )
            if k in os.environ
        },
    }
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

args = sys.argv[1:]
cmd = args[0] if args else ""
if cmd == "version":
    ver = os.environ.get("TEST_TF_VERSION", "1.17.2")
    print(f"Terraform v{ver}")
    raise SystemExit(0)
if cmd == "init":
    rc = int(os.environ.get("TEST_TF_INIT_RC", "0"))
    raise SystemExit(rc)
if cmd == "providers":
    raise SystemExit(0)
if cmd == "plan":
    for i, arg in enumerate(args):
        if arg.startswith("-out="):
            pathlib.Path(arg.partition("=")[2]).write_text("fake-plan", encoding="utf-8")
    raise SystemExit(int(os.environ.get("TEST_TF_PLAN_RC", "0")))
if cmd == "show":
    if os.environ.get("TEST_TF_SHOW_FAIL") == "1":
        raise SystemExit(1)
    print(os.environ.get("TEST_TF_PLAN_JSON", '{"resource_changes": []}'))
    raise SystemExit(0)
if cmd == "apply":
    raise SystemExit(int(os.environ.get("TEST_TF_APPLY_RC", "0")))
raise SystemExit(0)
"""

FAKE_MISE_PY = """#!/usr/bin/env python3
import os
import sys

args = sys.argv[1:]
if args[:2] == ["current", "terraform"]:
    print(os.environ.get("TEST_MISE_VERSION", "1.17.2"))
    raise SystemExit(0)
if args[:2] == ["run", "spegel-verify"]:
    raise SystemExit(int(os.environ.get("TEST_MISE_SPEGEL_RC", "0")))
raise SystemExit(1)
"""


class _S3State:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.requests: list[tuple[str, str]] = []
        self.get_failures = 0
        self.put_status: int | None = None
        self.drop_next_put_response = False
        self.head_override_size: int | None = None
        self.head_failures = 0


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _start_s3_double() -> tuple[_ThreadingHTTPServer, _S3State, int]:
    state = _S3State()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            state.requests.append(("GET", self.path))
            if state.get_failures > 0:
                state.get_failures -= 1
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = state.objects.get(self.path)
            if data is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_PUT(self) -> None:  # noqa: N802
            state.requests.append(("PUT", self.path))
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            if state.put_status is not None:
                self.send_response(state.put_status)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            state.objects[self.path] = body
            if state.drop_next_put_response:
                state.drop_next_put_response = False
                # Shut down the TCP socket immediately so curl sees transport loss right away.
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.connection.close()
                return
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self) -> None:  # noqa: N802
            state.requests.append(("HEAD", self.path))
            if state.head_failures > 0:
                state.head_failures -= 1
                self.connection.close()
                return
            data = state.objects.get(self.path)
            if data is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            reported = len(data) if state.head_override_size is None else state.head_override_size
            self.send_response(200)
            self.send_header("Content-Length", str(reported))
            self.end_headers()

    server = _ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state, server.server_address[1]


class BackendReaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = pathlib.Path(self.tmp.name) / "backend.tf"

    def test_reads_backend_ignoring_comments(self) -> None:
        self.path.write_text(
            '# terraform { backend "s3" { bucket = "wrong" } }\n'
            'terraform {\n'
            '  backend "s3" {\n'
            '    bucket = "home-ops-tfstate"\n'
            '    key    = "terraform/terraform.tfstate"\n'
            '    endpoints = {\n'
            '      s3 = "https://acct.r2.cloudflarestorage.com/"\n'
            '    }\n'
            '  }\n'
            '}\n',
            encoding="utf-8",
        )
        cfg = tfgate.read_backend(self.path)
        self.assertEqual(cfg.bucket, "home-ops-tfstate")
        self.assertEqual(cfg.key, "terraform/terraform.tfstate")
        self.assertEqual(cfg.endpoint, "https://acct.r2.cloudflarestorage.com")

    def test_missing_or_malformed_backend_raises_gate_error(self) -> None:
        with self.assertRaises(tfgate.GateError):
            tfgate.read_backend(self.path)

        self.path.write_text('terraform { backend "s3" { bucket = "b" } }\n', encoding="utf-8")
        with self.assertRaises(tfgate.GateError):
            tfgate.read_backend(self.path)

        self.path.write_text(
            'terraform {\n  backend "s3" {\n    bucket = "b"\n    key = "k"\n'
            '    endpoints = { s3 = "http://insecure.example.com" }\n  }\n}\n',
            encoding="utf-8",
        )
        with self.assertRaises(tfgate.GateError):
            tfgate.read_backend(self.path)


class SopsJsonReaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        sops_dest = self.stubs / "sops"
        shutil.copyfile(SOPS_STUB, sops_dest)
        sops_dest.chmod(0o755)
        self.log = self.root / "sops.log"
        self.env = {
            **os.environ,
            "PATH": f"{self.stubs}:{os.environ.get('PATH', '')}",
            "STUB_SOPS_LOG": str(self.log),
        }

    def test_single_pass_json_and_empty_value_rejected(self) -> None:
        creds = self.root / "r2-credentials.sops.yaml"
        creds.write_text(
            "TF_BACKEND_ACCESS_KEY_ID: ak\nTF_BACKEND_SECRET_ACCESS_KEY: sk\n",
            encoding="utf-8",
        )
        data = tfgate.read_sops_json(
            creds,
            ("TF_BACKEND_ACCESS_KEY_ID", "TF_BACKEND_SECRET_ACCESS_KEY"),
            env=self.env,
        )
        self.assertEqual(data["TF_BACKEND_ACCESS_KEY_ID"], "ak")
        calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["mode"], "json")

        creds.write_text(
            "TF_BACKEND_ACCESS_KEY_ID: \nTF_BACKEND_SECRET_ACCESS_KEY: sk\n",
            encoding="utf-8",
        )
        with self.assertRaises(tfgate.GateError) as err:
            tfgate.read_sops_json(
                creds,
                ("TF_BACKEND_ACCESS_KEY_ID", "TF_BACKEND_SECRET_ACCESS_KEY"),
                env=self.env,
            )
        self.assertIn("TF_BACKEND_ACCESS_KEY_ID", str(err.exception))

    def test_optional_dockerhub_pair_must_be_both_or_neither(self) -> None:
        reg = self.root / "registry.sops.yaml"
        reg.write_text("GHCR_USERNAME: u\nGHCR_TOKEN: t\nDOCKERHUB_TOKEN: dt\n", encoding="utf-8")
        with self.assertRaises(tfgate.GateError) as err:
            tfgate.read_sops_json(
                reg,
                ("GHCR_USERNAME", "GHCR_TOKEN"),
                optional_pairs=(("DOCKERHUB_USERNAME", "DOCKERHUB_TOKEN"),),
                env=self.env,
            )
        self.assertIn("ADR-0029", str(err.exception))


class DestroyGuardTest(unittest.TestCase):
    def test_exempt_vs_non_exempt_and_invalid_json(self) -> None:
        exempt = frozenset({"proxmox_download_file"})
        self.assertFalse(tfgate.plan_has_non_exempt_delete('{"resource_changes": []}', exempt))
        self.assertFalse(
            tfgate.plan_has_non_exempt_delete(
                json.dumps(
                    {
                        "resource_changes": [
                            {"type": "proxmox_download_file", "change": {"actions": ["delete", "create"]}}
                        ]
                    }
                ),
                exempt,
            )
        )
        self.assertTrue(
            tfgate.plan_has_non_exempt_delete(
                json.dumps(
                    {
                        "resource_changes": [
                            {"type": "proxmox_virtual_environment_vm", "change": {"actions": ["delete"]}}
                        ]
                    }
                ),
                exempt,
            )
        )
        with self.assertRaises(tfgate.GateError):
            tfgate.plan_has_non_exempt_delete("{not-json", exempt)


class _RepoFixtureMixin:
    def _build_env(self, root: pathlib.Path, *, tf_log: pathlib.Path, sops_log: pathlib.Path) -> dict[str, str]:
        sys_bin = root / "sys-bin"
        sys_bin.mkdir(exist_ok=True)
        for tool in SYSTEM_TOOLS:
            found = shutil.which(tool)
            assert found is not None, f"missing required tool {tool}"
            link = sys_bin / tool
            if not link.exists():
                link.symlink_to(found)

        stubs = root / "stubs"
        stubs.mkdir(exist_ok=True)
        sops_dest = stubs / "sops"
        shutil.copyfile(SOPS_STUB, sops_dest)
        sops_dest.chmod(0o755)

        tf_dest = stubs / "terraform"
        tf_dest.write_text(FAKE_TERRAFORM_PY, encoding="utf-8")
        tf_dest.chmod(0o755)

        mise_dest = stubs / "mise"
        mise_dest.write_text(FAKE_MISE_PY, encoding="utf-8")
        mise_dest.chmod(0o755)

        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("STUB_", "AWS_", "TEST_TF_", "TEST_MISE_", "TF_VAR_", "TF_SNAPSHOT_", "GIT_"))
            and k != "CLOUDFLARE_API_TOKEN"
        }
        env["PATH"] = f"{stubs}:{sys_bin}"
        env["STUB_SOPS_LOG"] = str(sops_log)
        env["TEST_TF_LOG"] = str(tf_log)
        env["GIT_AUTHOR_NAME"] = "Test"
        env["GIT_AUTHOR_EMAIL"] = "test@example.com"
        env["GIT_COMMITTER_NAME"] = "Test"
        env["GIT_COMMITTER_EMAIL"] = "test@example.com"
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        env["GIT_CONFIG_SYSTEM"] = "/dev/null"
        return env

    def _populate_repo(self, repo: pathlib.Path, port: int) -> None:
        (repo / "scripts" / "bin").mkdir(parents=True)
        shutil.copyfile(SHIM, repo / "scripts" / "bin" / "terraform")
        (repo / "scripts" / "bin" / "terraform").chmod(0o755)
        for name in ("tfgate.py", "tfread.py"):
            shutil.copyfile(SCRIPTS / name, repo / "scripts" / name)
        shutil.copyfile(APPLY_SH, repo / "scripts" / "tf-apply.sh")
        (repo / "scripts" / "tf-apply.sh").chmod(0o755)
        shutil.copyfile(SNAPSHOT_SH, repo / "scripts" / "tf-snapshot.sh")
        (repo / "scripts" / "tf-snapshot.sh").chmod(0o755)

        (repo / ".sops.yaml").write_text(
            "creation_rules:\n  - path_regex: '\\.sops\\.yaml$'\n    age: age1testrecipient000000000000000000000000000\n",
            encoding="utf-8",
        )
        (repo / "terraform" / "cloudflare").mkdir(parents=True)
        (repo / "terraform" / "r2-credentials.sops.yaml").write_text(
            "TF_BACKEND_ACCESS_KEY_ID: ak-test\nTF_BACKEND_SECRET_ACCESS_KEY: sk-test\n",
            encoding="utf-8",
        )
        (repo / "terraform" / "registry-credentials.sops.yaml").write_text(
            "GHCR_USERNAME: ghcr-u\nGHCR_TOKEN: ghcr-t\n",
            encoding="utf-8",
        )
        (repo / "terraform" / "cloudflare" / "secrets.sops.yaml").write_text(
            "CLOUDFLARE_API_TOKEN: cf-tok\nTF_VAR_authelia_oidc_client_secret: oidc-sec\n",
            encoding="utf-8",
        )
        (repo / "terraform" / "backend.tf").write_text(
            f'terraform {{\n  backend "s3" {{\n    bucket = "home-ops-tfstate"\n'
            f'    key = "terraform/terraform.tfstate"\n'
            f'    endpoints = {{ s3 = "http://127.0.0.1:{port}" }}\n  }}\n}}\n',
            encoding="utf-8",
        )
        (repo / "terraform" / "cloudflare" / "backend.tf").write_text(
            f'terraform {{\n  backend "s3" {{\n    bucket = "home-ops-tfstate"\n'
            f'    key = "terraform/cloudflare/terraform.tfstate"\n'
            f'    endpoints = {{ s3 = "http://127.0.0.1:{port}" }}\n  }}\n}}\n',
            encoding="utf-8",
        )


class SnapshotContractTest(_RepoFixtureMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.server, self.s3, self.port = _start_s3_double()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self._populate_repo(self.repo, self.port)
        self.tf_log = self.root / "tf.log"
        self.sops_log = self.root / "sops.log"
        self.env = self._build_env(self.root, tf_log=self.tf_log, sops_log=self.sops_log)
        self.s3.objects["/home-ops-tfstate/terraform/terraform.tfstate"] = b'{"version":4,"serial":7}'
        self.s3.objects["/home-ops-tfstate/terraform/cloudflare/terraform.tfstate"] = b'{"version":4,"serial":3}'

    def test_snapshot_wrapper_happy_path_and_cloudflare_slug(self) -> None:
        proc = subprocess.run(
            ["bash", str(self.repo / "scripts" / "tf-snapshot.sh"), "terraform/cloudflare"],
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("pushed archive/terraform-cloudflare-", proc.stdout)
        archived = [k for k in self.s3.objects if k.startswith("/home-ops-tfstate/archive/terraform-cloudflare-")]
        self.assertEqual(len(archived), 1)
        self.assertTrue(self.s3.objects[archived[0]].startswith(b"SOPS-AGE:age1testrecipient"))

    def test_bucket_override_and_404_fails_fast(self) -> None:
        env = {**self.env, "TF_SNAPSHOT_BUCKET": "other-bucket"}
        with self.assertRaises(tfgate.GateError) as err:
            tfgate.run_snapshot(self.repo, "terraform", environ=env, sleep_fn=lambda _: None)
        self.assertIn("no state object at other-bucket/terraform/terraform.tfstate", str(err.exception))
        self.assertEqual(self.s3.requests, [("GET", "/other-bucket/terraform/terraform.tfstate")])

    def test_transient_get_error_and_lost_put_response_recover_via_head(self) -> None:
        self.s3.get_failures = 1
        self.s3.drop_next_put_response = True

        def fixed_now():
            return datetime.datetime(2026, 12, 2, 12, 0, 0, tzinfo=datetime.timezone.utc)

        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = tfgate.run_snapshot(
                self.repo,
                "terraform",
                environ=self.env,
                sleep_fn=lambda _: None,
                now_fn=fixed_now,
            )
        self.assertEqual(rc, 0)
        self.assertIn("WARNING the upload response was lost", err.getvalue())
        self.assertIn("pushed archive/terraform-20261202T120000Z.tfstate.age", out.getvalue())
        puts = [req for req in self.s3.requests if req[0] == "PUT"]
        self.assertEqual(len(puts), 1, "lost response recovered via HEAD must not re-PUT")

    def test_403_on_put_and_size_mismatch_refuse(self) -> None:
        self.s3.put_status = 403
        with self.assertRaises(tfgate.GateError) as err:
            tfgate.run_snapshot(self.repo, "terraform", environ=self.env, sleep_fn=lambda _: None)
        self.assertIn("HTTP 403", str(err.exception))

        self.s3.put_status = None
        self.s3.head_override_size = 1
        with self.assertRaises(tfgate.GateError) as err2:
            tfgate.run_snapshot(self.repo, "terraform", environ=self.env, sleep_fn=lambda _: None)
        self.assertIn("reads back as 1 bytes", str(err2.exception))


class ApplyGateContractTest(_RepoFixtureMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.server, self.s3, self.port = _start_s3_double()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.s3.objects["/home-ops-tfstate/terraform/terraform.tfstate"] = b'{"version":4,"serial":1}'
        self.s3.objects["/home-ops-tfstate/terraform/cloudflare/terraform.tfstate"] = b'{"version":4,"serial":1}'

        self.tf_log = self.root / "tf.log"
        self.sops_log = self.root / "sops.log"
        self.env = self._build_env(self.root, tf_log=self.tf_log, sops_log=self.sops_log)
        self.env.update(
            {
                "PROXMOX_VE_ENDPOINT": "https://pve.local:8006",
                "PROXMOX_VE_API_TOKEN": "tok",
                "PROXMOX_VE_INSECURE": "true",
            }
        )

        self.remote = self.root / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", str(self.remote)], check=True, env=self.env)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._populate_repo(self.repo, self.port)
        subprocess.run(["git", "-C", str(self.repo), "init", "-q", "-b", "main"], check=True, env=self.env)
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True, env=self.env)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True, env=self.env)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(self.remote)], check=True, env=self.env)
        subprocess.run(["git", "-C", str(self.repo), "push", "-q", "-u", "origin", "main"], check=True, env=self.env)

    def _tf_calls(self) -> list[dict]:
        if not self.tf_log.exists():
            return []
        return [json.loads(line) for line in self.tf_log.read_text(encoding="utf-8").splitlines() if line]

    def test_dirty_worktree_refuses_before_terraform(self) -> None:
        (self.repo / "dirty.txt").write_text("x", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "dirty.txt"], check=True, env=self.env)
        with self.assertRaises(tfgate.GateError) as err:
            tfgate.run_apply(self.repo, "terraform", environ=self.env, sleep_fn=lambda _: None)
        self.assertIn("dirty worktree", str(err.exception))
        self.assertEqual(self._tf_calls(), [])

    def test_empty_r2_key_refuses_at_preflight(self) -> None:
        env = {**self.env, "STUB_SOPS_VALUES": json.dumps({"TF_BACKEND_ACCESS_KEY_ID": ""})}
        with self.assertRaises(tfgate.GateError) as err:
            tfgate.run_apply(self.repo, "terraform", environ=env, sleep_fn=lambda _: None)
        self.assertIn("TF_BACKEND_ACCESS_KEY_ID", str(err.exception))
        self.assertEqual(self._tf_calls(), [])

    def test_version_mismatch_refuses(self) -> None:
        env = {**self.env, "TEST_TF_VERSION": "1.16.0", "TEST_MISE_VERSION": "1.17.2"}
        with self.assertRaises(tfgate.GateError) as err:
            tfgate.run_apply(self.repo, "terraform", environ=env, sleep_fn=lambda _: None)
        self.assertIn("mise pins 1.17.2", str(err.exception))

    def test_plan_no_changes_exits_0_without_apply(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            rc = tfgate.run_apply(self.repo, "terraform", environ=self.env, sleep_fn=lambda _: None)
        self.assertEqual(rc, 0)
        self.assertIn("tf-apply: no changes.", out.getvalue())
        self.assertFalse(any(c["argv"][0] == "apply" for c in self._tf_calls()))

    def test_destroy_guard_blocks_non_exempt_and_allows_exempt_then_aborts_on_n(self) -> None:
        plan_json = json.dumps(
            {"resource_changes": [{"type": "talos_machine_configuration", "change": {"actions": ["delete"]}}]}
        )
        env = {**self.env, "TEST_TF_PLAN_RC": "2", "TEST_TF_PLAN_JSON": plan_json}
        err = io.StringIO()
        with redirect_stderr(err):
            rc = tfgate.run_apply(self.repo, "terraform", environ=env, sleep_fn=lambda _: None)
        self.assertEqual(rc, 1)
        self.assertIn("destroys or replaces", err.getvalue())
        self.assertFalse((self.repo / "terraform" / "tfplan").exists())

        exempt_json = json.dumps(
            {"resource_changes": [{"type": "proxmox_download_file", "change": {"actions": ["delete", "create"]}}]}
        )
        env2 = {**self.env, "TEST_TF_PLAN_RC": "2", "TEST_TF_PLAN_JSON": exempt_json}
        out = io.StringIO()
        with redirect_stdout(out):
            rc2 = tfgate.run_apply(
                self.repo,
                "terraform",
                environ=env2,
                input_fn=lambda _p: "n",
                sleep_fn=lambda _: None,
            )
        self.assertEqual(rc2, 1)
        self.assertIn("tf-apply: aborted.", out.getvalue())

    def test_happy_apply_injects_shim_and_provider_env_and_warns_if_snapshot_fails(self) -> None:
        env = {**self.env, "TEST_TF_PLAN_RC": "2"}
        self.s3.put_status = 403  # snapshot fails, apply must still succeed with warning
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = tfgate.run_apply(
                self.repo,
                "terraform",
                environ=env,
                input_fn=lambda _p: "y",
                sleep_fn=lambda _: None,
            )
        self.assertEqual(rc, 0)
        self.assertIn("WARNING snapshot failed", err.getvalue())
        apply_calls = [c for c in self._tf_calls() if c["argv"][0] == "apply"]
        self.assertEqual(len(apply_calls), 1)
        self.assertEqual(apply_calls[0]["env"]["AWS_ACCESS_KEY_ID"], "ak-test")
        self.assertEqual(apply_calls[0]["env"]["TF_VAR_ghcr_token"], "ghcr-t")
        self.assertFalse((self.repo / "terraform" / "tfplan").exists())

    def test_cloudflare_apply_wrapper_injects_edge_creds_and_archives_snapshot(self) -> None:
        env = {**self.env, "TEST_TF_PLAN_RC": "2"}
        proc = subprocess.run(
            ["bash", str(self.repo / "scripts" / "tf-apply.sh"), "terraform/cloudflare"],
            input="y\n",
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        apply_calls = [c for c in self._tf_calls() if c["argv"][0] == "apply"]
        self.assertEqual(len(apply_calls), 1)
        self.assertEqual(apply_calls[0]["env"]["CLOUDFLARE_API_TOKEN"], "cf-tok")
        self.assertEqual(apply_calls[0]["env"]["TF_VAR_authelia_oidc_client_secret"], "oidc-sec")
        archived = [k for k in self.s3.objects if k.startswith("/home-ops-tfstate/archive/terraform-cloudflare-")]
        self.assertEqual(len(archived), 1)


if __name__ == "__main__":
    unittest.main()
