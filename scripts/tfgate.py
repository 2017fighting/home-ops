"""Gated Terraform apply, encrypted R2 state snapshot, and PATH shim behind one deep module (ADR-0011).

This module is the whole of the Terraform gate, and the only entry point for it: `mise run
tf-apply` / `tf-cloudflare-apply` / `tf-snapshot` invoke `apply` and `snapshot` here directly
through the repository's one project environment (`uv run --quiet --locked scripts/tfgate.py`),
and `scripts/bin/terraform` is the one remaining shell adapter, over `shim`:

  * Single-pass `sops -d --output-type json` credential decryption with non-empty checks
    (used by `apply`, `snapshot`, and `shim`, retiring duplicate `--extract` calls).
  * `tfread.py`-backed parsing of `terraform { backend "s3" { ... } }` in `backend.tf`
    (replacing comment-unaware `grep`/`sed`).
  * Pure-Python plan destroy guard over `terraform show -json tfplan` (no `jq` dependency).
  * `scripts/bin/terraform` is a thin adapter over `tfgate.py shim`, sharing
    `read_r2_credentials` and `_real_terraform` across manual `PATH` invocations and
    gated applies alike.

WHERE THE OUTSIDE WORLD SITS (#474). Every decision in this file ends in something it does
not own: a process (`mise`, `git`, `sops`, `terraform`, `curl`), the wall clock, stdin, or an
R2 object. All of it is behind `Deps` — two ports (`Runner`, `ObjectStore`) plus four
callables — and the public entry points take `deps=` with the production bundle as the
default. That is what makes "the credential reached `terraform apply` and nothing else did"
a one-line assertion instead of a stub `mise`, a stub `sops`, a symlinked system PATH, two
real git repositories and an in-process HTTP S3 server. The reasoning for the bundle's shape
is on `Deps`; the reasoning for each port is on the port.
"""

from __future__ import annotations

import datetime
import filecmp
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from typing import Protocol
from typing import TypeVar

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import reporead  # noqa: E402
import tfread  # noqa: E402

ATTEMPTS = 5
# The Cluster Domain's one declaration (ADR-0082): a SOPS ConfigMap that the Flux root sync
# decrypts and this gate reads for BOTH terraform roots. Repo-relative on purpose — the two
# roots live at different depths (`terraform`, `terraform/cloudflare`).
CLUSTER_SETTINGS = "clusters/home/flux-system/cluster-settings.sops.yaml"
CLUSTER_DOMAIN_KEY = "cluster_domain"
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


# ---------------------------------------------------------------------------
# The ports (#474): the process seam and the object-store seam
# ---------------------------------------------------------------------------

Output = Literal["capture", "discard", "inherit"]
"""What the child does with ITS stdout — the one thing call sites here differ on.

`capture` (the default) pipes both streams into the `Command`, which is what every decision
reads. `discard` sends stdout to /dev/null and leaves stderr on the terminal: `terraform
init` and `providers mirror` chatter and the user does not need it, but the failure they print
when they fail is the whole reason the retry exists. `inherit` leaves both on the terminal:
the plan and the apply output ARE what the confirmation prompt is asking about.
"""


@dataclass(frozen=True)
class Command:
    """One finished process: exit status and streams, exactly as bytes.

    Bytes rather than text because one command here is not text — `sops -e --output-type
    binary` writes the encrypted snapshot to stdout, and a port that decoded it would corrupt
    the one artifact the snapshot exists to preserve. `out`/`err` are the decoded, stripped
    views every text caller actually wants.
    """

    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""

    @property
    def out(self) -> str:
        """stdout as text, stripped — the shape every caller here reads it in."""
        return self.stdout.decode(errors="replace").strip()

    @property
    def err(self) -> str:
        """stderr as text, stripped — the detail a refusal quotes."""
        return self.stderr.decode(errors="replace").strip()


class Runner(Protocol):
    """The process seam: one argv in, one `Command` out. The only way this module spawns.

    `env` is REQUIRED and always explicit, because the credential boundary is this module's
    entire subject: the R2 pair and the provider variables are injected into a child's
    environment and must reach exactly the processes that need them, never the caller's own.
    A port that defaulted to `os.environ` would let a call site "just run" something with
    whatever the shell had, which is the accident ADR-0011 exists to prevent.
    """

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: pathlib.Path | None = None,
        env: Mapping[str, str],
        output: Output = "capture",
    ) -> Command: ...


class SubprocessRunner:
    """The production `Runner`: `subprocess.run`, and the one failure it raises on its own."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: pathlib.Path | None = None,
        env: Mapping[str, str],
        output: Output = "capture",
    ) -> Command:
        stdout = {"capture": subprocess.PIPE, "discard": subprocess.DEVNULL, "inherit": None}[output]
        stderr = subprocess.PIPE if output == "capture" else None
        try:
            proc = subprocess.run(
                list(argv), cwd=cwd, env=dict(env), stdout=stdout, stderr=stderr, check=False
            )
        except FileNotFoundError as err:
            # A tool that is not installed is a GATE answer, not a traceback: the caller is
            # holding a checkout it has not provisioned, and `mise install` is the one command
            # this repository ever asks for that.
            raise GateError(f"{argv[0]} not found in PATH (mise install)") from err
        return Command(proc.returncode, proc.stdout or b"", proc.stderr or b"")


@dataclass(frozen=True)
class Fetched:
    """One object read: its bytes, or how far the read got instead of them."""

    body: bytes | None = None
    status: str = ""

    @property
    def arrived(self) -> bool:
        """The bytes are here — which is the only thing `run_snapshot` can archive."""
        return self.body is not None

    @property
    def not_found(self) -> bool:
        """The key does not exist; retrying cannot conjure a state file out of an unapplied root."""
        return self.status == "404"


@dataclass(frozen=True)
class Stored:
    """One object write, as far as its response says: the HTTP status, and "" when none came.

    `accepted` and `refused` are the two answers a retry loop must tell apart. A 2xx means
    done; a 4xx/5xx that ARRIVED means done in the other direction — a 403 is the credential
    and a retry just spends four more requests to be told the same thing. Only a missing
    status (`""`, a transport failure) is worth another attempt.
    """

    status: str = ""

    @property
    def accepted(self) -> bool:
        """A 2xx response: the object is in the bucket."""
        return len(self.status) == 3 and self.status.startswith("2")

    @property
    def refused(self) -> bool:
        """A status that DID arrive and is not 2xx — a credential or a policy, never transport."""
        return bool(self.status) and not self.accepted


class ObjectStore(Protocol):
    """The archive seam: three object verbs over one URL, no bucket, no signature, no curl.

    Deliberately at the level `run_snapshot` thinks in — read / write / size — rather than at
    HTTP's, because the three answers it needs are exactly those: the bytes (or a 404), the
    upload's fate, and the size read back from the object itself. A port that spoke HTTP
    would push curl's flags and `%{http_code}` templating into the caller and give the test
    a `--write-out` parser to maintain instead of a dict.
    """

    def fetch(self, url: str) -> Fetched: ...

    def store(self, url: str, data: bytes) -> Stored: ...

    def size(self, url: str) -> int | None: ...


class CurlObjectStore:
    """The R2 adapter: one signed `curl --aws-sigv4` request per call (ADR-0011).

    curl rather than an SDK is ADR-0011's decision and this class is where it is cashed in:
    the credential is an R2 object token, the signature is curl's, and there is no SDK to
    install, pin or keep in step with the rest of the repo. `--aws-sigv4` arrived in curl
    7.75, so the first request asks curl about itself once and refuses on an older build.
    That check used to be a separate function every caller had to remember to call FIRST;
    here it cannot be forgotten, and it costs one subprocess per process lifetime.

    The environment is bound at construction (with the credential, and for the same reason):
    the three verbs take a URL, because that is what the CALLER has — a run's environment is
    not per-object data. `--user` rather than an `AWS_*` pair keeps the token out of the
    child's environment entirely, which is the same boundary ADR-0011 draws for terraform.
    """

    TIMEOUT_SECONDS = 120

    def __init__(
        self, runner: Runner, *, access_key: str, secret_key: str, env: Mapping[str, str]
    ) -> None:
        self._runner = runner
        self._access_key = access_key
        self._secret_key = secret_key
        self._env = env
        self._signed = False

    # -- curl -------------------------------------------------------------

    def _check_sigv4(self) -> None:
        if self._signed:
            return
        proc = self._runner.run(["curl", "--help", "all"], env=self._env)
        if "--aws-sigv4" not in proc.out:
            raise GateError(
                "curl has no --aws-sigv4 — it is >= 7.75 only; upgrade curl "
                "(Ubuntu 22.04+ / macOS 12+ ship it)"
            )
        self._signed = True

    def _curl(self, args: Sequence[str]) -> Command:
        self._check_sigv4()
        return self._runner.run(
            [
                "curl",
                "-sS",
                "-m",
                str(self.TIMEOUT_SECONDS),
                "--aws-sigv4",
                "aws:amz:auto:s3",
                "--user",
                f"{self._access_key}:{self._secret_key}",
                *args,
            ],
            env=self._env,
        )

    # -- the port ---------------------------------------------------------

    def fetch(self, url: str) -> Fetched:
        with tempfile.TemporaryDirectory() as tmp_name:
            dest = pathlib.Path(tmp_name) / "object"
            proc = self._curl(["-o", str(dest), "-w", "%{http_code}", url])
            status = proc.out if proc.returncode == 0 else ""
            if status != "200":
                return Fetched(status=status)
            body = dest.read_bytes() if dest.is_file() else b""
            # An empty object is not a state file: it is the same answer as a failed read, and
            # archiving it would push a zero-byte "snapshot" the restore path cannot use.
            return Fetched(body=body or None, status=status)

    def store(self, url: str, data: bytes) -> Stored:
        with tempfile.TemporaryDirectory() as tmp_name:
            source = pathlib.Path(tmp_name) / "object"
            source.write_bytes(data)
            proc = self._curl(["-T", str(source), "-o", "/dev/null", "-w", "%{http_code}", url])
        return Stored(status=proc.out if proc.returncode == 0 else "")

    def size(self, url: str) -> int | None:
        proc = self._curl(["-I", url])
        if proc.returncode != 0:
            return None
        for line in proc.out.splitlines():
            name, sep, value = line.partition(":")
            if sep and name.strip().lower() == "content-length":
                raw = value.strip()
                if raw.isdigit():
                    return int(raw)
        return None


@dataclass(frozen=True)
class Deps:
    """Everything this module reaches outside itself, as one injectable object.

    WHY A BUNDLE RATHER THAN FIVE ARGUMENTS. The gate was never hard to TEST because of what
    it decides — it was hard because every decision ended in a `subprocess.run`, so a case
    about one sentence had to fake five processes and a server to reach it. Two ports and
    four callables are the whole outside world; a case hands over a `Command` table and a
    dict, and the assertion it wanted is one line (#474).

    WHY THE PORTS ARE SHALLOW AND FEW. `runner` is the process seam for EVERYTHING this
    module executes — `sops` and `git` included — because a fake that answers `sops -d
    --output-type json` is the same fake that answers `git diff --quiet`; splitting them
    would buy two seams and no separation of concerns. `store_for` is a FACTORY rather than a
    ready store because the credential it needs is decrypted per run, which is a fact about
    this module's order of operations (`read_r2_credentials` runs first) rather than about S3.

    WHY `find_terraform`, `sleep`, `now` AND `ask` RIDE ALONG. They were already injectable
    parameters, and they are not I/O adapters either: which binary counts as "the real
    terraform", how long to wait, what time it is, and who answers the confirmation prompt are
    four decisions this module makes. Folding them in means every public function takes one
    `deps=` instead of a keyword argument per decision — and a caller cannot inject half.
    """

    runner: Runner
    store_for: Callable[[str, str, Mapping[str, str]], ObjectStore]
    find_terraform: Callable[[pathlib.Path, Mapping[str, str]], str]
    sleep: Callable[[float], None]
    now: Callable[[], datetime.datetime]
    ask: Callable[[str], str]

    @classmethod
    def production(cls) -> "Deps":
        """The real world: subprocesses, signed curl, a PATH lookup, the clock, and stdin."""
        runner = SubprocessRunner()
        return cls(
            runner=runner,
            store_for=lambda access_key, secret_key, env: CurlObjectStore(
                runner, access_key=access_key, secret_key=secret_key, env=env
            ),
            find_terraform=_real_terraform,
            sleep=time.sleep,
            now=lambda: datetime.datetime.now(datetime.timezone.utc),
            ask=input,
        )


T = TypeVar("T")


def _retrying(
    describe: Callable[[int, T], str],
    op: Callable[[int], T],
    *,
    settled: Callable[[T], bool],
    refuse: Callable[[T], str | None] = lambda _result: None,
    attempts: int = ATTEMPTS,
    sleep: Callable[[float], None],
) -> T:
    """`op` until `settled`, or a `refuse` sentence, or `attempts` are spent; answer the last.

    The three R2 steps — read the state, store the archive, read the archive back — are one
    shape with three sentences, and they used to be three copies of the same loop: five
    attempts, a warning per failed try, a backoff that grows with the attempt, and a final
    answer the caller turns into its own message. What actually DIFFERS is only what counts
    as done, what must stop the loop at once, and what the retry line says — so those are the
    arguments, and the exhausted sentence stays with the caller, where the prose about R2's
    overwrite rule and the credential lives.

    `refuse` is separate from "not settled" on purpose: a 404 on the state, or a 403 on the
    upload, is a DECIDED answer and retrying it spends four more requests to hear the same
    thing. Only a transport that never answered is worth another attempt.
    """
    if attempts < 1:
        raise ValueError("a retry loop needs at least one attempt")
    for attempt in range(1, attempts + 1):
        result = op(attempt)
        if settled(result):
            return result
        why = refuse(result)
        if why is not None:
            raise GateError(why)
        if attempt < attempts:
            print(f"tf-snapshot: {describe(attempt, result)}, retrying", file=sys.stderr)
            sleep(attempt * 2)
    return result


def read_sops_json(
    path: pathlib.Path,
    required: Sequence[str],
    *,
    runner: Runner,
    env: Mapping[str, str],
    missing_msg: str | None = None,
    decrypt_msg: str | None = None,
    optional_pairs: Sequence[tuple[str, str]] = (),
) -> dict[str, str]:
    """Decrypt a SOPS YAML file once as JSON and validate non-empty required/paired keys."""
    if not path.is_file() or not os.access(path, os.R_OK):
        raise GateError(missing_msg or f"{path} is missing")
    proc = runner.run(["sops", "-d", "--output-type", "json", str(path)], env=env)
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


def read_cluster_domain(
    repo_root: pathlib.Path,
    *,
    runner: Runner,
    env: Mapping[str, str],
) -> str:
    """Decrypt `data.cluster_domain` from the one settings ConfigMap (ADR-0082).

    A separate reader rather than a `read_sops_json` key: that one reads TOP-LEVEL keys of a
    SOPS document (the two credential files are flat), while this value lives where the cluster
    reads it — `data.cluster_domain` of a ConfigMap — so the Flux side and the Terraform side
    are literally the same object, not two files that happen to agree.

    Every exit is a `GateError`, including "no age key": unlike the render pass (which falls
    back to `example.com` so CI can judge the pipeline) a Terraform APPLY must never carry a
    placeholder — it would rewrite the real zone's DNS records and redirect rule to another
    domain. Refusing is the only safe answer here.
    """
    path = repo_root / CLUSTER_SETTINGS
    if not path.is_file():
        raise GateError(
            f"{CLUSTER_SETTINGS} is missing — it declares the Cluster Domain both Flux and this "
            "root read (ADR-0082)"
        )
    proc = runner.run(["sops", "-d", "--output-type", "json", str(path)], env=env)
    if proc.returncode != 0:
        raise GateError(
            f"cannot decrypt {CLUSTER_SETTINGS} (age key missing? "
            "~/.config/sops/age/keys.txt) — refusing to apply with a guessed domain"
        )
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError as err:
        raise GateError(f"{CLUSTER_SETTINGS} decrypted to invalid JSON: {err}") from err
    data = doc.get("data")
    value = data.get(CLUSTER_DOMAIN_KEY) if isinstance(data, dict) else None
    if value is None:
        # A FLAT document too, because sops decrypts whatever the file holds and the shape is
        # the object's business, not this function's: the real file is a ConfigMap (key under
        # `data:`), while the contract suites answer with a flat `KEY: value` document — the
        # same shape the two credential files beside it already use. What is NOT tolerated is
        # an empty or missing value: a plan against a guessed domain is the failure this reader
        # exists to prevent.
        value = doc.get(CLUSTER_DOMAIN_KEY)
    if not isinstance(value, str) or not value:
        raise GateError(f"{CLUSTER_SETTINGS} missing or empty `data.{CLUSTER_DOMAIN_KEY}`")
    return value


def read_r2_credentials(
    repo_root: pathlib.Path,
    *,
    runner: Runner,
    env: Mapping[str, str],
) -> tuple[str, str]:
    """Decrypt and validate the R2 state-backend S3 credential pair (ADR-0011)."""
    creds = repo_root / "terraform" / "r2-credentials.sops.yaml"
    data = read_sops_json(
        creds,
        ("TF_BACKEND_ACCESS_KEY_ID", "TF_BACKEND_SECRET_ACCESS_KEY"),
        runner=runner,
        env=env,
        missing_msg=(
            f"{creds} is missing — it holds the R2 state-backend pair AND the snapshot "
            f"token (ADR-0011); see CLAUDE.md Secrets"
        ),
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
    text = sops_yaml.read_text(encoding="utf-8")
    for entry in reporead.sops_age_recipients(text):
        match = AGE_RECIPIENT_RE.search(entry)
        if match:
            return match.group(0)
    match = AGE_RECIPIENT_RE.search(text)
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
    repo_root: pathlib.Path,
    root_dir: pathlib.Path,
    base_env: Mapping[str, str],
    *,
    runner: Runner,
) -> dict[str, str]:
    env = dict(base_env)
    # The Cluster Domain (CONTEXT.md, ADR-0082) reaches BOTH roots from the ONE file Flux reads,
    # and each root spells it in its own vocabulary: the root module's `cluster_domain` feeds the
    # kube-apiserver's OIDC issuer, the cloudflare root's `zone_name` feeds every derived DNS
    # name. Two variables, one source — so a rename is one `sops edit`, not two `variables.tf`
    # defaults that can drift apart (which is exactly what they were before ADR-0082).
    domain = read_cluster_domain(repo_root, runner=runner, env=env)
    env["TF_VAR_cluster_domain"] = domain
    env["TF_VAR_zone_name"] = domain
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
            runner=runner,
            env=env,
            missing_msg=(
                "registry-credentials.sops.yaml missing — it holds the node registry "
                "credential (ADR-0029)"
            ),
            optional_pairs=(("DOCKERHUB_USERNAME", "DOCKERHUB_TOKEN"),),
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
            runner=runner,
            env=env,
            missing_msg="secrets.sops.yaml missing — it holds the edge token (ADR-0020)",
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
    runner: Runner,
    sleep: Callable[[float], None],
) -> None:
    for diff_args in (["diff", "--quiet"], ["diff", "--cached", "--quiet"]):
        proc = runner.run(["git", "-C", str(repo_root), *diff_args], env=env)
        if proc.returncode != 0:
            raise GateError("dirty worktree — commit or stash first")

    up = runner.run(
        ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "@{u}"], env=env
    )
    if up.returncode != 0:
        raise GateError(
            "this branch has no upstream — 'git push -u origin <branch>' once, so the gate "
            "can tell a stale checkout from a current one"
        )

    fetched = False
    for attempt in range(1, 4):
        proc = runner.run(["git", "-C", str(repo_root), "fetch", "--quiet", "origin"], env=env)
        if proc.returncode == 0:
            fetched = True
            break
        if attempt < 3:
            print(
                f"{label}: fetching from origin failed (attempt {attempt}) — retrying",
                file=sys.stderr,
            )
            sleep(attempt * 3)
    if not fetched:
        raise GateError(
            "cannot reach the remote — refusing to apply a checkout this gate cannot prove "
            "is current (this is a transport failure, not a divergence; retry)"
        )

    merge = runner.run(
        ["git", "-C", str(repo_root), "merge", "--ff-only", "--quiet", "@{u}"], env=env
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


def _pinned_terraform_version(repo_root: pathlib.Path) -> str:
    """The `terraform` version `.mise/config.toml` declares, or a refusal naming the file.

    Read with `tomllib` from the checkout itself (#474). `mise current terraform` was the
    previous answer and it is a DIFFERENT question: it reports what mise activated for the
    current directory, so it can be right about a shell and wrong about the checkout the gate
    is about to converge (a `MISE_ENV`, a parent directory, no mise run at all). The pin is
    a fact about the repository and the file carries it.
    """
    config = repo_root / reporead.MISE_CONFIG
    try:
        doc = reporead.read_mise_config(repo_root)
    except reporead.RepoReadError as err:
        raise GateError(f"cannot read the terraform pin from {config}: {err.err}") from err
    pin = reporead.mise_tool_version(doc, "terraform")
    if pin is None:
        raise GateError(f"{config} declares no terraform version under [tools]")
    return pin


def _check_terraform_version(
    repo_root: pathlib.Path,
    *,
    terraform_bin: str,
    env: Mapping[str, str],
    runner: Runner,
) -> None:
    """Refuse a `terraform` binary that is not the version this checkout pins (ADR-0011)."""
    want = _pinned_terraform_version(repo_root)
    proc = runner.run([terraform_bin, "version"], env=env)
    if proc.returncode != 0:
        raise GateError(proc.err or proc.out or "terraform version failed")
    lines = proc.out.splitlines()
    parts = lines[0].split() if lines else []
    got = parts[1].lstrip("v") if len(parts) >= 2 else ""
    if want != got:
        raise GateError(f"terraform {got} but mise pins {want} — run 'mise install'")


def _init_from_mirror(
    repo_root: pathlib.Path,
    root_dir: pathlib.Path,
    label: str,
    *,
    terraform_bin: str,
    env: Mapping[str, str],
    runner: Runner,
    sleep: Callable[[float], None],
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
            proc = runner.run(
                [terraform_bin, "init", "-input=false"],
                cwd=root_dir,
                env=mirror_env,
                output="discard",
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
            fill = runner.run(
                [terraform_bin, "providers", "mirror", str(mirror)],
                cwd=root_dir,
                env=env,
                output="discard",
            )
            if fill.returncode != 0:
                print(
                    f"{label}: filling the provider mirror failed (attempt {attempt}) — "
                    f"registry or egress",
                    file=sys.stderr,
                )
            sleep(2)


def run_apply(
    repo_root: pathlib.Path,
    root_rel: str,
    *,
    environ: Mapping[str, str] | None = None,
    deps: Deps | None = None,
) -> int:
    """Run the gated Terraform plan + apply workflow for one root."""
    spec = ROOTS.get(root_rel)
    if spec is None:
        raise GateError(
            f"unknown root {root_rel!r} — usage: mise run tf-apply (terraform) | "
            f"mise run tf-cloudflare-apply (terraform/cloudflare), or "
            f"`scripts/tfgate.py apply <root>`"
        )

    deps = Deps.production() if deps is None else deps
    base_env = dict(os.environ if environ is None else environ)

    _git_clean_and_ff_pull(
        repo_root, spec.label, env=base_env, runner=deps.runner, sleep=deps.sleep
    )
    access_key, secret_key = read_r2_credentials(repo_root, runner=deps.runner, env=base_env)
    tf_bin = deps.find_terraform(repo_root, base_env)
    _check_terraform_version(
        repo_root, terraform_bin=tf_bin, env=base_env, runner=deps.runner
    )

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
            repo_root,
            root_dir,
            spec.label,
            terraform_bin=tf_bin,
            env=r2_env,
            runner=deps.runner,
            sleep=deps.sleep,
        )
        tf_env = _provider_env(spec, repo_root, root_dir, r2_env, runner=deps.runner)

        plan_proc = deps.runner.run(
            [tf_bin, "plan", "-input=false", "-detailed-exitcode", "-out=tfplan"],
            cwd=root_dir,
            env=tf_env,
            output="inherit",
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

        show_proc = deps.runner.run(
            [tf_bin, "show", "-json", "tfplan"], cwd=root_dir, env=tf_env
        )
        if show_proc.returncode != 0:
            raise GateError(
                "cannot read the plan JSON — refusing to apply what this gate cannot inspect"
            )
        if plan_has_non_exempt_delete(show_proc.out, spec.exempt_types):
            print(
                f"{spec.label}: plan destroys or replaces something; inspect it, then apply by "
                f"hand if intended",
                file=sys.stderr,
            )
            return 1

        print()
        try:
            answer = deps.ask("Apply the plan above? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip() not in ("y", "Y"):
            print(f"{spec.label}: aborted.")
            return 1

        apply_proc = deps.runner.run(
            [tf_bin, "apply", "tfplan"], cwd=root_dir, env=tf_env, output="inherit"
        )
        if apply_proc.returncode != 0:
            raise GateError(f"terraform apply failed ({apply_proc.returncode})")
    finally:
        plan_file.unlink(missing_ok=True)

    for check in spec.post:
        if check == "snapshot":
            try:
                run_snapshot(repo_root, spec.root, environ=base_env, deps=deps)
            except GateError as err:
                print(
                    f"{spec.label}: WARNING snapshot failed (apply succeeded): {err}",
                    file=sys.stderr,
                )
        elif check == "spegel":
            proc = deps.runner.run(
                ["mise", "run", "spegel-verify"],
                cwd=repo_root,
                env=base_env,
                output="inherit",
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


def run_snapshot(
    repo_root: pathlib.Path,
    root_rel: str = "terraform",
    *,
    environ: Mapping[str, str] | None = None,
    deps: Deps | None = None,
) -> int:
    """Fetch R2 state, SOPS-encrypt it locally, and push + verify under `archive/`."""
    deps = Deps.production() if deps is None else deps
    env = dict(os.environ if environ is None else environ)
    root_dir = repo_root / root_rel
    if not root_dir.is_dir():
        raise GateError(
            f"no such root: {root_rel} (usage: mise run tf-snapshot "
            f"[terraform|terraform/cloudflare])"
        )

    access_key, secret_key = read_r2_credentials(repo_root, runner=deps.runner, env=env)
    store = deps.store_for(access_key, secret_key, env)
    backend = read_backend(root_dir / "backend.tf")
    bucket = env.get("TF_SNAPSHOT_BUCKET") or backend.bucket
    base = f"{backend.endpoint}/{bucket}"
    recipient = read_age_recipient(repo_root / ".sops.yaml")

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = pathlib.Path(tmp_name)
        os.chmod(tmp, 0o700)
        state_file = tmp / "state.json"

        fetched = _retrying(
            lambda _attempt, got: f"reading {backend.key} ({got.status or 'transport error'})",
            lambda _attempt: store.fetch(f"{base}/{backend.key}"),
            settled=lambda got: got.arrived,
            refuse=lambda got: (
                f"no state object at {bucket}/{backend.key} — this root has never been "
                f"applied (or the key is wrong); there is nothing to archive"
            )
            if got.not_found
            else None,
            sleep=deps.sleep,
        )
        if fetched.body is None:
            raise GateError(
                f"could not read {bucket}/{backend.key} after {ATTEMPTS} attempts "
                f"(last: {fetched.status or 'transport error'})"
            )
        state_file.write_bytes(fetched.body)

        enc_proc = deps.runner.run(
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
            env=env,
        )
        if enc_proc.returncode != 0:
            raise GateError(
                f"sops failed to encrypt state snapshot: {enc_proc.err or enc_proc.returncode}"
            )

        age_file = tmp / "state.age"
        age_file.write_bytes(enc_proc.stdout)
        size = age_file.stat().st_size

        stamp = deps.now().strftime("%Y%m%dT%H%M%SZ")
        slug = root_rel.strip("/").replace("/", "-")
        key = f"archive/{slug}-{stamp}.tfstate.age"
        endpoint = f"{base}/{key}"

        def upload(_attempt: int) -> Stored:
            """One PUT, plus the honest answer when its response never arrives.

            A lost response is not a lost object: the request may have been applied. Asking
            the object for its size costs one HEAD and settles it — and it is the ONLY honest
            way to settle it here, because the archive prefix refuses overwrites, so a blind
            re-PUT cannot succeed and the attempts would be spent learning nothing.
            """
            sent = store.store(endpoint, age_file.read_bytes())
            if sent.accepted or sent.refused:
                return sent
            if store.size(endpoint) == size:
                print(
                    f"tf-snapshot: WARNING the upload response was lost; the object is there, "
                    f"{size} bytes",
                    file=sys.stderr,
                )
                return Stored(status="200")
            return sent

        sent = _retrying(
            lambda _attempt, _stored: "upload failed at the transport",
            upload,
            settled=lambda stored: stored.accepted,
            refuse=lambda stored: (
                f"upload refused: HTTP {stored.status} for {endpoint} (a 403 here is the "
                f"credential: an R2 object token must name this bucket)"
            )
            if stored.refused
            else None,
            sleep=deps.sleep,
        )
        if not sent.accepted:
            raise GateError(
                f"upload failed after {ATTEMPTS} attempts — the encrypted snapshot existed only "
                f"in this run and was NOT archived"
            )

        read_back = _retrying(
            lambda _attempt, _size: "read-back failed at the transport",
            lambda _attempt: store.size(endpoint),
            settled=lambda got: got is not None,
            sleep=deps.sleep,
        )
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
    deps: Deps | None = None,
    exec_fn: Callable[[str, list[str], Mapping[str, str]], object] = os.execve,
) -> int:
    """Decrypt R2 state credentials into `AWS_*` and replace this process with real `terraform`."""
    deps = Deps.production() if deps is None else deps
    base_env = dict(os.environ if environ is None else environ)
    access_key, secret_key = read_r2_credentials(repo_root, runner=deps.runner, env=base_env)
    # The Cluster Domain rides along too (ADR-0082): it is not a credential, but it is a value
    # no `variables.tf` carries any more, so a manual `terraform plan` in either root would
    # otherwise stop at "No value for a required variable" before it reached the interesting
    # part. The shim is the documented way to run THIS repo's terraform by hand (ADR-0011), so
    # it is the right place to hand it over — and unlike the R2 pair, leaking it to the shell
    # would cost nothing.
    domain = read_cluster_domain(repo_root, runner=deps.runner, env=base_env)
    tf_bin = deps.find_terraform(repo_root, base_env)
    tf_env = {
        **base_env,
        "AWS_ACCESS_KEY_ID": access_key,
        "AWS_SECRET_ACCESS_KEY": secret_key,
        "TF_VAR_cluster_domain": domain,
        "TF_VAR_zone_name": domain,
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
