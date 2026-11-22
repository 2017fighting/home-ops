#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Tests for the GPU mode (infrastructure/gpu-mode/, spec #285, tickets #286 and #288).

Five seams, all offline — the same posture as scripts/tests/test_pve_freeze_watchdog.py, whose
header states the family's rule: a live run proves the day it ran, while these pin the surface a
live run can never keep honest on its own.

SEAM 1 — THE VERDICT, AS PURE LOGIC. Decision 1 of #285 is one sentence ("a node is Ready ∧
allocatable[nvidia.com/gpu] > 0 ∧ not cordoned ∧ the latest CUDA canary succeeded") and every
word of it is load-bearing, because each extra conjunct is a recorded failure: `Ready` alone
misses the #175 freeze (the node object survives with a stale allocatable), `allocatable` alone
misses the P4 that fell off the bus while the device plugin kept reporting it healthy (fact 4 of
#285), and the canary alone cannot say whether anything can be *scheduled* on.

SEAM 2 — THE DEBOUNCE, AS ARITHMETIC. Decision 2 is the difference between a restart and an
outage: degrade after 2 consecutive samples without a GPU, fail back only after 10 continuous
minutes of one. Tested as samples-in/mode-out (including that the ledger is CANONICAL in both
steady states — that is what makes the writer idempotent), plus the re-seed path, because a
CronJob pod is ephemeral and losing the ledger must cost a window, never a flip.

SEAM 3 — THE WRITER'S PURE PARTS. What gets written to `<app>-gpu-mode` (verbatim form body, four
annotations, present-but-empty CPU form), when nothing is written (idempotence), when drift IS
written (a hand edit without a lock), when nothing may be written (the manual lock, an unreadable
plural ConfigMap), what the manual LOCK itself writes (the body as well as the label — a lock that
only relabelled an object would describe a form no pod is running), and which pods decision 8 may
select (only those bound to a NotReady node, and only on a ledger-backed declaration).

SEAM 4 — THE CLI CONTRACT, AGAINST A STUBBED KUBERNETES API. The public interface is the audit
family's three-code contract (0 healthy / 1 degraded / 2 could not look or write), the single OK
line on stdout, and the pushed gauges. The stub speaks the List shapes and the ConfigMap/pod
endpoints the writer uses, and RECORDS EVERY WRITE — "a blind run writes nothing" and "the writer
never touches the plural object" are contracts, not promises. It also pins the other transport,
because `mise run gpu-mode` must judge the cluster the way the pod does: locally the script reads
through `kubectl get --raw <api-path>`, i.e. the very same API path.

SEAM 5 — THE MANIFESTS BOUND THEIR OWN FAILURE. The canary turns "cannot prove" into ONE failed
Job, both CronJobs keep history small, this directory declares no ConfigMap in git (the ledger
and the mode objects are created at runtime — a manifest would give Flux a second writer), the
CronJob is the writer (`--once --write`), three alertnames exist on the route the repo already
has, and the GPU pin is nowhere in an app's inline `spec.values` while every app whose forms
declare one reads its form back through `spec.valuesFrom`. RbacSurface is the deliberate
tripwire: #286 asserted that no verb could move an app, #288 is the ticket that widens it, and
the expectations below name which capability bought which verb.

DELIBERATELY OUT OF SCOPE: whether `vectorAdd` really runs on this P4 (no offline test can pull an
image), whether helm-controller rolls the release when the ConfigMap changes (fact 3 of #285 —
a live-cluster acceptance step), and whether the pushed series reach VMSingle.

Usage: uv run --script scripts/tests/test_gpu_mode.py   (also in validate.sh)
"""

import copy
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

import yaml

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(TESTS_DIR))
COMPONENT = os.path.join(REPO, "infrastructure", "gpu-mode")
SCRIPT = os.path.join(COMPONENT, "gpu-mode.py")

NAMESPACE = "gpu-mode"
NODES_PATH = "/api/v1/nodes"
JOBS_PATH = f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs"
PODS_PATH = f"/api/v1/namespaces/{NAMESPACE}/pods"
STATE_PATH = f"/api/v1/namespaces/{NAMESPACE}/configmaps/gpu-mode-state"
GPU_MODE_CONFIGMAPS = f"/api/v1/namespaces/{NAMESPACE}/configmaps"
APPS = ("jellyfin", "immich")

# Wall-clock, NOT a pinned epoch. The judge reads time.time() in a child process and applies
# CANARY_MAX_AGE_SECONDS (300s) to the newest finished canary Job, so a fixture built around a
# constant only reads "fresh" for five minutes after that constant was chosen — the suite went
# red on 2026-11-18, ~6h after 1_795_000_000 was picked, with 12 CLI-contract failures whose
# only subject was a canary that had "aged out". Anchoring to the run's own clock keeps the
# relative offsets (NOW-41 is fresh, NOW-900 is stale) meaning what they say.
NOW = time.time()
SINCE = "2026-01-01T00:00:00Z"


def load_module():
    """The judge as a module, for the pure-logic seams.

    importlib rather than a package import: the script lives in its component directory (one
    source of truth, mounted into the pod by configMapGenerator), which is not a package and
    must not become one — Flux builds that directory.
    """
    spec = importlib.util.spec_from_file_location("gpu_mode", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git_forms(app):
    """The real `apps/<app>/gpu-modes.yaml` document — the forms the writer must copy from.

    Read from git, not copied into a fixture: the writer's contract is "the body that is in
    `apps/<app>/gpu-modes.yaml` lands verbatim in the mode ConfigMap", and a fixture would let
    the two drift while this file stayed green.
    """
    with open(os.path.join(REPO, "apps", app, "gpu-modes.yaml"), encoding="utf-8") as fh:
        return yaml.safe_load(fh)


# ── Recorded shapes ────────────────────────────────────────────────────────
#
# Node objects in the shape the apiserver serves (recorded from the live cluster, trimmed to the
# fields the verdict reads). home-cp-1 is the GPU node: label nvidia.com/gpu.present=true (GFD,
# set from the real device list), allocatable nvidia.com/gpu=4 (time-slicing ×4 on the one P4),
# no taints. cp-0/cp-2 carry NO nvidia.com/gpu key at all — which is what kubelet does when the
# resource disappears (`delete`, not 0), and the reason `int(raw)` in the script must treat a
# missing key as 0 rather than as an error.


def node(name, *, ready=True, cordoned=False, allocatable="4", taints=None):
    """One node object; `allocatable=None` omits the resource key entirely.

    A string, because that is what the API serves (`"4"`, a resource.Quantity) — parsing the
    wire shape in the fixture is deliberate, so the script's quantity handling is what runs.
    """
    allocatable_map = {"cpu": "12500m", "memory": "12000000Ki", "pods": "110"}
    if allocatable is not None:
        allocatable_map["nvidia.com/gpu"] = allocatable
    doc = {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": {"name": name, "labels": {}},
        "spec": {"taints": list(taints)} if taints else {},
        "status": {
            "conditions": [
                {"type": "NetworkUnavailable", "status": "False"},
                {"type": "MemoryPressure", "status": "False"},
                {"type": "DiskPressure", "status": "False"},
                {"type": "PIDPressure", "status": "False"},
                {"type": "Ready", "status": "True" if ready else "False"},
            ],
            "allocatable": allocatable_map,
        },
    }
    if allocatable is not None:
        doc["metadata"]["labels"]["nvidia.com/gpu.present"] = "true"
    if cordoned:
        doc["spec"]["unschedulable"] = True
    return doc


GPU_NODE = node("home-cp-1")
CPU_ONLY_NODES = [node("home-cp-0", allocatable=None), node("home-cp-2", allocatable=None)]


def rfc3339(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def job(name, created, *, succeeded=0, failed=0, active=0, reason=None):
    """A Job object in the shape the API serves, terminated or not.

    `succeeded`/`failed` carry the batch controller's terminal `Complete`/`Failed` condition,
    which is what a Job killed by `activeDeadlineSeconds` gets (reason DeadlineExceeded) — the
    canary's Pending branch, one Job at a time, exactly as decision 14 of #285 intends.
    """
    status = {}
    conditions = []
    if succeeded:
        status["succeeded"] = succeeded
        conditions.append({"type": "Complete", "status": "True"})
    if failed:
        status["failed"] = failed
        conditions.append({"type": "Failed", "status": "True", "reason": reason or "BackoffLimitExceeded"})
    if active:
        status["active"] = active
    if conditions:
        status["conditions"] = conditions
    return {"metadata": {"name": name, "creationTimestamp": rfc3339(created)}, "status": status}


def last_canary(jobs, pod_phases=None, now=NOW, max_age=300.0):
    """The canary seam as the judge calls it, with this file's clock and freshness bound."""
    return load_module().canary_result(jobs, pod_phases or {}, now=now, max_age_seconds=max_age)


# ── Mode-object fixtures, in the shape the apiserver serves ───────────────


def forms_object(app):
    """The plural ConfigMap exactly as `apps/<app>/gpu-modes.yaml` declares it."""
    return copy.deepcopy(git_forms(app))


def mode_object(app, *, verdict="gpu", reason="auto", since=SINCE, samples=2, body=None):
    """The singular runtime object. `body=None` takes the form git declares for `verdict`."""
    forms = git_forms(app)["data"]
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": f"{app}-gpu-mode",
            "namespace": app,
            "annotations": {"verdict": verdict, "reason": reason, "since": since, "samples": str(samples)},
            # The runtime object every other fixture describes carries the watch label, because a
            # real one written after #290's drill always does. Tests that need it MISSING say so
            # explicitly (see `test_an_object_without_the_watch_label_is_converged`).
            "labels": {"reconcile.fluxcd.io/watch": "Enabled"},
        },
        "data": {"values.yaml": forms[f"{verdict}.yaml"] if body is None else body},
    }


def state_object(**fields):
    """The ledger ConfigMap, as a previous run would have left it."""
    ledger = {"version": 1, "mode": None, "since": None, "samples": 0, "cleanup_since": None}
    ledger.update({"streak_usable": 0, "usable_since": 0.0, "streak_unusable": 0})
    ledger.update(fields)
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "gpu-mode-state", "namespace": NAMESPACE},
        "data": {"state.json": json.dumps(ledger, sort_keys=True) + "\n"},
    }


def configmap_path(namespace, name):
    return f"/api/v1/namespaces/{namespace}/configmaps/{name}"


def pod(namespace, name, node_name, phase="Running", terminating=False):
    doc = {
        "metadata": {"name": name, "namespace": namespace, "labels": {"app.kubernetes.io/name": namespace}},
        "spec": {"nodeName": node_name} if node_name else {},
        "status": {"phase": phase},
    }
    if terminating:
        doc["metadata"]["deletionTimestamp"] = rfc3339(NOW)
    return doc


# ── Seam 1: the verdict, as pure logic ─────────────────────────────────────


class NodeView(unittest.TestCase):
    """Reading one node object into the four facts the verdict turns on."""

    def setUp(self):
        self.mod = load_module()

    def test_the_gpu_node_is_ready_uncordoned_and_offers_four(self):
        view = self.mod.node_view(GPU_NODE)
        self.assertEqual((view.name, view.ready, view.cordoned, view.allocatable), ("home-cp-1", True, False, 4))
        self.assertTrue(view.offers_gpu)

    def test_not_ready_is_not_an_offering_node_even_with_allocatable_left_over(self):
        """The #175 shape: the guest froze, so kubelet stopped updating the node object. The
        object survives — Ready=False, allocatable still 4 — and treating that as "a GPU is
        available" is precisely the bug decision 1 calls out."""
        view = self.mod.node_view(node("home-cp-1", ready=False))
        self.assertFalse(view.ready)
        self.assertEqual(view.allocatable, 4)
        self.assertFalse(view.offers_gpu)

    def test_a_cordoned_node_offers_nothing(self):
        view = self.mod.node_view(node("home-cp-1", cordoned=True))
        self.assertTrue(view.cordoned)
        self.assertFalse(view.offers_gpu)

    def test_a_blocking_taint_is_not_an_offering_node(self):
        """#295, the drilled shape: after a VM restart cp-1 came back with
        `node.kubernetes.io/disk-pressure:NoSchedule` for six minutes. Ready, uncordoned,
        allocatable 4 — and the scheduler refused every GPU pod with "1 node(s) had untolerated
        taint(s)". The cordon bit is only how a human says "not here"; kubelet says it too."""
        tainted = node(
            "home-cp-1", taints=[{"key": "node.kubernetes.io/disk-pressure", "effect": "NoSchedule"}]
        )
        view = self.mod.node_view(tainted)
        self.assertEqual(view.taints, ("node.kubernetes.io/disk-pressure:NoSchedule",))
        self.assertEqual((view.ready, view.cordoned, view.allocatable), (True, False, 4))
        self.assertFalse(view.offers_gpu, "a taint the app pods cannot tolerate is a refusal")

    def test_no_execute_blocks_as_well(self):
        """A `NoExecute` taint evicts running pods; it cannot mean "available" either."""
        view = self.mod.node_view(
            node("home-cp-1", taints=[{"key": "node.kubernetes.io/memory-pressure", "effect": "NoExecute"}])
        )
        self.assertFalse(view.offers_gpu)

    def test_prefer_no_schedule_is_a_hint_not_a_refusal(self):
        """The scheduler still places a pod on a `PreferNoSchedule` node, so reporting it as
        unusable would take the only GPU node out of service on a cosmetic taint."""
        view = self.mod.node_view(
            node("home-cp-1", taints=[{"key": "example.com/soft", "effect": "PreferNoSchedule"}])
        )
        self.assertEqual(view.taints, ())
        self.assertTrue(view.offers_gpu)

    def test_allocatable_zero_is_not_an_offering_node(self):
        """The device plugin deregistered / reported unhealthy: kubelet keeps `capacity` for the
        5-minute grace window and zeroes `allocatable` immediately (fact 4 of #285)."""
        view = self.mod.node_view(node("home-cp-1", allocatable="0"))
        self.assertEqual(view.allocatable, 0)
        self.assertFalse(view.offers_gpu)

    def test_a_missing_allocatable_key_reads_as_zero_not_as_an_error(self):
        """When the device is gone for good kubelet DELETES the resource from allocatable
        (nv, not 0). Both are equally unschedulable, and the read must not crash on the shape
        that `docs/gpu.md` records as the ordinary fallen-off-the-bus outcome."""
        view = self.mod.node_view(node("home-cp-1", allocatable=None))
        self.assertEqual(view.allocatable, 0)

    def test_a_cpu_only_node_offers_nothing(self):
        view = self.mod.node_view(node("home-cp-0", allocatable=None))
        self.assertFalse(view.offers_gpu)


class CanaryResult(unittest.TestCase):
    """Which canary Job may speak, and what it is allowed to say.

    The canary is a `* * * * *` CronJob, so at any instant the newest Job is usually mid-flight:
    a verdict that demanded the newest Job be terminal would flap to "degraded" every minute on a
    perfectly healthy cluster. The rule is therefore "the newest FINISHED Job, while it is fresh"
    — fresh because a success nobody renews is not evidence (a suspended CronJob must not leave
    `gpu` standing forever).
    """

    def test_a_fresh_success_is_proof(self):
        result = last_canary([job("gpu-cuda-canary-1", NOW - 41, succeeded=1)])
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(result.job, "gpu-cuda-canary-1")
        self.assertAlmostEqual(result.age_seconds, 41, delta=1)

    def test_a_failure_is_a_failure(self):
        result = last_canary([job("gpu-cuda-canary-2", NOW - 30, failed=1, reason="DeadlineExceeded")])
        self.assertEqual(result.state, "failed")
        self.assertIn("failed", result.detail)

    def test_a_pending_pod_is_cannot_prove_not_gpu_fine(self):
        """The canary pod that never scheduled (no allocatable GPU, or a cordoned node): the Job
        is still active, so nothing has been proven. This is the exact reading #286 demands —
        "a Pending pod must read as cannot prove, not as GPU fine"."""
        result = last_canary(
            [job("gpu-cuda-canary-3", NOW - 20, active=1)],
            {"gpu-cuda-canary-3": ["Pending"]},
        )
        self.assertEqual(result.state, "unproven")
        self.assertIn("Pending", result.detail)

    def test_a_running_pod_is_not_proof_either(self):
        result = last_canary(
            [job("gpu-cuda-canary-4", NOW - 5, active=1)],
            {"gpu-cuda-canary-4": ["Running"]},
        )
        self.assertEqual(result.state, "unproven")

    def test_no_job_at_all_is_cannot_prove(self):
        result = last_canary([])
        self.assertEqual(result.state, "unproven")
        self.assertIsNone(result.job)

    def test_a_stale_success_is_not_proof(self):
        """A success 15 minutes old, with a 5-minute freshness bound: the canary has stopped
        producing results, and an unrenewed "it worked once" must not keep the verdict at gpu."""
        result = last_canary([job("gpu-cuda-canary-5", NOW - 900, succeeded=1)], max_age=300)
        self.assertEqual(result.state, "unproven")
        # The age, not the string: rfc3339 drops sub-second precision, so the rendered number
        # is 900 or 901 depending on where the clock sat inside the second. What must hold is
        # that the reason names THIS job and the bound it broke.
        self.assertEqual(result.job, "gpu-cuda-canary-5")
        self.assertGreaterEqual(result.age_seconds or 0, 900)
        self.assertEqual(result.detail, f"the newest finished canary Job (gpu-cuda-canary-5) is {result.age_seconds:.0f}s old, past the 300s freshness bound")

    def test_the_newest_finished_job_speaks(self):
        """A failure followed by a success is recovery — and the reverse is degradation, which is
        how the GPU-fell-off-the-bus case becomes visible within ~2 minutes."""
        recovered = last_canary(
            [job("gpu-cuda-canary-6", NOW - 180, failed=1), job("gpu-cuda-canary-7", NOW - 60, succeeded=1)]
        )
        self.assertEqual(recovered.state, "succeeded")
        degraded = last_canary(
            [job("gpu-cuda-canary-8", NOW - 180, succeeded=1), job("gpu-cuda-canary-9", NOW - 60, failed=1)]
        )
        self.assertEqual(degraded.state, "failed")

    def test_an_in_flight_job_does_not_erase_the_previous_result(self):
        """Why the newest FINISHED Job is the right subject: every minute there is a fresh Job
        whose pod is Pending for a few seconds. Reading that as "unproven" would report a
        degraded cluster once a minute on a healthy one."""
        result = last_canary(
            [
                job("gpu-cuda-canary-10", NOW - 70, succeeded=1),
                job("gpu-cuda-canary-11", NOW - 5, active=1),
            ],
            {"gpu-cuda-canary-11": ["Pending"]},
        )
        self.assertEqual(result.state, "succeeded")


class Verdict(unittest.TestCase):
    """The five shapes the ticket names, plus the two ways the criterion can be half-met."""

    def setUp(self):
        self.mod = load_module()
        self.gpu_ok = self.mod.CanaryResult("succeeded", "gpu-cuda-canary-1", 41.0, "ok")
        self.gpu_failed = self.mod.CanaryResult("failed", "gpu-cuda-canary-2", 30.0, "canary Job failed")

    def nodes(self, *docs):
        return [self.mod.node_view(d) for d in docs]

    def test_healthy_gpu_node_and_a_good_canary_is_gpu(self):
        verdict = self.mod.judge(self.nodes(GPU_NODE, *CPU_ONLY_NODES), self.gpu_ok)
        self.assertEqual(verdict.form, "gpu")
        self.assertEqual(verdict.node, "home-cp-1")
        self.assertEqual(verdict.allocatable, 4)

    def test_a_cordoned_node_is_cpu(self):
        verdict = self.mod.judge(self.nodes(node("home-cp-1", cordoned=True)), self.gpu_ok)
        self.assertEqual(verdict.form, "cpu")
        self.assertIn("cordoned", verdict.reason)

    def test_not_ready_with_stale_allocatable_is_cpu(self):
        verdict = self.mod.judge(self.nodes(node("home-cp-1", ready=False)), self.gpu_ok)
        self.assertEqual(verdict.form, "cpu")
        self.assertIn("Ready", verdict.reason)

    def test_ready_with_allocatable_zero_is_cpu(self):
        verdict = self.mod.judge(self.nodes(node("home-cp-1", allocatable="0")), self.gpu_ok)
        self.assertEqual(verdict.form, "cpu")
        self.assertIn("allocatable", verdict.reason)

    def test_a_tainted_gpu_node_is_cpu_and_the_reason_names_the_taint(self):
        """#295: the reason is the operator's only signal before the mode moves, and "no GPU
        anywhere" is a different incident from "the only GPU node is tainted"."""
        verdict = self.mod.judge(
            [
                self.mod.node_view(
                    node(
                        "home-cp-1",
                        taints=[{"key": "node.kubernetes.io/disk-pressure", "effect": "NoSchedule"}],
                    )
                )
            ],
            self.gpu_ok,
        )
        self.assertEqual(verdict.form, "cpu")
        self.assertIn("untainted", verdict.reason)
        self.assertIn("home-cp-1 offers nvidia.com/gpu=4 but carries", verdict.reason)
        self.assertIn("node.kubernetes.io/disk-pressure:NoSchedule", verdict.reason)

    def test_a_failed_canary_is_cpu_even_though_the_node_claims_four(self):
        """Fact 4's branch, the entire reason decision 14 exists: allocatable still says 4 (the
        device plugin keeps reporting its devices healthy while its process lives) and nothing
        can actually allocate. The canary is the only witness, so its failure decides."""
        verdict = self.mod.judge(self.nodes(GPU_NODE, *CPU_ONLY_NODES), self.gpu_failed)
        self.assertEqual(verdict.form, "cpu")
        self.assertEqual(verdict.node, "home-cp-1")
        self.assertIn("canary", verdict.reason)

    def test_an_unproven_canary_is_cpu_and_says_so(self):
        unproven = self.mod.CanaryResult("unproven", None, None, "no canary Job exists yet")
        verdict = self.mod.judge(self.nodes(GPU_NODE), unproven)
        self.assertEqual(verdict.form, "cpu")
        self.assertIn("did not prove", verdict.reason)

    def test_a_good_canary_alone_is_not_availability(self):
        """The other half of the AND: a Job that succeeded a minute ago says a GPU existed then;
        nothing about whether one can be scheduled now."""
        verdict = self.mod.judge(self.nodes(*CPU_ONLY_NODES), self.gpu_ok)
        self.assertEqual(verdict.form, "cpu")
        self.assertIsNone(verdict.node)


# ── Seam 2: the debounce, as arithmetic ───────────────────────────────────


class Debounce(unittest.TestCase):
    """Decision 2 (spec #285): the four cases the ticket names, plus the ledger's own rules.

    The acceptance criterion is verbatim: "no flip on a single sample, no flip back before 10
    minutes". Both directions are debounced, so both are pinned here — a restart of a media
    server is a cost a single odd sample must not be able to pay, and neither is a 20-second
    canary success.
    """

    def setUp(self):
        self.mod = load_module()
        self.gpu = self.mod.Ledger(mode="gpu", since=SINCE, samples=2)
        self.cpu = self.mod.Ledger(mode="cpu", since=SINCE, samples=2, streak_unusable=2)

    def test_one_sample_without_a_gpu_holds(self):
        decision = self.mod.decide(self.gpu, "cpu", NOW)
        self.assertEqual(decision.mode, "gpu")
        self.assertFalse(decision.changed)
        self.assertFalse(decision.cleanup, "no declare, so no dead-node cleanup")
        self.assertIn("1 of 2 samples", decision.note)

    def test_two_samples_without_a_gpu_flip_exactly_once(self):
        first = self.mod.decide(self.gpu, "cpu", NOW)
        second = self.mod.decide(first.ledger, "cpu", NOW + 60)
        third = self.mod.decide(second.ledger, "cpu", NOW + 120)

        self.assertEqual(second.mode, "cpu")
        self.assertTrue(second.changed)
        self.assertTrue(second.cleanup, "the declaring sample is the one that may force-delete")
        self.assertEqual(second.samples, 2, "the verdict must record how much evidence it rests on")
        self.assertEqual((third.mode, third.changed, third.cleanup), ("cpu", False, False))

    def test_nine_minutes_of_gpu_do_not_flip_back(self):
        start = self.mod.decide(self.cpu, "gpu", NOW)
        held = self.mod.decide(start.ledger, "gpu", NOW + 540)
        self.assertEqual(held.mode, "cpu")
        self.assertFalse(held.changed)
        self.assertIn("540s of the 600s", held.note)

    def test_ten_minutes_of_gpu_flip_back_once(self):
        start = self.mod.decide(self.cpu, "gpu", NOW)
        flipped = self.mod.decide(start.ledger, "gpu", NOW + 600)
        after = self.mod.decide(flipped.ledger, "gpu", NOW + 660)
        self.assertEqual(flipped.mode, "gpu")
        self.assertTrue(flipped.changed)
        self.assertFalse(flipped.cleanup, "failback declares gpu: nothing to clean up")
        self.assertEqual((after.mode, after.changed), ("gpu", False))

    def test_one_cpu_sample_inside_the_failback_window_restarts_it(self):
        """Continuously usable, not cumulatively: one sample without a GPU in the middle of the
        10 minutes means the clock starts again — otherwise a flapping device would fail back on
        evidence it had already contradicted."""
        start = self.mod.decide(self.cpu, "gpu", NOW)
        gap = self.mod.decide(start.ledger, "cpu", NOW + 300)
        resumed = self.mod.decide(gap.ledger, "gpu", NOW + 360)
        self.assertEqual(resumed.mode, "cpu")
        self.assertIn("0s of the 600s", resumed.note)

    def test_the_ledger_is_canonical_in_the_gpu_steady_state(self):
        """Idempotence starts here: two identical samples must leave a byte-identical ledger, or
        every run would patch the state ConfigMap (and the mode objects) for nothing."""
        one = self.mod.decide(self.gpu, "gpu", NOW)
        two = self.mod.decide(one.ledger, "gpu", NOW + 60)
        self.assertEqual(one.ledger.to_json(), two.ledger.to_json())

    def test_the_ledger_is_canonical_in_the_cpu_steady_state(self):
        one = self.mod.decide(self.cpu, "cpu", NOW)
        two = self.mod.decide(one.ledger, "cpu", NOW + 60)
        self.assertEqual(one.ledger.to_json(), two.ledger.to_json())

    def test_the_first_run_declares_what_it_saw(self):
        decision = self.mod.decide(self.mod.Ledger(), "cpu", NOW)
        self.assertEqual((decision.mode, decision.changed), ("cpu", True))
        self.assertEqual(decision.since, self.mod.iso(NOW))

    def test_a_bootstrap_declaration_never_force_deletes(self):
        """Decision 8's trigger is a LEDGER-BACKED declaration, not merely "the mode became cpu".

        A bootstrap run (no ledger, no mode object to adopt) declares from ONE raw sample. Firing
        the force-delete there would let a first run — a fresh cluster, or a deleted ledger during
        an outage — delete live pods on evidence the debounce never argued for. The evidence
        behind the declaration (`samples`) is what says which case this is, so it is the guard.
        """
        bootstrap = self.mod.decide(self.mod.Ledger(), "cpu", NOW)
        self.assertTrue(bootstrap.changed)
        self.assertFalse(bootstrap.cleanup, "one raw sample must never be enough to delete a pod")
        self.assertIsNone(bootstrap.ledger.cleanup_since)

        # And the same shape with a shorter budget still deletes once the evidence matches it.
        decided = self.mod.decide(self.gpu, "cpu", NOW, degrade_after=1)
        self.assertTrue(decided.cleanup, "the debounce argued for this one: one sample IS the budget")

    def test_a_seeded_mode_still_needs_its_samples(self):
        """The seam ticket's hand-written objects, or a deleted ledger: adopting `gpu` must not
        turn the FIRST unproven sample into a flip — the debounce applies from the adopted state,
        which is the whole difference between "converge" and "restart both services"."""
        seeded = self.mod.Ledger(mode="gpu", since=SINCE, samples=0)
        self.assertEqual(self.mod.decide(seeded, "cpu", NOW).mode, "gpu")
        self.assertEqual(self.mod.decide(seeded, "gpu", NOW).ledger.streak_unusable, 0)

    def test_the_ledger_survives_a_round_trip_and_rejects_junk(self):
        ledger = self.mod.decide(self.gpu, "cpu", NOW).ledger
        self.assertEqual(self.mod.ledger_from_json(ledger.to_json()), ledger)
        self.assertIsNone(self.mod.ledger_from_json("not json"), "junk state is absent, not fatal")
        self.assertIsNone(self.mod.ledger_from_json(json.dumps({"version": 99})))
        self.assertIsNone(self.mod.ledger_from_json(json.dumps({"version": 1, "mode": "maybe"})))

    def test_a_missing_ledger_adopts_the_modes_the_apps_run(self):
        objects = [
            self.mod.AppObjects(self.mod.AppTarget("jellyfin", "jellyfin"), forms_object("jellyfin"), mode_object("jellyfin")),
            self.mod.AppObjects(self.mod.AppTarget("immich", "immich"), forms_object("immich"), mode_object("immich")),
        ]
        ledger = self.mod.seed_ledger(objects, NOW)
        self.assertEqual((ledger.mode, ledger.samples, ledger.since), ("gpu", 2, SINCE))

    def test_a_mode_is_inferred_from_the_body_when_the_annotations_are_absent(self):
        """#287's hand-written objects carry no annotations at all: the body IS the state, and
        inferring it is what lets the first run converge instead of guessing."""
        bare = mode_object("jellyfin")
        bare["metadata"].pop("annotations")
        bare["metadata"]["creationTimestamp"] = SINCE
        objects = [self.mod.AppObjects(self.mod.AppTarget("jellyfin", "jellyfin"), forms_object("jellyfin"), bare)]
        ledger = self.mod.seed_ledger(objects, NOW)
        self.assertEqual((ledger.mode, ledger.samples, ledger.since), ("gpu", 0, SINCE))

    def test_a_conflict_between_the_two_apps_seeds_cpu(self):
        """The conservative direction: cpu is the mode that cannot leave a pod pinned to a node
        that may be gone."""
        objects = [
            self.mod.AppObjects(self.mod.AppTarget("jellyfin", "jellyfin"), forms_object("jellyfin"), mode_object("jellyfin")),
            self.mod.AppObjects(
                self.mod.AppTarget("immich", "immich"), forms_object("immich"), mode_object("immich", verdict="cpu")
            ),
        ]
        self.assertEqual(self.mod.seed_ledger(objects, NOW).mode, "cpu")

    def test_nothing_to_adopt_seeds_an_empty_ledger(self):
        objects = [self.mod.AppObjects(self.mod.AppTarget("jellyfin", "jellyfin"), forms_object("jellyfin"), None)]
        ledger = self.mod.seed_ledger(objects, NOW)
        self.assertIsNone(ledger.mode)


# ── Seam 3: the writer's pure parts ───────────────────────────────────────


def objects_for(app, *, mode=None, forms="git", current="auto"):
    """One app's AppObjects. `mode="auto"` builds a mode object whose annotations say `mode`."""
    mod = load_module()
    return mod.AppObjects(
        mod.AppTarget(app, app),
        forms_object(app) if forms == "git" else forms,
        mode_object(app, verdict=mode) if current == "auto" and mode else current,
    )


class ModePlan(unittest.TestCase):
    """What is written to `<app>-gpu-mode`, and — more of the contract — what is not.

    The write is small; the decisions around it are not, and each one is a bug that would
    otherwise only show up as "jellyfin restarted for nothing" or "the mode never came back".
    """

    def setUp(self):
        self.mod = load_module()

    def decision(self, mode, *, changed=True, samples=2, cleanup=False):
        return self.mod.Decision(
            mode=mode,
            since=SINCE,
            samples=samples,
            changed=changed,
            cleanup=cleanup,
            note="test",
            ledger=self.mod.Ledger(mode=mode, since=SINCE, samples=samples),
        )

    def test_the_gpu_form_is_the_body_git_declares(self):
        write = self.mod.mode_plan(objects_for("jellyfin", mode=None, current=None), self.decision("gpu"))
        self.assertEqual(write.action, "created")
        self.assertEqual(write.body["data"]["values.yaml"], git_forms("jellyfin")["data"]["gpu.yaml"])
        self.assertIn("nvidia.com/gpu", write.body["data"]["values.yaml"], "the GPU pin lives only here")

    def test_the_cpu_form_is_present_but_empty(self):
        """#287's comments promise exactly this: the key exists with an empty body, so the
        override adds nothing (an empty body parses to no values) and `nvidia.com/gpu` is simply
        absent. A MISSING key would also mean CPU, but it would make the mode unreadable in the
        cluster — and `optional: true` would hide that."""
        for app in APPS:
            self.assertEqual(git_forms(app)["data"]["cpu.yaml"], "", f"apps/{app}/gpu-modes.yaml cpu.yaml")
            write = self.mod.mode_plan(objects_for(app, mode=None, current=None), self.decision("cpu"))
            self.assertEqual(write.body["data"], {"values.yaml": ""})

    def test_a_created_object_carries_the_four_annotations(self):
        """Decision 4's state-in-annotations: verdict, reason, since, samples — and `reason=auto`
        because the controller is the one writing."""
        write = self.mod.mode_plan(objects_for("immich", mode=None, current=None), self.decision("cpu", samples=2))
        annotations = write.body["metadata"]["annotations"]
        self.assertEqual(annotations, {"verdict": "cpu", "reason": "auto", "since": SINCE, "samples": "2"})
        self.assertEqual(write.body["metadata"]["namespace"], "immich")

    def test_an_object_that_already_agrees_is_not_rewritten(self):
        write = self.mod.mode_plan(objects_for("jellyfin", mode="gpu"), self.decision("gpu", changed=False))
        self.assertEqual(write.action, "unchanged")
        self.assertIsNone(write.body, "an idempotent run must not touch the object at all")
        self.assertFalse(write.writes)

    def test_a_created_object_carries_the_watch_label(self):
        """helm-controller's valuesFrom watch filters on `reconcile.fluxcd.io/watch=Enabled`
        (its default `--watch-configs-label-selector`). Without the label the object is never
        watched, so the seam silently degrades to the HelmRelease's 30-minute interval — the
        drilled 2026-11-18 shape: mode flipped, body emptied, helm-controller never ran."""
        write = self.mod.mode_plan(objects_for("jellyfin", mode=None, current=None), self.decision("cpu"))
        self.assertEqual(write.body["metadata"]["labels"], {"reconcile.fluxcd.io/watch": "Enabled"})
        self.assertEqual(self.mod.WATCH_LABELS, {"reconcile.fluxcd.io/watch": "Enabled"})

    def test_an_object_without_the_watch_label_is_converged(self):
        """A mode object that agrees on body and annotations but carries no watch label is a
        write, not an "unchanged": the release would never learn about it."""
        unwatched = mode_object("immich", verdict="gpu")
        del unwatched["metadata"]["labels"]
        write = self.mod.mode_plan(
            objects_for("immich", mode="gpu", current=unwatched), self.decision("gpu", changed=False)
        )
        self.assertEqual(write.action, "converged")
        self.assertIn("not watched by helm-controller", write.detail)
        self.assertEqual(write.body["metadata"]["labels"], {"reconcile.fluxcd.io/watch": "Enabled"})

    def test_the_annotation_set_is_stable_across_runs(self):
        """`samples` is evidence at declaration, not a counter: an annotation that ticked every
        minute would make every run a write, and the release would never stop upgrading. Nothing
        in the plan is derived from the wall clock except a declaration's own `since`."""
        objs = objects_for("immich", mode="gpu")
        first = self.mod.mode_plan(objs, self.decision("gpu", changed=False))
        later = self.mod.mode_plan(objs, self.decision("gpu", changed=False))
        self.assertEqual((first.action, later.action), ("unchanged", "unchanged"))
        self.assertIsNone(later.body)

    def test_a_hand_edited_object_is_converged_and_the_log_says_so(self):
        """A human who did NOT set reason=manual did not lock anything: the controller's job is
        to make the cluster agree with the verdict again, and to say that it did."""
        hand_edited = mode_object("jellyfin", verdict="gpu", body="")
        write = self.mod.mode_plan(
            objects_for("jellyfin", mode="gpu", current=hand_edited), self.decision("gpu", changed=False)
        )
        self.assertEqual(write.action, "converged")
        self.assertIn("DRIFT", write.detail)
        self.assertIn("without a manual lock", write.detail)
        self.assertEqual(write.body["data"]["values.yaml"], git_forms("jellyfin")["data"]["gpu.yaml"])

    def test_a_stale_annotation_alone_is_drift_too(self):
        stale = mode_object("immich", verdict="cpu", since="2025-01-01T00:00:00Z")
        write = self.mod.mode_plan(objects_for("immich", mode="cpu", current=stale), self.decision("cpu", changed=False))
        self.assertEqual(write.action, "converged")
        self.assertIn("since", write.detail)

    def test_a_manual_lock_suppresses_the_write_in_both_directions(self):
        """Decision 6, and the reason `locked` reports the HUMAN's verdict back: the gauge and the
        alert must describe the form the app is actually running, not the controller's opinion."""
        locked_cpu = mode_object("jellyfin", verdict="cpu", reason="manual")
        write = self.mod.mode_plan(
            objects_for("jellyfin", mode="cpu", current=locked_cpu), self.decision("gpu")
        )
        self.assertEqual((write.action, write.form), ("locked", "cpu"))
        self.assertIsNone(write.body, "a locked object is never written")
        self.assertIn("LOCKED", write.detail)
        self.assertIn("mise run gpu-mode -- auto", write.detail)

        locked_gpu = mode_object("immich", verdict="gpu", reason="manual")
        write = self.mod.mode_plan(objects_for("immich", mode="gpu", current=locked_gpu), self.decision("cpu"))
        self.assertEqual((write.action, write.form), ("locked", "gpu"))
        self.assertIsNone(write.body)

    def test_a_locked_object_is_not_converged_even_when_it_drifted(self):
        locked = mode_object("jellyfin", verdict="cpu", reason="manual", body="hand-edited, not the form")
        write = self.mod.mode_plan(objects_for("jellyfin", mode="cpu", current=locked), self.decision("cpu"))
        self.assertEqual(write.action, "locked")

    def test_an_unreadable_plural_object_is_blindness_not_an_empty_body(self):
        """Decision 13: writing an empty body because the source could not be read would put the
        apps on the CPU form on evidence nobody has — the exact silent degrade this component
        exists to avoid."""
        objs = objects_for("jellyfin", mode=None, current=None, forms=None)
        with self.assertRaises(self.mod.BlindError):
            self.mod.mode_plan(objs, self.decision("gpu"))

    def test_a_missing_form_key_is_blindness_too(self):
        broken = git_forms("immich")
        broken["data"].pop("cpu.yaml")
        with self.assertRaises(self.mod.BlindError):
            self.mod.mode_plan(objects_for("immich", mode=None, current=None, forms=broken), self.decision("cpu"))

    def test_the_writer_has_no_other_object_to_write(self):
        """`apply_mode_write` sends only to `<app>-gpu-mode`; the plural object is read-only, and
        a manifest for either is not in git (see Manifests). One writer, one object, one path."""
        created = self.mod.mode_plan(objects_for("jellyfin", mode=None, current=None), self.decision("cpu"))
        patched = self.mod.mode_plan(
            objects_for("jellyfin", mode="gpu", current=mode_object("jellyfin", verdict="gpu", body="")),
            self.decision("gpu"),
        )
        for write in (created, patched):
            self.assertEqual(write.target.mode_object, "jellyfin-gpu-mode")
            self.assertNotEqual(write.target.mode_object, write.target.forms_object)


class StuckPods(unittest.TestCase):
    """Decision 8's selection — narrow by construction, because it is the only delete.

    The #175 shape deadlocks a `Recreate`: the old form's pod is still Running (or stuck
    Terminating) on a node that will never run anything again, holding the RWO PVC the new form
    needs. These assertions are the guard that "no other pod may ever be deleted by this
    component".
    """

    def setUp(self):
        self.mod = load_module()

    def test_only_pods_bound_to_a_notready_node_are_selected(self):
        pods = [
            pod("jellyfin", "jellyfin-main-1", "home-cp-1"),
            pod("jellyfin", "jellyfin-main-2", "home-cp-0"),
            pod("jellyfin", "jellyfin-main-3", None, phase="Pending"),
        ]
        self.assertEqual(self.mod.stuck_pods(pods, {"home-cp-1"}), [("jellyfin-main-1", "home-cp-1")])

    def test_a_pod_on_a_ready_node_is_never_selected(self):
        pods = [pod("immich", "immich-machine-learning-1", "home-cp-1", phase="Running")]
        self.assertEqual(self.mod.stuck_pods(pods, set()), [])
        self.assertEqual(self.mod.stuck_pods(pods, {"home-cp-0"}), [])

    def test_a_terminating_pod_is_the_case_that_deadlocks(self):
        pods = [pod("jellyfin", "jellyfin-main-1", "home-cp-1", phase="Running", terminating=True)]
        self.assertEqual(self.mod.stuck_pods(pods, {"home-cp-1"}), [("jellyfin-main-1", "home-cp-1")])

    def test_a_finished_pod_is_history_not_a_blockage(self):
        pods = [pod("immich", "immich-machine-learning-1", "home-cp-1", phase="Succeeded")]
        self.assertEqual(self.mod.stuck_pods(pods, {"home-cp-1"}), [])

    def test_unready_nodes_reads_the_ready_condition(self):
        nodes = [self.mod.node_view(d) for d in (node("home-cp-1", ready=False), node("home-cp-0"), node("home-cp-2"))]
        self.assertEqual(self.mod.unready_nodes(nodes), {"home-cp-1"})


# ── Seam 4: the CLI contract, against a stubbed Kubernetes API ────────────


def list_envelope(items):
    return {"apiVersion": "v1", "kind": "List", "items": list(items)}


def _merge(target: dict, patch: dict) -> None:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = value


class StubCluster:
    """A one-case apiserver: serves the reads, APPLIES the writes, and records both.

    Deliberately not forgiving (the kubectl-stub precedent): a path the case did not provide is a
    500, not an empty list. A silent empty list would let a new or mistyped read pass as "no
    objects", which for this component reads as "no GPU" — a wrong answer, not a missing one.

    The write side exists because #288's contract is about writes: `writes` is every non-GET
    against the cluster (the metrics push is not one), so "a blind run writes nothing", "the
    second run writes nothing" and "the plural object is never written" are assertions about the
    recorded traffic rather than about the script's good intentions.
    """

    def __init__(self, nodes, jobs, pods=(), app_pods=None, objects=None, import_ok=True, broken=()):
        outer = self
        self.nodes = nodes
        self.jobs = jobs
        self.pods = list(pods)
        # Every app namespace answers a pod list even when the case does not care: a 500 there
        # would be an unreadable cluster, which is a different test.
        self.app_pods = {app: [] for app in APPS}
        self.app_pods.update({namespace: list(docs) for namespace, docs in (app_pods or {}).items()})
        self.objects = {path: copy.deepcopy(doc) for path, doc in (objects or {}).items()}
        self.broken = set(broken)
        # Every non-GET that is not the metrics push: the cluster's write traffic.
        self.writes = []
        # Every request in the order it arrived (reads included, the metrics push excluded): the
        # run's read-then-act order is a contract (decision 13), and it is only observable here.
        self.traffic = []
        # The name of every object CREATED, so "the writer created nothing but the mode objects
        # and its ledger" is checkable (a create cannot be narrowed by resourceNames, so the code
        # is the only thing that keeps it honest).
        self.created = []
        self.pushes = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's contract
                path = self.path.split("?", 1)[0]
                outer.traffic.append(("GET", path))
                if path in outer.broken:
                    self._send(403, json.dumps({"kind": "Status", "message": "forbidden"}).encode())
                    return
                lists = {NODES_PATH: outer.nodes, JOBS_PATH: outer.jobs, PODS_PATH: outer.pods}
                if path in lists:
                    self._send(200, json.dumps(list_envelope(lists[path])).encode())
                    return
                if path in outer.objects:
                    self._send(200, json.dumps(outer.objects[path]).encode())
                    return
                for namespace, pods in outer.app_pods.items():
                    if path == f"/api/v1/namespaces/{namespace}/pods":
                        self._send(200, json.dumps(list_envelope(pods)).encode())
                        return
                if path.startswith("/api/v1/namespaces/") and "/configmaps/" in path:
                    # 404, not 500: an absent mode object is a valid state ("optional: true").
                    self._send(404, json.dumps({"kind": "Status", "code": 404, "reason": "NotFound"}).encode())
                    return
                self._send(500, json.dumps({"kind": "Status", "message": f"no fixture for {path}"}).encode())

            def do_POST(self):  # noqa: N802 - the metrics import endpoint, and the creates
                if self.path.startswith("/api/v1/import/prometheus"):
                    body = self._body()
                    outer.pushes.append(body)
                    self._send(204 if import_ok else 503, b"")
                    return
                path = self.path.split("?", 1)[0]
                outer.traffic.append(("POST", path))
                doc = json.loads(self._body())
                outer.writes.append(("POST", path))
                metadata = doc.get("metadata") or {}
                outer.created.append(metadata.get("name"))
                target = f"{path}/{metadata.get('name')}"
                outer.objects[target] = doc
                self._send(201, json.dumps(doc).encode())

            def do_PATCH(self):  # noqa: N802 - the merge patches
                path = self.path.split("?", 1)[0]
                outer.traffic.append(("PATCH", path))
                outer.writes.append(("PATCH", path))
                if path not in outer.objects:
                    self._send(404, json.dumps({"kind": "Status", "code": 404, "reason": "NotFound"}).encode())
                    return
                _merge(outer.objects[path], json.loads(self._body()))
                self._send(200, json.dumps(outer.objects[path]).encode())

            def do_DELETE(self):  # noqa: N802 - decision 8
                path, _, query = self.path.partition("?")
                outer.traffic.append(("DELETE", path))
                outer.writes.append(("DELETE", self.path))
                for namespace, pods in outer.app_pods.items():
                    outer.app_pods[namespace] = [
                        doc
                        for doc in pods
                        if f"/api/v1/namespaces/{namespace}/pods/{doc['metadata']['name']}" != path
                    ]
                self._send(200, json.dumps({"kind": "Status", "status": "Success", "details": {"query": query}}).encode())

            def _body(self):
                return self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()

            def _send(self, code, body):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    # Queries the tests ask of the recorded traffic.

    def mode_writes(self) -> list:
        """Writes into an APP namespace — the only thing that can move an app's form."""
        return [write for write in self.writes if any(f"/namespaces/{app}/" in write[1] for app in APPS)]

    def state_writes(self) -> list:
        """Writes of the debounce ledger (allowed, and expected only when it changed)."""
        return [write for write in self.writes if write[1] == GPU_MODE_CONFIGMAPS or "gpu-mode-state" in write[1]]

    def object(self, namespace, name):
        for path, doc in self.objects.items():
            if path == configmap_path(namespace, name):
                return doc
        return None


def pending_job(name, created_epoch):
    """A canary Job whose pod never scheduled — the shape a GPU-less cluster produces."""
    return job(name, created_epoch, active=1)


def pending_pod(name):
    return {
        "metadata": {"name": f"{name}-abcde", "labels": {"job-name": name}},
        "status": {"phase": "Pending"},
    }


class CliContract(unittest.TestCase):
    """The mode's public interface: the family's three codes, one OK line, the writes, the gauges."""

    maxDiff = None

    def healthy_canary(self):
        return [job("gpu-cuda-canary-29173440", NOW - 41, succeeded=1)]

    def failed_canary(self):
        return [job("gpu-cuda-canary-29173441", NOW - 30, failed=1, reason="DeadlineExceeded")]

    def default_objects(self, *, modes=True, state=None, verdict="gpu"):
        """The reads a run needs when the fixture is not about them: both apps' forms, and the
        mode objects / ledger a cluster would have after an earlier run. `verdict` must agree
        with the state's mode, or the fixture describes a cluster that disagrees with itself
        (which is the DRIFT case, tested on purpose elsewhere)."""
        objects = {}
        for app in APPS:
            objects[configmap_path(app, f"{app}-gpu-modes")] = forms_object(app)
            if modes:
                objects[configmap_path(app, f"{app}-gpu-mode")] = mode_object(app, verdict=verdict)
        if state is not None:
            objects[STATE_PATH] = state
        return objects

    def stub(self, nodes, jobs, pods=(), app_pods=None, objects=None, import_ok=True, broken=()):
        stub = StubCluster(
            nodes,
            jobs,
            pods=pods,
            app_pods=app_pods,
            objects=objects if objects is not None else self.default_objects(),
            import_ok=import_ok,
            broken=broken,
        )
        self.addCleanup(stub.stop)
        return stub

    def run_cli(self, stub, *, write=True, push=True, argv=(), endpoint=None, extra_env=None):
        env = dict(os.environ)
        env["KUBERNETES_API_URL"] = endpoint or f"http://127.0.0.1:{stub.port}"
        env["GPU_MODE_NAMESPACE"] = NAMESPACE
        if push:
            env["VMSINGLE_IMPORT_URL"] = f"http://127.0.0.1:{stub.port}/api/v1/import/prometheus"
        else:
            env.pop("VMSINGLE_IMPORT_URL", None)
        for key in ("KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT"):
            env.pop(key, None)
        env.update(extra_env or {})
        command = ["python3", SCRIPT] + list(argv) + (["--once"] if not argv else [])
        if write:
            command.append("--write")
        return subprocess.run(command, capture_output=True, text=True, env=env, cwd=REPO, check=False, timeout=90)

    def run_judge(self, nodes, jobs, **kwargs):
        """One `--once --write` pass against a fresh stub (the shape most cases need)."""
        stub_kwargs = {key: kwargs.pop(key) for key in ("pods", "app_pods", "objects", "import_ok", "broken") if key in kwargs}
        stub = self.stub(nodes, jobs, **stub_kwargs)
        return self.run_cli(stub, **kwargs), stub

    # ── the verdict surface (#286, unchanged semantics) ──

    def test_a_healthy_cluster_exits_zero_with_one_line_naming_node_and_count(self):
        proc, stub = self.run_judge([GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary())

        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, proc.stdout)
        # The acceptance criterion, verbatim: the verdict, the node and the allocatable count —
        # plus the mode it produced, because since #288 that is what the run is FOR.
        self.assertTrue(lines[0].startswith("gpu-mode: OK"), proc.stdout)
        self.assertIn("verdict=gpu", lines[0])
        self.assertIn("mode=gpu", lines[0])
        self.assertIn("node=home-cp-1", lines[0])
        self.assertIn("allocatable=4", lines[0])

    def test_the_push_carries_availability_canary_mode_and_blind_gauges(self):
        proc, stub = self.run_judge([GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary())

        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = "\n".join(stub.pushes)
        self.assertIn("gpu_available 1", body)
        self.assertIn("gpu_canary_succeeded 1", body)
        self.assertIn("gpu_mode_blind 0", body)
        self.assertIn('gpu_mode{app="jellyfin",namespace="jellyfin"} 1', body)
        self.assertIn('gpu_mode{app="immich",namespace="immich"} 1', body)
        self.assertIn('gpu_mode_manual{app="jellyfin",namespace="jellyfin"} 0', body)
        # The number that lies (fact 4) is published beside the proof, per node, so a dashboard
        # can show allocatable=4 with canary=0 — the contradiction is the signal.
        self.assertIn('gpu_node_allocatable{node="home-cp-1"} 4', body)
        self.assertIn('gpu_node_allocatable{node="home-cp-0"} 0', body)
        self.assertIn('gpu_node_usable{node="home-cp-0"} 0', body)
        self.assertIn('gpu_node_usable{node="home-cp-1"} 1', body)

    def test_a_failing_canary_exits_one_and_keeps_stdout_clean(self):
        proc, stub = self.run_judge([GPU_NODE, *CPU_ONLY_NODES], self.failed_canary())

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a degraded verdict must not leak onto stdout")
        self.assertIn("verdict=cpu", proc.stderr)
        self.assertIn("canary", proc.stderr)
        self.assertIn("gpu_available 0", "\n".join(stub.pushes))

    def test_no_gpu_node_exits_one_and_names_the_criteria(self):
        proc, _ = self.run_judge(
            [node("home-cp-0", allocatable=None)],
            [pending_job("gpu-cuda-canary-29173442", NOW - 20)],
            pods=[pending_pod("gpu-cuda-canary-29173442")],
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        # A reader at 3 a.m. must see which of the four conjuncts failed without the issue.
        self.assertIn("verdict=cpu", proc.stderr)
        self.assertIn("nvidia.com/gpu", proc.stderr)
        self.assertIn("Pending", proc.stderr)

    def test_an_unreadable_cluster_exits_two_pushes_only_blind_and_writes_nothing(self):
        proc, stub = self.run_judge([GPU_NODE], self.healthy_canary(), broken=(NODES_PATH,))

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "", "could-not-look must never print OK")
        self.assertTrue(proc.stderr.startswith("gpu-mode: "), proc.stderr)
        body = "\n".join(stub.pushes)
        self.assertIn("gpu_mode_blind 1", body)
        # A blind run publishes NO verdict: a stale-looking gpu_mode would be a claim about a
        # cluster nobody looked at.
        self.assertNotIn("gpu_mode{", body)
        self.assertNotIn("gpu_available", body)
        # Decision 13's whole point: a degrade restarts a service, and one apiserver hiccup must
        # not be able to do that.
        self.assertEqual(stub.writes, [], f"a blind run must write nothing, wrote {stub.writes}")

    def test_a_dead_api_is_exit_two_not_a_degraded_cluster(self):
        proc, _ = self.run_judge([GPU_NODE], self.healthy_canary(), endpoint="http://127.0.0.1:9")

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertTrue(proc.stderr.strip())

    def test_a_failed_push_is_exit_two_even_with_a_healthy_verdict(self):
        """Precedence, pinned: verdict gpu + push failed → 2. The series never landed, so the
        loud code is the one that says the pipeline is broken."""
        proc, _ = self.run_judge([GPU_NODE], self.healthy_canary(), import_ok=False)

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("gpu-mode", proc.stderr)

    def test_no_push_url_means_no_push_not_a_failure(self):
        """`mise run gpu-mode` has no VMSingle to reach (ClusterIP): the local run must stay a
        verdict about the cluster, not about the push target."""
        proc, stub = self.run_judge([GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary(), push=False)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stub.pushes, [])

    def test_the_local_kubectl_transport_reads_the_same_api_paths(self):
        """`mise run gpu-mode` must judge the cluster the way the pod does. It does that by
        reading `kubectl get --raw <path>` — the identical API paths the in-cluster transport
        fetches — so the recorded invocations are asserted, not just the exit code. The run is a
        DRY RUN (no --write): a laptop must never be a second writer."""
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            stub_kubectl = os.path.join(tmp, "kubectl")
            fixtures = {
                NODES_PATH: list_envelope([GPU_NODE, *CPU_ONLY_NODES]),
                JOBS_PATH: list_envelope(self.healthy_canary()),
                PODS_PATH: list_envelope([]),
            }
            for app in APPS:
                fixtures[configmap_path(app, f"{app}-gpu-modes")] = forms_object(app)
            with open(os.path.join(tmp, "fixtures.json"), "w", encoding="utf-8") as fh:
                json.dump(fixtures, fh)
            with open(stub_kubectl, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/usr/bin/env python3\n"
                    "import json, sys\n"
                    f"with open({os.path.join(tmp, 'calls.log')!r}, 'a') as log:\n"
                    "    log.write(' '.join(sys.argv[1:]) + '\\n')\n"
                    f"with open({os.path.join(tmp, 'fixtures.json')!r}) as fh:\n"
                    "    fixtures = json.load(fh)\n"
                    "if sys.argv[1] != 'get':\n"
                    "    sys.exit(7)\n"
                    "path = sys.argv[3]\n"
                    "if path not in fixtures:\n"
                    "    print('Error from server (NotFound): %s not found' % path, file=sys.stderr)\n"
                    "    sys.exit(1)\n"
                    "print(json.dumps(fixtures[path]))\n"
                )
            os.chmod(stub_kubectl, 0o755)
            proc = self.run_cli(
                self.stub([GPU_NODE], self.healthy_canary()),
                write=False,
                push=False,
                extra_env={
                    "GPU_MODE_KUBECTL": stub_kubectl,
                    "KUBERNETES_API_URL": "",
                },
                argv=["--once"],
            )
            log_path = os.path.join(tmp, "calls.log")
            if os.path.exists(log_path):
                with open(log_path, encoding="utf-8") as fh:
                    calls = fh.read().splitlines()

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("verdict=gpu", proc.stdout)
        self.assertIn(f"get --raw {NODES_PATH}", calls)
        self.assertIn(f"get --raw {JOBS_PATH}", calls)
        self.assertIn(f"get --raw {configmap_path('jellyfin', 'jellyfin-gpu-modes')}", calls)
        # No kubectl write was attempted: the dry run reports, it does not act.
        self.assertFalse([call for call in calls if not call.startswith("get ")], calls)

    def test_the_local_transport_tells_a_missing_object_from_a_forbidden_one(self):
        """The 404-vs-403 distinction on the kubectl path (`Error from server (NotFound): ...` on
        stderr, not a Status document on stdout): a run whose mode object does not exist yet must
        report "would create it", while a 403 must be blindness — writing over an object nobody
        could read is the bug decision 13 forbids."""
        with tempfile.TemporaryDirectory() as tmp:
            stub_kubectl = os.path.join(tmp, "kubectl")
            fixtures = {
                NODES_PATH: list_envelope([GPU_NODE, *CPU_ONLY_NODES]),
                JOBS_PATH: list_envelope(self.healthy_canary()),
                PODS_PATH: list_envelope([]),
            }
            for app in APPS:
                fixtures[configmap_path(app, f"{app}-gpu-modes")] = forms_object(app)
            with open(os.path.join(tmp, "fixtures.json"), "w", encoding="utf-8") as fh:
                json.dump(fixtures, fh)
            with open(stub_kubectl, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/usr/bin/env python3\n"
                    "import json, sys\n"
                    f"with open({os.path.join(tmp, 'fixtures.json')!r}) as fh:\n"
                    "    fixtures = json.load(fh)\n"
                    "path = sys.argv[3]\n"
                    "if path not in fixtures:\n"
                    f"    reason = open({os.path.join(tmp, 'reason')!r}).read().strip()\n"
                    "    print('Error from server (%s): %s denied' % (reason, path), file=sys.stderr)\n"
                    "    sys.exit(1)\n"
                    "print(json.dumps(fixtures[path]))\n"
                )
            os.chmod(stub_kubectl, 0o755)
            env = {"GPU_MODE_KUBECTL": stub_kubectl, "KUBERNETES_API_URL": ""}

            # 404: the mode objects do not exist yet — the run reports what it would create.
            with open(os.path.join(tmp, "reason"), "w", encoding="utf-8") as fh:
                fh.write("NotFound")
            proc = self.run_cli(
                self.stub([GPU_NODE], self.healthy_canary()), write=False, push=False, extra_env=env
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("jellyfin=created", proc.stdout)

            # 403: the run may not read them — that is blindness, not an empty cluster.
            with open(os.path.join(tmp, "reason"), "w", encoding="utf-8") as fh:
                fh.write("Forbidden")
            proc = self.run_cli(
                self.stub([GPU_NODE], self.healthy_canary()), write=False, push=False, extra_env=env
            )
            self.assertEqual(proc.returncode, 2, proc.stdout)
            self.assertIn("Forbidden", proc.stderr)

    def test_no_cluster_access_at_all_is_exit_two_with_a_hint(self):
        env = dict(os.environ)
        for key in ("KUBERNETES_API_URL", "KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT"):
            env.pop(key, None)
        env["GPU_MODE_KUBECTL"] = "/nonexistent/kubectl"
        env.pop("VMSINGLE_IMPORT_URL", None)
        proc = subprocess.run(
            ["python3", SCRIPT, "--once", "--transport", "kubectl"],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO,
            check=False,
            timeout=90,
        )
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("kubectl", proc.stderr)

    # ── the write path (#288) ──

    def test_the_first_run_writes_both_mode_objects_with_the_gpu_body(self):
        """Acceptance: "starting from the hand-written ConfigMaps of the seam ticket, the
        controller converges to the same state on its own". Here nothing exists yet, so the
        first run creates both, carrying git's body and decision 4's four annotations."""
        proc, stub = self.run_judge(
            [GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary(), objects=self.default_objects(modes=False)
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(stub.mode_writes()), 2, stub.writes)
        for app in APPS:
            written = stub.object(app, f"{app}-gpu-mode")
            self.assertIsNotNone(written, f"{app}-gpu-mode was not created")
            self.assertEqual(written["metadata"]["namespace"], app)
            self.assertEqual(written["data"]["values.yaml"], git_forms(app)["data"]["gpu.yaml"])
            self.assertEqual(written["metadata"]["annotations"]["verdict"], "gpu")
            self.assertEqual(written["metadata"]["annotations"]["reason"], "auto")
            self.assertEqual(written["metadata"]["annotations"]["samples"], "1")

    def test_a_second_run_writes_nothing_at_all(self):
        """Idempotence, the whole of it: same cluster, same verdict, second run — no write to the
        mode objects and none to the ledger either (the canonical form exists so that a quiet
        cluster is silent)."""
        stub = self.stub([GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary(), objects=self.default_objects(modes=False))
        first = self.run_cli(stub)
        self.assertEqual(first.returncode, 0, first.stderr)
        before = len(stub.writes)

        second = self.run_cli(stub)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(stub.writes[before:], [], f"an idempotent run must write nothing: {stub.writes[before:]}")
        self.assertIn("unchanged", second.stdout)

    def test_one_sample_without_a_gpu_writes_nothing(self):
        """The short outage of the acceptance criteria (canary suspended for one sample): the
        ledger records the sample and NOTHING moves."""
        one_sample = self.mod_ledger(mode="gpu", since=SINCE, samples=2)
        proc, stub = self.run_judge(
            [node("home-cp-1", ready=False), *CPU_ONLY_NODES],
            self.failed_canary(),
            objects=self.default_objects(state=state_object(**one_sample)),
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(stub.mode_writes(), [], "one sample must not move an app")
        body = "\n".join(stub.pushes)
        self.assertIn('gpu_mode{app="jellyfin",namespace="jellyfin"} 1', body)
        # The ledger did change (the streak is evidence for the next run) — that is the one write
        # a held sample legitimately makes.
        self.assertTrue(stub.state_writes(), "the streak must be recorded, or the debounce resets")

    def test_two_samples_degrade_exactly_once(self):
        """The second sample: one degrade, one write per app, and the gauges flip. The transition
        alert (vmrule-mode.yaml GPUModeDegraded) is the notification, fired by alertmanager off
        `gpu_mode == 0` — one firing per edge, and its resolution is the other direction's."""
        streak_one = self.mod_ledger(mode="gpu", since=SINCE, samples=2, streak_unusable=1)
        proc, stub = self.run_judge(
            [node("home-cp-1", ready=False), *CPU_ONLY_NODES],
            self.failed_canary(),
            objects=self.default_objects(state=state_object(**streak_one)),
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(len(stub.mode_writes()), 2, stub.writes)
        for app in APPS:
            written = stub.object(app, f"{app}-gpu-mode")
            self.assertEqual(written["data"]["values.yaml"], "", "the CPU form is present-but-empty")
            self.assertEqual(written["metadata"]["annotations"]["verdict"], "cpu")
            self.assertEqual(written["metadata"]["annotations"]["samples"], "2")
            self.assertEqual(written["metadata"]["annotations"]["reason"], "auto")
        body = "\n".join(stub.pushes)
        self.assertIn('gpu_mode{app="jellyfin",namespace="jellyfin"} 0', body)
        self.assertIn('gpu_mode{app="immich",namespace="immich"} 0', body)
        self.assertIn("mode=cpu", proc.stdout + proc.stderr)

    def test_the_failback_is_not_written_before_ten_minutes(self):
        nine_minutes = self.mod_ledger(
            mode="cpu",
            since=SINCE,
            samples=2,
            streak_unusable=2,
            streak_usable=9,
            usable_since=time.time() - 540,
        )
        proc, stub = self.run_judge(
            [GPU_NODE, *CPU_ONLY_NODES],
            self.healthy_canary(),
            objects=self.default_objects(state=state_object(**nine_minutes), verdict="cpu"),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stub.mode_writes(), [], "no flip back before the 10 minutes are up")
        self.assertIn('gpu_mode{app="jellyfin",namespace="jellyfin"} 0', "\n".join(stub.pushes))

    def test_the_failback_is_written_once_ten_minutes_have_passed(self):
        ten_minutes = self.mod_ledger(
            mode="cpu",
            since=SINCE,
            samples=2,
            streak_unusable=2,
            streak_usable=11,
            usable_since=time.time() - 660,
        )
        proc, stub = self.run_judge(
            [GPU_NODE, *CPU_ONLY_NODES],
            self.healthy_canary(),
            objects=self.default_objects(state=state_object(**ten_minutes), verdict="cpu"),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(stub.mode_writes()), 2, stub.writes)
        written = stub.object("jellyfin", "jellyfin-gpu-mode")
        self.assertEqual(written["data"]["values.yaml"], git_forms("jellyfin")["data"]["gpu.yaml"])
        self.assertEqual(written["metadata"]["annotations"]["verdict"], "gpu")

    def test_a_manual_lock_suppresses_writes_in_both_directions(self):
        """Decision 6. The controller reports the disagreement and writes nothing, in either
        direction — and the gauge follows the LOCK, so the alert describes what is running."""
        streak_one = self.mod_ledger(mode="gpu", since=SINCE, samples=2, streak_unusable=1)
        locked_gpu = {configmap_path(app, f"{app}-gpu-mode"): mode_object(app, verdict="gpu", reason="manual") for app in APPS}
        objects = {**self.default_objects(state=state_object(**streak_one)), **locked_gpu}

        # The verdict says cpu (twice over), the lock says gpu: still no write.
        proc, stub = self.run_judge(
            [node("home-cp-1", ready=False), *CPU_ONLY_NODES], self.failed_canary(), objects=objects
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(stub.mode_writes(), [], "a locked mode object is never written")
        self.assertIn("LOCKED", proc.stderr)
        self.assertIn("mise run gpu-mode -- auto", proc.stderr)
        body = "\n".join(stub.pushes)
        self.assertIn('gpu_mode{app="jellyfin",namespace="jellyfin"} 1', body)
        self.assertIn('gpu_mode_manual{app="jellyfin",namespace="jellyfin"} 1', body)

        # And the other direction: locked on cpu while the GPU is provably back.
        steady_cpu = self.mod_ledger(mode="cpu", since=SINCE, samples=2, streak_unusable=2)
        locked_cpu = {configmap_path(app, f"{app}-gpu-mode"): mode_object(app, verdict="cpu", reason="manual") for app in APPS}
        objects = {
            **self.default_objects(state=state_object(**steady_cpu), verdict="cpu"),
            **locked_cpu,
        }
        proc, stub = self.run_judge([GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary(), objects=objects)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stub.mode_writes(), [], "a locked mode object is never written")
        self.assertIn("LOCKED", proc.stderr)
        self.assertIn('gpu_mode{app="immich",namespace="immich"} 0', "\n".join(stub.pushes))
        self.assertIn('gpu_mode_manual{app="immich",namespace="immich"} 1', "\n".join(stub.pushes))

    def test_a_hand_edited_object_is_converged_back_and_the_log_says_so(self):
        """Convergence without a lock (acceptance: "the controller converges to the same state on
        its own and stops needing hand edits") — and loudly, because a mode object that moves
        without a human having locked it is exactly the thing someone will want explained."""
        steady_gpu = self.mod_ledger(mode="gpu", since=SINCE, samples=2)
        objects = self.default_objects(state=state_object(**steady_gpu))
        objects[configmap_path("jellyfin", "jellyfin-gpu-mode")] = mode_object(
            "jellyfin", verdict="gpu", samples=7, body=""
        )
        proc, stub = self.run_judge([GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary(), objects=objects)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("DRIFT", proc.stderr)
        self.assertIn("converging", proc.stderr)
        written = stub.object("jellyfin", "jellyfin-gpu-mode")
        self.assertEqual(written["data"]["values.yaml"], git_forms("jellyfin")["data"]["gpu.yaml"])
        self.assertEqual(written["metadata"]["annotations"]["samples"], "2")
        # immich agreed already and was left alone: convergence is per object.
        self.assertEqual(
            [write for write in stub.mode_writes() if "immich" in write[1]], [], stub.mode_writes()
        )

    def test_a_wedged_pod_is_force_deleted_on_the_declaring_sample_and_only_then(self):
        """Decision 8, all three properties in one case: the deletion happens on the declaring
        sample, it carries gracePeriodSeconds=0 (the kubelet it is aimed at will not answer), and
        it touches nothing but these apps' pods on the NotReady node."""
        streak_one = self.mod_ledger(mode="gpu", since=SINCE, samples=2, streak_unusable=1)
        app_pods = {
            "jellyfin": [
                pod("jellyfin", "jellyfin-main-9f8d-abcde", "home-cp-1"),  # wedged on the dead node
                pod("jellyfin", "jellyfin-main-9f8d-fghij", "home-cp-0"),  # healthy node: never
            ],
            "immich": [
                pod("immich", "immich-machine-learning-1", "home-cp-1", terminating=True),
            ],
        }
        proc, stub = self.run_judge(
            [node("home-cp-1", ready=False), *CPU_ONLY_NODES],
            self.failed_canary(),
            objects=self.default_objects(state=state_object(**streak_one)),
            app_pods=app_pods,
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        deletes = [write for write in stub.writes if write[0] == "DELETE"]
        self.assertEqual(len(deletes), 2, deletes)
        self.assertTrue(all("gracePeriodSeconds=0" in write[1] for write in deletes), deletes)
        self.assertEqual(
            sorted(write[1] for write in deletes),
            sorted(
                [
                    "/api/v1/namespaces/jellyfin/pods/jellyfin-main-9f8d-abcde?gracePeriodSeconds=0&propagationPolicy=Background",
                    "/api/v1/namespaces/immich/pods/immich-machine-learning-1?gracePeriodSeconds=0&propagationPolicy=Background",
                ]
            ),
        )
        self.assertIn("FORCED DELETE jellyfin/pod/jellyfin-main-9f8d-abcde", proc.stderr)
        self.assertIn('gpu_mode_forced_delete{app="immich",node="home-cp-1",pod="immich-machine-learning-1"} 1', "\n".join(stub.pushes))

        # The next run holds the mode (already cpu): nothing is deleted a second time.
        before = len(stub.writes)
        again = self.run_cli(stub)
        self.assertEqual(again.returncode, 1, again.stderr)
        self.assertEqual(
            [write for write in stub.writes[before:] if write[0] == "DELETE"], [], "the cleanup fired twice"
        )

    def test_no_pod_is_deleted_when_the_mode_does_not_change(self):
        """Holding at cpu is not a declaration: a long outage deletes nothing."""
        steady = self.mod_ledger(mode="cpu", since=SINCE, samples=2, streak_unusable=2)
        proc, stub = self.run_judge(
            [node("home-cp-1", ready=False), *CPU_ONLY_NODES],
            self.failed_canary(),
            objects=self.default_objects(state=state_object(**steady)),
            app_pods={"jellyfin": [pod("jellyfin", "jellyfin-main-1", "home-cp-1")]},
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual([write for write in stub.writes if write[0] == "DELETE"], [])

    def test_a_bootstrap_run_moves_the_mode_and_deletes_nothing(self):
        """No ledger and no mode objects: this run declares cpu from ONE raw sample, so it may
        create the mode objects and must NOT force-delete anything — however wedged the pods look.

        The declaring-sample deletion (decision 8) needs evidence the debounce collected; a first
        run has none, and a fresh cluster is the worst possible moment to discover that.
        """
        proc, stub = self.run_judge(
            [node("home-cp-1", ready=False), *CPU_ONLY_NODES],
            self.failed_canary(),
            objects=self.default_objects(modes=False),
            app_pods={"jellyfin": [pod("jellyfin", "jellyfin-main-1", "home-cp-1")]},
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(len(stub.mode_writes()), 2, stub.writes)
        self.assertEqual([write for write in stub.writes if write[0] == "DELETE"], [])
        self.assertNotIn("gpu_mode_forced_delete{", "\n".join(stub.pushes))
        self.assertNotIn("FORCED DELETE", proc.stderr)

    def test_every_read_happens_before_the_first_write(self):
        """Decision 13's read-then-act, asserted on the traffic rather than trusted.

        The force-delete needs each app's pod list, and it is the LAST read a run makes. Gathering
        it after the ledger and the mode objects have been written would put a 403 there on the far
        side of a partial write (and, on earlier code, of the deletions themselves) — a blind run
        that had already moved both apps. Ordering is the contract, so the order is what this test
        reads: no GET may follow any write.
        """
        streak_one = self.mod_ledger(mode="gpu", since=SINCE, samples=2, streak_unusable=1)
        proc, stub = self.run_judge(
            [node("home-cp-1", ready=False), *CPU_ONLY_NODES],
            self.failed_canary(),
            objects=self.default_objects(state=state_object(**streak_one)),
            app_pods={"jellyfin": [pod("jellyfin", "jellyfin-main-1", "home-cp-1")]},
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertTrue([write for write in stub.writes if write[0] == "DELETE"], "this run must delete")
        # Both app pod lists were read: the deletion is planned from reads, not from a live list
        # taken mid-write.
        for app in APPS:
            self.assertIn(("GET", f"/api/v1/namespaces/{app}/pods"), stub.traffic)
        methods = [method for method, _ in stub.traffic]
        first_write = next(index for index, method in enumerate(methods) if method != "GET")
        self.assertNotIn("GET", methods[first_write:], f"a read followed a write: {stub.traffic}")

    def test_a_missing_plural_object_writes_nothing(self):
        """Blindness at the source: without the git-declared forms there is no body to copy, and
        writing an empty one would degrade both apps on evidence nobody has."""
        objects = self.default_objects()
        objects.pop(configmap_path("immich", "immich-gpu-modes"))
        proc, stub = self.run_judge([GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary(), objects=objects)

        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(stub.writes, [], stub.writes)
        self.assertIn("immich-gpu-modes", proc.stderr)
        self.assertIn("gpu_mode_blind 1", "\n".join(stub.pushes))

    def test_only_the_three_owned_objects_are_ever_written(self):
        """One writer, one object per app, plus the ledger — asserted over the RECORDED traffic of
        a run that writes everything it can."""
        streak_one = self.mod_ledger(mode="gpu", since=SINCE, samples=2, streak_unusable=1)
        proc, stub = self.run_judge(
            [node("home-cp-1", ready=False), *CPU_ONLY_NODES],
            self.failed_canary(),
            objects=self.default_objects(modes=False, state=state_object(**streak_one)),
            app_pods={"jellyfin": [pod("jellyfin", "jellyfin-main-1", "home-cp-1")]},
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        allowed = {GPU_MODE_CONFIGMAPS, STATE_PATH}
        for app in APPS:
            allowed.add(f"/api/v1/namespaces/{app}/configmaps")  # a create posts to the collection
            allowed.add(configmap_path(app, f"{app}-gpu-mode"))
        for method, path in stub.writes:
            if method == "DELETE":
                continue  # decision 8's own path, asserted separately
            self.assertIn(path, allowed, f"unexpected write {method} {path}")
            self.assertFalse(path.endswith("-gpu-modes"), "the plural object must never be written")
        self.assertEqual(sorted(stub.created), sorted({f"{app}-gpu-mode" for app in APPS}))
    def test_a_dry_run_writes_nothing_but_reports_what_it_would_do(self):
        """A laptop must never be a second writer for an object a CronJob owns."""
        proc, stub = self.run_judge(
            [GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary(), objects=self.default_objects(modes=False), write=False
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stub.writes, [])
        self.assertIn("dry run", proc.stderr)
        self.assertIn("jellyfin=created", proc.stdout)

    def test_the_lock_command_moves_the_app_and_not_just_its_label(self):
        """`mise run gpu-mode -- cpu|gpu|auto` (decision 6) — and it MOVES the apps.

        The lock writes the form's BODY as well as the four annotations. Annotations alone left
        `values.yaml` on the GPU form while the annotation, `gpu_mode` and GPUModeDegraded all said
        `cpu`: a mail claiming a form no pod was running. `samples=0` still records that no sample
        supports a human's decision, and `auto` clears the reason only — the body then follows the
        verdict on the next run, which is the convergence the release exists for.
        """
        proc, stub = self.run_judge(
            [GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary(), argv=["cpu"], write=False
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LOCK", proc.stdout)
        locked = stub.object("jellyfin", "jellyfin-gpu-mode")
        annotations = locked["metadata"]["annotations"]
        self.assertEqual(
            (annotations["reason"], annotations["verdict"], annotations["samples"]), ("manual", "cpu", "0")
        )
        self.assertEqual(
            locked["data"]["values.yaml"],
            git_forms("jellyfin")["data"]["cpu.yaml"],
            "the lock must write the body it locks, or the gauge describes a form nothing runs",
        )
        self.assertEqual(
            stub.object("immich", "immich-gpu-mode")["data"]["values.yaml"],
            git_forms("immich")["data"]["cpu.yaml"],
        )

        # … and the other direction writes the GPU body, not just the word.
        pinned = self.run_cli(stub, write=False, argv=["gpu"])
        self.assertEqual(pinned.returncode, 0, pinned.stderr)
        self.assertEqual(
            stub.object("immich", "immich-gpu-mode")["data"]["values.yaml"],
            git_forms("immich")["data"]["gpu.yaml"],
        )
        self.assertIn("nvidia.com/gpu", stub.object("immich", "immich-gpu-mode")["data"]["values.yaml"])

        released = self.run_cli(stub, write=False, argv=["auto"])
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertIn("release", released.stdout)
        released_object = stub.object("jellyfin", "jellyfin-gpu-mode")
        self.assertEqual(released_object["metadata"]["annotations"]["reason"], "auto")
        self.assertEqual(
            released_object["data"]["values.yaml"],
            git_forms("jellyfin")["data"]["gpu.yaml"],
            "`auto` releases the lock and nothing else: the next run converges the body",
        )

    def test_a_lock_whose_forms_cannot_be_read_writes_nothing_at_all(self):
        """A lock you cannot make true is worse than no lock (decision 6).

        Without the plural object there is no body, so the command must refuse LOUDLY and write
        neither app: half a lock (one app moved, one not) or a lock whose annotation says cpu over
        the GPU body are both states that describe something no pod is running.
        """
        objects = self.default_objects()
        objects.pop(configmap_path("immich", "immich-gpu-modes"))
        proc, stub = self.run_judge(
            [GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary(), objects=objects, argv=["cpu"], write=False
        )

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("immich-gpu-modes", proc.stderr)
        self.assertIn("NOTHING was written", proc.stderr)
        self.assertEqual(stub.writes, [], f"a refused lock must write nothing: {stub.writes}")
        self.assertEqual(
            stub.object("jellyfin", "jellyfin-gpu-mode")["metadata"]["annotations"]["reason"],
            "auto",
            "the other app must not be half-locked",
        )

    def test_the_lock_command_fails_loudly_when_no_object_exists(self):
        """Nothing has written a mode object yet: there is nothing to lock, and pretending
        otherwise would leave a human believing the mode is held."""
        proc, _ = self.run_judge(
            [GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary(), objects=self.default_objects(modes=False), argv=["gpu"], write=False
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("no mode object", proc.stderr)

    def mod_ledger(self, **fields):
        """A ledger as a fixture: the same shape the state ConfigMap holds."""
        ledger = {"mode": None, "since": None, "samples": 0, "cleanup_since": None}
        ledger.update({"streak_usable": 0, "usable_since": 0.0, "streak_unusable": 0})
        ledger.update(fields)
        return ledger


# ── Seam 5: the manifests and the RBAC surface ────────────────────────────


def component_docs(name):
    with open(os.path.join(COMPONENT, name), encoding="utf-8") as fh:
        return list(yaml.safe_load_all(fh))


def first_doc(name):
    return next(doc for doc in component_docs(name) if doc)


GPU_RESOURCE = "nvidia.com/gpu"


def first_yaml(path):
    """The first document of a repo manifest (house convention: one document, leading `---`)."""
    with open(path, encoding="utf-8") as fh:
        return next(doc for doc in yaml.safe_load_all(fh) if doc)


def gpu_limit_paths(node, path="") -> list:
    """Every place in a parsed values tree that declares a `nvidia.com/gpu` key.

    A parsed tree, not the file's text: the HelmReleases mention the resource in prose comments
    precisely to explain that it must NOT be here, and a text match would fail on its own advice.
    """
    hits = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == GPU_RESOURCE:
                hits.append(f"{path}.{key}")
            else:
                hits.extend(gpu_limit_paths(value, f"{path}.{key}"))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            hits.extend(gpu_limit_paths(value, f"{path}[{index}]"))
    return hits


class Manifests(unittest.TestCase):
    """The component's constraints, asserted where they live — in the YAML, before a cluster."""

    def test_the_canary_bounds_its_own_failure(self):
        """Decision 14: Pending becomes ONE failed Job, and two runs never overlap. Without all
        three of these, a dead GPU device turns into a growing pile of Pending canary pods — the
        exact shape the decision names."""
        cronjob = first_doc("canary.yaml")
        spec = cronjob["spec"]
        self.assertEqual(cronjob["kind"], "CronJob")
        self.assertEqual(spec["concurrencyPolicy"], "Forbid")
        job_spec = spec["jobTemplate"]["spec"]
        self.assertEqual(job_spec["backoffLimit"], 0, "a retry is the next minute, not a backoff")
        self.assertLessEqual(job_spec["activeDeadlineSeconds"], 120, "Pending must die inside two minutes")
        self.assertIn("ttlSecondsAfterFinished", job_spec)
        self.assertLessEqual(spec["successfulJobsHistoryLimit"], 2)
        self.assertLessEqual(spec["failedJobsHistoryLimit"], 2)

    def test_the_canary_is_a_real_kernel_on_the_gpu_node(self):
        """`docs/gpu.md`: "a manifest that answers 200 proves nothing". The canary must request
        the resource (that is what pins it), be pinned to the node GFD labelled from the real
        device list, and run the GPU Operator's own vectorAdd — a real CUDA kernel, not a device
        listing."""
        pod_spec = first_doc("canary.yaml")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]
        self.assertEqual(container["resources"]["limits"]["nvidia.com/gpu"], 1)
        self.assertTrue(
            any("vectorAdd" in str(part) for part in (container.get("command") or []) + (container.get("args") or []))
        )
        terms = pod_spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
        keys = [expr["key"] for term in terms for expr in term["matchExpressions"]]
        self.assertIn("nvidia.com/gpu.present", keys)

    def test_the_judge_bounds_its_history(self):
        """A degraded cluster fails this Job every minute. Keeping history small is what stops
        that from becoming a per-minute pile of pods in the namespace."""
        spec = first_doc("cronjob.yaml")["spec"]
        self.assertEqual(spec["schedule"], "* * * * *")
        self.assertEqual(spec["concurrencyPolicy"], "Forbid")
        self.assertLessEqual(spec["successfulJobsHistoryLimit"], 2)
        self.assertLessEqual(spec["failedJobsHistoryLimit"], 2)

    def test_a_failed_run_stops_paging_once_it_is_reaped(self):
        """KubeJobFailed's window is the failed Job's own lifetime (`for: 15m` since the chart's
        rule sync; it had none when this was measured): the last failures of a recovered incident
        page until something removes them. A TTL is that something — without one, the two
        2026-11-19 disk-pressure verdicts held the alert for 31 h on a healthy cluster. Silence is
        NOT the answer here (unlike the freeze watchdog, whose Job fails by design): on this
        component a failed run IS the verdict, so the page is the point."""
        job_spec = first_doc("cronjob.yaml")["spec"]["jobTemplate"]["spec"]
        self.assertIn("ttlSecondsAfterFinished", job_spec, "a failed Job must age out; the alert cannot")
        self.assertLessEqual(job_spec["ttlSecondsAfterFinished"], 3600)

    def test_the_cronjob_is_the_writer(self):
        """`--write` is spelled in the manifest, not defaulted in the script: the pod is the one
        place allowed to move an app's form, and the flag is what says so."""
        container = first_doc("cronjob.yaml")["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("--once", container["command"])
        self.assertIn("--write", container["command"])
        self.assertEqual(
            first_doc("cronjob.yaml")["spec"]["jobTemplate"]["spec"]["template"]["spec"]["serviceAccountName"],
            NAMESPACE,
        )

    def test_nothing_here_declares_a_configmap(self):
        """Still true in #288, and now for a sharper reason: the ledger (`gpu-mode-state`) and the
        per-app mode ConfigMaps are RUNTIME objects. A manifest for any of them would give Flux a
        second writer — and a prune step would delete the CronJob's state. The one ConfigMap this
        component owns is its own program, generated from gpu-mode.py by kustomize."""
        declared = []
        for name in sorted(os.listdir(COMPONENT)):
            if not name.endswith((".yaml", ".yml")) or name == "kustomization.yaml":
                continue
            for doc in component_docs(name):
                if doc and doc.get("kind") == "ConfigMap":
                    declared.append((name, doc["metadata"]["name"]))
        self.assertEqual(declared, [], "no ConfigMap may be declared in this component")

    def test_the_generated_program_configmap_is_namespaced(self):
        """The #276 lesson: without a per-generator `namespace:`, the ConfigMap ships with none
        and Flux's server-side apply rejects it — invisible to an offline dry run."""
        docs = first_doc("kustomization.yaml")
        generators = docs.get("configMapGenerator") or []
        self.assertEqual(len(generators), 1)
        self.assertEqual(generators[0]["namespace"], NAMESPACE)
        self.assertEqual(generators[0]["files"], ["gpu-mode.py"])

    def test_the_alert_surface_is_exactly_three_alertnames(self):
        """Decision 12, as YAML — and the surface is deliberately small (AGENTS' review D5).

        Two rules here, one in `vmrule.yaml` (GPUModeBlind): the transition, the persistence
        escalation, and blindness. The transition is a LEVEL per app, so one round trip is TWO
        firing and TWO resolved mails (alertmanager groups by alertname/namespace/severity) — not
        one. The two questions the review removed as alertnames are still answered, by the gauges
        `gpu_mode_manual` and `gpu_mode_forced_delete` and the `FORCED DELETE` log line, which is
        what `docs/gpu.md`'s runbook reads: both describe something a human just did or knowingly
        caused, and a mailbox is the slowest way to answer either. A removed alertname coming back
        has to argue with this test.
        """
        rules = {rule["alert"]: rule for rule in first_doc("vmrule-mode.yaml")["spec"]["groups"][0]["rules"]}
        self.assertEqual(set(rules), {"GPUModeDegraded", "GPUModeCPUPersists"})
        self.assertEqual(rules["GPUModeDegraded"]["expr"], "gpu_mode == 0")
        self.assertEqual(rules["GPUModeDegraded"]["for"], "2m")
        self.assertEqual(rules["GPUModeCPUPersists"]["expr"], "gpu_mode == 0")
        self.assertEqual(rules["GPUModeCPUPersists"]["for"], "30m")
        for rule in rules.values():
            self.assertIn(rule["labels"]["severity"], ("warning", "critical", "info"))

        blind = {rule["alert"] for rule in first_doc("vmrule.yaml")["spec"]["groups"][0]["rules"]}
        self.assertEqual(blind, {"GPUModeBlind"}, "blindness is the one rule that reads the verdict")

    def test_no_app_carries_the_gpu_pin_in_inline_values(self):
        """#287's acceptance criterion, asserted where a regression would enter git (review D4).

        `nvidia.com/gpu` must appear in exactly one place per app: the `gpu.yaml` body of
        `apps/<app>/gpu-modes.yaml`. Inline `spec.values` merge LAST and cannot be overridden or
        deleted, so a pin written there would follow the app into the CPU form and silently pin it
        back to cp-1 — the one failure the whole seam exists to prevent, and one that a schema
        check cannot see (it is a perfectly valid resource limit).
        """
        offenders = []
        for app in sorted(os.listdir(os.path.join(REPO, "apps"))):
            path = os.path.join(REPO, "apps", app, "helmrelease.yaml")
            if not os.path.exists(path):
                continue
            inline = (first_yaml(path).get("spec") or {}).get("values")
            for hit in gpu_limit_paths(inline):
                offenders.append(f"apps/{app}/helmrelease.yaml spec.values{hit}")
        self.assertEqual(offenders, [], f"the GPU pin may only live in gpu-modes.yaml: {offenders}")

    def test_every_app_with_a_gpu_form_reads_it_back_through_its_singular_object(self):
        """The other half of #287's acceptance (review D4): the forms are useless without the ref.

        For every app whose git forms declare an `nvidia.com/gpu` limit: `gpu-modes.yaml` exists
        as a ConfigMap named `<app>-gpu-modes`, and the HelmRelease carries `spec.valuesFrom` →
        ConfigMap `<app>-gpu-mode` (SINGULAR) with `valuesKey: values.yaml` and `optional: true`.
        `optional` is load-bearing rather than defensive (ADR-0035 D2): before the writer has run,
        absent must mean the CPU form, not a reconcile error. The set is also asserted equal to
        `APPS`, so a third GPU consumer cannot arrive with forms and no writer row (decision 11).
        """
        declared = []
        for app in sorted(os.listdir(os.path.join(REPO, "apps"))):
            forms_path = os.path.join(REPO, "apps", app, "gpu-modes.yaml")
            if not os.path.exists(forms_path):
                continue
            forms = first_yaml(forms_path)
            gpu_form = (forms.get("data") or {}).get("gpu.yaml") or ""
            if GPU_RESOURCE not in gpu_form:
                continue
            declared.append(app)
            self.assertEqual((forms.get("metadata") or {}).get("name"), f"{app}-gpu-modes")
            helmrelease = first_yaml(os.path.join(REPO, "apps", app, "helmrelease.yaml"))
            refs = (helmrelease.get("spec") or {}).get("valuesFrom") or []
            matching = [ref for ref in refs if ref.get("kind") == "ConfigMap" and ref.get("name") == f"{app}-gpu-mode"]
            self.assertEqual(len(matching), 1, f"apps/{app}/helmrelease.yaml must read {app}-gpu-mode: {refs}")
            self.assertEqual(matching[0].get("valuesKey"), "values.yaml")
            self.assertIs(matching[0].get("optional"), True, "absent must mean the CPU form")
            self.assertFalse(
                [ref for ref in refs if ref.get("name") == f"{app}-gpu-modes"],
                "the plural object is the source of both bodies, never a value source itself",
            )
        self.assertEqual(sorted(declared), sorted(APPS), f"a GPU consumer with no writer row: {declared}")

    def test_the_alert_route_is_the_existing_one(self):
        """No second notifier, no new webhook: the only delivery path in this repo is vmalert →
        VMAlertmanager → email, and the component's own manifests contain no receiver at all."""
        for name in ("vmrule.yaml", "vmrule-mode.yaml"):
            with open(os.path.join(COMPONENT, name), encoding="utf-8") as fh:
                text = fh.read()
            self.assertNotIn("apiVersion: v1\nkind: Secret", text)
            self.assertNotIn("receivers:", text, "the alertmanager route lives in monitoring, not here")
            self.assertNotIn("httproute", text.lower())

    def test_every_app_the_writer_moves_has_the_two_git_declared_forms(self):
        """The writer's APPS tuple is hand-wired (decision 11) and its bodies come from git: this
        is the assertion that the two lists are still the same list."""
        mod = load_module()
        self.assertEqual(tuple(target.app for target in mod.APPS), APPS)
        for app in APPS:
            forms = git_forms(app)
            self.assertEqual(forms["kind"], "ConfigMap")
            self.assertEqual(forms["metadata"]["name"], f"{app}-gpu-modes")
            self.assertEqual(forms["metadata"]["namespace"], app)
            self.assertEqual(sorted(forms["data"]), ["cpu.yaml", "gpu.yaml"])

    def test_the_singular_mode_object_is_declared_nowhere_in_git(self):
        """#287's promise, enforced: a manifest for `<app>-gpu-mode` would give the object two
        writers (Flux and this CronJob) and let a prune step delete the CronJob's copy."""
        offenders = []
        for app in APPS:
            for name in sorted(os.listdir(os.path.join(REPO, "apps", app))):
                if not name.endswith(".yaml"):
                    continue
                with open(os.path.join(REPO, "apps", app, name), encoding="utf-8") as fh:
                    for doc in yaml.safe_load_all(fh):
                        if not doc or doc.get("kind") != "ConfigMap":
                            continue
                        if (doc.get("metadata") or {}).get("name") == f"{app}-gpu-mode":
                            offenders.append(f"apps/{app}/{name}")
        self.assertEqual(offenders, [], f"the singular mode object must never enter git: {offenders}")


class RbacSurface(unittest.TestCase):
    """The widened surface of #288, asserted verb by verb — the tripwire #286 left on purpose.

    #286 pinned this class with the sentence "widening it later is a decision someone has to make
    on purpose". #288 IS that decision, so the expectations below are new, and every line names
    the capability that bought the verb: the code uses it or the grant is not here.

    Two rules stay absolute: no `secrets` anywhere, and no verb outside
    {get, list, create, patch, delete} — the writer patches, never updates or deletes a ConfigMap.
    """

    def setUp(self):
        self.docs = [doc for doc in component_docs("rbac.yaml") if doc]
        self.rules = {}
        for doc in self.docs:
            if doc.get("kind") in ("Role", "ClusterRole"):
                key = (doc["kind"], (doc.get("metadata") or {}).get("namespace"), doc["metadata"]["name"])
                self.rules[key] = doc.get("rules") or []

    def grants(self, kind, namespace=None):
        """`{(resource, verb): set(resourceNames)}` for one Role/ClusterRole."""
        out = {}
        for rules in [rule_set for key, rule_set in self.rules.items() if key[0] == kind and key[1] == namespace]:
            for rule in rules:
                for resource in rule.get("resources") or []:
                    for verb in rule.get("verbs") or []:
                        out[(resource, verb)] = set(rule.get("resourceNames") or [])
        return out

    def test_the_cluster_wide_grant_is_still_only_reading_nodes(self):
        """Decision 1's three conjuncts, and decision 8's "which node is NotReady" — nothing else
        in this component needs a cluster-scoped verb, so nothing else is granted one."""
        self.assertEqual([key[0] for key in self.rules].count("ClusterRole"), 1)
        self.assertEqual(
            {key[1] for key in self.rules if key[0] == "Role"}, {NAMESPACE, *APPS}
        )
        self.assertEqual(
            self.grants("ClusterRole"), {("nodes", "get"): set(), ("nodes", "list"): set()}
        )

    def test_the_ledger_is_get_patch_narrowed_to_its_own_name(self):
        """Decision 2's durable state: `gpu-mode-state` in this namespace, named in the rule, plus
        the one `create` Kubernetes cannot narrow (the name is not in the request URL)."""
        grants = self.grants("Role", NAMESPACE)
        self.assertEqual(grants[("configmaps", "get")], {"gpu-mode-state"})
        self.assertEqual(grants[("configmaps", "patch")], {"gpu-mode-state"})
        self.assertEqual(grants[("configmaps", "create")], set(), "create cannot be narrowed")
        # The canary's own reads, unchanged from #286.
        self.assertEqual(grants[("jobs", "get")], set())
        self.assertEqual(grants[("jobs", "list")], set())
        self.assertEqual(grants[("pods", "get")], set())
        self.assertEqual(grants[("pods", "list")], set())

    def test_each_app_namespace_grants_exactly_the_form_objects_and_its_pods(self):
        """One Role per app namespace, because resourceNames are per app: read the two objects it
        knows about, patch only the singular one, create it once, and list/delete its pods for
        decision 8. A namespace holds one app, so "pods in jellyfin" IS "jellyfin's pods"."""
        self.assertEqual({key[1] for key in self.rules if key[0] == "Role"}, {NAMESPACE, *APPS})
        for app in APPS:
            grants = self.grants("Role", app)
            self.assertEqual(grants[("configmaps", "get")], {f"{app}-gpu-modes", f"{app}-gpu-mode"})
            self.assertEqual(grants[("configmaps", "patch")], {f"{app}-gpu-mode"})
            self.assertEqual(grants[("configmaps", "create")], set(), "create cannot be narrowed")
            self.assertEqual(grants[("pods", "list")], set())
            self.assertEqual(grants[("pods", "delete")], set())

    def test_no_verb_beyond_what_the_writer_uses(self):
        verbs = {verb for rules in self.rules.values() for rule in rules for verb in rule.get("verbs") or []}
        self.assertLessEqual(verbs, {"get", "list", "create", "patch", "delete"}, f"unexpected verbs: {sorted(verbs)}")
        resources = {resource for rules in self.rules.values() for rule in rules for resource in rule.get("resources") or []}
        self.assertNotIn("secrets", resources)
        # Nothing is ever updated (patch is the writer's verb) and no ConfigMap is ever deleted.
        for namespace in (NAMESPACE, *APPS):
            grants = self.grants("Role", namespace)
            self.assertNotIn(("configmaps", "update"), grants)
            self.assertNotIn(("configmaps", "delete"), grants)
        # The plural `*-gpu-modes` object is read-only, everywhere.
        for app in APPS:
            patchable = self.grants("Role", app)[("configmaps", "patch")]
            self.assertNotIn(f"{app}-gpu-modes", patchable, "git owns the plural object")

    def test_pod_deletion_exists_only_where_the_cleanup_may_act(self):
        """Decision 8's verb, confined: no pod may be deleted outside the two app namespaces, and
        nothing in this component deletes a pod of the canary or of itself."""
        deleting = {
            key[1]
            for key, rules in self.rules.items()
            if key[0] == "Role"
            for rule in rules
            if "delete" in (rule.get("verbs") or []) and "pods" in (rule.get("resources") or [])
        }
        self.assertEqual(deleting, set(APPS))

    def test_the_service_account_is_declared_and_bound_everywhere(self):
        kinds = {}
        for doc in self.docs:
            kinds.setdefault(doc["kind"], []).append(doc)
        self.assertEqual(kinds["ServiceAccount"][0]["metadata"]["name"], NAMESPACE)
        bound = {doc["metadata"]["namespace"] for doc in kinds["RoleBinding"]}
        self.assertEqual(bound, {NAMESPACE, *APPS}, "every Role needs its binding")
        for binding in kinds["RoleBinding"]:
            self.assertEqual(binding["roleRef"]["kind"], "Role")
            self.assertEqual(binding["subjects"][0]["namespace"], NAMESPACE)
        # The judge's pod is what runs as it.
        pod_spec = first_doc("cronjob.yaml")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.assertEqual(pod_spec["serviceAccountName"], NAMESPACE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
