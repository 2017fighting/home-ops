"""Shared check infrastructure: Finding helpers, shape guards, and Snapshot fact readers."""

from __future__ import annotations

import pathlib
from collections.abc import Callable
from dataclasses import dataclass

from lintrepo import Finding
from lintrepo import Snapshot
from lintrepo import resourceset_inputs

def _find(check: str, msg: str) -> Finding:
    return Finding(check, msg)


def _unreadable_shape(where: str, field: str, value: object, want: str, why: str) -> str:
    """The sentence for a key whose value is not the shape a check reads.

    A YAML file can put anything where a mapping or a list belongs, so EVERY read of a
    nested field is a shape the check has to survive. `CannotRun` is for a check that could
    not look at all; this is the other answer — the check looked, found a shape it refuses
    to guess at, and says which FILE, which FIELD and what it met instead of `want`. The
    label stays the caller's, because one shape can be two subjects' business.

    `why` finishes the sentence with what the check therefore cannot judge, which is the
    part only the caller knows.
    """
    return f"{where}: `{field}` is {type(value).__name__}, not {want} — {why}"


# The phrase a kind is REPORTED as (`_unreadable_shape`'s `want`). Two entries, because two
# shapes are what a nested field is ever asked for.
SHAPE_WORDS = {dict: "a mapping", list: "a list"}


def _read_level(
    out: list[Finding],
    label: str,
    where: str,
    field: str,
    value: object,
    kind: type,
    why: str,
) -> dict | list | None:
    """Read ONE level of a parsed document as the shape the check needs from it.

    THE ONE READING of the `(x or {}).get(...)` idiom (#416), which folds two different facts
    into one answer: `x or {}` only falls back when `x` is FALSY, so a key that is absent reads
    as the empty default — the level below says exactly what it always said — while a key that
    is THERE in another shape reaches `.get` on an int (or `for` on one, or iterates a STRING
    into one entry per letter) and raises out of the pre-push gate.

    Here the two are different answers, which is the rule #414 established: ABSENT is a fact,
    so the default comes back and the caller reads on; ANOTHER SHAPE is a reason, so one
    finding worded by `_unreadable_shape` (file + field + what it met + what it costs) is
    appended to `out` and `None` comes back, and the caller DECLINES the assertions that
    depended on it instead of answering them from an empty default.

    `kind` is the shape asked for, and it is ONE argument: the absent default is `kind()`, so
    the shape tested for and the shape the sentence names cannot disagree (`absent=[]` with
    "not a mapping" used to be representable).

    `out` and `label` are the caller's because one shape can be two subjects' business, and the
    caller is the one that knows what its own assertions cost. `_header_names` is the same
    reading for a list of strings, with a WRONG ENTRY named by index. The other shape idiom
    this module keeps — `if not isinstance(...): continue`, a walk skipping a value it cannot
    use — is a DECLINE in the same sense, and every site owes its reason where it stands;
    `test_lint.bare_shape_skips` is the list of them, read off this file's AST.
    """
    absent = kind()
    if value is None:
        return absent
    if not isinstance(value, kind):
        out.append(_find(label, _unreadable_shape(where, field, value, SHAPE_WORDS[kind], why)))
        return None
    return value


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
# carrying its three verdicts (Authelia ext-auth, Cloudflare Access application, zone WAF
# skip). Nothing here re-states the vocabulary: check 1b validates a row's `edge:` through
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
    spec = _read_level(
        out,
        "substrate",
        SUBSTRATE,
        "spec",
        doc.get("spec"),
        dict,
        "the media-mount row set cannot be read, so which apps share the substrate is not "
        "weighed here",
    )
    if spec is None:
        return None
    inputs = _read_level(
        out,
        "substrate",
        SUBSTRATE,
        "spec.inputs",
        spec.get("inputs"),
        list,
        "every substrate row is an entry of it, so which apps share the media mount is not "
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
                _find(
                    "substrate",
                    _unreadable_shape(
                        SUBSTRATE,
                        f"spec.inputs[{i}]",
                        row,
                        "a row with a string `name`",
                        "a substrate row that names no app cannot be weighed against the apps, "
                        "so which apps share the media mount is not judged here",
                    ),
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


def route_hosts(snap: Snapshot) -> dict[str, set[str]]:
    """Hostnames each owner's route(s) serve — one derivation, four consumers.

    A route DOCUMENT's shape is check 12's (`[route]`: `spec`, `hostnames`, `rules` and a
    rule entry that is not a mapping), so a document this cannot read contributes no
    hostnames rather than a finding of its own — and since 12 has already failed loudly on
    that file, no hostname goes silently unowned either.
    """
    hosts: dict[str, set[str]] = {}
    for path in route_files(snap):
        spec = snap.first_doc(path).get("spec")
        if not isinstance(spec, dict):
            continue  # check 12 names the route document's shape; no hostnames to derive
        hostnames = spec.get("hostnames")
        if not isinstance(hostnames, list):
            continue  # likewise the hostnames list; this map contributes nothing for it
        hosts.setdefault(path.parent.name, set()).update(h for h in hostnames if isinstance(h, str))
    return hosts


