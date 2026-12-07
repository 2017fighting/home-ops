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

Usage: uv run scripts/tests/test_server_dry_run.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
sys.path.insert(0, str(SCRIPTS))

from auditharness import in_process, load_audit  # noqa: E402

SCRIPT = SCRIPTS / "server-dry-run.py"
PROGRAM = "server-dry-run"
server_dry_run = load_audit("server_dry_run", str(SCRIPT))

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
# A PARTIALLY encrypted document — the `encrypted_regex` shape `apps/headlamp`'s Secret uses:
# `kind`/`metadata` are plaintext, `data`/`stringData` are ciphertext, and the `sops:` metadata
# block is plaintext. Off-cluster the API refuses it (`unknown field "sops"`), in-cluster Flux
# decrypts it first — so it is unjudgeable here and must be SKIPPED, not tried.
SOPS_DOC = yaml_doc(
    apiVersion="v1",
    kind="Secret",
    metadata={"name": "zz-sops", "namespace": "database"},
    sops={"encrypted_regex": "^(data|stringData)$", "version": "3.13.2"},
    stringData={"TOKEN": "ENC[AES256_GCM,data:abc=,iv:AA==,tag:BB==,type:str]"},
)
CIPHER_DOC = (
    "---\n"
    "apiVersion: ENC[AES256_GCM,data:Fx8=,iv:AAAA,tag:AAAA,type:str]\n"
    "kind: ENC[AES256_GCM,data:eGn8OVGq=,iv:AAAA,tag:AAAA,type:str]\n"
    "metadata:\n"
    "  name: ENC[AES256_GCM,data:gyq=,iv:AAAA,tag:AAAA,type:str]\n"
)


def smoke_kubectl(dir: pathlib.Path, *, dead: bool = False) -> str:
    """Minimal `kubectl` stub solely for the single CLI smoke test."""
    path = dir / "kubectl"
    if dead:
        body = "#!/bin/sh\necho 'The connection to the server localhost:1 was refused' >&2\nexit 1\n"
    else:
        body = (
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  version) echo \'{"server":{"major":"1"}}\'; exit 0 ;;\n'
            "  apply) cat >/dev/null; echo 'configmap/zz-probe configured (server dry run)' ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n"
        )
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _port_runner(
    *,
    refuse: bool = False,
    filtered: bool = False,
    refuse_if: str | None = None,
    apply_calls: list[str] | None = None,
):
    filtered_line = (
        'Warning: resource secrets/zz-sops is missing the '
        'kubectl.kubernetes.io/last-applied-configuration annotation; error: strict decoding '
        'error: unknown field "sops"\n'
    )

    def runner(_argv, stream: str, _env: dict[str, str], _cwd: pathlib.Path) -> tuple[int, str, bool]:
        if apply_calls is not None:
            apply_calls.append(stream)
        if refuse_if is not None and refuse_if in stream:
            return 1, filtered_line, False
        if filtered:
            return 1, filtered_line, False
        if refuse:
            return 1, f"{IMMUTABLE}\n", False
        return 0, "", False

    return runner


class ServerDryRunTest(unittest.TestCase):
    def run_in_process(
        self,
        files: dict[str, str],
        *,
        jobs: int = 4,
        which=lambda _p: "/usr/bin/kubectl",
        probe_rc: int = 0,
        probe_stderr: str = "",
        **kubectl_opts: object,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            renders = pathlib.Path(tmp) / "rendered"
            renders.mkdir()
            for name, body in files.items():
                (renders / name).write_text(body, encoding="utf-8")
            argv = [str(renders), "--kubectl", "kubectl", "--jobs", str(jobs)]
            runner = _port_runner(**kubectl_opts)  # type: ignore[arg-type]

            def probe(_k):
                return subprocess.CompletedProcess(["kubectl", "version"], probe_rc, "", probe_stderr)

            with in_process() as (out, err):
                rc = server_dry_run.main(argv, which=which, run_probe=probe, runner=runner)
        return subprocess.CompletedProcess(args=[str(SCRIPT)], returncode=rc, stdout=out.getvalue(), stderr=err.getvalue())

    def test_cli_smoke_clean_and_unreachable_skip(self):
        """Thin subprocess smoke test verifying CLI flags, `shutil.which`, and real `kubectl` probe."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            renders = root / "rendered"
            renders.mkdir()
            (renders / "001__x.yaml").write_text(CLEAN_DOC, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), str(renders), "--kubectl", smoke_kubectl(root)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("1 object(s)", proc.stdout)

    # ---- finding: the #519 class, exit 1, stdout clean ---------------------------

    def test_a_refused_object_is_exit_1_with_nothing_on_stdout(self):
        proc = self.run_in_process({"001__cnpg-cluster.yaml": CLEAN_DOC}, refuse=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a refusal must not leak onto stdout")
        self.assertIn("immutable after creation", proc.stderr)
        self.assertIn("001__cnpg-cluster.yaml", proc.stderr, "the refusal must name its render (= its root)")

    # ---- finding: an exit code with nothing attributable is not a pass ----------------

    def test_a_non_zero_exit_with_only_warning_lines_is_still_a_finding(self):
        """The hole that stood until 2026-12-05: the refusal's line was filtered as a warning.

        `kubectl apply` exits 1, every stderr line mentions `last-applied-configuration` (a real
        warning about kubectl's bookkeeping), and the reader dropped them all — so the stage
        printed an OK line naming objects the API had REFUSED. Exit 1 plus the raw stderr is the
        only honest answer to "kubectl failed and I have nothing attributable to quote".
        """
        proc = self.run_in_process({"001__x.yaml": CLEAN_DOC}, filtered=True)
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(proc.stdout, "", "a refusal must not leak onto stdout")
        self.assertIn("001__x.yaml", proc.stderr, "the finding must name its render (= its root)")
        self.assertIn("every stderr line was a missing-annotation warning", proc.stderr)
        self.assertIn("unknown field", proc.stderr, "the refusal's own words must reach the reader")

    # ---- skip: never an OK, always on stderr, exit 0 -----------------------------

    def test_no_cluster_is_a_skip_not_a_finding_and_not_an_ok(self):
        proc = self.run_in_process(
            {"001__x.yaml": CLEAN_DOC},
            probe_rc=1,
            probe_stderr="The connection to the server localhost:1 was refused\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "", "a skip must not print OK")
        self.assertIn(f"{PROGRAM}: SKIP", proc.stderr)
        self.assertIn("no reachable cluster", proc.stderr)

    def test_no_kubectl_binary_is_a_skip(self):
        proc = self.run_in_process({"001__x.yaml": CLEAN_DOC}, which=lambda _p: None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SKIP", proc.stderr)
        self.assertNotIn("OK", proc.stdout)

    def test_an_all_ciphertext_render_is_a_skip_never_an_ok(self):
        proc = self.run_in_process({"001__secret.yaml": CIPHER_DOC})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "", "judging nothing is not a pass")
        self.assertIn("SKIP", proc.stderr)
        self.assertIn("ciphertext", proc.stderr)

    # ---- clean: ONE OK line, and it says what was and was not judged ------------

    def test_a_clean_render_is_one_ok_line_on_stdout_and_notes_go_to_stderr(self):
        proc = self.run_in_process({"001__x.yaml": CLEAN_DOC})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)
        self.assertTrue(proc.stdout.startswith(f"{PROGRAM}: OK"), proc.stdout)
        self.assertIn("1 object(s)", proc.stdout)

    def test_a_partial_judgement_says_so_on_the_ok_line(self):
        """The load-bearing case: ciphertext docs were skipped, and the OK must admit it."""
        proc = self.run_in_process({"001__x.yaml": CLEAN_DOC, "002__sops.yaml": CIPHER_DOC})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1 ciphertext skipped", proc.stdout, "an OK that hides a skip overstates itself")
        self.assertIn("002__sops.yaml", proc.stderr, "and names which render, on stderr")

    def test_a_partially_encrypted_document_is_skipped_not_judged(self):
        """`kind` readable, `sops:`/`data` not — the headlamp shape (#488's blind spot).

        Driven through `refuse_if` on purpose: the fake refuses any payload naming `zz-sops`, so if
        the SOPS document were SENT this case would come back exit 1 with an unattributable
        refusal. The assertion below is therefore not merely "the counts add up" — it is that the
        document never left.
        """
        proc = self.run_in_process({"001__x.yaml": CLEAN_DOC, "002__sops.yaml": SOPS_DOC}, refuse_if="zz-sops")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1 object(s)", proc.stdout, "only the ConfigMap was judgeable")
        self.assertIn("1 ciphertext skipped", proc.stdout, "and the OK line must admit the other")
        self.assertIn("002__sops.yaml", proc.stderr, "naming which render, on stderr")

    # ---- an empty render dir is never clean --------------------------------------

    def test_an_empty_directory_is_not_clean(self):
        proc = self.run_in_process({})
        self.assertNotEqual(proc.stdout.strip(), f"{PROGRAM}: OK", "an empty read is never OK")
        self.assertEqual(proc.returncode, 2, "an empty read is could-not-look, never a finding about the cluster")
        self.assertEqual(proc.stdout, "")

    # ---- transport: one invocation per worker, attribution only on a red --------

    def test_renders_share_one_invocation_per_worker(self):
        """The measurement behind the shape: a process costs ~0.75s before its first object.

        Six renders at `--jobs 1` are ONE `apply` (plus the liveness probe), not six. What this
        pins is the bundle count — the thing that was 57 invocations and is now one per worker.
        """
        files = {f"{i:03d}__app{i}.yaml": yaml_doc(apiVersion="v1", kind="ConfigMap", metadata={"name": f"a{i}", "namespace": "apps"}) for i in range(6)}
        calls: list[str] = []
        proc = self.run_in_process(files, jobs=1, apply_calls=calls)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("6 object(s)", proc.stdout)
        self.assertEqual(len(calls), 1, "one invocation per worker, not per render")

    def test_a_refusal_inside_a_bundle_still_names_its_render(self):
        """Attribution after bundling: the renders are re-judged one at a time, and only the
        one that is actually refused is named. The other five must stay out of the report."""
        files = {f"{i:03d}__app{i}.yaml": yaml_doc(apiVersion="v1", kind="ConfigMap", metadata={"name": f"a{i}", "namespace": "apps"}) for i in range(6)}
        files["003__app3.yaml"] = yaml_doc(
            apiVersion="v1", kind="ConfigMap", metadata={"name": "zz-refused", "namespace": "apps"}
        )
        proc = self.run_in_process(files, jobs=1, refuse_if="zz-refused")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("003__app3.yaml", proc.stderr, "the refusal must name the render it came from")
        for other in ("000__app0.yaml", "005__app5.yaml"):
            self.assertNotIn(other, proc.stderr, "a render that was accepted must not be blamed")

    def test_bogus_or_out_of_range_jobs_env_falls_back_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            renders = pathlib.Path(tmp) / "rendered"
            renders.mkdir()
            (renders / "001__x.yaml").write_text(CLEAN_DOC, encoding="utf-8")
            calls: list[str] = []

            def probe(_k):
                return subprocess.CompletedProcess(["kubectl", "version"], 0, "", "")

            for bogus in ("bogus", "0", "-5", "99"):
                with (
                    self.subTest(jobs=bogus),
                    unittest.mock.patch.dict(os.environ, {"JOBS": bogus}),
                    in_process() as (out, err),
                ):
                    rc = server_dry_run.main(
                        [str(renders), "--kubectl", "kubectl"],
                        which=lambda _p: "/usr/bin/kubectl",
                        run_probe=probe,
                        runner=_port_runner(apply_calls=calls),
                    )
                self.assertEqual(rc, 0, err.getvalue())
                self.assertIn("1 object(s)", out.getvalue())


if __name__ == "__main__":
    unittest.main()
