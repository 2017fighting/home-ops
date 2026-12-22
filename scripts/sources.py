"""The environment, as one injected record: the only place a read's failure is worded.

CONTEXT.md "Source". A **Source** is one addressable place a check asks a question of — the cluster
API, a node, the metrics store, the appliance — and the five members of the Outcome family that
read one used to reach for it themselves. Seven copies of "run a program; a missing binary, a
non-zero exit or an unreadable answer is *could not look*" lived across `clusterread`, `lookups`,
`clusterdomain`, `verify-images`, `domain-scan` and two members' own files, which is how one of
them grew a second exception type and a hand-written exit code.

WHAT IS HERE, AND WHAT IS NOT. Four verbs, one record, one production set:

    kubectl   (...args) -> the `-o json` document        the cluster API
    talosctl  (address, path) -> text, or None           one file on one node
    metrics   (promql) -> the instant vector's rows      the metrics store
    appliance (api path) -> the payload                  TrueNAS's REST API

A member keeps its own sequencing — which order it asks, how many times, whether a derivation must
come first — because that is the member's judgement. What moves here is the asking: the process,
its timeout, its first stderr line, and the sentence a caller sees.

TWO SHAPES OF FAILURE, kept apart on purpose. A Source that cannot answer raises `CouldNotLook`,
which `outcome.run_cli` translates into `<program>: <reason>` and exit 2. A Source that answers
"the thing is not there" returns the absence instead: `talosctl` answers `None` for a file a node
does not have, because `spegel-verify` reports a missing `hosts.toml` as a FINDING — a node that
lost its mirror is the thing it exists to catch, not a reason to refuse the audit. That is the same
split the family already draws between `CouldNotLook` (raised) and a judge's `Refusal` (returned),
one level down.

`metrics` deliberately WRAPS `lookups.prom` rather than addressing the store itself: the store's
Service name and port are named once in this repo (`lookups.METRICS`), and CONTEXT.md's
**Read-Only Lookup** records why — a hardcoded copy here would make this module the second place to
edit when the metrics store moves, which is the drift that entry was written about. The appliance
is the one Source whose identity this module owns, because it is a URL and a key rather than a
program, and there is exactly one reader left (ADR-0073 retired the watch that shared it).

INJECTED, NOT REACHED FOR. `SOURCES` is the real set; a suite passes its own record and every
decision above becomes assertable without a cluster, a node, a store or an appliance. This is the
same shape as `lookups.Ports` (`Ports` + `PRODUCTION`), deliberately: one answer to "how does a
module reach the world" rather than two.

WHAT THIS MODULE DELIBERATELY DOES NOT DO. It does not read the repository: git's index and the
tracked YAML manifests are `manifests.py`, because a repo read has no environment to blame and its
blank answers are a judge's `Refusal`, not a refusal to look. It does not decide an empty read
either — each member words that itself (`CONTEXT.md` "Node Read" states why folding the two
answers makes one of them lie). And it holds no `Outcome`: a Source answers data or a reason, and
the family's report belongs to `outcome.py`.

Stdlib only, and the one import of ours is `outcome` (itself stdlib only), so a member that only
reads a cluster pays no parser at load — the floor `tests/test_outcome.py` pins.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
import json
import os
import subprocess
import time
from typing import Any
import urllib.error
import urllib.request

from outcome import CouldNotLook


@dataclass(frozen=True)
class Sources:
    """Everything a check reaches the environment through: four verbs, and nothing else.

    Injected rather than reached for, so a member's decisions — which read stands for "the cluster
    is unreachable", what it does with an empty answer, whether a missing node file is a finding —
    are assertable without a cluster, a node, a store or an appliance. The real set is `SOURCES`.

    Each verb raises `CouldNotLook` when it cannot answer, and the two returns that are NOT an
    answer are part of the interface: `talosctl`'s `None` is "that file is not on that node", and
    `appliance`'s payload is whatever the appliance said.
    """

    kubectl: Callable[..., dict[str, Any]]
    talosctl: Callable[[str, str], "str | None"]
    metrics: Callable[[str], list[Mapping[str, Any]]]
    appliance: Callable[[str], object]


# ---------------------------------------------------------------- the process, once
def _spawn(argv: list[str], *, what: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """Run one program; an absent binary or a timeout is already a could-not-look.

    The one triage every Source shares. A non-zero exit is NOT translated here — the caller words
    that sentence, because the caller is what knows whether a failure means "no answer" (kubectl)
    or "this file is not there" (talosctl).
    """
    try:
        return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=timeout)
    except FileNotFoundError as err:
        raise CouldNotLook(f"{argv[0]} not found in PATH — run 'mise install'") from err
    except subprocess.TimeoutExpired as err:
        raise CouldNotLook(f"{what} timed out after {timeout:g}s") from err


def _first_line(proc: subprocess.CompletedProcess[str]) -> str:
    """The program's first stderr line, or its exit status when it said nothing."""
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    return detail[0] if detail else f"exit {proc.returncode}"


# ---------------------------------------------------------------- the cluster API
def kubectl_json(*args: str) -> dict[str, Any]:
    """`kubectl ... -o json`, or raise `CouldNotLook`. Never returns a partial parse."""
    what = f"kubectl {' '.join(args)}"
    proc = _spawn(["kubectl", *args, "-o", "json"], what=what)
    if proc.returncode != 0:
        raise CouldNotLook(f"{what} failed: {_first_line(proc)}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as err:
        raise CouldNotLook(f"{what} returned unparseable JSON: {err}") from err


# ---------------------------------------------------------------- one file on one node
# What talosctl says when the path is simply not there, rather than when the node cannot answer.
# A missing file is a FINDING for the member that reads this (`spegel-verify`: a node with no
# hosts.toml has no mirror), so the adapter answers None instead of refusing the whole audit.
MISSING_FILE_MARKERS = ("no such file", "does not exist", "not found")
READ_TIMEOUT_SECONDS = 60


def talos_file(address: str, path: str) -> str | None:
    """The text of one file on one node, `None` when the file is not there.

    Raises `CouldNotLook` when the node cannot be asked at all — an unreachable machine is a hole
    in the answer, which the member decides how to report.
    """
    what = f"talosctl -n {address} read {path}"
    proc = _spawn(["talosctl", "-n", address, "read", path], what=what, timeout=READ_TIMEOUT_SECONDS)
    if proc.returncode == 0:
        return proc.stdout
    first = _first_line(proc)
    if any(marker in first.lower() for marker in MISSING_FILE_MARKERS):
        return None
    raise CouldNotLook(f"{what} failed: {first}")


# ---------------------------------------------------------------- the metrics store
def metric_rows(expr: str) -> list[Mapping[str, Any]]:
    """One PromQL read: the instant vector's rows, or raise `CouldNotLook`.

    Through `lookups.prom` and not around it — see this module's header. A `status` other than
    `success` is the store refusing the query, which is a could-not-look like any other.
    """
    import lookups  # imported here: lookups needs `outcome`, and this module is imported by members

    try:
        body = json.loads(lookups.prom(expr))
    except json.JSONDecodeError as err:
        raise CouldNotLook(f"the metrics store returned non-JSON: {err}") from err
    if not isinstance(body, dict) or body.get("status") != "success":
        error = body.get("error", "no error field") if isinstance(body, dict) else "not a JSON object"
        raise CouldNotLook(f"the metrics store refused the query: {error}")
    return body["data"]["result"]


# ---------------------------------------------------------------- the appliance
# The appliance's own address, overridable for a NAS that moves. ADR-0073 retired the in-cluster
# reader of the same two names (the Snapshot watch); `dataset-audit` is now the only reader left,
# and the key arrives from the environment because that audit runs by hand.
TRUENAS_URL = os.environ.get("TRUENAS_URL", "https://truenas.example.com").rstrip("/")

# How long a 5xx retry waits before the second and final attempt. Module-level so the suite can
# zero it: a case about the retry should not spend five seconds asleep.
RETRY_PAUSE_SECONDS = 5


def appliance_http_failure(path: str, status: int) -> str:
    """The `CouldNotLook` text for one HTTP status — a rejected credential is not just a number.

    `HTTP 401` is what the appliance says; on this cluster the usual cause is the caller's read,
    not the key. The documented one is `sops -d … | yq '.stringData."api-key"'`, and `yq` without
    `-r` emits the value still quoted — so the appliance is handed `"2-fnV…"` and refuses a key
    that is perfectly good. Measured 2026-12-14 (#718): the same key is 69 bytes / 401 unquoted-by-
    `yq` against 67 bytes / 200 with `-r`. A message that said "rotate it" would send the reader to
    destroy a working credential to fix an argument, which is why the read is named first and the
    driver's own login call second. 403 joins 401 because a key whose user lost pool access is the
    same thing to act on.
    """
    if status in (401, 403):
        return (
            f"GET {path} -> HTTP {status}: the appliance rejected TRUENAS_API_KEY as presented — "
            "check how it was read (`yq -r`, or the value keeps its quotes; #718), then verify the "
            "key itself with `auth.login_with_api_key`. "
            "docs/storage-snapshots.md › Verify that a volume is actually scheduled"
        )
    return f"GET {path} -> HTTP {status}"


def appliance_get(path: str, *, opener=urllib.request.urlopen) -> object:
    """One GET against the appliance, or `CouldNotLook`. The family's fourth Source verb.

    Mirrors the retired watch's `appliance_get` (same header, same timeout) so the two agree about
    what "the appliance answered" means. The key is the driver's own, used here the way the
    runbook's Verify step uses it: `sops -d infrastructure/storage/truenas-csi-secret.sops.yaml |
    yq -r '.stringData."api-key"'`. Deliberately the environment and not a sops call of its own —
    one credential source in a tool that runs against a live appliance, and the error line teaches
    the read rather than duplicating it.

    A 5xx GETS ONE RETRY, AND ONLY ONE. It is the appliance failing to answer rather than refusing
    the read, and under load that is what its front end says instead: measured 2026-12-14 (#724),
    the appliance answered `504` to back-to-back calls while it was destroying a 544 GiB NFS
    dataset, then answered the same request `200` eleven seconds later — the CSI driver's own
    `DeleteVolume` retry in that same window succeeded on the second attempt. A 4xx is final on
    the first answer (a rejected credential is not going to become accepted), and a second 5xx is
    final too: the runbook's rule for a held lease applies here as well — stop, do not loop.
    """
    key = os.environ.get("TRUENAS_API_KEY", "")
    if not key:
        raise CouldNotLook(
            "TRUENAS_API_KEY is unset — read the driver's key out of the SOPS secret first "
            '(docs/storage-snapshots.md › Verify: sops -d infrastructure/storage/truenas-csi-secret.sops.yaml '
            '| yq -r \'.stringData."api-key"\') and export it'
        )
    request = urllib.request.Request(TRUENAS_URL + path)
    request.add_header("Authorization", "Bearer " + key)
    request.add_header("Accept", "application/json")
    for attempt in (1, 2):
        try:
            with opener(request, timeout=60) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            error.close()  # the body is never read; release the connection on both paths
            if error.code >= 500 and attempt == 1:
                time.sleep(RETRY_PAUSE_SECONDS)
                continue
            message = appliance_http_failure(path, error.code)
            raise CouldNotLook(f"{message} (after {attempt} attempt(s))") from error
        except urllib.error.URLError as error:
            raise CouldNotLook(f"GET {path} -> {error.reason}") from error
        except json.JSONDecodeError as error:
            raise CouldNotLook(f"GET {path} -> unparseable JSON: {error}") from error
    raise AssertionError("unreachable: the loop either returns or raises")


# The real set. A suite passes its own record instead; nothing here is reached for by a member.
SOURCES = Sources(
    kubectl=kubectl_json,
    talosctl=talos_file,
    metrics=metric_rows,
    appliance=appliance_get,
)
