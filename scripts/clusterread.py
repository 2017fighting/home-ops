"""Cluster API (`kubectl`), tracked-YAML manifest reads, and PV helpers for audits (#545).

Separated from `scripts/audit_common.py` so non-cluster tools (`server-dry-run`, `lancache-zones`,
`ntfy-credentials-check`, `lookups`) depend only on the pure `Outcome` / `run_cli` contract, while
cluster/PV audits share one read seam (`kubectl_json`, `tracked_yaml_docs`, `pv_backing`).

Stays stdlib-only at module import time: `yamlio` (PyYAML) is loaded lazily inside
`load_yaml_docs` through `audit_common.require_yaml`.
"""

from __future__ import annotations

from collections.abc import Sequence
import json
import os
import subprocess
from typing import Any

from audit_common import AuditError
from audit_common import require_yaml
import reporead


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


def load_yaml_docs(path: str, *, skip_unreadable: bool = False, program_hint: str = "audit") -> list[Any]:
    """Load non-empty YAML documents from `path`.

    When `skip_unreadable` is True, OSError or YAML syntax errors return `[]`. Otherwise raises
    `AuditError`. Empty documents are filtered here cleanly.
    """
    yaml = require_yaml(program_hint)
    # Imported lazily after `require_yaml` confirms PyYAML is available so callers with an empty
    # dependency list that never call YAML helpers pay no parser import cost.
    import yamlio

    try:
        with open(path, encoding="utf-8") as fh:
            return [doc for doc in yamlio.load_all(fh) if doc is not None]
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
    """Read `(repo_rel_path, docs)` for every tracked `*.y*ml` file under `roots`."""
    try:
        rels = reporead.tracked_yaml(root, tuple(roots))
    except reporead.RepoReadError as err:
        raise AuditError(f"not a git checkout, or git could not list it: {err.err}") from err
    return [
        (rel, load_yaml_docs(os.path.join(root, rel), skip_unreadable=True, program_hint=program_hint))
        for rel in rels
    ]


def pv_backing(pv: dict[str, Any] | None) -> str:
    """Where a PersistentVolume's data lives, for a reader who has to inspect or delete it."""
    if not pv:
        return "-"
    spec = pv.get("spec") or {}
    attrs = (spec.get("csi") or {}).get("volumeAttributes") or {}
    if attrs.get("nfsPath"):
        return f"{attrs.get('nfsServer')}:{attrs.get('nfsPath')}"
    nfs = spec.get("nfs") or {}
    if nfs:
        return f"{nfs.get('server')}:{nfs.get('path')}"
    return (spec.get("csi") or {}).get("volumeHandle") or "-"
