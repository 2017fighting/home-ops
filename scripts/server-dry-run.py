#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Server-side dry-run of every rendered root against the LIVE API (#488 retro, 2026-12-05).

WHY THIS EXISTS. validate.sh is green on a manifest the cluster will refuse. It renders and
schema-validates, and a schema is a SHAPE: it cannot see a CEL rule evaluated against the
object that already exists. On 2026-12-05 PR #519 renamed 14 `Database.spec.cluster` fields;
that path carries `self == oldSelf` ("cluster reference is immutable after creation"); every
offline stage passed; Flux's dry-run refused the whole `infra-database-cluster` Kustomization
and `main` sat Ready=False until #520. The PR body said "all objects pass a server-side
dry-run" — and the command that would have caught it WAS run, on ONE new file, never on the
rendered directory. The check existed. It was not wired to the directory.

So this runs it on every render validate.sh already produced (the NNN__<root>.yaml files —
no second render), through `kubectl apply --dry-run=server`, which is the only local judge
of admission: CRD `x-kubernetes-validations`, webhooks, immutable fields, required-on-update.
Verified against the exact #519 shape on 2026-12-05: a throwaway Database with a changed
`spec.cluster` comes back `Invalid value: cluster reference is immutable after creation`.

WHAT IT DOES NOT DO, stated so a green never overstates:
  - it applies nothing (server-side dry-run runs admission and storage validation, then
    discards — the API server's own contract, and the reason this is safe on a live cluster);
  - SOPS documents are ciphertext off-cluster and are SKIPPED, counted, and named in the OK
    line, because a `resource mapping not found for kind ENC[` is a fact about the reader, not
    the manifest — Flux decrypts them in-cluster first. TWO shapes count as ciphertext, and
    the second one was a hole until 2026-12-05: a FULLY encrypted document (every key is
    `ENC[…]`, so even `kind` is), and a PARTIALLY encrypted one produced by the repo's
    `encrypted_regex` convention (`apps/headlamp/headlamp-oidc-secret.sops.yaml` encrypts
    `data`/`stringData` only). The latter has a readable `kind` and a `sops:` metadata block
    no API knows, so the server refuses it with `strict decoding error: unknown field "sops"`
    — per the first rule that refusal was reported, but its stderr line also carries kubectl's
    `last-applied-configuration` warning, the warning filter below dropped it, and the OK line
    went on to claim the object had been accepted. It had not: the count was 375 where 374
    were judged;
  - it needs a kubeconfig and a reachable cluster. CI has neither, and the lefthook pre-push
    hook has both. Absent either, it SKIPs (exit 0, stderr, with the reason) — the contract
    `ntfy-credentials-check` set, for the same reason: a skip must never read as a pass.

CRDs the cluster does not have installed are reported by the API as `no matches for kind`;
those are a FINDING, not a skip — a root that declares a kind nothing installs would fail
Flux's dry-run too, and that is exactly the class this stage exists to surface before push.

PARALLELISM. One kubectl per render, `--jobs` of them at a time (default `$JOBS`, 4 when unset),
because 375 objects at ~117ms each is 44 seconds serially and the API — not the client — is the
bottleneck (4 and 8 workers measured the same, 16 slower). Each worker gets its OWN
`KUBECACHEDIR` under a temporary root: kubectl's discovery cache is written by every process,
and concurrent writers to one directory are a race this stage has no business relying on. The
cost is one local discovery round-trip per worker, in parallel.

Usage: uv run --script scripts/server-dry-run.py <rendered-dir> [--kubectl PATH] [--jobs N]
Exit:   0 ok or skipped — 1 the API rejected at least one object — 2 cannot run
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from audit_common import Outcome, emit, run_cli  # noqa: E402

PROGRAM = "server-dry-run"
# A SOPS document off-cluster: every key is an `ENC[AES256_GCM,...]` string, so even `kind`
# is ciphertext. Matched on the value, not the presence of a `sops:` block, because the
# `kind` line is what kubectl chokes on and the only thing this script needs to know.
CIPHERTEXT = re.compile(r"^ENC\[")
# The metadata key `sops -e --encrypted-regex` leaves in plaintext around the encrypted values
# (the partial shape above). A mapping, so a `sops:` in some other shape is not silently skipped.
SOPS = "sops"
# kubectl warns, on every apply, that a resource created by something other than `kubectl
# apply` lacks this annotation. It is noise about kubectl's bookkeeping, never a verdict.
WARNING = "last-applied-configuration"
# Measured, not guessed: 4 and 8 workers were identical, 16 slower (2026-12-05). The ceiling is
# also a courtesy to the API server every pre-push talks to.
MAX_WORKERS = 8

_cache = threading.local()


def _cache_dir(root: pathlib.Path) -> str:
    """One `KUBECACHEDIR` per worker thread, reused across the renders that thread judges."""
    path = getattr(_cache, "dir", None)
    if path is None:
        path = tempfile.mkdtemp(dir=str(root), prefix="kube-cache-")
        _cache.dir = path
    return path


def _docs(path: pathlib.Path, yamlio) -> tuple[list[tuple[int, object]], list[str]]:
    """Every YAML document in a rendered file, with its 1-based index — and the parse errors."""
    import yaml

    try:
        with path.open(encoding="utf-8") as handle:
            return list(enumerate(yamlio.load_all(handle), start=1)), []
    except yaml.YAMLError as err:  # a render nobody can parse is validate.sh's finding, not ours
        return [], [f"{path.name}: unparseable render ({err.__class__.__name__})"]


def _ciphertext(doc: dict) -> bool:
    """True when the API cannot judge this document off-cluster — see WHAT IT DOES NOT DO."""
    kind = doc.get("kind")
    if isinstance(kind, str) and CIPHERTEXT.match(kind):
        return True
    return isinstance(doc.get(SOPS), dict)


def _judge(
    path: pathlib.Path,
    docs: list[dict],
    *,
    kubectl: str,
    cwd: pathlib.Path,
    cache_root: pathlib.Path,
) -> tuple[list[str], int]:
    """Dry-run one render. Returns `(refusal lines, objects judged)`.

    One kubectl invocation per file, so a refusal is attributed to its root (the file name IS
    the root: NNN__<root-path>.yaml). Each is fed a single-document-at-a-time stream with
    explicit `---` separators — `kubectl apply -f -` reads a stream, and two adjacent mappings
    with no separator are one malformed document that kubectl reports as a single confusing
    error (learned the hard way in this very session).
    """
    import yaml

    stream = "\n".join(yaml.safe_dump(doc, sort_keys=False, explicit_start=True) for doc in docs)
    env = dict(os.environ)
    env["KUBECACHEDIR"] = _cache_dir(cache_root)
    try:
        proc = subprocess.run(
            [kubectl, "apply", "--dry-run=server", "-f", "-", "-o", "name"],
            input=stream,
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=120,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return [f"{path.name}: kubectl apply --dry-run=server did not answer within 120s"], len(docs)
    if proc.returncode == 0:
        return [], len(docs)
    # kubectl prints refusals to stderr, one per object, prefixed `Error from server`; `-o name`
    # successes go to stdout. Keep the stderr verbatim, attributed to the file.
    lines = [line.strip() for line in proc.stderr.strip().splitlines() if line.strip()]
    refusals = [f"{path.name}: {line}" for line in lines if WARNING not in line]
    if refusals:
        return refusals, len(docs)
    # A non-zero exit with NOTHING attributable is still a refusal. The filter above drops
    # kubectl's missing-annotation warnings, and a stderr can consist of nothing else while the
    # API rejected the object: `apps/headlamp`'s partially-encrypted Secret did exactly that on
    # 2026-12-05 (`strict decoding error: unknown field "sops"`), and this stage reported the
    # object as ACCEPTED. A finding with the raw stderr is the only honest answer to "kubectl
    # failed and I have nothing to quote": it cannot be a skip, and it cannot be silence.
    raw = " ".join(lines)[:400] or "(no stderr)"
    return [
        f"{path.name}: kubectl exited {proc.returncode} and every stderr line was a "
        f"missing-annotation warning — raw stderr: {raw}"
    ], len(docs)


def dry_run(renders: list[pathlib.Path], *, kubectl: str, cwd: pathlib.Path, jobs: int = 4) -> Outcome:
    from audit_common import _require_yaml

    _require_yaml(PROGRAM)  # the stage's declared dependency, in its own words
    import yamlio

    if not renders:
        # Exit 2, not 1: nothing was judged, and "nothing to judge" is a fact about the
        # DIRECTORY this was handed, not about the cluster. The family's rule for an empty
        # read (pv-audit): a green over nothing is the silent failure, and a red that names
        # the cluster would be a lie about who could not look.
        return Outcome.could_not_look(
            f"no renders found under {cwd} — pass the directory validate.sh wrote, not an empty one"
        )

    # Partition first, so one ciphertext document never turns into a kubectl error, and so
    # the OK line can say how much was actually judged.
    judged: dict[pathlib.Path, list[dict]] = {}
    skipped: dict[pathlib.Path, int] = {}
    unparsed: list[str] = []
    for path in renders:
        docs, errors = _docs(path, yamlio)
        unparsed.extend(errors)
        keep, drop = [], 0
        for _, doc in docs:
            if not isinstance(doc, dict):
                # a rendered file may hold a stray scalar or list between documents: it is not
                # an object the API can judge, and the renderer's own finding covers it.
                continue
            if _ciphertext(doc):
                drop += 1
            else:
                keep.append(doc)
        if keep:
            judged[path] = keep
        if drop:
            skipped[path] = drop

    if unparsed:
        return Outcome.found(
            findings=unparsed,
            summary=f"{len(unparsed)} render(s) could not be parsed — fix the render, not this stage",
        )
    if not judged:
        return Outcome.skip(
            "every document in the renders is SOPS ciphertext; nothing is judgeable off-cluster",
            notes=sorted(f"{p.name}: {n} ciphertext doc(s)" for p, n in skipped.items()),
        )

    workers = max(1, min(jobs, MAX_WORKERS, len(judged)))
    refused: list[str] = []
    total = 0
    with tempfile.TemporaryDirectory(prefix="dry-run-kubecache-") as cache_root:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    _judge, path, docs, kubectl=kubectl, cwd=cwd, cache_root=pathlib.Path(cache_root)
                ): path
                for path, docs in sorted(judged.items())
            }
            # `as_completed` would interleave unpredictably, so `refused` is sorted below: the
            # report a developer reads must not depend on which API call answered first.
            for future in futures:
                lines, count = future.result()
                refused.extend(lines)
                total += count
    refused.sort()

    if refused:
        return Outcome.found(
            findings=refused,
            summary=(
                f"{len(refused)} object(s) refused by the live API — Flux's dry-run would "
                f"refuse the same Kustomization and block every object in it"
            ),
            epilogue="admission is the only judge of CEL rules, webhooks and immutable fields; "
            "the offline gate cannot see them",
        )
    notes = sorted(f"{p.name}: {n} ciphertext doc(s) skipped (SOPS; Flux decrypts in-cluster)" for p, n in skipped.items())
    return Outcome.clean(
        f"OK ({total} object(s) across {len(judged)} render(s) accepted by the live API"
        + (f"; {sum(skipped.values())} ciphertext skipped" if skipped else "")
        + ")",
        notes=notes,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=PROGRAM, description=__doc__.split("\n\n")[0])
    parser.add_argument("rendered_dir", type=pathlib.Path, help="the NNN__<root>.yaml directory validate.sh wrote")
    parser.add_argument("--kubectl", default=os.environ.get("KUBECTL", "kubectl"))
    # `$JOBS` is validate.sh's one parallelism knob; `mise run validate:server-dry-run` passes
    # no job count at all, so the default has to come from the environment as well.
    parser.add_argument(
        "--jobs",
        type=int,
        default=int(os.environ.get("JOBS") or 4),
        help=f"concurrent kubectl invocations (max {MAX_WORKERS})",
    )
    args = parser.parse_args(argv)

    def run() -> int:
        if shutil.which(args.kubectl) is None:
            return emit(PROGRAM, Outcome.skip(f"no {args.kubectl} on PATH — CI has none; pre-push has"))
        # A present-but-unreachable cluster is a SKIP too, not a failure: this stage is a
        # privilege of a machine with kubeconfig, never a precondition for pushing. The
        # `version` call is the cheapest liveness probe that also exercises credentials.
        probe = subprocess.run([args.kubectl, "version", "-o", "json"], capture_output=True, text=True, timeout=20)
        if probe.returncode != 0:
            reason = probe.stderr.strip().splitlines()
            return emit(
                PROGRAM,
                Outcome.skip(
                    "no reachable cluster / no kubeconfig — CI has none; pre-push does",
                    notes=reason[:2],
                ),
            )
        renders = sorted(args.rendered_dir.glob("*.yaml"))
        return emit(PROGRAM, dry_run(renders, kubectl=args.kubectl, cwd=args.rendered_dir, jobs=args.jobs))

    return run_cli(PROGRAM, run)


if __name__ == "__main__":
    sys.exit(main())
