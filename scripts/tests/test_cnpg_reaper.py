#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Contract tests for the CNPG reaper extracted from its ConfigMap (ADR-0057).

`reaper.py` ships inside `infrastructure/database/cnpg-reaper/configmap.yaml` and runs
from CronJob/`database/cnpg-reaper`. It is the only principal in the repo allowed to
destroy a recovery point, so the rules that make that safe are asserted here rather than
discovered on the cluster:

  - the newest N *completed* Backups survive — the newest one unconditionally;
  - nothing is deleted when the newest completed Backup is already stale (a broken
    backup chain must not lose its remaining evidence to the job that runs on a timer);
  - a keep count that is not a positive integer refuses the Cluster instead of guessing,
    while an empty annotation means "use the Job's default";
  - each Backup's VolumeSnapshots are deleted BEFORE the Backup, in that order, because a
    GC-only delete under a `Retain` content leaves the ZFS snapshot behind;
  - a Cluster without the annotation is never touched (the pre-migration cluster had 363
    recovery points on the day this shipped);
  - a failed delete makes the run exit non-zero, which is what turns the Job red.

The API is a fake: `get`/`delete` are module globals, so the suite replaces them and never
talks to a cluster (offline by design, like every other stage of validate:checks).

Usage: uv run --script scripts/tests/test_cnpg_reaper.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import io
import json
import pathlib
import sys
import unittest
import urllib.parse
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import embeddedpy  # noqa: E402

CONFIGMAP = "infrastructure/database/cnpg-reaper/configmap.yaml"
KEY = "reaper.py"
ANNOTATION = "home-ops/reaper"


def hours_ago(hours: float) -> str:
    """A `metadata.creationTimestamp` in the format every Kubernetes object carries."""
    moment = datetime.now(timezone.utc) - timedelta(hours=hours)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def backup(name: str, created: str, phase: str = "completed", owner: str = "pg") -> dict:
    return {
        "metadata": {"name": name, "creationTimestamp": created, "labels": {"cnpg.io/cluster": owner}},
        "status": {"phase": phase},
    }


def snapshot(name: str, backup_name: str) -> dict:
    return {"metadata": {"name": name, "labels": {"cnpg.io/backupName": backup_name}}}


def cluster(name: str, annotation: str | None = ANNOTATION, value: str = "") -> dict:
    metadata: dict = {"name": name}
    if annotation is not None:
        metadata["annotations"] = {annotation: value}
    return {"metadata": metadata}


class FakeApi:
    """The two endpoints the program reads, plus the deletes it makes — all recorded."""

    def __init__(self, clusters, backups, snapshots, failing=()):
        self.clusters = clusters
        self.backups = backups
        self.snapshots = snapshots
        self.failing = set(failing)
        self.deleted: list[str] = []
        self.audits: list[dict] = []

    def get(self, path: str) -> dict:
        if path.endswith("/clusters"):
            return {"items": self.clusters}
        wanted = self._selector(path)
        if "/backups" in path:
            return {"items": [b for b in self.backups if b["metadata"]["labels"]["cnpg.io/cluster"] == wanted]}
        if "/volumesnapshots" in path:
            return {"items": [s for s in self.snapshots if s["metadata"]["labels"]["cnpg.io/backupName"] == wanted]}
        raise AssertionError(f"unexpected GET {path}")

    def delete(self, path: str) -> bool:
        self.deleted.append(path)
        return path not in self.failing

    @staticmethod
    def _selector(path: str) -> str:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
        return query["labelSelector"][0].split("=", 1)[1]

    def audit(self, document: dict) -> None:
        self.audits.append(document)


class ReaperTest(unittest.TestCase):
    def load(self, api: FakeApi, *, keep: int = 30, stale: float = 24.0):
        """The extracted program with its three I/O seams bound to `api`."""
        module = embeddedpy.module("reaper", CONFIGMAP, KEY)
        module.get = api.get
        module.delete = api.delete
        module.write_audit = api.audit
        module.KEEP_COMPLETED = keep
        module.STALE_HOURS = stale
        return module

    def run_main(self, module) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = module.main()
        return code, out.getvalue()

    # ---- the keep window -------------------------------------------------------------

    def test_keeps_the_newest_n_completed_and_never_the_newest(self):
        api = FakeApi(
            clusters=[cluster("pg")],
            backups=[
                backup("newest", hours_ago(1)),
                backup("second", hours_ago(2)),
                backup("third", hours_ago(3)),
                backup("fourth", hours_ago(4)),
                backup("fifth", hours_ago(5)),
            ],
            snapshots=[],
        )
        module = self.load(api, keep=2)
        code, _ = self.run_main(module)
        self.assertEqual(code, 0)
        # keep=2 keeps the two NEWEST, so everything from the third on goes — the
        # assertion is written out rather than as a slice so a wrong off-by-one is visible.
        self.assertEqual(
            [path.rsplit("/", 1)[1] for path in api.deleted],
            ["third", "fourth", "fifth"],
        )

    def test_an_empty_annotation_uses_the_jobs_default(self):
        api = FakeApi(
            clusters=[cluster("pg", value="")],
            backups=[backup(f"b{index}", hours_ago(index)) for index in range(1, 6)],
            snapshots=[],
        )
        module = self.load(api, keep=3)
        code, _ = self.run_main(module)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(api.deleted), sorted([f"/apis/postgresql.cnpg.io/v1/namespaces/database/backups/b{index}" for index in (4, 5)]))

    def test_a_keep_count_that_is_not_a_number_refuses_the_cluster(self):
        api = FakeApi(
            clusters=[cluster("pg", value="thirty")],
            backups=[backup(f"b{index}", hours_ago(index)) for index in range(1, 6)],
            snapshots=[],
        )
        module = self.load(api, keep=2)
        code, output = self.run_main(module)
        self.assertEqual(code, 0)
        self.assertEqual(api.deleted, [])
        self.assertIn("is not a positive integer", output)
        self.assertIn("is not a positive integer", json.dumps(api.audits))

    # ---- the two interlocks ----------------------------------------------------------

    def test_a_stale_backup_chain_refuses_to_prune_anything(self):
        api = FakeApi(
            clusters=[cluster("pg")],
            backups=[backup(f"b{index}", hours_ago(index * 30)) for index in range(1, 6)],
            snapshots=[],
        )
        module = self.load(api, keep=1, stale=24)
        code, output = self.run_main(module)
        self.assertEqual(code, 0, "a refusal is not a failure — it is the interlock working")
        self.assertEqual(api.deleted, [])
        self.assertIn("already unhealthy", output)

    def test_no_completed_backup_means_nothing_to_prune_against(self):
        api = FakeApi(
            clusters=[cluster("pg")],
            backups=[backup(f"b{index}", hours_ago(index), phase="failed") for index in range(1, 4)],
            snapshots=[],
        )
        module = self.load(api, keep=1)
        code, output = self.run_main(module)
        self.assertEqual(code, 0)
        self.assertEqual(api.deleted, [])
        self.assertIn("no completed Backup", output)

    # ---- ordering and membership -----------------------------------------------------

    def test_the_snapshot_goes_before_the_backup_it_belongs_to(self):
        api = FakeApi(
            clusters=[cluster("pg")],
            backups=[backup("newest", hours_ago(1)), backup("old", hours_ago(10))],
            snapshots=[snapshot("snap-old", "old")],
        )
        module = self.load(api, keep=1)
        self.run_main(module)
        self.assertEqual(
            [path.rsplit("/", 1)[1] for path in api.deleted],
            ["snap-old", "old"],
            "a GC-only delete would leave the ZFS snapshot under a Retain content",
        )

    def test_an_unmanaged_cluster_is_invisible_to_the_pruner(self):
        api = FakeApi(
            clusters=[cluster("pg", annotation=None)],  # the pre-migration cluster's shape
            backups=[backup(f"b{index}", hours_ago(index)) for index in range(1, 6)],
            snapshots=[],
        )
        module = self.load(api, keep=1)
        code, output = self.run_main(module)
        self.assertEqual(code, 0)
        self.assertEqual(api.deleted, [])
        self.assertIn("nothing to do", output)
        self.assertEqual(api.audits[0]["clusters"], [{"name": "pg", "managed": False}])

    def test_a_failed_backup_above_the_floor_survives_and_one_below_it_does_not(self):
        """The floor is the oldest KEPT completed Backup: everything at or below it goes,
        including failures (they hold no recovery point — #11605's unbounded-growth half).
        A failure younger than the floor is evidence about a live chain, so it stays."""
        backups = [
            backup("newest", hours_ago(1)),
            backup("second", hours_ago(10)),
            backup("old-failed", hours_ago(40), phase="failed"),
            backup("recent-failed", hours_ago(2), phase="failed"),
        ]
        snapshots = [snapshot("snap-old-failed", "old-failed")]

        kept_two = FakeApi(clusters=[cluster("pg", value="2")], backups=backups, snapshots=snapshots)
        self.run_main(self.load(kept_two))
        self.assertEqual(
            [path.rsplit("/", 1)[1] for path in kept_two.deleted],
            ["snap-old-failed", "old-failed"],
            "floor = 'second' (10h): the 2h failure is above it and survives",
        )

        kept_one = FakeApi(clusters=[cluster("pg", value="1")], backups=backups, snapshots=snapshots)
        self.run_main(self.load(kept_one))
        self.assertIn("recent-failed", [path.rsplit("/", 1)[1] for path in kept_one.deleted],
                      "floor = 'newest' (1h), so even a 2h failure is superseded")

    # ---- exit status and audit -------------------------------------------------------

    def test_a_failed_delete_makes_the_run_fail(self):
        failing = "/apis/postgresql.cnpg.io/v1/namespaces/database/backups/old"
        api = FakeApi(
            clusters=[cluster("pg")],
            backups=[backup("newest", hours_ago(1)), backup("old", hours_ago(10))],
            snapshots=[],
            failing=[failing],
        )
        module = self.load(api, keep=1)
        code, _ = self.run_main(module)
        self.assertEqual(code, 1, "a delete that did not happen must turn the Job red")

    def test_the_audit_configmap_is_written_even_when_nothing_was_deleted(self):
        api = FakeApi(clusters=[cluster("pg", value="3")], backups=[backup("newest", hours_ago(1))], snapshots=[])
        module = self.load(api, keep=3)
        self.run_main(module)
        document = api.audits[0]
        self.assertEqual(document["namespace"], "database")
        self.assertEqual(document["annotation"], ANNOTATION)
        self.assertEqual(document["reports"][0]["kept"], 1, "fewer completed Backups than the keep count")
        self.assertEqual(document["reports"][0]["deleted"], [])


if __name__ == "__main__":
    unittest.main()
