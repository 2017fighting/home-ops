#!/usr/bin/env python3
"""CNPG recovery-point reaper (ADR-0057).

The program ships as `infrastructure/database/cnpg-reaper/reaper.py` and is mounted
from the ConfigMap at `/app/reaper.py`; the ConfigMap's `data.reaper.py` block is
generated from this file by `scripts/embeddedpy.py --write`. It is stdlib-only Python
in a ConfigMap rather than a repo-owned image: ~240 lines for something this small
costs more to keep alive than the thing it does.

WHAT IT DOES, per Cluster that carries the `home-ops/reaper` annotation (the value is that
Cluster's keep count; an empty value means the Job's KEEP_COMPLETED, 30):
  · keeps the newest N *completed* Backups, and refuses to prune at all when the
    newest completed one is older than STALE_HOURS — a broken backup chain must not
    have its remaining evidence deleted by the very job that runs on a schedule;
  · deletes each older Backup's VolumeSnapshots explicitly, THEN the Backup, rather
    than trusting ownerRef GC. The GC does work here (`snapshotOwnerReference:
    backup`, verified on live objects), but with the Retain policy still on some
    contents a GC-only delete removes the object and leaves the ZFS snapshot — so
    the order is the one that can be observed in the log;
  · writes what it did to ConfigMap/cnpg-reaper-last-run, then exits non-zero if any
    delete failed (that is what makes the Job Failed and the alert fire);
  · resends the API server's own pre-execution refusals — 429 and 503, honouring their
    Retry-After — which is what keeps a healthy cluster from reading as a failed run.
    2026-12-13 16:17Z is the case: `Cacher.GetList` answered this program's selector
    LIST with 429 because the CNPG `backups` watch cache was uninitialized (KEP-4568),
    the Pod died on the uncaught HTTPError, and the Job's backoffLimit produced a clean
    17-Backup run seconds later. The retry moves that recovery inside the run.

WHY IT EXISTS AT ALL: CNPG does not prune volumeSnapshot backups. `spec.backup.
retentionPolicy` is consumed only on the Barman path (CNPG 1.30.2
`backupMaintenance`), `ScheduledBackup` has no retention field, and upstream has the
gap open as cloudnative-pg#6009 since 2024-11. #488 measured the result here: 363
Backups, 316 VolumeSnapshots, 317 ZFS snapshots, 29.3 GiB. ADR-0057 owns the
decision, including why this is hand-rolled rather than cnpg-prune.

MEMBERSHIP IS THE ANNOTATION, not "everything in the namespace": on the day this
shipped, `pg-cluster` still had 363 recovery points and no `pg` cluster existed yet.
A namespace-wide rule would have pruned the pre-migration cluster on its first run.
To enrol a Cluster, add `home-ops/reaper: "30"` to it in git — nothing else.

It talks to the API with the ServiceAccount token and stdlib urllib; there is no
kubectl in the image and no jq. RBAC is in rbac.yaml and scoped to one namespace.
"""

import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
API = "https://kubernetes.default.svc"
NAMESPACE = os.environ.get("NAMESPACE", "database")
KEEP_COMPLETED = int(os.environ.get("KEEP_COMPLETED", "30"))
STALE_HOURS = float(os.environ.get("STALE_HOURS", "24"))
ANNOTATION_KEY = os.environ.get("ANNOTATION_KEY", "home-ops/reaper")
AUDIT_CONFIGMAP = os.environ.get("AUDIT_CONFIGMAP", "cnpg-reaper-last-run")

# The API server's refusals of a request it has NOT executed, and how many times to
# resend. 429 is the one this Job met on 2026-12-13 at 16:17Z: with
# `ResilientWatchCacheInitialization` (KEP-4568) the Cacher answers a LIST or WATCH
# that sets a selector with 429 while that resource's watch cache is not initialized,
# instead of waiting for it — and CRDs are excluded from the startup wait that covers
# builtin resources. Both statuses are refusals *before* execution, which is what makes
# resending a DELETE (this program's one dangerous verb) safe. The 429 carries a
# Retry-After — KEP-4568 sends min(30, max(1, exp(0.06 * downtime))) — so the wait is
# the server's, not a guess; 503 carries none, and falls back to capped doubling.
RETRY_STATUSES = frozenset((429, 503))
RETRY_ATTEMPTS = 5
RETRY_MAX_SECONDS = 30

CNPG = f"/apis/postgresql.cnpg.io/v1/namespaces/{NAMESPACE}"
CLUSTERS = f"{CNPG}/clusters"
BACKUPS = f"{CNPG}/backups"
SNAPSHOTS = f"/apis/snapshot.storage.k8s.io/v1/namespaces/{NAMESPACE}/volumesnapshots"
CONFIGMAPS = f"/api/v1/namespaces/{NAMESPACE}/configmaps"


def log(message):
    print(message, flush=True)


def retry_delay(error, attempt):
    """The server's own Retry-After when it sent one, else capped exponential backoff."""
    try:
        return min(RETRY_MAX_SECONDS, max(1, int(error.headers.get("Retry-After"))))
    except (AttributeError, TypeError, ValueError):
        return min(RETRY_MAX_SECONDS, 2 ** (attempt - 1))


def http_message(error):
    """The Status.message inside a refusal's body — the part a bare `429` hides."""
    try:
        document = json.loads(error.read() or b"{}")
    except (AttributeError, OSError, ValueError):
        return error.reason
    return document.get("message") or error.reason


def send(method, path, body=None, content_type="application/json"):
    """One HTTP exchange. The retry loop's single-attempt seam (tests replace it)."""
    with open(os.path.join(SA_DIR, "token"), encoding="utf-8") as handle:
        token = handle.read().strip()
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(API + path, data=data, method=method)
    request.add_header("Authorization", "Bearer " + token)
    request.add_header("Accept", "application/json")
    if data is not None:
        request.add_header("Content-Type", content_type)
    context = ssl.create_default_context(cafile=os.path.join(SA_DIR, "ca.crt"))
    with urllib.request.urlopen(request, context=context, timeout=60) as response:
        payload = response.read()
    return json.loads(payload) if payload else {}


def pause(seconds):
    """The retry loop's sleep seam (tests replace it, so no test ever waits)."""
    time.sleep(seconds)


def call(method, path, body=None, content_type="application/json"):
    """`send`, resending the API server's pre-execution refusals (RETRY_STATUSES).

    Without this a healthy cluster reads as a failed run: the 429 is the server
    protecting its own watch cache, not this program misbehaving, and the Job's
    backoffLimit only covers it after a whole Pod has died — with no audit written.
    Every other status, 404 included, is raised on the first attempt because the
    callers make decisions on it.
    """
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            return send(method, path, body, content_type)
        except urllib.error.HTTPError as error:
            if error.code not in RETRY_STATUSES or attempt == RETRY_ATTEMPTS:
                raise
            delay = retry_delay(error, attempt)
            log(f"{method} {path}: {error.code} {http_message(error)}; retrying in {delay}s")
            pause(delay)


def get(path):
    return call("GET", path)


def delete(path):
    """True when the object is gone afterwards — 404 counts, an error does not."""
    try:
        call("DELETE", path)
        return True
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return True
        log(f"DELETE {path} failed: {error.code} {error.reason}")
        return False


def write_audit(document):
    """Upsert ConfigMap/cnpg-reaper-last-run: a merge patch, or a create on 404."""
    payload = {"data": {"last-run.json": json.dumps(document, indent=2, sort_keys=True)}}
    path = f"{CONFIGMAPS}/{AUDIT_CONFIGMAP}"
    try:
        call("PATCH", path, payload, content_type="application/merge-patch+json")
        return
    except urllib.error.HTTPError as error:
        if error.code != 404:
            log(f"PATCH {path} failed: {error.code} {error.reason}")
            return
    call(
        "POST",
        CONFIGMAPS,
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": AUDIT_CONFIGMAP, "namespace": NAMESPACE},
            "data": payload["data"],
        },
    )


def age_hours(timestamp, *, now_fn=None):
    then = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    current = datetime.now(timezone.utc) if now_fn is None else now_fn()
    return (current - then).total_seconds() / 3600.0


def keep_count(annotation, *, default_keep=None):
    """The Cluster's own keep count; an empty value means the Job's default.

    A value that is not a positive integer refuses the Cluster instead of silently
    falling back: a keep count is the one number a typo could turn into "delete
    everything", so the only two accepted inputs are "use the default" (empty) and
    a real number.
    """
    if not annotation:
        return KEEP_COMPLETED if default_keep is None else default_keep
    try:
        value = int(annotation)
    except (TypeError, ValueError):
        return None
    return max(1, value)


def prune(cluster, *, get_fn=None, delete_fn=None, keep_default=None, stale_hours=None, now_fn=None):
    read = get if get_fn is None else get_fn
    remove = delete if delete_fn is None else delete_fn
    stale = STALE_HOURS if stale_hours is None else stale_hours
    name = cluster["metadata"]["name"]
    annotation = cluster["metadata"].get("annotations", {}).get(ANNOTATION_KEY)
    keep = keep_count(annotation, default_keep=keep_default)
    report = {"cluster": name, "annotation": annotation, "kept": None, "skipped": None, "deleted": []}
    if keep is None:
        report["skipped"] = f"annotation {ANNOTATION_KEY}={annotation!r} is not a positive integer"
        return report

    backups = read(f"{BACKUPS}?labelSelector=" + urllib.parse.quote(f"cnpg.io/cluster={name}"))["items"]
    completed = sorted(
        (backup for backup in backups if backup.get("status", {}).get("phase") == "completed"),
        key=lambda backup: backup["metadata"]["creationTimestamp"],
        reverse=True,
    )
    report["backups"] = len(backups)
    report["completed"] = len(completed)
    if not completed:
        report["skipped"] = "no completed Backup — nothing is fresh enough to prune against"
        return report

    newest_age = age_hours(completed[0]["metadata"]["creationTimestamp"], now_fn=now_fn)
    report["newest_completed_age_hours"] = round(newest_age, 1)
    if newest_age > stale:
        report["skipped"] = (
            f"newest completed Backup is {newest_age:.1f}h old (> {stale:g}h); "
            "the backup chain is already unhealthy, so no older recovery point is deleted"
        )
        return report

    keep = min(keep, len(completed))
    report["kept"] = keep
    window = {backup["metadata"]["name"] for backup in completed[:keep]}
    floor = completed[keep - 1]["metadata"]["creationTimestamp"]
    # Everything at or below the floor that is not in the window: completed Backups
    # beyond the keep count, plus failed/incomplete ones older than the floor (they
    # carry no recovery point, which is #11605's unbounded-growth half).
    doomed = [
        backup
        for backup in backups
        if backup["metadata"]["name"] not in window
        and backup["metadata"]["creationTimestamp"] <= floor
    ]

    for backup in doomed:
        backup_name = backup["metadata"]["name"]
        snapshots = read(
            f"{SNAPSHOTS}?labelSelector=" + urllib.parse.quote(f"cnpg.io/backupName={backup_name}")
        )["items"]
        removed = []
        for snapshot in snapshots:
            snapshot_name = snapshot["metadata"]["name"]
            removed.append({"name": snapshot_name, "deleted": remove(f"{SNAPSHOTS}/{snapshot_name}")})
        report["deleted"].append(
            {
                "backup": backup_name,
                "created": backup["metadata"]["creationTimestamp"],
                "phase": backup.get("status", {}).get("phase"),
                "snapshots": removed,
                "deleted": remove(f"{BACKUPS}/{backup_name}"),
            }
        )
    return report


def main(*, get_fn=None, delete_fn=None, audit_fn=None, keep_default=None, stale_hours=None, now_fn=None, log_fn=None):
    read = get if get_fn is None else get_fn
    record_audit = write_audit if audit_fn is None else audit_fn
    emit_log = log if log_fn is None else log_fn
    keep = KEEP_COMPLETED if keep_default is None else keep_default
    stale = STALE_HOURS if stale_hours is None else stale_hours
    current = datetime.now(timezone.utc) if now_fn is None else now_fn()
    clusters = read(CLUSTERS)["items"]
    document = {
        "run": current.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "namespace": NAMESPACE,
        "annotation": ANNOTATION_KEY,
        "keep_completed_default": keep,
        "stale_hours": stale,
        "clusters": [
            {"name": cluster["metadata"]["name"], "managed": ANNOTATION_KEY in cluster["metadata"].get("annotations", {})}
            for cluster in clusters
        ],
        "reports": [
            prune(
                cluster,
                get_fn=read,
                delete_fn=delete_fn,
                keep_default=keep,
                stale_hours=stale,
                now_fn=now_fn,
            )
            for cluster in clusters
            if ANNOTATION_KEY in cluster["metadata"].get("annotations", {})
        ],
    }
    record_audit(document)

    failed = 0
    for report in document["reports"]:
        deleted = len(report["deleted"])
        failed += sum(1 for entry in report["deleted"] if not entry["deleted"])
        failed += sum(1 for entry in report["deleted"] for snapshot in entry["snapshots"] if not snapshot["deleted"])
        emit_log(f"{report['cluster']}: deleted={deleted} kept={report['kept']} {report['skipped'] or ''}".rstrip())
    if not document["reports"]:
        emit_log(f"no Cluster in {NAMESPACE} carries {ANNOTATION_KEY}; nothing to do")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
