#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The Read-Only Lookup module: the metrics store, the log store and the hypervisor, behind one seam.

WHY IT EXISTS. A debugging session reaches for the same three surfaces over and over — the
metrics store, the log store, the hypervisor — and every one of them used to cost a hand-rolled
`kubectl port-forward` + `curl` + `python -c` incantation (16, 16 and 12 times in the 2026-11-17
freeze session alone). The incantations were never quite alike: a forgotten port, a mangled URL
encoding, a token header typed from memory. One place each is also one place to fix when the
Service, the port or the credential moves.

THE CONTRACT IS THE REASON IT IS A MODULE AND NOT A SCRIPT (#473). `scripts/query.sh` used to
promise `0` answered / `2` could not look and then deliver `1` from `${1:?usage}` and `2`–`5`
from an untrapped `jq` — the shell's own statuses, leaking past the contract at three different
sites. Here every "could not look" is ONE exception — `audit_common.AuditError`, the family's —
and `audit_common.run_cli` is the only thing that turns it into an exit code. There is no second
path to process exit: no `sys.exit` below `main`, no status handed out of a command substitution,
no `set -e` to make a failure look like whatever failed.

    prom(expr)     0 answered (the payload is stdout) | 2 could not look
    logs(logsql)   0 answered (the payload is stdout) | 2 could not look
    pve(path, f)   0 answered (the payload is stdout) | 2 could not look

`2` is not `1`: "the answer is empty" and "nothing answered" must not look alike. Nothing here
answers `1` at all — a lookup has no finding to report, so the audit family's third answer
("found something") does not exist for it, and the two never share code beyond the seam.

PORTS AND ADAPTERS. The three facts a lookup needs from the world are three callables in `Ports`
— `proxy` (kubectl's apiserver service proxy: the path to ask for), `http` (curl: a URL, headers
and whether to skip TLS verification) and `jq` (a document, a filter). `PRODUCTION` is the real
set, spawning `kubectl`/`curl`/`jq` from this process's PATH; the contract suite passes three
recorders instead and asserts what was asked for without a cluster, a hypervisor or a binary.
That is the whole seam, and it is one: no lookup spawns anything itself.

WHY THE APISERVER PROXY AND NOT A PORT-FORWARD. `kubectl get --raw .../services/<svc>:<port>/proxy/...`
needs no free local port and no background process to leak — the failure mode the OpenWrt intake
wizard kept running into (#473). The cost is that it is only as available as the apiserver, which
is the same availability question the cluster is already answering.

EVERYTHING HERE IS A GET. There is no apply, no import, no write: this is the tool you reach for
to find out what is true, and it stays safe to run while an incident is live.

WHAT IS DELIBERATELY NOT HERE: authentication of any kind beyond PVE's token (both stores are
cluster-internal and unauthenticated, which is why they are only reachable through the proxy),
caching (a debugging answer that might be stale is worse than no answer), and any opinion about
what the returned data means — no `Outcome`, no `Finding`. It prints the store's answer.

Usage: scripts/query.sh prom '<promql>'          (also: mise run vmq)
       scripts/query.sh logs '<logsql>'          (also: mise run vlogs)
       scripts/query.sh pve '<api-path>' [jq]    (also: mise run pve-api)
Suite: scripts/tests/test_lookups.py — stage `validate:test-lookups` of scripts/validate.sh.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
import subprocess
import sys
import urllib.parse

import audit_common

# The `<program>: ` prefix on every could-not-look line, the same word the shell adapter used.
PROGRAM = "query"
USAGE = "usage: query.sh prom <promql> | logs <logsql> | pve <api-path> [jq-filter]"

MONITORING_NS = "monitoring"

# PVE's two, in the order the message names them. Deliberately NOT read from a caller-supplied
# default: a lookup that silently ran without a token would answer 401 and read as the
# hypervisor rejecting the credential rather than the shell never having set it.
PVE_ENV = ("PROXMOX_VE_ENDPOINT", "PROXMOX_VE_API_TOKEN")


# ---------------------------------------------------------------- the stores
@dataclass(frozen=True)
class Store:
    """One in-cluster store, reachable only through the apiserver's service proxy.

    `service` is the Service that fronts it and `port` the port the Service exposes — the two
    facts that move, and the two the OpenWrt intake wizard kept its own copy of (it forwarded the
    log store's 9428 to a local 19428, a second answer that could drift). `path` is the store's
    own API path, joined under the proxy prefix. `limit` is the cap a query may return, fixed
    small for the stores that can answer with hundreds of megabytes nobody asked for.
    """

    service: str
    port: int
    path: str
    limit: int | None = None


METRICS = Store("vmsingle-victoria-metrics-k8s-stack", 8428, "api/v1/query")
# limit is fixed small: these are for reading, and a broad LogsQL query can return hundreds of
# megabytes of lines nobody asked for.
LOGS = Store("vlsingle-victoria-metrics-k8s-stack", 9428, "select/logsql/query", limit=20)


def encode(value: str) -> str:
    """Percent-encode one query-string value, all of it — a LogsQL query is nothing but delimiters."""
    return urllib.parse.quote(value, safe="")


def store_path(store: Store, expr: str) -> str:
    """The apiserver proxy path that asks `store` for `expr`, query string and all."""
    params = [("query", expr)]
    if store.limit is not None:
        params.append(("limit", str(store.limit)))
    query = "&".join(f"{key}={encode(value)}" for key, value in params)
    return f"/api/v1/namespaces/{MONITORING_NS}/services/{store.service}:{store.port}/proxy/{store.path}?{query}"


# ---------------------------------------------------------------- the ports
Proxy = Callable[[str], str]
"""An apiserver proxy path in, the store's response text out — `AuditError` when it cannot be asked."""

Http = Callable[[str, Mapping[str, str], bool], str]
"""A URL, the headers to send and whether to skip TLS verification in, the response body out."""

Jq = Callable[[str, str], str]
"""A document and a jq filter in, the filtered text out — `AuditError` when the filter cannot run."""


@dataclass(frozen=True)
class Ports:
    """Everything a lookup reaches the world through: three programs, and nothing else.

    Injected rather than reached for, so the module's own decisions — which Service, which port,
    how the query string is encoded, which failures are "could not look" — are assertable
    without a cluster. The real set lives in `PRODUCTION` below; a test passes its own.
    """

    proxy: Proxy
    http: Http
    jq: Jq


# ---------------------------------------------------------------- the adapters
def _run(argv: Sequence[str], what: str, *, stdin: str | None = None) -> str:
    """Run one program and return its stdout, or raise `AuditError` naming why it could not answer.

    The one place a missing binary and a non-zero status become "could not look". `what` is the
    caller's sentence for the run ("kubectl get --raw", "curl", "jq"), because the first line of
    a program's stderr says what went wrong and that sentence says which program was asked.
    """
    try:
        done = subprocess.run(argv, input=stdin, capture_output=True, text=True, check=False)
    except FileNotFoundError as err:
        raise audit_common.AuditError(f"{argv[0]} not found in PATH") from err
    if done.returncode != 0:
        first = done.stderr.strip().splitlines()[0] if done.stderr.strip() else "no stderr"
        raise audit_common.AuditError(f"{what} failed (exit {done.returncode}): {first}")
    return done.stdout


def kubectl_proxy(path: str) -> str:
    """The apiserver service proxy — no port-forward, no local port, no background process."""
    return _run(["kubectl", "get", "--raw", path], "kubectl get --raw")


def curl_get(url: str, headers: Mapping[str, str], insecure: bool) -> str:
    """A GET with headers; `-fsS` so a non-2xx status is a failure rather than an empty body.

    `-k` is the caller's decision (`PROXMOX_VE_INSECURE`), never a default: the token is the
    credential, and silencing TLS verification by default would make a misconfigured endpoint
    fail in a way nobody notices.
    """
    argv = ["curl", "-fsS"]
    if insecure:
        argv.append("-k")
    for name, value in headers.items():
        argv.extend(["-H", f"{name}: {value}"])
    argv.append(url)
    return _run(argv, "curl")


def jq_filter(document: str, expression: str) -> str:
    """`jq '<expression>'` over stdin — the one filter language the pve surface documents."""
    return _run(["jq", expression], "jq", stdin=document)


PRODUCTION = Ports(proxy=kubectl_proxy, http=curl_get, jq=jq_filter)


# ---------------------------------------------------------------- the surfaces
def pretty(text: str) -> str:
    """`python3 -m json.tool`'s rendering, and the text unchanged when it is not JSON.

    The two stores answer JSON, but not always: the log store answers one JSON record per LINE
    (so the whole document does not parse), and an error page is HTML. Both are worth printing
    as they came rather than refusing a lookup that did answer.
    """
    try:
        return json.dumps(json.loads(text), indent=4) + "\n"
    except json.JSONDecodeError:
        return text if text.endswith("\n") else text + "\n"


def prom(expr: str, ports: Ports = PRODUCTION) -> str:
    """An instant-vector PromQL query against the metrics store, pretty-printed."""
    return pretty(ports.proxy(store_path(METRICS, expr)))


def logs(logsql: str, ports: Ports = PRODUCTION) -> str:
    """A LogsQL query against the log store — the records as they come, one per line."""
    return pretty(ports.proxy(store_path(LOGS, logsql)))


def pve(
    path: str,
    filter_expression: str = ".data",
    ports: Ports = PRODUCTION,
    env: Mapping[str, str] | None = None,
) -> str:
    """A read-only GET on the PVE API, filtered by jq (`.data` unless the caller says otherwise).

    The token comes from the interactive shell's `env.d` (ADR-0011), so an unset variable is a
    could-not-look rather than a 401 that reads as a rejected credential.
    """
    environ = os.environ if env is None else env
    for name in PVE_ENV:
        if not environ.get(name):
            raise audit_common.AuditError(
                f"{name} is unset — run this from an interactive shell (chezmoi env.d, ADR-0011)"
            )
    endpoint = environ["PROXMOX_VE_ENDPOINT"]
    token = environ["PROXMOX_VE_API_TOKEN"]
    url = f"{endpoint.rstrip('/')}/api2/json/{path.lstrip('/')}"
    insecure = environ.get("PROXMOX_VE_INSECURE") == "true"
    try:
        body = ports.http(url, {"Authorization": f"PVEAPIToken={token}"}, insecure)
    except audit_common.AuditError as err:
        raise audit_common.AuditError(f"PVE API GET {path} failed on {endpoint}: {err}") from err
    return ports.jq(body, filter_expression)


# ---------------------------------------------------------------- the CLI
def _arity(args: Sequence[str], wanted: str, surface: str) -> None:
    """Refuse a wrong argument count here, where it is a could-not-look rather than a traceback."""
    if len(args) < 1 or len(args) > (2 if surface == "pve" else 1):
        raise audit_common.AuditError(f"{surface} takes {wanted}, got {len(args)} — {USAGE}")


def main(argv: Sequence[str]) -> int:
    """`prom` / `logs` / `pve`, with the exit-2 contract enforced by `audit_common.run_cli`."""

    def run() -> int:
        surface = argv[0] if argv else ""
        args = list(argv[1:])
        if surface not in ("prom", "logs", "pve"):
            raise audit_common.AuditError(f'unknown surface "{surface}" — {USAGE}')
        _arity(
            args,
            "one argument" if surface != "pve" else "one argument and an optional jq filter",
            surface,
        )
        if surface == "prom":
            sys.stdout.write(prom(args[0]))
        elif surface == "logs":
            sys.stdout.write(logs(args[0]))
        else:
            # `*args[1:]` rather than a literal `.data`: the default filter is `pve`'s to state.
            sys.stdout.write(pve(args[0], *args[1:]))
        return 0

    return audit_common.run_cli(PROGRAM, run)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
