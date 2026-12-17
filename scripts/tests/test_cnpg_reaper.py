"""Contract tests for the CNPG reaper program `infrastructure/database/cnpg-reaper/reaper.py` (ADR-0057).

The program ships as a `.py` source file, its generated ConfigMap block is mounted at
`/app/reaper.py`, and it runs from CronJob/`database/cnpg-reaper`. It is the only principal in the repo allowed to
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
  - a failed delete makes the run exit non-zero, which is what turns the Job red;
  - the API server's own 429/503 is resent, honouring its Retry-After, instead of killing the
    run — an uninitialized watch cache (KEP-4568) refuses a selector LIST while being healthy,
    and treating that as fatal cost a whole run on 2026-12-13.

The API is a fake: `get`/`delete` are module globals, so the suite replaces them and never
talks to a cluster (offline by design, like every other stage of validate:checks).

Usage: uv run scripts/tests/test_cnpg_reaper.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import io
import json
import pathlib
import sys
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harness import load_shipped_module  # noqa: E402

PROGRAM = "infrastructure/database/cnpg-reaper/reaper.py"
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


def refusal(holder, path: str, code: int = 429, retry_after: str | None = None) -> urllib.error.HTTPError:
    """An HTTPError that is closed later, because 3.15 warns about it at GC otherwise.

    `holder` is anything carrying a `refusals` list — FakeTransport and the test case alike —
    and `fp` is a real body so the suite covers `http_message` reading the Status JSON rather
    than only its fallback to the reason phrase.
    """
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    body = b'{"message": "too many requests: the watch cache is not ready"}'
    error = urllib.error.HTTPError(path, code, "Too Many Requests", headers, io.BytesIO(body))
    holder.refusals.append(error)
    return error


class FakeTransport:
    """`send`'s single-attempt seam, so `call`'s retry is the thing under test.

    FakeApi replaces `get`/`delete`, which sit ABOVE `call` — a refusal injected there would
    never reach the retry loop. This replaces the one HTTP exchange instead, which is what a
    test of the retry has to do; `refuse` names a substring of the paths that must be refused
    once each, in the order given.
    """

    def __init__(self, api: FakeApi, refuse: tuple[str, ...] = ()) -> None:
        self.api = api
        self.refuse = list(refuse)
        self.refusals: list[urllib.error.HTTPError] = []

    def __call__(self, method: str, path: str, body=None, content_type: str = "application/json") -> dict:
        for pattern in list(self.refuse):
            if pattern in path:
                self.refuse.remove(pattern)
                raise refusal(self, path)
        if method == "GET":
            return self.api.get(path)
        if method == "DELETE":
            return {}
        if "configmaps" in path:
            self.api.audits.append(json.loads(body["data"]["last-run.json"]))
            return {}
        raise AssertionError(f"unexpected {method} {path}")

    def close(self) -> None:
        for error in self.refusals:
            error.close()


class ReaperTest(unittest.TestCase):
    MODULE = load_shipped_module("reaper", PROGRAM)

    def run_main(self, api: FakeApi, *, keep: int = 30, stale: float = 24.0) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.MODULE.main(
                get_fn=api.get,
                delete_fn=api.delete,
                audit_fn=api.audit,
                keep_default=keep,
                stale_hours=stale,
            )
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
        code, _ = self.run_main(api, keep=2)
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
        code, _ = self.run_main(api, keep=3)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(api.deleted), sorted([f"/apis/postgresql.cnpg.io/v1/namespaces/database/backups/b{index}" for index in (4, 5)]))

    def test_a_keep_count_that_is_not_a_number_refuses_the_cluster(self):
        api = FakeApi(
            clusters=[cluster("pg", value="thirty")],
            backups=[backup(f"b{index}", hours_ago(index)) for index in range(1, 6)],
            snapshots=[],
        )
        code, output = self.run_main(api, keep=2)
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
        code, output = self.run_main(api, keep=1, stale=24)
        self.assertEqual(code, 0, "a refusal is not a failure — it is the interlock working")
        self.assertEqual(api.deleted, [])
        self.assertIn("already unhealthy", output)

    def test_no_completed_backup_means_nothing_to_prune_against(self):
        api = FakeApi(
            clusters=[cluster("pg")],
            backups=[backup(f"b{index}", hours_ago(index), phase="failed") for index in range(1, 4)],
            snapshots=[],
        )
        code, output = self.run_main(api, keep=1)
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
        self.run_main(api, keep=1)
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
        code, output = self.run_main(api, keep=1)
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
        self.run_main(kept_two)
        self.assertEqual(
            [path.rsplit("/", 1)[1] for path in kept_two.deleted],
            ["snap-old-failed", "old-failed"],
            "floor = 'second' (10h): the 2h failure is above it and survives",
        )

        kept_one = FakeApi(clusters=[cluster("pg", value="1")], backups=backups, snapshots=snapshots)
        self.run_main(kept_one)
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
        code, _ = self.run_main(api, keep=1)
        self.assertEqual(code, 1, "a delete that did not happen must turn the Job red")

    def test_the_audit_configmap_is_written_even_when_nothing_was_deleted(self):
        api = FakeApi(clusters=[cluster("pg", value="3")], backups=[backup("newest", hours_ago(1))], snapshots=[])
        self.run_main(api, keep=3)
        document = api.audits[0]
        self.assertEqual(document["namespace"], "database")
        self.assertEqual(document["annotation"], ANNOTATION)
        self.assertEqual(document["reports"][0]["kept"], 1, "fewer completed Backups than the keep count")
        self.assertEqual(document["reports"][0]["deleted"], [])


class TransientRefusalTest(unittest.TestCase):
    """The API server refusing a request it never executed (KEP-4568 / APF).

    A 429 here is not this program being throttled: it is the server declining to serve a
    selector LIST from a watch cache it has not initialized yet, which clears by itself and
    carries a Retry-After. On 2026-12-13 that refusal killed a Pod and the Job's
    backoffLimit had to supply the recovery (see the ConfigMap's header); the contract now
    is that `call` supplies it inside the run.
    """

    MODULE = ReaperTest.MODULE

    def setUp(self) -> None:
        original = (self.MODULE.send, self.MODULE.pause)
        self.pauses: list[float] = []
        self.refusals: list[urllib.error.HTTPError] = []
        self.MODULE.pause = self.pauses.append
        self.addCleanup(self.restore, original)

    def restore(self, original: tuple) -> None:
        self.MODULE.send, self.MODULE.pause = original
        for error in self.refusals:
            error.close()

    def test_a_429_is_resent_after_the_servers_own_retry_after(self):
        attempts: list[str] = []

        def send(method, path, body=None, content_type="application/json"):
            attempts.append(path)
            if len(attempts) == 1:
                raise refusal(self, path, retry_after="9")
            return {"items": []}

        self.MODULE.send = send
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(self.MODULE.call("GET", "/apis/x"), {"items": []})
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.pauses, [9], "the server's Retry-After, not a backoff guess")
        self.assertIn("watch cache is not ready", out.getvalue(), "the body's reason, not a bare 429")

    def test_a_refusal_that_does_not_clear_gives_up_after_a_bounded_number_of_tries(self):
        def send(method, path, body=None, content_type="application/json"):
            raise refusal(self, path, code=503)

        self.MODULE.send = send
        out = io.StringIO()
        with self.assertRaises(urllib.error.HTTPError), redirect_stdout(out):
            self.MODULE.call("GET", "/apis/x")
        self.assertEqual(
            self.pauses,
            [1, 2, 4, 8],
            "no Retry-After to honour, so capped doubling — and one pause fewer than attempts",
        )

    def test_a_client_error_is_not_resent(self):
        attempts: list[str] = []

        def send(method, path, body=None, content_type="application/json"):
            attempts.append(path)
            raise refusal(self, path, code=403)

        self.MODULE.send = send
        with self.assertRaises(urllib.error.HTTPError):
            self.MODULE.call("DELETE", "/apis/x")
        self.assertEqual(len(attempts), 1, "only the two pre-execution refusals are retried")
        self.assertEqual(self.pauses, [])

    def test_a_refused_list_no_longer_costs_the_run(self):
        api = FakeApi(
            clusters=[cluster("pg")],
            backups=[backup("newest", hours_ago(1)), backup("old", hours_ago(10))],
            snapshots=[],
        )
        transport = FakeTransport(api, refuse=("backups?labelSelector",))
        self.addCleanup(transport.close)
        self.MODULE.send = transport
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.MODULE.main(keep_default=1)
        self.assertEqual(code, 0, out.getvalue())
        self.assertTrue(self.pauses, "the LIST refusal was retried, not fatal")
        report = api.audits[0]["reports"][0]
        self.assertEqual([entry["backup"] for entry in report["deleted"]], ["old"])
        self.assertTrue(report["deleted"][0]["deleted"], "the run reached its deletes despite the refusal")


if __name__ == "__main__":
    unittest.main()
