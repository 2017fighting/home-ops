#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Tests for the GPU availability verdict (infrastructure/gpu-mode/, spec #285, ticket #286).

Four seams, all offline — the same posture as scripts/tests/test_pve_freeze_watchdog.py, whose
header states the family's rule: a live run proves the day it ran, while these pin the surface a
live run can never keep honest on its own.

SEAM 1 — THE VERDICT, AS PURE LOGIC. Decision 1 of #285 is one sentence ("a node is Ready ∧
allocatable[nvidia.com/gpu] > 0 ∧ not cordoned ∧ the latest CUDA canary succeeded") and every
word of it is load-bearing, because each extra conjunct is a recorded failure: `Ready` alone
misses the #175 freeze (the node object survives with a stale allocatable), `allocatable` alone
misses the P4 that fell off the bus while the device plugin kept reporting it healthy (fact 4 of
#285), and the canary alone cannot say whether anything can be *scheduled* on. So the judgement
is tested as a function of recorded node/canary shapes — the five the ticket names (healthy
GPU node, cordoned, NotReady-with-stale-allocatable, Ready-with-allocatable-0, canary-failed)
plus the neighbours that must NOT read as available (a Pending canary, a stale success, a Job
still in flight).

SEAM 2 — THE CLI CONTRACT, AGAINST A STUBBED KUBERNETES API. The component's public interface is
the audit family's three-code contract (0 healthy / 1 degraded / 2 could not look), the single OK
line on stdout, and the pushed gauges. The stub is an in-process http.server speaking the three
List shapes the verdict reads, reached the same way the real apiserver is reached in-cluster
(KUBERNETES_API_URL + a bearer token) — so the script cannot tell it from the real thing. It also
records every non-GET request: "writes nothing" is a contract, not a promise (this ticket may not
create the `<app>-gpu-mode` ConfigMap that #288 will make the apps consume).

It additionally pins the OTHER transport, because the ticket's acceptance is "`mise run gpu-mode`
produces the same verdict as the in-cluster run": locally the script reads through `kubectl get
--raw <api-path>`, i.e. the very same API path, and that is asserted with a stubbed kubectl.

SEAM 3 — THE MANIFESTS BOUND THEIR OWN FAILURE. #286's hard constraints live in the YAML: the
canary turns "cannot prove" into ONE failed Job (activeDeadlineSeconds + ttlSecondsAfterFinished
+ concurrencyPolicy: Forbid), both CronJobs keep history small (a per-minute failure must not
pile up pods), and nothing in this directory declares a ConfigMap — the only one is the program,
generated from gpu-mode.py and mounted into this component's own pod.

DELIBERATELY OUT OF SCOPE: whether `vectorAdd` really runs on this P4 — no offline test can pull
an image, and #286's delivery step 1 is exactly the dry period in which that gets answered; the
debounce ledger, the mode ConfigMap, the pod deletion and the notifications (write path, #288);
and whether the pushed series reach VMSingle (that is the live-cluster checklist in the ticket).

Usage: uv run --script scripts/tests/test_gpu_mode.py   (also in validate.sh)
"""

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

NOW = 1_795_000_000.0


def load_module():
    """The judge as a module, for the pure-logic seam.

    importlib rather than a package import: the script lives in its component directory (one
    source of truth, mounted into the pod by configMapGenerator), which is not a package and
    must not become one — Flux builds that directory.
    """
    spec = importlib.util.spec_from_file_location("gpu_mode", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── Recorded shapes ────────────────────────────────────────────────────────
#
# Node objects in the shape the apiserver serves (recorded from the live cluster, trimmed to the
# fields the verdict reads). home-cp-1 is the GPU node: label nvidia.com/gpu.present=true (GFD,
# set from the real device list), allocatable nvidia.com/gpu=4 (time-slicing ×4 on the one P4),
# no taints. cp-0/cp-2 carry NO nvidia.com/gpu key at all — which is what kubelet does when the
# resource disappears (`delete`, not 0), and the reason `int(raw)` in the script must treat a
# missing key as 0 rather than as an error.


def node(name, *, ready=True, cordoned=False, allocatable="4"):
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
        "spec": {},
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
        self.assertIn("900", result.detail.replace("s", ""))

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
        self.assertEqual(verdict.mode, "gpu")
        self.assertEqual(verdict.node, "home-cp-1")
        self.assertEqual(verdict.allocatable, 4)

    def test_a_cordoned_node_is_cpu(self):
        verdict = self.mod.judge(self.nodes(node("home-cp-1", cordoned=True)), self.gpu_ok)
        self.assertEqual(verdict.mode, "cpu")
        self.assertIn("cordoned", verdict.reason)

    def test_not_ready_with_stale_allocatable_is_cpu(self):
        verdict = self.mod.judge(self.nodes(node("home-cp-1", ready=False)), self.gpu_ok)
        self.assertEqual(verdict.mode, "cpu")
        self.assertIn("Ready", verdict.reason)

    def test_ready_with_allocatable_zero_is_cpu(self):
        verdict = self.mod.judge(self.nodes(node("home-cp-1", allocatable="0")), self.gpu_ok)
        self.assertEqual(verdict.mode, "cpu")
        self.assertIn("allocatable", verdict.reason)

    def test_a_failed_canary_is_cpu_even_though_the_node_claims_four(self):
        """Fact 4's branch, the entire reason decision 14 exists: allocatable still says 4 (the
        device plugin keeps reporting its devices healthy while its process lives) and nothing
        can actually allocate. The canary is the only witness, so its failure decides."""
        verdict = self.mod.judge(self.nodes(GPU_NODE, *CPU_ONLY_NODES), self.gpu_failed)
        self.assertEqual(verdict.mode, "cpu")
        self.assertEqual(verdict.node, "home-cp-1")
        self.assertIn("canary", verdict.reason)

    def test_an_unproven_canary_is_cpu_and_says_so(self):
        unproven = self.mod.CanaryResult("unproven", None, None, "no canary Job exists yet")
        verdict = self.mod.judge(self.nodes(GPU_NODE), unproven)
        self.assertEqual(verdict.mode, "cpu")
        self.assertIn("did not prove", verdict.reason)

    def test_a_good_canary_alone_is_not_availability(self):
        """The other half of the AND: a Job that succeeded a minute ago says a GPU existed then;
        nothing about whether one can be scheduled now."""
        verdict = self.mod.judge(self.nodes(*CPU_ONLY_NODES), self.gpu_ok)
        self.assertEqual(verdict.mode, "cpu")
        self.assertIsNone(verdict.node)


# ── Seam 2: the CLI contract, against a stubbed Kubernetes API ────────────


def list_envelope(items):
    return {"apiVersion": "v1", "kind": "List", "items": list(items)}


class StubCluster:
    """A one-case apiserver: serves the three Lists, records pushes and writes.

    Deliberately not forgiving (the kubectl-stub precedent): a path the case did not provide is a
    500, not an empty list. A silent empty list would let a new or mistyped read pass as "no
    objects", which for this component reads as "no GPU" — a wrong answer, not a missing one.
    """

    def __init__(self, nodes, jobs, pods=(), import_ok=True, broken=()):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's contract
                path = self.path.split("?", 1)[0]
                if path in broken:
                    self._send(403, json.dumps({"kind": "Status", "message": "forbidden"}).encode())
                    return
                routes = {
                    NODES_PATH: nodes,
                    JOBS_PATH: jobs,
                    PODS_PATH: pods,
                }
                if path not in routes:
                    self._send(500, json.dumps({"kind": "Status", "message": f"no fixture for {path}"}).encode())
                    return
                self._send(200, json.dumps(list_envelope(routes[path])).encode())

            def do_POST(self):  # noqa: N802 - the VMSingle import endpoint
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode()
                outer.pushes.append(self.path + "\n" + body)
                self._send(204 if import_ok else 503, b"")

            def _send(self, code, body):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        # Every non-GET that is not the metrics push is a WRITE against the cluster, which this
        # ticket may not do — recorded so the contract can assert the list is empty.
        self.pushes = []
        self.writes = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def pending_job(name, created_epoch):
    """A canary Job whose pod never scheduled — the shape a GPU-less cluster produces."""
    return job(name, created_epoch, active=1)


def pending_pod(name):
    return {
        "metadata": {"name": f"{name}-abcde", "labels": {"job-name": name}},
        "status": {"phase": "Pending"},
    }


class CliContract(unittest.TestCase):
    """The judge's public interface: the family's three codes, one OK line, the pushed gauges."""

    maxDiff = None

    def run_judge(
        self,
        nodes,
        jobs,
        pods=(),
        import_ok=True,
        push=True,
        broken=(),
        endpoint=None,
        extra_env=None,
        transport=None,
    ):
        stub = StubCluster(nodes, jobs, pods, import_ok=import_ok, broken=broken)
        self.addCleanup(stub.stop)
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
        argv = ["python3", SCRIPT, "--once"]
        if transport:
            argv += ["--transport", transport]
        proc = subprocess.run(argv, capture_output=True, text=True, env=env, cwd=REPO, check=False, timeout=90)
        return proc, stub

    def healthy_canary(self):
        return [job("gpu-cuda-canary-29173440", NOW - 41, succeeded=1)]

    def test_a_healthy_cluster_exits_zero_with_one_line_naming_node_and_count(self):
        proc, stub = self.run_judge([GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary())

        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, proc.stdout)
        # The acceptance criterion, verbatim: the verdict, the node and the allocatable count.
        self.assertTrue(lines[0].startswith("gpu-mode: OK"), proc.stdout)
        self.assertIn("verdict=gpu", lines[0])
        self.assertIn("node=home-cp-1", lines[0])
        self.assertIn("allocatable=4", lines[0])
        self.assertEqual(stub.writes, [])

    def test_the_push_carries_availability_canary_and_blind_gauges(self):
        proc, stub = self.run_judge([GPU_NODE, *CPU_ONLY_NODES], self.healthy_canary())

        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = "\n".join(stub.pushes)
        self.assertIn("gpu_available 1", body)
        self.assertIn("gpu_canary_succeeded 1", body)
        self.assertIn("gpu_mode_blind 0", body)
        # The number that lies (fact 4) is published beside the proof, per node, so a dashboard
        # can show allocatable=4 with canary=0 — the contradiction is the signal.
        self.assertIn('gpu_node_allocatable{node="home-cp-1"} 4', body)
        self.assertIn('gpu_node_allocatable{node="home-cp-0"} 0', body)
        self.assertIn('gpu_node_usable{node="home-cp-0"} 0', body)
        self.assertIn('gpu_node_usable{node="home-cp-1"} 1', body)

    def test_a_failing_canary_exits_one_and_keeps_stdout_clean(self):
        proc, stub = self.run_judge(
            [GPU_NODE, *CPU_ONLY_NODES],
            [job("gpu-cuda-canary-29173441", NOW - 30, failed=1, reason="DeadlineExceeded")],
        )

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

    def test_an_unreadable_cluster_exits_two_and_pushes_only_blind(self):
        proc, stub = self.run_judge([GPU_NODE], self.healthy_canary(), broken=(NODES_PATH,))

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "", "could-not-look must never print OK")
        self.assertTrue(proc.stderr.startswith("gpu-mode: "), proc.stderr)
        body = "\n".join(stub.pushes)
        self.assertIn("gpu_mode_blind 1", body)
        # A blind run publishes NO verdict: a stale-looking gpu_available would be a claim about
        # a cluster nobody looked at.
        self.assertNotIn("gpu_available", body)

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
        """`mise run gpu-mode` must produce the same verdict as the pod. It does that by reading
        `kubectl get --raw <path>` — the identical API paths the in-cluster transport fetches —
        so the recorded invocations are asserted, not just the exit code."""
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            stub_kubectl = os.path.join(tmp, "kubectl")
            fixtures = {
                NODES_PATH: list_envelope([GPU_NODE, *CPU_ONLY_NODES]),
                JOBS_PATH: list_envelope(self.healthy_canary()),
                PODS_PATH: list_envelope([]),
            }
            with open(os.path.join(tmp, "fixtures.json"), "w", encoding="utf-8") as fh:
                json.dump(fixtures, fh)
            with open(stub_kubectl, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/usr/bin/env python3\n"
                    "import json, os, sys\n"
                    f"with open({os.path.join(tmp, 'calls.log')!r}, 'a') as log:\n"
                    "    log.write(' '.join(sys.argv[1:]) + '\\n')\n"
                    f"with open({os.path.join(tmp, 'fixtures.json')!r}) as fh:\n"
                    "    fixtures = json.load(fh)\n"
                    "path = sys.argv[3]\n"
                    "if path not in fixtures:\n"
                    "    sys.exit(1)\n"
                    "print(json.dumps(fixtures[path]))\n"
                )
            os.chmod(stub_kubectl, 0o755)
            proc, _ = self.run_judge(
                [GPU_NODE],
                self.healthy_canary(),
                push=False,
                extra_env={"GPU_MODE_KUBECTL": stub_kubectl, "KUBERNETES_API_URL": ""},
                transport="kubectl",
            )
            log_path = os.path.join(tmp, "calls.log")
            if os.path.exists(log_path):
                with open(log_path, encoding="utf-8") as fh:
                    calls = fh.read().splitlines()

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("verdict=gpu", proc.stdout)
        self.assertIn(f"get --raw {NODES_PATH}", calls)
        self.assertIn(f"get --raw {JOBS_PATH}", calls)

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


# ── Seam 3: the manifests bound their own failure ─────────────────────────


def component_docs(name):
    with open(os.path.join(COMPONENT, name), encoding="utf-8") as fh:
        return list(yaml.safe_load_all(fh))


def first_doc(name):
    return next(doc for doc in component_docs(name) if doc)


class Manifests(unittest.TestCase):
    """#286's constraints, asserted where they live — in the YAML, before a cluster sees it."""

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
        pod = first_doc("canary.yaml")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        container = pod["containers"][0]
        self.assertEqual(container["resources"]["limits"]["nvidia.com/gpu"], 1)
        self.assertTrue(
            any("vectorAdd" in str(part) for part in (container.get("command") or []) + (container.get("args") or []))
        )
        terms = pod["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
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

    def test_nothing_here_declares_a_configmap(self):
        """The hard constraint of #286: this component publishes a verdict, it does not write the
        `<app>-gpu-mode` object any app consumes (that is #288). The one ConfigMap this component
        owns is its own program, generated from gpu-mode.py by kustomize."""
        declared = []
        for name in sorted(os.listdir(COMPONENT)):
            if not name.endswith((".yaml", ".yml")) or name == "kustomization.yaml":
                continue
            for doc in component_docs(name):
                if doc and doc.get("kind") == "ConfigMap":
                    declared.append((name, doc["metadata"]["name"]))
        self.assertEqual(declared, [], "no ConfigMap may be declared in this component (#286)")

    def test_the_generated_program_configmap_is_namespaced(self):
        """The #276 lesson: without a per-generator `namespace:`, the ConfigMap ships with none
        and Flux's server-side apply rejects it — invisible to an offline dry run."""
        docs = first_doc("kustomization.yaml")
        generators = docs.get("configMapGenerator") or []
        self.assertEqual(len(generators), 1)
        self.assertEqual(generators[0]["namespace"], NAMESPACE)
        self.assertEqual(generators[0]["files"], ["gpu-mode.py"])


class RbacSurface(unittest.TestCase):
    """Read-only, by construction — the other half of "writes nothing".

    If the verb that would let this CronJob write `<app>-gpu-mode` is not granted, the write
    cannot happen even by a bug in the script. The rule is asserted rather than documented
    because #288 (the write path) will deliberately widen it, and that widening should have to
    edit this test and say why.
    """

    def setUp(self):
        self.docs = [doc for doc in component_docs("rbac.yaml") if doc]
        self.rules = []
        for doc in self.docs:
            if doc.get("kind") in ("Role", "ClusterRole"):
                for rule in doc.get("rules") or []:
                    self.rules.append((doc["kind"], rule))

    def test_every_granted_verb_is_a_read(self):
        verbs = {verb for _, rule in self.rules for verb in rule.get("verbs") or []}
        self.assertTrue(verbs)
        self.assertLessEqual(verbs, {"get", "list"}, f"non-read verbs granted: {sorted(verbs)}")

    def test_no_rule_names_configmaps_or_secrets(self):
        resources = {res for _, rule in self.rules for res in rule.get("resources") or []}
        self.assertNotIn("configmaps", resources)
        self.assertNotIn("secrets", resources)

    def test_nodes_are_cluster_scoped_and_jobs_and_pods_are_not(self):
        cluster = {
            res for kind, rule in self.rules if kind == "ClusterRole" for res in rule.get("resources") or []
        }
        namespaced = {res for kind, rule in self.rules if kind == "Role" for res in rule.get("resources") or []}
        self.assertEqual(cluster, {"nodes"})
        self.assertEqual(namespaced, {"jobs", "pods"})

    def test_the_service_account_is_declared_and_bound(self):
        kinds = {doc["kind"]: doc for doc in self.docs}
        self.assertEqual(kinds["ServiceAccount"]["metadata"]["name"], NAMESPACE)
        self.assertIn("RoleBinding", kinds)
        self.assertIn("ClusterRoleBinding", kinds)
        # The judge's pod is what runs as it.
        pod_spec = first_doc("cronjob.yaml")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.assertEqual(pod_spec["serviceAccountName"], NAMESPACE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
