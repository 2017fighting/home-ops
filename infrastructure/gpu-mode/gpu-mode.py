#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""GPU mode (spec #285): judge whether this cluster can run an `nvidia.com/gpu` pod, DEBOUNCE
the answer into a mode, and write that mode to the one object the two GPU apps read.

WHAT THIS ANSWERS. `jellyfin` (NVENC) and `immich`'s machine-learning (CUDA) pin themselves to
cp-1 BY the resource limit, so when cp-1 cannot offer the GPU they sit `Pending` and both
services are down for as long as cp-1 is (#217, `docs/gpu.md`). #286 built the verdict and
published it read-only; #287 gave each app two value forms behind a runtime ConfigMap
(`<app>-gpu-mode`, key `values.yaml`); this file is where the two meet. A sample says
"usable / not usable"; the debounce turns samples into a MODE; the writer puts the mode where
helm-controller is already looking.

THE VERDICT IS ONE SENTENCE WITH FOUR CONJUNCTS (decision 1 of #285), and each conjunct is a
failure this cluster has actually recorded:

  Ready ∧ allocatable[nvidia.com/gpu] > 0 ∧ not cordoned ∧ the latest CUDA canary succeeded

  - `Ready` alone is not enough: during the #175 guest freeze the node OBJECT survives, Ready
    eventually flips to False while `allocatable` keeps its old 4, and "the node says 4" would
    be an outage read as health.
  - `allocatable` alone is not enough — this is the conjunct that costs a whole extra object.
    kubelet zeroes `allocatable` when the device plugin reports unhealthy (keeping `capacity`
    for a 5-minute grace, and never evicting running pods), BUT the device plugin keeps
    reporting its devices healthy for as long as its process lives (fact 4 of #285,
    docs/research/gpu-on-demand-fallback/FINDINGS.md §4.5). In that branch `allocatable: 4` is
    true and permanent while nothing can allocate a device. That is why the CUDA canary exists:
    a real kernel either runs or it does not, and no amount of node metadata can argue with it.
  - `not cordoned` is the one conjunct that is a human decision rather than a failure: a
    cordoned node must not be reported as available, or a drain would be undone by a mode flip.
  - `no blocking taint` is not a fifth fact but the same question asked honestly: the cordon bit
    is only how a HUMAN says "do not schedule here". kubelet says it too, with taints —
    `node.kubernetes.io/disk-pressure` and friends — and a `NoSchedule` taint refuses the app pods
    exactly as a cordon does. #295: after a VM restart cp-1 came back tainted for six minutes, the
    writer kept calling it available (`Ready`, `allocatable=4`, not cordoned), and every GPU pod
    sat `Pending` with `1 node(s) had untolerated taint(s)`. The canary was the only conjunct that
    noticed. NoSchedule and NoExecute block; PreferNoSchedule does not, by definition.

WHY A CANARY AND NOT A PROBE. `docs/gpu.md` says it plainly ("a manifest that answers 200 proves
nothing"): the P4 that fell off the HOST bus still answered on the guest side. Only running a
kernel asks the device something it cannot fake, so the canary is the GPU Operator's own
`vectorAdd` sample — the same proof the operator accepts about itself.

BOTH DIRECTIONS ARE DEBOUNCED (decision 2), because ONE restart of a media server is a cost a
single odd sample must not be able to pay:
  - degrade  after DEGRADE_AFTER_SAMPLES (2) consecutive samples without a usable GPU — ≈2 min
    at the */1 schedule;
  - fail back only after the GPU has been CONTINUOUSLY usable for FAILBACK_SECONDS (600) — a
    20-second canary success must not put the apps back on a form they will lose again.
Everything else is "hold": the mode is a state with evidence behind it, never the last sample.

WHERE THE LEDGER LIVES, AND WHY THERE. The debounce is a state machine over samples, and a
CronJob pod is ephemeral — so the state has to be an object. It is ONE ConfigMap,
`gpu-mode-state` in this component's own namespace, key `state.json`:

  - NOT the app-facing objects. Their four annotations are the mode as the APPS understand it
    (decision 4), and a human is explicitly allowed to hand-edit them (that is what `-- gpu`
    and `-- cpu` do, and what the drift check exists to converge). A ledger living there would
    be reset by the very thing it must survive, and with two apps there would be two copies
    that have to agree.
  - NOT a PVC. The state is a handful of numbers; a volume plus a mount plus an init path is
    three more things that can fail before the judge can speak. A ConfigMap is already
    replicated by the apiserver and is readable with `kubectl -n gpu-mode get cm gpu-mode-state
    -o jsonpath='{.data.state\\.json}'`.
  - Losing it is SAFE, which is why no PVC is warranted: a missing/unparsable ledger is
    re-seeded from the mode objects (see seed_ledger), i.e. from the modes the apps are
    actually running, so the worst case is one debounce window starting over — never a mode
    flip. Corrupt state is treated as absent, not as a reason to stop: the alternative (a
    judge that refuses to speak because its own scratch file is odd) is worse than the extra
    window.
The ledger is written ONLY when it changes. In both steady states (mode=gpu and a usable GPU,
mode=cpu and none) the canonical form is all-zero streaks, so a quiet cluster produces zero
writes — no per-minute ConfigMap churn, and "the writer is idempotent" is a property a test can
assert rather than a hope.

THE WRITE PROTOCOL (decision 4). For each app in APPS:

  - read the PLURAL `apps/<app>/gpu-modes.yaml` object `<app>-gpu-modes` (git-declared,
    read-only here) and take the body of key `<mode>.yaml`;
  - write the SINGULAR `<app>-gpu-mode` in the app's own namespace with `data["values.yaml"]`
    set to that body VERBATIM, and exactly four annotations:
        verdict = gpu|cpu      reason = auto|manual     since = RFC3339     samples = <n>
    (state, as decision 4 spells it. `samples` is the evidence the declared mode rests on —
    2 for a degrade, the failback streak for a return, 1 for a first run, 0 when a mode was
    ADOPTED from what a human already wrote — and it is deliberately NOT a counter that ticks
    every run: an annotation that changed every minute would make every run a write.)
  - CPU FORM IS PRESENT-BUT-EMPTY. `data["values.yaml"] = ""` — an empty body parses to no
    values, so the override adds nothing and `nvidia.com/gpu` is simply absent (fact 3 of #285 is
    why it can only ever live in the override: inline `spec.values` merge last and cannot be
    deleted). The empty key is written rather than omitted so the mode stays legible in-cluster;
    a contract test pins both forms.
  - IDEMPOTENT. No write when the body and the four annotations already agree. A single odd
    sample changes nothing at all, and a second run of an established mode writes nothing.
  - DRIFT IS CONVERGED, LOUDLY. If the object's body or annotations disagree with the mode
    this run declared — a hand `kubectl edit`, an object left over from the seam ticket — the
    writer PATCHes it back and says so on stderr ("DRIFT ... converging"). A human who did
    NOT set `reason=manual` did not lock anything, so the controller's job is to make the
    cluster agree with the verdict again.
  - THE PLURAL OBJECT IS NEVER WRITTEN. One writer, one object per app; a manifest for the
    singular object must never exist in git either — the app dirs are plain Flux build roots, so a
    declaration there WOULD be applied, and it would give the object a second writer and let Flux
    prune the CronJob's copy (CONTEXT.md "Runtime Mode Object"; a contract test asserts none
    exists).

THE MANUAL LOCK (decision 6) — the one place a human may legitimately disagree.
`mise run gpu-mode -- gpu|cpu|auto` MOVES the apps, it does not relabel them: `gpu`/`cpu` write
the form's body into `data["values.yaml"]` AND the four annotations (`verdict`,
`reason=manual`, `since`, `samples=0` because no sample supports a human's decision) on both mode
objects; `auto` clears `reason` alone and lets the next run converge the body by itself (the
annotations are the controller's again the moment the lock is gone). A lock that cannot be made
true is REFUSED rather than half-applied: if a plural `<app>-gpu-modes` cannot be read, the
command exits 2 having written nothing. A label saying `cpu` over a body that still requests the
GPU would leave the gauge, the annotation and GPUModeDegraded describing the form the app is not
running — worse than no lock at all. While an app carries `reason=manual` the writer does NOT
write that object in either direction — it reports the disagreement on stderr, keeps
`gpu_mode_manual{app}` at 1, and keeps the ledger tracking reality, so releasing the lock
converges on the next run. The lock is visible in-cluster three ways: the annotation, the gauge,
and the runbook that reads it (`docs/gpu.md`).

DEAD-NODE CLEANUP (decision 8). The #175 shape deadlocks a naive `Recreate`: the old pod is
still `Running` (or stuck `Terminating`) on a node that will never come back, and the new form
cannot start until it is gone. So on the sample that DECLARES the degrade — and only then —
pods of these two apps sitting on a `NotReady` node are force-deleted
(`DELETE ...?gracePeriodSeconds=0`, i.e. `kubectl delete --force --grace-period=0`), logged under
the greppable marker `FORCED DELETE` and published as `gpu_mode_forced_delete`. Three guards, all
deliberate:
  - the trigger is the TRANSITION (`decision.cleanup` is true only on the declaring sample);
  - the declaration must be LEDGER-BACKED — evidence ≥ the degrade threshold. A bootstrap run (no
    ledger, no mode object to adopt) declares from one raw sample, and force-deleting a live pod
    on that is the one outcome this component must never produce;
  - the ledger records `cleanup_since=<the declaration>` BEFORE the deletion, so a run that is
    retried, replayed or interrupted cannot fire it a second time. A deletion that fails is
    therefore not retried automatically: the acceptance case is "the old pods are gone", and
    firing twice at a live pod is the worse error.
No alert fires for the deletion (decision 12's surface is three alertnames, see below): the
series and the log line are the report, which is what the runbook reads.
NO OTHER POD CAN BE DELETED. The code only ever deletes pods whose `spec.nodeName` is in THIS
run's `Ready=False` set, and only in the two app namespaces — which is also all RBAC grants
(pods list/delete in `jellyfin` and `immich`, nothing anywhere else).

NOTIFICATIONS (decision 12) go through the alert route this repo already has — the gauges are
pushed to VMSingle, `vmalert` evaluates infrastructure/gpu-mode/vmrule-mode.yaml, and
VMAlertmanager mails hello@example.com (infrastructure/monitoring/). There is no second notifier
and no webhook. ONE NOTIFICATION PER TRANSITION is enforced by alertmanager itself rather than
by this script: `gpu_mode{app}` is a LEVEL (1 = GPU form, 0 = CPU form), so the rule
`gpu_mode == 0` starts firing on the degenerate edge and RESOLVES (send_resolved) on the return;
no repeat until `repeat_interval: 12h`. The series is PER APP, so one round trip is TWO firing
mails and TWO resolved ones (the route groups by alertname, namespace, severity) — not one.
The whole surface is three alertnames: GPUModeDegraded and GPUModeCPUPersists
(vmrule-mode.yaml) and GPUModeBlind (vmrule.yaml). The lock and the force-delete are GAUGES
(`gpu_mode_manual`, `gpu_mode_forced_delete`) plus a log line, read by `docs/gpu.md`'s runbook
rather than mailed: both are things a human just did or deliberately caused, and both are
answered faster by one query than by a mailbox. A cleverer "push an event, let the pipeline dedup
it" design would have had to reinvent that state machine; a level that follows the debounced mode
IS the transition.

EXIT CODES — the audit family's contract (scripts/audit_common.py), unchanged from #286 and
about the SAMPLE not the mode:
  0  healthy: a usable GPU was proven this run (single OK line on stdout)
  1  degraded: no usable GPU this run, reason on stderr
  2  could not look / could not write / could not push. Never a verdict: decision 13 says a
     run that cannot see the cluster must do NOTHING — it writes no mode, deletes no pod, and
     pushes the blind gauge alone, so a blind run can never read as a mode flip.

BLIND IS "DO NOTHING" (decision 13), and the whole run is read-then-act: every read this
component needs — the nodes, the canary's Jobs and pods, the ledger, both objects of both apps,
and (when this run would delete) both apps' pod lists — happens BEFORE the first write, and any
failure aborts the run with the blind gauge. That ordering is the point: a 403 on the last read
must not arrive after a partial write, let alone after a deletion. A degrade restarts a service;
one apiserver hiccup must not be able to do that.

WHAT THIS STILL DOES NOT DO: write the plural `<app>-gpu-modes` (git owns it); touch any object
outside `gpu-mode`, `jellyfin`, `immich`; delete any pod on a Ready node; or keep any state
outside `gpu-mode-state`.

RUN IT:
  locally, one command, read-only (the local transport is `kubectl get --raw <api-path>`, i.e.
  the exact API paths the in-cluster transport fetches, so the two cannot drift):
      mise run gpu-mode            # = python3 <this file> --once
    It judges the sample, reads the ledger and PRINTS what it would write — a laptop must never
    be a second writer for an object a CronJob owns (concurrencyPolicy: Forbid protects the
    pod, not two of them). `--write` is the CronJob's flag; add it locally only to exercise the
    writer on purpose.
      mise run gpu-mode -- cpu     # lock both apps on the CPU form: body + reason=manual
      mise run gpu-mode -- auto    # release the lock; the next run converges the body
  in-cluster: CronJob every minute, `--once --write`, pushes to the VMSingle import endpoint.

STDLIB ONLY, deliberately (the egress-canary and freeze-watchdog precedent): a judge that needs
a pip install is a judge whose next image pull can fail exactly when the cluster it watches is
the thing failing.
"""

import argparse
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

PROGRAM = "gpu-mode"

GPU_RESOURCE = "nvidia.com/gpu"

# The canary runs every minute and its Job reaches a terminal phase within ~2 minutes at worst
# (activeDeadlineSeconds: 120 in canary.yaml). A success older than this is therefore not
# "slightly stale", it is evidence that the canary stopped producing results at all — and an
# unrenewed "it worked once" must not hold the verdict at gpu. 5 minutes = 5 missed runs.
CANARY_MAX_AGE_SECONDS = float(os.environ.get("CANARY_MAX_AGE_SECONDS", "300"))

# Per-request bound. Five or so reads per run; the CronJob's activeDeadlineSeconds (50 in
# cronjob.yaml) is what actually bounds the pod, so a hung apiserver fails the run rather than
# the schedule.
HTTP_TIMEOUT_SECONDS = float(os.environ.get("KUBERNETES_TIMEOUT_SECONDS", "10"))

# Decision 2's two budgets, overridable so the drill (#285 step 4) can tighten a window without
# a rebuild — the same reason the freeze watchdog exposes SAMPLES.
DEGRADE_AFTER_SAMPLES = int(os.environ.get("GPU_MODE_DEGRADE_SAMPLES", "2"))
FAILBACK_SECONDS = float(os.environ.get("GPU_MODE_FAILBACK_SECONDS", "600"))

# Decision 4's annotation vocabulary. Unprefixed on purpose: these are read by humans
# (`kubectl -n jellyfin get cm jellyfin-gpu-mode -o yaml`) and by this script, never by
# Kubernetes, and the spec names them verbatim.
ANNOTATION_VERDICT = "verdict"
ANNOTATION_REASON = "reason"
ANNOTATION_SINCE = "since"
ANNOTATION_SAMPLES = "samples"
MANUAL = "manual"

# The label helm-controller's valuesFrom watch FILTERS ON — and therefore the label this object
# must carry, or the seam does not exist. Its default `--watch-configs-label-selector` is
# `reconcile.fluxcd.io/watch=Enabled` (fluxcd/pkg runtime/controller/watch.go + apis/meta
# LabelKeyWatch/LabelValueWatchEnabled), so an unlabelled source is never watched and a mode
# change waits for the HelmRelease's own 30-minute interval instead of happening now.
# Drilled 2026-11-18 (#290): the mode flipped to cpu, the body emptied, and helm-controller never
# ran — the Deployment kept `nvidia.com/gpu: 1` and the new pods sat Pending. Adding the label by
# hand produced a reconcile within seconds; this constant is that finding, in code.
WATCH_LABELS = {"reconcile.fluxcd.io/watch": "Enabled"}
AUTO = "auto"

# The ledger object (see the module docstring for why it is here and not elsewhere).
STATE_CONFIGMAP = "gpu-mode-state"
STATE_KEY = "state.json"
STATE_VERSION = 1

SERVICE_ACCOUNT_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
TOKEN_FILE = os.environ.get("KUBERNETES_TOKEN_FILE", f"{SERVICE_ACCOUNT_DIR}/token")
CA_FILE = os.environ.get("KUBERNETES_CA_FILE", f"{SERVICE_ACCOUNT_DIR}/ca.crt")
NAMESPACE_FILE = f"{SERVICE_ACCOUNT_DIR}/namespace"


@dataclass(frozen=True)
class AppTarget:
    """One app that consumes the GPU, and the two ConfigMap names decision 4/5 define for it."""

    app: str
    namespace: str

    @property
    def mode_object(self) -> str:
        """The SINGULAR object this component writes: `jellyfin-gpu-mode`."""
        return f"{self.app}-gpu-mode"

    @property
    def forms_object(self) -> str:
        """The PLURAL object git declares (`apps/<app>/gpu-modes.yaml`), read-only here."""
        return f"{self.app}-gpu-modes"


# Decision 11: hand-wired, no registry field, no template — until a third GPU consumer exists.
# A row here is also a row in rbac.yaml, and the RBAC tripwire in
# scripts/tests/test_gpu_mode.py asserts the two lists agree.
APPS = (
    AppTarget(app="jellyfin", namespace="jellyfin"),
    AppTarget(app="immich", namespace="immich"),
)


# ── The verdict, as pure logic over recorded shapes ───────────────────────
#
# Everything below this line up to the transports is a function of parsed API objects: no HTTP,
# no clock, no environment. That is deliberate — the judgement is the component's reason to
# exist, and the next rewrite of a transport must not be able to move it.


@dataclass(frozen=True)
class Node:
    """One node, reduced to the facts decision 1 turns on."""

    name: str
    ready: bool
    cordoned: bool
    allocatable: int
    # `NoSchedule`/`NoExecute` taints as `key[=value]:effect`, sorted. Empty is the normal case;
    # anything here means the scheduler would refuse these apps' pods regardless of the GPU.
    taints: tuple = ()

    @property
    def offers_gpu(self) -> bool:
        return self.ready and not self.cordoned and not self.taints and self.allocatable > 0


def node_view(doc: dict) -> Node:
    """The GPU facts of one node object.

    `allocatable[nvidia.com/gpu]` arrives as a resource.Quantity STRING ("4"), and is ABSENT
    (not "0") once kubelet deletes a resource that is gone for good — both are equally
    unschedulable, so a missing key reads as 0 rather than as a broken read.
    """
    status = doc.get("status") or {}
    conditions = status.get("conditions") or []
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
    raw = (status.get("allocatable") or {}).get(GPU_RESOURCE, "0")
    return Node(
        name=doc["metadata"]["name"],
        ready=ready,
        cordoned=bool((doc.get("spec") or {}).get("unschedulable")),
        allocatable=int(raw),
        taints=blocking_taints(doc),
    )


def blocking_taints(doc: dict) -> tuple:
    """The node's `NoSchedule`/`NoExecute` taints, as `key[=value]:effect`, sorted.

    Effects that merely discourage (`PreferNoSchedule`) are not included — the scheduler will
    still place a pod there, so treating them as refusal would report a healthy node as unusable.
    Nothing here is tolerated: this component's apps carry no tolerations, which is what makes
    "a blocking taint exists" equivalent to "the scheduler would refuse the pod".
    """
    taints = ((doc.get("spec") or {}).get("taints") or [])
    rendered = []
    for taint in taints:
        effect = taint.get("effect") or ""
        if effect not in ("NoSchedule", "NoExecute"):
            continue
        key = taint.get("key") or ""
        value = taint.get("value")
        rendered.append(f"{key}={value}:{effect}" if value else f"{key}:{effect}")
    return tuple(sorted(rendered))


@dataclass(frozen=True)
class CanaryResult:
    """What the CUDA canary last proved: `succeeded`, `failed`, or `unproven`."""

    state: str
    job: str | None
    age_seconds: float | None
    detail: str


def _created(job: dict) -> float:
    """The Job's creation time as epoch seconds.

    RFC3339 with a `Z` suffix, which is what the apiserver emits for every object — parsed as
    UTC rather than through the local timezone, because the pod's clock is UTC and the operator's
    is not, and a freshness bound that shifts by the reader's timezone is not a bound.
    """
    stamp = (job.get("metadata") or {}).get("creationTimestamp")
    if not stamp:
        return 0.0
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def job_phase(job: dict) -> str:
    """A Job's phase, from the fields the batch controller actually sets.

    The `Failed` condition is what a Job killed by `activeDeadlineSeconds` carries (reason
    DeadlineExceeded), which is exactly how the canary's Pending branch terminates: one failed
    Job, not a pile of Pending pods. `failed`/`succeeded` counts are the fallback because a Job
    created with `backoffLimit: 0` is terminal on its first trial — there is no retry state to
    confuse them with.
    """
    status = job.get("status") or {}
    for condition in status.get("conditions") or []:
        if condition.get("status") != "True":
            continue
        if condition.get("type") == "Complete":
            return "succeeded"
        if condition.get("type") == "Failed":
            return "failed"
    if status.get("succeeded"):
        return "succeeded"
    if status.get("failed"):
        return "failed"
    return "running"


def _newest(jobs: list) -> dict:
    return max(jobs, key=_created)


def canary_result(jobs: list, pod_phases: dict, now: float, max_age_seconds: float) -> CanaryResult:
    """The last thing the canary PROVED, or `unproven` with the reason.

    The subject is the newest FINISHED Job, not the newest Job: at any instant the minute
    schedule has a fresh Job mid-flight (its pod Pending for a few seconds), and reading that as
    "cannot prove" would report a degraded cluster once a minute on a perfectly healthy one.
    Freshness is what stops the opposite error — a success nobody renews is not evidence.
    """
    finished = [(job_phase(job), job) for job in jobs]
    finished = [(phase, job) for phase, job in finished if phase in ("succeeded", "failed")]
    if not finished:
        return CanaryResult("unproven", None, None, _nothing_finished_detail(jobs, pod_phases))
    phase, job = max(finished, key=lambda pair: _created(pair[1]))
    name = job["metadata"]["name"]
    age = now - _created(job)
    if age > max_age_seconds:
        return CanaryResult(
            "unproven",
            name,
            age,
            f"the newest finished canary Job ({name}) is {age:.0f}s old, past the "
            f"{max_age_seconds:.0f}s freshness bound",
        )
    return CanaryResult(phase, name, age, f"canary Job {name} {phase} {age:.0f}s ago")


def _nothing_finished_detail(jobs: list, pod_phases: dict) -> str:
    """Why nothing has finished: names the in-flight Job and what its pod is doing.

    The `Pending` case is the one that matters (a cluster with no allocatable GPU cannot
    schedule the canary at all) — a reader must be able to tell "the GPU is gone" from "the
    canary is merely between runs".
    """
    if not jobs:
        return "no canary Job exists yet"
    newest = _newest(jobs)
    name = newest["metadata"]["name"]
    phases = sorted(set(pod_phases.get(name) or []))
    where = "/".join(phases) if phases else "no pod"
    return f"the newest canary Job ({name}) has not finished (pod {where})"


@dataclass(frozen=True)
class Verdict:
    """Which FORM this sample implies (`gpu` or `cpu`), why, and whose claim it rests on.

    `form`, never `mode`: the verdict is a sentence about one sample, while the mode is the
    debounced state that gets written (see `Decision`) — and a locked mode may hold the form the
    verdict disagrees with, which is exactly why the words are kept apart (CONTEXT.md,
    "Availability Verdict" / "Runtime Mode Object").
    """

    form: str
    reason: str
    node: str | None
    allocatable: int | None


def _no_candidate_reason(nodes: list) -> str:
    """Why no node counted — and, when a taint is the reason, WHICH taint.

    "no GPU anywhere" and "the only GPU node is tainted" are different incidents, and the run's
    log is the only place an operator sees the difference before the mode moves.
    """
    reason = (
        f"no node is Ready, uncordoned, untainted and offering allocatable[{GPU_RESOURCE}] > 0"
    )
    tainted = [
        node
        for node in nodes
        if node.ready and not node.cordoned and node.allocatable > 0 and node.taints
    ]
    if tainted:
        reason += "; " + "; ".join(
            f"{node.name} offers {GPU_RESOURCE}={node.allocatable} but carries "
            + ", ".join(node.taints)
            for node in sorted(tainted, key=lambda node: node.name)
        )
    return reason


def judge(nodes: list, canary: CanaryResult) -> Verdict:
    """Decision 1: the four conjuncts, AND-ed, into the FORM the sample implies.

    A candidate node is the first three; the canary is the fourth. When a node claims the
    resource but the canary has not proved it, the verdict is `cpu` — the resource is reported
    available and is not usable, which is the state fact 4 describes.
    """
    candidates = [node for node in nodes if node.offers_gpu]
    if not candidates:
        return Verdict("cpu", _no_candidate_reason(nodes), None, None)
    best = max(candidates, key=lambda node: (node.allocatable, node.name))
    if canary.state == "succeeded":
        return Verdict(
            "gpu",
            f"Ready, uncordoned, {GPU_RESOURCE}={best.allocatable}, CUDA canary succeeded",
            best.name,
            best.allocatable,
        )
    return Verdict(
        "cpu",
        f"{best.name} offers {GPU_RESOURCE}={best.allocatable} but the CUDA canary did not prove "
        f"it: {canary.detail}",
        best.name,
        best.allocatable,
    )


# ── The mode: the debounce ledger, as pure logic over samples ─────────────
#
# One sample is not a mode. These functions hold decision 2's two budgets and nothing else: no
# HTTP, no clock of their own, so the four cases the ticket names (one sample, two samples, nine
# minutes, ten minutes) are testable as arithmetic rather than as a live drill.


def iso(now: float) -> str:
    """`since` in the shape RFC3339 the apiserver and a human both read."""
    return datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Ledger:
    """The debounce state: the declared mode, and the streaks that will move it.

    `mode` is None only before the first declaration (a run with no state object and no mode
    object to adopt from). `since`/`samples` mirror what goes on the app-facing annotations.
    `cleanup_since` is the #175 dead-node cleanup's guard: the declaration whose force-delete
    already ran, so it cannot run twice.
    """

    mode: str | None = None
    since: str | None = None
    samples: int = 0
    streak_usable: int = 0
    usable_since: float = 0.0
    streak_unusable: int = 0
    cleanup_since: str | None = None

    def to_json(self) -> str:
        """Canonical form: sorted keys, so an unchanged ledger is a byte-identical write."""
        return (
            json.dumps(
                {
                    "version": STATE_VERSION,
                    "mode": self.mode,
                    "since": self.since,
                    "samples": self.samples,
                    "streak_usable": self.streak_usable,
                    "usable_since": self.usable_since,
                    "streak_unusable": self.streak_unusable,
                    "cleanup_since": self.cleanup_since,
                },
                sort_keys=True,
            )
            + "\n"
        )


def ledger_from_json(text: str | None) -> Ledger | None:
    """The ledger in an object, or None when there is nothing usable there.

    Unparsable / unknown-version / wrong-typed state is ABSENT, not fatal: the caller re-seeds
    from the mode objects, which is a state the apps are already living in. A judge that refused
    to speak because its own scratch object was odd would be a judge that stops watching the GPU
    over a typo.
    """
    try:
        doc = json.loads(text or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("version") != STATE_VERSION:
        return None
    if doc.get("mode") not in ("gpu", "cpu", None):
        return None
    try:
        return Ledger(
            mode=doc.get("mode"),
            since=doc.get("since"),
            samples=int(doc.get("samples") or 0),
            streak_usable=int(doc.get("streak_usable") or 0),
            usable_since=float(doc.get("usable_since") or 0.0),
            streak_unusable=int(doc.get("streak_unusable") or 0),
            cleanup_since=doc.get("cleanup_since"),
        )
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Decision:
    """This run's mode, why, and the ledger it leaves behind."""

    mode: str
    since: str
    samples: int
    changed: bool
    cleanup: bool
    note: str
    ledger: Ledger


def decide(
    ledger: Ledger,
    implied_form: str,
    now: float,
    *,
    degrade_after: int = DEGRADE_AFTER_SAMPLES,
    failback_seconds: float = FAILBACK_SECONDS,
) -> Decision:
    """Decision 2, in one function: one sample in, the mode out, and the ledger for the next run.

    `implied_form` is the verdict's answer for THIS sample (`Verdict.form`); what comes out is a
    MODE, which is a state with evidence behind it rather than a reading of the last sample.

    The two budgets:
      - gpu → cpu after `degrade_after` consecutive samples without a usable GPU;
      - cpu → gpu after `failback_seconds` of CONTINUOUS usability (time, not samples: a missed
        schedule must not make "10 minutes" into "10 runs whenever the apiserver felt like it").
    Both are "hold" in every other case, and the hold is reported — a run that holds says how
    far the evidence has got, because that is the whole question a human has mid-incident.

    Canonicalisation is what makes the writer idempotent: in the steady states the streaks are
    zeroed (mode=gpu with a usable GPU, mode=cpu without), so the serialised ledger does not
    change from run to run and nothing is written. Only a transient window (evidence building
    towards a flip) carries a non-canonical ledger.
    """
    usable = implied_form == "gpu"
    if usable:
        streak_usable = ledger.streak_usable + 1 if ledger.usable_since else 1
        usable_since = ledger.usable_since or now
        streak_unusable = 0
    else:
        streak_usable, usable_since = 0, 0.0
        # Capped at the threshold: past it the number is no longer evidence, and an uncapped
        # counter would rewrite the ledger every minute of a long outage for nothing.
        streak_unusable = min(ledger.streak_unusable + 1, degrade_after)

    mode, since, samples = ledger.mode, ledger.since, ledger.samples
    changed = False
    note = "steady: the declared mode already matches this sample"

    if mode is None:
        # First run with nothing to adopt: there is no established state to protect, and
        # "absent" already means the CPU form to both HelmReleases (optional: true). Declaring
        # what this sample saw is the only honest answer.
        mode, since, samples, changed = implied_form, iso(now), 1, True
        note = f"first run: declaring {implied_form} from this sample (nothing to adopt)"
    elif mode == "gpu" and not usable:
        if streak_unusable >= degrade_after:
            mode, since, samples, changed = "cpu", iso(now), streak_unusable, True
            note = f"declaring cpu: {streak_unusable} consecutive samples without a usable GPU"
        else:
            note = f"holding gpu: {streak_unusable} of {degrade_after} samples without a usable GPU"
    elif mode == "cpu" and usable:
        held = now - usable_since
        if held >= failback_seconds:
            mode, since, samples, changed = "gpu", iso(now), streak_usable, True
            note = f"declaring gpu: the GPU has been usable for {held:.0f}s (≥ {failback_seconds:.0f}s)"
            streak_usable, usable_since = 0, 0.0
        else:
            note = (
                f"holding cpu: the GPU has been usable for {held:.0f}s of the "
                f"{failback_seconds:.0f}s needed"
            )

    if mode == "gpu" and usable:
        # Canonical: nothing pending in either direction.
        streak_usable, usable_since, streak_unusable = 0, 0.0, 0

    # Decision 8's trigger, and it is narrower than "the mode became cpu": the declaration must be
    # LEDGER-BACKED, i.e. rest on at least the degrade threshold's worth of samples. A bootstrap
    # declaration ("nothing to adopt, declare what this sample saw") has one raw sample behind it,
    # and force-deleting a pod on that would turn a first run into an outage.
    cleanup = changed and mode == "cpu" and samples >= degrade_after and ledger.cleanup_since != since
    return Decision(
        mode=mode,
        since=since,
        samples=samples,
        changed=changed,
        cleanup=cleanup,
        note=note,
        ledger=Ledger(
            mode=mode,
            since=since,
            samples=samples,
            streak_usable=streak_usable,
            usable_since=usable_since,
            streak_unusable=streak_unusable,
            cleanup_since=since if cleanup else ledger.cleanup_since,
        ),
    )


# ── The app-facing objects: what to write, and whether it is already there ──


@dataclass(frozen=True)
class AppObjects:
    """One app's two ConfigMaps as this run read them: the forms (git) and the mode (ours)."""

    target: AppTarget
    forms: dict | None
    current: dict | None


@dataclass(frozen=True)
class ModeWrite:
    """What the writer will do to one app's mode object, and the sentence that says it.

    `form` is the form the app is on AFTER this run — what `gpu_mode{app}` publishes and what the
    transition alert fires on — so it has to be the object's own verdict and not the controller's
    opinion (a manual lock exists precisely to disagree with it). Not `mode`: this is one app's
    FORM (CONTEXT.md), while `Decision.mode` is the debounced state the run declared.
    """

    target: AppTarget
    action: str  # created | updated | converged | unchanged | locked
    body: dict | None
    detail: str
    form: str

    @property
    def writes(self) -> bool:
        return self.body is not None


class BlindError(Exception):
    """A read the decision needs is not available — decision 13: write nothing, say so."""


def _annotations(doc: dict | None) -> dict:
    return dict(((doc or {}).get("metadata") or {}).get("annotations") or {})


def _labels(doc: dict | None) -> dict:
    return dict(((doc or {}).get("metadata") or {}).get("labels") or {})


def _data(doc: dict | None) -> dict:
    return dict((doc or {}).get("data") or {})


def _infer_form(doc: dict, forms: dict | None) -> str | None:
    """Which FORM an object is carrying, from its body — for an object with no annotations.

    The seam ticket's hand-written ConfigMaps (#287) are exactly that shape, and a form is
    something the apps are ALREADY running: inferring it is what makes the first run converge
    instead of restarting both services on a guess. Unknown body → None (no opinion).
    """
    body = _data(doc).get("values.yaml")
    if body is None or forms is None:
        return None
    data = _data(forms)
    for form in ("gpu", "cpu"):
        if body == data.get(f"{form}.yaml"):
            return form
    return None


def stated_verdict(objs: AppObjects) -> tuple[str | None, str | None, int]:
    """`(verdict, since, samples)` as an app's mode object declares them, or (None, ..).

    The annotation wins; the body is the fallback (see _infer_form). `since` falls back to the
    object's own creationTimestamp so that adopting a hand-written object produces a STABLE
    annotation rather than one that changes on the next run.
    """
    current = objs.current
    if current is None:
        return None, None, 0
    annotations = _annotations(current)
    verdict = annotations.get(ANNOTATION_VERDICT)
    if verdict not in ("gpu", "cpu"):
        verdict = _infer_form(current, objs.forms)
    since = annotations.get(ANNOTATION_SINCE) or (current.get("metadata") or {}).get("creationTimestamp")
    try:
        samples = int(annotations.get(ANNOTATION_SAMPLES, "0"))
    except (TypeError, ValueError):
        samples = 0
    return verdict, since, samples


def seed_ledger(objects: list, now: float) -> Ledger:
    """The ledger a run starts from when `gpu-mode-state` is missing or unreadable.

    The modes the apps are running are the one piece of state that survives this component;
    adopting them means "the controller agrees with the cluster" instead of "the controller
    just restarted both services". Streaks start empty, so the first flip still needs its
    evidence: a single odd sample after a re-seed holds, exactly as it does with a ledger.

    A CONFLICT (the two apps disagree) resolves to cpu, the conservative direction — it is the
    one that cannot leave a pod pinned to a node that may be gone — and the run's drift line names
    the object that had to move ("verdict gpu → cpu"), so the pair cannot disagree silently.
    """
    stated = [stated_verdict(objs) for objs in objects]
    known = [(verdict, since, samples) for verdict, since, samples in stated if verdict]
    if not known:
        return Ledger()
    mode = "gpu" if all(entry[0] == "gpu" for entry in known) else "cpu"
    since, samples = next((since, samples) for entry_mode, since, samples in known if entry_mode == mode)
    return Ledger(mode=mode, since=since or iso(now), samples=samples)


def mode_plan(objs: AppObjects, decision: Decision) -> ModeWrite:
    """The write for one app — or the explanation of why there is none.

    Pure: it needs the two objects and the decision, never a transport. Every early return is a
    contract of decision 4 or 6, in the order they must be checked: an unreadable source is
    blindness (never "write an empty body"), a manual lock outranks the controller, and only
    then does drift get converged.
    """
    target = objs.target
    where = f"{target.namespace}/{target.mode_object}"
    if objs.forms is None:
        raise BlindError(
            f"{target.namespace}/{target.forms_object} is not there — the git-declared forms are "
            "the only source of both bodies, so nothing can be written"
        )
    forms = _data(objs.forms)
    key = f"{decision.mode}.yaml"
    if key not in forms:
        raise BlindError(f"{target.namespace}/{target.forms_object} has no {key!r} key")
    body = forms[key]

    desired = {
        ANNOTATION_VERDICT: decision.mode,
        ANNOTATION_REASON: AUTO,
        ANNOTATION_SINCE: decision.since,
        ANNOTATION_SAMPLES: str(decision.samples),
    }
    current = objs.current
    if current is None:
        return ModeWrite(
            target,
            "created",
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {
                    "name": target.mode_object,
                    "namespace": target.namespace,
                    "annotations": desired,
                    "labels": dict(WATCH_LABELS),
                },
                "data": {"values.yaml": body},
            },
            f"{where}: created (verdict={decision.mode}, {decision.samples} samples behind it)",
            decision.mode,
        )

    annotations = _annotations(current)
    if annotations.get(ANNOTATION_REASON) == MANUAL:
        locked = annotations.get(ANNOTATION_VERDICT)
        if locked not in ("gpu", "cpu"):
            locked = _infer_form(current, objs.forms) or "cpu"
        return ModeWrite(
            target,
            "locked",
            None,
            f"{where}: LOCKED — reason=manual, verdict={locked}; NOT writing (this run declared the mode "
            f"{decision.mode}). Release with `mise run gpu-mode -- auto`",
            locked,
        )

    differing = sorted(k for k, v in desired.items() if annotations.get(k) != v)
    body_differs = _data(current).get("values.yaml") != body
    labels = _labels(current)
    unwatched = sorted(k for k, v in WATCH_LABELS.items() if labels.get(k) != v)
    if not differing and not body_differs and not unwatched:
        return ModeWrite(
            target, "unchanged", None, f"{where}: unchanged (verdict={decision.mode})", decision.mode
        )

    if decision.changed:
        detail = f"{where}: updated to verdict={decision.mode} ({decision.note})"
    else:
        # Name what was there, not just what is wrong with it: "verdict gpu → cpu" is the
        # sentence that tells a human whether a hand edit, a deleted ledger or a half-applied
        # change is what they are looking at.
        previous = annotations.get(ANNOTATION_VERDICT) or _infer_form(current, objs.forms) or "unknown"
        detail = (
            f"{where}: DRIFT — hand-edited without a manual lock (verdict {previous} → "
            f"{decision.mode}; annotations differ on {', '.join(differing) or 'nothing'}"
            f"{'; values.yaml differs' if body_differs else ''}"
            f"{'; not watched by helm-controller (missing ' + ', '.join(unwatched) + ')' if unwatched else ''}"
            f"); converging to verdict={decision.mode}"
        )
    return ModeWrite(
        target,
        "converged" if not decision.changed else "updated",
        {"metadata": {"annotations": desired, "labels": dict(WATCH_LABELS)}, "data": {"values.yaml": body}},
        detail,
        decision.mode,
    )


# ── Dead-node cleanup (decision 8), as pure selection over pods + nodes ───


def unready_nodes(nodes: list) -> set:
    """The nodes this run saw as `Ready=False` — the only nodes a pod may be deleted from."""
    return {node.name for node in nodes if not node.ready}


def stuck_pods(pods: list, unready: set) -> list:
    """Pods of one app that are wedged on a `NotReady` node, as `(name, node)`.

    THE SELECTION IS THE SAFETY PROPERTY, so it is narrow on purpose:
      - a pod the apiserver has bound (`spec.nodeName` set) to a node this run saw NotReady.
        That is the #175 shape: the old form's pod still `Running` (or stuck `Terminating`)
        where nothing will ever run again, blocking the `Recreate` that would give the CPU form
        its RWO PVC;
      - phase Running or Pending (a bound-but-not-started pod is just as stuck), and a pod with
        a deletionTimestamp (Terminating, the shape that actually deadlocks);
      - NEVER Succeeded/Failed: a completed pod is history, not a blockage, and deleting it
        would destroy evidence for no gain.
    A pod on a Ready node can never be selected, whatever its phase — that is the guard that
    makes "no other pod may ever be deleted" true by construction rather than by review.
    """
    selected = []
    for pod in pods:
        meta = pod.get("metadata") or {}
        status = pod.get("status") or {}
        node = (pod.get("spec") or {}).get("nodeName")
        phase = status.get("phase") or ""
        if not node or node not in unready:
            continue
        terminating = bool(meta.get("deletionTimestamp"))
        if not terminating and phase not in ("Running", "Pending"):
            continue
        selected.append((meta.get("name"), node))
    return selected


# ── Cluster reads: one path builder, two transports ──────────────────────
#
# The paths are the API's, and both transports fetch the SAME path: in-cluster over HTTPS with
# the pod's service-account token, locally through `kubectl get --raw <path>`. That is the
# freeze watchdog's "one source of truth for the local run and the pod" idea applied to the
# cluster: the local command is not a second implementation, it is the same request. The write
# verbs are the same paths too, translated into the kubectl verb that means the same thing.


class ApiError(Exception):
    """The cluster answered something that is not the shape we asked for."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class NoClusterAccess(LookupError):
    """There is no way to reach an apiserver at all (no env, no kubectl)."""


def items(doc) -> list:
    """The objects of a List response.

    A missing `items` is a BROKEN read, never an empty cluster (family rule): "no nodes" and "I
    could not parse the answer" must not read the same, because one of them is a GPU verdict.
    """
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        raise ApiError(f"not a List response: {str(doc)[:120]}")
    return doc["items"]


def configmap_path(namespace: str, name: str) -> str:
    return f"/api/v1/namespaces/{namespace}/configmaps/{name}"


def configmaps_path(namespace: str) -> str:
    return f"/api/v1/namespaces/{namespace}/configmaps"


def pod_path(namespace: str, name: str) -> str:
    return f"/api/v1/namespaces/{namespace}/pods/{name}"


def pods_path(namespace: str) -> str:
    return f"/api/v1/namespaces/{namespace}/pods"


# The local transport turns an API path back into a kubectl verb, so the two transports really
# do the same thing. Deliberately narrow: a path this pattern does not match raises, rather than
# guessing a resource kind — writing somewhere unintended is the worst bug this file could have.
_NAMESPACED_PATH = re.compile(r"^/api/v1/namespaces/(?P<namespace>[^/]+)/(?P<resource>configmaps|pods)(?:/(?P<name>[^/]+))?$")


def _split_path(path: str) -> tuple:
    match = _NAMESPACED_PATH.match(path)
    if not match:
        raise ApiError(f"no kubectl translation for {path}")
    return match.group("namespace"), match.group("resource"), match.group("name")


class ApiTransport:
    """HTTPS against the apiserver with the pod's service-account token (the in-cluster path)."""

    def __init__(self, url: str, token: str = "", ca_file: str = "", timeout: float = HTTP_TIMEOUT_SECONDS):
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout
        # Only https gets a context; a plain-http URL is never TLS and building a client context
        # for it would be a lie about the connection.
        self.context = None
        if self.url.startswith("https://"):
            self.context = ssl.create_default_context(cafile=ca_file) if ca_file and os.path.exists(ca_file) else None

    def _request(self, method: str, path: str, body: bytes | None = None, content_type: str = "application/json") -> bytes:
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = content_type
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(self.url + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=self.context) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise ApiError(f"{method} {path}: HTTP {exc.code}", status=exc.code) from exc
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            raise ApiError(f"{method} {path}: {exc}") from exc

    def get(self, path: str):
        body = self._request("GET", path)
        try:
            return json.loads(body.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise ApiError(f"GET {path}: not JSON ({exc})") from exc

    def create(self, path: str, obj: dict) -> None:
        self._request("POST", path, json.dumps(obj).encode())

    def merge_patch(self, path: str, patch: dict) -> None:
        self._request("PATCH", path, json.dumps(patch).encode(), content_type="application/merge-patch+json")

    def force_delete(self, path: str) -> None:
        """`kubectl delete --force --grace-period=0`, as the API spells it.

        gracePeriodSeconds=0 is what "force" means here: the apiserver removes the object
        without waiting for a kubelet that is, by definition of this code path, not answering.
        """
        self._request("DELETE", f"{path}?gracePeriodSeconds=0&propagationPolicy=Background")


class KubectlTransport:
    """`kubectl ...` — the local path, and the identical request."""

    def __init__(self, binary: str, timeout: float = HTTP_TIMEOUT_SECONDS * 2):
        self.binary = binary
        self.timeout = timeout

    def _run(self, argv: list, stdin: str | None = None) -> str:
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, input=stdin, timeout=self.timeout, check=False
            )
        except FileNotFoundError as exc:
            raise NoClusterAccess(f"{self.binary} is not on PATH — run from an interactive shell or set GPU_MODE_KUBECTL") from exc
        except subprocess.TimeoutExpired as exc:
            raise ApiError(f"{' '.join(argv)}: timed out after {self.timeout:.0f}s") from exc
        if proc.returncode != 0:
            raise ApiError(
                f"{' '.join(argv)}: exit {proc.returncode}: {proc.stderr.strip()[:200]}",
                status=_status_of(proc.stdout, proc.stderr),
            )
        return proc.stdout

    def get(self, path: str):
        argv = [self.binary, "get", "--raw", path]
        stdout = self._run(argv)
        try:
            return json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise ApiError(f"{' '.join(argv)}: not JSON ({exc})") from exc

    def create(self, path: str, obj: dict) -> None:
        self._run([self.binary, "create", "-f", "-"], stdin=json.dumps(obj))

    def merge_patch(self, path: str, patch: dict) -> None:
        namespace, resource, name = _split_path(path)
        self._run(
            [self.binary, "-n", namespace, "patch", resource[:-1], name, "--type=merge", "-p", json.dumps(patch)]
        )

    def force_delete(self, path: str) -> None:
        namespace, resource, name = _split_path(path)
        self._run(
            [
                self.binary,
                "-n",
                namespace,
                "delete",
                resource[:-1],
                name,
                "--grace-period=0",
                "--force",
                "--ignore-not-found",
            ]
        )


def _status_of(stdout: str, stderr: str) -> int | None:
    """The HTTP status behind a `kubectl --raw` failure, so 404 is distinguishable from 403.

    `kubectl get --raw` prints the apiserver's Status object to stdout in some versions and
    `Error from server (NotFound): configmaps "x" not found` to stderr in others, so both are
    read. A missing object and a forbidden one must not read the same: one of them is "write it"
    and the other is "we are blind" (decision 13).
    """
    try:
        return int(json.loads(stdout).get("code"))
    except (TypeError, ValueError, AttributeError):
        pass
    reason = re.search(r"\((?P<reason>[A-Za-z]+)\)", stderr or "")
    if not reason:
        return None
    return {
        "NotFound": 404,
        "Forbidden": 403,
        "Unauthorized": 401,
        "ServiceUnavailable": 503,
        "Timeout": 504,
    }.get(reason.group("reason"))


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def namespace() -> str:
    """The namespace this program runs in: env, then the pod's own, then the repo's."""
    return os.environ.get("GPU_MODE_NAMESPACE") or _read(NAMESPACE_FILE) or "gpu-mode"


def open_cluster(transport: str):
    """`auto` picks the in-cluster API when it is there, and kubectl everywhere else.

    Explicit `api`/`kubectl` exist so a failure can be attributed: "could not look" through a
    transport nobody chose is a worse message than "you asked for the API and there is none".
    """
    url = os.environ.get("KUBERNETES_API_URL", "").strip()
    token_file = os.environ.get("KUBERNETES_TOKEN_FILE", TOKEN_FILE)
    ca_file = os.environ.get("KUBERNETES_CA_FILE", CA_FILE)
    kubectl_binary = os.environ.get("GPU_MODE_KUBECTL", "kubectl")

    in_cluster_url = url
    if not in_cluster_url:
        host = os.environ.get("KUBERNETES_SERVICE_HOST", "").strip()
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "").strip()
        if host and port:
            in_cluster_url = f"https://[{host}]:{port}" if ":" in host else f"https://{host}:{port}"

    if transport == "kubectl":
        return KubectlTransport(kubectl_binary)
    if in_cluster_url:
        return ApiTransport(in_cluster_url, token=_read(token_file), ca_file=ca_file)
    if transport == "api":
        raise NoClusterAccess("--transport api needs KUBERNETES_API_URL or the in-cluster env")
    return KubectlTransport(kubectl_binary)


def get_or_none(cluster, path: str):
    """One object, or None when it does not exist.

    404 is an ANSWER (the mode object may legitimately be absent: `optional: true` makes that
    mean the CPU form). Everything else — 403, 500, a dead apiserver — is blindness, and must
    not be mistaken for "nothing is there", which would make the writer create over an object
    it never read.
    """
    try:
        return cluster.get(path)
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise


def read_cluster(cluster) -> tuple:
    """The three Lists the verdict is computed from: nodes, the canary's Jobs, its Pods."""
    space = namespace()
    nodes = [node_view(doc) for doc in items(cluster.get("/api/v1/nodes"))]
    jobs = items(cluster.get(f"/apis/batch/v1/namespaces/{space}/jobs"))
    pods = items(cluster.get(pods_path(space)))
    pod_phases: dict = {}
    for pod in pods:
        name = ((pod.get("metadata") or {}).get("labels") or {}).get("job-name")
        if name:
            pod_phases.setdefault(name, []).append((pod.get("status") or {}).get("phase") or "Unknown")
    return nodes, jobs, pod_phases


def read_app_objects(cluster) -> list:
    """Both objects of both apps, read BEFORE anything is written (decision 13)."""
    out = []
    for target in APPS:
        forms = get_or_none(cluster, configmap_path(target.namespace, target.forms_object))
        current = get_or_none(cluster, configmap_path(target.namespace, target.mode_object))
        out.append(AppObjects(target=target, forms=forms, current=current))
    return out


def read_state(cluster) -> tuple:
    """`(ledger, the object it came from)` — None, None when absent, unparsable or unversioned."""
    state = get_or_none(cluster, configmap_path(namespace(), STATE_CONFIGMAP))
    if state is None:
        return None, None
    return ledger_from_json(_data(state).get(STATE_KEY)), state


def write_state(cluster, ledger: Ledger, current: dict | None) -> bool:
    """Persist the ledger. False when it did not change (nothing is written in a steady state).

    `current` is what read_state saw, so the "unchanged" test is a byte comparison of the
    canonical JSON — not a guess about which fields matter.
    """
    text = ledger.to_json()
    path = configmap_path(namespace(), STATE_CONFIGMAP)
    if current is not None and _data(current).get(STATE_KEY) == text:
        return False
    if current is None:
        cluster.create(
            configmaps_path(namespace()),
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": STATE_CONFIGMAP, "namespace": namespace()},
                "data": {STATE_KEY: text},
            },
        )
    else:
        cluster.merge_patch(path, {"data": {STATE_KEY: text}})
    return True


def apply_mode_write(cluster, write: ModeWrite) -> None:
    """Send one planned write: the only place a RUN writes a mode object (one writer, one path).

    `set_lock` is the other writer and it is a human's (`mise run gpu-mode -- gpu|cpu`), which is
    the single exception decision 6 argues for; it writes the same object, the same two fields.
    """
    if not write.writes:
        return
    path = configmap_path(write.target.namespace, write.target.mode_object)
    if write.action == "created":
        cluster.create(configmaps_path(write.target.namespace), write.body)
    else:
        cluster.merge_patch(path, write.body)


@dataclass(frozen=True)
class CleanupTarget:
    """One pod decision 8 may delete: the app it belongs to, the pod, and the dead node it sits on."""

    app: str
    namespace: str
    pod: str
    node: str


def cleanup_plan(decision: Decision, objects: list, unready: set, pods_by_namespace: dict) -> list:
    """Decision 8's deletions, as pure selection over pods a PREVIOUS read already fetched.

    Empty unless this run declared the degrade (`decision.cleanup`), and then only what
    `stuck_pods` selects — the safety property lives there, not here. Keeping this pure is what
    lets `main()` read every pod list BEFORE it writes anything: the plan is arithmetic over
    data already in hand, so no read can hide behind a write.
    """
    if not decision.cleanup:
        return []
    targets = []
    for objs in objects:
        target = objs.target
        for name, node in stuck_pods(pods_by_namespace.get(target.namespace) or [], unready):
            targets.append(CleanupTarget(app=target.app, namespace=target.namespace, pod=name, node=node))
    return targets


def read_stuck_pods(cluster, objects: list) -> dict:
    """Both apps' pod lists, by namespace — a READ, and the reason it is its own function.

    Decision 8 needs to know which pod is wedged BEFORE anything is written (decision 13's
    read-then-act: a 403 here must not arrive after the ledger and the modes have moved).
    """
    return {objs.target.namespace: items(cluster.get(pods_path(objs.target.namespace))) for objs in objects}


def delete_pods(cluster, targets: list, log) -> list:
    """Decision 8's act: force-delete exactly the planned targets, loudly, and return them.

    The log line is the report now (`gpu_mode_forced_delete` is the same event as a series; no
    alert fires for it — decision 12's surface is three alertnames, see vmrule-mode.yaml), so it
    carries a marker worth grepping: `FORCED DELETE`, the app, the pod and the dead node.
    """
    if not targets:
        log(f"{PROGRAM}: nothing to force-delete — no pod of these apps is stuck on a NotReady node")
        return []
    log(
        f"{PROGRAM}: DECLARED cpu — force-deleting {len(targets)} pod(s) of {len({t.app for t in targets})} "
        f"app(s) stuck on NotReady node(s) {', '.join(sorted({t.node for t in targets}))} "
        f"(decision 8: a Recreate deadlocks on them; grep 'FORCED DELETE' for each)"
    )
    for target in targets:
        cluster.force_delete(pod_path(target.namespace, target.pod))
        log(
            f"{PROGRAM}: FORCED DELETE {target.namespace}/pod/{target.pod} on NotReady node {target.node} "
            f"(app {target.app}, cpu form): gracePeriodSeconds=0, once per declaration — "
            f"gpu_mode_forced_delete{{app=\"{target.app}\",node=\"{target.node}\",pod=\"{target.pod}\"}}=1"
        )
    return targets


# ── Metrics rendering (Prometheus text, VMSingle import) ─────────────────


def render_metrics(
    *,
    blind: bool,
    nodes=(),
    canary: CanaryResult | None = None,
    verdict: Verdict | None = None,
    writes=(),
    deletions=(),
) -> str:
    """One Prometheus text document for the VMSingle import endpoint.

    A blind run publishes the blind gauge and NOTHING else: a `gpu_available` or `gpu_mode`
    written from a run that could not read the cluster would be a claim about a cluster nobody
    looked at, and a stale value is indistinguishable from a real one. The per-node gauges exist
    so the fact-4 contradiction is visible on one panel: allocatable 4 next to canary 0 is a
    node that lies. `gpu_mode` is the LEVEL the transition alerts fire on (see the module
    docstring: one notification per edge is alertmanager's job, not a second notifier's).

    `writes` is the planner's own output and `deletions` the cleanup plan's: every gauge here is
    read off the objects this run decided about, so there is nothing to re-pack and no second
    description of the same facts to keep in step.
    """
    lines = []

    def declare(name: str, help_: str):
        lines.extend([f"# HELP {name} {help_}", f"# TYPE {name} gauge"])

    if blind:
        declare("gpu_mode_blind", "1 when this run could not read the cluster (a blind run publishes nothing else)")
        lines.append("gpu_mode_blind 1")
        return "\n".join(lines) + "\n"

    declare(
        "gpu_available",
        "1 when a node is Ready, uncordoned, carries no blocking taint and allocatable[nvidia.com/gpu] > 0, AND the CUDA canary succeeded",
    )
    lines.append(f"gpu_available {1 if verdict and verdict.form == 'gpu' else 0}")
    declare(
        "gpu_canary_succeeded",
        "1 when the newest finished CUDA canary Job succeeded and is fresh; 0 = failed or unproven",
    )
    lines.append(f"gpu_canary_succeeded {1 if canary and canary.state == 'succeeded' else 0}")
    declare("gpu_mode", "1 when the app is on the GPU form, 0 on the CPU form (what the runtime ConfigMap says)")
    for write in writes:
        labels = f'app="{_label(write.target.app)}",namespace="{_label(write.target.namespace)}"'
        lines.append(f"gpu_mode{{{labels}}} {1 if write.form == 'gpu' else 0}")
    declare("gpu_mode_manual", "1 when a human locked this app's mode (reason=manual): reported, not written")
    for write in writes:
        labels = f'app="{_label(write.target.app)}",namespace="{_label(write.target.namespace)}"'
        lines.append(f"gpu_mode_manual{{{labels}}} {1 if write.action == 'locked' else 0}")
    declare(
        "gpu_mode_forced_delete",
        "1 for a pod this component force-deleted while declaring a degrade (absent when nothing was deleted)",
    )
    for target in deletions:
        lines.append(
            f'gpu_mode_forced_delete{{app="{_label(target.app)}",node="{_label(target.node)}",'
            f'pod="{_label(target.pod)}"}} 1'
        )
    declare("gpu_node_allocatable", "nvidia.com/gpu allocatable per node, as the node object reports it (0 when absent)")
    for node in nodes:
        lines.append(f'gpu_node_allocatable{{node="{_label(node.name)}"}} {node.allocatable}')
    declare("gpu_node_usable", "1 when the node could satisfy nvidia.com/gpu at all (Ready, uncordoned, untainted, allocatable > 0)")
    for node in nodes:
        lines.append(f'gpu_node_usable{{node="{_label(node.name)}"}} {1 if node.offers_gpu else 0}')
    declare("gpu_mode_blind", "1 when this run could not read the cluster (a blind run publishes nothing else)")
    lines.append("gpu_mode_blind 0")
    return "\n".join(lines) + "\n"


def _label(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def push_metrics(url: str, body: str, timeout: float = HTTP_TIMEOUT_SECONDS) -> None:
    """POST to the VMSingle Prometheus-import endpoint.

    Push, not scrape: the verdict is computed once a minute by a Job that exits, and the series'
    lifetime should be owned by the pusher — a dead judge is then staleness, not absence.
    """
    request = urllib.request.Request(
        url, data=body.encode(), headers={"Content-Type": "text/plain"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status not in (200, 204):
                raise ApiError(f"import answered HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        raise ApiError(f"push to {url}: HTTP {exc.code}") from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        raise ApiError(f"push to {url}: {exc}") from exc


# ── Reporting ────────────────────────────────────────────────────────────


def _canary_summary(canary: CanaryResult) -> str:
    if canary.state == "unproven":
        return f"unproven ({canary.detail})"
    return f"{canary.state} (job {canary.job}, {canary.age_seconds:.0f}s old)"


def _node_summary(nodes: list) -> str:
    if not nodes:
        return "no nodes"
    return ", ".join(
        f"{node.name} allocatable={node.allocatable} ready={str(node.ready).lower()} "
        f"cordoned={str(node.cordoned).lower()} taints={','.join(node.taints) or 'none'}"
        for node in sorted(nodes, key=lambda node: node.name)
    )


def _objects_summary(writes: list) -> str:
    return " ".join(f"{write.target.app}={write.action}" for write in writes)


def report(
    verdict: Verdict,
    nodes: list,
    canary: CanaryResult,
    decision: Decision,
    writes: list,
    dry_run: bool = False,
    stream=sys.stdout,
) -> None:
    """The one line a human reads: the sample, the mode it produced, and what was done about it.

    Still ONE line on stdout (the family contract — the log has to stay greppable): everything
    that happened *to the cluster* (drift, locks, forced deletions, held evidence) goes to
    stderr, where a degraded run already writes.
    """
    offering = sum(1 for node in nodes if node.offers_gpu)
    where = (
        f"mode={decision.mode} ({decision.samples} samples, since {decision.since}); "
        f"objects: {_objects_summary(writes) or 'none'}"
        + ("; DRY RUN — nothing was written" if dry_run else "")
    )
    if verdict.form == "gpu":
        print(
            f"{PROGRAM}: OK — verdict=gpu {where}; node={verdict.node} allocatable={verdict.allocatable}; "
            f"canary={_canary_summary(canary)}; {len(nodes)} nodes, {offering} offering {GPU_RESOURCE}",
            file=stream,
        )
        return
    print(
        f"{PROGRAM}: DEGRADED — verdict=cpu {where}: {verdict.reason}; canary={_canary_summary(canary)}; "
        f"nodes: {_node_summary(nodes)}",
        file=stream,
    )


def report_actions(writes: list, stream=sys.stderr) -> None:
    """Every write, hold, drift and lock, one line each — the Job's log is the incident record.

    A steady run says nothing here: the OK/DEGRADED line already summarises the objects, and a
    per-minute chatty log is a log nobody reads on the day it matters.
    """
    for write in writes:
        if write.action == "unchanged":
            continue
        print(f"{PROGRAM}: {write.detail}", file=stream)


# ── The manual lock (decision 6) ────────────────────────────────────────


def set_lock(cluster, operation: str, now: float) -> int:
    """`mise run gpu-mode -- gpu|cpu|auto`: the one deliberately human write — and it MOVES them.

    `gpu`/`cpu` write the form's BODY into `data["values.yaml"]` and the four annotations
    (`reason=manual`, the human's `verdict`, `since`, `samples=0` because no sample supports a
    human's decision). Annotations alone would leave the app on the form it was already running
    while the annotation, `gpu_mode` and GPUModeDegraded all described the other one — a lock
    that lies is worse than no lock. `auto` clears the reason ALONE: the body stays where the
    lock put it and the next scheduled run converges it (and the other three annotations) to the
    verdict, which the ledger kept tracking the whole time.

    Every read happens before the first write, and a plural object that cannot be read aborts the
    whole command with exit 2 having written NOTHING: half a lock (one app moved) or a lock with
    no body behind it is the state nobody wants to debug.
    """
    if operation == AUTO:
        annotations = {ANNOTATION_REASON: AUTO}
    else:
        annotations = {
            ANNOTATION_REASON: MANUAL,
            ANNOTATION_VERDICT: operation,
            ANNOTATION_SINCE: iso(now),
            ANNOTATION_SAMPLES: "0",
        }

    # The bodies first, all of them: a lock you cannot make true is refused, not half-applied.
    bodies: dict = {}
    if operation != AUTO:
        try:
            for target in APPS:
                forms = get_or_none(cluster, configmap_path(target.namespace, target.forms_object))
                if forms is None:
                    raise BlindError(
                        f"{target.namespace}/{target.forms_object} is not there — the git-declared forms "
                        "are the only source of a body"
                    )
                key = f"{operation}.yaml"
                if key not in _data(forms):
                    raise BlindError(f"{target.namespace}/{target.forms_object} has no {key!r} key")
                bodies[target.mode_object] = _data(forms)[key]
        except (BlindError, NoClusterAccess, ApiError, KeyError, ValueError) as exc:
            print(
                f"{PROGRAM}: cannot lock to {operation} — {exc}. NOTHING was written: a lock whose body "
                "could not be read would say one form while the app ran the other. Use `auto` or fix the "
                "plural object first.",
                file=sys.stderr,
            )
            return 2

    failures = 0
    for target in APPS:
        path = configmap_path(target.namespace, target.mode_object)
        patch: dict = {"metadata": {"annotations": annotations, "labels": dict(WATCH_LABELS)}}
        if target.mode_object in bodies:
            patch["data"] = {"values.yaml": bodies[target.mode_object]}
        try:
            cluster.merge_patch(path, patch)
        except ApiError as exc:
            failures += 1
            print(
                f"{PROGRAM}: cannot {'release' if operation == AUTO else 'lock'} "
                f"{target.namespace}/{target.mode_object} — {exc}",
                file=sys.stderr,
            )
            continue
        if operation == AUTO:
            print(
                f"{PROGRAM}: release — {target.namespace}/{target.mode_object} is reason=auto again; "
                "the next run (≤1 min) converges body and verdict"
            )
        else:
            print(
                f"{PROGRAM}: LOCK — {target.namespace}/{target.mode_object} now carries the {operation} "
                f"form and reason=manual, since {iso(now)}; the controller reports but does not write it "
                "until `mise run gpu-mode -- auto`"
            )
    if failures and failures == len(APPS):
        print(
            f"{PROGRAM}: no mode object could be updated — nothing has written one yet? The writer "
            "creates it on its first run (kubectl -n jellyfin get cm jellyfin-gpu-mode)",
            file=sys.stderr,
        )
    return 2 if failures else 0


# ── The run ─────────────────────────────────────────────────────────────


def blind(import_url: str, message: str) -> int:
    """Decision 13, once: say what could not be read, publish the blind gauge, touch nothing."""
    print(f"{PROGRAM}: {message}", file=sys.stderr)
    if import_url:
        try:
            push_metrics(import_url, render_metrics(blind=True))
        except ApiError as exc:
            print(f"{PROGRAM}: {exc}", file=sys.stderr)
    return 2


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description=(
            "Judge whether this cluster can run a pod requesting nvidia.com/gpu, debounce the "
            "answer into a mode, and (with --write) put the apps' forms where helm-controller "
            "reads them."
        ),
    )
    # Single-shot by construction: the whole verdict comes from three List reads. --once exists
    # so the documented one-command local run says what it does instead of implying a daemon.
    parser.add_argument("--once", action="store_true", help="run one pass and exit (the only mode)")
    parser.add_argument(
        "operation",
        nargs="?",
        choices=("gpu", "cpu", AUTO),
        help=(
            "lock both apps on a form — writes that form's body and reason=manual into both mode "
            "objects — or `auto` to release the lock and let the next run converge"
        ),
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="actually write the ledger and the mode ConfigMaps (the CronJob's flag; without it a run only reports)",
    )
    parser.add_argument(
        "--transport",
        choices=("auto", "api", "kubectl"),
        default="auto",
        help="how to reach the apiserver: the in-cluster API, kubectl, or whatever is available (default)",
    )
    args = parser.parse_args(argv)

    import_url = os.environ.get("VMSINGLE_IMPORT_URL", "")

    try:
        cluster = open_cluster(args.transport)
    except NoClusterAccess as exc:
        print(f"{PROGRAM}: no cluster access — {exc}", file=sys.stderr)
        return 2

    if args.operation:
        try:
            return set_lock(cluster, args.operation, time.time())
        except NoClusterAccess as exc:
            print(f"{PROGRAM}: no cluster access — {exc}", file=sys.stderr)
            return 2

    now = time.time()

    try:
        nodes, jobs, pod_phases = read_cluster(cluster)
        objects = read_app_objects(cluster)
        ledger, state_object = read_state(cluster)
    except NoClusterAccess as exc:
        print(f"{PROGRAM}: no cluster access — {exc}", file=sys.stderr)
        return 2
    except (ApiError, KeyError, ValueError) as exc:
        return blind(import_url, f"cannot read the cluster — {exc}. Nothing was written.")

    canary = canary_result(jobs, pod_phases, now=now, max_age_seconds=CANARY_MAX_AGE_SECONDS)
    verdict = judge(nodes, canary)

    if ledger is None:
        ledger = seed_ledger(objects, now)
    decision = decide(ledger, verdict.form, now)

    try:
        writes = [mode_plan(objs, decision) for objs in objects]
    except BlindError as exc:
        return blind(import_url, f"cannot judge the forms — {exc}. Nothing was written.")

    # Decision 8's LAST reads, still ahead of the first write: the pods it may delete must be
    # known before the ledger and the modes move, or a 403 here would report blindness after a
    # partial write — and possibly after a deletion. The selection itself is pure (cleanup_plan).
    unready = unready_nodes(nodes)
    pods_by_namespace: dict = {}
    if decision.cleanup and unready:
        try:
            pods_by_namespace = read_stuck_pods(cluster, objects)
        except NoClusterAccess as exc:
            print(f"{PROGRAM}: no cluster access — {exc}", file=sys.stderr)
            return 2
        except (ApiError, KeyError, ValueError) as exc:
            return blind(import_url, f"cannot read the apps' pods — {exc}. Nothing was written.")
    cleanup = cleanup_plan(decision, objects, unready, pods_by_namespace)

    deletions: list = []
    try:
        if args.write:
            # Order matters: the ledger (with its cleanup guard) first, so a crash mid-run
            # cannot repeat the force-delete; then the modes; then the deletions they declared.
            write_state(cluster, decision.ledger, state_object)
            for write in writes:
                apply_mode_write(cluster, write)
            if decision.cleanup:
                deletions = delete_pods(cluster, cleanup, log=lambda m: print(m, file=sys.stderr))
    except NoClusterAccess as exc:
        report_actions(writes)
        print(f"{PROGRAM}: no cluster access — {exc}", file=sys.stderr)
        return 2
    except (ApiError, KeyError, ValueError) as exc:
        # A write that did not land is not a verdict: the cluster is now in a state nobody
        # described. The next run converges it (the modes are compared, not remembered).
        report_actions(writes)
        return blind(
            import_url,
            f"cannot write the mode — {exc}. Whatever was written stays written and the next run "
            "converges it; nothing further was attempted.",
        )

    if import_url:
        body = render_metrics(blind=False, nodes=nodes, canary=canary, verdict=verdict, writes=writes, deletions=deletions)
        try:
            push_metrics(import_url, body)
        except ApiError as exc:
            # The verdict still prints — the evidence matters even when the pipe is broken. But
            # the exit code must say the PIPELINE failed: a 0/1 would read as "published" on a
            # run that published nothing.
            report_actions(writes)
            report(verdict, nodes, canary, decision, writes, dry_run=not args.write, stream=sys.stderr)
            print(f"{PROGRAM}: {exc}", file=sys.stderr)
            return 2

    report_actions(writes)
    if not args.write:
        print(
            f"{PROGRAM}: dry run (no --write): nothing was written; add --write to apply"
            + (
                " — and this run declares cpu, so it would also force-delete these apps' pods wedged on a "
                "NotReady node (decision 8)"
                if decision.cleanup
                else ""
            ),
            file=sys.stderr,
        )

    if verdict.form == "gpu":
        report(verdict, nodes, canary, decision, writes, dry_run=not args.write)
        return 0
    report(verdict, nodes, canary, decision, writes, dry_run=not args.write, stream=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
