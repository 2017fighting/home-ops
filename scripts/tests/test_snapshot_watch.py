"""Contract tests for the snapshot-tier watch extracted from its ConfigMap (ADR-0059).

`snapshot_watch.py` ships inside `infrastructure/monitoring/truenas-snapshot-watch/configmap.yaml`
and runs from CronJob/`monitoring/truenas-snapshot-watch`. The four shapes it exists to
make visible — a dataset with no task, a disabled task, a task that stopped producing,
and a dataset that never produced anything — cannot be reproduced on a healthy appliance
without breaking it, so they are asserted here instead:

  - the denominator is the live StorageClass list: a class without `snapshot.schedule`
    (today `truenas-nfs-scratch`) contributes no dataset, so it needs no exemption list;
  - a dataset whose task is missing is pushed as `task_present 0`, and pushes no
    `task_enabled` at all (a 0 there would mean "disabled", a different alert);
  - a dataset with no `auto-` snapshot pushes no `truenas_snapshot_newest_timestamp` —
    a hand-taken `@migrate` or a `csi-clone-` leftover is not evidence that the schedule
    is running;
  - a schedule the reader cannot turn into a period refuses the whole run rather than
    guessing, because a wrong interval is a wrong alert threshold and says nothing;
  - the push is all-or-nothing: a run that fails on any fact pushes no line at all, so
    the rules never see a half-measured estate.

The appliance and the API server are fakes: `kube_get`/`appliance_get`/`push` are module
globals, so the suite replaces them and never talks to anything (offline by design, like
every other stage of validate:checks).

Usage: uv run scripts/tests/test_snapshot_watch.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import io
import pathlib
import re
import sys
import unittest
import urllib.parse
from contextlib import redirect_stdout

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import embeddedpy  # noqa: E402

CONFIGMAP = "infrastructure/monitoring/truenas-snapshot-watch/configmap.yaml"
KEY = "snapshot_watch.py"

NFS_30D = "nova/home-ops/nfs/snap30d"
ISCSI_7D = "nova/home-ops/iscsi/snap7d"

SAMPLE = re.compile(r'^([a-z_]+)\{dataset="([^"]*)",tier="([^"]*)",protocol="([^"]*)"\} (\d+) (\d+)$')


def storage_class(
    name: str,
    dataset_path: str = "home-ops/nfs/snap30d",
    protocol: str = "nfs",
    schedule: str | None = "20 3 * * *",
    retention: str = "30",
    unit: str = "DAY",
    pool: str = "nova",
) -> dict:
    parameters = {"pool": pool, "protocol": protocol, "datasetPath": dataset_path}
    if schedule is not None:
        parameters["snapshot.schedule"] = schedule
        parameters["snapshot.retention"] = retention
        parameters["snapshot.retentionUnit"] = unit
    return {"metadata": {"name": name}, "parameters": parameters}


def dataset(name: str, created_ms: int = 1796378660000) -> dict:
    return {"name": name, "creation": {"parsed": {"$date": created_ms}}}


def snapshot(dataset_name: str, name: str, created_ms: int) -> dict:
    return {
        "dataset": dataset_name,
        "snapshot_name": name,
        "properties": {"creation": {"parsed": {"$date": created_ms}, "rawvalue": str(created_ms // 1000)}},
    }


class FakeApi:
    """The two API reads and the one push the program makes — all recorded."""

    def __init__(self, classes, children=None, tasks=None, snapshots=None, push_status=204):
        self.classes = classes
        self.children = children or {}
        self.tasks = tasks if tasks is not None else []
        self.snapshots = snapshots or {}
        self.push_status = push_status
        self.pushed: list[str] = []

    def kube_get(self, path: str) -> dict:
        if path != self.module_classes_path:
            raise AssertionError(f"unexpected GET {path}")
        return {"items": self.classes}

    def appliance_get(self, path: str):
        parsed = urllib.parse.urlparse(path)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/v2.0/pool/dataset":
            wanted = query["id"][0]
            if wanted not in self.children:
                return []
            return [{"name": wanted, "children": self.children[wanted]}]
        if parsed.path == "/api/v2.0/pool/snapshottask":
            return self.tasks
        if parsed.path == "/api/v2.0/pool/snapshot":
            return self.snapshots.get(query["dataset"][0], [])
        raise AssertionError(f"unexpected GET {path}")

    def push(self, lines) -> int:
        self.pushed.extend(lines)
        return self.push_status

    module_classes_path = "/apis/storage.k8s.io/v1/storageclasses"


class WatchTest(unittest.TestCase):
    def load(self, api: FakeApi):
        """The extracted program with its three I/O seams bound to `api`."""
        module = embeddedpy.module("snapshot_watch", CONFIGMAP, KEY)
        module.kube_get = api.kube_get
        module.appliance_get = api.appliance_get
        module.push = api.push
        return module

    def run_main(self, module) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = module.main()
        return code, out.getvalue()

    @staticmethod
    def samples(lines) -> dict[tuple[str, str], int]:
        parsed = {}
        for line in lines:
            match = SAMPLE.match(line)
            assert match, f"not a Prometheus exposition line: {line!r}"
            parsed[(match.group(1), match.group(2))] = int(match.group(5))
        return parsed

    # ---- the schedule reader ---------------------------------------------------------

    def test_the_three_shapes_the_classes_actually_use_are_understood(self):
        module = self.load(FakeApi([]))
        self.assertEqual(module.cron_interval("20 3 * * *"), 86400)
        self.assertEqual(module.cron_interval("0 * * * *"), 3600)
        self.assertEqual(module.cron_interval("* * * * *"), 60)

    def test_a_schedule_the_reader_cannot_model_refuses_the_run(self):
        module = self.load(FakeApi([]))
        for unmodelled in ("*/15 * * * *", "0 3 * * 1", "0 3 1 * *", "0 3 * * * *", "0 0 3 * *"):
            with self.subTest(schedule=unmodelled), self.assertRaises(module.WatchError):
                module.cron_interval(unmodelled)

    def test_retention_is_published_in_seconds(self):
        module = self.load(FakeApi([]))
        self.assertEqual(module.retention_seconds({"snapshot.retention": "90", "snapshot.retentionUnit": "DAY"}),
                         90 * 86400)
        with self.assertRaises(module.WatchError):
            module.retention_seconds({"snapshot.retention": "90", "snapshot.retentionUnit": "FORTNIGHT"})
        with self.assertRaises(module.WatchError):
            module.retention_seconds({"snapshot.retention": "ninety", "snapshot.retentionUnit": "DAY"})

    # ---- the denominator -------------------------------------------------------------

    def test_only_classes_carrying_a_schedule_are_tiers(self):
        api = FakeApi(
            classes=[
                storage_class("truenas-nfs-snap30d"),
                storage_class("truenas-nfs-scratch", "home-ops/nfs/scratch", schedule=None),
                storage_class("truenas-nfs-retain", "k8s", schedule=None),
                storage_class("truenas-iscsi-snap7d", "home-ops/iscsi/snap7d", "iscsi", "40 3 * * *", "7"),
            ]
        )
        tiers = self.load(api).tiers()
        self.assertEqual([tier["name"] for tier in tiers], ["truenas-iscsi-snap7d", "truenas-nfs-snap30d"])
        self.assertEqual(tiers[0]["tier"], "snap7d", "the tier is the last segment of datasetPath")
        self.assertEqual(tiers[0]["protocol"], "iscsi")
        self.assertEqual(tiers[0]["pool_path"], "nova/home-ops/iscsi/snap7d", "the pool comes from the class")

    def test_no_scheduled_class_at_all_is_a_failed_run(self):
        api = FakeApi(classes=[storage_class("truenas-nfs-scratch", schedule=None)])
        code, out = self.run_main(self.load(api))
        self.assertEqual(code, 1)
        self.assertIn("FAILED", out)
        self.assertEqual(api.pushed, [])

    def test_no_dataset_under_any_tier_is_a_failed_run(self):
        api = FakeApi(classes=[storage_class("truenas-nfs-snap30d")], children={NFS_30D: []})
        code, _ = self.run_main(self.load(api))
        self.assertEqual(code, 1, "an empty denominator would report a healthy estate forever")

    # ---- the four shapes -------------------------------------------------------------

    def test_a_dataset_without_a_task_is_absent_and_pushes_no_enabled_series(self):
        volume = f"{NFS_30D}/pvc-0001"
        api = FakeApi(
            classes=[storage_class("truenas-nfs-snap30d")],
            children={NFS_30D: [dataset(volume)]},
            tasks=[],
            snapshots={volume: [snapshot(volume, "auto-2026-12-06_03-20", 1796498400000)]},
        )
        self.assertEqual(self.run_main(self.load(api))[0], 0)
        pushed = self.samples(api.pushed)
        self.assertEqual(pushed[("truenas_snapshot_task_present", volume)], 0)
        self.assertNotIn(("truenas_snapshot_task_enabled", volume), pushed,
                         "a 0 here would mean 'disabled', which is the other alert")
        self.assertEqual(pushed[("truenas_snapshot_newest_timestamp", volume)], 1796498400,
                         "the age still matters: a task that vanished yesterday is not a fresh volume")

    def test_a_disabled_task_pushes_enabled_zero(self):
        volume = f"{NFS_30D}/pvc-0002"
        api = FakeApi(
            classes=[storage_class("truenas-nfs-snap30d")],
            children={NFS_30D: [dataset(volume)]},
            tasks=[{"dataset": volume, "enabled": False}],
            snapshots={volume: []},
        )
        self.run_main(self.load(api))
        pushed = self.samples(api.pushed)
        self.assertEqual(pushed[("truenas_snapshot_task_present", volume)], 1)
        self.assertEqual(pushed[("truenas_snapshot_task_enabled", volume)], 0)

    def test_a_never_snapshotted_dataset_pushes_no_newest_timestamp(self):
        volume = f"{NFS_30D}/pvc-0003"
        api = FakeApi(
            classes=[storage_class("truenas-nfs-snap30d")],
            children={NFS_30D: [dataset(volume, created_ms=1796378660000)]},
            tasks=[{"dataset": volume, "enabled": True}],
            snapshots={volume: []},
        )
        self.run_main(self.load(api))
        pushed = self.samples(api.pushed)
        self.assertNotIn(("truenas_snapshot_newest_timestamp", volume), pushed)
        self.assertEqual(pushed[("truenas_snapshot_dataset_created_timestamp", volume)], 1796378660,
                         "the grace is measured from the volume's own creation")
        self.assertEqual(pushed[("truenas_snapshot_interval_seconds", volume)], 86400)
        self.assertEqual(pushed[("truenas_snapshot_retention_seconds", volume)], 30 * 86400)

    def test_only_auto_snapshots_count_as_evidence(self):
        volume = f"{NFS_30D}/pvc-0004"
        api = FakeApi(
            classes=[storage_class("truenas-nfs-snap30d")],
            children={NFS_30D: [dataset(volume)]},
            tasks=[{"dataset": volume, "enabled": True}],
            snapshots={
                volume: [
                    snapshot(volume, "csi-clone-pvc-0004-1796498400", 1796498400000),
                    snapshot(volume, "migrate", 1796498500000),
                    snapshot(volume, "auto-2026-12-05_03-20", 1796412000000),
                    snapshot(volume, "auto-2026-12-06_03-20", 1796498400000),
                ]
            },
        )
        self.run_main(self.load(api))
        pushed = self.samples(api.pushed)
        self.assertEqual(
            pushed[("truenas_snapshot_newest_timestamp", volume)],
            1796498400,
            "newest `auto-` snapshot wins; a hand-taken one and a clone leftover are not the schedule",
        )

    def test_labels_come_from_the_class_and_the_dataset(self):
        volume = f"{ISCSI_7D}/pvc-0005"
        api = FakeApi(
            classes=[storage_class("truenas-iscsi-snap7d", "home-ops/iscsi/snap7d", "iscsi", "40 3 * * *", "7")],
            children={ISCSI_7D: [dataset(volume)]},
            tasks=[{"dataset": volume, "enabled": True}],
            snapshots={volume: [snapshot(volume, "auto-2026-12-06_03-40", 1796499600000)]},
        )
        self.run_main(self.load(api))
        for line in api.pushed:
            self.assertIn('tier="snap7d"', line)
            self.assertIn('protocol="iscsi"', line)

    def test_epoch_seconds_reads_both_creation_shapes(self):
        module = self.load(FakeApi([]))
        self.assertEqual(module.epoch_seconds({"creation": {"parsed": {"$date": 1796498400000}}}), 1796498400)
        self.assertEqual(module.epoch_seconds({"creation": {"rawvalue": "1796498400"}}), 1796498400)
        self.assertIsNone(module.epoch_seconds({}))
        self.assertIsNone(module.epoch_seconds({"creation": {"rawvalue": "-"}}))

    # ---- the push --------------------------------------------------------------------

    def test_a_successful_run_pushes_every_fact_and_returns_zero(self):
        volume = f"{NFS_30D}/pvc-0006"
        api = FakeApi(
            classes=[storage_class("truenas-nfs-snap30d")],
            children={NFS_30D: [dataset(volume)]},
            tasks=[{"dataset": volume, "enabled": True}],
            snapshots={volume: [snapshot(volume, "auto-2026-12-06_03-20", 1796498400000)]},
        )
        code, out = self.run_main(self.load(api))
        self.assertEqual(code, 0)
        self.assertEqual(len(api.pushed), 6, "present, enabled, newest, created, interval, retention")
        self.assertIn("1 volumes on 1 tiers", out)

    def test_an_unconvertible_schedule_pushes_nothing_at_all(self):
        volume = f"{NFS_30D}/pvc-0007"
        api = FakeApi(
            classes=[storage_class("truenas-nfs-snap30d", schedule="*/15 * * * *")],
            children={NFS_30D: [dataset(volume)]},
            tasks=[{"dataset": volume, "enabled": True}],
            snapshots={volume: []},
        )
        code, out = self.run_main(self.load(api))
        self.assertEqual(code, 1)
        self.assertEqual(api.pushed, [], "a half-measured estate must not reach the rules")
        self.assertIn("FAILED", out)

    def test_a_rejected_push_fails_the_run(self):
        volume = f"{NFS_30D}/pvc-0008"
        api = FakeApi(
            classes=[storage_class("truenas-nfs-snap30d")],
            children={NFS_30D: [dataset(volume)]},
            tasks=[{"dataset": volume, "enabled": True}],
            snapshots={volume: []},
            push_status=204,
        )
        module = self.load(api)

        def reject(lines):
            raise module.WatchError("push -> HTTP 500")

        module.push = reject
        code, _ = self.run_main(module)
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
