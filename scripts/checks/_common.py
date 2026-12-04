"""Shared check infrastructure: Finding helpers, shape guards, and Snapshot fact readers."""

from __future__ import annotations

import pathlib
from collections.abc import Callable
from dataclasses import dataclass

from lintrepo import Finding
from lintrepo import Snapshot
from lintrepo import resourceset_inputs

import hostclass
import yamlshape


def _find(check: str, msg: str) -> Finding:
    return Finding(check, msg)


def _shape_finding(label: str, where: str, err: yamlshape.ShapeError, why: str) -> Finding:
    """Render a structured `yamlshape.ShapeError` as a check `Finding` under `label`.

    `CannotRun` is for a check that could not look at all; this is the other answer — the check
    looked, found a shape it refuses to guess at, and names which FILE/OBJECT (`where`), which
    FIELD, what it met instead of what it expected, and what assertion (`why`) was therefore
    declined.
    """
    return _find(label, err.format(where, why))


def _read_mapping(
    out: list[Finding],
    label: str,
    where: str,
    root: object,
    *path: str,
    why: str,
    prefix: str = "",
) -> dict | None:
    """Read a nested mapping via `yamlshape.mapping`, appending a `Finding` on shape error."""
    val, err = yamlshape.mapping(root, *path, prefix=prefix)
    if err is not None:
        out.append(_shape_finding(label, where, err, why))
        return None
    return val


def _read_list(
    out: list[Finding],
    label: str,
    where: str,
    root: object,
    *path: str,
    why: str,
    prefix: str = "",
    want: str = "a list",
) -> list | None:
    """Read a nested list via `yamlshape.listing`, appending a `Finding` on shape error."""
    val, err = yamlshape.listing(root, *path, prefix=prefix, want=want)
    if err is not None:
        out.append(_shape_finding(label, where, err, why))
        return None
    return val


# The labels a finding may report under, declared ONCE. A label names what is WRONG,
# not which check noticed: `pivot` emits `[pivot]` and `[deps]`, `app_rules` three
# (`[edge]`, `[chart]`, `[scheduling]`), and the row schema reports under its own
# ResourceSet's label (`registry` / `pivot`) with `[edge]`, `[deps]` and `[profile]` for
# the fields that are not the row interface. So the vocabulary cannot be derived from
# the check names, and a typo in a `_find` call used to be a label nobody saw until it
# reached a report. `scripts/tests/test_lint.py` asserts every `_find` literal is here.
#
# The Gate Class is what makes the rule concrete (#411): one field is judged by five
# checks, and each finding reports the SUBJECT that fired — `route` (the route's
# class), `oidc` (a client_secret digest), `edge` (the bypass diff and the forward-auth
# source), `gate` (the SecurityPolicy itself) and `retired` (the per-route filter).
#
# `profile` is emitted through `RETIRED_FIELDS` rather than a literal (the retirement's
# tombstone data), and is a member for that reason. `shape` is NOT: a malformed file is
# the reader's finding (`lintrepo.Snapshot.shape_report`), not a check's.
LABELS = frozenset(
    {
        "chart",
        "db",
        "deps",
        "docs",
        "edge",
        "egress",
        "gate",
        "namespace",
        "oidc",
        "order",
        "pivot",
        "profile",
        "registry",
        "retired",
        "root",
        "route",
        "scheduling",
        "schema",
        "sops",
        "storage",
        "substrate",
        "superpowers",
        "vip",
    }
)


@dataclass(frozen=True)
class Check:
    """One check's identity: the name tests call it by, and the number the docs cite.

    `number` is the string a document writes after the word "check" — the same string
    CONTEXT.md, the ADRs and the manifests carry (`"4b"`, `"13"`) — or `None` for a
    check no document cites. It is a CITATION KEY, not a position: the numbers are the
    ones the prose already holds, so nothing here renumbers, and check 15's hole (it
    retired with its subject, #228/ADR-0026) stays a hole.

    `fn` is the module attribute of `name`, not a copy: the record adds identity to the
    function without becoming a second place to declare it (`scripts/tests/test_lint.py`
    asserts the identity).
    """

    name: str
    number: str | None
    fn: Callable[[Snapshot], list[Finding]]


# ---------------------------------------------------------------- shared facts
# The derivations several checks need, defined ONCE here rather than as
# module globals each section re-reads. Each is a plain function of the
# snapshot, so a fixture states one row and every consumer agrees.

REGISTRY = "clusters/home/app-registry.yaml"
SUBSTRATE = "clusters/home/hardlink-substrate.yaml"
PIVOT = "clusters/home/infra-pivot.yaml"
POOL = "infrastructure/cilium/ippool.yaml"
AUTHELIA = "apps/authelia/configmap.yaml"
EDGE = "infrastructure/edge"
CNPG_DIR = "infrastructure/database/cnpg-cluster"
EGRESS_POLICY_DIR = "infrastructure/egress-gateway"
TF_VARIABLES = "terraform/variables.tf"

PRUNE_DISABLED_KEY = "kustomize.toolkit.fluxcd.io/prune"
OPERATOR_PRUNE_KEY = "fluxcd.controlplane.io/prune"
PRUNE_DISABLED_VALUE = "disabled"

# The four Gate Classes are `scripts/gateclass.py` — the TABLE (#412): one row per class
# carrying its four verdicts (Authelia ext-auth, Cloudflare Access application, zone WAF
# skip, and ADR-0047's `egress`). Nothing here re-states the vocabulary: check 1b validates a row's `edge:` through
# `gateclass.is_class`, and every check that CONSUMES the field asks `gateclass.row` what
# the class asks of the gate it is about. The ext-auth column is what used to be a literal
# set here — `{"sso", "native", "machine"}` plus a comment explaining that `gated` was
# absent — and a second copy of the four names is how the pivot's `edge: machin` stayed
# green (#331).

def rows(snap: Snapshot) -> dict[str, dict]:
    """The App Registry's input rows, keyed by name.

    A row that is not a mapping, or that carries no string `name`, is left OUT rather
    than crashing every caller: `name` is the key of the whole interface and check 1b
    reports the row. Before #331 this lookup raised, so a row written one indentation
    level short was a traceback out of the pre-push gate — the one answer this file's
    contract excludes (see db_sets).
    """
    return {r["name"]: r for r in resourceset_inputs(snap.first_doc(snap.abs(REGISTRY)))}


def substrate_rows(snap: Snapshot, out: list[Finding]) -> set[str] | None:
    """The substrate ResourceSet's member names — or None when the row set is unreadable.

    Read the way `rows()` reads a registration — a row that is not a mapping, or that carries
    no string `name`, is left OUT rather than crashing the checks around it — with ONE
    difference: this is the one ResourceSet document CHECK 1B DOES NOT COVER. Its `SCHEMAS`
    are the App Registry and the pivot, so nothing else in the gate reads this file's own
    shape, and `lintrepo.resourceset_inputs` would answer an EMPTY row list for a `spec` it
    cannot read (`rows()` and `pivot_rows()` want exactly that, because 1b names those two).
    Here that empty list is the defect: the app-side rule below reads "this app mounts PVC
    `media` with no substrate row", which is an ABSENCE claim — sayable about a file whose row
    set is empty, never about one whose `spec` is a number (the reproduced defect: `spec: 7`
    produced that accusation, twice, and nothing about the shape).

    So `spec`, `spec.inputs` and each malformed row are named HERE, under `[substrate]`, and
    None DECLINES the app-side rule — for a malformed row too, because a member missing from
    the set has the same consequence as a set nobody could read.
    """
    doc = snap.first_doc(snap.abs(SUBSTRATE))
    inputs = _read_list(
        out,
        "substrate",
        SUBSTRATE,
        doc,
        "spec",
        "inputs",
        why="the media-mount row set cannot be read, so which apps share the substrate is not "
        "weighed here",
    )
    if inputs is None:
        return None
    member: set[str] = set()
    # A row that names no app is a MISSING member, and a missing member is exactly what the
    # app-side rule turns into "this app has no substrate row" — so every unreadable row is
    # named (all of them, in one pass) and the whole set is declined, like an unreadable
    # `spec` above.
    readable = True
    for i, row in enumerate(inputs):
        name = row.get("name") if isinstance(row, dict) else None
        if not isinstance(name, str):
            out.append(
                _shape_finding(
                    "substrate",
                    SUBSTRATE,
                    yamlshape.ShapeError(
                        f"spec.inputs[{i}]",
                        type(row).__name__,
                        "a row with a string `name`",
                    ),
                    "a substrate row that names no app cannot be weighed against the apps, "
                    "so which apps share the media mount is not judged here",
                )
            )
            readable = False
            continue
        member.add(name)
    return member if readable else None


def pivot_rows(snap: Snapshot) -> list[dict]:
    """The Infra Pivot's input rows — the same guard as `rows`, for the same reason."""
    return resourceset_inputs(snap.first_doc(snap.abs(PIVOT)))


def all_rows(snap: Snapshot) -> dict[str, dict]:
    """Every registration row across BOTH ResourceSets, keyed by name.

    "All rows" used to be derived three times with two precedence rules and one
    of them documented: `pivot()` took the union of names, `registration_graph()`
    let a pivot row overwrite a registry row of the same name, and `cloudflare_sets()`
    let the registry row win (`reg.get(owner) or pivot.get(owner)`). No name is
    registered in both today — `test_no_name_is_registered_by_both_resourcesets`
    pins that on the real tree — so every rule gave the same answer; the day one
    is, three answers would silently disagree.

    THE PRECEDENCE, once: THE REGISTRY ROW WINS. Because that is the row the
    classifications are read from — check 4b reads the Gate Class off the App
    Registry's rows, and check 18's Cloudflare comparison follows it — and because
    a collision is a bug in its own right rather than a case to resolve: both
    templates render `metadata.name: << inputs.name >>` into flux-system, so Flux
    sees one Kustomization with two owners whatever this dict says. A caller that
    needs the per-ResourceSet view (check 1's "has no App Registry row", check 4's
    "is not an infra-pivot row") still reads `rows()`/`pivot_rows()` directly.

    `registration_graph` deliberately does NOT come through here: it needs every
    node a dep NAMES, including names no row declares (a dangling dep is a node
    with no outgoing edges, and it must still be walked so a loop through it is
    seen) — its union-of-names behaviour is load-bearing.
    """
    merged = {r["name"]: r for r in pivot_rows(snap)}
    merged.update(rows(snap))
    return merged


def dep_names(row: dict) -> list[str]:
    """The dep names one row declares, skipping entries that name nothing.

    A `deps` entry is a Flux `dependsOn` OBJECT (`- name: <dep>`,
    sorting.instructions.md) and the template renders the list verbatim, so a bare
    string there names no dependency at all. That shape reached this module as
    `TypeError: string indices must be integers` out of `deps_of` (verified), and check
    1b reports it — which is only true if the checks that walk rows do not crash on it
    first. For every row this repository has, the list is unchanged.
    """
    return [
        d["name"]
        for d in (row.get("deps") or [])
        if isinstance(d, dict) and isinstance(d.get("name"), str)
    ]


def deps_of(snap: Snapshot, name: str) -> set[str]:
    """The dep names the row `name` declares, in EITHER ResourceSet (`all_rows`).

    It used to see App Registry rows only, so a `pg-<name>.yaml` whose name matched
    an infra-pivot row would have read "no deps" — not a case this repository has,
    and not one the reader should have an opinion about.
    """
    return set(dep_names(all_rows(snap).get(name, {})))


def helmreleases(snap: Snapshot, app: str) -> list[pathlib.Path]:
    """The app's HelmRelease files, as the reader saw them."""
    return snap.files_under(f"apps/{app}", "helmrelease.yaml")


def helmrelease_text(snap: Snapshot, app: str) -> str:
    return "".join(snap.read_text(f) for f in helmreleases(snap, app))


def route_files(snap: Snapshot) -> list[pathlib.Path]:
    return sorted(
        p
        for p in snap.text
        if p.name == "httproute.yaml"
        and p.parent.parent.name in ("apps", "infrastructure")
    )


@dataclass(frozen=True)
class RouteDoc:
    """Shared structural projection of one `httproute.yaml` document.

    Check 12 (`routes`) owns `[route]` shape findings (`spec`, `hostnames`,
    `rules`); downstream readers (`route_hosts`, `app_rules`,
    `retired_route_filters`) read the pre-validated slots and decline
    silently on unreadable outer fields rather than duplicating `.get` chains.
    """

    path: pathlib.Path
    rel: str
    owner: str
    doc: dict
    spec: dict | None
    hostnames: list | None
    rules: list | None

    @property
    def valid_hostnames(self) -> list[str]:
        if not isinstance(self.hostnames, list):
            return []
        return [h for h in self.hostnames if isinstance(h, str)]

    @property
    def parent_refs(self) -> object:
        return self.spec.get("parentRefs") if isinstance(self.spec, dict) else None

    @property
    def rule_mappings(self) -> list[tuple[int, dict]]:
        if not isinstance(self.rules, list):
            return []
        return [
            (idx, rule)
            for idx, rule in enumerate(self.rules)
            if isinstance(rule, dict)
        ]


def read_routes(snap: Snapshot) -> list[RouteDoc]:
    """Read every `httproute.yaml` under `apps/` or `infrastructure/` once."""
    out: list[RouteDoc] = []
    for path in route_files(snap):
        doc = snap.first_doc(path)
        raw_spec = doc.get("spec")
        spec = raw_spec if isinstance(raw_spec, dict) else None
        raw_hosts = spec.get("hostnames") if spec is not None else None
        hostnames = raw_hosts if isinstance(raw_hosts, list) else None
        raw_rules = spec.get("rules") if spec is not None else None
        rules = raw_rules if isinstance(raw_rules, list) else None
        out.append(
            RouteDoc(
                path=path,
                rel=snap.rel(path),
                owner=path.parent.name,
                doc=doc,
                spec=spec,
                hostnames=hostnames,
                rules=rules,
            )
        )
    return out


def route_hosts(snap: Snapshot) -> dict[str, set[str]]:
    """Hostnames each owner's route(s) serve — one derivation, four consumers."""
    hosts: dict[str, set[str]] = {}
    for route in read_routes(snap):
        if route.hostnames is None:
            continue  # check 12 names missing/non-list `spec` and `spec.hostnames`
        hosts.setdefault(route.owner, set()).update(route.valid_hostnames)
    return hosts


def hostclasses_of(snap: Snapshot) -> hostclass.HostClasses:
    """Adapt `Snapshot` into a pure `hostclass.HostClasses` index."""
    return hostclass.HostClasses(
        rows(snap),
        {r["name"]: r for r in pivot_rows(snap)},
        route_hosts(snap),
    )


@dataclass(frozen=True)
class TemplateShapeProblem:
    """One YAML shape error inside `clusters/home/app-registry.yaml`'s template structure."""

    where: str
    err: yamlshape.ShapeError
    why: str

    def finding(self, label: str) -> Finding:
        """Render this structural problem under the owning check's `[label]`."""
        return _shape_finding(label, self.where, self.err, self.why)


@dataclass(frozen=True)
class AppRegistryTemplate:
    """Shared structural projection of `clusters/home/app-registry.yaml`'s template steps.

    Check 1b (`row_schema`) owns `spec` (`[registry]`), check 11 (`namespaces`) owns
    `spec.steps` and the `app` step Kustomization prune annotations (`[namespace]`), and
    check 6 (`app_rules`) owns the `patches` chain inside the `app` step (`[edge]`). One
    reader projects all three with `TemplateShapeProblem` context so checks preserve their
    own finding labels without repeating nested traversal.
    """

    spec: dict | None
    spec_readable: bool
    steps: list | None
    steps_problem: TemplateShapeProblem | None
    namespace_step: dict | None
    app_step: dict | None
    app_kustomizations: tuple[dict, ...]
    app_kustomization_annotations: tuple[tuple[dict | None, TemplateShapeProblem | None], ...]
    http_route_patches: tuple[dict, ...]
    patch_chain_problems: tuple[TemplateShapeProblem, ...]
    patch_chain_readable: bool

    def step_names(self) -> list[object]:
        return [s.get("name") for s in (self.steps or ()) if isinstance(s, dict)]


def read_app_registry_template(snap: Snapshot) -> AppRegistryTemplate:
    """Project `clusters/home/app-registry.yaml`'s steps, annotations, and HTTPRoute patches once."""
    reg = snap.first_doc(snap.abs(REGISTRY))
    raw_spec = reg.get("spec")
    spec_readable = raw_spec is None or isinstance(raw_spec, dict)
    spec = (raw_spec or {}) if spec_readable else None

    steps: list | None = None
    steps_problem: TemplateShapeProblem | None = None
    if spec_readable:
        steps, steps_err = yamlshape.listing(spec, "steps", prefix="spec")
        if steps_err is not None:
            steps_problem = TemplateShapeProblem(
                REGISTRY,
                steps_err,
                why="the steps that render the app namespaces — and the prune markers they carry — cannot "
                "be read, so neither they nor the markers are weighed here",
            )

    ns_step = next(
        (s for s in (steps or ()) if isinstance(s, dict) and s.get("name") == "namespace"),
        None,
    )
    app_step = next(
        (s for s in (steps or ()) if isinstance(s, dict) and s.get("name") == "app"),
        None,
    )
    raw_resources = app_step.get("resources") if isinstance(app_step, dict) else None
    app_resources = raw_resources if isinstance(raw_resources, list) else None
    kustomizations = tuple(
        res
        for res in (app_resources or ())
        if isinstance(res, dict) and res.get("kind") == "Kustomization"
    )

    ann_entries: list[tuple[dict | None, TemplateShapeProblem | None]] = []
    http_route_patches: list[dict] = []
    patch_problems: list[TemplateShapeProblem] = []
    patch_chain_readable = app_step is not None and isinstance(app_resources, list)

    for res in kustomizations:
        ann, ann_err = yamlshape.mapping(res, "metadata", "annotations", prefix="resources[]")
        ann_prob = (
            TemplateShapeProblem(
                f"{REGISTRY} app step",
                ann_err,
                why="the annotations that decide whether removing a row prunes this app "
                "cannot be read, so neither marker is weighed here",
            )
            if ann_err is not None
            else None
        )
        ann_entries.append((ann, ann_prob))

        kspec, err = yamlshape.mapping(res, "spec", prefix="the app step's resources[]")
        if kspec is None:
            patch_chain_readable = False
            if err is not None:
                patch_problems.append(
                    TemplateShapeProblem(
                        REGISTRY,
                        err,
                        why="the `patches` list lives under it, so whether one of them owns the edge identity "
                        "is not weighed here",
                    )
                )
            continue
        patches, err = yamlshape.listing(kspec, "patches", prefix="the app step's ")
        if patches is None:
            patch_chain_readable = False
            if err is not None:
                patch_problems.append(
                    TemplateShapeProblem(
                        REGISTRY,
                        err,
                        why="the patches this template applies cannot be read, so whether one of them owns the "
                        "edge identity is not weighed here",
                    )
                )
            continue
        for pi, pt in enumerate(patches):
            pt_map, err = yamlshape.mapping(pt, prefix=f"the app step's patches[{pi}]")
            if pt_map is None:
                patch_chain_readable = False
                if err is not None:
                    patch_problems.append(
                        TemplateShapeProblem(
                            REGISTRY,
                            err,
                            why="a patch entry that is not one applies nothing, so the HTTPRoute "
                            "patch this check asserts may be missing",
                        )
                    )
                continue
            target, err = yamlshape.mapping(pt_map, "target", prefix="the app step's patches[]")
            if target is None:
                patch_chain_readable = False
                if err is not None:
                    patch_problems.append(
                        TemplateShapeProblem(
                            REGISTRY,
                            err,
                            why="a patch target that is not one names no kind, so whether this is "
                            "the HTTPRoute patch that owns the edge identity is not weighed here",
                        )
                    )
                continue
            if target.get("kind") == "HTTPRoute":
                http_route_patches.append(pt_map)

    return AppRegistryTemplate(
        spec=spec,
        spec_readable=spec_readable,
        steps=steps,
        steps_problem=steps_problem,
        namespace_step=ns_step,
        app_step=app_step,
        app_kustomizations=kustomizations,
        app_kustomization_annotations=tuple(ann_entries),
        http_route_patches=tuple(http_route_patches),
        patch_chain_problems=tuple(patch_problems),
        patch_chain_readable=patch_chain_readable,
    )


