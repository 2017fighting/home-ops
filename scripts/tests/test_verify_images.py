"""Contract tests for `scripts/verify-images.py` (offline, stage `validate:test-verify-images`).

Exercises both the pure planning/verification seams in-process and the full CLI contract
(`0`/`1`/`2` exit codes, stdout/stderr separation, retries, heartbeat + watchdog timeout,
and multi-minor HTTP stepping) against self-contained `kubectl`/`talosctl` stubs and a local
HTTP double.
"""

from __future__ import annotations

import http.server
import importlib.util
import io
import json
import os
import pathlib
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent
REPO = SCRIPTS_DIR.parent
SCRIPT_PATH = SCRIPTS_DIR / "verify-images.py"
NODES_FIXTURE = TESTS_DIR / "fixtures" / "nodes.json"

sys.path.insert(0, str(SCRIPTS_DIR))
import audit_common  # noqa: E402


def _load_verify_images():
    spec = importlib.util.spec_from_file_location("verify_images", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["verify_images"] = mod
    spec.loader.exec_module(mod)
    return mod


vi = _load_verify_images()

BASE_ID = "a" * 64
NVIDIA_ID = "b" * 64


def _write_tf_repo(
    root: pathlib.Path,
    *,
    tpl_id: str = BASE_ID,
    main_id: str = NVIDIA_ID,
    output_id: str = BASE_ID,
) -> pathlib.Path:
    tf_dir = root / "terraform"
    tf_dir.mkdir(parents=True, exist_ok=True)
    (tf_dir / "control-plane.yaml.tpl").write_text(
        "---\napiVersion: v1alpha1\nkind: UnattendedInstallConfig\ninstaller:\n"
        f"  # old comment factory.talos.dev/installer/{'c' * 64}:v1.0.0\n"
        f"  image: factory.talos.dev/installer/{tpl_id}:${{talos_version}}\n",
        encoding="utf-8",
    )
    (tf_dir / "main.tf").write_text(
        "locals {\n"
        f'  # commented: factory.talos.dev/installer/{"d" * 64}:${{var.talos_version}}\n'
        "  nvidia_patch = <<-EOT\n"
        "apiVersion: v1alpha1\n"
        "kind: UnattendedInstallConfig\n"
        "installer:\n"
        f"  image: factory.talos.dev/installer/{main_id}:${{var.talos_version}}\n"
        "EOT\n"
        "}\n",
        encoding="utf-8",
    )
    (tf_dir / "outputs.tf").write_text(
        'output "talos_schematic_id" {\n'
        '  description = "base schematic"\n'
        f'  value       = "{output_id}"\n'
        "}\n",
        encoding="utf-8",
    )
    return root


def _bundle_text(k8s_ver: str, etcd_ver: str = "v3.7.0") -> str:
    return "\n".join(
        [
            "ghcr.io/siderolabs/flannel:v0.28.5",
            "registry.k8s.io/coredns/coredns:v1.14.2",
            f"registry.k8s.io/etcd:{etcd_ver}",
            "registry.k8s.io/pause:3.10.1",
            f"registry.k8s.io/kube-apiserver:{k8s_ver}",
            f"registry.k8s.io/kube-controller-manager:{k8s_ver}",
            f"registry.k8s.io/kube-scheduler:{k8s_ver}",
            f"registry.k8s.io/kube-proxy:{k8s_ver}",
            f"ghcr.io/siderolabs/kubelet:{k8s_ver}",
        ]
    )


class _ReleaseServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _start_release_server(routes: dict[str, tuple[int, str]]):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            status, body = routes.get(self.path, (404, "not found"))
            encoded = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    srv = _ReleaseServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class VerifyImagesPlanTest(unittest.TestCase):
    """In-process tests over the planning, schematic, and pull-verification seams."""

    def test_real_repo_schematics_resolve_and_match_outputs(self) -> None:
        schematics = vi.read_schematics(REPO)
        self.assertRegex(schematics.base, r"^[0-9a-f]{64}$")
        self.assertRegex(schematics.nvidia, r"^[0-9a-f]{64}$")
        self.assertNotEqual(schematics.base, schematics.nvidia)

    def test_read_schematics_refuses_mismatch_and_missing_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_tf_repo(pathlib.Path(tmp), output_id="e" * 64)
            with self.assertRaises(audit_common.AuditError) as ctx:
                vi.read_schematics(root)
            self.assertIn("schematic mismatch", str(ctx.exception))

        with tempfile.TemporaryDirectory() as tmp:
            root = _write_tf_repo(pathlib.Path(tmp), main_id=BASE_ID)
            with self.assertRaises(audit_common.AuditError) as ctx:
                vi.read_schematics(root)
            self.assertIn("distinct base and nvidia", str(ctx.exception))

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(audit_common.AuditError):
                vi.read_schematics(pathlib.Path(tmp))

    def test_k8s_minor_chain_steps_through_intermediate_minors_and_retries(self) -> None:
        attempts = {"count": 0}

        def fetch(major: int, minor: int) -> str:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise audit_common.AuditError("transient blip")
            return f"v{major}.{minor}.13"

        err = io.StringIO()
        steps = vi.k8s_minor_chain(
            "v1.33.5",
            "v1.35.10",
            fetch_stable=fetch,
            retries=2,
            retry_delay=0.0,
            sleep_fn=lambda _: None,
            err_stream=err,
        )
        self.assertEqual(steps, ("v1.34.13", "v1.35.10"))
        self.assertEqual(attempts["count"], 2)
        self.assertIn("attempt 2/2", err.getvalue())

    def test_k8s_minor_chain_refuses_downgrade(self) -> None:
        with self.assertRaises(audit_common.AuditError) as ctx:
            vi.k8s_minor_chain("v1.35.10", "v1.34.9", fetch_stable=lambda *_: "v1.34.9")
        self.assertIn("older than the cluster's", str(ctx.exception))

    def test_build_plan_deduplicates_etcd_and_rejects_client_minor_mismatch(self) -> None:
        schematics = vi.Schematics(base=BASE_ID, nvidia=NVIDIA_ID)
        plan = vi.build_plan(
            live_k8s="v1.34.2",
            target_k8s="v1.35.10",
            target_talos="v1.14.5",
            client_talos="v1.14.4",
            nodes=("192.168.9.10", "192.168.9.11"),
            schematics=schematics,
            fetch_bundle=lambda ver: _bundle_text(ver, etcd_ver="v3.7.1"),
            sleep_fn=lambda _: None,
            err_stream=io.StringIO(),
        )
        self.assertEqual(plan.steps, ("v1.35.10",))
        self.assertEqual(plan.refs.count("registry.k8s.io/etcd:v3.7.1"), 1)
        self.assertEqual(
            plan.refs[-2:],
            (
                f"factory.talos.dev/installer/{BASE_ID}:v1.14.5",
                f"factory.talos.dev/installer/{NVIDIA_ID}:v1.14.5",
            ),
        )

        with self.assertRaises(audit_common.AuditError) as ctx:
            vi.build_plan(
                live_k8s="v1.35.10",
                target_k8s="v1.35.10",
                target_talos="v1.14.5",
                client_talos="v1.13.5",
                nodes=("192.168.9.10",),
                schematics=schematics,
                fetch_bundle=lambda ver: _bundle_text(ver),
            )
        self.assertIn("cannot say which etcd", str(ctx.exception))

    def test_node_addresses_uses_fixture_and_refuses_missing_ip(self) -> None:
        data = json.loads(NODES_FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(
            vi.node_addresses(data["items"]),
            ("192.168.9.10", "192.168.9.11", "192.168.9.12"),
        )
        with self.assertRaises(audit_common.AuditError) as ctx:
            vi.node_addresses([{"metadata": {"name": "bad"}, "status": {"addresses": []}}])
        self.assertIn("bad", str(ctx.exception))
        # An empty read is this member's own answer: --nodes is the way out, so it says so.
        with self.assertRaises(audit_common.AuditError) as empty:
            vi.node_addresses([])
        self.assertIn("--nodes", str(empty.exception))

    def test_verify_plan_serial_order_retry_and_outcome_render(self) -> None:
        plan = vi.UpgradePlan(
            live_k8s="v1.35.10",
            target_k8s="v1.35.10",
            target_talos="v1.14.5",
            client_talos="v1.14.5",
            nodes=("10.0.0.1", "10.0.0.2"),
            steps=("v1.35.10",),
            refs=("img-a:1", "img-b:2"),
            schematics=vi.Schematics(base=BASE_ID, nvidia=NVIDIA_ID),
        )
        calls: list[tuple[str, str]] = []

        def fake_pull(node: str, ref: str) -> tuple[int, str]:
            calls.append((ref, node))
            if ref == "img-a:1" and node == "10.0.0.1" and calls.count((ref, node)) == 1:
                return 1, "transient RST_STREAM"
            if ref == "img-b:2" and node == "10.0.0.2":
                return 1, "manifest unknown"
            return 0, ""

        err = io.StringIO()
        assessed = vi.verify_plan(
            plan,
            pull_fn=fake_pull,
            retries=2,
            retry_delay=0.0,
            sleep_fn=lambda _: None,
            err_stream=err,
        )
        self.assertEqual(
            calls,
            [
                ("img-a:1", "10.0.0.1"),
                ("img-a:1", "10.0.0.1"),
                ("img-a:1", "10.0.0.2"),
                ("img-b:2", "10.0.0.1"),
                ("img-b:2", "10.0.0.2"),
                ("img-b:2", "10.0.0.2"),
            ],
        )
        outcome = vi.render(assessed)
        self.assertEqual(outcome.status, audit_common.Status.FOUND)
        self.assertIn("1 of 2 reference(s) did not pull everywhere", outcome.summary or "")
        self.assertEqual(outcome.details, ("    img-b:2",))
        self.assertIn("ok 2/2", err.getvalue())
        self.assertIn("FAILED 1/2", err.getvalue())


class VerifyImagesCliContractTest(unittest.TestCase):
    """Contract tests for `verify-images.main` over injected ports, plus 1 CLI smoke test."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.repo = _write_tf_repo(self.root / "repo")
        self.server, self.release_url = _start_release_server({"/stable-1.34.txt": (200, "v1.34.13\n")})
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _run_port(
        self,
        *args: str,
        live_k8s: str = "v1.35.10",
        client_talos: str = "v1.14.5",
        fail_pulls: set[tuple[str, str]] = frozenset(),
        kubectl_fail: bool = False,
        missing_tool: str | None = None,
        pulls_log: list[tuple[str, str]] | None = None,
        pull_fn=None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        nodes_doc = {
            "items": [
                {"metadata": {"name": "cp-0"}, "status": {"addresses": [{"type": "InternalIP", "address": "192.168.9.10"}]}},
                {"metadata": {"name": "cp-1"}, "status": {"addresses": [{"type": "InternalIP", "address": "192.168.9.11"}]}},
            ]
        }

        def fake_kubectl(*kargs: str) -> dict:
            if kubectl_fail:
                raise audit_common.AuditError("kubectl version failed: connection refused")
            if kargs[:1] == ("version",):
                return {"serverVersion": {"gitVersion": live_k8s}}
            if kargs[:2] == ("get", "nodes"):
                return nodes_doc
            raise audit_common.AuditError(f"unexpected kubectl args: {kargs}")

        def default_pull(node: str, ref: str) -> tuple[int, str]:
            if pulls_log is not None:
                pulls_log.append((node, ref))
            if (node, ref) in fail_pulls:
                return 1, "rpc error: blob missing"
            return 0, ""

        env = {
            "VERIFY_K8S_RELEASE_BASE_URL": self.release_url,
            "VERIFY_RETRY_DELAY": "0.01",
            "VERIFY_RETRIES": "2",
        }
        if extra_env:
            env.update(extra_env)

        out, err = io.StringIO(), io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = audit_common.run_cli(
                vi.PROGRAM,
                lambda: vi.main(
                    ["--repo", str(self.repo), *args],
                    environ=env,
                    out_stream=out,
                    err_stream=err,
                    kubectl=fake_kubectl,
                    talos_client_version=lambda: client_talos,
                    fetch_bundle=lambda ver: _bundle_text(ver),
                    pull_fn=default_pull if pull_fn is None else pull_fn,
                    which=lambda name: None if name == missing_tool else f"/usr/bin/{name}",
                ),
            )
        return subprocess.CompletedProcess(args=[str(SCRIPT_PATH)], returncode=rc, stdout=out.getvalue(), stderr=err.getvalue())

    def test_cli_smoke_dry_run_over_subprocess(self) -> None:
        """One minimal CLI subprocess smoke test exercising argparse + stubs on PATH."""
        bindir = self.root / "bin"
        bindir.mkdir()
        for name, body in (
            (
                "kubectl",
                f"#!{sys.executable}\nimport json, sys\n"
                'print(json.dumps({"serverVersion": {"gitVersion": "v1.33.5"}} if sys.argv[1] == "version" '
                'else {"items": [{"metadata": {"name": "cp-0"}, "status": {"addresses": [{"type": "InternalIP", "address": "192.168.9.10"}]}}]}))\n',
            ),
            (
                "talosctl",
                f"#!{sys.executable}\nimport sys\n"
                'v = sys.argv[-1]\n'
                'print("Talos v1.14.5" if sys.argv[1] == "version" else "\\n".join(['
                'f"registry.k8s.io/{i}:{v}" for i in ("kube-apiserver","kube-controller-manager","kube-scheduler","kube-proxy")'
                '] + ["registry.k8s.io/etcd:v3.7.0", "registry.k8s.io/pause:3.10.1", f"ghcr.io/siderolabs/kubelet:{v}"]))\n',
            ),
        ):
            stub = bindir / name
            stub.write_text(body, encoding="utf-8")
            stub.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TEST_", "VERIFY_", "TALOS_", "K8S_", "NODES"))}
        env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
        env["VERIFY_K8S_RELEASE_BASE_URL"] = self.release_url
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--repo", str(self.repo), "--talos", "v1.14.5", "--k8s", "v1.35.10", "--dry-run"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("k8s steps: v1.34.13 v1.35.10", proc.stdout)
        self.assertIn("dry run: nothing pulled, nothing verified", proc.stdout)

    def test_dry_run_steps_minor_chain_on_stdout_and_pulls_nothing(self) -> None:
        pulls: list[tuple[str, str]] = []
        proc = self._run_port("--talos", "v1.14.5", "--k8s", "v1.35.10", "--dry-run", live_k8s="v1.33.5", pulls_log=pulls)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertIn("k8s steps: v1.34.13 v1.35.10", proc.stdout)
        self.assertIn("dry run: nothing pulled, nothing verified", proc.stdout)
        self.assertEqual(pulls, [])

    def test_clean_run_puts_only_ok_line_on_stdout_and_progress_on_stderr(self) -> None:
        pulls: list[tuple[str, str]] = []
        proc = self._run_port("--talos", "v1.14.5", "--k8s", "v1.35.10", pulls_log=pulls)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout,
            "verify-images: OK — 9 reference(s) verified, each pulled completely on 2/2 node(s)\n",
        )
        self.assertIn("[ 1/ 9]", proc.stderr)
        self.assertEqual(len(pulls), 18)

    def test_failed_pull_exits_one_with_empty_stdout(self) -> None:
        proc = self._run_port(
            "--talos",
            "v1.14.5",
            "--k8s",
            "v1.35.10",
            fail_pulls={("192.168.9.11", "registry.k8s.io/pause:3.10.1")},
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("verify-images: FAIL — 1 of 9 reference(s) did not pull everywhere:", proc.stderr)
        self.assertIn("registry.k8s.io/pause:3.10.1", proc.stderr)

    def test_hanging_pull_emits_heartbeat_times_out_and_exits_one(self) -> None:
        err = io.StringIO()

        def hang_or_succeed(node: str, ref: str) -> tuple[int, str]:
            def fake_popen(_cmd, *, stdout, stderr):
                code = "import time; time.sleep(2.0)" if ref == "registry.k8s.io/pause:3.10.1" else "pass"
                return subprocess.Popen([sys.executable, "-c", code], stdout=stdout, stderr=stderr)

            return vi._run_talosctl_pull(
                node,
                ref,
                pull_timeout=0.18,
                heartbeat=0.05,
                err_stream=err,
                popen_fn=fake_popen,
            )

        out = io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = audit_common.run_cli(
                vi.PROGRAM,
                lambda: vi.main(
                    ["--repo", str(self.repo), "--talos", "v1.14.5", "--k8s", "v1.35.10", "--nodes", "192.168.9.10"],
                    environ={"VERIFY_HEARTBEAT": "0.05", "VERIFY_PULL_TIMEOUT": "0.18", "VERIFY_RETRIES": "1"},
                    out_stream=out,
                    err_stream=err,
                    kubectl=lambda *a: {"serverVersion": {"gitVersion": "v1.35.10"}},
                    talos_client_version=lambda: "v1.14.5",
                    fetch_bundle=lambda ver: _bundle_text(ver),
                    pull_fn=hang_or_succeed,
                    which=lambda _n: "/usr/bin/tool",
                ),
            )
        self.assertEqual(rc, 1, err.getvalue())
        self.assertEqual(out.getvalue(), "")
        self.assertIn("still running", err.getvalue())
        self.assertIn("timed out after 0.18s", err.getvalue())

    def test_missing_tool_unreachable_cluster_and_schematic_mismatch_exit_two(self) -> None:
        missing = self._run_port(missing_tool="talosctl")
        self.assertEqual(missing.returncode, 2)
        self.assertEqual(missing.stdout, "")
        self.assertIn("talosctl not found", missing.stderr)

        unreachable = self._run_port(kubectl_fail=True)
        self.assertEqual(unreachable.returncode, 2)
        self.assertEqual(unreachable.stdout, "")
        self.assertIn("kubectl version failed", unreachable.stderr)

        _write_tf_repo(self.repo, output_id="f" * 64)
        mismatch = self._run_port()
        self.assertEqual(mismatch.returncode, 2)
        self.assertEqual(mismatch.stdout, "")
        self.assertIn("schematic mismatch", mismatch.stderr)


if __name__ == "__main__":
    unittest.main()
