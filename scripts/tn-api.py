#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["jsonschema", "pyyaml", "websockets"]
# ///
"""Apply and inspect the zot registry app on TrueNAS through the middleware API (#177).

THE PROBLEM THIS SOLVES. Until #168 the registry behind `harbor.example.com:8443` existed
only inside TrueNAS: its compose, its zot configuration, its upstream credentials and its
certificate refresh were all things a human edited in a web UI or in
`/mnt/.ix-apps/app_configs/`. Nothing about it was reviewable, and nothing recorded *why*
it was the way it was. A GC toggle switched by hand during an outage (#175) is the shape of
drift this closes: the repo is now the declaration, and this script is the only applier.

WHY AN API CLIENT AND NOT SOMETHING SIMPLER. TrueNAS apps are not Kubernetes objects, so
Flux cannot own this one (the nodes also pull their images *through* it — bootstrap would be
circular). The middleware API is the only supported channel, so the repo carries the client.

THE PROTOCOL QUIRKS, each of which cost a debugging round once — docs/registry.md records
them for operators, this header records them for whoever edits this file:

  * every request needs a `"jsonrpc": "2.0"` member or the server rejects it;
  * the `Authorization: Bearer` header is IGNORED on the websocket RPC endpoint — the
    session comes from an explicit `auth.login_with_api_key` call instead;
  * mutating calls (`app.update`, `app.create`, `app.start`, `pool.dataset.create`) answer
    with a JOB ID immediately. The returned value is not the result; poll `core.get_jobs`
    until the job leaves RUNNING, then read the app's state;
  * FILE I/O IS NOT AVAILABLE OVER THE RPC ENDPOINT. `filesystem.put` and `filesystem.get`
    are job methods that read and write pipes, and the JSON-RPC handler opens none of them:
    calling either directly fails with `Pipe 'input'/'output' is not open`. The pipe
    transport is the HTTP side of the same server, which is what the UI uses —
      - write: `POST <root>/_upload`, multipart with a `data` part
        (`{"method": "...", "params": [...]}`) and then one `file` part per input pipe;
      - read: call `core.download` (which creates a job *with* an output pipe and returns a
        single-use URL) and GET that URL.
    Both authenticate with `Authorization: Bearer <api-key>` on the HTTP request itself.

WHAT `apply` GUARANTEES. It is idempotent by content, not by hope: each declared file is
read back and compared before anything is written, and the compose is compared structurally
before the app is touched, so a second run in a row changes nothing and reports nothing
changed. It REFUSES (exit 1, no writes at all) when the app is still a catalog install,
because `app.update` cannot replace a catalog app's parameters with a compose — that
transition is the cutover ticket (#181), and half-applying around it would leave the
registry in a state neither the repo nor the UI describes.

WHY THE CONFIG IS SCHEMA-CHECKED IN THIS PROCESS. zot's own config loader is strict: an
unknown key is fatal at boot. The boot that matters here is the cutover's (#181), where the
cluster's only image source comes up on the file this script has just written — a typo caught
there is caught too late, by every node at once. So `config.json` is validated against the
schema published with the PINNED zot release, vendored at
`scripts/schemas/zot-schema-v<version>.json` rather than fetched: the check has to work
offline (no appliance, no network — the same property scripts/validate.sh keeps), and it has
to be the schema of the version that will actually load the file. That makes the vendored
file an APPENDAGE OF THE IMAGE PIN: bumping the tag in truenas/zot/compose.yaml means
re-vendoring the schema in the same commit, with

    curl -fsSL -o scripts/schemas/zot-schema-v<TAG>.json \
        https://github.com/project-zot/zot/releases/download/v<TAG>/zot-schema.json
    oxfmt --write scripts/schemas/zot-schema-v<TAG>.json   # ADR-0007: formatted, content kept

What the schema cannot say: it is type-level. Duration strings (`gcDelay`, `retention.delay`)
and the `HH:MM-HH:MM` window are all just "string" to it, so a `24 hours` typo still passes
here and fails in the binary's loader. Those are the binary's own `zot verify <config>` — run
it from the pinned image (or the matching release binary) in the cutover window (#181), where
someone is already watching the registry come up.

Usage:  mise run tn-apply            (or: uv run --script scripts/tn-api.py apply)
        uv run --script scripts/tn-api.py apply --plan   # say what would change
        uv run --script scripts/tn-api.py query          # state, mounts, certificate
        uv run --script scripts/tn-api.py start|stop     # app lifecycle, by id

Exit:   0 applied / nothing to do / query succeeded
        3 refused — the declaration cannot be applied to the live app as it stands
        2 cannot run — missing tool, unreadable secret, unreachable or unhappy TrueNAS
        1 reserved for the drift audit (#180), where it means "drift found" — an applier that
          also used 1 for "refused" would make one number mean two things to the same caller.
        Codes 0 and 2 follow the audit family's (scripts/audit_common.py): a caller has to be
        able to tell "nothing to do" from "I could not look".

Secrets: the upstream registry credentials live in `credentials.sops.yaml` and are decrypted
in-process through `sops -d` (a pipe, never a temporary file). No value and no digest of one
is ever printed: this script reports `unchanged` / `would be written`, never content.
"""

import argparse
import asyncio
import hashlib
import json
import os
import ssl
import subprocess
import sys
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Self

import jsonschema
import websockets
import yaml
from audit_common import ok_line, report

# The audit family's labelling and its "one OK line on stdout" rule are reused rather than
# re-implemented; `scripts/` is on sys.path because this file lives in it, which is also why
# the import needs no path juggling.

REPO = Path(__file__).resolve().parent.parent
DECLARATION = REPO / "truenas/zot"
COMPOSE_FILE = DECLARATION / "compose.yaml"
CONFIG_FILE = DECLARATION / "config.json"
# The schema of the zot release `truenas/zot/compose.yaml` pins — vendored, never fetched
# (the header has the reasoning and the re-vendoring command). The version is in the name
# because the file is only correct for that one release.
SCHEMA_DIR = REPO / "scripts/schemas"
CREDENTIALS_FILE = DECLARATION / "credentials.sops.yaml"
API_KEY_SECRET = REPO / "infrastructure/storage/truenas-csi-secret.sops.yaml"

APP = "zot"
# The declaration's config directory is a ZFS dataset of its own (not a directory inside
# another app's dataset): it holds this app's state, so it gets its own snapshot and quota
# knobs later without moving anything. Pool paths are given as dataset ids, then translated.
CONFIG_DATASET = "nova/important/app/zot"
CONFIG_DIR = "/mnt/nova/important/app/zot/config"

WSS = os.environ.get("TN_WSS", "wss://truenas.example.com/api/current")
ROOT = os.environ.get("TN_ROOT", "https://truenas.example.com")
REGISTRY = os.environ.get("TN_REGISTRY", "https://harbor.example.com:8443")


class CannotRun(Exception):
    """The environment could not be inspected or changed — exit 2."""


class Refused(Exception):
    """The declaration cannot be applied to the live app — exit 3, nothing written."""


note = report
"""Diagnostics go to stderr through the audit family's reporter, so stdout stays parseable."""


# --------------------------------------------------------------------------------------
# TrueNAS middleware
# --------------------------------------------------------------------------------------


def shown(path: Path) -> str:
    """A path as it should appear in a message: repo-relative when it is in the repo.

    `Path.relative_to` raises for anything else, and a message is the one place an exception
    must never occur: a reader who is already looking at a broken declaration would get a
    traceback instead of the sentence naming the field.
    """
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)


def sops_decrypt(path: Path, output_type: str) -> subprocess.CompletedProcess:
    """`sops -d` into this process. The one place the sops binary is assumed to exist."""
    try:
        return subprocess.run(
            ["sops", "-d", "--output-type", output_type, str(path)],
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError as e:
        raise CannotRun("sops not found in PATH — run 'mise install'") from e
    except subprocess.CalledProcessError as e:
        raise CannotRun(f"cannot decrypt {shown(path)}: {e.stderr.strip()}") from e


def api_key() -> str:
    """The middleware API key, decrypted by `sops` into this process, never onto disk.

    The key is not this feature's own: `truenas-csi` already holds one for the storage
    driver, and the operator's user is privileged enough for the app, dataset and filesystem
    calls below. A second key would be a second thing to rotate for no extra isolation.
    """
    try:
        return yaml.safe_load(sops_decrypt(API_KEY_SECRET, "yaml").stdout)["stringData"]["api-key"]
    except (yaml.YAMLError, KeyError, TypeError) as e:
        raise CannotRun(f"{shown(API_KEY_SECRET)} has no stringData/api-key") from e


class Middleware:
    """A logged-in middleware session, RPC plus the two HTTP pipe endpoints."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.ws: Any = None
        self.next_id = 0
        # The appliance presents a publicly trusted certificate (the same Let's Encrypt
        # wildcard the registry serves), so verification stays on; a failure here is a real
        # finding about the box, not noise to silence.
        self.tls = ssl.create_default_context()

    async def __aenter__(self) -> Self:
        try:
            self.ws = await websockets.connect(WSS, ssl=self.tls, max_size=2**26, open_timeout=20)
        except (OSError, asyncio.TimeoutError) as e:
            raise CannotRun(f"cannot reach {WSS}: {e}") from e
        if await self.call("auth.login_with_api_key", self.key) is not True:
            raise CannotRun("middleware rejected the API key")
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.ws.close()

    async def call(self, method: str, *params: Any) -> Any:
        """One JSON-RPC call; the result, or CannotRun carrying the server's reason."""
        self.next_id += 1
        message_id = self.next_id
        request = {"jsonrpc": "2.0", "id": message_id, "method": method, "params": list(params)}
        await self.ws.send(json.dumps(request))
        while True:
            reply = json.loads(await self.ws.recv())
            if reply.get("id") != message_id:
                continue  # an event or another call's answer; the loop is single-flight
            if "error" in reply:
                error = reply["error"]
                data = error.get("data") if isinstance(error, dict) else None
                reason = (data or {}).get("reason") if isinstance(data, dict) else None
                raise CannotRun(f"{method}: {reason or error}")
            return reply["result"]

    async def wait_job(self, job_id: int, timeout: float = 600.0) -> None:
        """Poll `core.get_jobs` until the job finishes — a mutating call's reply is not a result."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            jobs = await self.call("core.get_jobs", [["id", "=", job_id]])
            if jobs:
                state = jobs[0]["state"]
                if state in ("SUCCESS", "FAILED", "ABORTED"):
                    if state != "SUCCESS":
                        detail = (jobs[0].get("error") or "").strip() or state
                        raise CannotRun(f"job {job_id} {state}: {detail}")
                    return
            if asyncio.get_running_loop().time() > deadline:
                raise CannotRun(f"job {job_id} did not finish within {timeout:.0f}s")
            await asyncio.sleep(0.5)

    async def call_job(self, method: str, *params: Any, timeout: float = 600.0) -> Any:
        """A method decorated as a job: the reply is an id, the result is the job's own."""
        job_id = await self.call(method, *params)
        if not isinstance(job_id, int):
            return job_id
        await self.wait_job(job_id, timeout)
        jobs = await self.call("core.get_jobs", [["id", "=", job_id]])
        return jobs[0].get("result") if jobs else None

    # -- file I/O: the HTTP pipe transport, see the module header ------------------------

    async def write_file(self, path: str, content: bytes, mode: int) -> None:
        """`filesystem.put` via `POST /_upload`: a `data` part naming the method, a `file` part."""
        boundary = f"----tn-api{uuid.uuid4().hex}"
        spec = json.dumps({"method": "filesystem.put", "params": [path, {"mode": mode}]}).encode()
        parts = [
            (b"data", spec, None),
            (b"file", content, "content"),
        ]
        body = b""
        for name, value, filename in parts:
            body += f"--{boundary}\r\n".encode()
            disposition = f'Content-Disposition: form-data; name="{name.decode()}"'
            if filename:
                disposition += f'; filename="{filename}"'
            body += (disposition + "\r\n").encode()
            body += b"Content-Type: application/octet-stream\r\n\r\n" + value + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        request = urllib.request.Request(
            f"{ROOT}/_upload",
            data=body,
            method="POST",
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Authorization": f"Bearer {self.key}",
            },
        )
        try:
            reply = json.loads(await self.http(request))
        except ValueError as e:
            raise CannotRun(f"upload of {path} returned non-JSON: {e}") from e
        await self.wait_job(int(reply["job_id"]))

    async def exists(self, path: str) -> bool:
        """Whether a path is there, without confusing "absent" with "could not look".

        `read_file` needs this because the download job's own failure message is prose
        (`<path> is not a file`) that arrives *after* the call that started it, so probing
        first keeps the absent case from being reported as CannotRun — a first apply would
        otherwise look like a broken appliance on a file it is about to create.
        """
        try:
            await self.call("filesystem.stat", path)
            return True
        except CannotRun as e:
            if "ENOENT" in str(e):
                return False
            raise

    async def read_file(self, path: str) -> bytes | None:
        """`filesystem.get` via `core.download` + GET; None when the file does not exist."""
        if not await self.exists(path):
            return None
        job_id, url = await self.call("core.download", "filesystem.get", [path], Path(path).name)
        content = await self.http(urllib.request.Request(f"{ROOT}{url}"))
        await self.wait_job(int(job_id))
        return content

    async def http(self, request: urllib.request.Request) -> bytes:
        """One blocking HTTP round trip, off the event loop.

        The pipe endpoints are plain HTTP and `urllib` is blocking, which `ruff`'s ASYNC210
        objects to — correctly: awaiting the loop for a multi-megabyte read is how a client
        with a single job poll in flight would stall itself.
        """
        try:
            return await asyncio.to_thread(self._http, request)
        except OSError as e:
            raise CannotRun(f"{request.full_url.split('?')[0]} failed: {e}") from e

    def _http(self, request: urllib.request.Request) -> bytes:
        with urllib.request.urlopen(request, context=self.tls, timeout=120) as response:
            return response.read()

    # -- the two reads this script makes about the app ----------------------------------

    async def app(self) -> dict | None:
        apps = await self.call("app.query", [["id", "=", APP]], {"extra": {"retrieve_config": True}})
        return apps[0] if apps else None

    async def file_mode(self, path: str) -> int | None:
        """The permission bits of a path, or None where it does not exist.

        `filesystem.put` only applies the mode when it writes, so without this read a
        credentials file that someone widened to 0644 would be reported `unchanged` forever.
        """
        try:
            stat = await self.call("filesystem.stat", path)
        except CannotRun as e:
            if "ENOENT" in str(e):
                return None
            raise
        return stat["mode"] & 0o777

    async def cert_object(self, cert_path: str) -> dict | None:
        """The TrueNAS certificate object whose file the config points at (by file name)."""
        name = Path(cert_path).name.removesuffix(".crt")
        certs = await self.call("certificate.query", [["name", "=", name]])
        return certs[0] if certs else None


# --------------------------------------------------------------------------------------
# The declaration in the repo
# --------------------------------------------------------------------------------------


def image_tag() -> str:
    """The zot version this declaration pins, read from `compose.yaml` — the only place it is written.

    ADR-0017's lesson, applied before it costs anything: a version recorded twice by hand is a
    version nothing watches. The vendored config schema is therefore looked up BY this tag, so a
    bump cannot leave the schema behind, and the failure when it does is a named error rather
    than a schema check against the wrong release.
    """
    try:
        image = yaml.safe_load(COMPOSE_FILE.read_text())["services"][APP]["image"]
    except (OSError, yaml.YAMLError, KeyError, TypeError) as e:
        raise CannotRun(f"{shown(COMPOSE_FILE)} has no services.{APP}.image") from e
    if "@" in image:
        # A digest pin is the better long-term choice, but then there is no tag to look the
        # schema up by — say so instead of guessing which release the digest is.
        raise CannotRun(f"{shown(COMPOSE_FILE)} pins {image} by digest; the schema is looked up by tag")
    tag = image.rpartition(":")[2]
    if not tag.startswith("v"):
        raise CannotRun(f"{shown(COMPOSE_FILE)} pins {image}: needs an explicit release tag (v2.1.23), not {tag!r}")
    return tag


def config_schema() -> Path:
    """The vendored schema for the pinned release — the file name carries the tag."""
    return SCHEMA_DIR / f"zot-schema-{image_tag()}.json"


def load_compose() -> tuple[str, dict]:
    text = COMPOSE_FILE.read_text()
    try:
        return text, yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise CannotRun(f"{shown(COMPOSE_FILE)} is not valid YAML: {e}") from e


def schema_error(error: jsonschema.ValidationError) -> str:
    """`storage.retention.policies[0].bogus: Additional properties are not allowed (...)`.

    The field path is the point: "config is invalid" would send the reader to a 130-line file
    and a strict loader they cannot run. Note that jsonschema reports an unknown key against
    the OBJECT holding it, so for `additionalProperties` the stray keys are appended to the
    path — otherwise the message would name `storage` for a typo in `storage.gcDelay`.
    """
    parts = [str(part) for part in error.absolute_path]
    if error.validator == "additionalProperties":
        parts += sorted(set(error.instance) - set(error.schema.get("properties", {})))
    path = ""
    for part in parts:
        path += f"[{part}]" if part.isdigit() else (f".{part}" if path else part)
    return f"{path or '(root)'}: {error.message}"


def load_config() -> bytes:
    """The zot config, checked against the schema of the pinned release before it is used.

    Offline and cheap by design: this is the check that must fail here rather than at zot's
    boot (header). It runs before the appliance is dialled, so a typo costs a second.

    The bytes returned are exactly the ones on disk — `sync_files` compares them byte-for-byte
    against the live file, so re-serialising the parsed document here would make every apply
    a write.
    """
    raw = CONFIG_FILE.read_bytes()
    try:
        config = json.loads(raw)
        schema = json.loads(config_schema().read_text())
    except json.JSONDecodeError as e:
        raise CannotRun(f"{shown(CONFIG_FILE)} is not valid JSON: {e}") from e
    except OSError as e:
        raise CannotRun(f"cannot read the vendored schema {shown(config_schema())}: {e}") from e
    try:
        # Draft 7 is what the vendored document declares; naming the class keeps jsonschema
        # from having to guess (and from resolving a remote metaschema to find out).
        errors = sorted(
            jsonschema.Draft7Validator(schema).iter_errors(config),
            key=lambda e: [str(part) for part in e.absolute_path],
        )
    except jsonschema.exceptions.SchemaError as e:  # the vendored file itself is broken
        raise CannotRun(f"{shown(config_schema())} is not a usable schema: {e.message}") from e
    if errors:
        details = "\n".join(f"  {schema_error(e)}" for e in errors[:5])
        more = "" if len(errors) <= 5 else f"\n  ... and {len(errors) - 5} more"
        raise CannotRun(
            f"{shown(CONFIG_FILE)} does not match the schema of the pinned zot "
            f"({config_schema().stem}):\n{details}{more}"
        )
    return raw


def load_credentials() -> bytes:
    """SOPS -> the JSON document zot's `credentialsFile` expects. Values never leave memory."""
    try:
        return json.dumps(json.loads(sops_decrypt(CREDENTIALS_FILE, "json").stdout), indent=2).encode() + b"\n"
    except json.JSONDecodeError as e:
        raise CannotRun(f"{shown(CREDENTIALS_FILE)} does not decrypt to JSON: {e}") from e


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()[:12]


# --------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------


async def ensure_dataset(mw: Middleware, plan: bool) -> str:
    present = await mw.call("pool.dataset.query", [["id", "=", CONFIG_DATASET]])
    if present:
        return "exists"
    if plan:
        return "would be created"
    await mw.call_job("pool.dataset.create", {"name": CONFIG_DATASET, "type": "FILESYSTEM"})
    return "created"


async def sync_files(mw: Middleware, plan: bool) -> list[tuple[str, str]]:
    """Write the declared files only where the live bytes or mode differ; report per file.

    Content comparison rather than a timestamp: an apply that rewrites identical bytes is an
    apply whose "nothing to do" cannot be trusted, and this app's config is small enough that
    reading it back costs nothing. The mode is compared too — `filesystem.put` only applies it
    on write, so a credentials file someone chmod-ed open would otherwise stay 0644 forever.

    No `filesystem.mkdir` for the directory: `filesystem.put` creates the parent itself
    (`os.makedirs(dirname)` in middleware's plugin), which is what makes a fresh dataset work
    on the first apply. The digest is reported only for the config, never for the credentials —
    a hash of a secret is still a leak, and there is nothing an operator would do with it.
    """
    outcomes = []
    for path, content, mode in (
        (f"{CONFIG_DIR}/config.json", load_config(), 0o644),
        (f"{CONFIG_DIR}/credentials.json", load_credentials(), 0o600),
    ):
        live = await mw.read_file(path)
        changes = []
        if live != content:
            changes.append(f"content {digest(content)}" if path.endswith("config.json") else "content")
        if live is not None and await mw.file_mode(path) != mode:
            changes.append(f"mode {mode:04o}")
        if not changes:
            outcomes.append((path, "unchanged"))
        elif plan:
            outcomes.append((path, f"would be written ({', '.join(changes)})"))
        else:
            await mw.write_file(path, content, mode)
            outcomes.append((path, f"written ({', '.join(changes)})"))
    return outcomes


def live_compose(app: dict) -> dict | None:
    """The compose a custom app's config holds; None when the app is not one.

    Two candidate keys because which one a custom app populates is only verifiable after the
    cutover (#181) — the appliance has no custom app to ask today. Both are read rather than
    guessed at, and `query` makes the answer visible the first time it runs against one.
    """
    if not app.get("custom_app"):
        return None
    config = app.get("config") or app.get("user_config") or {}
    if isinstance(config, str):
        try:
            config = yaml.safe_load(config)
        except yaml.YAMLError:
            return None
    return config if isinstance(config, dict) and "services" in config else None


async def apply(mw: Middleware, plan: bool) -> int:
    compose_text, compose = load_compose()
    app = await mw.app()

    if app is not None and not app.get("custom_app"):
        # Refuse before any write: a half-applied registry is worse than an unapplied one.
        raise Refused(
            f"app {APP} is a catalog install (custom_app=false), so app.update cannot replace its "
            "compose. This is the cutover ticket (#181): pre-warm the registry, delete the app, "
            "then run this command again — it will re-create it from this declaration."
        )

    action = "create" if app is None else "unchanged"
    if app is not None:
        current = live_compose(app)
        if current is None:
            action = "update (live config is not a custom-app compose)"
        elif current != compose:
            differing = sorted(
                {*current} ^ {*compose} | {k for k in current.keys() & compose.keys() if current[k] != compose[k]}
            )
            action = f"update ({', '.join(differing)})"

    dataset = await ensure_dataset(mw, plan)

    note(f"dataset {CONFIG_DATASET}: {dataset}")
    for path, outcome in await sync_files(mw, plan):
        note(f"{path}: {outcome}")
    note(f"app {APP}: {action}")

    if plan:
        note("plan only — nothing was written")
        return 0

    live, line = registry_status()
    if action == "unchanged":
        note("declaration already applied")
        note(f"registry: {line}")
        if not live:
            raise CannotRun("the declaration is applied but the registry does not answer /v2/")
        ok_line(f"{APP} unchanged")
        return 0

    payload = {"custom_compose_config_string": compose_text}
    if app is None:
        payload |= {"custom_app": True, "app_name": APP}
        await mw.call_job("app.create", payload)
    else:
        await mw.call_job("app.update", APP, payload)

    await await_running(mw)
    live, line = registry_status()
    note(f"registry: {line}")
    # Asserted, not merely reported: an apply that leaves the cluster's only image source down
    # must not look like success to whatever ran it.
    if not live:
        raise CannotRun(f"app {APP} is up but the registry does not answer /v2/")
    ok_line(f"{APP} applied from the declaration")
    return 0


async def await_running(mw: Middleware, timeout: float = 300.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        app = await mw.app()
        state = (app or {}).get("state")
        if state == "RUNNING":
            return
        if state in ("CRASHED", "STOPPED") or asyncio.get_running_loop().time() > deadline:
            raise CannotRun(f"app {APP} did not reach RUNNING (state: {state})")
        await asyncio.sleep(2)


def registry_status() -> tuple[bool, str]:
    """`/v2/` through the public name — the probe docs/registry.md's triage chain starts with."""
    try:
        with urllib.request.urlopen(f"{REGISTRY}/v2/", timeout=20) as response:
            return True, f"{response.status} {REGISTRY}/v2/"
    except (OSError, urllib.error.HTTPError) as e:
        return False, f"unreachable ({e})"


def expiry_note(certificate: dict) -> str:
    """` (88 days)` for a certificate object's `until`, which the API reports as a date string."""
    try:
        until = datetime.strptime(certificate["until"], "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return ""
    return f" ({(until - datetime.now(tz=timezone.utc)).days} days)"


async def query(mw: Middleware) -> int:
    app = await mw.app()
    if app is None:
        raise CannotRun(f"no app named {APP} on this appliance")
    compose = live_compose(app)
    _compose_text, declared = load_compose()
    note(f"app {APP}: {app['state']} · version {app.get('version')} · custom_app={app.get('custom_app')}")
    note(f"images: {', '.join(app.get('active_workloads', {}).get('images') or [])}")
    for mount in app.get("active_workloads", {}).get("volumes") or []:
        note(f"mount: {mount['source']} -> {mount['destination']} ({mount.get('mode') or 'rw'})")
    if compose is None:
        note("declaration: cannot compare — the live config is not a custom-app compose")
    elif compose == declared:
        note("declaration: in sync with truenas/zot/compose.yaml")
    else:
        note("declaration: DRIFTED from truenas/zot/compose.yaml")

    for name, content in (("config.json", load_config()), ("credentials.json", load_credentials())):
        live_file = await mw.read_file(f"{CONFIG_DIR}/{name}")
        if live_file is None:
            note(f"{name}: absent on the appliance — `mise run tn-apply` writes it")
        elif live_file == content:
            note(f"{name}: in sync with truenas/zot/")
        else:
            note(f"{name}: DRIFTED from truenas/zot/" + (" (declared " + digest(content) + ")" if name == "config.json" else ""))

    tls = json.loads(load_config())["http"]["tls"]
    note(f"certificate file: {tls['cert']}")
    note(f"key file: {tls['key']}")
    certificate = await mw.cert_object(tls["cert"])
    if certificate is None:
        note("certificate object: NONE — the config points at a file no certificate object owns")
    else:
        # Days left, not just the date: #178's wiring makes renewal automatic and silent, so
        # the only thing worth watching is whether it is still happening.
        note(f"certificate object: {certificate['name']} · valid until {certificate['until']}{expiry_note(certificate)}")
    live, line = registry_status()
    note(f"registry: {line}")
    ok_line(f"{APP} {app['state']}" + ("" if live else " · registry NOT answering"))
    return 0


async def lifecycle(mw: Middleware, action: str) -> int:
    app = await mw.app()
    if app is None:
        raise CannotRun(f"no app named {APP} on this appliance")
    running = action == "start"
    if app["state"] == ("RUNNING" if running else "STOPPED"):
        note(f"app {APP}: already {'running' if running else 'stopped'}")
        ok_line(f"{APP} {'running' if running else 'stopped'}")
        return 0
    await mw.call_job(f"app.{action}", APP)
    if running:
        await await_running(mw)
    note(f"app {APP}: {action} completed")
    ok_line(f"{APP} {'running' if running else 'stopped'}")
    return 0


async def audit(_mw: Middleware) -> int:
    raise CannotRun("the drift audit is #180 — this command is declared so its contract is visible")


async def run(args: argparse.Namespace) -> int:
    # Refuse before touching the appliance or decrypting anything: `audit` is a reserved name
    # (#180), and the honest answer offline is that answer, not a connection error.
    if args.command == "audit":
        return await audit(None)
    # `apply` and `query` are the two commands that read the declaration, and a bad one has to
    # be refused before a session is opened: a schema failure is not a reason to reach the
    # appliance, and `apply` must not get far enough to write. Parsing it a second time inside
    # those commands is deliberate — 3 KiB of JSON against a vendored 49 KiB schema costs
    # milliseconds, and it keeps each command's own preconditions in the command.
    if args.command in ("apply", "query"):
        load_config()
    async with Middleware(api_key()) as mw:
        match args.command:
            case "apply":
                return await apply(mw, args.plan)
            case "query":
                return await query(mw)
            case "start" | "stop" as action:
                return await lifecycle(mw, action)
            case _:  # argparse's choices make this unreachable
                raise CannotRun(f"unknown command {args.command}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Apply and inspect the zot registry app on TrueNAS (#177).")
    parser.add_argument("command", choices=("apply", "query", "audit", "start", "stop"))
    parser.add_argument("--plan", action="store_true", help="say what apply would change, write nothing")
    args = parser.parse_args()
    try:
        return asyncio.run(run(args))
    except Refused as e:
        note(str(e))
        return 3
    except CannotRun as e:
        note(str(e))
        return 2


if __name__ == "__main__":
    sys.exit(main())
