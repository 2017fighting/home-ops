"""The schema pass: one kubeconform run over the conform renders, retried ONLY on download failures.

`scripts/validate.sh` hands this module the directory `buildroots.py --conform-out` wrote, the
schema locations and the cache; the module runs kubeconform over it and prints what kubeconform
printed, sorted. Until 2026-12-27 that was a bare `(cd "$CDIR" && kubeconform … ./*.yaml | sort)`
in the shell, and a blip in front of raw.githubusercontent.com failed the whole pass: kubeconform
walks the catalogs in order but gives up on a kind the moment one of them fails to ANSWER — a
transport error, or a 5xx once its own three attempts are spent (`downloadSchema` in
pkg/validator/validator.go returns that error instead of falling through to the next catalog). So
a flaky yannh probe is an error even when datree holds the schema in `.kubeconform-cache`, and
`.kubeconform-cache` cannot help: only a 200 is ever cached, and every CRD kind re-probes yannh
on every run. Four Validate attempts across three runs went red that way on 2026-12-26/27 with
`Invalid: 0` each time: PR #75's run 52061448477 (21 errors on attempt 1, 1 on attempt 2, green
on 3) and the Renovate runs 52013005444 (21) and 52031566415 (74). ADR-0058 said of this fetch:
"it wants a retry, not a bigger `-n`".

THE RULE — a failed pass is retried only when its output PROVES the failure is download-only:
the summary line was printed (the run finished), `Invalid` is 0 (no manifest failed its schema),
and EVERY `Error` is one of kubeconform's three "could not fetch the schema" messages
(pkg/loader/http.go). Anything else — an `is invalid:` line, an unmarshalling error, a missing
file, a cache that cannot be written, a run that printed no summary because the process died —
is printed and fails on its first pass exactly as before. So a retry can turn a red run green
only when the red was the network's: a manifest finding is never retried into a pass, and a
failure the classifier does not recognise is never retried at all.

THE BOUND — three passes, sleeping 10s before the second and 30s before the third. kubeconform
already spends ~3s per failing URL on its own retries (measured 2026-12-27: a refused connection
answers in 3.0s), so the passes start roughly 13s and ~45s apart: long enough for an edge blip to
clear, short enough that a dead origin costs a CI job under a minute more than today. The schemas
a pass did fetch are already on disk, so a retry re-fetches only what failed. The delays are
constants, not knobs — a knob here is a CI job that can be tuned into masking its own red.

WHAT IS NOT DONE HERE: the schema locations stay in `scripts/validate.sh` (the Validate
workflow's cache key hashes that file for exactly that reason), and the rule that withholds
ciphertext documents stays in `rendereddocs.py`. This module owns the invocation and the retry
policy, nothing else.

The classifier reads kubeconform 0.8.0's wording. `scripts/tests/test_schema_pass.py` pins the
lines those CI runs printed AND runs the real binary against a refused local port, so a bump that
rewords the loader fails the suite instead of silently switching the retry off — which would be
fail-safe (no retry, the old behaviour), but invisible.

Usage: `scripts/validate.sh` runs `uv run --quiet --locked scripts/schema-pass.py <conform_dir>
--cache <dir> --workers <n> --schema-location <url>…`; contract suite
`scripts/tests/test_schema_pass.py`.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

import outcome

PROGRAM = "schema-pass"

# Passes, and the sleep before each retry. The reasoning is in the header's THE BOUND.
PASSES = 3
RETRY_DELAYS: tuple[float, ...] = (10.0, 30.0)

# kubeconform 0.8.0's three "could not fetch the schema" messages (pkg/loader/http.go), as an
# Error line of the text output carries one: `<file> - <Kind> <Name> failed validation: <msg>`,
# or `<file> - failed validation: <msg>` when the resource never parsed to a signature. A 404 is
# deliberately not among them: kubeconform reads a 404 as "not in this catalog" and moves on.
DOWNLOAD_FAILURE = re.compile(
    r" - (?:\S+ \S+ )?failed validation: "
    r"(?:failed downloading schema at |error while downloading schema at |failed parsing schema from )"
)

# `Summary: 383 resources found in 57 files - Valid: 309, Invalid: 0, Errors: 74, Skipped: 0`.
# The line is written after the last result, so its presence is the proof that the run finished.
SUMMARY = re.compile(
    r"^Summary: \d+ resources? found (?:in \d+ files?|parsing stdin)"
    r" - Valid: \d+, Invalid: (\d+), Errors: (\d+), Skipped: \d+$"
)


@dataclass(frozen=True)
class Verdict:
    """One pass's stdout, reduced to the counts the retry decision needs.

    `invalid` and `errors` are None when no summary line was printed: the run did not finish,
    and an unfinished run proves nothing about what it did not get to report.
    """

    invalid: int | None
    errors: int | None
    downloads: int  # Error lines that are schema-download failures

    @property
    def download_only(self) -> bool:
        """The output proves that schema downloads, and nothing else, failed this pass."""
        return (
            self.errors is not None
            and self.invalid == 0
            and self.errors > 0
            and self.downloads == self.errors
        )


def judge(stdout: str) -> Verdict:
    """Read one pass's stdout. Pure: text in, counts out, so the rule is testable without a run."""
    lines = stdout.splitlines()
    downloads = sum(1 for line in lines if DOWNLOAD_FAILURE.search(line))
    for line in lines:
        found = SUMMARY.match(line)
        if found:
            return Verdict(invalid=int(found.group(1)), errors=int(found.group(2)), downloads=downloads)
    return Verdict(invalid=None, errors=None, downloads=downloads)


def sorted_output(stdout: str) -> str:
    """kubeconform's stdout line by line in codepoint order — what `| sort` used to give the shell."""
    return "".join(f"{line}\n" for line in sorted(stdout.splitlines()))


def command(conform_dir: pathlib.Path, args: argparse.Namespace) -> list[str]:
    """The one kubeconform invocation, flag for flag what validate.sh ran before this module.

    Run with `conform_dir` as the working directory and `./`-relative paths, so a result line
    reads `./000.yaml - …` and the manifest beside it names the root.
    """
    renders = sorted(conform_dir.glob("*.yaml"))
    if not renders:
        raise outcome.CouldNotLook(f"no *.yaml render in {conform_dir} — nothing to conform")
    cmd = [args.kubeconform, "-summary", "-ignore-missing-schemas"]
    for location in args.schema_location:
        cmd += ["-schema-location", location]
    cmd += ["-cache", str(args.cache), "-n", str(args.workers)]
    return cmd + [f"./{render.name}" for render in renders]


def run_pass(
    conform_dir: pathlib.Path,
    cmd: Sequence[str],
    *,
    passes: int = PASSES,
    delays: Sequence[float] = RETRY_DELAYS,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run kubeconform until it passes, the failure is not download-only, or the passes run out.

    stdout gets the LAST pass's output, sorted, whether green or red; a pass left behind gets one
    stderr note saying how many downloads failed and when the next pass starts, and a red last
    pass gets one saying the retries were spent. Returns kubeconform's own exit code from the
    last pass.
    """
    for count in range(1, passes + 1):
        try:
            proc = run(list(cmd), cwd=conform_dir, capture_output=True, text=True)
        except OSError as err:
            raise outcome.CouldNotLook(f"cannot run {cmd[0]}: {err}") from err
        verdict = judge(proc.stdout)
        failed_downloads = proc.returncode != 0 and verdict.download_only
        sys.stderr.write(proc.stderr)
        if failed_downloads and count < passes:
            delay = delays[count - 1]
            outcome.report(
                f"pass {count} of {passes} failed on {verdict.errors} schema download(s) and "
                f"nothing else; retrying in {delay:.0f}s",
                program=PROGRAM,
            )
            sleep(delay)
            continue
        if failed_downloads:
            outcome.report(
                f"{passes} passes, the last still failing on {verdict.errors} schema download(s): "
                "the catalogs did not answer",
                program=PROGRAM,
            )
        sys.stdout.write(sorted_output(proc.stdout))
        # A signal-killed kubeconform (a negative returncode) is still a failure: as a 1.
        return proc.returncode if proc.returncode >= 0 else 1
    raise AssertionError("unreachable: the last pass always returns")  # pragma: no cover


def main(
    argv: Sequence[str] | None = None,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    parser = argparse.ArgumentParser(prog=PROGRAM, description=__doc__.split("\n\n")[0])
    parser.add_argument("conform_dir", type=pathlib.Path, help="the conform renders buildroots.py wrote")
    # The same override validate.sh documents: a shim that fails inside its temp cwd, a debug build.
    parser.add_argument("--kubeconform", default=os.environ.get("KUBECONFORM", "kubeconform"))
    parser.add_argument("--cache", required=True, type=pathlib.Path, help="kubeconform's schema cache")
    parser.add_argument("--workers", required=True, type=int, help="kubeconform -n: a goroutine count")
    parser.add_argument(
        "--schema-location",
        action="append",
        required=True,
        help="one URL template per catalog, in the order kubeconform should try them",
    )
    args = parser.parse_args(argv)

    def go() -> int:
        if shutil.which(args.kubeconform) is None:
            raise outcome.CouldNotLook(f"no {args.kubeconform} on PATH (set KUBECONFORM=<path>)")
        return run_pass(args.conform_dir, command(args.conform_dir, args), run=run, sleep=sleep)

    return outcome.run_cli(PROGRAM, go)


if __name__ == "__main__":
    raise SystemExit(main())
