"""Audit the cluster for namespaces no manifest declares (#74; a Python member since #334).

WHY THIS IS NOT IN scripts/lint.py: lint is the offline pre-push gate — it never touches the
cluster, which is what lets it run in CI and on a laptop with no kubeconfig. An invariant about
objects THAT ONLY EXIST IN THE CLUSTER cannot live there, so it lives here and is run
deliberately (`mise run ns-audit`).

THE GAP THIS CLOSES. lint asserts that every namespace the repo DECLARES carries the
prune-disabled marker. That check is correct but has a blind spot one level out — a namespace
that exists in the cluster and is declared NOWHERE is invisible to it. Four such namespaces had
accumulated (dls, drawio, multica, paseo — all debris from app removals whose protected
namespaces outlived their apps), and the failure mode was silent by construction: nothing was
wrong with any manifest, so every check stayed green while the cluster accumulated orphans.

THE TWO BEHAVIOURS THE BASH ORIGINAL WAS BUILT AROUND, both kept exactly:

  - a failed read is NEVER a finding. That distinction is the whole reason the family has three
    exit codes rather than two, and it is argued once in scripts/outcome.py. The bash version
    broke it twice; the second break (a failed `kubectl get ns` exiting 1 under `set -e` with
    `pipefail`, i.e. a broken read reading as a detection) is now unreachable rather than merely
    pinned, because the read goes through kubectl_json and that can only exit 2.
  - an EMPTY declared set is a bug in this script, not a clean cluster. Verified on the bash
    original: without the guard, an empty derivation reports every namespace as undeclared and
    exits 1 — the right direction (nothing passes silently) and the wrong diagnosis, sending the
    reader after orphans that do not exist.

THE ALLOW-LIST IS DATA (`ALLOW` below), every entry carrying its reason, and the test suite
asserts both halves of that: no entry without a stated reason, and no dead entry (a name this
repo declares anyway would make the entry a lie about what is unexplained). In bash it was an
`ALLOW='flux-system cilium-secrets'` string whose reasons were prose a reader had to trust —
which was not the problem with it; the problem was that nothing could check it. The matching is
still by NAME, so the accepted cost stands: a future namespace legitimately reusing one of these
names would be silently ignored. Both names are structural (Flux's own home, and a
chart-owned namespace), so a new app taking either would be the anomaly, and each entry says why.

THE CONTENT COUNT, and why a COUNT. Each finding summarises what is inside, so the reader can
tell debris from something deliberate. A count, not a listing: a namespace like flux-system holds
hundreds of objects, and dumping them buries the finding (verified — it did). Everything
Kubernetes itself creates in every namespace (the CA-bundle ConfigMap and the default
ServiceAccount) is excluded, so "0" really means "only defaults" and the reader can act on it
without opening the namespace. Counted over an explicit kind list rather than `get all`, which
omits ConfigMaps, Secrets, PVCs and RBAC.

CUSTOM RESOURCES ARE NOT IN THAT LIST, so "0" from it is a claim about the built-ins only — a
namespace holding nothing but an HTTPRoute, a Cilium policy or a CNPG Cluster would read as "only
the auto-created defaults", i.e. as debris (VERIFIED on the bash original: an HTTPRoute-only
namespace reported 0). Since this number is what a reader uses to choose between deleting and
investigating, the cheap pass is followed by a thorough one before the word "empty" is used —
only on the 0 path, so the common non-empty case stays one kubectl call.

ONE DELIBERATE CHANGE FROM BASH: an uncountable namespace now SAYS SO. The bash count degraded
every failure to 0 — load-bearing for the report itself (`2>/dev/null || true`: a non-zero
kubectl — an RBAC denial, a Terminating namespace — bubbled out of the assignment and killed the
audit after its header, printing neither the per-namespace lines nor the footer), but the degraded
0 then printed the same words as a real zero, which is exactly the "could not look" vs "nothing
there" collapse the three codes exist to prevent. Here the report still completes and still exits
1, and that one finding says its contents could not be read, with the cause indented beneath it —
a third wording, so neither exit code moves.

SCOPE, and why it deliberately differs from lint's. This walk includes `terraform/`, which lint's
MANIFEST_ROOTS does not. The two answer different questions and must NOT be aligned: lint asks
"does each namespace declared in a FLUX-MANAGED manifest carry the prune marker?", so its scope is
what Flux applies; this asks "is each live namespace declared SOMEWHERE, i.e. deliberate?" — and a
namespace declared by a Terraform-rendered manifest is deliberate even though no Flux marker
protects it, because nothing in Flux owns it to prune. Aligning them would make this report such a
namespace as an orphan forever. Both scopes currently yield the same 15 namespace documents
(`terraform/` contributes none today: the inline Cilium manifests that used to declare
`cilium-secrets` went when Cilium became Flux-managed, and the chart declares that namespace from
its own templates rather than from a file here), so the difference is latent rather than live. It
is a decision rather than an accident, which is why the derivation test holds a Terraform-only
namespace.

WHICH FILES ARE READ, and why it is the SAME answer as lint's (#330): what git is tracking. That
is the one thing the two MUST agree on, even though WHAT they look for differs (above). Until
#334's rewrite this derivation walked the working tree (`glob`), so an UNTRACKED
`apps/fakeapp/namespace.yaml` on a developer's disk made a live `fakeapp` namespace read as
declared — and the audit, whose whole output is "which live namespaces should a human look at",
said nothing about it. But the cluster will never have that file: the lint refuses to push until
it is staged and Flux applies only what is pushed, so as far as the CLUSTER is concerned the
namespace IS an orphan. Reading the index is what makes the audit's answer describe the cluster
rather than one checkout. The consequence a reader will trip on: a namespace you have just
written a declaration for, but not yet `git add`ed, still reports as undeclared until you stage
it — the same moment it becomes pushable. A root that is not a git checkout is cannot-run (exit
2, `Unreadable`), not a walk: a fallback to the tree would be the second reader again.

THE SEAM. `declared_namespaces(root)` is the whole offline half — pure filesystem, no cluster —
and `main()` is the whole cluster half, reading through the Source's `kubectl` verb and nothing
else. #334 exists for that split: the contract suite now crosses the seam (a temporary manifest
tree for the derivation, a stubbed kubectl for the read) instead of stubbing a shell script's
pipelines and its space-delimited hand-off, and the allow-list became assertable data. It also
ended the family's one member that could not import outcome at all. Since #450 the cluster
half is split again the way every member's is: `judge()` is the pure judgement (total, so a read
that came back empty is a `Refusal` value), `render()` writes this audit's sentences, and `main()`
is the only place that reads the cluster.

Usage:  mise run ns-audit
Exit:   the family's 0/1/2 (scripts/outcome.py), with this member's caveat: 2 also covers
        the App Registry or git's index being unreadable (there is no declaration set without
        them) and a declared set that derives empty. A manifest this script cannot PARSE is not
        in that list — it is skipped on purpose (a file this script cannot read is lint's problem,
        and lint fails the push over it), which is why the derived set is also asserted non-empty.
Streams: `emit` splits them (scripts/outcome.py): the single OK line on stdout, everything
        diagnostic on stderr — so `mise run ns-audit > /dev/null` still shows the report.
Tests:  scripts/tests/test_ns_audit.py, offline, in scripts/validate.sh: the shared CLI contract
        against a stubbed kubectl (NsAuditContract), and — by importing this module — the
        derivation's own rules over temporary trees (NsAuditDerivation) and the allow-list's
        (NsAuditAllowList). That last pair is the seam #334 buys: neither needs a cluster.
"""

import os
import sys
from dataclasses import dataclass

from outcome import (
    CouldNotLook,
    Outcome,
    Refusal,
    emit,
    refuse_blank_derivation,
    refuse_empty,
    run_cli,
)
from manifests import load_yaml_docs, tracked_yaml_docs
from sources import SOURCES, Sources

# The git reader (`reporead.git_ls_files` & `reporead.resourceset_inputs`, via
# `manifests.tracked_yaml_docs` for the file walk): ONE `git ls-files` between every tool that
# reads the tree, so untracked files never mask orphaned cluster namespaces (#330). The reader is
# `scripts/reporead.py` rather than the lint's module — this audit is not the lint, and until
# 2026-12-05 it imported `lintrepo` and translated that module's `CannotRun` here.
import reporead

PROGRAM = "ns-audit"
REPOSITORY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The manifest trees that can declare a namespace. `terraform/` is here ON PURPOSE and is the one
# difference from lint's scope — see this module's docstring, and DECLARING_ROOTS' test.
DECLARING_ROOTS = ("apps", "infrastructure", "clusters", "terraform")

# The App Registry, repo-relative: its rows are declarations too, because the registry renders one
# namespace per row through spec.steps (the template that owns the prune markers). It is read on
# its own rather than through the walk above because a row is not a document — nothing on disk
# says `kind: Namespace` for an app.
REGISTRY = reporead.APP_REGISTRY

# Namespaces that are legitimately undeclared, WITH THE REASON. ANY exception must be recorded
# here or it becomes indistinguishable from drift — this mapping IS the documentation for why
# these are not bugs, and the test suite asserts that every entry still says why and is still
# undeclared. Matched by NAME (not by prefix): see the docstring for the accepted cost of that.
#
#   name: why it is undeclared, and what a reader must know before "fixing" it
ALLOW: dict[str, str] = {
    "flux-system": (
        "bootstrapped before Flux exists; it is the namespace Flux itself runs in, so nothing "
        "Flux manages could create it"
    ),
    "cilium-secrets": (
        "rendered by the Cilium chart's own templates, not by any manifest in this repo — so no "
        "walk of this tree can see it (the chart is Flux-managed since 2026-10-31, and its label "
        "on the live namespace still reads helm.toolkit.fluxcd.io/name: cilium). It holds real "
        "RBAC (2 Roles + 2 RoleBindings for TLS interception), so it is deliberate rather than "
        "empty, and no file here should declare it: a second writer is exactly what the "
        "prune-marker invariant exists to prevent (ADR-0016)"
    ),
}

# Kubernetes owns these names in every cluster, so they are never a finding: `default` predates
# every manifest (and is not declared by this repo either), and `kube-*` is the control plane's.
KUBE_OWNED_NAMES = frozenset({"default"})
KUBE_OWNED_PREFIX = "kube-"

# The explicit kind list the count uses. `get all` would be shorter and is wrong: it omits
# ConfigMaps, Secrets, PVCs and RBAC — which is most of what a debris-checking reader needs.
COUNTED_KINDS = "all,cm,secret,pvc,sa,role,rolebinding"
# The two objects Kubernetes itself creates in every namespace. Excluded from the count so that
# "0" means "only the auto-created defaults" rather than "Kubernetes was here".
AUTO_CREATED = frozenset({("ConfigMap", "kube-root-ca.crt"), ("ServiceAccount", "default")})
# The built-in list already covers these two kinds, so the custom pass skips them: re-reading them
# would only re-count kube-root-ca.crt and default, which are excluded anyway.
BUILTIN_KINDS_IN_CUSTOM_PASS = frozenset({"configmaps", "serviceaccounts"})


def namespace_documents(root: str) -> set[str]:
    """Names declared by a `kind: Namespace` document in any TRACKED file under DECLARING_ROOTS.

    Read as documents rather than grepped, so a comment mentioning a name does not count as a
    declaration — the same reasoning lint uses for its own scans. The FILE list is git's, for
    the reason the module docstring gives: an untracked declaration describes a namespace the
    cluster will never have, so it must not hide a live one from this report.
    """
    names: set[str] = set()
    for _rel, docs in tracked_yaml_docs(root, DECLARING_ROOTS, program_hint=PROGRAM):
        for doc in docs:
            if isinstance(doc, dict) and doc.get("kind") == "Namespace":
                name = (doc.get("metadata") or {}).get("name")
                if isinstance(name, str) and name:
                    names.add(name)
    return names


def registry_rows(root: str) -> set[str]:
    """The namespace each App Registry row renders — the row IS the declaration.

    Verifies the registry is tracked in git's index and raises CouldNotLook if untracked or
    unreadable: unlike a manifest, an absent or unreadable registry means 27 of this repo's 42
    namespaces vanish and report as orphans, which is a broken run, not a finding.
    """
    try:
        tracked = reporead.git_ls_files(root)
    except reporead.RepoReadError as err:
        raise CouldNotLook(f"not a git checkout, or git could not list it: {err.err}") from err
    if "clusters/home/app-registry.yaml" not in tracked:
        raise CouldNotLook("clusters/home/app-registry.yaml is not tracked in git's index")
    documents = load_yaml_docs(os.path.join(root, REGISTRY), program_hint=PROGRAM)
    names: set[str] = set()
    for doc in documents:
        if not isinstance(doc, dict) or doc.get("kind") != "ResourceSet":
            continue
        for row in reporead.resourceset_inputs(doc):
            if row["name"]:
                names.add(row["name"])
    return names


def declared_namespaces(root: str = REPOSITORY) -> set[str]:
    """Every namespace this repo declares: a TRACKED Namespace document, or an App Registry row.

    The offline half of this audit, and the seam the contract suite crosses: `root` is a
    parameter so a test can point it at a temporary CHECKOUT instead of this one, and the
    function never touches the cluster. Raises `CouldNotLook` for the inputs whose absence is a
    broken run rather than a skip: the registry and git's index.
    """
    return namespace_documents(root) | registry_rows(root)


def is_reportable(name: str, declared: set[str]) -> bool:
    """Whether a live namespace is this audit's business."""
    if name in KUBE_OWNED_NAMES or name.startswith(KUBE_OWNED_PREFIX):
        return False
    if name in ALLOW:
        return False
    return name not in declared


def _counted(items: list) -> int:
    """Objects in a list, minus the two Kubernetes creates in every namespace."""
    return sum(
        1
        for item in items
        if ((item.get("kind"), (item.get("metadata") or {}).get("name")) not in AUTO_CREATED)
    )


def qualified_name(resource: dict) -> str:
    """`<plural>` for a core kind, `<plural>.<group>` for anything else.

    The APIResourceList's `name` field is the PLURAL ONLY (`httproutes`), while the qualified form
    is what `kubectl get` needs and what `api-resources -o name` prints — and the difference is not
    cosmetic: `pods` and `pods.metrics.k8s.io` are two resources whose JSON `name` is the same
    string, so asking for the bare plural would silently count one kind and skip the other (pods
    and PodMetrics here). Composed rather than taken from `-o name`, because `-o name` is text and
    the family reads documents.
    """
    name = resource.get("name") or ""
    group = resource.get("group") or ""
    return f"{name}.{group}" if group else name


def custom_types(listing: dict) -> list[str]:
    """The qualified names in an APIResourceList, minus the kinds the cheap pass already counted.

    Pure, and separated from the read that fetches it, so the composition rule below is testable
    without a cluster — it is the part that is easy to get quietly wrong. The document is what the
    family's read verb returns for `api-resources` (`-o json`): a name list would be a second
    parsing path beside it, which is exactly what a bash member used to be.
    """
    names = [
        qualified_name(r) for r in listing.get("resources") or [] if isinstance(r, dict) and r.get("name")
    ]
    return [n for n in names if n not in BUILTIN_KINDS_IN_CUSTOM_PASS]


def contents_of(namespace: str, *, reads: Sources = SOURCES) -> tuple[int | None, str | None]:
    """(how many objects live in one namespace, None), or (None, reason it could not be read).

    Two passes, and the second only on the 0 path — see this module's docstring for why the cheap
    pass is not allowed to be the last word on the word "empty".

    A namespace this cannot read is a WARNING on an already-found namespace, not a refusal of the
    whole audit, so the tolerance lives here at the call site rather than in the port: the Source
    offers one raising verb, and this is the one judge that decides an unanswered detail is still
    worth reporting. That is the same call `CONTEXT.md` "Outcome" makes about a refused detail.
    """

    def fetch(*args: str) -> tuple[dict | None, str | None]:
        try:
            return reads.kubectl(*args), None
        except CouldNotLook as err:
            return None, str(err)

    listed, reason = fetch("get", COUNTED_KINDS, "-n", namespace)
    if listed is None:
        return None, reason
    count = _counted(listed.get("items") or [])
    if count:
        return count, None
    listing, reason = fetch("api-resources", "--verbs=list", "--namespaced")
    if listing is None:
        return None, reason
    types = custom_types(listing)
    if not types:
        return 0, None
    extra, reason = fetch("get", ",".join(types), "-n", namespace)
    if extra is None:
        return None, reason
    return _counted(extra.get("items") or []), None


@dataclass(frozen=True)
class Assessment:
    """The namespace audit's judgement: what is live, and which live names nothing declares.

    `declared` is the count rather than the set: the OK line is its only reader, and carrying a
    set would invite a caller to re-derive the very thing the judge just decided.
    """

    live: tuple[str, ...]
    undeclared: tuple[str, ...]
    declared: int


def judge(ns_items: list[dict], declared: set[str]) -> Assessment | Refusal:
    """Pure namespace audit judgement — total, so an unreadable input is a value.

    The two refusals are the family's sentences (`refuse_blank_derivation`,
    `refuse_empty`); which one fires first is the order `main()` used to spell out twice, and it
    is still the order here: a blank DERIVATION is a broken script before an empty READ is a
    fact about the cluster.
    """
    if not declared:
        return refuse_blank_derivation("namespaces")
    live = tuple(
        namespace["metadata"]["name"]
        for namespace in ns_items
        if (namespace.get("metadata") or {}).get("name")
    )
    if not live:
        return refuse_empty("namespaces")
    return Assessment(
        live=live,
        undeclared=tuple(sorted(name for name in live if is_reportable(name, declared))),
        declared=len(declared),
    )


def render(assessment: Assessment, contents: dict[str, tuple[int | None, str | None]]) -> Outcome:
    """The namespace audit's report: the counts it looked up, and ADR-0016's advice."""
    if not assessment.undeclared:
        return Outcome.clean(
            f"OK — {len(assessment.live)} live namespaces, all accounted for "
            f"({assessment.declared} declared, {len(ALLOW)} allow-listed, kube-* ignored)",
        )

    details: list[str] = []
    for name in assessment.undeclared:
        count, reason = contents[name]
        if count is None:
            # Distinct from 0 on purpose: see "ONE DELIBERATE CHANGE FROM BASH" in the docstring.
            details.append(
                f"    {name} — contents could not be read, needs a human: not obviously debris"
            )
            details.append(f"      {reason}")
        elif count == 0:
            details.append(f"    {name} — no resources (only the auto-created defaults)")
        else:
            details.append(
                f"    {name} — {count} resource(s), needs a human: not obviously debris"
            )

    return Outcome.found(
        summary=(
            f"{len(assessment.undeclared)} namespace(s) exist in the cluster and are declared nowhere:"
        ),
        details=tuple(details),
        epilogue=(
            "\n  Each is either debris from a removed app (delete it, and any Released PVs it\n"
            "  left behind) or deliberate and missing from the allow-list in\n"
            "  scripts/ns-audit.py (add it with the reason). See ADR-0016."
        ),
    )


def main(*, root: str = REPOSITORY, reads: Sources = SOURCES) -> int:
    """Derive from the checkout at `root`, judge the cluster, report.

    `root` is an input rather than a Source: the checkout is what this member JUDGES, and the
    empty-checkout case proves the no-read-when-blank rule end to end without binding a global.
    """
    try:
        declared = declared_namespaces(root)
    except CouldNotLook as err:
        raise CouldNotLook(
            f"cannot derive the declared set — the App Registry, or git's index ({err})"
        ) from err

    if not declared:
        # The judge refuses a blank derivation too, but reaching it would mean reading the
        # cluster first — and a broken derivation is not a fact to read about. No read happens
        # when there is nothing to judge.
        return emit(PROGRAM, Outcome.from_refusal(refuse_blank_derivation("namespaces")))

    judged = judge(reads.kubectl("get", "ns").get("items") or [], declared)
    if isinstance(judged, Refusal):
        return emit(PROGRAM, Outcome.from_refusal(judged))
    contents = {name: contents_of(name, reads=reads) for name in judged.undeclared}
    return emit(PROGRAM, render(judged, contents))


if __name__ == "__main__":
    sys.exit(run_cli(PROGRAM, main))
