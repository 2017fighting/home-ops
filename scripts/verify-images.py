"""Verify that every node can pull the target image set for a Talos + k8s upgrade (#166, ADR-0026 D3).

WHY THIS EXISTS. A manifest probe that answers 200 proves nothing: the 2026-10-31 upgrade
window kept finding images whose manifest answered 200 with blobs missing. A full, serial
`talosctl image pull` on every node is the only verification that counts.

WHAT IT DOES, in the order the upgrade needs it:
  1. KUBE-* + KUBELET, per k8s minor step from the cluster's live minor to the target minor
     (`talosctl upgrade-k8s` refuses a 2-minor jump), resolving intermediate minors via
     `dl.k8s.io/release/stable-<minor>.txt` and reading each step's `talosctl image k8s-bundle`.
  2. BOTH Image Factory installer schematics (base + nvidia) derived directly from
     `terraform/control-plane.yaml.tpl` and `terraform/main.tf` (cross-checked against
     `terraform/outputs.tf` so schematic drift fails loud with exit 2 rather than verifying the
     wrong installer).
  3. FULL PULL ON EVERY NODE, serially — `talosctl -n <node> image pull <ref>`, all nodes,
     one node at a time so slow pulls are attributable to the node they belong to.

SEAMS:
  - Pure planning & parsing (`normalize_version`, `read_schematics`, `k8s_minor_chain`,
    `parse_k8s_bundle`, `node_addresses`, `build_plan`, `render`) need no cluster or network.
  - External reads (`kubectl`, `talosctl`, `dl.k8s.io` stable-patch lookup) sit behind explicit
    callables so offline contract tests exercise every failure mode without a cluster.

Usage:  mise run verify-images [--talos vX.Y.Z] [--k8s vX.Y.Z] [--nodes a,b,c] [--dry-run]
Exit:   the audit family's 0/1/2 (`scripts/audit_common.py`):
          0  verified everywhere (one OK line on stdout; `--dry-run` prints plan on stdout)
          1  at least one reference failed to pull (stderr only)
          2  could not look (missing tool, unreachable cluster, schematic drift, bad version)
Streams: live progress, retries, heartbeats, and failures go to stderr; stdout carries only the
         final `OK` line (or `--dry-run` plan), matching `audit_common.emit`.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import TextIO
import urllib.error
import urllib.request

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from audit_common import AuditError, Outcome, emit, run_cli  # noqa: E402
from clusterread import kubectl_json  # noqa: E402
import nodesmodel  # noqa: E402
import tfread  # noqa: E402

PROGRAM = "verify-images"
REPO = SCRIPTS_DIR.parent

K8S_IMAGES = (
    "kube-apiserver",
    "kube-controller-manager",
    "kube-scheduler",
    "kube-proxy",
)

DEFAULT_RETRIES = 3
DEFAULT_RETRY_DELAY = 5.0
DEFAULT_PULL_TIMEOUT = 1800.0
DEFAULT_HEARTBEAT = 30.0
DEFAULT_K8S_RELEASE_BASE_URL = "https://dl.k8s.io/release"

_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_INSTALLER_SCHEMATIC_RE = re.compile(r"factory\.talos\.dev/installer/([0-9a-f]{64}):")
_TALOS_CLIENT_VERSION_RE = re.compile(r"\bTalos\s+(v?\d+\.\d+\.\d+)\b")


@dataclass(frozen=True)
class Schematics:
    """The two Talos Image Factory schematic IDs derived from `terraform/`."""

    base: str
    nvidia: str


@dataclass(frozen=True)
class UpgradePlan:
    """Complete verified upgrade pull plan before any node pull starts."""

    live_k8s: str
    target_k8s: str
    target_talos: str
    client_talos: str
    nodes: tuple[str, ...]
    steps: tuple[str, ...]
    refs: tuple[str, ...]
    schematics: Schematics


@dataclass(frozen=True)
class PullResult:
    """Pull outcome for one image reference across all target nodes."""

    ref: str
    ok_nodes: int
    total_nodes: int
    failure_detail: str | None = None


@dataclass(frozen=True)
class Assessment:
    """Summary of serial pulls across every planned reference and node."""

    plan: UpgradePlan
    results: tuple[PullResult, ...]

    @property
    def failed(self) -> tuple[PullResult, ...]:
        return tuple(r for r in self.results if r.failure_detail is not None)


def normalize_version(raw: str) -> str:
    """Normalize `X.Y.Z` or `vX.Y.Z` to `vX.Y.Z`, raising `AuditError` otherwise."""
    text = raw.strip()
    m = _VERSION_RE.fullmatch(text)
    if not m:
        raise AuditError(f"invalid version {raw!r}: expected vX.Y.Z")
    major, minor, patch = (int(part) for part in m.groups())
    return f"v{major}.{minor}.{patch}"


def minor_key(version: str) -> tuple[int, int]:
    """Return `(major, minor)` from a normalized `vX.Y.Z` string."""
    norm = normalize_version(version)
    major_s, minor_s, _ = norm[1:].split(".")
    return int(major_s), int(minor_s)


def _strip_yaml_line_comments(text: str) -> str:
    lines = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        lines.append(line.split(" #", 1)[0])
    return "\n".join(lines)


def _read_text(path: pathlib.Path, label: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as err:
        raise AuditError(f"cannot read {label}: {err}") from err


def _extract_single_schematic(text: str, source: str) -> str:
    ids = sorted(set(_INSTALLER_SCHEMATIC_RE.findall(text)))
    if len(ids) != 1:
        raise AuditError(
            f"{source}: expected 1 Image Factory installer schematic id, found {len(ids)} ({ids})"
        )
    return ids[0]


def _read_output_schematic(outputs_text: str) -> str:
    """The one output this check cross-cuts, read by the shared HCL reader (`tfread`)."""
    body = tfread.hcl_output_body(tfread.hcl_without_comments(outputs_text), "talos_schematic_id")
    if body.reason is tfread.Reason.UNBALANCED:
        raise AuditError('terraform/outputs.tf: `output "talos_schematic_id"` braces do not balance')
    if body.value is None:
        raise AuditError('terraform/outputs.tf: missing `output "talos_schematic_id"`')
    attrs = tfread.hcl_attrs(body.value)
    if not attrs.ok or attrs.value is None:
        raise AuditError(
            f'terraform/outputs.tf: cannot parse `output "talos_schematic_id"`: {attrs.detail}'
        )
    val = tfread.unquote(attrs.value.get("value", ""))
    if not val or not re.fullmatch(r"[0-9a-f]{64}", val):
        raise AuditError(
            f'terraform/outputs.tf: `talos_schematic_id` value {val!r} is not a 64-hex schematic id'
        )
    return val


def read_schematics(repo_root: pathlib.Path = REPO) -> Schematics:
    """Derive base and nvidia Talos Image Factory schematic IDs from `terraform/`."""
    tpl_path = repo_root / "terraform" / "control-plane.yaml.tpl"
    main_path = repo_root / "terraform" / "main.tf"
    outputs_path = repo_root / "terraform" / "outputs.tf"

    tpl_text = _strip_yaml_line_comments(_read_text(tpl_path, "terraform/control-plane.yaml.tpl"))
    base = _extract_single_schematic(tpl_text, "terraform/control-plane.yaml.tpl")

    main_hcl = tfread.hcl_without_comments(_read_text(main_path, "terraform/main.tf"))
    nvidia = _extract_single_schematic(main_hcl, "terraform/main.tf")

    output_id = _read_output_schematic(_read_text(outputs_path, "terraform/outputs.tf"))
    if output_id != base:
        raise AuditError(
            f"schematic mismatch: terraform/control-plane.yaml.tpl has {base} but "
            f"terraform/outputs.tf `talos_schematic_id` has {output_id}"
        )
    if base == nvidia:
        raise AuditError(
            f"terraform/control-plane.yaml.tpl and terraform/main.tf both declare {base}; "
            "expected distinct base and nvidia schematic ids"
        )
    return Schematics(base=base, nvidia=nvidia)


def parse_talos_client_version(output: str) -> str:
    """Extract normalized `vX.Y.Z` from `talosctl version --client --short`."""
    m = _TALOS_CLIENT_VERSION_RE.search(output)
    if not m:
        raise AuditError("cannot read the talosctl client version")
    return normalize_version(m.group(1))


def parse_k8s_server_version(doc: Mapping[str, object]) -> str:
    """Extract normalized `vX.Y.Z` from `kubectl version -o json`."""
    server = doc.get("serverVersion")
    if not isinstance(server, Mapping):
        raise AuditError("cannot read the cluster's k8s version (kubectl version -o json)")
    git_ver = server.get("gitVersion")
    if not isinstance(git_ver, str) or not git_ver:
        raise AuditError("cannot read serverVersion.gitVersion from kubectl version")
    return normalize_version(git_ver)


def node_addresses(items: Sequence[Mapping[str, object]]) -> tuple[str, ...]:
    """The InternalIPs to pull on, or this member's own answer to an unusable read.

    The extraction is `nodesmodel`'s (#474) — one copy of the walk for both verifiers. What
    is spelled HERE is what only this member can say: `--nodes` exists, so an empty read is
    an instruction rather than a refusal to report at all, which is why this member raises
    where `spegel-verify` returns `refuse_empty("nodes")`.
    """
    read = nodesmodel.nodes_from_items(items)
    if (why := read.reason()) is not None:
        raise AuditError(why)
    if not read.nodes:
        raise AuditError("no nodes found — pass --nodes")
    return read.addresses


def parse_nodes_arg(raw: str) -> tuple[str, ...]:
    """Split comma- or space-separated `--nodes` / `NODES` override."""
    nodes = tuple(part for part in re.split(r"[,\s]+", raw.strip()) if part)
    if not nodes:
        raise AuditError("no nodes found — pass --nodes")
    return nodes


def _last_non_empty_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _retry_operation(
    label: str,
    fn: Callable[[], tuple[int, str]],
    *,
    retries: int,
    retry_delay: float,
    sleep_fn: Callable[[float], None],
    err_stream: TextIO,
) -> tuple[int, str]:
    attempt = 1
    delay = retry_delay
    while True:
        rc, output = fn()
        if rc == 0 or attempt >= retries:
            return rc, output
        detail = _last_non_empty_line(output)
        err_stream.write(
            f"    {label} failed (exit {rc}): {detail}\n"
            f"    attempt {attempt + 1}/{retries} again in {delay:g}s\n"
        )
        err_stream.flush()
        sleep_fn(delay)
        attempt += 1
        delay *= 3


def default_fetch_stable_k8s(
    major: int,
    minor: int,
    *,
    base_url: str = DEFAULT_K8S_RELEASE_BASE_URL,
    timeout: float = 60.0,
) -> str:
    """Fetch `stable-<major>.<minor>.txt` using stdlib `urllib.request`."""
    url = f"{base_url.rstrip('/')}/stable-{major}.{minor}.txt"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise AuditError(f"cannot fetch {url}: {err}") from err
    line = _last_non_empty_line(body)
    if not line:
        raise AuditError(f"empty response from {url}")
    return line


def k8s_minor_chain(
    live_k8s: str,
    target_k8s: str,
    *,
    fetch_stable: Callable[[int, int], str] = default_fetch_stable_k8s,
    retries: int = DEFAULT_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    sleep_fn: Callable[[float], None] = time.sleep,
    err_stream: TextIO = sys.stderr,
) -> tuple[str, ...]:
    """Compute every intermediate minor step plus the exact target k8s version."""
    live_norm = normalize_version(live_k8s)
    target_norm = normalize_version(target_k8s)
    live_major, live_minor = minor_key(live_norm)
    target_major, target_minor = minor_key(target_norm)
    if (target_major, target_minor) < (live_major, live_minor):
        raise AuditError(
            f"target k8s {target_norm} is older than the cluster's {live_norm} — downgrades are not "
            "this script's job (see the plan's Rollback section)"
        )
    if target_major != live_major:
        raise AuditError(
            f"target k8s {target_norm} crosses major version from {live_norm} — refusing to guess"
        )
    if target_minor == live_minor:
        return (target_norm,)

    steps: list[str] = []
    for minor in range(live_minor + 1, target_minor):
        url_label = f"fetch stable-{live_major}.{minor}.txt"

        def _fetch_once(m: int = minor) -> tuple[int, str]:
            try:
                return 0, fetch_stable(live_major, m)
            except AuditError as err:
                return 1, str(err)

        rc, output = _retry_operation(
            url_label,
            _fetch_once,
            retries=retries,
            retry_delay=retry_delay,
            sleep_fn=sleep_fn,
            err_stream=err_stream,
        )
        if rc != 0:
            raise AuditError(
                f"cannot resolve the latest patch of {live_major}.{minor} ({output}) — "
                "this derivation needs outbound HTTPS; retry when dl.k8s.io answers"
            )
        steps.append(normalize_version(output))
    steps.append(target_norm)
    return tuple(steps)


def parse_k8s_bundle(bundle_text: str, version: str) -> list[str]:
    """Extract control-plane, kubelet, pause, and etcd image refs from `talosctl image k8s-bundle`."""
    lines = [line.strip() for line in bundle_text.splitlines() if line.strip()]

    def _first_match(prefix: str, label: str) -> str:
        for line in lines:
            if line.startswith(prefix):
                return line
        raise AuditError(f"talosctl reported no {label} for {version} — refusing to verify a guess")

    refs = [_first_match(f"registry.k8s.io/{img}:", img) for img in K8S_IMAGES]
    refs.append(_first_match("ghcr.io/siderolabs/kubelet:", "kubelet image"))
    refs.append(_first_match("registry.k8s.io/pause:", "pause image"))
    refs.append(_first_match("registry.k8s.io/etcd:", "etcd image"))
    return refs


def build_plan(
    *,
    live_k8s: str,
    target_k8s: str | None,
    target_talos: str | None,
    client_talos: str,
    nodes: tuple[str, ...],
    schematics: Schematics,
    fetch_stable: Callable[[int, int], str] = default_fetch_stable_k8s,
    fetch_bundle: Callable[[str], str],
    retries: int = DEFAULT_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    sleep_fn: Callable[[float], None] = time.sleep,
    err_stream: TextIO = sys.stderr,
) -> UpgradePlan:
    """Validate version constraints and construct the deduplicated ordered pull plan."""
    live_norm = normalize_version(live_k8s)
    client_norm = normalize_version(client_talos)
    talos_norm = normalize_version(target_talos) if target_talos else client_norm
    k8s_norm = normalize_version(target_k8s) if target_k8s else live_norm

    if minor_key(client_norm) != minor_key(talos_norm):
        raise AuditError(
            f"talosctl {client_norm} cannot say which etcd/{talos_norm} ships — 'mise install' "
            "the talosctl that matches the target minor (the upgrade plan's preflight requires it anyway)"
        )

    steps = k8s_minor_chain(
        live_norm,
        k8s_norm,
        fetch_stable=fetch_stable,
        retries=retries,
        retry_delay=retry_delay,
        sleep_fn=sleep_fn,
        err_stream=err_stream,
    )

    refs: list[str] = []
    seen: set[str] = set()

    def _add(ref: str) -> None:
        if ref not in seen:
            seen.add(ref)
            refs.append(ref)

    for step in steps:
        def _bundle_once(ver: str = step) -> tuple[int, str]:
            try:
                return 0, fetch_bundle(ver)
            except AuditError as err:
                return 1, str(err)

        rc, bundle_out = _retry_operation(
            f"talosctl image k8s-bundle {step}",
            _bundle_once,
            retries=retries,
            retry_delay=retry_delay,
            sleep_fn=sleep_fn,
            err_stream=err_stream,
        )
        if rc != 0:
            raise AuditError(
                f"cannot read the k8s image bundle for {step} (talosctl {client_norm}): {bundle_out}"
            )
        for ref in parse_k8s_bundle(bundle_out, step):
            _add(ref)

    _add(f"factory.talos.dev/installer/{schematics.base}:{talos_norm}")
    _add(f"factory.talos.dev/installer/{schematics.nvidia}:{talos_norm}")

    return UpgradePlan(
        live_k8s=live_norm,
        target_k8s=k8s_norm,
        target_talos=talos_norm,
        client_talos=client_norm,
        nodes=nodes,
        steps=steps,
        refs=tuple(refs),
        schematics=schematics,
    )


def format_plan(plan: UpgradePlan, *, dry_run: bool = False) -> str:
    """Format the plan header (and reference list when `dry_run=True`)."""
    lines = [
        ":: plan",
        f"{PROGRAM}: target: Talos {plan.target_talos}, k8s {plan.target_k8s} (cluster now {plan.live_k8s})",
        f"{PROGRAM}: nodes: {' '.join(plan.nodes)} ({len(plan.nodes)})",
        f"{PROGRAM}: k8s steps: {' '.join(plan.steps)}",
        f"{PROGRAM}: {len(plan.refs)} reference(s), each to be pulled completely on every node",
    ]
    if dry_run:
        lines.extend(f"    {ref}" for ref in plan.refs)
        lines.append(f"{PROGRAM}: dry run: nothing pulled, nothing verified")
    return "\n".join(lines)


def _run_talosctl_pull(
    node: str,
    ref: str,
    *,
    pull_timeout: float,
    heartbeat: float,
    err_stream: TextIO,
    monotonic_fn: Callable[[], float] = time.monotonic,
    popen_fn: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
) -> tuple[int, str]:
    """Run `talosctl -n <node> image pull <ref>` with watchdog timeout and heartbeats."""
    with tempfile.TemporaryFile(mode="w+b") as capture:
        try:
            proc = popen_fn(
                ["talosctl", "-n", node, "image", "pull", ref],
                stdout=capture,
                stderr=subprocess.STDOUT,
            )
        except FileNotFoundError as err:
            raise AuditError("talosctl not found in PATH — run 'mise install'") from err

        start = monotonic_fn()
        next_hb = start + heartbeat if heartbeat > 0 else float("inf")
        timed_out = False

        while True:
            now = monotonic_fn()
            remaining = (start + pull_timeout) - now if pull_timeout > 0 else float("inf")
            if remaining <= 0:
                timed_out = True
                proc.kill()
                proc.wait()
                break
            wait_for = min(remaining, max(0.0, next_hb - now)) if next_hb < float("inf") else remaining
            try:
                rc = proc.wait(timeout=wait_for if wait_for < float("inf") else None)
                break
            except subprocess.TimeoutExpired:
                now = monotonic_fn()
                if pull_timeout > 0 and (now - start) >= pull_timeout:
                    timed_out = True
                    proc.kill()
                    proc.wait()
                    break
                if now >= next_hb:
                    elapsed = int(now - start)
                    err_stream.write(
                        f"           {ref} on {node}: still running ({elapsed}s) — "
                        "a cold Image Factory build takes minutes; a hang does not progress\n"
                    )
                    err_stream.flush()
                    next_hb += heartbeat

        capture.seek(0)
        output = capture.read().decode("utf-8", errors="replace")
        if timed_out:
            detail = _last_non_empty_line(output)
            suffix = f" ({detail})" if detail else ""
            return 124, f"timed out after {pull_timeout:g}s{suffix}"
        return rc, output


def verify_plan(
    plan: UpgradePlan,
    *,
    pull_fn: Callable[[str, str], tuple[int, str]] | None = None,
    retries: int = DEFAULT_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    pull_timeout: float = DEFAULT_PULL_TIMEOUT,
    heartbeat: float = DEFAULT_HEARTBEAT,
    sleep_fn: Callable[[float], None] = time.sleep,
    err_stream: TextIO = sys.stderr,
) -> Assessment:
    """Pull every planned reference serially across every node and collect results."""
    runner = pull_fn or (
        lambda node, ref: _run_talosctl_pull(
            node,
            ref,
            pull_timeout=pull_timeout,
            heartbeat=heartbeat,
            err_stream=err_stream,
        )
    )
    err_stream.write(format_plan(plan, dry_run=False) + "\n")
    err_stream.write(":: pull every reference on every node (serial — a queued pull proves nothing about the node)\n")
    err_stream.flush()

    total = len(plan.refs)
    total_nodes = len(plan.nodes)
    results: list[PullResult] = []
    for idx, ref in enumerate(plan.refs, 1):
        ok = 0
        detail: str | None = None
        for node in plan.nodes:
            rc, output = _retry_operation(
                f"pull {ref} on {node}",
                lambda n=node, r=ref: runner(n, r),
                retries=retries,
                retry_delay=retry_delay,
                sleep_fn=sleep_fn,
                err_stream=err_stream,
            )
            if rc == 0:
                ok += 1
            elif detail is None:
                detail = f"{node}: {_last_non_empty_line(output) or f'exit {rc}'}"
        if detail is None:
            err_stream.write(f"  [{idx:2d}/{total:2d}] {ref:<62s} ok {ok}/{total_nodes}\n")
        else:
            err_stream.write(
                f"  [{idx:2d}/{total:2d}] {ref:<62s} FAILED {ok}/{total_nodes}  {detail}\n"
            )
        err_stream.flush()
        results.append(PullResult(ref=ref, ok_nodes=ok, total_nodes=total_nodes, failure_detail=detail))
    return Assessment(plan=plan, results=tuple(results))


def render(assessment: Assessment) -> Outcome:
    """Project `Assessment` into `audit_common.Outcome`."""
    failed = assessment.failed
    total = len(assessment.plan.refs)
    node_count = len(assessment.plan.nodes)
    if not failed:
        return Outcome.clean(
            f"OK — {total} reference(s) verified, each pulled completely on {node_count}/{node_count} node(s)"
        )
    return Outcome.found(
        summary=f"FAIL — {len(failed)} of {total} reference(s) did not pull everywhere:",
        details=tuple(f"    {item.ref}" for item in failed),
        epilogue=(
            "\n"
            "  Check that the reference exists upstream (the tag, not just the manifest — a\n"
            "  full pull is the only proof), and for an installer image that the Image\n"
            "  Factory can build that schematic at that Talos version. A pull that hangs\n"
            "  rather than erroring is the WAN/proxy path, not the image."
        ),
    )


def _talosctl_client_version() -> str:
    try:
        proc = subprocess.run(
            ["talosctl", "version", "--client", "--short"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as err:
        raise AuditError(
            "talosctl not found in PATH — run 'mise install' in the checkout "
            "(mise tools are project-scoped)"
        ) from err
    if proc.returncode != 0:
        raise AuditError("cannot read the talosctl client version")
    return parse_talos_client_version(proc.stdout)


def _talosctl_k8s_bundle(version: str) -> str:
    try:
        proc = subprocess.run(
            ["talosctl", "image", "k8s-bundle", "--k8s-version", version],
            capture_output=True,
            text=True,
            check=False,
            timeout=60.0,
        )
    except FileNotFoundError as err:
        raise AuditError("talosctl not found in PATH — run 'mise install'") from err
    except subprocess.TimeoutExpired as err:
        raise AuditError(f"talosctl image k8s-bundle {version} timed out") from err
    if proc.returncode != 0:
        detail = _last_non_empty_line(proc.stderr or proc.stdout)
        raise AuditError(detail or f"talosctl exited {proc.returncode}")
    return proc.stdout


def _env_positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    if raw.isdigit() and int(raw) >= 1:
        return int(raw)
    raise AuditError(f"{name}={raw!r} must be a positive integer")


def _env_positive_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError as err:
        raise AuditError(f"{name}={raw!r} must be a positive number") from err
    if val <= 0:
        raise AuditError(f"{name}={raw!r} must be positive")
    return val


def _parse_args(argv: Sequence[str] | None, env: Mapping[str, str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Verify every node can pull the target image set for a Talos + k8s upgrade.",
    )
    parser.add_argument("--talos", default=env.get("TALOS_VERSION", ""), help="target Talos version (vX.Y.Z)")
    parser.add_argument("--k8s", default=env.get("K8S_VERSION", ""), help="target k8s version (vX.Y.Z)")
    parser.add_argument("--nodes", default=env.get("NODES", ""), help="comma-separated node IPs")
    parser.add_argument("--dry-run", action="store_true", help="print what would be verified, then stop")
    parser.add_argument("--repo", type=pathlib.Path, default=REPO, help="repository root for terraform schematics")
    try:
        return parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as err:
        if err.code == 0:
            raise
        raise AuditError(f"invalid arguments (exit {err.code}; see --help)") from None


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    out_stream: TextIO = sys.stdout,
    err_stream: TextIO = sys.stderr,
    kubectl: Callable[..., dict] | None = None,
    talos_client_version: Callable[[], str] | None = None,
    fetch_bundle: Callable[[str], str] | None = None,
    fetch_stable: Callable[[int, int], str] | None = None,
    pull_fn: Callable[[str, str], tuple[int, str]] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> int:
    env = os.environ if environ is None else environ
    args = _parse_args(argv, env)

    if which("talosctl") is None:
        raise AuditError(
            "talosctl not found in PATH — run 'mise install' in the checkout "
            "(mise tools are project-scoped)"
        )
    if which("kubectl") is None:
        raise AuditError(
            "kubectl not found in PATH — run 'mise install' in the checkout "
            "(mise tools are project-scoped)"
        )

    retries = _env_positive_int(env, "VERIFY_RETRIES", DEFAULT_RETRIES)
    retry_delay = _env_positive_float(env, "VERIFY_RETRY_DELAY", DEFAULT_RETRY_DELAY)
    pull_timeout = _env_positive_float(env, "VERIFY_PULL_TIMEOUT", DEFAULT_PULL_TIMEOUT)
    heartbeat = _env_positive_float(env, "VERIFY_HEARTBEAT", DEFAULT_HEARTBEAT)
    release_base = env.get("VERIFY_K8S_RELEASE_BASE_URL", DEFAULT_K8S_RELEASE_BASE_URL)

    read_k8s = kubectl_json if kubectl is None else kubectl
    read_talos_ver = _talosctl_client_version if talos_client_version is None else talos_client_version
    read_bundle = _talosctl_k8s_bundle if fetch_bundle is None else fetch_bundle
    read_stable = (
        (lambda maj, m: default_fetch_stable_k8s(maj, m, base_url=release_base))
        if fetch_stable is None
        else fetch_stable
    )

    client_talos = read_talos_ver()
    live_k8s = parse_k8s_server_version(read_k8s("version"))
    nodes = parse_nodes_arg(args.nodes) if args.nodes else node_addresses(read_k8s("get", "nodes").get("items") or [])
    schematics = read_schematics(args.repo)

    plan = build_plan(
        live_k8s=live_k8s,
        target_k8s=args.k8s or None,
        target_talos=args.talos or None,
        client_talos=client_talos,
        nodes=nodes,
        schematics=schematics,
        fetch_stable=read_stable,
        fetch_bundle=read_bundle,
        retries=retries,
        retry_delay=retry_delay,
        err_stream=err_stream,
    )

    if args.dry_run:
        out_stream.write(format_plan(plan, dry_run=True) + "\n")
        out_stream.flush()
        return 0

    assessed = verify_plan(
        plan,
        pull_fn=pull_fn,
        retries=retries,
        retry_delay=retry_delay,
        pull_timeout=pull_timeout,
        heartbeat=heartbeat,
        err_stream=err_stream,
    )
    return emit(PROGRAM, render(assessed))


if __name__ == "__main__":
    raise SystemExit(run_cli(PROGRAM, main))
