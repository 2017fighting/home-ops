"""Audit Running pods for image references into the retired LAN registry (#267).

The cluster-side twin of a gate the git face has already had: ADR-0026 D4's
retired-registry tombstone banned two literals — `harbor.example.com` and the path
`truenas/zot` — from every live surface of the repo, and that ban's record still
names them (scripts/lint.py's module docstring, check 15, retired with its own
subject in #228). Its reach was git, and that is the gap this audit exists for,
because the 2026-11-17 drill (#264, filed as #267) proved the retired host
survived retirement in exactly the places no git scan can look:

  - **admission-time injection.** k8tz's mutating webhook rewrites every Pod at
    creation to add a `k8tz` init container whose image comes from the webhook's
    own `--bootstrap-image` flag — a ref that lived in a Helm release rendered
    before the retirement, so every newly created pod inherited it even when the
    app's own image was already upstream (the fix is the explicit image pin in
    infrastructure/k8tz/helmrelease.yaml, which writes the injection source into
    git where the tombstone can see it);
  - **stale live templates.** ADR-0026/#226 re-pointed the repo's chart refs
    upstream, but a HelmRelease whose *values* did not change was not re-rendered,
    so controllers kept templating the old host long after git was clean
    (vaultwarden, openlist, metrics-server, truenas-csi and others — every one of
    them Running on node-local containerd cache alone);
  - **bootstrap-owned objects.** kube-dns is owned by the Talos bootstrap, not by
    this repo, and its literal rewrite never had a git half to fix (#269).

WHY ONLY RUNNING PODS. The failure mode this exists to catch is the silent one: a
pod whose image ref points at a registry that answers 502 and keeps running only
because its node's containerd cache holds the layers — until a reschedule lands it
on a node that does not, and it is ImagePullBackOff. A Pending pod in that state
already announces itself in its own status; a Succeeded or Failed pod is history
whose spec is frozen at creation and which the API ages out on its own, so
counting it would keep this audit red forever after every controller is clean —
the "train the reader to ignore it" trap the family's substrate rule exists to
avoid (see pv-audit's unclaimed-but-declared case, ADR-0016). Running is the set
that can still blow up on a reschedule, so Running is the set that gets reported.

Scope is every container class a pod spec can carry — `initContainers` first,
because that is where the k8tz injection lands and the reason a naive
"spec.containers" walk reported the 2026-11-17 inventory as clean.

Exit:   the family's 0/1/2 (scripts/outcome.py), with this member's caveat: an empty read, or
        a read of only terminated pods, is exit 2 — a cluster the API answers for always has
        Running pods, so either shape is a broken read rather than a fact, and never a clean audit.

Streams: `emit` splits them (scripts/outcome.py): everything is diagnostic except the single
thing on stdout — so findings can be read as a work queue without losing the object coordinates.

Usage:  mise run image-audit

NOT in validate.sh: scripts/validate.sh is offline by design, and this needs the
live cluster — the same posture as ns-audit/pv-audit/va-audit/pvc-audit. Its CLI
contract (exit codes, which stream carries what) is pinned offline by the tests
in scripts/tests/test_image_audit.py against a captured fixture, so the offline pass
still proves the interface even though it cannot prove the cluster.
"""

import sys
from dataclasses import dataclass

from outcome import Outcome, Refusal, emit, refuse_empty, run_cli
from sources import SOURCES, Sources

PROGRAM = "image-audit"

# The retired-registry literal set — NOT invented here. It is the same two-string
# set the git-face tombstone banned (ADR-0026 D4: "the literal harbor.example.com
# and the path truenas/zot"), whose record lives on in scripts/lint.py's module
# docstring after the check itself retired with its subject (#228). Matching is a
# substring on the whole image reference, which is what that ban's semantics were:
# the host matches any mirror-path prefix the registry ever used (`/quay/`,
# `/dockerio/`, `/ghcr/`, `/k8s/`), and the path matches the registry's own image
# (`ghcr.io/truenas/zot…`) should it ever reach a pod spec. If one of these ever
# needs to change, both places change together or they are not sharing semantics.
RETIRED_LITERALS = ("harbor.example.com", "truenas/zot")

# Every container class a pod spec can carry, ordered so initContainers is read
# first: that is where k8tz's webhook injection lands, and a walk that started at
# spec.containers reported the #267 inventory as clean.
CONTAINER_CLASSES = ("initContainers", "containers", "ephemeralContainers")


def retired_hits(image: str) -> list[str]:
    """Which retired literals an image reference carries (usually 0 or 1)."""
    return [literal for literal in RETIRED_LITERALS if literal in image]


@dataclass(frozen=True)
class Assessment:
    """What the image audit found: how many pods could still be rescheduled, and the refs."""

    running: int
    findings: tuple[tuple[str, str, str, str], ...]  # ns, pod, container, image


def judge(items: list[dict]) -> Assessment | Refusal:
    """Pure Running-pod image scan — total, so a broken read is a value."""
    if not items:
        return refuse_empty("pods")

    findings: list[tuple[str, str, str, str]] = []  # ns, pod, container, image
    running = 0
    for pod in items:
        # Running only — see the docstring for why a terminated pod's frozen spec
        # is deliberately out of scope.
        if (pod.get("status") or {}).get("phase") != "Running":
            continue
        running += 1
        meta = pod.get("metadata") or {}
        for container_class in CONTAINER_CLASSES:
            for container in (pod.get("spec") or {}).get(container_class) or []:
                image = container.get("image") or ""
                if retired_hits(image):
                    findings.append((meta.get("namespace"), meta.get("name"), container.get("name"), image))

    if running == 0:
        return Refusal(
            reason=f"{len(items)} pods read and none Running — refusing to report a clean audit"
        )
    return Assessment(running=running, findings=tuple(sorted(findings)))


def render(assessment: Assessment) -> Outcome:
    """The image audit's report: the coordinates, and why deleting the pod is not the fix."""
    if not assessment.findings:
        return Outcome.clean(
            f"OK — {assessment.running} Running pods, no image references into the retired registry",
        )

    affected = {(ns, pod) for ns, pod, _, _ in assessment.findings}
    details = [
        f"    {ns}/{pod}/{container}: {image}"
        for ns, pod, container, image in assessment.findings
    ]
    return Outcome.found(
        summary=(
            f"{len(assessment.findings)} image reference(s) into the retired registry "
            f"({', '.join(RETIRED_LITERALS)}) across {len(affected)} Running pod(s):"
        ),
        details=tuple(details),
        epilogue=(
            "\n"
            "  These pods run only on node-local containerd cache: the registry answers\n"
            "  502, so any reschedule to a node without a local copy is ImagePullBackOff.\n"
            "  The ref lives in the controller's template (a release Helm has not\n"
            "  re-rendered since ADR-0026) or was injected at admission (k8tz's\n"
            "  bootstrap image) — the pod itself is not the source, so deleting pods\n"
            "  alone repeats the finding. See #267 and ADR-0026."
        ),
    )


def main(*, reads: Sources = SOURCES) -> int:
    """Read every pod, judge it, report. The environment arrives as `reads` (CONTEXT.md "Source")."""
    listing = reads.kubectl("get", "pods", "-A")
    judged = judge(listing.get("items") or [])
    if isinstance(judged, Refusal):
        return emit(PROGRAM, Outcome.from_refusal(judged))
    return emit(PROGRAM, render(judged))


if __name__ == "__main__":
    sys.exit(run_cli(PROGRAM, main))
