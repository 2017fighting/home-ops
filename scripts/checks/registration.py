"""Checks 1, 1b, 2, 4, 4d, 5-9: registration ResourceSets, substrate, dep graph, and app rules."""

from __future__ import annotations

import re

import yaml
from lintrepo import Finding
from lintrepo import Snapshot

import rowschemamodel
import yamlshape
from . import hostclass
from ._common import (
    REGISTRY,
    _find,
    _read_mapping,
    _shape_finding,
    all_rows,
    dep_names,
    helmrelease_text,
    helmreleases,
    pivot_rows,
    read_app_registry_template,
    read_routes,
    rows,
    substrate_rows,
)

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
    """Check 1b: adapt Snapshot + HostClasses to `rowschemamodel.diagnose`."""
    gate = hostclass.HostClasses.of(snap)
    rosters = tuple(
        rowschemamodel.RosterInput(schema=schema, doc=snap.first_doc(snap.abs(schema.where)))
        for schema in rowschemamodel.SCHEMAS
    )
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
    edges: dict[str, set[str]] = {}

    def register(row: dict) -> None:
        # The dep names come from `dep_names`, the ONE accessor every check that walks
        # rows uses (#331): a `deps` entry that is not a `- name: <dep>` object is the
        # row schema's finding, and it contributes no edge here rather than a
        # traceback out of the pre-push gate. Written as one accessor and not a second
        # parser, because a shape that reaches one walker differently from the other is
        # how a cycle would go unnoticed — the check would go GREEN, not red.
        edges.setdefault(row["name"], set()).update(dep_names(row))

    # NOT `all_rows`, on purpose: a name registered by both ResourceSets is ONE node
    # here whose edges are the UNION of both rows' deps (`setdefault`…`update` above),
    # and a dep that resolves nowhere is still a node. `all_rows` would drop the
    # pivot row's edges under the registry's — and a loop closed by exactly that dep
    # would go unseen. The collision is a bug either way (see `all_rows`); this check
    # is the one that must see the whole graph regardless.
    for row in rows(snap).values():
        register(row)
    for row in pivot_rows(snap):
        register(row)

    out: list[Finding] = []
    for component in strongly_connected(edges):
        start = min(component)
        # A one-row component is a loop only when it depends on itself.
        if len(component) == 1 and start not in edges.get(start, ()):
            continue
        out.append(
            _find(
                "deps",
                f"cycle: {' → '.join(shortest_loop(edges, component, start))} — each row on "
                f"the path renders its deps into spec.dependsOn, so every Kustomization on it "
                f"waits for the next to become Ready and none of them ever applies (#332)",
            )
        )
    return out


def strongly_connected(edges: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan's components, each a sorted list, components in a stable order.

    Components are the unit the finding reports: every row in one is on a loop with
    every other, so it is one repair, and the alternative (enumerate the simple
    cycles) grows combinatorially with the size of the component.
    """
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    found: list[list[str]] = []
    counter = 0

    def visit(node: str) -> None:
        nonlocal counter
        index[node] = low[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in sorted(edges.get(node, ())):
            if nxt not in index:
                visit(nxt)
                low[node] = min(low[node], low[nxt])
            elif nxt in on_stack:
                low[node] = min(low[node], index[nxt])
        if low[node] == index[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            found.append(sorted(component))

    for node in sorted(edges):
        if node not in index:
            visit(node)
    return sorted(found)


def shortest_loop(edges: dict[str, set[str]], component: list[str], start: str) -> list[str]:
    """The shortest `start → … → start` path staying inside one component.

    Breadth-first, so the path a reader is shown is the shortest statement of the
    loop rather than a detour the depth-first walk happened to take.
    """
    queue: list[list[str]] = [[start]]
    seen = {start}
    while queue:
        path = queue.pop(0)
        for nxt in sorted(edges.get(path[-1], ())):
            if nxt == start:
                return path + [start]
            if nxt in component and nxt not in seen:
                seen.add(nxt)
                queue.append(path + [nxt])
    return [start, start]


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
    routes_by_path = {route.path: route for route in read_routes(snap)}
    for name in snap.apps:
        route_doc = routes_by_path.get(snap.abs(f"apps/{name}/httproute.yaml"))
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
            if (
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
            for key in ("nodeSelector", "affinity", "tolerations"):
                if isinstance(dpo, dict) and key in dpo:
                    out.append(
                        _find(
                            "scheduling",
                            f"apps/{name}/{base}: hand-rolled defaultPodOptions.{key} — "
                            f"scheduling uses resource limits, not node selectors, affinities, "
                            f"or tolerations (#217)",
                        )
                    )

    # The template patch is now the ONLY source of the edge identity, and it is applied
    # cluster-side — so unlike the component it replaced, it does NOT flow through the
    # offline kustomize render (kustomize build apps/<app> no longer injects parentRefs).
    # Assert its CONTENT here, or a typo in the template (wrong listener, wrong
    # namespace) would reach the cluster with nothing having checked it.
    #
    # Shared projection: `read_app_registry_template` declines unreadable `spec` (1b's)
    # and `steps` (11's), so the chain check only asserts patch shapes (`patches` / `target`).
    tmpl = read_app_registry_template(snap)
    out.extend(prob.finding("edge") for prob in tmpl.patch_chain_problems)
    if not tmpl.http_route_patches and tmpl.patch_chain_readable:
        out.append(
            _find(
                "edge",
                "clusters/home/app-registry.yaml: the app step's Kustomization has no "
                "HTTPRoute patch — the edge identity is applied from there now (no app "
                "carries an edge-parentref component), so without it every route reaches "
                "the cluster with NO parentRefs and never attaches",
            )
        )
    for pt in tmpl.http_route_patches:
        _check_edge_patch_body(pt, out)
    return out


def _check_edge_patch_body(pt: dict, out: list[Finding]) -> None:
    """Validate one `app` step `HTTPRoute` patch YAML body and expected `spec.parentRefs`."""
    body = pt.get("patch")
    if not isinstance(body, str):
        out.append(
            _find("edge", "clusters/home/app-registry.yaml: the HTTPRoute patch body is not a string")
        )
        return
    try:
        doc = yaml.safe_load(body)
    except Exception as err:
        out.append(
            _find(
                "edge",
                f"clusters/home/app-registry.yaml: the HTTPRoute patch body does not parse: {err}",
            )
        )
        return
    # A patch BODY is a document decoded from a string, so an empty/null body (`None`) or a
    # scalar/list is a body shape error, and `spec: 7` inside it is caught below.
    if doc is None:
        out.append(
            _shape_finding(
                "edge",
                REGISTRY,
                yamlshape.ShapeError("the HTTPRoute patch body", "NoneType", "a mapping"),
                "the parentRefs it states are the single source of the edge identity, so "
                "they are not weighed here",
            )
        )
        return
    body_doc = _read_mapping(
        out,
        "edge",
        REGISTRY,
        doc,
        prefix="the HTTPRoute patch body",
        why="the parentRefs it states are the single source of the edge identity, so "
        "they are not weighed here",
    )
    if body_doc is None:
        return
    pr_spec = _read_mapping(
        out,
        "edge",
        REGISTRY,
        body_doc,
        "spec",
        prefix="the HTTPRoute patch body's ",
        why="the parentRefs it states are the single source of the edge identity, so they are "
        "not weighed here",
    )
    if pr_spec is None:
        return
    pr = pr_spec.get("parentRefs")
    want = [{"name": "edge", "namespace": "networking", "sectionName": "websecure"}]
    if pr != want:
        out.append(
            _find(
                "edge",
                f"clusters/home/app-registry.yaml: the HTTPRoute patch parentRefs is {pr!r}, "
                f"expected {want!r} — this is the single source of the edge identity for "
                f"every app route (CONTEXT.md 'Edge ParentRef'); the values are asserted, "
                f"not inferred",
            )
        )


