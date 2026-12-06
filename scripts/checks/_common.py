"""Shared check infrastructure: Finding helpers, shape guards, and Snapshot fact readers."""

from __future__ import annotations

import pathlib
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Mapping
from dataclasses import dataclass

from lintrepo import Finding
from lintrepo import Snapshot
from reporead import resourceset_inputs

import hostclass
import namespacesmodel
import registrytemplate
import routemodel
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
        "loader",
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

REGISTRY = namespacesmodel.REGISTRY
SUBSTRATE = "clusters/home/hardlink-substrate.yaml"
PIVOT = "clusters/home/infra-pivot.yaml"
POOL = "infrastructure/cilium/ippool.yaml"
AUTHELIA = "apps/authelia/configmap.yaml"
EDGE = "infrastructure/edge"
CNPG_DIR = "infrastructure/database/cnpg-cluster"
EGRESS_POLICY_DIR = "infrastructure/egress-gateway"
TF_VARIABLES = "terraform/variables.tf"

# The registry path and the prune marker vocabulary are `scripts/namespacesmodel.py`'s: it is
# the subject that asks "who declares this namespace, and may the pruner delete it?" of both
# media (a declared label and the template's literal lines), and one spelling of the path
# serves `REGISTRY` here, `registrytemplate`'s default and its bridge message.

# The four Gate Classes are `scripts/gateclass.py` — the TABLE (#412): one row per class
# carrying its four verdicts (Authelia ext-auth, Cloudflare Access application, zone WAF
# skip, and ADR-0047's `egress`). Nothing here re-states the vocabulary: check 1b validates a row's `edge:` through
# `gateclass.is_class`, and every check that CONSUMES the field asks `gateclass.row` what
# the class asks of the gate it is about. The ext-auth column is what used to be a literal
# set here — `{"sso", "native", "machine"}` plus a comment explaining that `gated` was
# absent — and a second copy of the four names is how the pivot's `edge: machin` stayed
# green (#331).

@dataclass(frozen=True)
class Registries:
    """BOTH ResourceSet documents and their rows, read ONCE.

    WHY A VALUE (#476). `rows`, `pivot_rows` and `all_rows` each re-extracted `spec.inputs`
    from the same two documents, and check 1b extracted them a fourth time to build its
    rosters next to the `HostClasses` this file had just built from the same rows. One read
    now yields the documents, the rows and the merge, and every consumer takes a slice of
    that: `rows()` / `pivot_rows()` / `all_rows()` are delegates over `registries(snap)`, and
    `row_schema` hands the same object's `docs` to the Row Schema Model.

    `docs` is keyed by the repo path a `RowSchema` names (`REGISTRY`, `PIVOT`), so a roster is
    the document its schema says it is rather than the one at a fixed position.
    """

    docs: Mapping[str, dict]
    app: Mapping[str, dict]
    pivot: tuple[dict, ...]

    def all_rows(self) -> dict[str, dict]:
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
        "is not an infra-pivot row") still reads `app`/`pivot` directly.

        `registration_graph` deliberately does NOT come through here: it needs every
        node a dep NAMES, including names no row declares (a dangling dep is a node
        with no outgoing edges, and it must still be walked so a loop through it is
        seen) — its union-of-names behaviour is load-bearing.
        """
        merged = {r["name"]: r for r in self.pivot}
        merged.update(self.app)
        return merged

    def hostclasses(self, routes: Mapping[str, Collection[str]]) -> hostclass.HostClasses:
        """Adapt these rows and the routes' hosts into the Host Class index."""
        return hostclass.HostClasses(self.app, {r["name"]: r for r in self.pivot}, routes)


def _build_registries(snap: Snapshot) -> Registries:
    app_doc = snap.first_doc(snap.abs(REGISTRY))
    pivot_doc = snap.first_doc(snap.abs(PIVOT))
    return Registries(
        docs={REGISTRY: app_doc, PIVOT: pivot_doc},
        app={r["name"]: r for r in resourceset_inputs(app_doc)},
        pivot=tuple(resourceset_inputs(pivot_doc)),
    )


def registries(snap: Snapshot) -> Registries:
    """Read both ResourceSet documents and extract their rows once.

    A row that is not a mapping, or that carries no string `name`, is left OUT rather
    than crashing every caller: `name` is the key of the whole interface and check 1b
    reports the row (`lintrepo.resourceset_inputs` is silent by contract for exactly that
    reason). Before #331 this lookup raised, so a row written one indentation level short
    was a traceback out of the pre-push gate — the one answer this file's contract excludes
    (see db_sets).
    """
    return snap.cached("registries", lambda: _build_registries(snap))


def rows(snap: Snapshot) -> dict[str, dict]:
    """The App Registry's input rows, keyed by name (`registries(snap).app`)."""
    return dict(registries(snap).app)


def substrate_rows(snap: Snapshot, out: list[Finding]) -> set[str] | None:
    """The substrate ResourceSet's member names — or None when the row set is unreadable.

    Read the way `rows()` reads a registration — a row that is not a mapping, or that carries
    no string `name`, is left OUT rather than crashing the checks around it — with ONE
    difference: this is the one ResourceSet document CHECK 1B DOES NOT COVER. Its `SCHEMAS`
    are the App Registry and the pivot, so nothing else in the gate reads this file's own
    shape, and `reporead.resourceset_inputs` would answer an EMPTY row list for a `spec` it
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
    return list(registries(snap).pivot)


def all_rows(snap: Snapshot) -> dict[str, dict]:
    """Every registration row across BOTH ResourceSets — `Registries.all_rows`, by name."""
    return snap.cached("all_rows", lambda: registries(snap).all_rows())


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


def read_routes(snap: Snapshot) -> list[routemodel.RouteDoc]:
    """Read every `httproute.yaml` under `apps/` or `infrastructure/` once.

    The shape walk does NOT happen here: it is `routemodel.read`, which returns the
    projection together with the problems it met (#476), so check 12 reports those problems
    and the host/parentRef readers read the same slots instead of re-walking the document.
    """
    return list(
        snap.cached(
            "routes",
            lambda: tuple(
                routemodel.read(snap.rel(path), snap.first_doc(path), owner=path.parent.name)
                for path in route_files(snap)
            ),
        )
    )


def route_hosts(
    snap: Snapshot, routes: list[routemodel.RouteDoc] | None = None
) -> dict[str, set[str]]:
    """Hostnames each owner's route(s) serve — one derivation, four consumers."""
    hosts: dict[str, set[str]] = {}
    for route in read_routes(snap) if routes is None else routes:
        names = route.valid_hostnames
        if not names:
            continue  # no readable hostname: check 12 names the shape, if there is one
        hosts.setdefault(route.owner, set()).update(names)
    return hosts


def hostclasses_of(
    snap: Snapshot, routes: list[routemodel.RouteDoc] | None = None
) -> hostclass.HostClasses:
    """Adapt `Snapshot` into a pure `hostclass.HostClasses` index."""
    if routes is None:
        return snap.cached("hostclasses", lambda: registries(snap).hostclasses(route_hosts(snap)))
    return registries(snap).hostclasses(route_hosts(snap, routes))


def registry_template(snap: Snapshot) -> registrytemplate.Template:
    """Project the App Registry template once — the `Snapshot` adapter for `registrytemplate`.

    Check 11 files `registrytemplate.namespace_problems` under `[namespace]` and check 6
    files `registrytemplate.edge_problems` under `[edge]`; the projection, and every
    assertion about its structure, are that module's (#476).
    """
    return snap.cached(
        "registry_template",
        lambda: registrytemplate.read(snap.first_doc(snap.abs(REGISTRY)), path=REGISTRY),
    )
