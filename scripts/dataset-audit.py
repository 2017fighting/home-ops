"""Report TrueNAS datasets nothing in the cluster references, and VolumeSnapshotContents naming none (#487).

THE OTHER DIRECTION. `scripts/pv-audit.py` audits PersistentVolumes that no manifest declares; this
audits the datasets behind them, which `Retain` keeps after every object that named them is gone.
Measured when #487 was filed: `nova/k8s/` held **52 datasets and 29 live PV handles** — 23 orphans
left by `retainPolicy: Retain`, the largest of them 432 GiB. Nothing deleted them and nothing
reported them, because no check in this repo could see the appliance at all.

WHY IT COMBOUNDS, which is why the issue is not just housekeeping. On a `snap*` tier `DeleteVolume`
never runs (ADR-0055), and `DeleteVolume` is what calls `deleteSnapshotTaskForDataset` — so a PVC
deleted without the runbook's three steps leaves a dataset whose periodic task **keeps snapshotting
it forever**. The runbook is the mitigation; this is the detector. Which is why every orphan is
reported with the ids of the tasks still running against it: without them the report is a
`zfs destroy` prompt, and with them, it is the runbook's own order (task, then dataset). Every
task, not the last one — a dataset can carry two, and the reader has to delete all of them.

THE DENOMINATOR IS THE LIVE STORAGECLASS LIST, not a list of paths kept here. Every class carrying
`pool` + `datasetPath` names one tree, and the audit reads the datasets under each. Three things
follow, and they are the same three ADR-0059 D3 gives for the Snapshot watch. A tier is audited the
day its class ships. `nova/k8s` was covered that way while `truenas-nfs-retain` declared it; the
class retired on 2026-12-14 (#747) and the tree went with it, so the legacy tree is now outside every
denominator — the blind spot `docs/storage-snapshots.md`'s Known gaps record, with `--prefix nova` as
the on-demand reach. And no hand-kept list can go stale —
`home-ops/nfs/scratch` being a tier today and gone tomorrow is a class edit, not an audit edit.
`--prefix` aims the audit somewhere else on purpose (the k3s-era `nova/important/app` tree, 62 GiB
with no PV naming it, is the obvious one). That tree is **not** in the default denominator, and the
boundary is ADR-0059's: a host-managed tree is not a **Snapshot class** artifact, and adding it to a
default would make this audit report the hypervisor's storage as PVC debris.

THREE BUCKETS, because the retention debt has three shapes:

  dataset, no PV          A dataset under an audited path that no PersistentVolume's
                         `spec.csi.volumeHandle` (or static `spec.nfs.path`) names. Reported with
                         its `used`, its newest snapshot and every `pool.snapshottask` keyed to it.
  VolumeSnapshotContent   A snapshot object whose `snapshotHandle` names a dataset the appliance
                         does not have. This is ADR-0013's deliberate residue — four hand-taken
                         contents whose datasets went with the `datasetPath: k8s` change, kept as
                         the only trace of the 22 lost recovery points — and the same shape a
                         half-deleted volume leaves. Deliberately narrow: a handle this audit
                         cannot resolve (no `@`, or a dataset outside every audited path) is
                         COUNTED on the OK line and not judged, because a flat-era handle
                         `nova/pvc-<uuid>@…` names a tree no class declares and reporting 300 of
                         them as dangling would be the audit's bug, not the cluster's.
  KEEP                    A human said keep it, with a reason. Same contract as `pv-audit`'s map
                         and `pvc-audit`'s: without somewhere to record the judgement, a
                         deliberate recovery point fails the audit with exit 1 forever, which
                         pressures the next reader into deleting the very thing someone chose to
                         keep. An entry without a reason is drift, and the suite says so.

WHAT IT DELIBERATELY DOES NOT DO. It deletes nothing — every finding is a question for a human,
and the runbook owns the answer. It reads one level below each `datasetPath`, because each of those
is a **leaf** tier directory whose children are the volumes (ADR-0055 §4): recursing would also
lower any bookkeeping child the driver ever adds under a volume into the report. And it does not
trust the task's own `state` field, for ADR-0059 D9's reason — whether it survives an appliance
reboot was never established, so the id and `enabled` are reported and the judgement stays with the
reader.

Usage:  mise run dataset-audit [-- --prefix nova/important/app]
        TRUENAS_API_KEY=… mise run dataset-audit     (the runbook's Verify step shows the sops read;
                                                      docs/storage-snapshots.md › Verify that a volume
                                                      is actually scheduled)
Exit:   the family's 0/1/2 (scripts/audit_common.py). 2 covers an unset TRUENAS_API_KEY, an
        appliance that rejects it AS PRESENTED (a 401/403, which here is usually the value's
        quoting rather than the key — see `appliance_http_failure`), an unreachable appliance, a
        failing kubectl, an empty dataset read and a PersistentVolume set that derives no handle
        at all.
Streams: `emit` splits them (scripts/audit_common.py): everything is diagnostic except the single OK
        line, which is the only thing on stdout — so `mise run dataset-audit > /dev/null` still shows
        the report and a caller can read stdout as one line.

Tests: scripts/tests/test_dataset_audit.py — offline, over injected ports; the shared
`auditharness.Member` row is NOT used, and that test file's header says why (its fixture protocol
models `kubectl -o json`, and this member's second read is the appliance's REST API).
"""

import argparse
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from audit_common import (
    AuditError,
    Outcome,
    Refusal,
    emit,
    refuse_blank_derivation,
    refuse_empty,
    run_cli,
)
from clusterread import kubectl_json

PROGRAM = "dataset-audit"

# The appliance's own address, overridable for a NAS that moves. ADR-0073 retired the
# in-cluster reader of the same two names (the Snapshot watch); this audit is now the only
# reader left, and the key arrives from the environment because this runs by hand.
TRUENAS_URL = os.environ.get("TRUENAS_URL", "https://truenas.example.com").rstrip("/")

# How long a 5xx retry waits before the second and final attempt. Module-level so the suite can
# zero it: a case about the retry should not spend five seconds asleep.
RETRY_PAUSE_SECONDS = 5

# Reported objects this repo has decided to KEEP. Same purpose and shape as pv-audit's map: the
# audit's answer is "a human judges", so the human needs somewhere to record that judgement in
# git where a reviewer can see it. The key is the subject's own name — a dataset path
# (`nova/k8s/pvc-<uuid>`) for the first bucket, a VolumeSnapshotContent name (`restore-<app>`) for
# the second — and the two cannot collide, because a k8s object name carries no `/`. An entry
# without the reason is drift, and scripts/tests/test_dataset_audit.py fails on one.
#
#   dataset path or VolumeSnapshotContent name: why it is kept, and what a reader must know before
#   deleting it
KEEP: dict[str, str] = {
    # ADR-0013 left four hand-taken VolumeSnapshotContent objects behind whose snapshotHandles name
    # datasets the `datasetPath: k8s` change removed. They are inert — they cannot be restored from
    # and hold no pool space — and they are the only remaining trace of the 22 recovery points the
    # 2026-07-11 incident destroyed. Each is named here, with its own reason, once the live names
    # are read off the cluster: an entry may not be invented by an agent that never saw the object.
}


def appliance_http_failure(path: str, status: int) -> str:
    """The `AuditError` text for one HTTP status — a rejected credential is not just a number.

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
    """One GET against the appliance, or `AuditError`. The audit's second read verb.

    Mirrors the watch's `appliance_get` (same header, same timeout) so the two agree about what
    "the appliance answered" means. The key is the driver's own, used here the way the runbook's
    Verify step uses it: `sops -d infrastructure/storage/truenas-csi-secret.sops.yaml | yq -r
    '.stringData."api-key"'`. Deliberately the environment and not a sops call of its own — one
    credential source in an audit that runs against a live appliance, and the error line teaches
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
        raise AuditError(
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
            raise AuditError(f"{message} (after {attempt} attempt(s))") from error
        except urllib.error.URLError as error:
            raise AuditError(f"GET {path} -> {error.reason}") from error
        except json.JSONDecodeError as error:
            raise AuditError(f"GET {path} -> unparseable JSON: {error}") from error
    raise AssertionError("unreachable: the loop either returns or raises")


# ---------------------------------------------------------------- the reads
def class_paths(classes: list[dict]) -> list[str]:
    """`<pool>/<datasetPath>` for every StorageClass that declares one — the audited trees.

    A class with no `datasetPath` (the flat `truenas-*`-retain shape) declares no tree, so it
    contributes nothing: its volumes sit at the pool root, which is where `nova/data` and the
    hand-made tasks live, and that is the hypervisor's tree rather than this audit's.
    """
    paths = set()
    for item in classes:
        parameters = item.get("parameters") or {}
        pool, path = parameters.get("pool"), parameters.get("datasetPath")
        if isinstance(pool, str) and pool and isinstance(path, str) and path:
            paths.add(f"{pool}/{path}")
    return sorted(paths)


def referenced_datasets(pvs: list[dict]) -> set[str]:
    """Every dataset path a PersistentVolume names.

    Both spellings of "this volume lives there": the CSI handle (which IS the dataset path for
    truenas-csi — `nova/home-ops/nfs/snap30d/pvc-<uuid>`) and a static NFS volume's export path,
    which is `/mnt/` + the dataset path (the runbook's own mapping, and how the hardlink substrate
    is mounted). A Released PV still names its dataset, so its dataset is NOT an orphan here —
    that PV's own fate is `pv-audit`'s finding, not this one's.
    """
    named = set()
    for pv in pvs:
        spec = pv.get("spec") or {}
        handle = (spec.get("csi") or {}).get("volumeHandle")
        if isinstance(handle, str) and handle:
            named.add(handle)
        path = (spec.get("nfs") or {}).get("path")
        if isinstance(path, str) and path.startswith("/mnt/"):
            named.add(path[len("/mnt/") :])
    return named


def _size(used: object) -> int | None:
    """A TrueNAS `used`/`available` property as an int, or None when the shape is not one.

    The API answers `{"parsed": 123, "rawvalue": "123", "value": "123B"}`; both documented spellings
    are accepted because the appliance's own field set has moved between versions, and an
    unreadable one must not read as "0 B" (which is what a coerced default would say about a 432 GiB
    dataset).
    """
    if isinstance(used, int):
        return used
    if not isinstance(used, dict):
        return None
    parsed = used.get("parsed")
    if isinstance(parsed, int):
        return parsed
    raw = used.get("rawvalue")
    return int(raw) if isinstance(raw, str) and raw.isdigit() else None


def _epoch(properties: object) -> int | None:
    """`properties.creation.parsed.$date` (epoch ms) or `rawvalue` (epoch s), as seconds.

    The FALLBACK order for `newest_of`, for a payload that carries `properties` and no `createtxg` —
    the shape `pool/snapshot` answers, which this audit read until #724 folded the listing into the
    tree read. The watch's helper, kept in step with it on purpose: the two read the same field of
    the same object, and a divergence would make the audit's "newest" disagree with the alert's.
    """
    if not isinstance(properties, dict):
        return None
    creation = properties.get("creation")
    if not isinstance(creation, dict):
        return None
    parsed = (creation.get("parsed") or {}).get("$date")
    if isinstance(parsed, int):
        return parsed // 1000
    raw = creation.get("rawvalue")
    return int(raw) if isinstance(raw, str) and raw.isdigit() else None


def _txg(value: object) -> int | None:
    """A snapshot's `createtxg` as an int, or None — the appliance answers it as a STRING.

    Measured 2026-12-14 (#724) on TrueNAS-25.10.4: `extra.snapshots=true` answers
    `"createtxg": "9644920"`. An `isinstance(x, int)` reader loses the ordering silently — every
    snapshot then ties at -1 and the report names whichever row the payload happened to list
    first, which is NOT the newest: the inline array came back `12-12, 12-08, 12-13, …`. The same
    lesson as `_size`'s two spellings, and the same failure mode — a quiet wrong answer rather
    than a visible one.
    """
    if isinstance(value, int):
        return value
    return int(value) if isinstance(value, str) and value.isdigit() else None


def newest_of(snapshots: object) -> str | None:
    """The newest snapshot in one dataset's `snapshots[]`, by short name — any name, not only `auto-…`.

    ORDERED BY `createtxg`, THE APPLIANCE'S OWN COUNT. It is the transaction group the snapshot was
    created in, so it only increases, and it orders a hand-taken `@migrate` against a scheduled
    `auto-…` correctly — which a name sort cannot, and which is why the retired Snapshot watch's
    "count only the driver's schema" was a different question (ADR-0059). Two readings are
    accepted, `"…"` and `…`, because the appliance answers the first; `_epoch` stays as the
    fallback for a payload that carries `properties` and no txg, because that is the shape
    `pool/snapshot` answers and this audit used to read.

    The question here is what an orphan still holds before someone destroys it: a hand-taken
    `@migrate` or a `csi-clone-` leftover is exactly as interesting as a scheduled one, so the
    report names whichever is newest and lets the reader judge.
    """
    best: tuple[int, str] | None = None
    for snapshot in snapshots if isinstance(snapshots, list) else []:
        if not isinstance(snapshot, dict):
            continue
        label = snapshot.get("snapshot_name") or str(snapshot.get("id") or "").partition("@")[2]
        if not label:
            continue
        txg = _txg(snapshot.get("createtxg"))
        moment = txg if txg is not None else _epoch(snapshot.get("properties"))
        candidate = (moment if moment is not None else -1, label)
        if best is None or candidate[0] > best[0]:
            best = candidate
    return best[1] if best is not None else None


def read_datasets(read, prefixes: tuple[str, ...]) -> list[dict]:
    """The volume datasets under each audited path: `{name, used, newest}`.

    ONE CALL PER AUDITED PATH, WITH THE SNAPSHOTS ASKED FOR INLINE. `pool/dataset?id=<path>`, with
    `extra.children=true&extra.snapshots=true`, answers the tier root, its volume children, and
    each child's own `snapshots[]` — the call the retired watch used for the tree, extended by the
    one flag that removed a per-orphan call. Measured 2026-12-14 (#724) on TrueNAS-25.10.4:

      pool/dataset?id=<tier>&extra.snapshots=true    1.4 s   (13 children, 116 snapshots)
      pool/snapshot?dataset=<one dataset>           10.3 s   (10 rows, and 10.3 s for `limit=1`
                                                             or any other filter, and 11.0 s for
                                                             the whole pool as well)

    That endpoint's cost is fixed per CALL, not per row: a run of 25 orphans paid 25 × 10.3 s —
    4m19s measured — and died on any call the loaded appliance answered `504`. Folding the
    listing into the tree read makes the whole audit three calls of ~1.4 s on this estate, and
    leaves no separate snapshot read to fail: what a dataset holds is now part of the same answer
    that says it exists. `snapshots[]` carries `createtxg` and no `properties`, which is why
    `newest_of` orders by txg.

    A tree with no dataset is skipped rather than refused: a class may name a tier nothing has been
    created in yet (ADR-0055's first restore into a fresh tier is that shape). If EVERY path comes
    back empty the judge refuses, because then the read — not the cluster — is what failed.

    The tier root itself is excluded on purpose: it is the directory `create_ancestors` builds, no
    PV ever names it, and reporting it would put one permanent false finding in front of every
    reader. Only its children are volumes.
    """
    found: list[dict] = []
    for prefix in prefixes:
        query = urllib.parse.urlencode(
            {
                "id": prefix,
                "extra.children": "true",
                "extra.snapshots": "true",
                "extra.topology": "false",
                "extra.retention": "false",
            }
        )
        answer = read(f"/api/v2.0/pool/dataset?{query}")
        if not isinstance(answer, list) or not answer:
            continue
        root = answer[0] if isinstance(answer[0], dict) else {}
        for child in root.get("children") or []:
            name = child.get("name") if isinstance(child, dict) else None
            if not name:
                continue
            found.append(
                {
                    "name": name,
                    "used": _size(child.get("used")),
                    "newest": newest_of(child.get("snapshots")),
                }
            )
    return found


def task_index(tasks: object) -> dict[str, list[dict]]:
    """`pool.snapshottask` entries keyed by dataset — every id the delete order needs first.

    A LIST per dataset, because one dataset can carry more than one task and the field's whole job
    is "delete this task FIRST". Keeping the last one silently is the failure this collection
    exists to prevent: the reader deletes the id they were shown, the remaining task keeps
    snapshotting a dataset nobody is watching, and the audit goes quiet about it — a worse state
    than the one it was written to report. Any number is fine; hiding one is not.
    """
    index: dict[str, list[dict]] = {}
    for task in tasks if isinstance(tasks, list) else []:
        dataset = task.get("dataset") if isinstance(task, dict) else None
        if dataset:
            index.setdefault(dataset, []).append(task)
    return index


# ---------------------------------------------------------------- the judgement
@dataclass(frozen=True)
class Assessment:
    """What the audit found: the two finding buckets, the kept objects, and the read's own size."""

    orphans: tuple[dict, ...]
    dangling: tuple[dict, ...]
    kept: tuple[dict, ...]
    datasets: int
    in_use: int
    vscontents: int
    outside: int
    prefixes: tuple[str, ...]


def _under(dataset: str, prefixes: tuple[str, ...]) -> bool:
    return any(dataset == prefix or dataset.startswith(prefix + "/") for prefix in prefixes)


def judge(
    datasets: list[dict],
    named: set[str],
    tasks: dict[str, list[dict]],
    vscontents: list[dict],
    prefixes: tuple[str, ...],
) -> Assessment | Refusal:
    """Pure judgement over the two reads — total, so an unreadable input is a value."""
    if not datasets:
        return refuse_empty("datasets under the audited paths")
    if not named:
        return refuse_blank_derivation(
            "PersistentVolume volumeHandles — refusing to call every dataset an orphan"
        )

    seen = {record["name"] for record in datasets}
    orphans: list[dict] = []
    kept: list[dict] = []
    in_use = 0
    for record in datasets:
        if record["name"] in named:
            in_use += 1
            continue
        finding = {
            "kind": "dataset",
            "name": record["name"],
            "used": record["used"],
            "newest": record["newest"],
            "tasks": tasks.get(record["name"], []),
        }
        if record["name"] in KEEP:
            finding["reason"] = KEEP[record["name"]]
            kept.append(finding)
        else:
            orphans.append(finding)

    dangling: list[dict] = []
    outside = 0
    for content in vscontents:
        meta = content.get("metadata") or {}
        name = meta.get("name")
        source = (content.get("spec") or {}).get("source") or {}
        handle = source.get("snapshotHandle") or (content.get("status") or {}).get("snapshotHandle")
        if not isinstance(handle, str) or "@" not in handle:
            outside += 1  # a dynamic content whose driver handle this audit does not model
            continue
        dataset = handle.partition("@")[0]
        if not _under(dataset, prefixes):
            outside += 1  # names a tree no class declares: nova/data, a flat-era zvol, …
            continue
        if dataset in seen:
            continue
        finding = {"kind": "VolumeSnapshotContent", "name": name or "-", "handle": handle}
        if name in KEEP:
            finding["reason"] = KEEP[name]
            kept.append(finding)
        else:
            dangling.append(finding)

    return Assessment(
        orphans=tuple(orphans),
        dangling=tuple(dangling),
        kept=tuple(kept),
        datasets=len(datasets),
        in_use=in_use,
        vscontents=len(vscontents),
        outside=outside,
        prefixes=prefixes,
    )


# ---------------------------------------------------------------- the report
def human(count: int | None) -> str:
    """A byte count a reader can size against the pool ("20.18 TiB free of 87")."""
    if count is None:
        return "unknown"
    for unit, size in (("TiB", 2**40), ("GiB", 2**30), ("MiB", 2**20), ("KiB", 2**10)):
        if count >= size:
            return f"{count / size:.1f}{unit}"
    return f"{count}B"


def render(assessment: Assessment) -> Outcome:
    """The audit's report: kept-by-decision diagnostics, then the unaccounted objects."""
    notes = [
        f"  kept by decision: {record['kind']} {record['name']} — {record['reason']}"
        for record in assessment.kept
    ]
    if assessment.outside:
        notes.append(
            f"  outside these paths, not judged: {assessment.outside} VolumeSnapshotContent(s) whose "
            f"snapshotHandle names no dataset under an audited path (the flat tree, nova/data, or a "
            f"driver handle this audit does not model)"
        )

    counts = (
        f"{assessment.datasets} datasets under {len(assessment.prefixes)} audited path(s): "
        f"{assessment.in_use} named by a PersistentVolume, {len(assessment.orphans)} orphaned, "
        f"{len(assessment.kept)} kept by decision; "
        f"{assessment.vscontents} VolumeSnapshotContents: {len(assessment.dangling)} naming a missing dataset, "
        f"{assessment.outside} outside these paths"
    )
    if not assessment.orphans and not assessment.dangling:
        return Outcome.clean(f"OK — {counts}", notes=notes)

    details: list[str] = []
    for record in sorted(assessment.orphans, key=lambda r: r["name"]):
        details.append(f"    {record['name']}")
        details.append(f"      used={human(record['used'])} newest={record['newest'] or 'none'}")
        tasks = record["tasks"]
        if tasks:
            for task in tasks:
                enabled = "enabled" if task.get("enabled") else "DISABLED"
                details.append(
                    f"      task={task.get('id')} ({enabled}) — delete this task FIRST; "
                    f"DeleteVolume never runs under Retain, so it outlives the dataset's owner otherwise"
                )
        else:
            details.append("      task=none — nothing is snapshotting it any more")
    for record in sorted(assessment.dangling, key=lambda r: r["name"]):
        details.append(f"    {record['name']}")
        details.append(f"      VolumeSnapshotContent snapshotHandle={record['handle']}")
        details.append("      the dataset that handle names does not exist on the appliance")

    return Outcome.found(
        summary=(
            f"{len(assessment.orphans)} dataset(s) no PersistentVolume names and "
            f"{len(assessment.dangling)} VolumeSnapshotContent(s) name a dataset the appliance does not have:"
        ),
        notes=notes,
        details=tuple(details),
        epilogue=(
            "\n  Retain is why these exist: the dataset outlives the object that named it, so none of\n"
            "  this is data loss — it is storage nothing in git or the cluster can see. Nothing here\n"
            "  is deleted automatically. Before deleting a dataset, record what it holds; then follow\n"
            "  docs/storage-snapshots.md › \"Deleting a snap* PVC\": delete the snapshot task, then the\n"
            "  dataset, then any Released PV. A dataset someone chose to keep goes in KEEP above with\n"
            "  its reason, so a deliberate recovery point does not fail this audit forever (ADR-0013\n"
            "  left four such VolumeSnapshotContents behind). See ADR-0055 and #487."
        ),
    )


# ---------------------------------------------------------------- the CLI
def main(*, kubectl=None, appliance=None, prefixes=None) -> int:
    read_k8s = kubectl_json if kubectl is None else kubectl
    read_appliance = appliance_get if appliance is None else appliance

    audited = tuple(prefixes or ())
    if not audited:
        audited = tuple(class_paths(read_k8s("get", "storageclasses").get("items") or []))
    if not audited:
        return emit(
            PROGRAM,
            Outcome.from_refusal(
                Refusal(
                    reason=(
                        "no path to audit — no StorageClass declares pool+datasetPath and --prefix was "
                        "not given, so this run would judge nothing"
                    )
                )
            ),
        )

    pvs = read_k8s("get", "pv").get("items") or []
    named = referenced_datasets(pvs)
    datasets = read_datasets(read_appliance, audited)
    if not datasets:
        # Nothing to judge means the read failed, not that a tier is empty: refusing here also
        # keeps the audit from asking the cluster a question it has no denominator for.
        return emit(PROGRAM, Outcome.from_refusal(refuse_empty("datasets under the audited paths")))

    tasks = task_index(read_appliance("/api/v2.0/pool/snapshottask"))
    vscontents = read_k8s("get", "volumesnapshotcontent").get("items") or []

    judged = judge(datasets, named, tasks, vscontents, audited)
    if isinstance(judged, Refusal):
        return emit(PROGRAM, Outcome.from_refusal(judged))
    return emit(PROGRAM, render(judged))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Report TrueNAS datasets no PersistentVolume references (#487).",
    )
    parser.add_argument(
        "--prefix",
        action="append",
        metavar="POOL/PATH",
        help=(
            "audit this dataset tree instead of every StorageClass pool+datasetPath (repeatable). "
            "Used to aim the audit at a host-managed tree such as nova/important/app."
        ),
    )
    arguments = parser.parse_args()
    raise SystemExit(run_cli(PROGRAM, lambda: main(prefixes=arguments.prefix)))
