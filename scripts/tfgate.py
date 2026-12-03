#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Gated Terraform apply, encrypted R2 state snapshot, and PATH shim behind one deep module (ADR-0011).

This module collapses the shared operational gates and credential plumbing across
`scripts/tf-apply.sh`, `scripts/tf-snapshot.sh`, and `scripts/bin/terraform`:

  * Single-pass `sops -d --output-type json` credential decryption with non-empty checks
    (used by `apply`, `snapshot`, and `shim`, retiring duplicate `--extract` calls).
  * `tfread.py`-backed parsing of `terraform { backend "s3" { ... } }` in `backend.tf`
    (replacing comment-unaware `grep`/`sed`).
  * Pure-Python plan destroy guard over `terraform show -json tfplan` (no `jq` dependency).
  * `scripts/bin/terraform` is a thin adapter over `tfgate.py shim`, sharing
    `read_r2_credentials` and `_real_terraform` across manual `PATH` invocations and
    gated applies alike.
"""

from __future__ import annotations

import datetime
import filecmp
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import tfread  # noqa: E402

ATTEMPTS = 5
AGE_RECIPIENT_RE = re.compile(r"age1[0-9a-z]{20,}")
S3_ENDPOINT_RE = re.compile(
    r"^https://[A-Za-z0-9_.-]+(?::\d+)?$|^http://(?:127\.0\.0\.1|localhost)(?::\d+)?$"
)


class GateError(Exception):
    """Raised when a Terraform apply gate or R2 snapshot step refuses or fails."""


@dataclass(frozen=True)
class RootSpec:
    """Per-root policy differences for gated apply."""

    root: str
    label: str
    exempt_types: frozenset[str]
    post: tuple[str, ...]
    creds: str


ROOTS: dict[str, RootSpec] = {
    "terraform": RootSpec(
        root="terraform",
        label="tf-apply",
        exempt_types=frozenset({"proxmox_download_file"}),
        post=("snapshot", "spegel"),
        creds="main",
    ),
    # No exempt types, deliberately: this root's normal plan is a no-op, so a delete here is
    # always a decision. ADR-0051's cutover is the one plan that destroys on purpose (19
    # objects, retiring the per-name Access applications) and the gate REFUSES it by design —
    # `terraform/cloudflare/README.md` ("Cutover") carries the by-hand sequence. Adding those
    # types here instead would buy one convenient apply at the price of a gate that never
    # notices a DNS record or an Access application being deleted, ever again.
    "terraform/cloudflare": RootSpec(
        root="terraform/cloudflare",
        label="tf-cloudflare-apply",
        exempt_types=frozenset(),
        post=("snapshot",),
        creds="cloudflare",
    ),
}


@dataclass(frozen=True)
class BackendConfig:
    """Parsed `terraform { backend "s3" { ... } }` target."""

    bucket: str
    key: str
    endpoint: str


def _require_tool(name: str, hint: str = "mise install") -> None:
    if shutil.which(name) is None:
        raise GateError(f"{name} not found in PATH ({hint})")


def read_sops_json(
    path: pathlib.Path,
    required: Sequence[str],
    *,
    missing_msg: str | None = None,
    decrypt_msg: str | None = None,
    optional_pairs: Sequence[tuple[str, str]] = (),
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Decrypt a SOPS YAML file once as JSON and validate non-empty required/paired keys."""
    if not path.is_file() or not os.access(path, os.R_OK):
        raise GateError(missing_msg or f"{path} is missing")
    _require_tool("sops")
    proc = subprocess.run(
        ["sops", "-d", "--output-type", "json", str(path)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise GateError(
            decrypt_msg
            or f"cannot decrypt {path} (age key missing? ~/.config/sops/age/keys.txt)"
        )
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError as err:
        raise GateError(f"{path} decrypted to invalid JSON: {err}") from err
    if not isinstance(doc, dict):
        raise GateError(f"{path} did not decrypt to a mapping")

    out: dict[str, str] = {}
    for key in required:
        val = doc.get(key)
        if not isinstance(val, str) or not val:
            raise GateError(f"{path} missing or empty `{key}`")
        out[key] = val

    for first, second in optional_pairs:
        if first in doc or second in doc:
            v1, v2 = doc.get(first), doc.get(second)
            if not isinstance(v1, str) or not v1 or not isinstance(v2, str) or not v2:
                raise GateError(
                    f"optional pair `{first}`/`{second}` in {path} is incomplete or empty — "
                    f"write both or drop both (ADR-0029)"
                )
            out[first] = v1
            out[second] = v2
    return out


def read_r2_credentials(
    repo_root: pathlib.Path,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Decrypt and validate the R2 state-backend S3 credential pair (ADR-0011)."""
    creds = repo_root / "terraform" / "r2-credentials.sops.yaml"
    data = read_sops_json(
        creds,
        ("TF_BACKEND_ACCESS_KEY_ID", "TF_BACKEND_SECRET_ACCESS_KEY"),
        missing_msg=(
            f"{creds} is missing — it holds the R2 state-backend pair AND the snapshot "
            f"token (ADR-0011); see CLAUDE.md Secrets"
        ),
        env=env,
    )
    return data["TF_BACKEND_ACCESS_KEY_ID"], data["TF_BACKEND_SECRET_ACCESS_KEY"]


def read_backend(backend_path: pathlib.Path) -> BackendConfig:
    """Parse `bucket`, `key`, and `endpoints.s3` from `backend.tf` via `tfread`."""
    if not backend_path.is_file() or not os.access(backend_path, os.R_OK):
        raise GateError(
            f"no backend declaration at {backend_path} — cannot tell which object holds "
            f"this root's state"
        )
    stripped = tfread.hcl_without_comments(backend_path.read_text(encoding="utf-8"))
    body = tfread.hcl_terraform_backend_body(stripped, "s3")
    if not body.ok or body.value is None:
        raise GateError(
            f"{backend_path} does not declare `terraform {{ backend \"s3\" {{ ... }} }}` "
            f"({body.reason.value if body.reason else 'unreadable'})"
        )
    attrs_read = tfread.hcl_locals_attrs(body.value)
    if not attrs_read.ok or attrs_read.value is None:
        raise GateError(f"{backend_path} backend body could not be parsed")
    attrs = attrs_read.value

    bucket = tfread.unquote(attrs.get("bucket", ""))
    key = tfread.unquote(attrs.get("key", ""))
    ep_read = tfread.hcl_get(attrs, "endpoints", "s3")
    raw_endpoint = tfread.unquote(ep_read.value) if ep_read.ok and ep_read.value else None
    endpoint = raw_endpoint.rstrip("/") if raw_endpoint else None
    if not bucket or not key or not endpoint or not S3_ENDPOINT_RE.match(endpoint):
        raise GateError(
            f"{backend_path} does not declare bucket / key / endpoints.s3 — cannot derive "
            f"where this root's state lives"
        )
    return BackendConfig(bucket=bucket, key=key, endpoint=endpoint)


def read_age_recipient(sops_yaml: pathlib.Path) -> str:
    """Return the first age1... recipient from `.sops.yaml`."""
    if not sops_yaml.is_file():
        raise GateError(f"{sops_yaml} is missing")
    match = AGE_RECIPIENT_RE.search(sops_yaml.read_text(encoding="utf-8"))
    if not match:
        raise GateError(f"no age recipient found in {sops_yaml}")
    return match.group(0)


def plan_has_non_exempt_delete(plan_json_text: str, exempt_types: frozenset[str]) -> bool:
    """True when `terraform show -json tfplan` contains any non-exempt delete/replace."""
    try:
        plan = json.loads(plan_json_text)
    except json.JSONDecodeError as err:
        raise GateError(
            f"cannot read the plan JSON — refusing to apply what this gate cannot inspect: {err}"
        ) from err
    if not isinstance(plan, dict):
        raise GateError("plan JSON is not an object — refusing to apply")
    changes = plan.get("resource_changes")
    if changes is None:
        return False
    if not isinstance(changes, list):
        raise GateError("plan JSON `resource_changes` is not a list — refusing to apply")
    for rc in changes:
        if not isinstance(rc, dict):
            continue
        actions = (rc.get("change") or {}).get("actions") or ()
        if "delete" in actions and rc.get("type") not in exempt_types:
            return True
    return False


def _provider_env(
    spec: RootSpec,
    root_dir: pathlib.Path,
    base_env: Mapping[str, str],
) -> dict[str, str]:
    env = dict(base_env)
    if spec.creds == "main":
        for var in ("PROXMOX_VE_ENDPOINT", "PROXMOX_VE_API_TOKEN", "PROXMOX_VE_INSECURE"):
            if not env.get(var):
                raise GateError(
                    f"{var} is unset — run this from an interactive shell (chezmoi env.d)"
                )
        reg_creds = root_dir / "registry-credentials.sops.yaml"
        data = read_sops_json(
            reg_creds,
            ("GHCR_USERNAME", "GHCR_TOKEN"),
            missing_msg=(
                "registry-credentials.sops.yaml missing — it holds the node registry "
                "credential (ADR-0029)"
            ),
            optional_pairs=(("DOCKERHUB_USERNAME", "DOCKERHUB_TOKEN"),),
            env=env,
        )
        env["TF_VAR_ghcr_username"] = data["GHCR_USERNAME"]
        env["TF_VAR_ghcr_token"] = data["GHCR_TOKEN"]
        if "DOCKERHUB_TOKEN" in data:
            env["TF_VAR_dockerhub_username"] = data["DOCKERHUB_USERNAME"]
            env["TF_VAR_dockerhub_token"] = data["DOCKERHUB_TOKEN"]
        return env

    if spec.creds == "cloudflare":
        # ONE secret, because the root declares ONE credential variable (ADR-0051 retired
        # `TF_VAR_authelia_oidc_client_secret` with the Authelia-backed Access IdP). A pair
        # listed here that the file no longer carries is not a nicety: `read_sops_json`
        # refuses a missing key, so the gate would fail on every apply of a root that is
        # perfectly healthy — the reverse of what a gate is for.
        #
        # `TF_VAR_access_allowed_idp_ids` rides in the same file because it is an
        # ACCOUNT fact, not a secret and not a default `variables.tf` may carry: the one
        # Access application left (ADR-0051) names the account's own IdPs by UUID, and a
        # wrong or missing list is refused by that resource's precondition rather than
        # shipped. It is written as a JSON array STRING, which is what `TF_VAR_` parses.
        cf_creds = root_dir / "secrets.sops.yaml"
        data = read_sops_json(
            cf_creds,
            ("CLOUDFLARE_API_TOKEN", "TF_VAR_access_allowed_idp_ids"),
            missing_msg="secrets.sops.yaml missing — it holds the edge token (ADR-0020)",
            env=env,
        )
        env["CLOUDFLARE_API_TOKEN"] = data["CLOUDFLARE_API_TOKEN"]
        env["TF_VAR_access_allowed_idp_ids"] = data["TF_VAR_access_allowed_idp_ids"]
        return env

    raise GateError(f"unknown credentials profile {spec.creds!r}")


def _git_clean_and_ff_pull(
    repo_root: pathlib.Path,
    label: str,
    *,
    env: Mapping[str, str],
    sleep_fn: Callable[[float], None],
) -> None:
    for diff_args in (["diff", "--quiet"], ["diff", "--cached", "--quiet"]):
        proc = subprocess.run(["git", "-C", str(repo_root), *diff_args], env=env, check=False)
        if proc.returncode != 0:
            raise GateError("dirty worktree — commit or stash first")

    up = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "@{u}"],
        capture_output=True,
        env=env,
        check=False,
    )
    if up.returncode != 0:
        raise GateError(
            "this branch has no upstream — 'git push -u origin <branch>' once, so the gate "
            "can tell a stale checkout from a current one"
        )

    fetched = False
    for attempt in range(1, 4):
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "fetch", "--quiet", "origin"],
            env=env,
            check=False,
        )
        if proc.returncode == 0:
            fetched = True
            break
        if attempt < 3:
            print(
                f"{label}: fetching from origin failed (attempt {attempt}) — retrying",
                file=sys.stderr,
            )
            sleep_fn(attempt * 3)
    if not fetched:
        raise GateError(
            "cannot reach the remote — refusing to apply a checkout this gate cannot prove "
            "is current (this is a transport failure, not a divergence; retry)"
        )

    merge = subprocess.run(
        ["git", "-C", str(repo_root), "merge", "--ff-only", "--quiet", "@{u}"],
        env=env,
        check=False,
    )
    if merge.returncode != 0:
        raise GateError("cannot fast-forward — resolve divergence before applying")


def _real_terraform(repo_root: pathlib.Path, env: Mapping[str, str]) -> str:
    """Locate the real `terraform` binary on `PATH`, skipping any copy of `scripts/bin/terraform`."""
    shim = repo_root / "scripts" / "bin" / "terraform"
    has_shim = shim.is_file()
    for entry in (env.get("PATH") or "").split(os.pathsep):
        if not entry:
            continue
        candidate = pathlib.Path(entry) / "terraform"
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        if has_shim:
            try:
                if candidate.samefile(shim) or filecmp.cmp(candidate, shim, shallow=False):
                    continue
            except OSError:
                continue
        return str(candidate)
    raise GateError(
        "no real terraform on PATH — run 'mise install' (mise pins the version in .mise/config.toml)"
    )


def _check_terraform_version(*, terraform_bin: str = "terraform", env: Mapping[str, str]) -> None:
    mise_proc = subprocess.run(
        ["mise", "current", "terraform"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if mise_proc.returncode != 0:
        raise GateError("cannot read `mise current terraform` — run 'mise install'")
    want = mise_proc.stdout.strip().lstrip("v")

    tf_proc = subprocess.run(
        [terraform_bin, "version"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if tf_proc.returncode != 0:
        detail = tf_proc.stderr.strip() or tf_proc.stdout.strip() or "terraform version failed"
        raise GateError(detail)
    first_line = tf_proc.stdout.splitlines()[0] if tf_proc.stdout.splitlines() else ""
    parts = first_line.split()
    got = parts[1].lstrip("v") if len(parts) >= 2 else ""
    if want != got:
        raise GateError(f"terraform {got} but mise pins {want} — run 'mise install'")


def _init_from_mirror(
    repo_root: pathlib.Path,
    root_dir: pathlib.Path,
    label: str,
    *,
    terraform_bin: str = "terraform",
    env: Mapping[str, str],
    sleep_fn: Callable[[float], None],
) -> None:
    mirror = repo_root / ".terraform-provider-mirror"
    mirror.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tfrc_dir:
        rc_path = pathlib.Path(tfrc_dir) / "terraformrc"
        rc_path.write_text(
            "provider_installation {\n"
            "  filesystem_mirror {\n"
            f'    path    = "{mirror}"\n'
            '    include = ["registry.terraform.io/*/*"]\n'
            "  }\n"
            "  direct {\n"
            '    exclude = ["registry.terraform.io/*/*"]\n'
            "  }\n"
            "}\n",
            encoding="utf-8",
        )
        mirror_env = {**env, "TF_CLI_CONFIG_FILE": str(rc_path)}
        for attempt in range(1, 4):
            proc = subprocess.run(
                [terraform_bin, "init", "-input=false"],
                cwd=root_dir,
                env=mirror_env,
                stdout=subprocess.DEVNULL,
                check=False,
            )
            if proc.returncode == 0:
                return
            if attempt == 3:
                raise GateError(
                    "terraform init failed after 3 attempts — the provider mirror could not be "
                    "filled (registry or egress) or the R2 backend is unreachable"
                )
            print(
                f"{label}: init from the provider mirror failed (attempt {attempt}), filling it "
                f"from the registry",
                file=sys.stderr,
            )
            fill = subprocess.run(
                [terraform_bin, "providers", "mirror", str(mirror)],
                cwd=root_dir,
                env=env,
                stdout=subprocess.DEVNULL,
                check=False,
            )
            if fill.returncode != 0:
                print(
                    f"{label}: filling the provider mirror failed (attempt {attempt}) — "
                    f"registry or egress",
                    file=sys.stderr,
                )
            sleep_fn(2)


def run_apply(
    repo_root: pathlib.Path,
    root_rel: str,
    *,
    environ: Mapping[str, str] | None = None,
    input_fn: Callable[[str], str] = input,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], datetime.datetime] | None = None,
) -> int:
    """Run the gated Terraform plan + apply workflow for one root."""
    spec = ROOTS.get(root_rel)
    if spec is None:
        raise GateError("usage: bash scripts/tf-apply.sh <terraform|terraform/cloudflare>")

    base_env = dict(os.environ if environ is None else environ)

    _git_clean_and_ff_pull(repo_root, spec.label, env=base_env, sleep_fn=sleep_fn)
    access_key, secret_key = read_r2_credentials(repo_root, env=base_env)
    tf_bin = _real_terraform(repo_root, base_env)
    _check_terraform_version(terraform_bin=tf_bin, env=base_env)

    # Inject R2 credentials into terraform subprocesses only (never caller env, never via shim).
    r2_env = {
        **base_env,
        "AWS_ACCESS_KEY_ID": access_key,
        "AWS_SECRET_ACCESS_KEY": secret_key,
    }

    root_dir = repo_root / spec.root
    plan_file = root_dir / "tfplan"
    try:
        _init_from_mirror(
            repo_root, root_dir, spec.label, terraform_bin=tf_bin, env=r2_env, sleep_fn=sleep_fn
        )
        tf_env = _provider_env(spec, root_dir, r2_env)

        plan_proc = subprocess.run(
            [tf_bin, "plan", "-input=false", "-detailed-exitcode", "-out=tfplan"],
            cwd=root_dir,
            env=tf_env,
            check=False,
        )
        if plan_proc.returncode == 0:
            print(f"{spec.label}: no changes.")
            return 0
        if plan_proc.returncode != 2:
            raise GateError(
                f"plan failed ({plan_proc.returncode}) — if the output above names a state lock, "
                f"either another run is active or an INTERRUPTED one (timeout/SIGTERM) left it: "
                f"verify nobody else is applying, then run 'terraform force-unlock <ID>'. "
                f"use_lockfile keeps the lock as an object in R2 and killing terraform does NOT "
                f"remove it"
            )

        show_proc = subprocess.run(
            [tf_bin, "show", "-json", "tfplan"],
            cwd=root_dir,
            env=tf_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if show_proc.returncode != 0:
            raise GateError(
                "cannot read the plan JSON — refusing to apply what this gate cannot inspect"
            )
        if plan_has_non_exempt_delete(show_proc.stdout, spec.exempt_types):
            print(
                f"{spec.label}: plan destroys or replaces something; inspect it, then apply by "
                f"hand if intended",
                file=sys.stderr,
            )
            return 1

        print()
        try:
            answer = input_fn("Apply the plan above? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip() not in ("y", "Y"):
            print(f"{spec.label}: aborted.")
            return 1

        apply_proc = subprocess.run(
            [tf_bin, "apply", "tfplan"],
            cwd=root_dir,
            env=tf_env,
            check=False,
        )
        if apply_proc.returncode != 0:
            raise GateError(f"terraform apply failed ({apply_proc.returncode})")
    finally:
        plan_file.unlink(missing_ok=True)

    for check in spec.post:
        if check == "snapshot":
            try:
                run_snapshot(
                    repo_root,
                    spec.root,
                    environ=base_env,
                    sleep_fn=sleep_fn,
                    now_fn=now_fn,
                )
            except GateError as err:
                print(
                    f"{spec.label}: WARNING snapshot failed (apply succeeded): {err}",
                    file=sys.stderr,
                )
        elif check == "spegel":
            proc = subprocess.run(
                ["mise", "run", "spegel-verify"],
                cwd=repo_root,
                env=base_env,
                check=False,
            )
            if proc.returncode != 0:
                raise GateError(
                    "APPLIED, post-check failed: the mirror config is missing on at least one "
                    "node (#239 — the VM restart emptied /etc/cri/conf.d/hosts). Terraform and "
                    "the state snapshot are DONE; recreate the spegel pods "
                    "(kubectl -n spegel delete pod --all) and re-run 'mise run spegel-verify'"
                )
        else:
            raise GateError(f"unknown post-check '{check}' in RootSpec")
    return 0


def _check_curl_sigv4(*, env: Mapping[str, str]) -> None:
    _require_tool("curl")
    proc = subprocess.run(
        ["curl", "--help", "all"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if "--aws-sigv4" not in proc.stdout:
        raise GateError(
            "curl has no --aws-sigv4 — it is >= 7.75 only; upgrade curl "
            "(Ubuntu 22.04+ / macOS 12+ ship it)"
        )


def _s3_curl(
    access_key: str,
    secret_key: str,
    args: Sequence[str],
    *,
    env: Mapping[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "curl",
            "-sS",
            "-m",
            "120",
            "--aws-sigv4",
            "aws:amz:auto:s3",
            "--user",
            f"{access_key}:{secret_key}",
            *args,
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _remote_bytes(
    access_key: str,
    secret_key: str,
    endpoint: str,
    *,
    env: Mapping[str, str],
) -> int | None:
    proc = _s3_curl(access_key, secret_key, ["-I", endpoint], env=env)
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        name, sep, value = line.partition(":")
        if sep and name.strip().lower() == "content-length":
            raw = value.strip()
            if raw.isdigit():
                return int(raw)
    return None


def run_snapshot(
    repo_root: pathlib.Path,
    root_rel: str = "terraform",
    *,
    environ: Mapping[str, str] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], datetime.datetime] | None = None,
) -> int:
    """Fetch R2 state, SOPS-encrypt it locally, and push + verify under `archive/`."""
    env = dict(os.environ if environ is None else environ)
    root_dir = repo_root / root_rel
    if not root_dir.is_dir():
        raise GateError(
            f"no such root: {root_rel} (usage: bash scripts/tf-snapshot.sh "
            f"[terraform|terraform/cloudflare])"
        )

    _require_tool("sops")
    _check_curl_sigv4(env=env)
    access_key, secret_key = read_r2_credentials(repo_root, env=env)
    backend = read_backend(root_dir / "backend.tf")
    bucket = env.get("TF_SNAPSHOT_BUCKET") or backend.bucket
    base = f"{backend.endpoint}/{bucket}"
    recipient = read_age_recipient(repo_root / ".sops.yaml")

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = pathlib.Path(tmp_name)
        os.chmod(tmp, 0o700)
        state_file = tmp / "state.json"

        last_http = ""
        fetched = False
        for attempt in range(1, ATTEMPTS + 1):
            proc = _s3_curl(
                access_key,
                secret_key,
                ["-o", str(state_file), "-w", "%{http_code}", f"{base}/{backend.key}"],
                env=env,
            )
            http = proc.stdout.strip() if proc.returncode == 0 else ""
            last_http = http
            if http == "200" and state_file.is_file() and state_file.stat().st_size > 0:
                fetched = True
                break
            if http == "404":
                raise GateError(
                    f"no state object at {bucket}/{backend.key} — this root has never been "
                    f"applied (or the key is wrong); there is nothing to archive"
                )
            if attempt < ATTEMPTS:
                print(
                    f"tf-snapshot: reading {backend.key} failed ({http or 'transport error'}), "
                    f"retrying",
                    file=sys.stderr,
                )
                sleep_fn(attempt * 2)
        if not fetched:
            raise GateError(
                f"could not read {bucket}/{backend.key} after {ATTEMPTS} attempts "
                f"(last: {last_http or 'transport error'})"
            )

        enc_proc = subprocess.run(
            [
                "sops",
                "-e",
                "--age",
                recipient,
                "--input-type",
                "binary",
                "--output-type",
                "binary",
                "state.json",
            ],
            cwd=tmp,
            capture_output=True,
            env=env,
            check=False,
        )
        if enc_proc.returncode != 0:
            detail = enc_proc.stderr.decode(errors="replace").strip()
            raise GateError(f"sops failed to encrypt state snapshot: {detail or enc_proc.returncode}")

        age_file = tmp / "state.age"
        age_file.write_bytes(enc_proc.stdout)
        size = age_file.stat().st_size

        stamp = (now_fn or (lambda: datetime.datetime.now(datetime.timezone.utc)))().strftime(
            "%Y%m%dT%H%M%SZ"
        )
        slug = root_rel.strip("/").replace("/", "-")
        key = f"archive/{slug}-{stamp}.tfstate.age"
        endpoint = f"{base}/{key}"

        uploaded = False
        for attempt in range(1, ATTEMPTS + 1):
            put_proc = _s3_curl(
                access_key,
                secret_key,
                ["-T", str(age_file), "-o", "/dev/null", "-w", "%{http_code}", endpoint],
                env=env,
            )
            if put_proc.returncode == 0:
                http = put_proc.stdout.strip()
                if http.startswith("2") and len(http) == 3:
                    uploaded = True
                    break
                raise GateError(
                    f"upload refused: HTTP {http} for {endpoint} (a 403 here is the credential: "
                    f"an R2 object token must name this bucket)"
                )
            got = _remote_bytes(access_key, secret_key, endpoint, env=env)
            if got == size:
                print(
                    f"tf-snapshot: WARNING the upload response was lost on attempt {attempt}; "
                    f"the object is there, {size} bytes",
                    file=sys.stderr,
                )
                uploaded = True
                break
            if attempt < ATTEMPTS:
                print(
                    f"tf-snapshot: upload attempt {attempt} failed at the transport, retrying",
                    file=sys.stderr,
                )
                sleep_fn(attempt * 2)
        if not uploaded:
            raise GateError(
                f"upload failed after {ATTEMPTS} attempts — the encrypted snapshot existed only "
                f"in this run and was NOT archived"
            )

        read_back: int | None = None
        for attempt in range(1, ATTEMPTS + 1):
            read_back = _remote_bytes(access_key, secret_key, endpoint, env=env)
            if read_back is not None:
                break
            if attempt < ATTEMPTS:
                sleep_fn(attempt * 2)
        if read_back is None:
            raise GateError(
                f"could NOT VERIFY the upload: {ATTEMPTS} read-backs failed at the transport "
                f"while the PUT returned 2xx. The object at {key} is probably there — check by "
                f"hand before re-running, because the archive prefix refuses overwrites"
            )
        if read_back != size:
            raise GateError(
                f"the uploaded object reads back as {read_back} bytes but the encrypted snapshot "
                f"is {size} — the archive copy is not what this run produced"
            )

        print(f"tf-snapshot: pushed {key} ({size} bytes encrypted)")
    return 0


def run_shim(
    repo_root: pathlib.Path,
    argv: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
    exec_fn: Callable[[str, list[str], Mapping[str, str]], object] = os.execve,
) -> int:
    """Decrypt R2 state credentials into `AWS_*` and replace this process with real `terraform`."""
    base_env = dict(os.environ if environ is None else environ)
    access_key, secret_key = read_r2_credentials(repo_root, env=base_env)
    tf_bin = _real_terraform(repo_root, base_env)
    tf_env = {
        **base_env,
        "AWS_ACCESS_KEY_ID": access_key,
        "AWS_SECRET_ACCESS_KEY": secret_key,
    }
    exec_fn(tf_bin, [tf_bin, *argv], tf_env)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    if not args:
        print("tfgate: usage: tfgate.py <apply|snapshot|shim> [args...]", file=sys.stderr)
        return 1
    cmd = args[0]
    if cmd == "shim":
        try:
            return run_shim(repo_root, args[1:])
        except GateError as err:
            print(f"terraform: {err}", file=sys.stderr)
            return 1
    if cmd == "apply":
        root_rel = args[1] if len(args) > 1 else ""
        label = ROOTS[root_rel].label if root_rel in ROOTS else "tf-apply"
        try:
            return run_apply(repo_root, root_rel)
        except GateError as err:
            print(f"{label}: {err}", file=sys.stderr)
            return 1
    if cmd == "snapshot":
        root_rel = args[1] if len(args) > 1 else "terraform"
        try:
            return run_snapshot(repo_root, root_rel)
        except GateError as err:
            print(f"tf-snapshot: {err}", file=sys.stderr)
            return 1
    print(f"tfgate: unknown subcommand {cmd!r}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
