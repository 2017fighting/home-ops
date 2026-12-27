"""Contract tests for `scripts/schema-pass.py` — the schema pass and its download-only retry.

The pass has one property a reviewer has to trust in BOTH directions, so the cases here assert
both halves of it:

  * a failure that is ONLY schema downloads is retried — three passes, the stated sleeps — and
    the retry may end green;
  * nothing else is ever retried: an `Invalid`, an unmarshalling error, a missing file, a cache
    that cannot be written, a run that printed no summary — each fails on its first pass with
    kubeconform's output intact, so a manifest finding can never be retried into a pass.

The download lines are the ones the red Validate runs of 2026-12-26/27 printed, verbatim: PR #75's
run 52061448477 and the Renovate runs 52013005444 and 52031566415. Each carries no cause after
`giving up after 3 attempt(s)` because a 5xx with the retries spent is the one failure
`retryablehttp` reports without one — kubeconform had already made its own three attempts per URL.
The other error lines are the real binary's own (captured 2026-12-27 against a broken YAML, a
missing file and a read-only cache), not invented: a tidier sentence would prove nothing about
the shape the classifier has to refuse.

One case runs the REAL binary against a refused local port — about 3s of its own retries — so the
classifier is pinned to the binary's wording and a bump that rewords the loader fails here rather
than silently switching the retry off. It needs `kubeconform` on PATH, which every `mise run`
provides; without it the case goes RED naming the tool, never green-by-skip (harness.py's rule).

Usage: uv run scripts/tests/test_schema_pass.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
sys.path.insert(0, str(SCRIPTS))

import outcome  # noqa: E402
from auditharness import load_audit  # noqa: E402

# `scripts/schema-pass.py` is a uv-run entry point, not a package module: loaded by path, the way
# the audit suites load theirs, so its rule and its loop are asserted in-process.
schema_pass = load_audit("schema_pass", str(SCRIPTS / "schema-pass.py"))

# ---------------------------------------------------------------- the lines, verbatim
RAW = "https://raw.githubusercontent.com"
YANH_FLUXINSTANCE = f"{RAW}/yannh/kubernetes-json-schema/master/master-standalone/fluxinstance-fluxcd-v1.json"
DATREE_FLUXINSTANCE = f"{RAW}/datreeio/CRDs-catalog/main/fluxcd.controlplane.io/fluxinstance_v1.json"
DATREE_CTP = f"{RAW}/datreeio/CRDs-catalog/main/gateway.envoyproxy.io/clienttrafficpolicy_v1alpha1.json"
YANH_SA = f"{RAW}/yannh/kubernetes-json-schema/master/master-standalone/serviceaccount-v1.json"

# Run 52031566415's first error line, written out in full: this is the shape the rule reads.
CI_FLUXINSTANCE = (
    f"./000.yaml - FluxInstance flux failed validation: failed downloading schema at {YANH_FLUXINSTANCE}: "
    f'Get "{YANH_FLUXINSTANCE}": GET {YANH_FLUXINSTANCE} giving up after 3 attempt(s)'
)


def ci_download(file: str, kind: str, name: str, url: str) -> str:
    """The same shape for the other lines those runs printed (runs 52013005444, 52061448477)."""
    return (
        f"{file} - {kind} {name} failed validation: failed downloading schema at {url}: "
        f'Get "{url}": GET {url} giving up after 3 attempt(s)'
    )


CI_DATREE = ci_download("./000.yaml", "FluxInstance", "flux", DATREE_FLUXINSTANCE)
CI_CTP = ci_download("./050.yaml", "ClientTrafficPolicy", "edge", DATREE_CTP)
CI_SA = ci_download("./012.yaml", "ServiceAccount", "punch-controller", YANH_SA)

SUMMARY_74 = "Summary: 383 resources found in 57 files - Valid: 309, Invalid: 0, Errors: 74, Skipped: 0"
SUMMARY_ONE_ERROR = "Summary: 1 resource found in 1 file - Valid: 0, Invalid: 0, Errors: 1, Skipped: 0"
SUMMARY_TWO_ERRORS = "Summary: 2 resources found in 2 files - Valid: 0, Invalid: 0, Errors: 2, Skipped: 0"
SUMMARY_ONE_INVALID = "Summary: 1 resource found in 1 file - Valid: 0, Invalid: 1, Errors: 0, Skipped: 0"
SUMMARY_CLEAN = "Summary: 1 resource found in 1 file - Valid: 1, Invalid: 0, Errors: 0, Skipped: 0"

# kubeconform 0.8.0's other Error and Invalid lines, from the real binary (2026-12-27).
INVALID = (
    "./002.yaml - ConfigMap probe is invalid: problem validating schema. Check JSON formatting: "
    "jsonschema validation failed with "
    f"'{RAW}/yannh/kubernetes-json-schema/master/master-standalone/configmap-v1.json#' "
    "- at '/data/a': got array, want null or string"
)
UNMARSHAL = (
    "./001.yaml - failed validation: error unmarshalling resource: error converting YAML to JSON: "
    "yaml: line 3: did not find expected node content"
)
MISSING_FILE = "./999.yaml - failed validation: lstat ./999.yaml: no such file or directory"
CACHE_WRITE = (
    "./000.yaml - ConfigMap probe failed validation: failed to write cache to disk: "
    "open /tmp/ro/eb76d020eae2fb5160c14f3279bda7127ad71af849f58f1858769004e7cd4974: permission denied"
)
# The loader's other two fetch messages (pkg/loader/http.go): a status it does not retry, a body
# it could not read. Not in the CI logs, but the same class — the schema could not be fetched.
HTTP_STATUS = (
    f"./000.yaml - HelmRelease flux failed validation: error while downloading schema at {DATREE_FLUXINSTANCE}"
    " - received HTTP status 403"
)
PARSE = f"./000.yaml - HelmRelease flux failed validation: failed parsing schema from {YANH_SA}: unexpected EOF"


def out(*lines: str) -> str:
    return "".join(f"{line}\n" for line in lines)


class JudgeTest(unittest.TestCase):
    """The rule: download-only, proven by the output, or not retried."""

    def test_the_ci_lines_are_download_failures(self) -> None:
        for line in (CI_FLUXINSTANCE, CI_DATREE, CI_CTP, CI_SA):
            with self.subTest(line=line[:60]):
                self.assertIsNotNone(schema_pass.DOWNLOAD_FAILURE.search(line))
                self.assertTrue(schema_pass.judge(out(line, SUMMARY_ONE_ERROR)).download_only)

    def test_the_count_must_account_for_every_error(self) -> None:
        """74 errors in the summary and 74 download lines is run 52031566415's shape."""
        verdict = schema_pass.judge(out(*([CI_FLUXINSTANCE] * 74), SUMMARY_74))
        self.assertEqual((verdict.invalid, verdict.errors, verdict.downloads), (0, 74, 74))
        self.assertTrue(verdict.download_only)
        # Two errors reported, one of them a download: the other is something the classifier did
        # not recognise, and an unrecognised failure is never retried.
        self.assertFalse(schema_pass.judge(out(CI_FLUXINSTANCE, UNMARSHAL, SUMMARY_TWO_ERRORS)).download_only)

    def test_an_invalid_is_never_download_only(self) -> None:
        """A manifest that failed its schema is a finding on the first pass, blip or no blip."""
        self.assertFalse(schema_pass.judge(out(INVALID, SUMMARY_ONE_INVALID)).download_only)
        self.assertFalse(schema_pass.judge(out(INVALID, CI_FLUXINSTANCE, SUMMARY_TWO_ERRORS)).download_only)

    def test_errors_that_are_not_downloads_are_not_retried(self) -> None:
        for line in (UNMARSHAL, MISSING_FILE, CACHE_WRITE):
            with self.subTest(line=line[:60]):
                self.assertIsNone(schema_pass.DOWNLOAD_FAILURE.search(line))
                self.assertFalse(schema_pass.judge(out(line, SUMMARY_ONE_ERROR)).download_only)

    def test_the_other_two_fetch_messages_are_download_failures(self) -> None:
        for line in (HTTP_STATUS, PARSE):
            with self.subTest(line=line[:60]):
                self.assertTrue(schema_pass.judge(out(line, SUMMARY_ONE_ERROR)).download_only)

    def test_no_summary_means_no_verdict(self) -> None:
        """A run that died before its summary proves nothing — not even that nothing was invalid."""
        verdict = schema_pass.judge(out(CI_FLUXINSTANCE))
        self.assertEqual((verdict.invalid, verdict.errors), (None, None))
        self.assertFalse(verdict.download_only)
        self.assertFalse(schema_pass.judge("").download_only)

    def test_a_run_with_no_errors_is_not_download_only(self) -> None:
        """Exit non-zero with nothing reported is kubeconform refusing to start, not a blip."""
        verdict = schema_pass.judge(out(SUMMARY_CLEAN))
        self.assertEqual((verdict.errors, verdict.downloads), (0, 0))
        self.assertFalse(verdict.download_only)

    def test_the_summary_line_is_recognised_in_its_stdin_form_too(self) -> None:
        stdin_summary = "Summary: 1 resource found parsing stdin - Valid: 0, Invalid: 0, Errors: 1, Skipped: 0"
        self.assertTrue(schema_pass.judge(out(CI_SA, stdin_summary)).download_only)


class RealBinaryTest(unittest.TestCase):
    """The classifier against the binary itself: its wording is what the rule reads."""

    def test_the_real_binary_s_download_failure_is_download_only(self) -> None:
        # PATH's kubeconform, never an ambient KUBECONFORM override: the case pins the PINNED
        # binary's wording, and a wrapper on that variable would hide a bump that rewords it.
        kubeconform = shutil.which("kubeconform")
        if kubeconform is None:
            self.fail("kubeconform is not on PATH: run this suite through `mise run validate:test-schema-pass`")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            (tmp / "000.yaml").write_text(
                "---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\n  namespace: default\n",
                encoding="utf-8",
            )
            (tmp / "cache").mkdir()
            proc = subprocess.run(
                [
                    kubeconform,
                    "-summary",
                    "-ignore-missing-schemas",
                    "-schema-location",
                    "http://127.0.0.1:1/{{.ResourceKind}}.json",
                    "-cache",
                    str(tmp / "cache"),
                    "-n",
                    "1",
                    "./000.yaml",
                ],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        line, summary = proc.stdout.splitlines()
        self.assertTrue(
            line.startswith(
                "./000.yaml - ConfigMap probe failed validation: failed downloading schema at "
                "http://127.0.0.1:1/configmap.json: "
            ),
            line,
        )
        self.assertIn("giving up after 3 attempt(s)", line)
        self.assertEqual(summary, SUMMARY_ONE_ERROR)
        self.assertTrue(schema_pass.judge(proc.stdout).download_only)


# ---------------------------------------------------------------- the loop, with a fake kubeconform
class FakeKubeconform:
    """Answers a fixed sequence of (returncode, stdout, stderr), then repeats the last one."""

    def __init__(self, *answers: tuple[int, str, str]) -> None:
        self.answers = answers
        self.calls: list[tuple[list[str], pathlib.Path]] = []

    def __call__(self, cmd: list[str], *, cwd: pathlib.Path, capture_output: bool, text: bool) -> subprocess.CompletedProcess:
        self.calls.append((cmd, cwd))
        rc, stdout, stderr = self.answers[min(len(self.calls), len(self.answers)) - 1]
        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)


class RunPassTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conform = self.tmp / "conform"
        self.conform.mkdir()
        for name in ("001.yaml", "000.yaml"):
            (self.conform / name).write_text("---\nkind: ConfigMap\n", encoding="utf-8")
        self.sleeps: list[float] = []
        self.out, self.err = io.StringIO(), io.StringIO()

    def namespace(self) -> argparse.Namespace:
        """What `main` parses out of validate.sh's invocation."""
        return argparse.Namespace(
            kubeconform="kubeconform", cache=self.tmp / "cache", workers=4, schema_location=["CORE", "LOCAL", "CRD"]
        )

    def run_pass(self, fake: FakeKubeconform) -> int:
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return schema_pass.run_pass(
                self.conform,
                schema_pass.command(self.conform, self.namespace()),
                run=fake,
                sleep=self.sleeps.append,
            )

    def test_the_command_is_the_one_validate_sh_ran(self) -> None:
        fake = FakeKubeconform((0, SUMMARY_CLEAN + "\n", ""))
        self.assertEqual(self.run_pass(fake), 0)
        [(cmd, cwd)] = fake.calls
        self.assertIs(cwd, self.conform, "the pass runs inside the conform directory, as the shell's cd did")
        self.assertEqual(
            cmd,
            [
                "kubeconform",
                "-summary",
                "-ignore-missing-schemas",
                "-schema-location",
                "CORE",
                "-schema-location",
                "LOCAL",
                "-schema-location",
                "CRD",
                "-cache",
                str(self.tmp / "cache"),
                "-n",
                "4",
                "./000.yaml",
                "./001.yaml",
            ],
        )

    def test_a_clean_pass_runs_once(self) -> None:
        fake = FakeKubeconform((0, out("./000.yaml - x", SUMMARY_CLEAN), ""))
        self.assertEqual(self.run_pass(fake), 0)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.out.getvalue(), out("./000.yaml - x", SUMMARY_CLEAN))
        self.assertEqual(self.err.getvalue(), "")

    def test_a_download_failure_is_retried_until_it_clears(self) -> None:
        fake = FakeKubeconform(
            (1, out(CI_FLUXINSTANCE, SUMMARY_ONE_ERROR), ""),
            (1, out(CI_DATREE, SUMMARY_ONE_ERROR), ""),
            (0, SUMMARY_CLEAN + "\n", ""),
        )
        self.assertEqual(self.run_pass(fake), 0)
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(self.sleeps, [10.0, 30.0])
        self.assertEqual(self.out.getvalue(), SUMMARY_CLEAN + "\n", "stdout is the last pass, not the blips")
        self.assertEqual(
            self.err.getvalue().splitlines(),
            [
                "schema-pass: pass 1 of 3 failed on 1 schema download(s) and nothing else; retrying in 10s",
                "schema-pass: pass 2 of 3 failed on 1 schema download(s) and nothing else; retrying in 30s",
            ],
        )

    def test_the_retries_are_bounded_and_the_last_output_stands(self) -> None:
        fake = FakeKubeconform((1, out(CI_FLUXINSTANCE, CI_SA, SUMMARY_TWO_ERRORS), "warn\n"))
        self.assertEqual(self.run_pass(fake), 1)
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(self.sleeps, [10.0, 30.0])
        self.assertEqual(self.out.getvalue(), out(CI_FLUXINSTANCE, CI_SA, SUMMARY_TWO_ERRORS))
        notes = self.err.getvalue().splitlines()
        self.assertEqual(
            notes[-1],
            "schema-pass: 3 passes, the last still failing on 2 schema download(s): the catalogs did not answer",
        )
        self.assertEqual(notes.count("warn"), 3, "kubeconform's own stderr passes through on every pass")
        self.assertEqual(len(notes), 6)

    def test_an_invalid_is_never_retried(self) -> None:
        fake = FakeKubeconform((1, out(INVALID, CI_FLUXINSTANCE, SUMMARY_TWO_ERRORS), ""))
        self.assertEqual(self.run_pass(fake), 1)
        self.assertEqual(len(fake.calls), 1, "a manifest finding fails on its first pass")
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.out.getvalue(), out(CI_FLUXINSTANCE, INVALID, SUMMARY_TWO_ERRORS))
        self.assertNotIn("retrying", self.err.getvalue())

    def test_an_unrecognised_failure_is_never_retried(self) -> None:
        for line in (UNMARSHAL, MISSING_FILE, CACHE_WRITE):
            with self.subTest(line=line[:50]):
                self.out.seek(0)
                self.out.truncate(0)
                self.err.seek(0)
                self.err.truncate(0)
                fake = FakeKubeconform((1, out(line, SUMMARY_ONE_ERROR), ""))
                self.assertEqual(self.run_pass(fake), 1)
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(self.sleeps, [])
                self.assertEqual(self.out.getvalue(), out(line, SUMMARY_ONE_ERROR))
                self.assertNotIn("schema-pass:", self.err.getvalue())

    def test_a_run_with_no_summary_is_not_retried(self) -> None:
        """kubeconform died (a panic, a kill): no summary, so nothing is proven. Fail as before."""
        fake = FakeKubeconform((2, CI_FLUXINSTANCE + "\n", "panic: runtime error\n"), (0, SUMMARY_CLEAN + "\n", ""))
        self.assertEqual(self.run_pass(fake), 2, "kubeconform's own exit code stands")
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertIn("panic: runtime error", self.err.getvalue())

    def test_a_signal_is_a_failure_of_one(self) -> None:
        fake = FakeKubeconform((-9, CI_FLUXINSTANCE + "\n", ""))
        self.assertEqual(self.run_pass(fake), 1)
        self.assertEqual(len(fake.calls), 1)

    def test_the_output_is_sorted_as_the_shell_sorted_it(self) -> None:
        fake = FakeKubeconform((1, out(SUMMARY_TWO_ERRORS, CI_SA, CI_FLUXINSTANCE), ""))
        self.assertEqual(self.run_pass(fake), 1)
        self.assertEqual(self.out.getvalue(), out(CI_FLUXINSTANCE, CI_SA, SUMMARY_TWO_ERRORS))

    def test_an_empty_conform_dir_cannot_look(self) -> None:
        empty = self.tmp / "empty"
        empty.mkdir()
        with self.assertRaises(outcome.CouldNotLook):
            schema_pass.command(empty, self.namespace())


# ---------------------------------------------------------------- the CLI, end to end with a stub
STUB = """\
#!/bin/sh
# kubeconform stub for this suite: fails with a download line for the first $STUB_FAIL_TIMES
# calls, then passes. Counts its calls in $STUB_COUNT and appends its argv to $STUB_ARGS.
# (No shell braces in this body: it is filled in with str.format below.)
n=0
[ -f "$STUB_COUNT" ] && n=$(cat "$STUB_COUNT")
n=$((n + 1))
echo "$n" > "$STUB_COUNT"
printf '%s\\n' "$*" >> "$STUB_ARGS"
if [ "$n" -le "$STUB_FAIL_TIMES" ]; then
  printf '%s\\n' "{fail_line}"
  printf '%s\\n' "{summary_fail}"
  exit 1
fi
printf '%s\\n' "{summary_clean}"
"""


class CliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conform = self.tmp / "conform"
        self.conform.mkdir()
        (self.conform / "000.yaml").write_text("---\nkind: ConfigMap\n", encoding="utf-8")
        stub = self.tmp / "kubeconform"
        stub.write_text(
            STUB.format(fail_line=CI_FLUXINSTANCE, summary_fail=SUMMARY_ONE_ERROR, summary_clean=SUMMARY_CLEAN),
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        self.stub = stub
        self.count = self.tmp / "count"
        self.argv_log = self.tmp / "argv"
        env = mock.patch.dict(
            os.environ, {"STUB_COUNT": str(self.count), "STUB_ARGS": str(self.argv_log), "STUB_FAIL_TIMES": "1"}
        )
        env.start()
        self.addCleanup(env.stop)
        self.sleeps: list[float] = []

    def cli(self, *argv: str, kubeconform: pathlib.Path | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        args = [str(self.conform), "--kubeconform", str(kubeconform or self.stub), *argv]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = schema_pass.main(args, sleep=self.sleeps.append)
        return code, out.getvalue(), err.getvalue()

    def test_the_cli_retries_a_stub_that_clears(self) -> None:
        code, stdout, stderr = self.cli(
            "--cache", str(self.tmp / "cache"), "--workers", "2", "--schema-location", "CORE", "--schema-location", "CRD"
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.count.read_text(), "2\n")
        self.assertEqual(self.sleeps, [10.0])
        self.assertEqual(stdout, SUMMARY_CLEAN + "\n")
        self.assertIn(
            "schema-pass: pass 1 of 3 failed on 1 schema download(s) and nothing else; retrying in 10s", stderr
        )

    def test_the_stub_sees_the_flags_the_shell_passed(self) -> None:
        self.cli(
            "--cache", str(self.tmp / "cache"), "--workers", "2", "--schema-location", "CORE", "--schema-location", "CRD"
        )
        self.assertEqual(
            self.argv_log.read_text().splitlines()[0],
            "-summary -ignore-missing-schemas -schema-location CORE -schema-location CRD -cache "
            f"{self.tmp / 'cache'} -n 2 ./000.yaml",
        )

    def test_a_missing_kubeconform_is_a_could_not_look(self) -> None:
        absent = self.tmp / "absent"
        code, stdout, stderr = self.cli(
            "--cache", str(self.tmp / "cache"), "--workers", "1", "--schema-location", "CORE", kubeconform=absent
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr.strip(), f"schema-pass: no {absent} on PATH (set KUBECONFORM=<path>)")

    def test_an_empty_conform_dir_is_a_could_not_look(self) -> None:
        (self.conform / "000.yaml").unlink()
        code, stdout, stderr = self.cli("--cache", str(self.tmp / "cache"), "--workers", "1", "--schema-location", "CORE")
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr.strip(), f"schema-pass: no *.yaml render in {self.conform} — nothing to conform")


if __name__ == "__main__":
    unittest.main()
