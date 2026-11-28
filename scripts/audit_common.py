"""The audit family's exit-code, cluster-read, and tracked-YAML contract, in one place.

Not a script — imported by the audits beside it (`ns-audit`, `pv-audit`, `pvc-audit`, `va-audit`,
`image-audit`, `spegel-verify`, and `render-namespace-check`).

THE CONTRACT, which every member answers in:

    0   clean — nothing to report
    1   found something — a finding, printed on stderr
    2   could not look — missing tool, unreachable cluster, unreadable response

Two success-free answers rather than one, because a caller has to be able to tell "nothing is
wrong" from "I could not see". Failed cluster reads, malformed JSON, missing binaries, and broken
git-index derivations raise `AuditError` rather than calling `sys.exit(2)` deep in library code;
the single CLI boundary `run_cli(program, fn)` translates `AuditError` into `<program>: <reason>`
on stderr and exit status 2. Callers needing a non-fatal per-detail read (like `ns-audit` counting
inside an already-flagged namespace) use `try_kubectl_json(...)`, which catches `AuditError` cleanly
without trapping `SystemExit` or hijacking `stderr`.

`program` is passed explicitly (`run_cli`, `ok_line`, `report`) rather than read from process-global
`sys.argv[0]`, so in-process callers and tests do not mutate interpreter state to assert prefixes.

Note on dependencies: `pvc-audit`, `va-audit`, `image-audit`, and `spegel-verify` run with an
empty PEP 723 dependency list (`dependencies = []`), so PyYAML is imported lazily inside the YAML
helpers (`load_yaml_docs`, `tracked_yaml_docs`) rather than at module import time.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Sequence
import json
import os
import subprocess
import sys
from typing import Any


class AuditError(Exception):
    """Raised when an audit cannot complete a trusted read — translated to exit 2 at the CLI."""


def ok_line(text: str, *, program: str) -> None:
    """The one line an audit puts on stdout, prefixed with its explicit `program` name."""
    print(f"{program}: {text}")


def report(text: str, *, program: str) -> None:
    """A finding or diagnostic line on stderr, prefixed with its explicit `program` name."""
    print(f"{program}: {text}", file=sys.stderr)


def run_cli(program: str, fn: Callable[[], int]) -> int:
    """Run an audit CLI function, translating `AuditError` into an exit-2 report on stderr."""
    try:
        return fn()
    except AuditError as err:
        report(str(err), program=program)
        return 2


def kubectl_json(*args: str) -> dict[str, Any]:
    """`kubectl ... -o json`, or raise `AuditError`. Never returns a partial parse."""
    try:
        out = subprocess.run(
            ["kubectl", *args, "-o", "json"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as err:
        raise AuditError("kubectl not found in PATH") from err
    if out.returncode != 0:
        first = out.stderr.strip().splitlines()[0] if out.stderr.strip() else "no stderr"
        raise AuditError(f"kubectl {' '.join(args)} failed: {first}")
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError as err:
        raise AuditError(f"kubectl {' '.join(args)} returned unparseable JSON: {err}") from err


def try_kubectl_json(*args: str) -> tuple[dict[str, Any] | None, str | None]:
    """`(document, None)` on success, or `(None, reason)` on a non-fatal read failure."""
    try:
        return kubectl_json(*args), None
    except AuditError as err:
        return None, str(err)


def _require_yaml(program_hint: str = "audit"):
    """Import PyYAML lazily so zero-dependency audit scripts never pay or fail on import."""
    try:
        import yaml
    except ImportError as err:  # pragma: no cover - depends on interpreter environment
        raise AuditError(
            f"pyyaml is not available — run this via 'mise run {program_hint}' "
            f"(uv run --script provisions it from the PEP 723 header)"
        ) from err
    return yaml


def load_yaml_docs(path: str, *, skip_unreadable: bool = False, program_hint: str = "audit") -> list[Any]:
    """Load non-empty YAML documents from `path`.

    When `skip_unreadable` is True, OSError or YAML syntax errors return `[]` (used when scanning
    general repo manifests whose syntax belongs to lint rather than the audit). Otherwise raises
    `AuditError`. Uses `safe_load_all` so multi-document manifests never drop silently.
    """
    yaml = _require_yaml(program_hint)
    try:
        with open(path, encoding="utf-8") as fh:
            return [doc for doc in yaml.safe_load_all(fh) if doc is not None]
    except (OSError, yaml.YAMLError) as err:
        if skip_unreadable:
            return []
        raise AuditError(err) from err


def tracked_yaml_docs(
    root: str,
    roots: Sequence[str],
    *,
    program_hint: str = "audit",
) -> list[tuple[str, list[Any]]]:
    """Read `(repo_rel_path, docs)` for every tracked `*.y*ml` file under `roots`.

    Shares `lintrepo.tracked_yaml` so audits and `scripts/lint.py` agree on what git tracks.
    Raises `AuditError` if `root` is not a git checkout (or PyYAML is missing); skips individual
    unparseable manifests because broken YAML is lint's gate failure, not an audit verdict.
    """
    import lintrepo

    try:
        rels = lintrepo.tracked_yaml(root, tuple(roots))
    except lintrepo.CannotRun as err:
        raise AuditError(f"not a git checkout, or git could not list it: {err.err}") from err
    return [
        (rel, load_yaml_docs(os.path.join(root, rel), skip_unreadable=True, program_hint=program_hint))
        for rel in rels
    ]
