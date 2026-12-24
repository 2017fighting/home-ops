"""Checks 1, 1b, 2, 4, 4d, 5-9: registration ResourceSets, substrate, dep graph, and app rules."""

from __future__ import annotations

import re

from lintrepo import Finding
from lintrepo import Snapshot

import registrationgraph
import registrytemplate
import rowschemamodel
from ._common import (
    _find,
    _read_mapping,
    all_rows,
    dep_names,
    helmrelease_text,
    helmreleases,
    hostclasses_of,
    pivot_rows,
    read_routes,
    registries,
    registry_template,
    rows,
    substrate_rows,
)

# ------------------------------------------------- foreign charts (ADR-0062)
# The fleet rule is ONE chart: every app HelmRelease renders app-template through the
# shared `chartRef` (one source, one version, one bump). An app whose SHAPE app-template
# cannot express — agent-swarm's pools are StatefulSets with a per-pod
# `volumeClaimTemplates` claim, and the pod's entrypoint mints its identity on it — keeps
# its own chart instead of pretending. The exception is a NAMED entry here rather than a
# silent `chart`-is-allowed relaxation, and it is checked rather than trusted: no
# `spec.chart`, an OCIRepository `chartRef`, and the source named here. The VERSION is
# that source's `ref.tag` (Renovate's file), exactly as app-template's is. Adding an
# app to this dict is the visible half of a decision whose ADR is the other half.
FOREIGN_CHARTS: dict[str, str] = {
    "agent-swarm": "agent-swarm",  # oci://ghcr.io/desplega-ai/charts/agent-swarm
}

# ---------------------------------------------- the GPU-node exclusion (ADR-0094)
# #217 retired node selectors, affinities and tolerations: a resource request is the pin, because
# scarcity is what places a pod. A pod that must NOT run on the GPU node is the one case a request
# cannot state — nothing on cp-1 is scarce to qbittorrent, and cp-1 is also an untainted
# control-plane node whose kube-apiserver a 3.1 GiB transcription Job starved on 2026-12-20. So
# these apps say "not the GPU node" and nothing else. NAMED (only a listed app) and CHECKED (the
# affinity must be exactly that exclusion, plus — for the same-node set below — the podAffinity of
# ADR-0099), like FOREIGN_CHARTS above: no other scheduling field can ride along, and no app is
# excepted by accident.
NON_GPU_NODE_AFFINITY: dict[str, str] = {
    "magpie": "ADR-0094",
    "outline": "ADR-0094",
    "qbittorrent": "ADR-0094",
}

# -------------------------------------------- the same-node podAffinity (ADR-0099)
# A ReadWriteOnce volume can be mounted by two pods only on one node, so a rolling update on it
# needs the new pod next to the old one. Upstream's own RWO template says so and magpie's block
# /config keeps the rolling handover that way (ADR-0099). NAMED like the two sets above, and
# CHECKED: the podAffinity must be one required term matching the app's own
# `app.kubernetes.io/name` label on `kubernetes.io/hostname`, beside the exact GPU exclusion.
# It buys nothing without the exclusion: only a listed NON_GPU_NODE_AFFINITY app may write this.
SAME_NODE_ROLLOUT_AFFINITY: dict[str, str] = {
    "magpie": "ADR-0099",
}


def gpu_node_exclusion(affinity: object) -> bool:
    """True when the affinity's `nodeAffinity` is exactly the required `gpu NotIn true` exclusion (ADR-0094)."""
    if not isinstance(affinity, dict) or "nodeAffinity" not in affinity:
        return False
    if set(affinity) - {"nodeAffinity", "podAffinity"}:
        return False
    node_affinity = affinity["nodeAffinity"]
    required_field = "requiredDuringSchedulingIgnoredDuringExecution"
    if not isinstance(node_affinity, dict) or list(node_affinity) != [required_field]:
        return False
    required = node_affinity[required_field]
    if not isinstance(required, dict) or list(required) != ["nodeSelectorTerms"]:
        return False
    terms = required["nodeSelectorTerms"]
    if not isinstance(terms, list) or len(terms) != 1 or not isinstance(terms[0], dict):
        return False
    if list(terms[0]) != ["matchExpressions"]:
        return False
    expressions = terms[0]["matchExpressions"]
    if not isinstance(expressions, list) or len(expressions) != 1 or not isinstance(expressions[0], dict):
        return False
    expression = expressions[0]
    return (
        sorted(expression) == ["key", "operator", "values"]
        and expression["key"] == "gpu"
        and expression["operator"] == "NotIn"
        and expression["values"] == ["true"]
    )


def same_node_pod_affinity(affinity: object, app: str) -> bool:
    """True when `podAffinity` is exactly one required self-colocation on `kubernetes.io/hostname` (ADR-0099)."""
    if not isinstance(affinity, dict) or "podAffinity" not in affinity:
        return False
    pod_affinity = affinity["podAffinity"]
    if not isinstance(pod_affinity, dict) or list(pod_affinity) != [
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]:
        return False
    terms = pod_affinity["requiredDuringSchedulingIgnoredDuringExecution"]
    if not isinstance(terms, list) or len(terms) != 1 or not isinstance(terms[0], dict):
        return False
    term = terms[0]
    if sorted(term) != ["labelSelector", "topologyKey"] or term["topologyKey"] != "kubernetes.io/hostname":
        return False
    selector = term["labelSelector"]
    if not isinstance(selector, dict) or list(selector) != ["matchLabels"]:
        return False
    return selector["matchLabels"] == {"app.kubernetes.io/name": app}


# ---------------------------------------------------------------- 1. registry
# What a row may CARRY is check 1b's business, and that schema covers BOTH
# ResourceSets — the `edge` value check used to live in this loop and validated App
# Registry rows only, which is exactly how the pivot's `edge: machine` could be
# misspelled with the gate green (#331). What belongs here is the App Registry's own
# shape: its path convention, and that its row set is the app set.
def registry(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    reg = rows(snap)
    apps = set(snap.apps)
    for name, row in reg.items():
        if row.get("path") != f"apps/{name}":
            out.append(
                _find("registry", f"row {name}: path {row.get('path')!r} != 'apps/{name}'")
            )
    for name in sorted(apps - set(reg)):
        out.append(_find("registry", f"apps/{name} exists but has no App Registry row"))
    for name in sorted(set(reg) - apps):
        out.append(
            _find("registry", f"App Registry row {name} points at missing apps/{name}")
        )
    return out


# ------------------------------------------------- 1b. the row schema (#331)
# The Row Schema Model is `scripts/rowschemamodel.py`: `ROW_FIELDS`, `SCHEMAS`,
# `RETIRED_FIELDS`, template read scanning, and row/conjunction validation sit behind
# `rowschemamodel.diagnose(...)`. This check adapts `Snapshot` + `HostClasses` to it.
def row_schema(snap: Snapshot) -> list[Finding]:
    """Check 1b: adapt Snapshot + HostClasses to `rowschemamodel.diagnose`.

    ONE read of the two ResourceSets feeds both halves (#476): the `HostClasses` index and
    the rosters are built from the same `Registries`, so `spec.inputs` is extracted once
    rather than again for a check that consumes the rows it already holds.
    """
    reg = registries(snap)
    gate = hostclasses_of(snap)
    rosters = []
    for schema in rowschemamodel.SCHEMAS:
        doc = reg.docs.get(schema.where)
        if doc is None:
            # A schema naming a THIRD ResourceSet: read the document it names rather than
            # hand 1b an empty roster it would describe as a file with no rows.
            doc = snap.first_doc(snap.abs(schema.where))
        rosters.append(rowschemamodel.RosterInput(schema=schema, doc=doc))
    rosters = tuple(rosters)
    reader_paths = {
        path
        for schema in rowschemamodel.SCHEMAS
        for field in schema.fields
        if field in rowschemamodel.ROW_FIELDS
        for path in rowschemamodel.ROW_FIELDS[field].readers
    }
    external_readers = {
        path: snap.read_text(snap.abs(path)) if path in snap.tracked else None
        for path in sorted(reader_paths)
    }
    diagnostics = rowschemamodel.diagnose(
        rosters,
        hosts_of=gate.hosts_of,
        external_readers=external_readers,
    )
    return [_find(label, msg) for label, msg in diagnostics]


# ------------------------------------------------------- 2. hardlink substrate
def substrate(snap: Snapshot) -> list[Finding]:
    """The substrate row set against the apps that mount PVC `media`.

    Both directions are ABSENCE claims about one readable row set, so they are declined
    entirely while `substrate_rows` cannot read it — the finding that says why is its own.
    """
    out: list[Finding] = []
    member = substrate_rows(snap, out)
    if member is None:
        return out
    apps = set(snap.apps)
    for name in sorted(member - apps):
        out.append(_find("substrate", f"row {name} points at missing apps/{name}"))
    for name in apps:
        claims_media = re.search(r"claimName:\s*media\b", helmrelease_text(snap, name))
        if claims_media and name not in member:
            out.append(
                _find("substrate", f"apps/{name} mounts PVC 'media' but has no substrate row")
            )
        if name in member and not claims_media:
            out.append(
                _find("substrate", f"apps/{name} has a substrate row but mounts no PVC 'media'")
            )
    return out



# ------------------------------------------------------------ 4. infra pivot
def pivot(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    pr = pivot_rows(snap)
    names = {r["name"] for r in pr}
    if len(names) != len(pr):
        out.append(_find("pivot", "duplicate infra-pivot row names"))
    for row in pr:
        for dep in dep_names(row):
            if dep not in names:
                out.append(
                    _find(
                        "pivot",
                        f"infra-pivot row {row['name']}: dep {dep!r} is not an "
                        f"infra-pivot row",
                    )
                )
        # A row with no `path` is check 1b's finding (the template reads it with no
        # `dig` default); this check must not turn it into a KeyError on the way past.
        path = row.get("path")
        if not row.get("source") and isinstance(path, str) and not snap.is_dir(path):
            out.append(
                _find(
                    "pivot",
                    f"infra-pivot row {row['name']}: path {path!r} does not exist "
                    f"(external-source rows exempt)",
                )
            )

    # every registry dep must resolve to an infra-pivot row or a registered app
    known_targets = set(all_rows(snap))
    for name, row in rows(snap).items():
        for dep in dep_names(row):
            if dep not in known_targets:
                out.append(
                    _find(
                        "deps",
                        f"registry row {name}: dep {dep!r} is neither an "
                        f"infra-pivot row nor a registered app",
                    )
                )
    return out


# ------------------------------------- 4d. the registration graph (#332)
# A row's `deps` is the ONLY thing that orders a deploy: the App Registry's `app`
# step and the infra pivot's `resources` both render it into the Kustomization's
# `spec.dependsOn`, so Flux applies the graph in that order and health-checks
# between steps. `pivot()` above asserts every edge LANDS on a row — which a cycle
# does perfectly — so the graph's SHAPE was checked nowhere.
#
# Probed on this tree: `moviepilot` added to `jellyfin`'s deps (so `jellyfin →
# moviepilot` and `moviepilot → jellyfin`) left the gate green. Both edges resolve,
# both templates render, kubeconform is content — and in-cluster two Kustomizations
# wait for each other to become Ready, so neither deploys, forever, while
# `flux get kustomizations` shows two rows that look merely slow.
#
# THE GRAPH IS THE MERGE, not two lists. An infra-pivot row may depend on another
# infra row and a registry row on either, so a loop can run app → infra → app while
# neither ResourceSet is cyclic on its own — and that is the shape hardest to see by
# reading either file. Walking each list separately would report nothing on exactly
# the case this check exists for.
#
# WHY THE PATH. "Cycle in the registration graph" over 53 rows sends a reader
# hunting through both files; the finding names the loop instead (`a → b → a`), and the
# message leads with it so a failing report is scannable. ONE finding per strongly
# connected component rather than per simple cycle: a component can hold a
# combinatorial number of the latter and every one of them is the same repair. The
# component's alphabetically first row starts the path, so the same loop prints the
# same line no matter which row the depth-first walk happened to reach first.
#
# LABEL: `deps`, the one already used for "this row's dep list is wrong" (`pivot()`
# files a dep that resolves nowhere under it). Deliberately not `pivot` or `registry`:
# the loop cannot be attributed to one ResourceSet — that is the whole point — and a
# reader who sees [deps] knows to look at both rows' `deps` lists.
#
# A dep that resolves nowhere is a node with no outgoing edges, so it cannot close a
# loop and cannot hide one either; `pivot()` reports that edge separately and this
# check still walks through the name. A name registered by BOTH ResourceSets is ONE
# node here, deliberately: both templates render `metadata.name: << inputs.name >>`
# into flux-system, so Flux already sees one Kustomization with two owners.
def registration_graph(snap: Snapshot) -> list[Finding]:
    """Check 4d: adapt both rosters' dep lists into `registrationgraph.diagnose`.

    The graph itself is the model's (`scripts/registrationgraph.py`): Tarjan's components,
    the shortest loop per component, and the sentence that names it. What stays HERE is
    which rows are nodes and how their edges merge, because that is a fact about the two
    ResourceSets rather than about the graph:

    NOT `all_rows`, on purpose: a name registered by both ResourceSets is ONE node here
    whose edges are the UNION of both rows' deps (`setdefault`…`update` below), and a dep
    that resolves nowhere is still a node. `all_rows` would drop the pivot row's edges
    under the registry's — and a loop closed by exactly that dep would go unseen. The
    collision is a bug either way (see `all_rows`); this check is the one that must see
    the whole graph regardless.

    The dep names come from `dep_names`, the ONE accessor every check that walks rows uses
    (#331): a `deps` entry that is not a `- name: <dep>` object is the row schema's
    finding, and it contributes no edge here rather than a traceback out of the pre-push
    gate. Written as one accessor and not a second parser, because a shape that reaches one
    walker differently from the other is how a cycle would go unnoticed — the check would go
    GREEN, not red.
    """
    edges: dict[str, set[str]] = {}

    def register(row: dict) -> None:
        edges.setdefault(row["name"], set()).update(dep_names(row))

    for row in rows(snap).values():
        register(row)
    for row in pivot_rows(snap):
        register(row)
    return [_find("deps", msg) for msg in registrationgraph.diagnose(edges)]


# ------------------------------------------- 5-9. per-app kustomization rules
#
# There is no app kustomization.yaml any more (2026-10-12, #72): the file held
# only boilerplate plus a list of the directory's own files, so it was deleted
# and Flux's directory autodetection supplies the equivalent. The two facts it
# used to carry are asserted differently now — see the component and namespace
# checks, which read the DIRECTORY rather than a manifest.
#
# The edge identity is applied by the App Registry template's spec.patches, so no
# app may carry the component or hand-write parentRefs (the template patch owns
# spec.parentRefs wholesale — a hand-written list is a silent overwrite, not an
# override). Both are asserted on the documents that DO exist in the dir.
def app_rules(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    routes_by_rel = {route.rel: route for route in read_routes(snap)}
    for name in snap.apps:
        route_doc = routes_by_rel.get(f"apps/{name}/httproute.yaml")
        # A route DOCUMENT's shape is check 12's (`RouteDoc.parent_refs` returns None when `spec`
        # is absent or unreadable, declining silently here).
        if route_doc is not None and route_doc.parent_refs:
            out.append(
                _find(
                    "edge",
                    f"apps/{name}: httproute.yaml hand-writes parentRefs — the app-registry "
                    f"template's HTTPRoute patch owns spec.parentRefs (it replaces the list "
                    f"wholesale, so these would be silently overwritten). There is no per-app "
                    f"edge override any more",
                )
            )
        for f in helmreleases(snap, name):
            base = f.name
            hr = snap.first_doc(f)
            # A HelmRelease's `spec` is THIS check's shape — the chart source it asserts is a
            # field of it — so it is named here and check 12 declines on it, which is what
            # keeps one broken file from being reported twice.
            spec = _read_mapping(
                out,
                "chart",
                f"apps/{name}/{base}",
                hr,
                "spec",
                why="the chart source and the scheduling fields this check asserts cannot be read "
                "here, so neither is weighed",
            )
            if spec is None:
                continue
            chart = spec.get("chart")
            chart_ref = spec.get("chartRef")
            foreign = FOREIGN_CHARTS.get(name)
            if foreign is not None:
                # The named exception: the SAME `chartRef` mechanism the fleet uses, aimed
                # at the app's own OCIRepository instead of app-template's. It could not be
                # `chart.spec` even if wanted: that field's sourceRef admits only
                # HelmRepository/GitRepository/Bucket. What is checked is therefore WHICH
                # source — no `spec.chart`, an OCIRepository chartRef, the named source —
                # and the version stays the source file's `ref.tag`, Renovate-tracked.
                if (
                    chart
                    or not isinstance(chart_ref, dict)
                    or chart_ref.get("kind") != "OCIRepository"
                    or chart_ref.get("name") != foreign
                ):
                    out.append(
                        _find(
                            "chart",
                            f"apps/{name}/{base}: FOREIGN_CHARTS[{name!r}] must render "
                            f"`spec.chartRef` -> OCIRepository {foreign!r}; the tag in "
                            f"infrastructure/sources/{foreign}.yaml is the pin, and "
                            f"`spec.chart.spec.sourceRef` cannot name an OCIRepository",
                        )
                    )
            elif (
                chart
                or not isinstance(chart_ref, dict)
                or chart_ref.get("kind") != "OCIRepository"
                or chart_ref.get("name") != "app-template"
            ):
                out.append(
                    _find(
                        "chart",
                        f"apps/{name}/{base}: chart source must be chartRef -> OCIRepository "
                        f"'app-template' (fleet uniformity)",
                    )
                )
            # `values` and `defaultPodOptions` belong to this check: check 12 derives the route's
            # backend service name from `values` only when an app has an `httproute.yaml`, so
            # owning both here catches an unreadable `values` for every HelmRelease and lets check
            # 12 decline on it without double-reporting.
            dpo = _read_mapping(
                out,
                "scheduling",
                f"apps/{name}/{base}",
                spec,
                "values",
                "defaultPodOptions",
                prefix="spec",
                why="the scheduling fields this check asserts cannot be read, so whether one of "
                "them is hand-rolled is not weighed here",
            )
            for key in ("nodeSelector", "tolerations"):
                if isinstance(dpo, dict) and key in dpo:
                    out.append(
                        _find(
                            "scheduling",
                            f"apps/{name}/{base}: hand-rolled defaultPodOptions.{key} — "
                            f"scheduling uses resource limits, not node selectors, affinities, "
                            f"or tolerations (#217)",
                        )
                    )
            if isinstance(dpo, dict) and "affinity" in dpo:
                affinity = dpo["affinity"]
                if name not in NON_GPU_NODE_AFFINITY:
                    out.append(
                        _find(
                            "scheduling",
                            f"apps/{name}/{base}: hand-rolled defaultPodOptions.affinity — "
                            f"scheduling uses resource limits, not node selectors, affinities, "
                            f"or tolerations (#217)",
                        )
                    )
                elif not gpu_node_exclusion(affinity):
                    out.append(
                        _find(
                            "scheduling",
                            f"apps/{name}/{base}: defaultPodOptions.affinity must be exactly the "
                            f"`gpu NotIn true` node exclusion NON_GPU_NODE_AFFINITY admits "
                            f"({NON_GPU_NODE_AFFINITY[name]}) — a listed app may write no other "
                            f"scheduling field (#217)",
                        )
                    )
                elif isinstance(affinity, dict) and "podAffinity" in affinity and not (
                    name in SAME_NODE_ROLLOUT_AFFINITY and same_node_pod_affinity(affinity, name)
                ):
                    out.append(
                        _find(
                            "scheduling",
                            f"apps/{name}/{base}: defaultPodOptions.affinity may carry a podAffinity "
                            f"only for SAME_NODE_ROLLOUT_AFFINITY and only as one required term "
                            f"matching app.kubernetes.io/name={name} on kubernetes.io/hostname "
                            f"({SAME_NODE_ROLLOUT_AFFINITY.get(name, 'not a listed app')}; ADR-0099) — "
                            f"a listed app may write no other scheduling field (#217)",
                        )
                    )

    # The template patch is now the ONLY source of the edge identity, and it is applied
    # cluster-side — so unlike the component it replaced, it does NOT flow through the
    # offline kustomize render (kustomize build apps/<app> no longer injects parentRefs).
    # Assert its CONTENT here, or a typo in the template (wrong listener, wrong
    # namespace) would reach the cluster with nothing having checked it.
    #
    # WHAT the patch chain must say is `registrytemplate`'s (#476); this check only files
    # the sentences under the label the subject reports by.
    tmpl = registry_template(snap)
    out.extend(_find("edge", msg) for msg in registrytemplate.edge_problems(tmpl))
    return out
