"""dataset-audit: TrueNAS datasets no PersistentVolume names, and VolumeSnapshotContents naming none (#487).

WHY THIS MEMBER IS NOT AN `auditharness.Member` ROW. The shared harness's fixture protocol models
`kubectl -o json` payloads written into one directory that a stub serves by resource name, and its
`SharedContract` asserts the family's three answers over those. This member has a SECOND read — the
appliance's REST API — which the audit reaches through an injected `appliance` port exactly as the
kubectl read has always been injected, and a stub directory has no way to express "a dataset
directory with a snapshot listing per child". So the row is skipped and the same contract is
asserted here by hand: 0 on a clean estate, 1 with the object named on stderr and stdout clean, 2 on
an unreadable read, and an empty read is never OK. Sharing the harness would mean extending its
protocol, which is its own change.

THE APPLIANCE PAYLOADS ARE CONSTRUCTED, NOT CAPTURED, and that is the one place this suite departs
from `scripts/tests/fixtures/README.md`'s rule. There is no captured library for `pool/dataset`,
`pool/snapshot` or `pool/snapshottask`, and the shapes below are not this author's model of the API:
each field was taken from the ConfigMap of the Snapshot watch (ADR-0059, retired by ADR-0073 —
`git log --all -- infrastructure/monitoring/truenas-snapshot-watch/configmap.yaml`), which read
those same three endpoints against TrueNAS-25.10.4 and recorded in its header which spellings it
verified and which answer 404 (`zfs/snapshot`, the `*/query` verbs). `used` keeps both spellings the
api answers (`parsed` and `rawvalue`) because ADR-0059's whole point about `properties.creation` is
that both exist and a reader that knows only one reports garbage.

WHAT THE CASES PIN, and the two are the issue's acceptance criteria rather than restatements of the
code. An orphan left by deleting a `snap*` PVC is reported WITH the ids of the tasks still running
against it — the difference between an actionable report and a `zfs destroy` prompt — while a dataset
whose task is gone says so. And ADR-0013's four hand-taken `VolumeSnapshotContent` objects can be
marked KEEP by name with a reason, which is what stops a deliberate record failing the audit forever;
the same suite asserts the map has no entry without a reason and no dead entry. A decision log that
outlives its reason is how the next reader deletes the wrong dataset — and that rule is only worth
having if the test that enforces it can fail. It can: the kept DATASETS are taken from `KEEP`
(grouped by prefix, so a real entry is expressible) while the kept CONTENTS come from
`RECORDED_CONTENTS`, an independent record of the objects (#630's first version built both from the
map's own keys, which made every entry live by construction).

Run: uv run scripts/tests/test_dataset_audit.py
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auditharness import AuditCase, Member, SharedContract, load_audit, sources_for  # noqa: E402
import outcome  # noqa: E402
import sources  # noqa: E402

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
dataset = load_audit("dataset_audit", os.path.join(SCRIPTS, "dataset-audit.py"))


# ---------------------------------------------------------------- the appliance, as data
def dataset_object(name: str, *, use: int = 1024, children: list | None = None, snapshots: list | None = None) -> dict:
    """One `pool/dataset?id=…` answer: the tier root, or a volume with its own children.

    `used` carries both spellings the API answers. `snapshots` is the inline listing
    `extra.snapshots=true` returns, which is where the audit now reads a dataset's newest snapshot
    from — a child object in the real payload, so a fixture that only ever filled the top-level
    root would not model the read at all.
    """
    return {
        "id": name,
        "name": name,
        "type": "FILESYSTEM",
        "used": {"parsed": use, "rawvalue": str(use), "value": f"{use}B"},
        "available": {"parsed": 20 * 2**40, "rawvalue": str(20 * 2**40)},
        "children": children or [],
        "snapshots": snapshots or [],
        "creation": {"parsed": {"$date": 1_763_000_000_000}, "rawvalue": "1763000000"},
    }


def snapshot(
    dataset_path: str, label: str, txg: int | None = None, *, epoch_ms: int | None = None, wire: str = "string"
) -> dict:
    """One row of a dataset's inline `snapshots[]`, in the shape the appliance answers.

    NO `properties` — measured 2026-12-14 (#724) on TrueNAS-25.10.4: `extra.snapshots=true` gives
    `createtxg` and not the property dict, which is why the audit orders by txg and keeps the epoch
    helper only as a fallback. `epoch_ms` adds that older spelling back (and `txg=None` omits the
    newer one) for the case that pins the fallback, and `wire` picks the txg's own spelling — the
    appliance answers a STRING, and a fixture that only ever wrote an int is how an int-only reader
    passed this suite while reporting the wrong snapshot against the real one.
    """
    row = {
        "id": f"{dataset_path}@{label}",
        "snapshot_name": label,
        "dataset": dataset_path,
        "type": "SNAPSHOT",
        "pool": dataset_path.partition("/")[0],
    }
    if txg is not None:
        row["createtxg"] = str(txg) if wire == "string" else txg
    if epoch_ms is not None:
        row["properties"] = {"creation": {"parsed": {"$date": epoch_ms}, "rawvalue": str(epoch_ms // 1000)}}
    return row


def task(task_id: int, target: str, *, enabled: bool = True) -> dict:
    return {"id": task_id, "dataset": target, "enabled": enabled, "naming_schema": "auto-%Y-%m-%d_%H-%M"}


def storage_class(pool: str, path: str | None) -> dict:
    parameters = {"protocol": "nfs", "pool": pool}
    if path is not None:
        parameters["datasetPath"] = path
    return {"metadata": {"name": f"class-{path or 'flat'}"}, "parameters": parameters}


def volume(handle: str) -> dict:
    return {"metadata": {"name": f"pv-{handle.rsplit('/', 1)[-1]}"}, "spec": {"csi": {"volumeHandle": handle}}}


def content(name: str, handle: str) -> dict:
    return {"metadata": {"name": name}, "spec": {"source": {"snapshotHandle": handle}, "deletionPolicy": "Retain"}}


# Tier paths used by every case, so a finding is about the object and not about the denominator.
TIERS = ("nova/home-ops/nfs/snap30d", "nova/k8s")

# The VolumeSnapshotContents the cluster is known to carry, recorded HERE rather than read off
# `KEEP`. That separation is the whole point of this tuple: a fixture built from the keys of the map
# it is judging makes every entry "live" by construction, so the dead-entry rule could never fire
# (the bug this list was added to fix). A name only becomes live by appearing here, which means the
# commit that enters an ADR-0013 content in `KEEP` has to record the object in this tuple as well.
#
# Empty today, and deliberately so: ADR-0013's four hand-taken contents have to be entered from
# their live names, and no one has read them off the cluster yet (#630's body records that debt).
# Listing a guessed name here would be exactly the invented entry the map's contract forbids.
RECORDED_CONTENTS: tuple[str, ...] = ()

# A third tier no other case populates: a `KEEP` entry under it is the shape `_dead_keep_entries`
# has to grow its prefix list for, and the one the hardcoded fixture could never express.
UNPOPULATED_TIER = "nova/home-ops/nfs/scratch"


def estate(**overrides) -> dict:
    """The default world: two tiers, one live volume each, one orphan with a task, one without.

    Built once and overridden per case, so every case says only what it is about. The two live
    volumes are the shape the cluster really has (`snap30d/pvc-…` and a `nova/k8s/pvc-…` handle);
    the orphan on `nova/k8s` is the older-tree debt and the one on `snap30d` is the `snap*` PVC
    deletion this issue exists for.
    """
    world = {
        "storageclasses": [storage_class("nova", "home-ops/nfs/snap30d"), storage_class("nova", "k8s")],
        "pv": [volume(f"{TIERS[0]}/pvc-aaaa"), volume(f"{TIERS[1]}/pvc-cccc"), volume("nova/media")],
        "datasets": {
            TIERS[0]: [
                dataset_object(f"{TIERS[0]}/pvc-aaaa"),
                dataset_object(f"{TIERS[0]}/pvc-orphan-with-task", use=432 * 2**30),
            ],
            TIERS[1]: [
                dataset_object(f"{TIERS[1]}/pvc-cccc"),
                dataset_object(f"{TIERS[1]}/pvc-orphan-bare"),
            ],
        },
        "snapshots": {
            f"{TIERS[0]}/pvc-orphan-with-task": [
                snapshot(f"{TIERS[0]}/pvc-orphan-with-task", "auto-2026-12-05_03-20", 4_900_000),
                snapshot(f"{TIERS[0]}/pvc-orphan-with-task", "migrate", 4_000_000),
            ]
        },
        "tasks": [task(41, f"{TIERS[0]}/pvc-orphan-with-task"), task(11, f"{TIERS[0]}/pvc-aaaa")],
        "volumesnapshotcontent": [],
    }
    world.update(overrides)
    return world


class Appliance:
    """The appliance's REST API, answering from one `estate()`.

    Only the appliance: `kubectl` is the shared recorder's (`auditharness.sources_for`), because
    the port is one record and a member's suite only supplies the world. The paths are the real
    ones — `extra.children=true&extra.snapshots=true` answers the tier root, its volume children
    and each child's own `snapshots[]` inline, which is the read #724 replaced a per-orphan call
    with, so a stub that offered the snapshot endpoint separately would let the audit drift back.
    """

    def __init__(self, world: dict, *, fail: tuple[str, ...] = ()):
        self.world = world
        self.fail = fail

    def read(self, path: str) -> object:
        if any(marker in path for marker in self.fail):
            raise outcome.CouldNotLook(f"GET {path} -> simulated failure")
        if path.startswith("/api/v2.0/pool/dataset?"):
            wanted = path.partition("id=")[2].partition("&")[0].replace("%2F", "/")
            root = self.world["datasets"].get(wanted)
            if root is None:
                return []
            children = [
                {**child, "snapshots": self.world["snapshots"].get(child["name"], [])} for child in root
            ]
            return [dataset_object(wanted, children=children)]
        if path == "/api/v2.0/pool/snapshottask":
            return self.world["tasks"]
        raise outcome.CouldNotLook(f"GET {path} -> 404")


def run(world: dict, *, fail: tuple[str, ...] = (), fail_kubectl: tuple[str, ...] = ()) -> tuple[int, str, str]:
    """One audit run over an injected `estate()`, with stdout/stderr captured."""
    reads = sources_for(
        world,
        failed=set(fail_kubectl),
        appliance=Appliance(world, fail=fail).read,
    )
    with in_process() as (out, err):
        rc = outcome.run_cli(dataset.PROGRAM, lambda: dataset.main(reads=reads))
    return rc, out.getvalue(), err.getvalue()


@contextlib.contextmanager
def in_process():
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        yield out, err


# ---------------------------------------------------------------- the contract
def world(**overrides) -> dict:
    """An `estate()` plus the appliance verb that answers from it — ONE world for both reads.

    The harness's case world is the fixture vocabulary a member asks: `resource -> objects` for
    its kubectl read, and here one extra key holding the appliance, because this member's second
    read is a REST API rather than a resource. A member's suite supplies it because it is that
    member's fixture protocol — the harness only has to hand it back.
    """
    estate_world = estate(**overrides)
    return {**estate_world, "appliance": Appliance(estate_world).read}


MEMBER = Member(
    program="dataset-audit",
    script=os.path.join(SCRIPTS, "dataset-audit.py"),
    primary="pv",
    clean=world(
        datasets={
            TIERS[0]: [dataset_object(f"{TIERS[0]}/pvc-aaaa")],
            TIERS[1]: [dataset_object(f"{TIERS[1]}/pvc-cccc")],
        },
        pv=[volume(f"{TIERS[0]}/pvc-aaaa"), volume(f"{TIERS[1]}/pvc-cccc")],
    ),
    finding=world(),
    finding_name="pvc-orphan-with-task",
    empty_read=world(storageclasses=[], pv=[], volumesnapshotcontent=[], datasets={}),
    empty_exit=2,
    empty_expects="no path to audit",
    # The real CLI's first read is an HTTP appliance. A PATH stub cannot stand in for that (it
    # would be a server, not a binary), so the subprocess smoke case is skipped and the contract
    # is still asserted at the in-process seam, which is where every other case is asserted too.
    smoke=False,
)


class Contract(SharedContract, AuditCase):
    """The family contract (inherited) plus the two could-not-look answers only this member has.

    Its clean / finding / never-clean-on-an-empty-read cases are `SharedContract`'s now; what is
    left here is the SECOND source: the cluster can answer while the appliance does not.
    """

    member = MEMBER

    def test_an_unreadable_appliance_is_exit_2_not_a_finding(self):
        rc, out, err = run(estate(), fail=("snapshottask",))

        self.assertEqual(rc, 2, err)
        self.assertEqual(out, "", "could-not-look must never print OK")
        self.assertTrue(err.startswith("dataset-audit: "), err)

    def test_an_unreadable_cluster_is_exit_2_not_a_finding(self):
        rc, out, err = run(estate(), fail_kubectl=("pv",))

        self.assertEqual(rc, 2, err)
        self.assertEqual(out, "", "could-not-look must never print OK")


# ---------------------------------------------------------------- the acceptance criteria
class RetentionDebt(unittest.TestCase):
    def test_an_orphan_names_the_task_still_snapshotting_it(self):
        """The issue's second criterion: an actionable report, not a `zfs destroy` prompt.

        `DeleteVolume` is what deletes a task, and `Retain` means it never runs — so the dataset a
        deleted PVC leaves behind keeps being snapshotted forever unless someone deletes the task
        FIRST. The finding has to carry that id, because the runbook's order starts there.
        """
        _, _, err = run(estate())

        self.assertIn("pvc-orphan-with-task", err)
        self.assertIn("task=41 (enabled)", err)
        self.assertIn("delete this task FIRST", err)

    def test_a_disabled_task_is_reported_as_disabled(self):
        world = estate(tasks=[task(41, f"{TIERS[0]}/pvc-orphan-with-task", enabled=False)])

        _, _, err = run(world)

        self.assertIn("task=41 (DISABLED)", err)

    def test_every_task_on_a_dataset_is_reported_not_only_the_last(self):
        """Regression: `task_index` used `index[dataset] = task`, so a second task vanished.

        Verified before the fix: tasks 41 (enabled) and 77 (disabled) on one dataset yielded only
        77. That is the worst answer this field can give, because its whole job is "delete this
        task FIRST" — a reader who deletes the one id they were shown leaves the other
        snapshotting a dataset nobody is watching, and this audit never mentions it again.
        """
        world = estate(
            tasks=[
                task(41, f"{TIERS[0]}/pvc-orphan-with-task"),
                task(77, f"{TIERS[0]}/pvc-orphan-with-task", enabled=False),
            ]
        )

        _, _, err = run(world)

        self.assertIn("task=41 (enabled)", err)
        self.assertIn("task=77 (DISABLED)", err)

    def test_an_orphan_with_no_task_says_so_rather_than_nothing(self):
        """The other half: "no task" is the 23-orphan shape, and silence would read as "fine"."""
        _, _, err = run(estate())

        self.assertIn("task=none", err)

    def test_the_finding_carries_the_size_and_the_newest_snapshot(self):
        """432 GiB (`used`) is the headline number in the issue; a reader sizes the debt by it.

        The newest snapshot is ANY name, not only `auto-…`: here `auto-` is newer, and the case
        below proves a hand-taken one is found when it is the only one — the difference from the
        retired Snapshot watch (ADR-0059), which counted only what a schedule produced.
        """
        _, _, err = run(estate())
        self.assertIn("used=432.0GiB", err)
        self.assertIn("newest=auto-2026-12-05_03-20", err)

        world = estate(
            snapshots={f"{TIERS[0]}/pvc-orphan-with-task": [
                snapshot(f"{TIERS[0]}/pvc-orphan-with-task", "migrate", 4_000_000)
            ]}
        )
        _, _, err = run(world)
        self.assertIn("newest=migrate", err)

    def test_the_newest_is_ordered_by_txg_not_by_name_or_list_position(self):
        """`aaa-migrate` is newer than `zzz-auto-…` when the appliance's own count says so.

        Two traps in one case. A name sort gets it wrong in the direction that matters (it would
        report the OLDER snapshot as what the dataset holds), and so does list position: the
        inline array is NOT ordered — the real 10-row answer came back `12-12, 12-08, 12-13, …`
        (measured 2026-12-14, #724). So the newest is listed FIRST here and the older one last,
        which is exactly the order a first-row fallback would answer for.
        """
        path = f"{TIERS[0]}/pvc-orphan-with-task"
        _, _, err = run(
            estate(
                snapshots={
                    path: [
                        snapshot(path, "aaa-migrate", 4_900_000),
                        snapshot(path, "zzz-auto-2026-12-05_03-20", 4_000_000),
                    ]
                }
            )
        )

        self.assertIn("newest=aaa-migrate", err)

    def test_createtxg_is_read_in_both_spellings(self):
        """The appliance answers `"createtxg": "9644920"`; an int reader ties every row at -1.

        Regression, and the reason this suite's fixture writes the STRING by default: the first
        version of #724's change used `isinstance(createtxg, int)` and passed every case here
        while naming `auto-2026-12-12` as the newest of a dataset whose newest was `12-14`.
        """
        path = f"{TIERS[0]}/pvc-orphan-with-task"
        for wire in ("string", "int"):
            _, _, err = run(
                estate(
                    snapshots={
                        path: [
                            snapshot(path, "zzz-auto-2026-12-05_03-20", 4_000_000, wire=wire),
                            snapshot(path, "aaa-migrate", 4_900_000, wire=wire),
                        ]
                    }
                )
            )
            self.assertIn("newest=aaa-migrate", err, f"createtxg as {wire} lost the ordering")

    def test_a_payload_with_no_txg_falls_back_to_creation_time(self):
        """The `pool/snapshot` shape, kept working because the fallback is not decoration.

        A reader that knew only `createtxg` would answer `newest=none` for every dataset the day the
        appliance stops answering it inline — a quieter failure than a raise, and the worse one.
        """
        path = f"{TIERS[0]}/pvc-orphan-with-task"
        _, _, err = run(
            estate(
                snapshots={
                    path: [
                        snapshot(path, "migrate", epoch_ms=1_764_000_000_000),
                        snapshot(path, "auto-2026-12-05_03-20", epoch_ms=1_764_900_000_000),
                    ]
                }
            )
        )

        self.assertIn("newest=auto-2026-12-05_03-20", err)

    def test_a_released_volume_still_names_its_dataset(self):
        """A `Released` PV is pv-audit's finding, not this one's.

        It still carries the `volumeHandle` of its dataset, so calling that dataset an orphan here
        would report the same object twice under two names and send the reader to destroy a
        dataset that has a PV explaining it.
        """
        released = volume(f"{TIERS[0]}/pvc-aaaa")
        released["status"] = {"phase": "Released"}

        rc, out, _ = run(
            estate(
                pv=[released, volume("nova/media")],
                datasets={TIERS[0]: [dataset_object(f"{TIERS[0]}/pvc-aaaa")], TIERS[1]: []},
            )
        )

        self.assertEqual(rc, 0, out)
        self.assertIn("1 named by a PersistentVolume", out)

    def test_a_static_nfs_volume_names_its_dataset_through_the_export_path(self):
        """The hardlink substrate's spelling: `/mnt/<dataset>` on a static `nfs:` volume.

        `lifecycle.py`-era volumes carry a CSI handle and substrate volumes do not, so a reader
        that only walked `spec.csi.volumeHandle` would report every shared media mount as an
        orphan — the noise that trains a reader to ignore the audit.
        """
        world = estate(
            pv=[
                {"metadata": {"name": "media-hardlink-substrate-plex"}, "spec": {"nfs": {"path": "/mnt/nova/data/media"}}}
            ],
            datasets={TIERS[0]: [dataset_object("nova/data/media")], TIERS[1]: []},
        )

        rc, out, _ = run(world)

        self.assertEqual(rc, 0, out)
        self.assertIn("1 named by a PersistentVolume", out)

    def test_a_tier_directory_is_not_a_volume(self):
        """`create_ancestors` builds the tier dir; no PV ever names it, and it is not debt.

        Reporting it would be one permanent false finding in front of every reader of this audit,
        which is the failure mode the whole KEEP mechanism exists to avoid needing.
        """
        rc, out, _ = run(
            estate(
                datasets={TIERS[0]: [], TIERS[1]: [dataset_object(f"{TIERS[1]}/pvc-cccc")]},
                pv=[volume(f"{TIERS[1]}/pvc-cccc")],
            )
        )

        self.assertEqual(rc, 0, out)
        self.assertNotIn("nova/home-ops/nfs/snap30d", out)


class DanglingContents(unittest.TestCase):
    def test_a_content_naming_a_missing_dataset_is_a_finding(self):
        world = estate(
            volumesnapshotcontent=[content("restore-vaultwarden", f"{TIERS[1]}/pvc-gone@auto-2026-12-05_03-20")]
        )

        rc, out, err = run(world)

        self.assertEqual(rc, 1, err)
        self.assertEqual(out, "")
        self.assertIn("restore-vaultwarden", err)
        self.assertIn("does not exist on the appliance", err)

    def test_a_content_naming_a_live_dataset_is_silent(self):
        world = estate(
            volumesnapshotcontent=[content("restore-vaultwarden", f"{TIERS[0]}/pvc-aaaa@auto-2026-12-05_03-20")],
            datasets={TIERS[0]: [dataset_object(f"{TIERS[0]}/pvc-aaaa")], TIERS[1]: []},
            pv=[volume(f"{TIERS[0]}/pvc-aaaa")],
        )

        rc, out, _ = run(world)

        self.assertEqual(rc, 0, out)

    def test_a_handle_outside_every_audited_path_is_counted_not_judged(self):
        """The flat era, and `nova/data`: 300+ handles no class declares.

        ADR-0057 records ~316 `VolumeSnapshotContent` objects whose handles point at
        `nova/pvc-<uuid>` zvols the flat `truenas-iscsi-retain` class created. None of those
        datasets is under a `datasetPath`, so this audit cannot tell a live zvol from a destroyed
        one — and guessing would produce the largest finding set in the repo on its first run.
        Counted on the line, named as not judged on stderr, and the count is what a reader needs
        in order to notice the excluded population at all.
        """
        world = estate(
            volumesnapshotcontent=[
                content("backup-flat-1", "nova/pvc-03fd36c6@auto-x"),
                content("backup-flat-2", "nova/pvc-75f6cf32@auto-y"),
                content("no-handle", ""),
            ],
            datasets={TIERS[0]: [dataset_object(f"{TIERS[0]}/pvc-aaaa")], TIERS[1]: []},
            pv=[volume(f"{TIERS[0]}/pvc-aaaa")],
        )

        rc, out, err = run(world)

        self.assertEqual(rc, 0, out)
        self.assertIn("3 outside these paths", out)
        self.assertIn("outside these paths, not judged: 3", err)
        self.assertNotIn("backup-flat-1", err)


class Keep(unittest.TestCase):
    """ADR-0013's four contents: a deliberate record must not fail the audit forever."""

    def test_a_kept_content_is_accepted_with_its_reason(self):
        world = estate(
            volumesnapshotcontent=[content("restore-adr0013", f"{TIERS[1]}/pvc-gone@auto-2026-12-05_03-20")],
            datasets={TIERS[0]: [dataset_object(f"{TIERS[0]}/pvc-aaaa")], TIERS[1]: []},
            pv=[volume(f"{TIERS[0]}/pvc-aaaa")],
        )
        kept = {"restore-adr0013": "ADR-0013 evidence of the July deletion"}
        original = dict(dataset.KEEP)
        dataset.KEEP.update(kept)
        try:
            rc, out, err = run(world)
        finally:
            dataset.KEEP.clear()
            dataset.KEEP.update(original)

        self.assertEqual(rc, 0, err)
        self.assertIn("1 kept by decision", out)
        self.assertIn("kept by decision: VolumeSnapshotContent restore-adr0013 — ADR-0013", err)

    def test_a_kept_dataset_is_accepted_with_its_reason(self):
        original = dict(dataset.KEEP)
        dataset.KEEP.update(
            {f"{TIERS[1]}/pvc-orphan-bare": "a human is still deciding; the PV is in pv-audit's KEEP"}
        )
        try:
            rc, out, err = run(estate())
        finally:
            dataset.KEEP.clear()
            dataset.KEEP.update(original)

        self.assertEqual(rc, 1, err)  # the other orphan still fails it
        self.assertIn("kept by decision: dataset nova/k8s/pvc-orphan-bare", err)
        self.assertIn("pvc-orphan-with-task", err)

    def test_the_ok_line_counts_a_kept_object(self):
        """A kept volume is a decision, not a finding — the clean line still has to show it."""
        original = dict(dataset.KEEP)
        dataset.KEEP.update(
            {
                f"{TIERS[1]}/pvc-orphan-bare": "a human is still deciding",
                f"{TIERS[0]}/pvc-orphan-with-task": "a human is still deciding",
            }
        )
        try:
            rc, out, err = run(estate())
        finally:
            dataset.KEEP.clear()
            dataset.KEEP.update(original)

        self.assertEqual(rc, 0, err)
        self.assertIn("0 orphaned, 2 kept by decision", out)

    def test_every_keep_entry_states_a_reason(self):
        """The map's own contract, same as pv-audit's: an entry without a reason is drift."""
        for name, reason in dataset.KEEP.items():
            self.assertTrue(reason.strip(), f"{name} is kept with no reason")

    def test_no_keep_entry_names_something_that_is_no_longer_an_orphan(self):
        """A dead entry lies about what is unexplained, and hides the next real one.

        Asserted against the current `KEEP` contents by asking the judge: every dataset path and
        every VolumeSnapshotContent name in the map must still be reported (and therefore still be
        an orphan). An entry for an object that no longer exists is removed in the commit that
        removes the object.

        THE FIXTURE IS TAKEN FROM THE OBJECTS, NOT FROM THE MAP IT JUDGES, and the two buckets are
        read from two different places for two different reasons (the bug #630 shipped with):

        - bucket 1 (dataset paths) comes from `KEEP`'s own dataset keys, grouped by tier prefix.
          A dataset that is kept IS a dataset that has to exist for the entry to mean anything, so
          building it from the key is the only fixture that can express a real entry at all. The
          hardcoded pair this replaced could never contain one, so every real entry failed.
        - bucket 2 (VolumeSnapshotContent names) comes from `RECORDED_CONTENTS`, a record of the
          objects that exist. Deriving these from the key is the opposite mistake: it fabricates
          the object, so a dead entry always reads as live and the rule is unenforced.

        The prefixes grow to cover every dataset prefix the map names, because a kept dataset has
        to exist for its entry to mean anything, so bucket 1 fabricates whatever the key names.
        The cost is stated rather than hidden: bucket 1 can never report a dead dataset, only
        bucket 2 can, because only contents have an independent record to check against. A dataset
        entry needs the same independent record as a content before its death is visible.
        """
        self.assertEqual(
            _dead_keep_entries(), [], "KEEP names a subject that is gone or a content nobody recorded"
        )

    def test_a_real_orphan_entry_under_a_new_prefix_is_accepted(self):
        """Regression: the guard failed the FIRST action #630's body prescribes for a human.

        The fixture used to hardcode its two tier paths, so a `KEEP` entry naming a real orphan was
        never in `live` and the suite went red. Issue #502 lists 24 orphans waiting to be judged, so
        that fired on the first entry anyone added — and `validate.sh` runs this stage, which blocks
        every later PR. This case is that entry, under a prefix no other case populates.
        """
        original = dict(dataset.KEEP)
        dataset.KEEP[f"{UNPOPULATED_TIER}/pvc-real-orphan"] = "a real recovery point"
        try:
            self.assertEqual(_dead_keep_entries(), [], "a kept orphan under a third tier is still an orphan")
        finally:
            dataset.KEEP.clear()
            dataset.KEEP.update(original)

    def test_a_keep_entry_naming_a_content_nobody_recorded_is_reported_dead(self):
        """Regression, the other direction: the guard passed every content entry unconditionally.

        `content(name, …)` was built from the `KEEP` key itself, so the object the entry named was
        fabricated by the fixture and always came back live. A `VolumeSnapshotContent` name becomes
        live only by being in `RECORDED_CONTENTS`, and this asserts the difference is visible.
        """
        original = dict(dataset.KEEP)
        dataset.KEEP["a-content-that-does-not-exist-anywhere"] = "a reason, on a ghost"
        try:
            self.assertEqual(_dead_keep_entries(), ["a-content-that-does-not-exist-anywhere"])
            self.assertEqual(
                _dead_keep_entries(recorded=("a-content-that-does-not-exist-anywhere",)),
                [],
                "the same entry is live once the object is recorded",
            )
        finally:
            dataset.KEEP.clear()
            dataset.KEEP.update(original)


# The judge over the current `KEEP`, shared by the dead-entry guard and the two regressions above,
# so the three cases cannot drift apart about what "live" means. `recorded` is injectable so a case
# can say "this object exists" without mutating the module-level record.
def _dead_keep_entries(recorded: tuple[str, ...] | None = None) -> list[str]:
    kept_datasets = [name for name in dataset.KEEP if "/" in name]
    by_prefix: dict[str, list[str]] = {}
    for name in kept_datasets:
        by_prefix.setdefault(name.rsplit("/", 1)[0], []).append(name)

    datasets = {
        TIERS[0]: [dataset_object(f"{TIERS[0]}/pvc-aaaa"), dataset_object(f"{TIERS[0]}/pvc-orphan-with-task")],
        TIERS[1]: [dataset_object(f"{TIERS[1]}/pvc-orphan-bare")],
    }
    for prefix, names in by_prefix.items():
        datasets.setdefault(prefix, []).extend(dataset_object(name) for name in names)

    world = estate(
        datasets=datasets,
        volumesnapshotcontent=[
            content(name, f"{TIERS[1]}/pvc-gone@auto-x")
            for name in (RECORDED_CONTENTS if recorded is None else recorded)
        ],
    )
    ports = Appliance(world)
    named = dataset.referenced_datasets(world["pv"])
    prefixes = TIERS + tuple(sorted(prefix for prefix in by_prefix if prefix not in TIERS))
    judged = dataset.judge(
        dataset.read_datasets(ports.read, prefixes),
        named,
        dataset.task_index(world["tasks"]),
        sources_for(world, failed=set()).kubectl("get", "volumesnapshotcontent")["items"],
        prefixes,
    )

    live = {record["name"] for record in judged.orphans + judged.kept}
    return [name for name in dataset.KEEP if name not in live]


class Derivation(unittest.TestCase):
    """The two derivations that decide what is even judged — both pure over captured shapes."""

    def test_class_paths_needs_both_pool_and_dataset_path(self):
        classes = [
            storage_class("nova", "home-ops/nfs/snap30d"),
            storage_class("nova", None),  # the flat retain class: no tree
            {"metadata": {"name": "half"}, "parameters": {"pool": "nova"}},
            {"metadata": {"name": "empty"}, "parameters": {"pool": "", "datasetPath": "k8s"}},
        ]

        self.assertEqual(dataset.class_paths(classes), ["nova/home-ops/nfs/snap30d"])

    def test_referenced_datasets_reads_both_spellings_and_ignores_a_bare_path(self):
        pvs = [
            volume("nova/home-ops/nfs/snap30d/pvc-aaaa"),
            {"metadata": {"name": "static"}, "spec": {"nfs": {"path": "/mnt/nova/data/media"}}},
            {"metadata": {"name": "relative"}, "spec": {"nfs": {"path": "nova/data/other"}}},
            {"metadata": {"name": "empty"}, "spec": {}},
        ]

        self.assertEqual(
            dataset.referenced_datasets(pvs),
            {"nova/home-ops/nfs/snap30d/pvc-aaaa", "nova/data/media"},
        )

    def test_a_blank_derivation_is_a_broken_script_not_a_dirty_cluster(self):
        """The pv-audit rule, and the reason it matters more here.

        With no handle derived, every dataset looks unreferenced — so the audit would report the
        whole estate as debt and exit 1. That is the right direction and the wrong diagnosis, and
        it is exactly the shape `refuse_blank_derivation` exists for.
        """
        judged = dataset.judge(
            [{"name": "nova/k8s/pvc-x", "used": 1, "newest": None}], set(), {}, [], ("nova/k8s",)
        )

        self.assertIsInstance(judged, outcome.Refusal)
        self.assertIn("this script is broken", judged.reason)

    def test_an_unset_key_is_a_could_not_look_that_teaches_the_read(self):
        """No sops call of the audit's own: the error names the runbook's command."""
        original = os.environ.pop("TRUENAS_API_KEY", None)
        try:
            with self.assertRaises(outcome.CouldNotLook) as caught:
                sources.appliance_get("/api/v2.0/pool/snapshottask")
        finally:
            if original is not None:
                os.environ["TRUENAS_API_KEY"] = original

        self.assertIn("TRUENAS_API_KEY is unset", str(caught.exception))
        self.assertIn("truenas-csi-secret.sops.yaml", str(caught.exception))


class _Response:
    """The bit of `http.client.HTTPResponse` `appliance_get` uses: a context manager that reads."""

    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        return False

    def read(self):
        return self._payload


class AnApplianceThatFailsToAnswer(unittest.TestCase):
    """A 5xx gets ONE retry, and a 4xx or a second 5xx is final — measured, not assumed.

    On 2026-12-14 the appliance answered `504` to this audit twice while it was destroying a 544 GiB
    NFS dataset (loadavg 13.4 on 4 cores), then answered the same request `200` in eleven seconds;
    the CSI driver's own `DeleteVolume` retry succeeded in that same window on its second attempt.
    A `504` therefore means "ask again", and the run it used to cost was every finding collected so
    far — the audit aborted on the first one. It does not mean "ask forever": the runbook's rule for
    a held lease applies, so the second answer is the last one.
    """

    def setUp(self):
        self.key = os.environ.get("TRUENAS_API_KEY")
        os.environ["TRUENAS_API_KEY"] = "test-key"
        self.pause = sources.RETRY_PAUSE_SECONDS
        sources.RETRY_PAUSE_SECONDS = 0

    def tearDown(self):
        sources.RETRY_PAUSE_SECONDS = self.pause
        if self.key is None:
            os.environ.pop("TRUENAS_API_KEY", None)
        else:
            os.environ["TRUENAS_API_KEY"] = self.key

    @staticmethod
    def opener(statuses: list[int | None], calls: list[str]):
        """Answer the nth call with `statuses[n]`, or 200 with a body when it is None."""

        def open_(request, timeout):
            calls.append(request.full_url)
            status = statuses[len(calls) - 1]
            if status is not None:
                raise urllib.error.HTTPError(request.full_url, status, "simulated", {}, io.BytesIO())
            return _Response(b'{"answered": true}')

        return open_

    def test_a_504_is_retried_once_and_the_run_survives(self):
        calls: list[str] = []

        answer = sources.appliance_get(
            "/api/v2.0/pool/dataset?id=nova%2Fk8s", opener=self.opener([504, None], calls)
        )

        self.assertEqual(answer, {"answered": True})
        self.assertEqual(len(calls), 2)

    def test_a_second_504_is_final_rather_than_a_loop(self):
        calls: list[str] = []

        with self.assertRaises(outcome.CouldNotLook) as caught:
            sources.appliance_get("/api/v2.0/pool/dataset?id=x", opener=self.opener([504, 504, None], calls))

        self.assertEqual(len(calls), 2, "a third attempt is the loop the runbook forbids")
        self.assertIn("HTTP 504", str(caught.exception))
        self.assertIn("after 2 attempt(s)", str(caught.exception))

    def test_a_4xx_is_final_on_the_first_answer(self):
        calls: list[str] = []

        with self.assertRaises(outcome.CouldNotLook) as caught:
            sources.appliance_get("/api/v2.0/pool/dataset?id=x", opener=self.opener([401, None], calls))

        self.assertEqual(len(calls), 1, "a rejected credential does not become accepted")
        self.assertIn("HTTP 401", str(caught.exception))


class ReadBudget(unittest.TestCase):
    """What the audit costs: one call per audited tree, and no snapshot endpoint at all.

    The cost model is a correctness property here, not an optimisation. `pool/snapshot` costs ~10 s
    PER CALL on TrueNAS-25.10.4 whatever it is filtered by (measured 2026-12-14, #724: 10.96 s for
    one dataset, 10.30 s for the same dataset with `limit=1` and a sort, 11.04 s for the whole pool
    with `limit=1`), and a 25-orphan run at one call per orphan was 4m19s — long enough that the
    loaded appliance's `504` landed mid-run and threw away every finding already collected. Asking
    for `extra.snapshots=true` on the tree read answers the same question in 1.4 s and leaves
    nothing to fail separately.
    """

    def test_every_tree_is_one_call_and_the_snapshot_endpoint_is_never_used(self):
        world = estate()
        ports = Appliance(world)
        asked: list[str] = []
        original = ports.read

        def recording(path: str):
            asked.append(path)
            return original(path)

        dataset.read_datasets(recording, TIERS)

        self.assertEqual(
            [path for path in asked if path.startswith("/api/v2.0/pool/snapshot?")],
            [],
            "the per-dataset snapshot read is what cost 10 s a call and 504'd the run",
        )
        trees = [path for path in asked if path.startswith("/api/v2.0/pool/dataset?")]
        self.assertEqual(len(trees), len(TIERS), trees)

    def test_the_tree_read_asks_for_the_snapshots_inline(self):
        """The flag is the whole change: without it the listing is a second, expensive call."""
        world = estate()
        ports = Appliance(world)
        asked: list[str] = []
        original = ports.read

        def recording(path: str):
            asked.append(path)
            return original(path)

        dataset.read_datasets(recording, TIERS)

        for path in asked:
            self.assertIn("extra.children=true", path)
            self.assertIn("extra.snapshots=true", path)

    def test_a_live_volume_still_carries_its_newest_snapshot(self):
        """Inline means unconditional: the read no longer asks only about orphans, and must not.

        A conditional listing was the old shape and it is what made the audit's cost follow the
        number of orphans. One call answers for every child, so a live volume's newest is simply
        never printed — `judge` decides that, not the read.
        """
        live = f"{TIERS[0]}/pvc-aaaa"
        world = estate(
            datasets={TIERS[0]: [dataset_object(live)], TIERS[1]: []},
            snapshots={live: [snapshot(live, "auto-2026-12-05_03-20", 7)]},
            pv=[volume(live)],
        )

        read = dataset.read_datasets(Appliance(world).read, (TIERS[0],))

        self.assertEqual(read, [{"name": live, "used": 1024, "newest": "auto-2026-12-05_03-20"}])


class Report(unittest.TestCase):
    def test_the_ok_line_states_what_was_judged_and_what_was_not(self):
        """A partial judgement must never read as a full pass (the `server-dry-run` rule)."""
        world = estate(
            volumesnapshotcontent=[content("flat", "nova/pvc-flat@auto-x")],
            datasets={TIERS[0]: [dataset_object(f"{TIERS[0]}/pvc-aaaa")], TIERS[1]: []},
            pv=[volume(f"{TIERS[0]}/pvc-aaaa")],
        )

        rc, out, _ = run(world)

        self.assertEqual(rc, 0)
        self.assertIn("1 VolumeSnapshotContents", out)
        self.assertIn("1 outside these paths", out)

    def test_the_summary_counts_both_buckets(self):
        world = estate(volumesnapshotcontent=[content("gone", f"{TIERS[1]}/pvc-gone@auto-x")])

        _, _, err = run(world)

        self.assertIn("2 dataset(s) no PersistentVolume names", err)
        self.assertIn("1 VolumeSnapshotContent(s) name a dataset", err)

    def test_a_size_the_api_answers_in_neither_spelling_is_unknown_not_zero(self):
        """"0 B" about a 432 GiB dataset is a lie a coerced default would tell."""
        broken = dataset_object(f"{TIERS[1]}/pvc-orphan-bare")
        broken["used"] = {"value": "?"}
        world = estate(datasets={TIERS[0]: [], TIERS[1]: [broken]})

        _, _, err = run(world)

        self.assertIn("used=unknown", err)


class AnApplianceThatRejectsTheKey(unittest.TestCase):
    """A 401 names the credential AND the read that most often produces it.

    `HTTP 401` is what the appliance says. On this cluster the usual cause is not the key but the
    command: the documented read is `yq '.stringData."api-key"'`, and `yq` without `-r` emits the
    value still quoted, so a perfectly good key arrives as `"2-fnV…"` and is refused (measured
    2026-12-14, #718: 69 bytes and a 401 against 67 bytes and a 200). A message that only said
    "rotate it" would send the reader to destroy a working credential to fix an argument, so the
    read is named first and the driver's own verification call second.
    """

    def test_a_401_names_the_credential_and_the_fix_for_the_read(self):
        message = sources.appliance_http_failure("/api/v2.0/pool/dataset?id=nova%2Fk8s", 401)

        self.assertIn("rejected", message)
        self.assertIn("TRUENAS_API_KEY", message)
        self.assertIn("yq -r", message, "the quoting trap is the first thing to check")
        self.assertIn("auth.login_with_api_key", message, "the driver's own call is the arbiter")
        self.assertIn("docs/storage-snapshots.md", message)
        self.assertIn(
            "/api/v2.0/pool/dataset?id=nova%2Fk8s", message, "the failing read is still named"
        )

    def test_any_other_status_keeps_the_plain_form(self):
        self.assertEqual(
            sources.appliance_http_failure("/api/v2.0/pool/snapshottask", 500),
            "GET /api/v2.0/pool/snapshottask -> HTTP 500",
        )

    def test_a_403_is_the_same_news_as_a_401(self):
        """A key whose user lost pool access is the same thing to act on."""
        message = sources.appliance_http_failure("/api/v2.0/pool/snapshottask", 403)

        self.assertIn("TRUENAS_API_KEY", message)


if __name__ == "__main__":
    unittest.main()
