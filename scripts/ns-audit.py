#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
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
    exit codes rather than two, and it is argued once in scripts/audit_common.py. The bash version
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
and `main()` is the whole cluster half, reading through `audit_common.kubectl_json` and nothing
else. #334 exists for that split: the contract suite now crosses the seam (a temporary manifest
tree for the derivation, a stubbed kubectl for the read) instead of stubbing a shell script's
pipelines and its space-delimited hand-off, and the allow-list became assertable data. It also
ended the family's one member that could not import audit_common at all.

Usage:  mise run ns-audit
Exit:   0 clean — 1 undeclared namespaces found — 2 cannot run: kubectl or pyyaml missing, the
        cluster unreachable or returning no namespaces, the App Registry unreadable, the root not
        being a git checkout (there is no index to read declarations from), or the declared set
        deriving empty. A manifest this script cannot PARSE is not in that list — it
        is skipped on purpose (a file this script cannot read is lint's problem, and lint fails
        the push over it), which is why the derived set is also asserted non-empty.
        Why the split exists, and what each number promises a caller, is in
        scripts/audit_common.py — once for the family rather than retold here.
Streams: everything diagnostic on stderr except the single OK line, which is the only thing on
        stdout — so `mise run ns-audit > /dev/null` still shows the report.
Tests:  scripts/tests/test_audits.py, offline, in scripts/validate.sh: the shared CLI contract
        against a stubbed kubectl (NsAuditContract), and — by importing this module — the
        derivation's own rules over temporary trees (NsAuditDerivation) and the allow-list's
        (NsAuditAllowList). That last pair is the seam #334 buys: neither needs a cluster.
"""

import contextlib
import io
import os
import sys

from audit_common import die, kubectl_json, ok_line, program_name, report

# The lint's reader, imported rather than re-written: ONE `git ls-files` between the two tools
# is what makes "which files exist" a question they cannot answer differently (#330's decision;
# see "WHICH FILES ARE READ" below). `lintrepo` is this directory's module, beside audit_common.
# It is not a path to the cluster — that one is still `kubectl_json` alone, and the contract
# suite asserts this module still has no `subprocess` of its own.
import lintrepo

# Top-level, matching the PEP 723 header that declares it — but guarded, because the contract
# here is "never a traceback": a missing pyyaml should name the fix, not print an ImportError
# stack. (Same shape as pv-audit's, so a direct `./ns-audit.py` fails the same way everywhere.)
try:
    import yaml
except ImportError:  # pragma: no cover - depends on how the script was invoked
    die(
        "pyyaml is not available — run this via 'mise run ns-audit' "
        "(uv run --script provisions it from the PEP 723 header)"
    )

REPOSITORY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The manifest trees that can declare a namespace. `terraform/` is here ON PURPOSE and is the one
# difference from lint's scope — see this module's docstring, and DECLARING_ROOTS' test.
DECLARING_ROOTS = ("apps", "infrastructure", "clusters", "terraform")

# The App Registry, repo-relative: its rows are declarations too, because the registry renders one
# namespace per row through spec.steps (the template that owns the prune markers). It is read on
# its own rather than through the walk above because a row is not a document — nothing on disk
# says `kind: Namespace` for an app.
REGISTRY = os.path.join("clusters", "home", "app-registry.yaml")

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


class Unreadable(Exception):
    """The App Registry could not be read — exit 2, never a finding."""


def _documents(path: str) -> list:
    """Every parsed document in one file, or nothing at all.

    safe_load_all, not safe_load: a two-document manifest makes safe_load raise ComposerError,
    which the swallow below would turn into "this file declared nothing" — the failure pv-audit's
    header records (a ResourceSet's names vanishing and everything it renders reported as an
    orphan). A file this script cannot read is lint's problem, not the audit's: lint fails the
    push over it, so skipping here keeps the audit from failing for an unrelated reason.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            return [doc for doc in yaml.safe_load_all(fh) if doc is not None]
    except (OSError, yaml.YAMLError):
        return []


def tracked_yaml(root: str) -> list[str]:
    """Every `*.y*ml` under DECLARING_ROOTS that git is TRACKING, repo-root-relative.

    The lint's own `git_ls_files` — the read its file set comes from (lintrepo.py, "WHAT
    THIS GATE JUDGES"), called rather than copied, so the two tools cannot disagree about
    which files exist even by a `-z` forgotten on one side. Filtered to DECLARING_ROOTS here
    so the "which trees declare a namespace" rule stays in ONE place — the tuple above.
    Not a git checkout is `Unreadable`: the audit has no second reader to fall back to, by
    decision (see the module docstring).
    """
    try:
        tracked = lintrepo.git_ls_files(root)
    except lintrepo.CannotRun as e:
        raise Unreadable(f"not a git checkout, or git could not list it: {e.err}") from e
    return [
        rel
        for rel in sorted(tracked)
        if rel.endswith((".yaml", ".yml")) and rel.split("/", 1)[0] in DECLARING_ROOTS
    ]


def namespace_documents(root: str) -> set[str]:
    """Names declared by a `kind: Namespace` document in any TRACKED file under DECLARING_ROOTS.

    Read as documents rather than grepped, so a comment mentioning a name does not count as a
    declaration — the same reasoning lint uses for its own scans. The FILE list is git's, for
    the reason the module docstring gives: an untracked declaration describes a namespace the
    cluster will never have, so it must not hide a live one from this report.
    """
    names: set[str] = set()
    for rel in tracked_yaml(root):
        for doc in _documents(os.path.join(root, rel)):
            if isinstance(doc, dict) and doc.get("kind") == "Namespace":
                name = (doc.get("metadata") or {}).get("name")
                if isinstance(name, str) and name:
                    names.add(name)
    return names


def registry_rows(root: str) -> set[str]:
    """The namespace each App Registry row renders — the row IS the declaration.

    Raises Unreadable rather than skipping: unlike a manifest, an unreadable registry means the
    tree is not the tree this audit knows — 27 of this repo's 42 namespaces are declared by a row
    here and by nothing on disk — so a silent skip would report all 27 apps as orphans. That is a
    broken run, not a finding, which is the contract the bash version had and this one keeps.
    """
    path = os.path.join(root, REGISTRY)
    try:
        with open(path, encoding="utf-8") as fh:
            documents = [doc for doc in yaml.safe_load_all(fh) if doc is not None]
    except (OSError, yaml.YAMLError) as e:
        raise Unreadable(e) from e
    names: set[str] = set()
    for doc in documents:
        if not isinstance(doc, dict) or doc.get("kind") != "ResourceSet":
            continue
        for row in (doc.get("spec") or {}).get("inputs") or []:
            name = row.get("name") if isinstance(row, dict) else None
            if isinstance(name, str) and name:
                names.add(name)
    return names


def declared_namespaces(root: str = REPOSITORY) -> set[str]:
    """Every namespace this repo declares: a TRACKED Namespace document, or an App Registry row.

    The offline half of this audit, and the seam the contract suite crosses: `root` is a
    parameter so a test can point it at a temporary CHECKOUT instead of this one, and the
    function never touches the cluster. Raises Unreadable for the inputs whose absence is a
    broken run rather than a skip: the registry (see registry_rows), and git — a root that is
    not a checkout has no index, so there is nothing here that could be said to be declared.
    """
    return namespace_documents(root) | registry_rows(root)


def is_reportable(name: str, declared: set[str]) -> bool:
    """Whether a live namespace is this audit's business."""
    if name in KUBE_OWNED_NAMES or name.startswith(KUBE_OWNED_PREFIX):
        return False
    if name in ALLOW:
        return False
    return name not in declared


def _tolerant(*args: str) -> tuple:
    """(document, None) when this detail could be read, (None, reason) when it could not.

    Still `kubectl_json` — the family's one read verb — but with its exit-2 answer caught, for the
    one read whose failure must not end the run. That is why the catch lives here rather than in
    audit_common: the module's promise is that a failed read exits 2, and for the reads a VERDICT
    depends on that promise is exactly right. Here the verdict is already decided; this number is a
    detail printed under a finding, and dying on it is the regression the bash version's comments
    record (a namespace whose inspection failed killed the audit after its header, printing neither
    the per-namespace lines nor the footer).

    The reason is CAPTURED rather than left on stderr: die() writes a labelled line and exits, and
    a labelled "could not look" line above an exit 1 would read as the audit contradicting itself.
    It belongs indented under the finding it belongs to — which is also why the label is stripped
    here: unlabelled detail under a labelled heading is the family's convention (see
    audit_common's note on what does not go through `report`). Never a partial parse: on failure
    the document is None, not an empty list that would count as zero objects.
    """
    captured = io.StringIO()
    try:
        with contextlib.redirect_stderr(captured):
            return kubectl_json(*args), None
    except SystemExit:
        # kubectl missing is NOT reachable here: the namespaces read runs first and would have
        # exited 2 already, so this is always a real refusal (RBAC, Terminating, a stale type).
        reason = captured.getvalue().strip() or f"kubectl {' '.join(args)} could not be read"
        return None, reason.removeprefix(f"{program_name()}: ")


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


def contents_of(namespace: str) -> tuple:
    """(how many objects live in one namespace, None), or (None, reason it could not be read).

    Two passes, and the second only on the 0 path — see this module's docstring for why the cheap
    pass is not allowed to be the last word on the word "empty".
    """
    listed, reason = _tolerant("get", COUNTED_KINDS, "-n", namespace)
    if listed is None:
        return None, reason
    count = _counted(listed.get("items") or [])
    if count:
        return count, None
    listing, reason = _tolerant("api-resources", "--verbs=list", "--namespaced")
    if listing is None:
        return None, reason
    types = custom_types(listing)
    if not types:
        return 0, None
    extra, reason = _tolerant("get", ",".join(types), "-n", namespace)
    if extra is None:
        return None, reason
    return _counted(extra.get("items") or []), None


def main() -> int:
    try:
        declared = declared_namespaces()
    except Unreadable as e:
        die(f"cannot derive the declared set — the App Registry, or git's index ({e})")

    # The guard the bash original learned to need: an empty declared set is a BUG IN THIS SCRIPT,
    # not every namespace in the cluster as an orphan. See this module's docstring.
    if not declared:
        die("the declared-namespace derivation produced nothing — this script is broken, not the cluster")

    live = [
        namespace["metadata"]["name"]
        for namespace in (kubectl_json("get", "ns").get("items") or [])
        if (namespace.get("metadata") or {}).get("name")
    ]
    if not live:
        die("the cluster returned no namespaces — refusing to report an empty audit")

    undeclared = sorted(name for name in live if is_reportable(name, declared))
    if not undeclared:
        ok_line(
            f"OK — {len(live)} live namespaces, all accounted for "
            f"({len(declared)} declared, {len(ALLOW)} allow-listed, kube-* ignored)"
        )
        return 0

    report(f"{len(undeclared)} namespace(s) exist in the cluster and are declared nowhere:")
    for name in undeclared:
        count, reason = contents_of(name)
        if count is None:
            # Distinct from 0 on purpose: see "ONE DELIBERATE CHANGE FROM BASH" in the docstring.
            # The cause is a detail line under the finding rather than a labelled line of its own —
            # a "could not look" line above an exit 1 would read as the audit contradicting itself.
            print(
                f"    {name} — contents could not be read, needs a human: not obviously debris",
                file=sys.stderr,
            )
            print(f"      {reason}", file=sys.stderr)
        elif count == 0:
            print(f"    {name} — no resources (only the auto-created defaults)", file=sys.stderr)
        else:
            print(
                f"    {name} — {count} resource(s), needs a human: not obviously debris",
                file=sys.stderr,
            )
    print(
        "\n  Each is either debris from a removed app (delete it, and any Released PVs it\n"
        "  left behind) or deliberate and missing from the allow-list in\n"
        "  scripts/ns-audit.py (add it with the reason). See ADR-0016.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
