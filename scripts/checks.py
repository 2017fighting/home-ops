#!/usr/bin/env python3
"""The lint's checks: every numbered invariant, each a function of a Snapshot.

A check takes a `Snapshot`, returns findings, and does nothing else. It opens no
file, runs no command, and reads no state that an earlier check happened to
leave behind: every fact it argues about is either in the snapshot or derived by
one of the named helpers at the top. That is the depth this module has — the
interface is "snapshot in, findings out", and behind it sit the numbered
invariants whose rationale fills the comments below.

The numbering is the one this repository cites. CONTEXT.md, the manifests and
several ADRs name `check 13`, `check 4b`, `check 10` by number, so the numbers
are kept — including the hole at 15, which retired with its subject in #228
(ADR-0026) and is deliberately not reused. 19 (the commands the docs advertise)
and 20 (structural key order) are the newest; 19 judges the front-door
documents, 20 the manifests' own field order.

The numbers are DATA, not a comment header (#410): each check has one `Check`
record at the bottom of this file, and `checks.ORDER` is the tuple of them. That
tuple is the ONE statement of what runs and in what order — `scripts/lint.py`
iterates it and runs `check.fn(snap)`, so a check's identity (the name a test
calls, the number a document cites) travels with the function instead of only
beside it.
"""

from __future__ import annotations

import difflib
import os
import pathlib
import re
import tomllib
from collections.abc import Callable
from collections.abc import Iterator
from dataclasses import dataclass

import yaml

from lintrepo import CannotRun
from lintrepo import Finding
from lintrepo import resourceset_inputs
from lintrepo import Snapshot

import autheliamodel
import cfmodel
import egressmodel
import gateclass
import tfread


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
# An App Registry row and an Infra Pivot row are the REGISTRATION interface for
# everything this repo deploys: one row of facts per app / per infra Kustomization,
# rendered by one shared template. Until #331 that interface was untyped — a row
# accepted any key, the template silently ignored the ones it did not read, and
# three failures were probed on the real tree with this gate GREEN:
#
#   * `extraNsLabels` misspelled `extraNsLabel` on a privileged app's row: the
#     rendered Namespace lost all three `pod-security.kubernetes.io/*` labels, so
#     the app ran under the default (restricted) admission profile instead.
#   * a registry row carrying `timeout: 30m`: the `app` step hardcodes `timeout: 5m`,
#     so the rendered Kustomization kept 5m and the field was inert — a caller who
#     set it believed something that is not true.
#   * the pivot's `flux-webhook` row carrying `edge: machin`: `edge` was validated for
#     App Registry rows only, so the class that keeps a non-browser client out of the
#     zone WAF's challenge could be misspelled with nothing red (and Terraform, which
#     derives the WAF skip from that very field, would then skip nothing).
#
# So a row is judged against the template that renders it. THE SCHEMA IS DATA, in
# three parts:
#
#   ROW_FIELDS     the shared field vocabulary — every key a registration may carry, its
#                  validator (`kind`, one of the functions in `ROW_VALIDATORS`) and the
#                  reason it exists. ONE dict for both ResourceSets: the two share the
#                  vocabulary (`name`, `path`, `edge`, `deps`, `extraNsLabels`, `source`,
#                  `timeout`, `wait`) and differ only in which fields each template reads.
#   RowSchema      per ResourceSet: WHICH of those fields a row may carry, and which
#                  template renders it (`spec.steps` for the registry, `spec.resources`
#                  for the pivot). `SCHEMAS` is the two-row list — not a second copy of
#                  the vocabulary, and not a second copy of any judgement.
#   RETIRED_FIELDS keys that are gone, with the tombstone a row naming one gets. This is
#                  where a retirement lands (#217 put `profile` here), so the next one
#                  does not become a branch in the loop.
#
# AND THE DECLARATION IS COMPARED TO THE TEMPLATE, so the two cannot drift. For each
# ResourceSet this check derives the row keys that ResourceSet's OWN template reads
# (`template_reads`: `inputs.<k>`, `inputs | dig "<k>"`, `index inputs "<k>"` anywhere
# under `spec` except the rows themselves) and requires
#
#       declared fields  ==  template reads  ∪  fields read OUTSIDE the template
#
# in both directions, plus two smaller claims the same data answers: a field declared
# external that the template now reads (drop the citation), and a citation whose file
# the commit no longer has (the reader moved — update the citation, not the finding).
# `edge` is the field in the third set: it renders NOTHING in Kubernetes, so its readers
# are check 4b (the Authelia bypass table) and `terraform/cloudflare/`, which is exactly
# why a `RowSchema` cannot be derived from its template alone.
#
# Requiredness is derived, not declared: a field the template reads WITHOUT a `dig`
# default is one the operator's `missingkey=error` render cannot do without, so a row
# that omits it is a finding here rather than an apply-time template error. That is the
# same data (`template_reads` returns has-default per field) answering the second half
# of "their defaults".
#
# Labels. A finding keeps the label of the thing that is wrong: `registry` / `pivot` for
# the row interface of that ResourceSet (one registration, one file), `edge` for the Gate
# Class VALUE (the label the four-class vocabulary already reports under — and the
# misspelled pivot row is the case that used to have no label at all), `deps` for a dep
# entry that is not a Flux `dependsOn` object, and `profile` for the retired key.
# `RowSchema.label` is that choice, stated once per ResourceSet. `schema` is the label for
# the DECLARATION being wrong rather than a row: a `ROW_FIELDS` entry whose validator the
# module cannot call is nobody's row, and it disables the type check for both rosters.
RowProblems = list[tuple[str, str]]


def _text_field(schema: "RowSchema", field: str, value: object) -> RowProblems:
    """A non-empty string (`name`, `source`) — the shape both templates interpolate."""
    if not isinstance(value, str) or not value:
        return [(schema.label, f"declares {field}: {value!r} — expected a non-empty string")]
    return []


def _path_field(schema: "RowSchema", field: str, value: object) -> RowProblems:
    """`path`: a non-empty string, repo-root-relative with no leading `./`."""
    problems = _text_field(schema, field, value)
    if not problems and isinstance(value, str) and value.startswith("./"):
        problems.append(
            (
                schema.label,
                f"declares path: {value!r} — the build root is repo-root-relative with no "
                f"leading `./`, because both templates prefix it themselves",
            )
        )
    return problems


def _gate_class_field(schema: "RowSchema", field: str, value: object) -> RowProblems:
    """`edge`: one of the four Gate Classes (CONTEXT.md, ADR-0020, `scripts/gateclass.py`)."""
    if gateclass.is_class(value):
        return []
    # ONE finding for one typo, in BOTH ResourceSets, and it carries what the
    # invalid value DOES as well as what it is: `gated_hosts` is the COMPLEMENT
    # of Terraform's native/machine filter (terraform/cloudflare/locals.tf,
    # ADR-0020 §9), so a class outside the four is not inert — the name moves
    # from the WAF skip to the Access applications, and the client that cannot
    # answer a browser gate answers 403 `Cf-Mitigated: challenge` instead.
    # The Cloudflare half of that sentence used to be a second finding (check
    # 18, #333); it belongs where the judgement is, so one repair is one edit.
    return [
        (
            "edge",
            f"declares edge: {value!r}, which is not a Gate Class — the four are "
            f"{' | '.join(gateclass.NAMES)} (CONTEXT.md 'Gate Class', ADR-0020), and nothing "
            f"outside that set classifies the row — it gates nothing. Terraform derives BOTH "
            f"Cloudflare surfaces from this one field, and `gated_hosts` is the complement of "
            f"the native/machine filter, so the row's name loses the zone WAF skip and gains "
            f"an Access application: a client that cannot answer a browser gate (GitHub's "
            f"webhook POST, `cloudflared access`) then answers 403 `Cf-Mitigated: challenge`, "
            f"which reads as an outage rather than as a config error",
        )
    ]


def _timeout_field(schema: "RowSchema", field: str, value: object) -> RowProblems:
    """`timeout`: a Go duration, because Flux parses the rendered field as one."""
    if not isinstance(value, str) or not DURATION_RE.match(value):
        return [
            (
                schema.label,
                f"declares timeout: {value!r} — expected a Go duration (`30s`, `5m`, `1h30m`), "
                f"which is what the rendered Kustomization's `timeout` is typed as",
            )
        ]
    return []


def _wait_field(schema: "RowSchema", field: str, value: object) -> RowProblems:
    """`wait`: a bare boolean — the template renders it into `spec.wait`."""
    if not isinstance(value, bool):
        return [(schema.label, f"declares wait: {value!r} — expected bare true or false")]
    return []


def _labels_field(schema: "RowSchema", field: str, value: object) -> RowProblems:
    """`extraNsLabels`: a flat string map the namespace step quotes into labels."""
    if not isinstance(value, dict):
        return [
            (
                schema.label,
                f"declares extraNsLabels: {value!r} — expected a mapping of label key to value",
            )
        ]
    problems: RowProblems = []
    for key, label in sorted(value.items()):
        if not isinstance(key, str) or not isinstance(label, str):
            problems.append(
                (
                    schema.label,
                    f"declares extraNsLabels entry {key!r}: {label!r} — both sides must be "
                    f"strings, because the template quotes the value into the Namespace "
                    f"labels where a nested value renders as `map[...]`",
                )
            )
        if key in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY):
            problems.append(
                (
                    schema.label,
                    f"declares extraNsLabels entry {key!r}, which OVERRIDES the template's "
                    f"prune-disabled marker — the row's labels are ranged in AFTER the two "
                    f"markers, so this re-arms the mechanism that can delete the namespace "
                    f"and everything in it (check 11 reads the template's literal lines and "
                    f"cannot see a row override)",
                )
            )
    return problems


def _deps_field(schema: "RowSchema", field: str, value: object) -> RowProblems:
    """`deps`: a list of `- name: <dep>` objects — Flux's `dependsOn` shape, verbatim."""
    if not isinstance(value, list):
        return [("deps", f"declares deps: {value!r} — expected a list of `{{name: <dep>}}` objects")]
    problems: RowProblems = []
    for idx, dep in enumerate(value, 1):
        if not isinstance(dep, dict):
            problems.append(
                (
                    "deps",
                    f"declares deps entry #{idx}: {dep!r} — not an object. The template "
                    f"renders this list straight into Flux `dependsOn`, where only objects "
                    f"resolve (sorting.instructions.md: `- name: <dep>`)",
                )
            )
            continue
        extra = sorted(set(dep) - set(DEP_KEYS))
        if extra:
            problems.append(
                (
                    "deps",
                    f"declares deps entry #{idx} carrying {extra} — a Flux `dependsOn` "
                    f"reference is {list(DEP_KEYS)} and nothing else",
                )
            )
        if not isinstance(dep.get("name"), str) or not dep.get("name"):
            problems.append(("deps", f"declares deps entry #{idx} with no `name` — a dep entry is `- name: <dep>`"))
    return problems


# The whole type vocabulary, as the FUNCTIONS THEMSELVES rather than as names for them.
# A `kind` string used to select a branch in `value_problems`, so a one-character typo
# in `ROW_FIELDS` (`"gate_class"` for `"gate-class"`) matched no branch and the check
# went SILENT — which reads as a pass, the one answer a lint must never give by
# accident. A callable cannot be mistyped into non-existence: `ROW_FIELDS` either holds
# one of these or holds something `row_schema` reports (see `undescribed_kind`).
ROW_VALIDATORS: tuple[Callable[["RowSchema", str, object], RowProblems], ...] = (
    _text_field,
    _path_field,
    _gate_class_field,
    _timeout_field,
    _wait_field,
    _labels_field,
    _deps_field,
)


def undescribed_kind(field: str) -> str | None:
    """Why `ROW_FIELDS[field].kind` is not a validator, or None when it is one.

    The declaration is data a future edit can get wrong, and getting it wrong must be a
    FINDING rather than silence (`kind="gate_class"` matched no branch and the field
    stopped being checked) or a traceback (`kind` missing entirely would raise out of the
    pre-push hook, the answer this module's contract excludes).
    """
    entry = ROW_FIELDS.get(field)
    if entry is None:
        return f"ROW_FIELDS does not describe {field!r}"
    if not callable(entry.kind) or entry.kind not in ROW_VALIDATORS:
        return (
            f"ROW_FIELDS[{field!r}].kind is {entry.kind!r}, which is not one of "
            f"ROW_VALIDATORS — the field would be accepted without being checked"
        )
    return None


@dataclass(frozen=True)
class RowField:
    """One entry of the registration vocabulary: what it holds, and who reads it.

    `kind` IS the validator — one of the functions in `ROW_VALIDATORS`, taking
    `(schema, field, value)` and returning `(label, problem)` pairs. That is the type
    half of the schema, and the reason a field cannot be added by editing a template
    alone: a template makes a field READ, and this dict makes it CHECKED. Holding the
    function rather than its name is deliberate: a mistyped name selected no branch and
    the field went unchecked in silence (see `ROW_VALIDATORS`). `readers` is non-empty
    for a field whose readers are outside the template that renders the row; those paths
    must exist in the commit and their text must mention the field, which is what keeps a
    citation from naming a reader that moved away or stopped reading. The mention is a
    substring, not a parse: it rules out the wrong-file citation, not a stale comment
    (see `row_schema`).
    """

    kind: Callable[["RowSchema", str, object], RowProblems]
    why: str
    readers: tuple[str, ...] = ()


@dataclass(frozen=True)
class RowSchema:
    """One ResourceSet's row interface: the file, the template, the permitted fields.

    `where` is the ResourceSet manifest (one of these per registry), `template` names the
    part of it that renders a row — quoted in a finding so the reader knows WHICH
    template ignores the key — and `label` is the finding label for its row interface.
    """

    where: str
    template: str
    label: str
    fields: tuple[str, ...]


ROW_FIELDS: dict[str, RowField] = {
    "name": RowField(
        _text_field,
        "the row's identity — the rendered object's name (the app's Namespace, or the "
        "infra Kustomization's) — and the ONE field no template can default",
    ),
    "path": RowField(
        _path_field,
        "the build root the rendered Kustomization points at; repo-root-relative and "
        "WITHOUT a leading `./`, since both templates prefix it themselves",
    ),
    "edge": RowField(
        _gate_class_field,
        "the row's Gate Class (CONTEXT.md, ADR-0020) — gated | sso | native | machine. It "
        "renders nothing in Kubernetes: the K8s side follows from the absence of a bypass "
        "rule in authelia's access_control, and Terraform derives the Cloudflare side "
        "(Access applications for gated/sso, the zone WAF's skip rule for native/machine)",
        readers=("terraform/cloudflare/locals.tf",),
    ),
    "deps": RowField(
        _deps_field,
        "the registration's topology: rendered verbatim as Flux `dependsOn`, so every entry "
        "is an OBJECT (`- name: <dep>`) — a bare string renders a reference nothing resolves",
    ),
    "extraNsLabels": RowField(
        _labels_field,
        "extra labels on the Namespace the registry's `namespace` step renders — the only "
        "way a privileged app gets its pod-security admission profile (set anywhere else, "
        "or misspelled here, it renders a namespace without it)",
    ),
    "source": RowField(
        _text_field,
        "the GitRepository a pivot row's Kustomization reads when it is not the default "
        "flux-system — an external path, so the build root is not in this repo",
    ),
    "timeout": RowField(
        _timeout_field,
        "the reconciliation timeout the PIVOT renders into its Kustomization (`dig` default "
        "5m), raised for the components whose apply really takes longer",
    ),
    "wait": RowField(
        _wait_field,
        "whether the pivot's Kustomization waits for its objects to become healthy (`dig` "
        "default true) — set false for a component with nothing to health-check",
    ),
}

# One entry per retired registration key: (finding label, tombstone). Data, not a branch
# in the loop — `profile` died with the whole Workload Profile vocabulary in #217 (a row
# naming it again is a typo or a design reversal, and the ConfigMap it once rendered no
# longer exists), and the next retirement is a line here.
RETIRED_FIELDS: dict[str, tuple[str, str]] = {
    "profile": (
        "profile",
        "`profile` is retired (#217, with the whole Workload Profile vocabulary) — "
        "scheduling is expressed by resource limits alone (nvidia.com/gpu is the GPU pin); "
        "remove the field",
    ),
}

# Flux's `dependsOn` entry is a CrossNamespaceObjectReference: these four keys, nothing
# else. `name` is the one every entry must carry (an entry without it resolves nothing).
DEP_KEYS = ("apiVersion", "kind", "name", "namespace")

# Both schemas' rows. Two entries, one vocabulary, one judgement — a third ResourceSet
# (the hardlink substrate's rows are membership, not registration) would add a row here
# and nothing else.
SCHEMAS = (
    RowSchema(
        where=REGISTRY,
        template="spec.steps",
        label="registry",
        fields=("name", "path", "edge", "deps", "extraNsLabels"),
    ),
    RowSchema(
        where=PIVOT,
        template="spec.resources",
        label="pivot",
        fields=("name", "path", "edge", "deps", "source", "timeout", "wait"),
    ),
)

# `inputs.name` / `inputs | dig "name" <default>` / `index inputs "name"` — the three
# forms sprig/Go templates reach a row field by, and the only ones this repo uses. Only
# the `dig` form supplies a default, so it is the one captured separately: see
# `template_reads`.
INPUT_DOT_RE = re.compile(r"\binputs\.([A-Za-z_]\w*)")
INPUT_DIG_RE = re.compile(r'\binputs\s*\|\s*dig\s+"([A-Za-z_]\w*)"')
INPUT_INDEX_RE = re.compile(r'\bindex\s+\$?inputs\s+"([A-Za-z_]\w*)"')

# A Go duration — what a Flux Kustomization's `timeout` takes: one or more number+unit
# pairs (`30s`, `5m`, `1h30m`). Checked because the template renders the value straight
# into a field Flux parses, so `30` (or `30min`) fails at apply, not here.
DURATION_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?(?:ns|us|\u00b5s|ms|s|m|h))+$")


def _template_strings(node) -> Iterator[str]:
    """Every string in a parsed subtree — the text a template is written in."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _template_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _template_strings(value)


def strip_yaml_comments(text: str) -> str:
    """A block scalar's text with the lines that are YAML COMMENTS removed.

    A ResourceSet template that arrives as a block scalar (`resourcesTemplate: |`) is
    carried as raw text, comments and all, and its content is ALSO a kustomize YAML
    document — so a `#` line in it is a comment twice over: the operator renders it
    (YAML) and kustomize applies the result (YAML again). Neither reads it, so
    `template_reads` must not count one as a read. Verified on the real
    `clusters/home/app-registry.yaml`: adding `# (was: << inputs | dig "timeout" "5m" >>)`
    to the namespace step's template renders NOTHING, and the gate then stayed green with
    `timeout` declared on the schema and `timeout: 30m` on a row while the rendered
    Kustomization still said `5m` — precisely the inert-field failure check 1b exists
    for, reintroduced by a comment.

    What is NOT a comment, and survives verbatim:

      * a `#` inside a QUOTED scalar — that is data (`key: "a # b"`), and a read later on
        the same line is still seen. A quote opens a scalar only where YAML lets a node
        begin (start of a line, or after `:`,`-`,`,`,`[`,`{`,`?`), so the apostrophe in
        `don't` does not start swallowing the rest of the template;
      * a `<< … >>` template expression, skipped whole: it IS the read;
      * a `#` glued to a non-space character (`path: ./apps/#x`) — YAML starts a comment
        at the beginning of a line or after whitespace, nowhere else.

    One limit, stated because it is real: a string that was already PARSED (the registry's
    `spec.steps[*].resources` arrive as objects, and YAML stripped their `#` comments on
    the way in) has lost its inner quotes, so a `#` inside a parsed value's text is read
    as a comment here. Nothing in this repo's two templates is in that position — the
    templates are block scalars, the parsed half carries no `#` at all — and the failure
    mode is a MISSING read, which `row_schema` reports as "the template never reads it"
    rather than as a pass.
    """
    out: list[str] = []
    i, n = 0, len(text)
    # A YAML node may begin at the start of a line and after a separator; a quote there
    # opens a scalar, anywhere else it is an ordinary character.
    node_start = True
    while i < n:
        c = text[i]
        if c == "\n":
            out.append(c)
            i += 1
            node_start = True
            continue
        if c in " \t\r":
            out.append(c)
            i += 1
            continue  # the run of spaces keeps `node_start` as the separator left it
        if c == "#" and (node_start or text[i - 1] in " \t"):
            j = text.find("\n", i)
            i = n if j < 0 else j  # the newline itself stays
            continue
        if text.startswith("<<", i):
            j = text.find(">>", i + 2)
            j = n if j < 0 else j + 2
            out.append(text[i:j])
            i = j
            node_start = False
            continue
        if c in "\"'" and node_start:
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if (c == '"' and text[j] == "\\") else 1
            j = min(j + 1, n)
            out.append(text[i:j])
            i = j
            node_start = False
            continue
        out.append(c)
        i += 1
        node_start = c in ":-,[{?"
    return "".join(out)


def template_reads(doc: dict) -> dict[str, bool]:
    """The row keys a ResourceSet's own template reads, and whether it defaults them.

    `{field: has_default}` derived from the manifest itself: the render source is
    `spec.steps[*].resources` / `resourcesTemplate` for the registry and `spec.resources`
    for the pivot, but this walks every string under `spec` except the ROWS, so a
    template moved between those keys keeps answering. `has_default` is the `dig` form
    (`inputs | dig "timeout" "5m"`) — the one form that survives a missing key under the
    operator's `missingkey=error`, which is what makes a field required or optional.
    """
    spec = {k: v for k, v in (doc.get("spec") or {}).items() if k not in ("inputs", "inputsFrom")}
    reads: dict[str, bool] = {}
    for text in _template_strings(spec):
        text = strip_yaml_comments(text)
        for match in INPUT_DIG_RE.finditer(text):
            reads[match.group(1)] = True
        for regex in (INPUT_DOT_RE, INPUT_INDEX_RE):
            for match in regex.finditer(text):
                reads.setdefault(match.group(1), False)
    return reads


def value_problems(schema: RowSchema, field: str, value) -> RowProblems:
    """`(label, problem)` for one field's value — empty when it is well typed.

    The type half of `ROW_FIELDS`: the validator a field declares is called in exactly one
    place, so a field's type is stated once for both ResourceSets. A problem returns the
    label too because two of them are not the row-interface label: an `edge` value is the
    Gate Class vocabulary (label `edge`) and a `deps` entry is Flux's `dependsOn` shape
    (label `deps`).

    A field `ROW_FIELDS` does not describe — or one whose `kind` is not a validator — is
    NOT this function's judgement: `row_schema` reports the declaration itself, once, and
    declines to type-check a value against a type it cannot read. Returning [] here is
    therefore "no type problem found", never "this field is fine".
    """
    entry = ROW_FIELDS.get(field)
    if entry is None or not callable(entry.kind) or entry.kind not in ROW_VALIDATORS:
        return []
    return entry.kind(schema, field, value)


def unknown_field_hint(field: str, schema: RowSchema) -> str:
    """What to say about a key the roster does not permit: where it DOES belong, or a typo.

    Three cases, and they are different mistakes: a field another ResourceSet declares
    (the registry carrying the pivot's `timeout` — #331's second probe, where the honest
    answer is "this field belongs to the other registration, and here the template owns
    the constant"), a near-miss of a field this roster does declare (a typo), and a key
    that names nothing anywhere.
    """
    elsewhere = [
        other.label
        for other in SCHEMAS
        if other.where != schema.where and field in other.fields
    ]
    if elsewhere:
        return (
            f"{field!r} is a field of the {'/'.join(elsewhere)} rows, not of this "
            f"registration — a field belongs to the template that renders it"
        )
    if field not in ROW_FIELDS:
        near = difflib.get_close_matches(field, sorted(schema.fields), n=1)
        if near:
            return f"Did you mean {near[0]!r}?"
    return f"Row fields: {', '.join(schema.fields)}"


def row_schema(snap: Snapshot) -> list[Finding]:
    """The row schemas, judged against the templates that render them (#331).

    The declaration is judged BEFORE the rows, in both directions: a `ROW_FIELDS` entry
    whose `kind` is not a validator, and a `SCHEMAS` entry naming a field `ROW_FIELDS`
    does not describe, are findings about the schema itself. Both used to be a crash or a
    silence — the two answers this module's contract forbids (a `KeyError` out of the
    pre-push hook, and a field accepted without ever being type-checked, which reads as a
    pass). A field the schema cannot describe is then DROPPED from every comparison below
    rather than guessed at: the finding above it is the repair.
    """
    out: list[Finding] = []
    # The vocabulary first: a `kind` this module cannot call disables the type check for
    # that field in BOTH ResourceSets, so it is reported once, at the declaration.
    for field in sorted(ROW_FIELDS):
        undescribed = undescribed_kind(field)
        if undescribed:
            out.append(
                _find(
                    "schema",
                    f"checks.ROW_FIELDS: {undescribed}. A field whose validator this module "
                    f"cannot call is accepted on any row without being checked — silence, "
                    f"which reads as a pass; point `kind` at a function in ROW_VALIDATORS",
                )
            )
    for schema in SCHEMAS:
        doc = snap.first_doc(snap.abs(schema.where))
        # THE RESOURCESET DOCUMENT'S OWN SHAPE IS THIS CHECK'S (1b). `first_doc` guarantees
        # the top document is a mapping and nothing below it, so `spec` (and the `inputs`
        # list inside it) is a shape a YAML file can put something else in — and it used to
        # be an `AttributeError` out of the pre-push gate, one level above the per-row
        # finding this check already had. Named ONCE here: every other reader of these two
        # files (`rows`, `pivot_rows`, 6's steps walk, 11's) declines on it, and this is the
        # finding it declines to repeat.
        spec = _read_level(
            out,
            schema.label,
            schema.where,
            "spec",
            doc.get("spec"),
            dict,
            "the row set and the template this schema describes cannot be read, so no row "
            "of this ResourceSet is weighed here",
        )
        if spec is None:
            continue
        inputs = _read_level(
            out,
            schema.label,
            schema.where,
            "spec.inputs",
            spec.get("inputs"),
            list,
            "every registration row is an entry of it, so this ResourceSet's row set is not "
            "weighed here",
        )
        inputs = inputs if inputs is not None else []  # reported above: no row, no silence
        reads = template_reads(doc)
        declared = set(schema.fields)
        rendered_by = f"{schema.where} {schema.template}"
        for field in sorted(declared - set(ROW_FIELDS)):
            out.append(
                _find(
                    schema.label,
                    f"{rendered_by}: SCHEMAS declares {field!r}, which ROW_FIELDS does not "
                    f"describe — nothing states that field's type, so a row carrying it is "
                    f"accepted unchecked (and the description below would name a field it "
                    f"cannot read). Add the ROW_FIELDS entry, or drop the field from this "
                    f"roster",
                )
            )
        declared &= set(ROW_FIELDS)
        external = {f for f in declared if ROW_FIELDS[f].readers}

        # -- the schema against the template it claims to describe -----------
        for field in sorted(declared - set(reads) - external):
            out.append(
                _find(
                    schema.label,
                    f"{rendered_by}: the row schema declares {field!r}, which this template "
                    f"never reads — a row carrying it renders exactly as if the field were "
                    f"absent, the inert-field failure this schema exists to make red. Read it "
                    f"here, or drop it from SCHEMAS and ROW_FIELDS together",
                )
            )
        for field in sorted(set(reads) - declared):
            why = (
                "ROW_FIELDS does not describe it, so no row value is ever type-checked"
                if field not in ROW_FIELDS
                else "the schema does not list it, so no row may carry it"
            )
            out.append(
                _find(
                    schema.label,
                    f"{rendered_by}: the template reads {field!r} but {why} — a field the "
                    f"template reads IS the row interface; declare it or stop reading it",
                )
            )
        for field in sorted(declared & set(reads) & external):
            out.append(
                _find(
                    schema.label,
                    f"{rendered_by}: {field!r} is declared read OUTSIDE the template "
                    f"({', '.join(ROW_FIELDS[field].readers)}) and the template reads it too — "
                    f"drop the citation or the template read, so the interface says one thing",
                )
            )
        for field in sorted(declared):
            for path in ROW_FIELDS[field].readers:
                # A citation is a READ, not a path: the file must be tracked AND its text
                # must mention the field. The second half is a substring, deliberately
                # cheap — it is not a parser, and `edge` inside a comment would satisfy
                # it — but it rules out the citation that points at the wrong file
                # (`edge` citing variables.tf, which is present and says nothing about a
                # Gate Class), which is the way a citation rots after the reader is
                # renamed rather than deleted.
                if path not in snap.tracked:
                    out.append(
                        _find(
                            schema.label,
                            f"{field!r} is declared read outside the template by {path}, which "
                            f"this commit does not have — the reader moved, so the field's "
                            f"citation (checks.ROW_FIELDS) is stale; update it rather than "
                            f"widening this lint's scope",
                        )
                    )
                    continue
                if field not in snap.read_text(snap.abs(path)):
                    out.append(
                        _find(
                            schema.label,
                            f"{field!r} is declared read outside the template by {path}, which "
                            f"no longer mentions {field!r} — the reader stopped reading the "
                            f"field (or never did), so the citation (checks.ROW_FIELDS) is stale; "
                            f"point it at the file that reads it, or drop the citation",
                        )
                    )

        # -- the rows themselves ---------------------------------------------
        for idx, row in enumerate(inputs, 1):
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                out.append(
                    _find(
                        schema.label,
                        f"{schema.where}: input row #{idx} is {row!r}, not a mapping with a "
                        f"`name` — every row is a registration, and `name` is its key",
                    )
                )
                continue
            name = row["name"]
            for field in sorted(set(row) - declared):
                if field in RETIRED_FIELDS:
                    label, text = RETIRED_FIELDS[field]
                    out.append(_find(label, f"{schema.where}: row {name!r}: {text}"))
                    continue
                out.append(
                    _find(
                        schema.label,
                        f"{schema.where}: row {name!r} carries {field!r}, which the template "
                        f"that renders this registration ({rendered_by}) never reads — the "
                        f"row renders exactly as if the field were absent, so a typo here "
                        f"changes nothing on the cluster. "
                        + unknown_field_hint(field, schema),
                    )
                )
            for field in schema.fields:
                if field not in row:
                    continue
                for label, problem in value_problems(schema, field, row[field]):
                    out.append(_find(label, f"{schema.where}: row {name!r} {problem}"))
            for field in sorted(f for f in declared if f in reads and not reads[f]):
                if field not in row:
                    out.append(
                        _find(
                            schema.label,
                            f"{schema.where}: row {name!r} declares no {field!r} "
                            f"({ROW_FIELDS[field].why}) — this template reads it with no "
                            f"`dig` default, so the operator's `missingkey=error` render fails "
                            f"on the row",
                        )
                    )
    return out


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


# ------------------------------------------------------------- 3. DB sets
# An ops database, not an app's (#310): pg-ops.yaml declares the `ops` database
# so pg_stat_statements has a home that belongs to no app's lifecycle. It has no
# role-password Secret, no registry row and no managed role — all three
# invariants below are about APPS, and this row would otherwise demand that an
# app called "ops" exist. Excluded here, at the one place every check below
# derives its app-database set from. (It is not pg-postgres because cnpg's
# webhook reserves the database name `postgres`.)
SYSTEM_DB_STEMS = {"ops"}
INFRA_DB_APPS = {"grafana"}  # pg- consumers that are infra, not App Registry apps
# Documented naming exceptions (CONTEXT.md Role-Password Mirror: role != ns is fine)
DB_STEM_OVERRIDES: dict[str, str] = {"hapi-hub": "hapi"}


def db_stem(app_name: str) -> str:
    return DB_STEM_OVERRIDES.get(app_name, app_name)


def pg_apps(snap: Snapshot) -> set[str]:
    """The app-database set: names of the pg-* files under the cnpg directory."""
    return {
        m.group(1)
        for p in snap.files_under(CNPG_DIR, ".yaml")
        for m in [re.match(r"pg-(.+)\.yaml$", p.name)]
        if m
    } - SYSTEM_DB_STEMS


def role_password_apps(snap: Snapshot) -> set[str]:
    return {
        m.group(1)
        for p in snap.files_under(CNPG_DIR, ".sops.yaml")
        for m in [re.match(r"role-password-(.+)\.sops\.yaml$", p.name)]
        if m
    }


def db_sets(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    pg = pg_apps(snap)
    rp = role_password_apps(snap)
    if pg != rp:
        out.append(
            _find(
                "db",
                f"pg-* set != role-password-* set: only-pg={sorted(pg - rp)} "
                f"only-rp={sorted(rp - pg)}",
            )
        )

    expected = {db_stem(n) for n in rows(snap) if "infra-database-cluster" in deps_of(snap, n)}
    if pg != (expected | INFRA_DB_APPS):
        out.append(
            _find(
                "db",
                f"pg-* set != registry DB apps: only-pg={sorted(pg - expected - INFRA_DB_APPS)} "
                f"only-dep={sorted(expected - pg)}",
            )
        )
    for name in sorted(pg - INFRA_DB_APPS - set(DB_STEM_OVERRIDES.values())):
        d = deps_of(snap, name)
        if "infra-database-cluster" not in d:
            out.append(
                _find(
                    "db",
                    f"pg-{name}.yaml exists but registry row lacks dep infra-database-cluster",
                )
            )
        if "reflector" not in d:
            out.append(_find("db", f"pg-{name}.yaml exists but registry row lacks dep reflector"))

    # The Cluster's managed roles are the third leg of the same fact, and the ONLY
    # one no other check can see. A Database CR names an `owner` role that cnpg will
    # NOT create — the role must pre-exist from `spec.managed.roles` in the Cluster,
    # or the CR fails in-cluster with `role "<app>" does not exist`. That is not
    # hypothetical: it broke multica's first deploy (commit 2f86a0d). Nothing
    # asserted it, so a missing role passed render + kubeconform + this lint and
    # surfaced only in the cluster.
    #
    # Compared on the DB side (role name <-> pg-<stem>.yaml) rather than against app
    # namespaces, deliberately: role name and namespace are allowed to differ
    # (CONTEXT.md Role-Password Mirror documents the override pattern — hapi-hub's
    # namespace holds role `hapi`), so the invariant must not assume they match.
    cluster_file = f"{CNPG_DIR}/cluster.yaml"
    cluster_doc = snap.first_doc(snap.abs(cluster_file))
    # The Cluster document's own shape is this check's — no other check reads cluster.yaml —
    # so each level of the chain is read once: an ABSENT one keeps the old answer (a Cluster
    # declaring no managed role), and one written in another shape is named here with the
    # three assertions below declined rather than answered from an empty list. "No managed
    # role" is a claim about a file that was read, and `spec: 7` is not that file.
    spec = _read_level(
        out,
        "db",
        cluster_file,
        "spec",
        cluster_doc.get("spec"),
        dict,
        "the managed roles below it — the third leg of the Role-Password Mirror — cannot be "
        "read, so no role is weighed here",
    )
    if spec is None:
        return out
    managed = _read_level(
        out,
        "db",
        cluster_file,
        "spec.managed",
        spec.get("managed"),
        dict,
        "the roles cnpg creates at cluster start cannot be read, so no role is weighed here",
    )
    if managed is None:
        return out
    role_list = _read_level(
        out,
        "db",
        cluster_file,
        "spec.managed.roles",
        managed.get("roles"),
        list,
        "the managed role names cannot be read, so neither the pg-* comparison nor the "
        "duplicate-name and password-Secret assertions below are weighed here",
    )
    if role_list is None:
        return out
    # A malformed role entry must fail the lint, not traceback: this file's contract is
    # exit 2 for unreadable input and exit 1 with a named violation for a broken
    # invariant, never a KeyError. Both shapes below were reachable — a role with no
    # `name` raised KeyError, and `passwordSecret: <string>` (the scalar form, which
    # YAML accepts) raised AttributeError on `.get`.
    malformed = [
        r
        for r in role_list
        if not isinstance(r, dict)
        or not isinstance(r.get("name"), str)
        or not isinstance(r.get("passwordSecret"), dict)
        or not isinstance(r["passwordSecret"].get("name"), str)
    ]
    if malformed:
        out.append(
            _find(
                "db",
                "Cluster spec.managed.roles entry malformed (each needs name + "
                f"passwordSecret.name as strings): "
                f"{[r.get('name') if isinstance(r, dict) else r for r in malformed]}",
            )
        )
        return out

    # Only reached when every entry has the shape the checks below walk, so a
    # malformed file reports ONE violation instead of cascading into a misleading
    # 'only-pg=<all of them>' on top of it.
    if len(role_list) != len({r["name"] for r in role_list}):
        dupes = sorted(
            n for n in {r["name"] for r in role_list} if [r["name"] for r in role_list].count(n) > 1
        )
        out.append(_find("db", f"Cluster spec.managed.roles has duplicate role name(s): {dupes}"))
    role_specs = {r["name"]: r["passwordSecret"]["name"] for r in role_list}
    managed_roles = set(role_specs)
    if managed_roles != pg:
        out.append(
            _find(
                "db",
                "Cluster spec.managed.roles != pg-* set: "
                f"only-role={sorted(managed_roles - pg)} only-pg={sorted(pg - managed_roles)}",
            )
        )
    # Each role must point at its OWN password Secret, and that Secret must be one
    # the cluster actually ships. A typo here is invisible at render time and
    # surfaces as a failed role sync.
    for role in sorted(managed_roles):
        declared = role_specs[role]
        if declared != f"{role}-role-password":
            out.append(
                _find(
                    "db",
                    f"Cluster role {role!r} declares passwordSecret {declared!r}, "
                    f"expected {role + '-role-password'!r}",
                )
            )
        elif role not in rp:
            out.append(
                _find(
                    "db",
                    f"Cluster role {role!r} declares Secret {declared!r} but no "
                    f"role-password-{role}.sops.yaml exists to create it",
                )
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
    for name in snap.apps:
        route = snap.abs(f"apps/{name}/httproute.yaml")
        # A route DOCUMENT's shape is check 12's (it names a `spec`, a `rules` list and a rule
        # entry that is not a mapping); this rule reads one key of it, so it declines quietly
        # on a `spec` it cannot read rather than naming the same shape a second time.
        route_spec = snap.first_doc(route).get("spec") if route in snap.docs else None
        if isinstance(route_spec, dict) and route_spec.get("parentRefs"):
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
            spec = _read_level(
                out,
                "chart",
                f"apps/{name}/{base}",
                "spec",
                hr.get("spec"),
                dict,
                "the chart source and the scheduling fields this check asserts cannot be read "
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
            # `values` is THIS check's shape, because it is the one read here for EVERY
            # HelmRelease: check 12 derives the route's backend service name from the same key,
            # but only inside its per-app route loop, so an app with no `httproute.yaml` never
            # reaches its read and a wrong-shaped `values` there was nobody's finding. One
            # owner, and 12 declines. `defaultPodOptions` itself is this check's too
            # (`[scheduling]`).
            values = _read_level(
                out,
                "scheduling",
                f"apps/{name}/{base}",
                "spec.values",
                spec.get("values"),
                dict,
                "the scheduling fields this check asserts cannot be read, so whether one of "
                "them is hand-rolled is not weighed here",
            )
            if values is None:
                continue
            dpo = _read_level(
                out,
                "scheduling",
                f"apps/{name}/{base}",
                "spec.values.defaultPodOptions",
                values.get("defaultPodOptions"),
                dict,
                "the scheduling fields this check asserts cannot be read, so whether one of "
                "them is hand-rolled is not weighed here",
            )
            for key in ("nodeSelector", "affinity", "tolerations"):
                if isinstance(dpo, dict) and key in dpo:
                    out.append(
                        _find(
                            "scheduling",
                            f"apps/{name}/{base}: hand-rolled defaultPodOptions.{key} — the "
                            f"workload-profile component owns scheduling",
                        )
                    )

    # The template patch is now the ONLY source of the edge identity, and it is applied
    # cluster-side — so unlike the component it replaced, it does NOT flow through the
    # offline kustomize render (kustomize build apps/<app> no longer injects parentRefs).
    # Assert its CONTENT here, or a typo in the template (wrong listener, wrong
    # namespace) would reach the cluster with nothing having checked it.
    #
    # THE STEPS ABOVE IT ARE NOT THIS CHECK'S SHAPE: `spec` is check 1b's (named once, over
    # the ResourceSet document) and the `steps` list is check 11's (`spec.steps is missing`,
    # and the prune annotations every rendered Kustomization must carry), so a `steps` or
    # `resources` in another shape is declined here — the chain to the PATCHES is this
    # check's, and that is the one shape the walk below names.
    reg_template = snap.first_doc(snap.abs(REGISTRY))
    reg_spec = reg_template.get("spec")
    steps = reg_spec.get("steps") if isinstance(reg_spec, dict) else None
    app_step = next(
        (
            st
            for st in (steps if isinstance(steps, list) else [])
            if isinstance(st, dict) and st.get("name") == "app"
        ),
        None,
    )
    resources = app_step.get("resources") if isinstance(app_step, dict) else None
    # Whether the chain to the patches was readable at all. The "no HTTPRoute patch" sentence
    # below is a claim that the template STATES no such patch, which is only sayable about a
    # template this check could follow: over an unreadable `spec`, `steps` or `resources` it
    # would accuse the file of omitting what nobody could read — the silence the shape rule
    # forbids, wearing a finding's clothes.
    chain_readable = app_step is not None and isinstance(resources, list)
    edge_patches: list[dict] = []
    for res in resources if isinstance(resources, list) else []:
        if not (isinstance(res, dict) and res.get("kind") == "Kustomization"):
            continue  # not a rendered Kustomization: this walk is about the app step's own
        kspec = _read_level(
            out,
            "edge",
            REGISTRY,
            "the app step's resources[].spec",
            res.get("spec"),
            dict,
            "the `patches` list lives under it, so whether one of them owns the edge identity "
            "is not weighed here",
        )
        if kspec is None:
            chain_readable = False
            continue
        patches = _read_level(
            out,
            "edge",
            REGISTRY,
            "the app step's patches",
            kspec.get("patches"),
            list,
            "the patches this template applies cannot be read, so whether one of them owns the "
            "edge identity is not weighed here",
        )
        if patches is None:
            chain_readable = False
            continue
        for pi, pt in enumerate(patches):
            if not isinstance(pt, dict):
                # A list of patch OBJECTS: an entry that is not one patches nothing, so it is
                # named by index — the way `_header_names` names a bad header.
                out.append(
                    _find(
                        "edge",
                        _unreadable_shape(
                            REGISTRY,
                            f"the app step's patches[{pi}]",
                            pt,
                            "a mapping",
                            "a patch entry that is not one applies nothing, so the HTTPRoute "
                            "patch this check asserts may be missing",
                        ),
                    )
                )
                chain_readable = False
                continue
            target = pt.get("target")
            if target is not None and not isinstance(target, dict):
                out.append(
                    _find(
                        "edge",
                        _unreadable_shape(
                            REGISTRY,
                            "the app step's patches[].target",
                            target,
                            "a mapping",
                            "a patch target that is not one names no kind, so whether this is "
                            "the HTTPRoute patch that owns the edge identity is not weighed here",
                        ),
                    )
                )
                chain_readable = False
                continue
            if isinstance(target, dict) and target.get("kind") == "HTTPRoute":
                edge_patches.append(pt)
    if not edge_patches and chain_readable:
        out.append(
            _find(
                "edge",
                "clusters/home/app-registry.yaml: the app step's Kustomization has no "
                "HTTPRoute patch — the edge identity is applied from there now (no app "
                "carries an edge-parentref component), so without it every route reaches "
                "the cluster with NO parentRefs and never attaches",
            )
        )
    for pt in edge_patches:
        body = pt.get("patch")
        if not isinstance(body, str):
            out.append(
                _find("edge", "clusters/home/app-registry.yaml: the HTTPRoute patch body is not a string")
            )
            continue
        try:
            doc = yaml.safe_load(body)
        except Exception as err:
            out.append(
                _find(
                    "edge",
                    f"clusters/home/app-registry.yaml: the HTTPRoute patch body does not parse: {err}",
                )
            )
            continue
        # A patch BODY is a document decoded from a string, so its top level is a shape too:
        # `spec: 7` inside it reached `.get` on an int, and a body that decodes to a number or
        # a list reached it one level up.
        if not isinstance(doc, dict):
            out.append(
                _find(
                    "edge",
                    _unreadable_shape(
                        REGISTRY,
                        "the HTTPRoute patch body",
                        doc,
                        "a mapping",
                        "the parentRefs it states are the single source of the edge identity, so "
                        "they are not weighed here",
                    ),
                )
            )
            continue
        pr = _read_level(
            out,
            "edge",
            REGISTRY,
            "the HTTPRoute patch body's spec",
            doc.get("spec"),
            dict,
            "the parentRefs it states are the single source of the edge identity, so they are "
            "not weighed here",
        )
        if pr is None:
            continue
        pr = pr.get("parentRefs")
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
    return out


# ---------------------------------------------- the Gate Class, five checks
# ADR-0020. Two gates: Cloudflare Access (Edge Gate, owned by Terraform) and
# Authelia's entrypoint forward-auth. Which of them applies is per app, and that is
# the `edge:` field on the row — CONTEXT.md "Gate Class", whose three verdicts per class
# are stated once in `scripts/gateclass.py` (the Gate Class Table, #412). BOTH
# ResourceSets' rows can carry the field (check 1b's schema says so), and since #412 every
# check here reads BOTH: an infra row's hostname is compared with the policy table and
# with `locals.tf` exactly as an App Registry row's is. `route_class` is the one exception
# — it asks the App Registry's rows, because "every app with a route declares a class" is a
# fact about its own row set (check 18 files a route-bearing PIVOT row's absence).
#
# The Authelia half of the field is checked HERE: Terraform derives the Access
# applications from the same rows, so the rows stay the one input, and these checks
# are what keep the hand-written bypass list honest against them. The Cloudflare half
# is check 18 (`cloudflare_sets`), which reads `terraform/cloudflare/` and compares
# the two sets it derives with the same rows and routes — two surfaces of one field,
# not two opinions about it.
#
# ONE FIELD, FIVE CHECKS (#411). This was one 195-line function carrying 16 findings
# under a single label, so a red report could not say which of five unrelated subjects
# had broken, and a reader asking "where is the edge's fail-closed assertion?" landed
# in a function named for classes. Each subject is now its own check, labelled with
# the subject: the route's class `[route]`, the OIDC digests `[oidc]`, the bypass diff
# `[edge]`, the SecurityPolicy `[gate]`, the retired per-route filter `[retired]`.
# ORDER lists them in the order the one function printed them, which is the order a
# reader met the findings and has nothing to do with the numbering, so a red report
# changes in its labels alone. `gate_bypass` keeps 4b's number — the bypass diff is
# what the ~30 prose sites mean by "check 4b" — and the other four declare `None`:
# they exist to make the number less load-bearing, not to add four more citations.


# --------------------------- route_class: a route says which gate it passes
# The field's entry point, and the reason the group exists: a route-bearing app whose
# row declares no `edge:` passes through NEITHER gate, which is the state ADR-0020
# removed (it used to be 5 hand-mounted routes of 28 that opted IN).
def route_class(snap: Snapshot) -> list[Finding]:
    """Every route-bearing app says which gates it passes through."""
    out: list[Finding] = []
    reg = rows(snap)
    hosts = route_hosts(snap)
    for name in sorted(snap.apps):
        if hosts.get(name) and "edge" not in reg.get(name, {}):
            out.append(
                _find(
                    "route",
                    f"apps/{name} has an HTTPRoute but its registry row declares no `edge:` "
                    f"Gate Class ({' | '.join(gateclass.NAMES)})",
                )
            )
    return out


# ------------------------------- authelia_oidc: a client_secret is a DIGEST
def _authelia_model(snap: Snapshot) -> autheliamodel.AutheliaModel:
    """`apps/authelia/configmap.yaml`'s `configuration.yml`, read into the model.

    ALL THREE AUTHELIA CHECKS READ THIS ONE MODEL (#411 + follow-up): the digest walk
    (`authelia_oidc`), the bypass diff (`gate_bypass`), and the Ext Auth source check
    (`ext_auth_source`). One helper, so the path to the text — ConfigMap → `data` →
    `configuration.yml` → `autheliamodel.read` — is written once and no check parses
    `configuration.yml` inline or disagrees on YAML errors.

    NOT A CACHE. A cache would be state passed between checks, and a check that runs
    alone (every case in the suite does) would then read a file it did not read; one
    `yaml.safe_load` of one small file per caller is the cheaper honesty.

    A `data:` that is not a mapping is read as no text at all, which the model answers as
    `CONFIG_MISSING`: a shape a file can contain must never be a traceback (the same rule
    the model itself keeps, one level down).
    """
    data = snap.first_doc(snap.abs(AUTHELIA)).get("data")
    config_text = data.get("configuration.yml", "") if isinstance(data, dict) else ""
    return autheliamodel.read(config_text)


# The digest walk was interleaved with the bypass diff (it read the same parsed
# ConfigMap between reading `access_control` and comparing it), so the one subject
# whose failure is a crashloop at config load had no name of its own. A digest is a
# property of ONE client, judged before anything is compared against the rows, and since
# #412 the clients arrive from `scripts/autheliamodel.py` (`oidc_clients`) rather than a
# `yaml.safe_load` here.
def authelia_oidc(snap: Snapshot) -> list[Finding]:
    """Every OIDC client_secret must decode under go-crypt's crypt(3) alphabet."""
    out: list[Finding] = []
    model = _authelia_model(snap)
    # An OIDC block the model cannot read is THIS subject's finding — a provider block a
    # scalar (or a sequence) replaced where a mapping belongs, at whichever of the three
    # levels the walk reaches. One cause, one finding, and it is the digest walk's: the
    # policy table's unreadability is `gate_bypass`'s subject, and neither one may answer
    # for the other.
    out.extend(
        _find("oidc", _authelia_shape(p))
        for p in model.problems
        if p.reason is autheliamodel.Reason.OIDC_SHAPE_UNMODELLED
    )
    # A config the model could not read at all (empty, unparseable, no `access_control`) is
    # `gate_bypass`'s finding: it owns the policy table's read, and one cause is one
    # finding. Here the walk simply has no client to weigh — a `clients:` list that is
    # absent is a legitimate config, not an unreadable one.
    #
    # Every OIDC client_secret digest must decode under go-crypt's ALPHABET — crypt(3)
    # style (A-Za-z0-9 plus . and /), NOT standard base64 (+ and /). A hand-minted
    # digest with '+' crashed the new authelia replica at config load ("salt value
    # that can't be decoded: illegal base64 data at input byte 6") while the old
    # replica kept serving a config without the client — surfacing as invalid_client
    # at the app, 15 minutes late (2026-11-13, homarr first login). Generate with the
    # recipe in the header comment, never by hand.
    alphabet = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789./")
    for client in model.oidc_clients:
        secret = client.client_secret
        parts = secret.split("$")
        cid = client.client_id
        if not secret.startswith("$pbkdf2-"):
            out.append(_find("oidc", f"authelia oidc client {cid}: client_secret is not a $pbkdf2-$ digest"))
            continue
        if (
            len(parts) != 5
            or parts[1] != "pbkdf2-sha512"
            or not parts[2].isdigit()
            or not parts[3]
            or not parts[4]
        ):
            out.append(
                _find(
                    "oidc",
                    f"authelia oidc client {cid}: digest {secret[:40]}… is not "
                    f"$pbkdf2-sha512$<iter>$<salt>$<key>",
                )
            )
            continue
        for label, part, nbytes in (("salt", parts[3], 16), ("key", parts[4], 64)):
            chars = len(part) * 6 // 8  # raw (unpadded) base64: 4 chars per 3 bytes
            if set(part) - alphabet:
                out.append(
                    _find(
                        "oidc",
                        f"authelia oidc client {cid}: digest {label} has characters outside the "
                        f"crypt(3) base64 alphabet (A-Za-z0-9./ — go-crypt, NOT standard +/); "
                        f"authelia will crashloop on this config. Regenerate with the header recipe",
                    )
                )
            elif chars != nbytes:
                out.append(
                    _find(
                        "oidc",
                        f"authelia oidc client {cid}: digest {label} is {len(part)} chars "
                        f"({chars}B decoded), expected the {nbytes}B encoding — regenerate",
                    )
                )
    return out


# ---------------------------- 4b, gate_bypass: the policy table against the table
# THE NUMBER AND THE LABEL STAY HERE (#411). ~30 prose sites cite "check 4b" and the
# bypass diff is what they mean: the bypass rule in `apps/authelia/configmap.yaml` against
# the rows, in BOTH directions. A `gated` app listed as a bypass is ungated (the rule that
# broke when the hand-written list drifted), and an sso/native/machine host with no rule is
# a client that cannot answer a browser gate being asked to.
#
# WHAT #412 CHANGED: NEITHER SIDE IS A SET HERE ANY MORE. The file is read by
# `scripts/autheliamodel.py`, so the answer for a hostname is ORDER-AWARE (Authelia's
# `access_control` is first-match-wins, so a bypass rule below a matching rule never runs —
# the old check counted it anyway) and three-valued (a rule carrying a `domain_regex`, a
# `subject` or a wildcard domain cannot be placed, and "cannot judge" is not "no bypass").
# The rows are read from BOTH ResourceSets, and the expectation comes from
# `scripts/gateclass.py`'s ext-auth column — which is what retires the `NON_APP_BYPASS`
# set: `authelia`, `grafana`, `punch` and `flux-webhook` each own a route and a row, so
# their hostnames arrive from their own rows like every other name's does.
#
# WHAT #414 ADDED: the three shapes the model used to step over or garble. A `networks:`
# value it cannot read is UNREADABLE SCOPE with its own reason, so the hosts that rule names
# arrive as "cannot judge" rather than as a global exemption (the model's decision, stated
# there); a `rules:` entry that is not a mapping is ONE finding of its own here, not a
# per-host abstention — a junk rule names no hostname and carries no `policy`, so it can
# exempt nothing; and a rule that is wrong twice is TWO findings, one per cause, because a
# single sentence quoting both fields described neither.
def gate_bypass(snap: Snapshot) -> list[Finding]:
    """The policy table against the table's ext-auth column, for every route hostname."""
    out: list[Finding] = []
    model = _authelia_model(snap)
    unreadable = tuple(p for p in model.problems if p.reason in autheliamodel.WHOLE_MODEL)
    if unreadable:
        # No readable policy table: nothing below can be placed, and one cause is one
        # finding — the rule check 18 follows for an unreadable `locals` block. The model's
        # other reasons are NOT this subject's: an OIDC block it cannot read is
        # `authelia_oidc`'s finding, and returning here on it would report the policy table
        # as unreadable when it read fine.
        return [_find("edge", _authelia_message(p)) for p in unreadable]

    # A `rules:` entry the model could not read is THIS check's finding, once per entry
    # (#414) — not a `cannot judge` per hostname: it names no hostname to abstain about and
    # it carries no `policy`, so it can exempt nothing. Published because "nobody can read
    # this entry" is the fact the model's `problems` exists to make visible, and because a
    # silent step-over of a rule list is how a broken file reads as a short one.
    out.extend(
        _find("edge", _authelia_rule_shape(p))
        for p in model.problems
        if p.reason is autheliamodel.Reason.RULE_SHAPE_UNMODELLED
    )

    registered = all_rows(snap)
    pivot = {r["name"] for r in pivot_rows(snap)}
    app_rows = rows(snap)
    owner_of = {host: owner for owner, hosts in route_hosts(snap).items() for host in hosts}
    # THE FILE'S OWN NAMES ARE THE SECOND HALF OF THE CANDIDATE SET, and they exist only
    # when the model could enumerate them: `bypass_domains` is None when a bypass rule
    # names a domain that is not a literal hostname (a wildcard exempts names nobody
    # listed). Collapsing that `None` to `()` is how "unknowable" became "no bypass
    # rules" — so the direction that needs the set is declined below, once, in
    # `_authelia_unenumerable`, instead of being guessed.
    enumerable = model.bypass_domains is not None
    if not enumerable:
        out.append(_find("edge", _authelia_unenumerable()))
    # EVERY hostname either side names: the ones a route serves (whose owner's row states
    # the class) and the ones the FILE writes by hand. The second half is what catches a
    # `gated` app listed as a bypass, and it includes names no route serves at all — which
    # check 4c reports, in its own words, as a rule guarding nothing.
    candidates = set(owner_of)
    if enumerable and model.bypass_domains is not None:
        candidates |= model.bypass_domains
    for host in sorted(candidates):
        owner = owner_of.get(host)
        row = registered.get(owner) if owner else None
        # Safe without a guard: `registered` is `all_rows()`, which is built out of `rows()`
        # and `pivot_rows()` — both yield mappings only (a row that is not one is check 1b's
        # finding), and `row` is that mapping or `None`.
        declared = (row or {}).get("edge")
        klass = gateclass.row(declared)
        verdict = model.bypass(host)
        if verdict.placement is autheliamodel.Bypass.UNKNOWABLE:
            out.extend(_find("edge", message) for message in _authelia_cannot_judge(host, verdict))
            continue
        if klass is not None and klass.ext_auth is gateclass.ExtAuth.BYPASS:
            if verdict.placement is autheliamodel.Bypass.ABSENT and enumerable:
                out.append(_find("edge", _authelia_missing(host, klass.name, verdict, model)))
            continue
        if verdict.placement is autheliamodel.Bypass.BYPASS:
            if declared is None and owner in pivot and owner not in app_rows:
                # A PIVOT row with no class whose hostname the file bypasses: the absence is
                # check 18's finding, not this check's ("Terraform reads both registries' rows
                # into `gate_class` with an empty default"), and `route_class` asks the question
                # of App Registry rows only — so the bypass rule here is the name's only
                # gate, not a second opinion about its class. One cause, one finding.
                continue
            out.append(_find("edge", _authelia_stray(host, owner, row)))
    return out


def _authelia_message(p: autheliamodel.Problem) -> str:
    """The sentence for one whole-model `autheliamodel.Problem`. Wording is OURS.

    Three reasons, three sentences, one function — so a reader of a finding can find the
    sentence that produced it without opening the model, and the two can change for
    different reasons. `met` is the model's token (raw, unquoted); how it is quoted here is
    a decision about the sentence, which is why it is made here.
    """
    at = AUTHELIA
    quotes = ", ".join(repr(token) for token in p.met)
    if p.reason is autheliamodel.Reason.CONFIG_MISSING:
        return (
            f"{at}: `configuration.yml` is empty or absent — the cluster's ONE policy table "
            f"(CONTEXT.md \"Ext Auth\") states nothing, so no name's ext-auth placement is "
            f"knowable, and the Gate Class table's first column cannot be compared with "
            f"anything"
        )
    if p.reason is autheliamodel.Reason.UNPARSEABLE:
        return (
            f"{at}: `configuration.yml` does not parse ({quotes}) — refusing to compare a "
            f"half-read policy table with the rows: an unreadable table and a table with no "
            f"bypass rule are the same answer to a check that only asks membership, and only "
            f"one of them is true"
        )
    # NO_ACCESS_CONTROL
    return (
        f"{at}: `configuration.yml` carries no readable `access_control` ({quotes or 'absent'}) "
        f"— every request that reaches the edge then falls to Authelia's own default, and "
        f"whether a name is bypassed is unknowable offline"
    )


def _authelia_rule_shape(p: autheliamodel.Problem) -> str:
    """A `rules:` entry the model cannot read — one finding, and it moves no placement.

    Its own sentence rather than a per-host abstention, and the sentence says WHY: a rule
    that is not a mapping names no `domain`, so it can match no hostname, and it carries no
    `policy`, so it can exempt none — `policy: bypass` is the only thing that exempts, and a
    number has no keys at all. Which is also why the reason is not in `WHOLE_MODEL`.
    """
    where = p.met[0] if p.met else "an entry"
    return (
        f"{AUTHELIA}: `configuration.yml`'s `access_control.rules` {where} is not a mapping — "
        f"the entry names no `domain` and carries no `policy`, so it can match no hostname "
        f"and exempts nothing (only `policy: bypass` exempts); it also moves no other "
        f"name's placement, which is why this is one finding and not a `cannot judge` for "
        f"every hostname in the table"
    )


def _authelia_reason(verdict: autheliamodel.Verdict, cause: autheliamodel.Cause) -> str:
    """Why ONE hostname could not be placed — one sentence, for ONE cause.

    Switched on the REASON, never on the tokens it carries (#414). `met` is what the file
    wrote, so a rule carrying a predicate AND an unreadable `networks:` made a wording that
    sniffed the token tuple quote `'domain_regex', 7` as the scope: a predicate named as a
    scope, and the scope itself unread. Each cause is its own sentence now, which is why
    this takes the cause and not the verdict's tokens.
    """
    where = f"rule #{verdict.rule}" if verdict.rule is not None else "access_control"
    quoted = ", ".join(repr(token) for token in cause.met)
    if cause.reason is autheliamodel.Reason.NETWORKS_UNREADABLE:
        # The scope, not a predicate: the rule was written to answer for a slice of clients
        # and the slice is what nobody can read (#414, the decision in the model's
        # docstring). Its own sentence because the one below lists the predicates Ext Auth
        # evaluates, and `networks:` is not one of them — it is the field the model DOES
        # read, met in a shape it refuses.
        return (
            f"{where} scopes its policy with `networks:` {quoted}, which is not the string or "
            f"list of CIDRs this check reads — the rule answers for a slice of clients nobody "
            f"can name, and reading that as no scope at all would exempt every client "
            f"instead of the ones the rule meant"
        )
    if cause.reason is autheliamodel.Reason.DOMAIN_NOT_LITERAL:
        return (
            f"{where} names {quoted}, which is not a literal hostname — the names it exempts "
            f"cannot be resolved, and a wildcard bypass rule exempts names nobody listed"
        )
    return (
        f"{where} carries {quoted} — a predicate Ext Auth evaluates per request "
        f"(domain_regex/subject/query/resources), which `scripts/autheliamodel.py` does not "
        f"model, so whether it exempts this name cannot be answered here"
    )


def _authelia_shape(p: autheliamodel.Problem) -> str:
    """One OIDC block the model cannot read — the digest subject's own sentence.

    The policy table and the client list are two subjects of one file, so an unreadable
    one is reported by the check that owns it and by no one else: this sentence never says
    the gate's placement is unknowable, which is what `_authelia_message` is for.
    """
    where = ".".join(p.met) or "identity_providers"
    return (
        f"{AUTHELIA}: `configuration.yml`'s `{where}` is not the mapping or list this model "
        f"reads — the OIDC clients cannot be enumerated, so no `client_secret` digest is "
        f"weighed here; Authelia reads the same shape at config load and crashloops on it"
    )


def _authelia_unenumerable() -> str:
    """The ONE finding for a bypass rule list nobody can enumerate offline.

    `autheliamodel` answers `bypass_domains=None` when a bypass rule names a domain that is
    not a literal hostname: a wildcard exempts names nobody listed, so the SET of bypassed
    names is unknowable while each hostname's own answer still is not. The direction that
    needs the set — "is this sso/native/machine name missing its rule?" — is what compared
    it as empty and accused the file of omitting a rule it wrote, so it is declined here
    once, out loud. The per-host answers are unaffected: a name the model cannot place is
    still its own `cannot judge` finding.
    """
    return (
        f"{AUTHELIA}: `configuration.yml`'s bypass rules name at least one domain that is not a "
        f"literal hostname, so the set of bypassed names cannot be enumerated offline — the "
        f"sso/native/machine direction (an app whose row asks for `bypass` and has no rule) is "
        f"declined for this run rather than decided from a list nobody read: a wildcard here "
        f"may be the very exemption such a name is looking for"
    )


def _authelia_cannot_judge(host: str, verdict: autheliamodel.Verdict) -> list[str]:
    """The finding(s) for a hostname the model refused — never a silence, never a pass.

    ONE PER CAUSE: a rule can carry a `domain_regex` AND a `networks:` nobody can read, and
    those are two facts about two fields — the check used to produce a single sentence that
    quoted them as one ("scopes its policy with `networks:` 'domain_regex', 7"). The rule's
    own shadowing fact is stated on each of them, because it qualifies the rule, not a field.
    """
    shadow = (
        f"; it sits below rule #{verdict.shadowed}, which may match the name first "
        f"(access_control is first-match-wins)"
        if verdict.shadowed is not None
        else ""
    )
    return [
        f"cannot judge {host}: {_authelia_reason(verdict, cause)}{shadow} — the Gate Class table's "
        f"ext-auth column says this name's placement is decided by {AUTHELIA}, and a "
        f"placement nobody can read is not a placement the rows may assume"
        for cause in verdict.causes
    ]


def _authelia_missing(
    host: str, klass: str, verdict: autheliamodel.Verdict, model: autheliamodel.AutheliaModel
) -> str:
    """The table says `bypass` and the file says otherwise: the client meets the gate."""
    shadow = (
        f" A bypass rule at #{verdict.shadowed} does name it, but rule #{verdict.rule} matches "
        f"first — access_control is first-match-wins, so that rule never runs."
        if verdict.shadowed is not None
        else ""
    )
    # A `networks:` rule's domains are as-written, so an entry that is not a hostname is
    # stepped over here rather than stringified (`d.lower()` on a number is a traceback).
    scoped = [
        r for r in model.scoped_rules if host in {d.lower() for d in r.domains if isinstance(d, str)}
    ]
    carve = (
        f" The only rule naming it is scoped to {list(scoped[0].networks)} — a `networks:` "
        f"carve-out answers for a slice of clients, not for the app."
        if scoped
        else ""
    )
    return (
        f"{host} is {klass} but authelia has no bypass rule for it — forward-auth will block "
        f"a client that cannot answer it (the Gate Class table's ext-auth column says "
        f"`bypass` for {klass}).{shadow}{carve}"
    )


def _authelia_stray(host: str, owner: str | None, row: dict | None) -> str:
    """The file bypasses a name the table does not — and this finding says ONLY that.

    THREE SHAPES, and the ROW is what tells them apart: a name no route serves, an app
    whose row is gone, and a row whose `edge:` is absent or off-vocabulary. The last two
    are about a row, and neither row's problem is this check's to diagnose — the missing
    registration is check 1's finding and the missing class is `route_class`'s (check 1b's
    when the value is a typo). An earlier wording asserted the row's cause here for the
    no-row case, blaming a row the commit does not contain; the stray bypass is the whole
    of what this finding read, so it is the whole of what it says.
    """
    if owner is None:
        return (
            f"authelia bypasses {host} but no row in either ResourceSet classifies it "
            f"sso/native/machine — a `gated` app listed here is ungated, and so is a name "
            f"nothing registers"
        )
    if row is None:
        return (
            f"authelia bypasses {host} but {owner} has no row in either ResourceSet — check 1 "
            f"names the app with no registration, and this rule is what exempts its name from "
            f"the gate in the meantime"
        )
    declared = row.get("edge")
    if declared is None:
        return (
            f"authelia bypasses {host} but its row ({owner}) declares no `edge:` Gate Class — "
            f"that absence is `route_class`'s finding, and the table cannot place a name it "
            f"does not classify, so this rule is what leaves it ungated"
        )
    return (
        f"authelia bypasses {host} but its row ({owner}) declares edge: {declared!r}, which is "
        f"not a Gate Class — check 1b names the typo, and the table says the name is gated, so "
        f"this rule would leave it ungated"
    )


# ----------------- retired_route_filters: the per-route filter's silent 500
# Its own check because its failure mode is its own: a route that reintroduces one
# reads like policy and is served 500 by Traefik, with nothing else in the report to
# say why. Nothing carries the filter today (no match in `apps/`, `infrastructure/`,
# `clusters/`), so the sweep has nothing to keep green except the decision.
def retired_route_filters(snap: Snapshot) -> list[Finding]:
    """A route still mounting `authelia-forward-auth` names a Middleware nobody serves.

    The route DOCUMENT's shape is check 12's; what this check reads and nothing else walks is
    the filters list inside a rule — so a `filters` that is not a list, or a filter entry or
    its `extensionRef` in another shape, is named here and the route-level shapes are
    declined (12 names them once).
    """
    out: list[Finding] = []
    legacy_filter: set[str] = set()
    for path in route_files(snap):
        rel = snap.rel(path)
        spec = snap.first_doc(path).get("spec")
        if not isinstance(spec, dict):
            continue  # check 12's `[route]` finding; there is no rules list to read here
        rules = spec.get("rules")
        for ri, rule in enumerate(rules if isinstance(rules, list) else []):
            if not isinstance(rule, dict):
                continue  # likewise check 12's, and a rule that is not one filters nothing
            filters = rule.get("filters")
            if filters is None:
                continue
            if not isinstance(filters, list):
                out.append(
                    _find(
                        "retired",
                        _unreadable_shape(
                            rel,
                            f"spec.rules[{ri}].filters",
                            filters,
                            "a list",
                            "the filters this route mounts cannot be read, so whether one of "
                            "them is the retired authelia-forward-auth is not weighed here",
                        ),
                    )
                )
                continue
            for fi, flt in enumerate(filters):
                if not isinstance(flt, dict):
                    out.append(
                        _find(
                            "retired",
                            _unreadable_shape(
                                rel,
                                f"spec.rules[{ri}].filters[{fi}]",
                                flt,
                                "a mapping",
                                "a filter that is not a mapping names no Middleware, so whether "
                                "it is the retired one is not weighed here",
                            ),
                        )
                    )
                    continue
                ext = flt.get("extensionRef")
                if ext is not None and not isinstance(ext, dict):
                    out.append(
                        _find(
                            "retired",
                            _unreadable_shape(
                                rel,
                                f"spec.rules[{ri}].filters[{fi}].extensionRef",
                                ext,
                                "a mapping",
                                "the Middleware this filter names cannot be read, so whether it "
                                "is the retired one is not weighed here",
                            ),
                        )
                    )
                    continue
                if isinstance(ext, dict) and ext.get("name") == "authelia-forward-auth":
                    legacy_filter.add(rel)

    # The per-route distribution is retired (2026-10-29): a leftover filter names a
    # Middleware that no longer exists in any namespace, which Traefik answers with 500.
    for rf in sorted(legacy_filter):
        out.append(_find("retired", f"{rf} still mounts the retired per-route authelia-forward-auth filter"))
    return out


# ---------------------------------- gate_policy: the gate IS one object now
# The ADR-0020 decision moved from a Traefik argument into a SecurityPolicy, so the
# assertions follow the object. It is its own check because it judges a FILE, not a
# row — the one subject of the five that reads no row.
#
# WHAT EACH LEVEL OWES (#414's rule, stated once in `_read_level`): the chain this file is
# read through — `metadata.namespace`, `spec` → `extAuth` → `http` → `backendRefs` and the
# two header lists — is the gate, so each level is named where it is read and the assertions
# below an unreadable one are declined.
def gate_policy(snap: Snapshot) -> list[Finding]:
    """The gate itself: Gateway-scoped, fail-closed, and the headers it needs."""
    # This replaced a string match: the Traefik gate WAS one `--entryPoints.websecure
    # .http.middlewares=…@kubernetescrd` argument, so the check had to scrape a Helm
    # values blob to prove the edge was gated. The object is now the assertion, and the
    # checks below are the ones whose failure is SILENT rather than red: an omitted
    # `cookie` logs everybody out with no error, an omitted `x-forwarded-for` hides
    # every client behind the connector's pod address, and a `failOpen` that is merely
    # absent is a default nobody reads.
    sp_file = f"{EDGE}/securitypolicy.yaml"
    if not snap.exists(sp_file):
        return [_find("gate", f"{sp_file} is missing — nothing gates the edge")]
    out: list[Finding] = []
    sp = snap.first_doc(snap.abs(sp_file))
    out.extend(_gate_policy_identity(sp_file, sp))
    spec = sp.get("spec")
    if spec is not None and not isinstance(spec, dict):
        out.append(
            _find(
                "gate",
                _unreadable_shape(
                    sp_file,
                    "spec",
                    spec,
                    "a mapping",
                    "the targetRefs, the extAuth block and the header lists that decide the gate "
                    "cannot be read here, so not one of them is weighed",
                ),
            )
        )
        return out
    spec = spec or {}
    out.extend(_gate_policy_targets(sp_file, spec))
    out.extend(_gate_policy_ext_auth(sp_file, spec))
    return out


def _gate_policy_identity(sp_file: str, sp: dict) -> list[Finding]:
    """`kind` and `metadata.namespace` — what makes this file the gate 4b asserts.

    `metadata: 7` was an `AttributeError` out of the pre-push gate, so the mapping is read
    once (`_read_level`'s rule) and the identity sentence — which carries the namespace that
    shape made unreadable — is declined rather than guessed.
    """
    metadata = sp.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        return [
            _find(
                "gate",
                _unreadable_shape(
                    sp_file,
                    "metadata",
                    metadata,
                    "a mapping",
                    "the namespace this policy lives in cannot be read, so whether it is the "
                    "SecurityPolicy in `networking` that gates the edge is not weighed here",
                ),
            )
        ]
    # The guard above already answered the shape: `metadata` here is None or a mapping.
    namespace = metadata.get("namespace") if isinstance(metadata, dict) else None
    if sp.get("kind") != "SecurityPolicy" or namespace != "networking":
        return [_find("gate", f"{sp_file} must declare a SecurityPolicy in `networking`")]
    return []


def _gate_policy_targets(sp_file: str, spec: dict) -> list[Finding]:
    """`targetRefs` — the Gateway the gate attaches to; a route-scoped gate is a regression.

    `targetRefs: 7` iterated a number and `[7]` called `.get` on one: `(t or {}).get("kind")`
    survived only while every entry was a mapping or falsy. A non-mapping entry names no
    Gateway, and that is a different fact from "the list names no edge Gateway" — so the
    entry is named by index and the second sentence is declined, one cause per finding.
    """
    targets = spec.get("targetRefs")
    if targets is not None and not isinstance(targets, list):
        return [
            _find(
                "gate",
                _unreadable_shape(
                    sp_file,
                    "targetRefs",
                    targets,
                    "a list",
                    "which Gateway this policy attaches to cannot be read, so whether the edge "
                    "is the object it gates is not weighed here",
                ),
            )
        ]
    unreadable = [
        _find(
            "gate",
            _unreadable_shape(
                sp_file,
                f"targetRefs[{i}]",
                target,
                "a mapping",
                "a targetRef that is not a mapping names no Gateway, so whether this policy "
                "attaches to the edge is not weighed here",
            ),
        )
        for i, target in enumerate(targets or [])
        if not isinstance(target, dict)
    ]
    if unreadable:
        return unreadable
    if not any(t.get("kind") == "Gateway" and t.get("name") == "edge" for t in (targets or [])):
        return [
            _find(
                "gate",
                f"{sp_file}: targetRefs must name Gateway `edge` — a route-scoped gate "
                f"makes every app opt IN again, which is the regression ADR-0020 removed "
                f"(5 hand-mounted routes of 28)",
            )
        ]
    return []


def _gate_policy_ext_auth(sp_file: str, spec: dict) -> list[Finding]:
    """The `extAuth` block: fail-closed, the ext-authz endpoint, its backend and its headers.

    Three mappings and three lists deep, each a shape a YAML file can put anything in:
    `extAuth: 7` raised on the first `.get`, `http: 7` and `backendRefs: 7` on the next ones,
    and a header list written as a STRING iterated into one header per letter. Each level is
    guarded where it is read, and the assertions below an unreadable level are declined.
    """
    ext = spec.get("extAuth")
    if ext is not None and not isinstance(ext, dict):
        return [
            _find(
                "gate",
                _unreadable_shape(
                    sp_file,
                    "extAuth",
                    ext,
                    "a mapping",
                    "whether the gate fails closed, the endpoint it calls and the headers it "
                    "forwards cannot be read here, so none of them is weighed",
                ),
            )
        ]
    ext = ext or {}
    out: list[Finding] = []
    if ext.get("failOpen") is not False:
        out.append(
            _find(
                "gate",
                f"{sp_file}: extAuth.failOpen must be present and false — `false` is Envoy "
                f"Gateway's default AND the switch that keeps a broken Authelia from "
                f"becoming an OPEN edge; an absent key is a decision nobody can read",
            )
        )
    http = ext.get("http")
    if http is not None and not isinstance(http, dict):
        out.append(
            _find(
                "gate",
                _unreadable_shape(
                    sp_file,
                    "extAuth.http",
                    http,
                    "a mapping",
                    "the ext-authz path, the Service it reaches and the headers it forwards "
                    "cannot be read here, so none of them is weighed",
                ),
            )
        )
        return out
    http = http or {}
    if http.get("path") != "/api/authz/ext-authz/":
        out.append(
            _find(
                "gate",
                f"{sp_file}: extAuth.http.path is {http.get('path')!r} — the ext_authz "
                f"endpoint is /api/authz/ext-authz/ (the forward-auth endpoint answers a "
                f"different request shape)",
            )
        )
    backends = http.get("backendRefs")
    if backends is not None and not isinstance(backends, list):
        out.append(
            _find(
                "gate",
                _unreadable_shape(
                    sp_file,
                    "extAuth.http.backendRefs",
                    backends,
                    "a list",
                    "the Service the gate calls for every decision cannot be read, so whether "
                    "it reaches authelia:9091 is not weighed here",
                ),
            )
        )
    else:
        unreadable = [
            _find(
                "gate",
                _unreadable_shape(
                    sp_file,
                    f"extAuth.http.backendRefs[{i}]",
                    backend,
                    "a mapping",
                    "a backendRef that is not a mapping names no Service, so whether the gate "
                    "reaches authelia:9091 is not weighed here",
                ),
            )
            for i, backend in enumerate(backends or [])
            if not isinstance(backend, dict)
        ]
        if unreadable:
            out.extend(unreadable)
        elif not any(b.get("name") == "authelia" and str(b.get("port")) == "9091" for b in (backends or [])):
            out.append(_find("gate", f"{sp_file}: extAuth.http.backendRefs must reach authelia:9091"))
    to_auth = _header_names(sp_file, "extAuth.headersToExtAuth", ext.get("headersToExtAuth"), out)
    if to_auth is not None:
        for need in ("cookie", "authorization", "x-forwarded-for", "x-forwarded-proto"):
            if need not in to_auth:
                out.append(
                    _find(
                        "gate",
                        f"{sp_file}: extAuth.headersToExtAuth is missing {need!r}. Envoy Gateway's "
                        f"HTTP ext-authz forwards ONLY Host/Method/Path/Content-Length/Authorization "
                        f"unless this list says otherwise: no `cookie` = no session ever, no "
                        f"`x-forwarded-for` = Authelia sees the connector pod instead of the client. "
                        f"Neither errors.",
                    )
                )
    to_backend = _header_names(sp_file, "extAuth.http.headersToBackend", http.get("headersToBackend"), out)
    if to_backend is not None:
        for need in ("remote-user", "remote-groups", "remote-email", "remote-name"):
            if need not in to_backend:
                out.append(_find("gate", f"{sp_file}: extAuth.http.headersToBackend is missing {need!r}"))
    return out


def _header_names(sp_file: str, field: str, value: object, out: list[Finding]) -> set[str] | None:
    """The lowered header names in one Ext Auth list, or `None` when nobody can read them.

    `out` collects the shape findings, and the `None` return is what DECLINES the completeness
    assertion over a list this check cannot read. DECIDED: an entry that is not a string is a
    FINDING, not silently stringified — `str(7)` used to enter the required set, inventing a
    header called `7` that no request can carry while the headers the list really lacked went
    unreported. A list that is ITSELF another shape is named once for the same reason: `7`
    raised on the iteration and a STRING yields one header per letter.
    """
    if value is not None and not isinstance(value, list):
        out.append(
            _find(
                "gate",
                _unreadable_shape(
                    sp_file,
                    field,
                    value,
                    "a list of header names",
                    "the headers Envoy Gateway forwards cannot be read here, so which of them "
                    "this list omits is not weighed",
                ),
            )
        )
        return None
    names: set[str] = set()
    unreadable = False
    for i, entry in enumerate(value or []):
        if not isinstance(entry, str):
            out.append(
                _find(
                    "gate",
                    _unreadable_shape(
                        sp_file,
                        f"{field}[{i}]",
                        entry,
                        "a header name",
                        "a header is named by a string, so the requirements this list carries "
                        "cannot be judged while one of its entries is not one",
                    ),
                )
            )
            unreadable = True
            continue
        names.add(entry.lower())
    return None if unreadable else names


# ------------------------------------ 4c. forward-auth source truth (#153)
# Every rule above is decided from a CLIENT IP, and Authelia never validates it:
# v4.39 has no trusted-proxy option (the image's binary has no `trusted_proxies`
# key — grepped, not assumed), it takes the FIRST X-Forwarded-For entry and trusts
# it. The edge's ClientTrafficPolicy is therefore the whole boundary:
# `clientIPDetection.xForwardedFor.trustedCIDRs` decides whose XFF survives, and
# every other peer has XFF rewritten with the address the edge saw (ADR-0019 §4a
# is the measurement record). Three assertions keep that from rotting offline:
#   a) no rule names a hostname the cluster cannot serve — the deleted sidecar
#      carve-out listed four names with no HTTPRoute, so it gated nothing while
#      reading like policy, and would have bypassed SILENTLY had a route appeared;
#   b) the LAN-carve-out shape (domain + networks) may only use a network this
#      cluster actually has — `10.42.0.0/16` matched nothing and said nothing;
#   c) the boundary itself stays stated and non-wildcard — an empty trustedCIDRs
#      collapses every client to the connector pod, and `insecure` lets any peer
#      forge its own source address. (c) is `_client_ip_trust` below: its reads are
#      a CHAIN, and every level of it is a shape a YAML file can put anything in.
# ONE `networks:` normalization, and it is the model's (`autheliamodel.networks_scope`):
# this check reads the same rule list 4b does, so the two may not disagree about what one
# rule scopes to — reading the key inline made every other shape the EMPTY list, and an
# empty scope is the one reading #414 forbids.
# KNOWN_NETWORKS is the ONE place a network may be named, for BOTH questions a CIDR
# answers (which peer the edge trusts, which network an Authelia rule may scope to).
# It is measured, never derived: the terraform root once declared `pod_cidr`
# (10.42.0.0/16), which is NOT what the Nodes report, and reading a declared CIDR is
# exactly how the dead rule got its value — #165 deleted those variables rather than
# teach anyone to trust them again. A LAN-only app (ADR-0020 §6) needs its client
# network added here first — that friction is the point.
KNOWN_NETWORKS = {
    "10.244.0.0/16": "the pod network — `kubectl get nodes -o jsonpath='{.spec.podCIDR}'` "
    "reports 10.244.{0,1,2}.0/24",
}


def known_networks_help() -> str:
    """The allowlist WITH its justifications — the why is what a reader needs."""
    return "; ".join(f"{cidr} ({why})" for cidr, why in KNOWN_NETWORKS.items())


def require_known_network(out: list[Finding], cidr: str, where: str) -> None:
    """Reject a wildcard, then reject any network this cluster does not have."""
    if cidr in {"0.0.0.0/0", "::/0"}:
        out.append(
            _find(
                "edge",
                f"{where} uses {cidr} — every peer may then forge X-Forwarded-For (the frp-era "
                f"PROXY-protocol rule this repo deleted for exactly that reason)",
            )
        )
        return  # one finding per bad network: the wildcard message already says it all
    if cidr not in KNOWN_NETWORKS:
        out.append(
            _find(
                "edge",
                f"{where} uses {cidr}, which is not a network this cluster has — a CIDR that "
                f"matches nothing fails silently (authelia logs no unmatched rule). Known: "
                f"{known_networks_help()}",
            )
        )


def ext_auth_source(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    model = _authelia_model(snap)
    # THE SHAPES ARE STEPPED OVER, NEVER CRASHED ON. This check reads the SAME model as
    # check 4b — and 4b owns the finding for a table it cannot read (`autheliamodel`
    # answers `WHOLE_MODEL` reasons once, and one cause is one finding). Consuming the
    # model here instead of re-parsing `configuration.yml` keeps unparseable YAML as 4b's
    # `[edge]` finding (exit 1) rather than raising `CannotRun` (exit 2), and shares one
    # `domain` / `networks` reader.
    servable_names = {h for hosts in route_hosts(snap).values() for h in hosts}

    for rule in model.rules:
        if autheliamodel.NOT_A_MAPPING in rule.predicates:
            continue  # a shape 4b reports; there is no `policy` or `domain` to weigh here
        where = f"authelia access_control rule #{rule.number} ({rule.policy})"
        for host in rule.domains:
            if str(host) not in servable_names:
                out.append(
                    _find(
                        "edge",
                        f"{where} names {host}, which no "
                        f"HTTPRoute serves — it guards no real object today, and the day a "
                        f"route with that name appears it exempts it without a word",
                    )
                )
        if rule.scope.kind is autheliamodel.NetworkScope.Kind.UNREADABLE:
            # One finding, and the two assertions below it are DECLINED rather than
            # answered from a guess: there is no CIDR list to weigh against the networks
            # this cluster has, and "scopes a policy but names no object" is a claim about
            # a scope nobody read.
            out.append(
                _find(
                    "edge",
                    _unreadable_shape(
                        where,
                        "networks:",
                        rule.scope.raw,
                        "a string or a list of CIDRs",
                        "the network this rule scopes its policy to cannot be weighed against the "
                        "networks this cluster has, and an unreadable scope is not the empty one "
                        "(which is every client)",
                    ),
                )
            )
            continue
        if rule.scope.cidrs and not rule.domains:
            out.append(
                _find(
                    "edge",
                    f"{where} scopes a policy to {list(rule.scope.cidrs)} but "
                    f"names no literal `domain` — a `domain_regex` is not accepted for network "
                    f"scoping: the rule must name the object it guards, and 'whatever matches the "
                    f"regex' is the operator fallback's job (which takes no networks)",
                )
            )
        for net in rule.scope.cidrs:
            require_known_network(out, net, where)

    # The boundary those rules are only as good as: the edge's client-IP trust
    # (ADR-0030 D4). Authelia never validates the address it reads, so this policy is
    # the whole boundary — and its two failure modes are silent. An empty CIDR list
    # collapses every client into the connector pod's address (per-IP bans, rate
    # limits and every `networks:` rule become one global bucket); a hop count instead
    # of the CIDR encodes a fixed proxy depth, which THIS edge does not have (the
    # Cloudflare connector is one hop, a LAN client is none).
    ctp_file = f"{EDGE}/clienttrafficpolicy.yaml"
    if not snap.exists(ctp_file):
        out.append(_find("edge", f"{ctp_file} is missing — the edge states no client-IP trust at all"))
    else:
        ctp = snap.first_doc(snap.abs(ctp_file))
        out.extend(_client_traffic_policy_identity(ctp_file, ctp))
        out.extend(_client_ip_trust(ctp_file, ctp))
    return out


def _client_traffic_policy_identity(ctp_file: str, ctp: dict) -> list[Finding]:
    """`kind` and `metadata.namespace` — what makes this file the policy 4c weighs.

    `metadata: 7` was the last read of this class (#414): `(ctp.get("metadata") or
    {}).get("namespace")` raised `AttributeError` out of the pre-push gate, so the mapping is
    read once and the namespace assertion is declined rather than guessed.
    """
    metadata = ctp.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        return [
            _find(
                "edge",
                _unreadable_shape(
                    ctp_file,
                    "metadata",
                    metadata,
                    "a mapping",
                    "the namespace this policy lives in cannot be read, so whether it is the "
                    "ClientTrafficPolicy in `networking` that answers for the edge is not "
                    "weighed here",
                ),
            )
        ]
    # The guard above already answered the shape: `metadata` here is None or a mapping.
    namespace = metadata.get("namespace") if isinstance(metadata, dict) else None
    if ctp.get("kind") != "ClientTrafficPolicy" or namespace != "networking":
        return [_find("edge", f"{ctp_file} must declare a ClientTrafficPolicy in `networking`")]
    return []


def _client_ip_trust(ctp_file: str, ctp: dict) -> list[Finding]:
    """The edge's client-IP trust: the boundary every `networks:` rule rests on.

    Its own function because its reads are a CHAIN — `spec` → `clientIPDetection` →
    `xForwardedFor` → `trustedCIDRs` — and every level of a chain is a shape a YAML file
    can put something else in. `ctp.get("spec") or {}` then a `.get` on whatever arrived
    was an `AttributeError` out of the pre-push gate; iterating a `trustedCIDRs` that is a
    NUMBER was a `TypeError`, and a STRING was worse than either — `10.244.0.0/16` yields a
    dozen one-character "networks", each a finding about nothing.

    So each level is read once: an ABSENT level is what the level below says happens when
    nothing is stated (`spec` folds to `{}`, `trustedCIDRs` to `[]`), and a level that is
    there but not the shape this check reads is ONE finding that names the field and the
    shape, with the assertions below it declined rather than answered from a guess. An
    unreadable `trustedCIDRs` is never reported as an empty one: those two mean opposite
    things about the boundary.
    """
    out: list[Finding] = []
    spec = ctp.get("spec")
    if spec is not None and not isinstance(spec, dict):
        return [
            _find(
                "edge",
                _unreadable_shape(
                    ctp_file,
                    "spec",
                    spec,
                    "a mapping",
                    "the targetRefs and the client-IP detection this check asserts — the whole "
                    "X-Forwarded-For boundary — cannot be read here",
                ),
            )
        ]
    spec = spec or {}
    targets = spec.get("targetRefs")
    if targets is not None and not isinstance(targets, list):
        out.append(
            _find(
                "edge",
                _unreadable_shape(
                    ctp_file,
                    "spec.targetRefs",
                    targets,
                    "a list",
                    "which Gateway this policy attaches to cannot be read, so whether the edge "
                    "is the object it gates is not weighed here",
                ),
            )
        )
    elif not any(
        isinstance(t, dict) and t.get("kind") == "Gateway" and t.get("name") == "edge"
        for t in (targets or [])
    ):
        out.append(_find("edge", f"{ctp_file}: targetRefs must name Gateway `edge`"))
    detection = spec.get("clientIPDetection")
    if detection is not None and not isinstance(detection, dict):
        out.append(
            _find(
                "edge",
                _unreadable_shape(
                    ctp_file,
                    "spec.clientIPDetection",
                    detection,
                    "a mapping",
                    "no hop count or CIDR list is readable inside it, so the trust boundary is "
                    "not something this check can judge",
                ),
            )
        )
        return out
    detection = detection or {}
    xff = detection.get("xForwardedFor")
    if xff is not None and not isinstance(xff, dict):
        out.append(
            _find(
                "edge",
                _unreadable_shape(
                    ctp_file,
                    "spec.clientIPDetection.xForwardedFor",
                    xff,
                    "a mapping",
                    "neither `numTrustedHops` nor `trustedCIDRs` is readable here, so the edge's "
                    "client-IP trust is not something this check can judge",
                ),
            )
        )
        return out
    xff = xff or {}
    if "numTrustedHops" in xff:
        out.append(
            _find(
                "edge",
                f"{ctp_file}: numTrustedHops is set AND trustedCIDRs is the right shape here — "
                f"a hop count assumes one fixed proxy depth, while the tunnel path has one "
                f"proxy in front of the edge and the LAN path has none. They are mutually "
                f"exclusive fields",
            )
        )
    trusted = xff.get("trustedCIDRs")
    if trusted is not None and not isinstance(trusted, list):
        out.append(
            _find(
                "edge",
                _unreadable_shape(
                    ctp_file,
                    "spec.clientIPDetection.xForwardedFor.trustedCIDRs",
                    trusted,
                    "a list of CIDRs",
                    "the peers whose X-Forwarded-For the edge believes cannot be read — which is "
                    "not an empty list, where every request collapses to the connector's pod "
                    "address",
                ),
            )
        )
        return out
    trusted_ips = [str(n) for n in (trusted or [])]
    if not trusted_ips:
        out.append(
            _find(
                "edge",
                f"{ctp_file}: clientIPDetection.xForwardedFor.trustedCIDRs is empty or absent "
                f"— the edge then treats every peer as the client and/or rewrites the chain, "
                f"so every request reaches Authelia as the connector's pod address with "
                f"nothing red anywhere",
            )
        )
    for net in trusted_ips:
        require_known_network(out, net, f"{ctp_file} clientIPDetection.xForwardedFor.trustedCIDRs")
    return out


# ------------------------------------------- 10. build-root file boundaries
# A build root can contain a manifest its kustomization never lists. Nothing
# applies that file, and nothing goes red: the validation pass checks what
# RENDERS, not what exists on disk, so an unlisted manifest is invisible to it.
# One sat unapplied for hundreds of commits (a one-time data-copy Job whose own
# header said to delete it once run) — no check could see it.
#
# Treat each build root as a module with a boundary: every manifest in it is
# either referenced by the kustomization, or declares itself hand-applied. The
# walk is RECURSIVE — a manifest in a subdirectory that has no kustomization of
# its own is just as unapplied as one at the top level, and just as invisible
# (verified: an orphan placed in infrastructure/database/<newdir>/ went unflagged
# while the check was top-level-only). Subdirectories that DO carry a
# kustomization are build roots in their own right, so the walk stops there and
# leaves them to their own pass.
#
# Root discovery mirrors validate.sh (kustomization.yaml dirs, minus Components).
# PLAIN dirs (no kustomization.yaml) need no check by construction: Flux
# synthesizes a kustomization from the directory's YAML files, so every manifest
# there applies and there is nothing to omit.
#
# References are read from the keys that can name a FILE. Explicit rather than a
# blanket string scan: `patches` holds inline patch bodies (no filename), and a
# blanket scan would silently start treating some future unrelated string as a
# file reference. Only `resources`, `configMapGenerator[].files` and
# `secretGenerator[].files` name files in this repo (verified across all roots).
#
# References are matched as PATHS relative to the root, never by basename.
# `infrastructure/database` references `redis/helmrelease.yaml`, so a basename
# comparison let an unrelated unlisted top-level `helmrelease.yaml` in that root
# pass as referenced (verified reachable — that exact file went unflagged before
# this was fixed). Matching the full relative path means a reference vouches only
# for the one path it names.
REFERENCE_KEYS = ("resources",)  # list[str], each a file path
GENERATOR_KEYS = ("configMapGenerator", "secretGenerator")  # list[{files:[...]}]
# Marker: a manifest that is deliberately applied by hand, not by Flux. A comment
# rather than a kustomization field because kustomize REJECTS unknown top-level
# keys (`unknown field "handApplied"` — verified), so the marker cannot live
# there. Self-describing and greppable.
# Case-insensitive: a directive that only works in one casing is a trap, and the
# marker exists to capture human intent, not to test typography.
HAND_APPLIED_RE = re.compile(r"^\s*#\s*hand-applied\b", re.M | re.IGNORECASE)


def referenced_files(kdoc, out: list[Finding], where: str) -> set[str] | None:
    """Paths the kustomization references, normalised relative to its own root.

    A reference names a PATH, so it vouches for that path and nothing else. Every level it
    walks is a shape a YAML file can put something else in — `resources: 7` raised
    `TypeError: 'int' object is not iterable` out of the pre-push gate, one layer under the
    class #416 closed — so each is read with `_read_level` and each non-string entry / non-
    mapping generator is named here. The label and the file are the caller's (`[root]`,
    the kustomization): one subject, one sentence.

    None means the reference list cannot be read, and the caller DECLINES the whole boundary
    rule for that root: over an unreadable list it would accuse every manifest the root
    contains of never applying.
    """
    if not isinstance(kdoc, dict):
        return set()  # the caller reports a kustomization that is not a mapping
    raw: list[str] = []
    for key in REFERENCE_KEYS:
        entries = _read_level(
            out,
            "root",
            where,
            key,
            kdoc.get(key),
            list,
            "the files this root lists cannot be read, so whether a manifest here ever "
            "applies is not weighed",
        )
        if entries is None:
            return None
        for i, entry in enumerate(entries):
            if not isinstance(entry, str):
                out.append(
                    _find(
                        "root",
                        _unreadable_shape(
                            where,
                            f"{key}[{i}]",
                            entry,
                            "a file path",
                            "an entry that names no file vouches for nothing, so whether the "
                            "manifest it meant ever applies is not weighed",
                        ),
                    )
                )
                continue
            raw.append(entry)
    for key in GENERATOR_KEYS:
        generators = _read_level(
            out,
            "root",
            where,
            key,
            kdoc.get(key),
            list,
            "the files this root's generators read cannot be read, so whether a manifest here "
            "ever applies is not weighed",
        )
        if generators is None:
            return None
        for gi, gen in enumerate(generators):
            if not isinstance(gen, dict):
                out.append(
                    _find(
                        "root",
                        _unreadable_shape(
                            where,
                            f"{key}[{gi}]",
                            gen,
                            "a mapping",
                            "a generator that is not a mapping names no `files` list, so the "
                            "files it would read are not weighed",
                        ),
                    )
                )
                return None
            files = _read_level(
                out,
                "root",
                where,
                f"{key}[{gi}].files",
                gen.get("files"),
                list,
                "the files this generator reads cannot be read, so whether they apply is not "
                "weighed",
            )
            if files is None:
                return None
            for f in files:
                # Kustomize's `files` entry is `[key=]source`: the RIGHT side is the
                # file, the left is the ConfigMap/Secret key it is stored under.
                # Verified against kustomize itself — `mykey=realfile.txt` stores
                # the contents OF realfile.txt under key `mykey`, and the repo's
                # `envoy-proxy-global.json=dashboards/envoy-proxy-global.json` only
                # resolves because the right side is the path. Taking the LEFT side
                # (as this first did) extracts the key, which both false-positives
                # (a key rarely matches a file) and false-negatives (a key that
                # happens to equal some filename vouches for it).
                # split("=", 1) — a filename may itself contain "=".
                if not isinstance(f, str):
                    # Stringified below until #416, so a number became a path nobody could
                    # match and the file it meant was accused of never applying.
                    out.append(
                        _find(
                            "root",
                            _unreadable_shape(
                                where,
                                f"{key}[{gi}].files",
                                f,
                                "a file path",
                                "an entry that is not a path vouches for no file, so whether the "
                                "file it meant ever applies is not weighed",
                            ),
                        )
                    )
                    return None
                entry = f
                raw.append(entry.split("=", 1)[1] if "=" in entry else entry)
    # `./name` and `name` are the same reference; normpath settles both plus any
    # redundant separators, so the comparison below is a plain path equality.
    return {os.path.normpath(str(e).strip().removeprefix("./")) for e in raw}


def build_roots(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    for kf in sorted(p for p in snap.docs if p.name == "kustomization.yaml"):
        root = kf.parent
        kdoc = snap.first_doc(kf)
        # This check reads EVERY kustomization, so a malformed one reaches it
        # before any other check would. Report it as a violation rather than dying
        # on a traceback: the file's contract is exit 1 with a [check] message, and
        # a crash here would take the whole lint — and the pre-push gate — with it.
        if not isinstance(kdoc, dict):
            out.append(
                _find(
                    "root",
                    f"{snap.rel(kf)}: not a mapping (a kustomization must be a "
                    "single YAML document with apiVersion/kind/resources)",
                )
            )
            continue
        # Components are includes, not build roots — kustomize build refuses them
        # (same exclusion validate.sh makes).
        if kdoc.get("kind") == "Component":
            continue
        refs = referenced_files(kdoc, out, snap.rel(kf))
        if refs is None:
            # The reference list is unreadable and was named above: over it this rule would
            # accuse every manifest in the root of never applying.
            continue
        for path in sorted(p for p in snap.text if p.is_relative_to(root)):
            if path == kf or path.suffix not in (".yaml", ".yml"):
                continue
            # A nested kustomization is a build root of its own: stop here so its tree
            # is judged by its own pass, not treated as an orphan of this one.
            nested = [
                parent
                for parent in path.parents
                if parent != root and parent.is_relative_to(root) and (parent / "kustomization.yaml") in snap.docs
            ]
            if nested:
                continue
            rel_in_root = os.path.normpath(str(path.relative_to(root)))
            if rel_in_root in refs:
                continue
            if HAND_APPLIED_RE.search(snap.read_text(path)):
                continue
            out.append(
                _find(
                    "root",
                    f"{snap.rel(path)}: in a build root but not listed in its kustomization "
                    f"resources (so it never applies) — add it, delete it, or mark it "
                    f"`# hand-applied: <why>`",
                )
            )
    return out


# -------------------------------------- 10b. plain build roots (app dirs)
# App directories are PLAIN build roots since 2026-10-12 (#72): their
# kustomization.yaml held only boilerplate plus a list of the directory's own
# files, so the 31 files were deleted and Flux's directory autodetection supplies
# the equivalent.
#
# That INVERTS check 10's rule above. There, an unlisted file "never applies" and
# is a finding. Here nothing can be unlisted — Flux applies every *.yaml it
# recognises — so the boundary has to be asserted the other way round:
#   * a *.yaml that is NOT a Kubernetes manifest is silently DROPPED by autodetect
#     (verified: `kustomize create --autodetect` excludes a file with no
#     apiVersion/kind, and excludes every non-.yaml file too). Silently dropped is
#     exactly the failure check 10 exists to prevent, so it is a finding here.
#   * a *.yaml that IS a manifest is applied unconditionally, so anything that must
#     not apply has no way to opt out — the `# hand-applied:` escape hatch is
#     meaningless in a plain root and is therefore rejected.
# Note validate.sh renders these roots by listing every *.yaml explicitly, which is
# STRICTER than Flux (Flux skips non-manifests; kustomize errors on them) — so a
# non-manifest .yaml fails the validation pass as well as this check, not instead.
def plain_roots(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    for name in snap.apps:
        for f in snap.files_under(f"apps/{name}"):
            base = f.name
            if base == "kustomization.yaml":
                # NOT a skip: the per-app loop that used to report this had its
                # duplicate block removed, so nothing else asserts it. Leaving it
                # out made this the single silent hole in the plain-root rules — a
                # realistic reappearing kustomization.yaml (listing exactly the real
                # manifests, so check 10 sees a satisfied root) exited 0 with no
                # finding at all. Verified reachable and silent before fixing.
                out.append(
                    _find(
                        "root",
                        f"apps/{name}/{base}: a kustomization.yaml reappeared — app dirs are "
                        f"PLAIN build roots now (no such file; Flux autodetects every *.yaml). "
                        f"If one is genuinely needed that is a change of mechanism, not a "
                        f"local fix",
                    )
                )
                continue
            docs = [doc for doc in snap.docs.get(f, []) if doc is not None]
            if not docs:
                out.append(
                    _find("root", f"apps/{name}/{base}: empty YAML — autodetection would drop it silently")
                )
                continue
            for doc in docs:
                if not isinstance(doc, dict) or "apiVersion" not in doc or "kind" not in doc:
                    out.append(
                        _find(
                            "root",
                            f"apps/{name}/{base}: not a Kubernetes manifest (no apiVersion/kind) "
                            f"— this is a PLAIN build root now, so autodetection DROPS the file: "
                            f"it would neither apply nor be reported. Move it out of the app "
                            f"dir, or name it so it is not a .yaml",
                        )
                    )
                    break
                # A Component IS a manifest as far as autodetection is concerned (it has
                # apiVersion+kind), so it gets listed — and kustomize then refuses the
                # build with "cannot be absolute" (verified). validate.sh catches that,
                # but lint is the fast authority and must too. Same reasoning for a
                # Kustomization or a namespace-transformer reappearing as its own file.
                if doc.get("kind") == "Component":
                    out.append(
                        _find(
                            "root",
                            f"apps/{name}/{base}: a kustomize Component in an app dir — app "
                            f"dirs are PLAIN build roots (no components list), so "
                            f"autodetection lists this file and kustomize refuses the build; "
                            f"the retired workload-profile and edge-parentref components are "
                            f"gone from apps",
                        )
                    )
                if doc.get("kind") == "Kustomization" and "namespace" in doc:
                    out.append(
                        _find(
                            "root",
                            f"apps/{name}/{base}: a kustomization setting namespace: — "
                            f"autodetection would apply it, and the kustomize namespace "
                            f"transformer corrupts SOPS metadata pre-decryption "
                            f"(2026-08-21 incident)",
                        )
                    )
            if HAND_APPLIED_RE.search(snap.read_text(f)):
                out.append(
                    _find(
                        "root",
                        f"apps/{name}/{base}: `# hand-applied:` in a plain build root — the "
                        f'marker means "do not apply this", but autodetection applies every '
                        f"manifest in the directory, so the file applies regardless and the "
                        f"marker only misleads. Move it out of the app dir",
                    )
                )

        # Two divergences between what Flux autodetects and what this repo's tooling
        # renders, both currently empty but silent if they ever appear (a file the
        # cluster applies and the offline pass never sees, or vice versa):
        #   - Flux accepts .yml; validate.sh and `mise run render` glob only *.yaml.
        #   - Flux autodetects with --recursive; both renderers list flat. A nested
        #     directory would be applied in-cluster and ignored offline.
        # Asserted as findings rather than "fixed" by widening the globs: the repo is
        # deliberately all-.yaml and flat, so an exception should be a decision someone
        # makes on purpose (and the renderers updated with it), not drift that passes.
        for f in snap.files_under(f"apps/{name}", ".yml"):
            out.append(
                _find(
                    "root",
                    f"apps/{name}/{f.name}: .yml in an app dir — Flux autodetects .yml but the "
                    f"validation pass and `mise run render` glob only *.yaml, so this file "
                    f"would apply in the cluster and never be rendered offline. Rename it to "
                    f".yaml",
                )
            )
        for sub in snap.subdirs(f"apps/{name}"):
            out.append(
                _find(
                    "root",
                    f"apps/{name}/{sub.name}/: subdirectory in an app dir — Flux autodetects "
                    f"--recursive (it would apply manifests inside), while the validation pass "
                    f"and `mise run render` list the directory flat and would ignore them. Keep "
                    f"app dirs flat",
                )
            )
    return out


# -------------------------------------- 11. namespace prune protection
# Every namespace this repo declares — app and infrastructure alike — must carry
# the prune-disabled marker. Without it the namespace is a legitimate GC target,
# and deleting one takes everything inside it: the app's PVCs and secrets, or for
# `database` the shared cluster and every role password.
#
# The marker is a LABEL here. The rendered Kustomizations use an ANNOTATION for the
# same key, and the split is principled rather than drift: the operator stamps its
# OWN labels on those Kustomizations (resourceset.fluxcd.controlplane.io/*), so the
# marker has to ride the annotation there — whereas a namespace is author-owned, so
# a label is available. Labels are also the only AUDITABLE form: `kubectl get ns -l
# kustomize.toolkit.fluxcd.io/prune=disabled` is the one query that answers "is
# anything unprotected?", and a label selector cannot see annotations at all.
#
# (kustomize-controller itself accepts either — fluxcd/pkg ssa/utils/meta.go
# AnyInMetadata reads GetLabels() AND GetAnnotations() case-insensitively. So this
# is a repo-convention check, not a correctness one: an annotated namespace WOULD
# work, which is exactly why the convention needs asserting rather than assuming.)
#
# Scoped to namespaces THIS REPO DECLARES, found by what a manifest says rather
# than by filename. The app side is structural (the app dir IS its namespace), but
# infrastructure has no such mapping: two of the protected namespaces are not
# `namespace.yaml` at all — `truenas-csi` is declared inside the storage driver's
# manifest, and `networking` lives with the edge component's. A check that globbed
# for a conventional filename would have missed both.
#
# History: the app-only scope was deliberate in the ticket that introduced this
# check, and it left six infrastructure namespaces unprotected — including
# `database`, which holds the shared database cluster and every application's role
# password. The reasoning then was that an infrastructure namespace "is governed by
# its own kustomization's lifecycle"; that is true of the Kustomization, not of the
# namespace, which the pruner treats like any other object it once applied.
PRUNE_DISABLED_KEY = "kustomize.toolkit.fluxcd.io/prune"
# The operator's OWN prune marker, a different key on a different API group.
# Two controllers read two keys: kustomize-controller prunes what a Flux
# Kustomization applied (PRUNE_DISABLED_KEY above), while flux-operator garbage
# collects what IT owns and filters on this one (verified in the operator source:
# `PruneAnnotation = <group>/prune`). A namespace rendered BY the operator needs
# this one to survive the operator's GC — the ownership trap ADR-0013 documents
# for recovery points, in a different guise.
OPERATOR_PRUNE_KEY = "fluxcd.controlplane.io/prune"
PRUNE_DISABLED_VALUE = "disabled"


def has_prune_marker(ns_doc) -> bool:
    """True when a Namespace document carries a prune-disabling LABEL.

    Either key counts, because they protect against different controllers and a
    namespace may be owned by either: the kustomize key guards against
    kustomize-controller (anything a Flux Kustomization once applied), the
    operator key against flux-operator's GC (anything a ResourceSet renders).
    Both are accepted here so the check tests the OUTCOME — is this namespace
    protected from what can delete it? — rather than which controller happens to
    own it. A namespace rendered by the registry carries BOTH.

    Labels only, deliberately. kustomize-controller itself accepts a label OR an
    annotation (fluxcd/pkg ssa/utils/meta.go AnyInMetadata reads both), so an
    annotated namespace WOULD be protected — but it would be invisible to
    `kubectl get ns -l <key>=disabled`, which is the single query that answers
    "is anything unprotected?". A first version of this helper accepted either
    and let an annotation-only namespace pass; verified, and it silently broke
    that audit. Labels are the convention here because they are the only
    SELECTABLE form.
    """
    md = ns_doc.get("metadata")
    if not isinstance(md, dict):
        return False
    labels = md.get("labels")
    if not isinstance(labels, dict):
        return False
    return any(
        isinstance(labels.get(k), str) and labels[k].lower() == PRUNE_DISABLED_VALUE
        for k in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY)
    )


def declared_namespaces(snap: Snapshot) -> dict[str, list[tuple[str, dict]]]:
    """Every Namespace this repo declares: name -> [(declaring file, document)]."""
    found: dict[str, list[tuple[str, dict]]] = {}
    for path in snap.manifest_files():
        for doc in snap.docs.get(path, []):
            if isinstance(doc, dict) and doc.get("kind") == "Namespace":
                md = doc.get("metadata")
                name = md.get("name") if isinstance(md, dict) else None
                if isinstance(name, str) and name:
                    found.setdefault(name, []).append((snap.rel(path), doc))
                else:
                    found.setdefault("", []).append((snap.rel(path), doc))
    return found


def namespaces(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    # App namespaces are no longer a file in the app dir: the App Registry renders
    # them, in its own step, so that a first deploy has a namespace to build into.
    # That is WHY the file is gone — assert the new ownership rather than the old
    # shape, or this check would describe a mechanism the repo no longer uses.
    #
    # What is asserted HERE is the registry's structure: every app row must render
    # a namespace for its own name, in the step that runs before the app. NOTE: the
    # declared-namespaces loop below does NOT cover these — PyYAML parses the
    # registry as one ResourceSet document and does not evaluate the Go template
    # inside spec.steps, so no kind: Namespace docs are collected from it (verified:
    # safe_load_all returns exactly one ResourceSet). Their protection is instead
    # asserted HERE, via the template's unconditional marker lines — which is why
    # those literals are load-bearing, not cosmetic.
    reg = snap.first_doc(snap.abs(REGISTRY))
    # The ResourceSet document's `spec` is check 1b's shape (it names it once, for both
    # ResourceSets), and the steps this check asserts live inside it: an unreadable `spec`
    # is DECLINED here rather than reported as a missing steps list, because "spec.steps is
    # missing" would be a sentence about a file whose `spec` nobody read.
    reg_spec = reg.get("spec")
    spec_readable = reg_spec is None or isinstance(reg_spec, dict)
    # `steps` itself is THIS check's (6 reads the same list for the edge patch and declines
    # on it): an ABSENT one keeps the old sentence below, and one written in another shape is
    # named — `steps: 7` iterated a number in both readers before #416.
    steps = _read_level(
        out,
        "namespace",
        REGISTRY,
        "spec.steps",
        reg_spec.get("steps") if isinstance(reg_spec, dict) else None,
        list,
        "the steps that render the app namespaces — and the prune markers they carry — cannot "
        "be read, so neither they nor the markers are weighed here",
    )
    if spec_readable and steps is not None and not steps:
        out.append(
            _find(
                "namespace",
                "clusters/home/app-registry.yaml: spec.steps is missing — app namespaces are "
                "rendered from it, and a flat `resources` list cannot order the namespace "
                "before the app's own Kustomization builds into it",
            )
        )
    elif spec_readable and steps is not None:
        step_names = [s.get("name") for s in steps if isinstance(s, dict)]
        for required in ("namespace", "app"):
            if required not in step_names:
                out.append(
                    _find(
                        "namespace",
                        f"clusters/home/app-registry.yaml: no {required!r} step (found "
                        f"{step_names}) — the steps exist so the namespace is created before "
                        f"the app's own Kustomization builds into it",
                    )
                )
        ns_step = next((s for s in steps if isinstance(s, dict) and s.get("name") == "namespace"), None)
        if ns_step is not None:
            tpl = ns_step.get("resourcesTemplate")
            if not isinstance(tpl, str):
                out.append(
                    _find(
                        "namespace",
                        "clusters/home/app-registry.yaml: the 'namespace' step must use "
                        "resourcesTemplate — the template owns the mandatory prune labels so a "
                        "row cannot omit them",
                    )
                )
            else:
                # The markers must be UNCONDITIONAL literal lines in the template, not
                # merged from row data: `merge` is unavailable in metadata.labels
                # (verified against the pinned operator), so a row-supplied label map
                # would be the only source and a row that omitted it would render an
                # unprotected namespace.
                for key in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY):
                    if f"{key}: {PRUNE_DISABLED_VALUE}" not in tpl:
                        out.append(
                            _find(
                                "namespace",
                                f"clusters/home/app-registry.yaml: the namespace template lacks "
                                f"the literal `{key}: {PRUNE_DISABLED_VALUE}` line — both markers "
                                f"are required, and they must be unconditional so no row can "
                                f"render an unprotected namespace",
                            )
                        )
        # The rendered Kustomization must carry BOTH prune annotations, or row
        # removal misbehaves in opposite directions: without the operator key the
        # operator's GC DELETES it (empirically verified 2026-10-10 — the kustomize
        # key does not stay the operator's GC) and the KS deletion finalizer prunes
        # the app's objects, the exact destruction the manual-runbook documents exist
        # to prevent; without the kustomize key, root-sync-era prune is rearmed.
        app_step = next((s for s in steps if isinstance(s, dict) and s.get("name") == "app"), None)
        if app_step is not None:
            # A `resources` list in another shape is a namespace this check cannot see the
            # prune annotations of, and the sentence below already says what that costs: a
            # reshaped list "would silently stop asserting the prune annotations". Check 6
            # reads the same list for the HTTPRoute patch and declines on it likewise.
            app_resources = app_step.get("resources")
            found_ks = False
            for res in app_resources if isinstance(app_resources, list) else []:
                if not (isinstance(res, dict) and res.get("kind") == "Kustomization"):
                    continue  # not a rendered Kustomization: no prune annotations to read
                found_ks = True
                # The rendered Kustomization's `metadata` and its annotations are shapes too,
                # and they are THIS check's (the prune annotations are the subject):
                # `metadata: 7` was an `AttributeError`, and an annotations map nobody can read
                # declines the two assertions below rather than reporting a marker per key.
                metadata = _read_level(
                    out,
                    "namespace",
                    f"{REGISTRY} app step",
                    "resources[].metadata",
                    res.get("metadata"),
                    dict,
                    "the annotations that decide whether removing a row prunes this app "
                    "cannot be read, so neither marker is weighed here",
                )
                if metadata is None:
                    continue
                ann = _read_level(
                    out,
                    "namespace",
                    f"{REGISTRY} app step",
                    "resources[].metadata.annotations",
                    metadata.get("annotations"),
                    dict,
                    "the annotations that decide whether removing a row prunes this app "
                    "cannot be read, so neither marker is weighed here",
                )
                if ann is None:
                    continue
                for key in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY):
                    if ann.get(key) != PRUNE_DISABLED_VALUE:
                        out.append(
                            _find(
                                "namespace",
                                f"clusters/home/app-registry.yaml: the 'app' step's Kustomization "
                                f"lacks annotation {key}: {PRUNE_DISABLED_VALUE} — without BOTH, "
                                f"removing a row either GCs the Kustomization and prunes the app "
                                f"(operator key missing) or rearms kustomize-controller prune "
                                f"(kustomize key missing)",
                            )
                        )
            if not found_ks:
                out.append(
                    _find(
                        "namespace",
                        "clusters/home/app-registry.yaml: the 'app' step renders no Kustomization "
                        "— every row's Kustomization is rendered here, and an empty or reshaped "
                        "resources list would silently stop asserting the prune annotations",
                    )
                )

    # A bridge file back in an app dir is the exact regression this layout removed:
    # the registry renders the namespace, so a second declaration in the app build
    # means two owners of one namespace (and, before the registry did it, was the
    # hand-written workaround for the first-deploy race). Verified silent: a bridge
    # file passes kustomize, passes kubeconform, and only the DIFFERENCE between two
    # declarations drifts — nothing else notices.
    for name in sorted(snap.apps):
        bridge = snap.abs(f"apps/{name}/namespace.yaml")
        if snap.exists(bridge):
            out.append(
                _find(
                    "namespace",
                    f"apps/{name}/namespace.yaml: bridge file — app namespaces are rendered by "
                    f"the App Registry (clusters/home/app-registry.yaml, 'namespace' step), not "
                    f"declared in the app build. Delete this file; the registry already applies "
                    f"the namespace before this app's Kustomization exists",
                )
            )

    declared = declared_namespaces(snap)
    if "" in declared:
        for src, _doc in declared[""]:
            out.append(
                _find(
                    "namespace",
                    f"{src}: Namespace document has no usable metadata.name — cannot tell which "
                    f"namespace it declares",
                )
            )

    # Every OTHER namespace this repo declares must carry the marker too. No
    # directory mapping exists here, so the finding names the DECLARING FILE.
    #
    # NOT scoped to a directory: an earlier version skipped anything outside
    # infrastructure/, which was a fail-open guard — a Namespace declared under
    # clusters/ (the ResourceSets) would have been silently unchecked, because the
    # app loop cannot see it either. Verified: dropping an unlabelled Namespace into
    # clusters/home/ passed green. The only exclusion is a namespace the app loop
    # already covered, so nothing is missed by construction.
    # EVERY declared Namespace document, individually. The first version skipped any
    # name that was also an app, on the assumption that the app loop covered it — but
    # the app check only read `apps/<name>/namespace.yaml`, so a SECOND declaration
    # of the same name elsewhere went unchecked (verified: an unlabelled `qui`
    # Namespace dropped into clusters/ passed green). Every declaring file is now
    # judged on its own, and a name declared in two places is reported per file.
    # App namespaces themselves live in the registry's template string (invisible
    # here — see the registry-structure check above); the app-dir half of this loop
    # only fires if a bridge file reappears.
    for ns_name in sorted(n for n in declared if n):
        for src, doc in declared[ns_name]:
            if src == f"apps/{ns_name}/namespace.yaml":
                continue  # already failed above as a bridge file; don't double-report
            if not has_prune_marker(doc):
                out.append(
                    _find(
                        "namespace",
                        f"{src}: Namespace {ns_name!r} lacks the {PRUNE_DISABLED_KEY}: "
                        f"{PRUNE_DISABLED_VALUE} label — this repo declares it, so the pruner "
                        f"may delete it and cascade. Use a label, not an annotation, so "
                        f"`kubectl get ns -l {PRUNE_DISABLED_KEY}=disabled` sees it",
                    )
                )
    return out


# -------------------------------------- 12. HTTPRoute backend vs HelmRelease
# A route names the service and port its traffic reaches. Neither is free-form:
# app-template derives the service name from the release, so a route can name a
# service that does not exist and nothing notices until traffic arrives as a
# 404/503 with no hint that the manifest was wrong.
#
# The naming rule, verified against the LIVE cluster rather than inferred from
# docs or the chart source:
#   ONE service  => `<releaseName>`            (qbittorrent-private's is
#                                               `qbittorrent`, its releaseName,
#                                               NOT its directory)
#   TWO or more  => `<releaseName>-<key>`      (immich-main + immich-machine-learning,
#                                               syncthing-main + syncthing-p2p,
#                                               authelia-... + vaultwarden-...)
# `kubectl get svc -A` was the ground truth: every service name in this repo is
# what the cluster actually created, not what the chart docs suggested.
#
# Both sides of the disagreement are reported (the route's claim and what the
# release declares), because "service not found" alone sends the reader hunting.
#
# Three shape facts taken from authority rather than assumed:
#  - `enabled: false` on a service key means it does NOT render. Verified against
#    the chart's own instance schema (bjw-s-labs/helm-charts common-5.2.1
#    charts/library/common/schemas/service.json, $ref'd by app-template 5.3.0's
#    values.schema.json): `enabled`, boolean, default true, "Set to false to
#    disable the Service". So disabled keys are excluded BEFORE the
#    single-vs-multi decision — otherwise one disabled service would rename the
#    rendered one to `<rel>-<key>` and flag a route that is actually correct.
#  - an OMITTED backendRef `port` is asserted here, because nothing downstream
#    catches it: the Gateway API schema treats `port` as optional, and kubeconform
#    answers "HTTPRoute ... is valid" with the port deleted (verified).
#  - EVERY helmrelease.yaml in the app dir contributes, not just the first: an app
#    with a second release would otherwise be checked against an incomplete set of
#    names. No app has two today; aggregating costs one loop and the failure mode
#    it prevents is a false accusation.
def routes(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    # THE ROUTE DOCUMENT'S SHAPE IS THIS CHECK'S (#416), and it is taken over EVERY route
    # file, not only the app ones: `first_doc` guarantees the top document is a mapping and
    # nothing below it, while `spec`, `hostnames`, `rules` and each rule are shapes a YAML
    # file can put something else in. Three other readers walk the same documents — 6's
    # parentRefs rule, the retired-filter check, and `route_hosts`, whose map 4b, 4c and 18
    # all derive from — so the shape is named ONCE here and those readers decline on it.
    # A rule entry that is not a mapping is named by INDEX (`spec.rules[2]`), the way
    # `_header_names` names a bad header: "rule 2 is a number" and "no rule carries a
    # backendRef" are different facts, and only the first one is unreadable.
    readable_rules: dict[pathlib.Path, list[dict]] = {}
    for path in route_files(snap):
        rel = snap.rel(path)
        spec = _read_level(
            out,
            "route",
            rel,
            "spec",
            snap.first_doc(path).get("spec"),
            dict,
            "the hostnames this route serves and the backendRefs it sends cannot be read "
            "here, so neither is weighed",
        )
        if spec is None:
            continue
        hostnames = _read_level(
            out,
            "route",
            rel,
            "spec.hostnames",
            spec.get("hostnames"),
            list,
            "the names this route serves cannot be read, so which rows and gate classes "
            "they are judged against is not weighed here",
        )
        for i, host in enumerate(hostnames if isinstance(hostnames, list) else []):
            if not isinstance(host, str):
                out.append(
                    _find(
                        "route",
                        _unreadable_shape(
                            rel,
                            f"spec.hostnames[{i}]",
                            host,
                            "a hostname",
                            "a hostname is a string, and the name this entry claims to serve "
                            "cannot be read — so which row's Gate Class it is judged against is "
                            "not weighed here",
                        ),
                    )
                )
        rules = _read_level(
            out,
            "route",
            rel,
            "spec.rules",
            spec.get("rules"),
            list,
            "the backendRefs this route sends cannot be read, so which service it reaches is "
            "not weighed here",
        )
        if rules is None:
            continue
        kept: list[dict] = []
        for i, rule in enumerate(rules):
            if not isinstance(rule, dict):
                out.append(
                    _find(
                        "route",
                        _unreadable_shape(
                            rel,
                            f"spec.rules[{i}]",
                            rule,
                            "a mapping",
                            "a rule that is not a mapping carries no backendRefs, so which "
                            "service this route reaches is not weighed here",
                        ),
                    )
                )
                continue
            refs = rule.get("backendRefs")
            if refs is not None and not isinstance(refs, list):
                out.append(
                    _find(
                        "route",
                        _unreadable_shape(
                            rel,
                            f"spec.rules[{i}].backendRefs",
                            refs,
                            "a list",
                            "the services this rule reaches cannot be read, so whether they "
                            "exist is not weighed here",
                        ),
                    )
                )
                continue
            kept.append(rule)
        readable_rules[path] = kept

    for name in sorted(snap.apps):
        route_file = snap.abs(f"apps/{name}/httproute.yaml")
        if not snap.exists(route_file):
            continue
        route = snap.first_doc(route_file)
        if not isinstance(route, dict):
            out.append(_find("route", f"apps/{name}/httproute.yaml: not a mapping"))
            continue
        hr_files = helmreleases(snap, name)
        if not hr_files:
            out.append(
                _find(
                    "route",
                    f"apps/{name}: has an HTTPRoute but no *helmrelease.yaml to derive its "
                    f"service from",
                )
            )
            continue
        declared: dict[str, set[int]] = {}
        for hr_file in hr_files:
            hr = snap.first_doc(hr_file)
            # A HelmRelease's `spec` is check 6's shape (the chart source is the field it
            # asserts), and so is `values`: 6 reads it for EVERY HelmRelease, while this loop
            # only reaches the ones with a route. So both are 6's findings and this check
            # declines them here — the shape arrives once, where every file is weighed.
            hr_spec = hr.get("spec") if isinstance(hr, dict) else {}
            if not isinstance(hr_spec, dict):
                continue  # check 6 owns a HelmRelease `spec` that is not a mapping
            release = hr_spec.get("releaseName")
            # The derivation depends on releaseName existing at all; without it the
            # service name is whatever the chart defaults to, which is not `name`.
            if not isinstance(release, str) or not release:
                out.append(
                    _find(
                        "route",
                        f"apps/{name}/{hr_file.name}: missing spec.releaseName — the route's "
                        f"backend service name is derived from it",
                    )
                )
                continue
            values = hr_spec.get("values")
            if not isinstance(values, dict):
                continue  # check 6 owns a `values` that is not a mapping (absent reads as none)
            # `values.service` is THIS check's: no other reader looks inside `values`, and a
            # `service` in another shape is a value the file WROTE — so "no enabled
            # values.service" is the one thing that cannot be said about it.
            services = _read_level(
                out,
                "route",
                f"apps/{name}/{hr_file.name}",
                "spec.values.service",
                values.get("service"),
                dict,
                "the services the chart renders — and so the name this route must send to — "
                "cannot be read here, so its backend is not weighed",
            )
            if services is None:
                continue
            global_vals = _read_level(
                out,
                "route",
                f"apps/{name}/{hr_file.name}",
                "spec.values.global",
                values.get("global"),
                dict,
                "the chart's name-affecting `global` flags cannot be read here, so whether this "
                "check's `<releaseName>` rule still holds is not weighed",
            )
            if global_vals is None:
                continue
            if global_vals.get("alwaysAppendIdentifierToResourceName"):
                out.append(
                    _find(
                        "route",
                        f"apps/{name}/{hr_file.name}: "
                        f"global.alwaysAppendIdentifierToResourceName is set, which appends the "
                        f"identifier to EVERY service name — check 12 derives bare `<releaseName>` "
                        f"for single-service releases and would be wrong",
                    )
                )
                continue
            active = {
                k: v for k, v in services.items() if isinstance(v, dict) and v.get("enabled", True) is not False
            }
            if not active:
                out.append(
                    _find(
                        "route",
                        f"apps/{name}/{hr_file.name}: no enabled values.service, so the route's "
                        f"backend cannot be derived",
                    )
                )
                continue

            for key, svc in active.items():
                # The chart's naming function (determineResourceNameFromValues) has
                # escape hatches that OVERRIDE the release-name derivation:
                # forceRename, prefix, suffix, and the global
                # alwaysAppendIdentifierToResourceName flag. None is used in this repo
                # today (verified across all apps), but if one appears the expected
                # name below would be wrong and the check would accuse a correct
                # route. Refuse to guess instead.
                for field in ("forceRename", "prefix", "suffix"):
                    if svc.get(field):
                        out.append(
                            _find(
                                "route",
                                f"apps/{name}/{hr_file.name}: service.{key}.{field} is set, which "
                                f"overrides the `<releaseName>` name rule this check derives "
                                f"from — teach check 12 the override before relying on it",
                            )
                    )
                svc_name = release if len(active) == 1 else f"{release}-{key}"
                ports = {
                    p.get("port")
                    for p in ((svc.get("ports") or {}).values())
                    if isinstance(p, dict) and isinstance(p.get("port"), int)
                }
                declared[svc_name] = ports
        if not declared:
            continue
        for rule in readable_rules.get(route_file, []):
            for ref in rule.get("backendRefs") or []:
                if not isinstance(ref, dict):
                    # not a mapping: it names no service, so there is no name to compare with
                    # the release's (the LIST's own shape was read above).
                    continue
                ref_name, ref_port = ref.get("name"), ref.get("port")
                if ref_name not in declared:
                    out.append(
                        _find(
                            "route",
                            f"apps/{name}/httproute.yaml: backendRef names service {ref_name!r}, "
                            f"but the release declares {sorted(declared)}",
                        )
                    )
                elif ref_port is None:
                    out.append(
                        _find(
                            "route",
                            f"apps/{name}/httproute.yaml: backendRef {ref_name!r} has no port, "
                            f"but that service exposes {sorted(declared[ref_name])}",
                        )
                    )
                elif isinstance(ref_port, int) and ref_port not in declared[ref_name]:
                    out.append(
                        _find(
                            "route",
                            f"apps/{name}/httproute.yaml: backendRef {ref_name!r} uses port "
                            f"{ref_port}, but that service exposes {sorted(declared[ref_name])}",
                        )
                    )
    return out


# ------------------------------------- 13. VIP ownership (ADR-0010)
# ADR-0010 requires every VIP in the pool to have exactly one owner and to be
# written down in ONE place, and the incident behind it was a STALE ADDRESS LEFT
# IN A COMMENT after the address had moved — which made an operator misread their
# own cluster. That failure mode is invisible to every other check here, because
# prose was never parsed and nothing compared an address against a declared one.
#
# The table now exists twice in the pool file, deliberately:
#   - the comment block, which humans read;
#   - the `home-ops.example.com/vip-ownership` annotation, which this check reads.
# Both live in ippool.yaml so "the pool file is the one place" stays literally
# true (AC1), and this check keeps them agreeing so the human copy cannot go
# stale in silence. A separate ConfigMap was tried first and rejected: it would
# have been an APPLYABLE manifest outside the pool file carrying VIP literals,
# which is what AC1 forbids, and a second place to edit.
#
# THREE things are asserted, and the third is the one that catches the original
# incident:
#   1. the comment table and the annotation list the same addresses and owners
#   2. every VIP literal in any applyable manifest is a DECLARED address
#   3. every VIP literal appearing in a COMMENT (outside the pool file) is either
#      declared or explicitly marked as illustrative — a comment naming an
#      address that is not in the table is how the last outage of confidence
#      happened
VIP_TABLE_ANNOTATION = "home-ops.example.com/vip-ownership"
# Scope: ADR-0010 governs the LOADBALANCER POOL, not every address on the LAN.
# The pool's own start/stop bound what counts as a VIP, so the router (.1), the
# nodes (.10-.12), kubePrism (.20) and the TrueNAS box (.163) are correctly out
# of scope — an earlier revision flagged all of those by scanning for any
# 192.168.9.x, which is not what the ADR is about.
#
# Bounds are read FROM the blocks, with no hardcoded fallback. The first version
# seeded pool_lo/pool_hi with 64/79 and min/max'd the real values against them,
# which silently pinned the range: the pool could never shrink, and a malformed
# or absent blocks list fell back to a guess instead of failing. Every other
# check in this file reports malformed input rather than inventing a default.
POOL_PREFIX = "192.168.9."
# Comment rows are written as `#   .67  Service VIP  lancache  ...` — a LEADING
# dot. Matching a bare `\.(\d+)` anywhere in a comment also matched the `.168`
# inside `192.168.x` and the `.9` inside `192.168.9`, inventing addresses that
# appear nowhere; anchor on the row shape instead. The optional range form
# (`#   .69-.79  free`) is matched separately so the bounds row is recognised as
# a marker rather than a claim about every address in it.
COMMENT_ROW_RE = re.compile(r"^\s*#\s*\.(\d{1,3})\s+(?:-\s*\.?(\d{1,3})\s+)?(.*)$")
# `#   .66  Service VIP  syncthing-p2p  L4 name syncthing-p2p.example.com` — the owner
# is a POSITIONAL column: after the kind ("Edge VIP" / "Service VIP"), before the
# free-text note. A containment test is too loose — renaming the owner to
# `someone-else` still leaves `syncthing-p2p` in the note, so the row would look
# consistent (verified: that exact mutation passed).
COMMENT_OWNER_RE = re.compile(r"^(\S+ VIP)\s+(\S+)\b")


def pool_bounds(snap: Snapshot) -> tuple[list[tuple[int, int]], list[Finding]]:
    out: list[Finding] = []
    pool_doc = snap.first_doc(snap.abs(POOL))
    # The pool document's shape is check 13's (it is the only reader of ippool.yaml's own
    # fields): `spec: 7` reached `.get` on an int, and a `blocks` list in another shape keeps
    # the old sentence below, which already says what an absent one costs.
    spec = _read_level(
        out,
        "vip",
        POOL,
        "spec",
        pool_doc.get("spec"),
        dict,
        "the pool's own address blocks cannot be read, so nothing on this file is bounded or "
        "weighed here",
    )
    if spec is None:
        return [], out
    block_list = spec.get("blocks")
    if not isinstance(block_list, list) or not block_list:
        out.append(_find("vip", f"{POOL}: spec.blocks is missing or empty — cannot bound the pool"))
    bounds: list[tuple[int, int]] = []
    for block in block_list if isinstance(block_list, list) else []:
        if not (isinstance(block, dict) and "start" in block and "stop" in block):
            out.append(_find("vip", f"{POOL}: block {block!r} is not a mapping with start/stop"))
            continue
        try:
            bounds.append(
                (
                    int(str(block["start"]).rsplit(".", 1)[1]),
                    int(str(block["stop"]).rsplit(".", 1)[1]),
                )
            )
        except (ValueError, IndexError):
            out.append(_find("vip", f"{POOL}: block {block!r} has non-numeric start/stop"))
    return bounds, out


def vip_ownership(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    bounds, bounds_findings = pool_bounds(snap)
    out.extend(bounds_findings)

    def in_pool(addr: str) -> bool:
        """True when addr is one of the pool's own addresses (a VIP)."""
        if not addr.startswith(POOL_PREFIX):
            return False
        try:
            last = int(addr[len(POOL_PREFIX) :])
        except ValueError:
            return False
        return any(lo <= last <= hi for lo, hi in bounds)

    pool_doc = snap.first_doc(snap.abs(POOL))
    pool_rows: list[dict] = []
    # Addresses whose `consumers` list is unreadable: the row is not a complete statement of
    # ownership, so no file is accused of using that address without belonging to it.
    unreadable_consumers: set[str] = set()
    # The ownership table is an ANNOTATION, so the two levels above it are shapes a YAML file
    # can put something else in and this check's to name: `metadata: 7` reached `.get` on an
    # int, and a `metadata` or `annotations` nobody can read leaves no table — which is not
    # the same fact as a file that declares none, so each is named before this check declines.
    metadata = _read_level(
        out,
        "vip",
        POOL,
        "metadata",
        pool_doc.get("metadata"),
        dict,
        "the annotations that carry the ownership table cannot be read, so no address is "
        "weighed against it here",
    )
    if metadata is None:
        return out
    annot = _read_level(
        out,
        "vip",
        POOL,
        "metadata.annotations",
        metadata.get("annotations"),
        dict,
        "the annotations that carry the ownership table cannot be read, so no address is "
        "weighed against it here",
    )
    if annot is None:
        return out
    raw_table = annot.get(VIP_TABLE_ANNOTATION)
    if not isinstance(raw_table, str):
        out.append(
            _find(
                "vip",
                f"{POOL}: missing the {VIP_TABLE_ANNOTATION} annotation — the ownership table "
                f"must exist as data for this check to read (ADR-0010)",
            )
        )
        return out
    try:
        parsed = yaml.safe_load(raw_table)
    except yaml.YAMLError as err:
        out.append(_find("vip", f"{POOL}: {VIP_TABLE_ANNOTATION} is not valid YAML: {err}"))
        parsed = None
    if not isinstance(parsed, list):
        out.append(_find("vip", f"{POOL}: {VIP_TABLE_ANNOTATION} must be a list of rows"))
        parsed = []
    for row in parsed:
        if not isinstance(row, dict) or not isinstance(row.get("address"), str):
            out.append(_find("vip", f"{POOL}: table row is not a mapping with an `address`: {row!r}"))
            continue
        # `consumers` is the row's second half of ownership, and it is read ONCE below as a
        # list of paths. A row that writes it as anything else used to be filtered out in
        # silence, which then accused a consumer file of using an address that is not its own
        # — so the shape is named here and that address's ownership comparison is declined.
        consumers = row.get("consumers")
        if consumers is not None and not isinstance(consumers, list):
            out.append(
                _find(
                    "vip",
                    _unreadable_shape(
                        POOL,
                        f"row {row['address']}: consumers",
                        consumers,
                        "a list",
                        "the files that may use this address cannot be read, so which of them "
                        "owns it is not weighed here",
                    ),
                )
            )
            unreadable_consumers.add(row["address"])
        pool_rows.append(row)
    declared = {r["address"]: r for r in pool_rows}
    if len(declared) != len(pool_rows):
        dupes = sorted(a for a in declared if [r["address"] for r in pool_rows].count(a) > 1)
        out.append(_find("vip", f"{POOL}: address declared more than once in the table: {dupes}"))
    for addr in sorted(a for a in declared if not in_pool(a)):
        out.append(
            _find(
                "vip",
                f"{POOL}: table declares {addr}, outside the pool range(s) {bounds} — not a VIP "
                f"the pool can hand out",
            )
        )

    # (1) the human comment table must agree with the data table on BOTH the
    # address and the owner, so the readable copy cannot drift from the enforced
    # one. Comparing addresses alone (the first version) let an owner change
    # slip through while the check still claimed to verify owners.
    comment_rows: dict[str, str] = {}
    for line in snap.read_text(snap.abs(POOL)).splitlines():
        m = COMMENT_ROW_RE.match(line)
        if m:
            comment_rows[f"{POOL_PREFIX}{m.group(1)}"] = m.group(3).strip()
    # Rows whose text marks a free range are markers, not claims about owners.
    free_rows = {a for a, txt in comment_rows.items() if "free" in txt.lower()}
    for addr in sorted(set(comment_rows) - set(declared) - free_rows):
        out.append(
            _find(
                "vip",
                f"{POOL}: the comment table names {addr}, which is not in the "
                f"{VIP_TABLE_ANNOTATION} data table ({sorted(declared)})",
            )
        )
    for addr in sorted(set(declared) - set(comment_rows)):
        out.append(
            _find(
                "vip",
                f"{POOL}: the {VIP_TABLE_ANNOTATION} table declares {addr}, which the comment "
                f"table above it does not render — the two must agree",
            )
        )
    for addr in sorted(set(declared) & set(comment_rows) - free_rows):
        row = declared[addr]
        owner = row.get("owner")
        m = COMMENT_OWNER_RE.match(comment_rows[addr])
        if not m:
            out.append(
                _find(
                    "vip",
                    f"{POOL}: comment row for {addr} does not carry a `<kind> VIP  <owner>` "
                    f"column pair: {comment_rows[addr]!r}",
                )
            )
            continue
        c_owner = m.group(2)
        if isinstance(owner, str) and c_owner != owner:
            out.append(
                _find(
                    "vip",
                    f"{POOL}: {addr} is owned by {owner!r} in the data table, but its comment "
                    f"row says {c_owner!r} — the two must agree",
                )
            )

    # (2) and (3): every VIP use elsewhere in the repo, data or comment, must not
    # only be a DECLARED address but one this file is allowed to use. A consumer
    # repointed at another component's (valid!) address is the failure AC4 names,
    # and set-membership alone cannot see it.
    #
    # Markdown is scanned too: the incident this ADR responds to was a stale
    # address in PROSE, and docs are where addresses go stale unnoticed.
    scan_files = snap.manifest_files() + sorted(
        p
        for p in snap.text
        if p not in snap.docs and (p.suffix == ".md" or p == snap.abs("CONTEXT.md"))
    )
    for path in scan_files:
        rel = snap.rel(path)
        if rel == POOL:
            continue
        # Per-ADDRESS ownership, not a union across the table. The first version
        # built one `allowed` set from every row, so every file was permitted for
        # every address and the branch below could never fire (verified: pointing
        # lancache at syncthing's .66 passed).
        allowed_by_addr = {}
        for r in pool_rows:
            # `consumers` is a list of paths in the table's own row schema; a row that writes it
            # as anything else names no consumer, which is a table this check cannot read — so
            # it is skipped rather than iterated (a STRING would arrive one letter per entry).
            consumers = r.get("consumers")
            files = {r.get("pinned_in")} | set(consumers if isinstance(consumers, list) else [])
            allowed_by_addr[r["address"]] = {f for f in files if f}
        for lineno, line in enumerate(snap.read_text(path).splitlines(), 1):
            # Markdown is prose by construction: there is no "data" in a .md file
            # for a VIP to be configured in, so an address there is documentation
            # and only has to be a declared one. (Treating it as data flagged every
            # ADR that explains the scheme, which is the opposite of useful.)
            is_markdown = rel.endswith(".md")
            code = line.split("#", 1)[0]
            found = {a for a in re.findall(r"\b192\.168\.9\.\d{1,3}\b", line) if in_pool(a)}
            for addr in sorted(found):
                # Safe: `declared` is built from `pool_rows`, and every entry of it is a mapping
                # with a string `address` (the loop above reports the rows that are not).
                owner = (declared.get(addr) or {}).get("owner")
                in_comment = is_markdown or not re.search(r"\b192\.168\.9\.\d{1,3}\b", code)
                if addr not in declared:
                    out.append(
                        _find(
                            "vip",
                            f"{rel}:{lineno}: {'comment names' if in_comment else 'uses'} VIP "
                            f"{addr}, which the ownership table ({POOL}) does not declare — "
                            + (
                                "this is how a stale address misleads a reader (ADR-0010)"
                                if in_comment
                                else "declare it or correct it (ADR-0010)"
                            ),
                        )
                    )
                elif not in_comment and rel not in allowed_by_addr.get(addr, set()):
                    # Ownership applies to VALUES, not prose. AC4 is about the pin,
                    # the DNS answer and consumer configuration disagreeing — a
                    # comment or an ADR explaining the scheme is not a
                    # configuration that can disagree, so requiring an ownership
                    # entry for every prose mention would flag the documentation
                    # instead of the drift. Prose is still held to "must be a
                    # declared address", above.
                    if addr in unreadable_consumers:
                        continue  # named at the table: an unread list cannot own a file
                    out.append(
                        _find(
                            "vip",
                            f"{rel}:{lineno}: VIP {addr} is owned by {owner!r} and belongs to "
                            f"{sorted(allowed_by_addr.get(addr, set()))} — this file is not one "
                            f"of its pinned_in/consumers entries (ADR-0010: one owner per "
                            f"address)",
                        )
                    )
    return out


# -------------------------------- 14. Storage class references resolve
# A PVC may name a storage class that does not exist. Kubernetes accepts the
# object — it is structurally perfect — and the claim simply never binds, so the
# workload mounts nothing and no check goes red. Verified: misspelling
# `truenas-nfs-retain` as `truenas-nfs-retian` left this lint reporting success
# and the schema validation reporting the manifest valid.
#
# The classes are DISCOVERED from their definitions (every `kind: StorageClass`
# in the tree), not hardcoded, so renaming a class updates what is accepted
# without touching this check.
#
# The scan walks PARSED documents rather than text, so a storage class named in a
# COMMENT is not mistaken for a reference — the hardlink-substrate template
# mentions `storageClassName` in prose. Payloads consumed via `valuesFrom` ARE
# checked, but by re-parsing the embedded YAML rather than by matching text; see
# the note below.
#
# `""` is a legitimate value, not a typo: it selects the static/no-provisioner
# path, which the hardlink-substrate PV/PVC pair relies on. Empty is skipped by
# construction rather than by a special case.
#
# ConfigMap PAYLOADS consumed as Helm values are checked too. Three HelmReleases
# here read their values from a ConfigMap (`valuesFrom`), so a storageClass
# inside one of those payloads is a real reference that a walk over the
# ConfigMap's own keys cannot see — the reference lives in the embedded YAML
# string, not in a field.
#
# The same silence applies one resource-kind over: a `className` referencing a
# VolumeSnapshotClass that does not exist is equally valid-looking and equally
# unchecked. Verified by typo — renaming the snapshot class in the database
# Cluster's backup spec left this lint green AND kubeconform Valid. That one
# guards the backup path ADR-0013 depends on, so a broken reference means
# recovery points quietly stop being created.
STORAGE_CLASS_KEYS = ("storageClass", "storageClassName")
# `className` is deliberately NOT merged into the tuple above: it is a generic
# name that other CRDs use for unrelated purposes, so it is matched only where the
# schema says it IS a snapshot class — under a `volumeSnapshot` block.
SNAPSHOT_CLASS_KEYS = ("className",)
SNAPSHOT_CLASS_PARENT = "volumeSnapshot"


def storage_refs(node, path="", parent_key="", in_configmap_data=False):
    """Yield (dotted-path, value, kind) for every class reference in a parsed doc.

    `kind` is "storage" or "snapshot" so the caller can check the value against
    the right set of declared classes — a storage class and a snapshot class are
    different resources that happen to share the name `truenas-csi` here.

    `in_configmap_data` suppresses the key match inside a ConfigMap's own `data`:
    those keys are ARBITRARY user content, not Kubernetes fields, so a config that
    happens to use the key `storageClass` is not a claim about storage — verified
    that matching it produced a false "the claim would never bind". Genuine
    references inside a ConfigMap are in the embedded YAML payload, which the
    caller re-parses separately with this flag reset.
    """
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{path}.{k}" if path else str(k)
            if in_configmap_data:
                # Still descend: a payload may be nested, but keys here are user data.
                yield from storage_refs(v, here, str(k), True)
            elif k in STORAGE_CLASS_KEYS and isinstance(v, str) and v:
                yield here, v, "storage"
            elif k in SNAPSHOT_CLASS_KEYS and parent_key == SNAPSHOT_CLASS_PARENT and isinstance(v, str) and v:
                yield here, v, "snapshot"
            else:
                yield from storage_refs(v, here, str(k), False)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            yield from storage_refs(item, f"{path}[{i}]", parent_key, in_configmap_data)


def storage_classes(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    declared: set[str] = set()
    declared_snapshot: set[str] = set()
    for path in snap.manifest_files():
        for doc in snap.docs.get(path, []):
            if not isinstance(doc, dict):
                continue  # the reader's shape finding (lintrepo.shape_report), not this check's
            if doc.get("kind") not in ("StorageClass", "VolumeSnapshotClass"):
                continue
            # `metadata` may be a scalar in a malformed file; guard rather than
            # crash, per this file's exit-1-not-a-traceback contract.
            md = doc.get("metadata")
            name = md.get("name") if isinstance(md, dict) else None
            if isinstance(name, str) and name:
                (declared if doc.get("kind") == "StorageClass" else declared_snapshot).add(name)

    declared_by_kind = {"storage": declared, "snapshot": declared_snapshot}
    label_by_kind = {"storage": "storage class", "snapshot": "VolumeSnapshotClass"}

    # A kind with NO declaration at all is itself a finding, not a reason to skip.
    # The first version guarded every comparison with `if _declared and ...`, so
    # destroying the VolumeSnapshotClass manifest silently DISABLED the check for
    # every className reference (verified: rc=0 with no findings). An empty declared
    # set means either the declaration was removed or is unreadable — both worth
    # failing on, and never a licence to stop checking.
    for kind, decl in declared_by_kind.items():
        if not decl:
            out.append(
                _find(
                    "storage",
                    f"no {label_by_kind[kind]} is declared anywhere in the repo, yet references "
                    f"to one exist — the declaration was removed or is unreadable, so this check "
                    f"cannot validate {label_by_kind[kind]} references",
                )
            )

    for path in snap.manifest_files():
        rel = snap.rel(path)
        # Skip the class definitions themselves; they do not reference one.
        for doc in snap.docs.get(path, []):
            if not isinstance(doc, dict) or doc.get("kind") in ("StorageClass", "VolumeSnapshotClass"):
                continue  # the reader's shape finding, and the class definitions themselves
            # A ConfigMap's `data` holds user content, so its keys are not fields.
            refs = list(storage_refs(doc, in_configmap_data=(doc.get("kind") == "ConfigMap")))
            for where, value, kind in refs:
                decl = declared_by_kind[kind]
                if value not in decl:
                    out.append(
                        _find(
                            "storage",
                            f"{rel}: {where} names {label_by_kind[kind]} {value!r}, which the "
                            f"repo does not declare (declared: {sorted(decl)}) — "
                            + (
                                "the claim would never bind"
                                if kind == "storage"
                                else "recovery points would silently not be created"
                            ),
                        )
                    )
            # A ConfigMap consumed via `valuesFrom` carries Helm values as an embedded
            # YAML STRING, so a reference inside it is invisible to the key walk above.
            # Re-parse those payloads and check them the same way.
            if doc.get("kind") == "ConfigMap":
                data = doc.get("data")
                if data is not None and not isinstance(data, dict):
                    # `data: 7` used to be an `AttributeError` out of the pre-push gate, and
                    # a traceback is not an answer: those VALUES are exactly where a class
                    # reference hides from the key walk, so a `data` nobody can read is a
                    # finding that names the file and the shape, not a silence.
                    out.append(
                        _find(
                            "storage",
                            _unreadable_shape(
                                rel,
                                "data",
                                data,
                                "a mapping",
                                "a ConfigMap's values (where a `valuesFrom` payload carries a "
                                "class reference) cannot be read, so nothing inside this one is "
                                "weighed here",
                            ),
                        )
                    )
                    data = None
                for key, payload in ((data or {}).items()):
                    if not isinstance(payload, str) or not any(
                        k in payload for k in STORAGE_CLASS_KEYS + SNAPSHOT_CLASS_KEYS
                    ):
                        # not a string, or naming no class: no embedded document to read here
                        continue
                    try:
                        embedded = yaml.safe_load(payload)
                    except yaml.YAMLError:
                        continue  # not YAML — the render pass owns that failure
                    for where, value, kind in storage_refs(embedded, f"data.{key}", in_configmap_data=False):
                        decl = declared_by_kind[kind]
                        if value not in decl:
                            out.append(
                                _find(
                                    "storage",
                                    f"{rel}: {where} (a ConfigMap value consumed via valuesFrom) "
                                    f"names {label_by_kind[kind]} {value!r}, which the repo does "
                                    f"not declare (declared: {sorted(decl)})",
                                )
                            )
    return out


# --------------------------------------------------- 16. retired superpowers
# The tombstone (ADR-0028, #234): docs/superpowers/ is where the design docs a
# tool this repo no longer uses were written, and it must not grow. Kept IN
# PLACE rather than moved or deleted because six files outside it reference
# these paths by name — clusters/home/app-registry.yaml,
# clusters/home/hardlink-substrate.yaml, infrastructure/sources/cilium.yaml,
# renovate.json5, docs/research/dscp-egress/03-hath-and-platform.md and
# ADR-0026's body — and because the signal that matters is this check, not the
# directory's name.
#
# Both directions, deliberately. An ADDITION is the failure being prevented; a
# REMOVAL breaks those six references silently, which is the one mistake this
# frozen record can still make for you. A deliberate change edits the tuples
# below, in a commit that says why.
#
# The tombstone's marker line is asserted verbatim (its first prose line), so a
# deleted or gutted README fails here rather than leaving a frozen tree nobody
# explains — a tombstone that scans nothing asserts nothing. (The check numbered
# 15 was the retired-registry tombstone; it left with that subject's last
# artefact in #228, ADR-0026. The number is not reused: docs reference it.)
SUPERPOWERS_DIR = "docs/superpowers"
SUPERPOWERS_TOMBSTONE = f"{SUPERPOWERS_DIR}/README.md"
SUPERPOWERS_MARKER = (
    "**RETIRED** — frozen history. Nothing new is written here; see [ADR-0028](../adr/0028-superpowers-retired.md)."
)
SUPERPOWERS_PLANS = (
    "plans/2026-07-09-app-foundation.md",
    "plans/2026-07-09-storage-foundation.md",
    "plans/2026-07-10-cnpg-iscsi-migration.md",
    "plans/2026-07-16-gitea-secrets-sops.md",
    "plans/2026-07-16-grafana-cnpg-migration.md",
    "plans/2026-07-21-authelia-lldap-backend.md",
    "plans/2026-07-21-flux-notifier.md",
    "plans/2026-08-16-flux-notifier-v2.md",
    "plans/2026-08-22-workload-profile-patch-components.md",
    "plans/2026-08-27-app-registry-resourceset.md",
    "plans/2026-08-28-hardlink-substrate-resourceset.md",
    "plans/2026-08-29-cnpg-role-password-mirror.md",
    "plans/2026-08-29-edge-parentref-component.md",
    "plans/2026-09-08-cnpg-official-image-imagevolume.md",
    "plans/2026-09-09-k8s-1-35-talos-1-14-upgrade.md",
    "plans/2026-09-23-meilisearch-1-54-upgrade.md",
)
SUPERPOWERS_SPECS = (
    "specs/2026-06-26-new-api-deploy-design.md",
    "specs/2026-07-09-app-foundation-design.md",
    "specs/2026-07-09-storage-foundation-design.md",
    "specs/2026-07-10-cnpg-iscsi-migration-design.md",
    "specs/2026-07-11-wave4-media-pipeline-design.md",
    "specs/2026-07-13-glance-configmap-annotations-design.md",
    "specs/2026-07-16-gitea-secrets-sops-design.md",
    "specs/2026-07-16-grafana-cnpg-migration-design.md",
    "specs/2026-07-18-renovate-selfhost-design.md",
    "specs/2026-07-18-talos-disk-read-throttle-design.md",
    "specs/2026-07-21-authelia-lldap-backend-design.md",
    "specs/2026-07-21-flux-bark-notifier-design.md",
    "specs/2026-08-16-flux-notifier-v2-notification-controller-design.md",
    "specs/2026-08-22-workload-profile-patch-components-design.md",
    "specs/2026-08-27-app-registry-resourceset-design.md",
    "specs/2026-08-28-hardlink-substrate-resourceset-design.md",
    "specs/2026-08-29-cnpg-role-password-mirror-design.md",
    "specs/2026-08-29-edge-parentref-component-design.md",
)
SUPERPOWERS_FROZEN = (
    {f"{SUPERPOWERS_DIR}/{p}" for p in SUPERPOWERS_PLANS}
    | {f"{SUPERPOWERS_DIR}/{p}" for p in SUPERPOWERS_SPECS}
    | {SUPERPOWERS_TOMBSTONE}
)


def superpowers(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    # git ls-files already answers repo-root-relative paths (the tuples above are
    # stored the same way, minus the leading directory) — verified, not assumed.
    live = {p for p in snap.tracked if p.startswith(f"{SUPERPOWERS_DIR}/")}
    if not live:
        out.append(
            _find(
                "superpowers",
                f"selector matched ZERO tracked files under {SUPERPOWERS_DIR}/ — the frozen "
                f"record vanished (checked out at the wrong ref?), and a tombstone that guards "
                f"nothing asserts nothing",
            )
        )
        return out
    for path in sorted(live - SUPERPOWERS_FROZEN):
        out.append(
            _find(
                "superpowers",
                f"{path}: the superpowers record is frozen (ADR-0028, #234) — nothing new goes "
                f"here. A design is a GitHub issue (docs/agents/issue-tracker.md), a decision is "
                f"docs/adr/, a domain term is CONTEXT.md",
            )
        )
    for path in sorted(SUPERPOWERS_FROZEN - live):
        out.append(
            _find(
                "superpowers",
                f"{path}: listed in the frozen record but no longer tracked — six files reference "
                f"this tree by path, so a removal is not silent maintenance; a deliberate change "
                f"edits SUPERPOWERS_PLANS/SUPERPOWERS_SPECS in scripts/checks.py (ADR-0028)",
            )
        )
    if SUPERPOWERS_MARKER not in snap.read_text(snap.abs(SUPERPOWERS_TOMBSTONE)):
        out.append(
            _find(
                "superpowers",
                f"{SUPERPOWERS_TOMBSTONE}: the tombstone's marker line is missing — it must read "
                f"verbatim {SUPERPOWERS_MARKER!r} (ADR-0028); a frozen tree with no explanation "
                f"is read as an active one",
            )
        )
    return out


# --------------- 17. direct egress: Terraform node table <-> policy file
# ADR-0032 D6. The address an `egress: direct` pod leaves from is a function of
# its node: one pool address per node in terraform/variables.tf (`egress_ip`,
# D2), one CiliumEgressGatewayPolicy per node in infrastructure/egress-gateway/.
# Neither side can see the other — Terraform renders machine configs, the
# policy file is plain YAML — and the failure this check exists for is SILENT
# in the cluster: a node whose policy is missing raises no event anywhere, its
# gated pods simply match no policy, masquerade to their node IP and are
# PROXIED. Only the canary on that node ever says so, 15 minutes late, so the
# missing-policy direction fails offline, here. The reverse direction guards
# node RETIREMENT (ADR-0032 "what a future reader would otherwise break" 9): a
# policy whose hostname left the node table matches nothing and complains
# about nothing, so deleting a node without deleting its policy would
# otherwise be invisible too.
#
# HOSTNAME NORMALIZATION, one way on purpose: Terraform's map keys are `cp-0`..
# while the policies (and the Nodes themselves — main.tf renders
# `name = "${var.cluster_name}-${each.key}"`) say `home-cp-0`. The keys are
# normalized UP to full hostnames with cluster_name's own default, read from
# the same file — never the policy side DOWN to bare keys, because a policy
# naming a bare `cp-0` must stay a FINDING: its label would match no Node
# in-cluster (the Node's hostname label is `home-cp-0`), which is the silent
# direction again.
#
# The Terraform side is read by `scripts/tfread.py` — an HCL reader, because
# variables.tf is HCL and this file's stdlib+PyYAML posture has no HCL parser. It
# fails LOUD on shape drift: a row it cannot read is a finding, never a silently
# skipped node, and an unreadable table disables the comparison rather than
# comparing against a phantom empty set.
#
# TWO HALVES, as check 18 has, and since #417 they are `egressmodel.read`'s: it reads both
# declarations and reports what each says about its OWN shape (a policy whose document is
# not the shape it reads, a policy with no selectors, two policies on one address, an
# unreadable node table), and it compares them — only when both were read
# (`EgressModel.comparable`). All `egress()` does is hand it the parsed files and phrase
# each `Problem`. The split is #398's, and it exists because the read and the cross-check
# fail differently: "can I judge this at all" and "is it right".
#
# BOUNDED BY THE DECLARATION (#399). The pool the addresses must live in is
# `var.egress_pool` in the same file as the table — read here the way `cluster_name` is,
# so one CIDR serves Terraform's own validation and this check. From it: every
# `egress_ip` must be inside it, no two nodes may declare one address (the table-side
# twin of the policies' ARP-fight finding, which is invisible when a policy is missing),
# the table may not outgrow it, and it must not overlap the Cilium LB pool. All four are
# facts about the DECLARATION, so they live in the read half and are reported whether or
# not the policies could be read.
HOSTNAME_LABEL = "kubernetes.io/hostname"


def _quoted_default_finding(
    text: str,
    name: str,
    *,
    label: str,
    where: str,
    cannot: str,
    empty: str,
    absent: str = "",
) -> tuple[str | None, list[Finding]]:
    """The unquoted value of `variable "<name>"`'s `default`, or None with the findings.

    THE PHRASING HALF: `tfread.quoted_default` answers which obstacle was met, and
    this turns it into the sentence the check reports, under the check's label and
    in the check's own words. It lives here rather than in `tfread` because a label,
    a path and a cost are facts about the CHECK — the reader knows none of them.

    Checks 17 (`cluster_name`, `egress_pool`) and 18 (`zone_name`) each used to carry
    this verbatim — the same four cases, the same judgement on each, 35 lines apart. Two
    copies of one reader drift (one nested the empty case inside the quoted case, the
    other made it an `elif`), so the reading half is `tfread.quoted_default` and the four
    sentences are stated once, here. `empty` describes what an empty value DOES to the
    caller's judgement — the caller returns no value at all, so nothing downstream runs:

        absent block       `absent` when given, else `cannot` — a check may name the
                           thing the block carried rather than what it computed from
                           it (check 18 names the `${var.zone_name}` every exception
                           entry is written with)
        unbalanced braces  `cannot` — a half-read block is no block
        default not a      the same clause, with the value as written
        quoted string
        empty default      `empty` says what an empty value would do to the check's
                           output (check 17: hostnames with a bare `-` glued on;
                           check 18: every hostname a bare `.` suffix)

    `label` and `where` are the finding's label and the file the message names, so
    each check keeps reporting under its own label (`egress`, `edge`) and in its own
    words. A caller that gets a value gets NO findings; one that gets None gets
    exactly one, and declines to compute anything further — which both already did.
    """
    read = tfread.quoted_default(text, name)
    if read.reason is tfread.Reason.ABSENT:
        return None, [_find(label, f"{where}: no `variable \"{name}\"` block — {absent or cannot}")]
    if read.reason is tfread.Reason.EMPTY:
        return None, [_find(label, f"{where}: {name}'s default is empty — {empty}")]
    if not read.ok:
        # UNBALANCED, or a default that is not a quoted string (the fragment says
        # which) — one clause, as both have always been reported.
        return None, [
            _find(label, f"{where}: {name}'s default is {read.detail}, not a quoted string — {cannot}")
            if read.reason is tfread.Reason.UNRECOGNISED
            else _find(label, f"{where}: `variable \"{name}\"` braces do not balance — {cannot}")
        ]
    return read.value, []


# The Egress Model is `scripts/egressmodel.py`: pure HCL/CIDR/policy reading and
# comparison with no Snapshot, no Finding, and no check-13 `POOL_PREFIX` coupling.
# Check 17 stays a thin Snapshot adapter + wording table below, matching `cfmodel`
# and `autheliamodel`.
_VAR_CANNOT = {
    "cluster_name": "check 17 cannot turn node keys into hostnames",
    "egress_pool": "check 17 cannot bound the node table's egress_ip addresses",
    "nodes": "refusing to compare a half-read node table",
}


def _lb_ranges(snap: Snapshot) -> list[tuple[str, str]]:
    """Load-balancer pool `(start, stop)` IP strings from `ippool.yaml`."""
    pool_doc = snap.first_doc(snap.abs(POOL))
    spec = pool_doc.get("spec") if isinstance(pool_doc, dict) else None
    blocks = spec.get("blocks") if isinstance(spec, dict) else None
    if not isinstance(blocks, list):
        return []
    return [
        (str(block["start"]), str(block["stop"]))
        for block in blocks
        if isinstance(block, dict) and "start" in block and "stop" in block
    ]


def _egress_message(p: egressmodel.Problem) -> str:
    """The sentence for one `egressmodel.Problem`. File names and wording live here."""
    r = p.reason
    if r is egressmodel.Reason.VAR_ABSENT:
        if p.where == "egress_pool":
            return (
                f"{TF_VARIABLES}: no `variable \"egress_pool\"` block — the direct-egress "
                f"pool itself is gone, so nothing bounds the node table (ADR-0032 D2)"
            )
        if p.where == "nodes":
            return (
                f"{TF_VARIABLES}: no `variable \"nodes\"` block — the direct-pool node table "
                f"itself is gone (ADR-0032 D2)"
            )
        return f"{TF_VARIABLES}: no `variable \"{p.where}\"` block — {_VAR_CANNOT[p.where]}"
    if r is egressmodel.Reason.VAR_EMPTY:
        if p.where == "cluster_name":
            return (
                f"{TF_VARIABLES}: cluster_name's default is empty — node hostnames would be "
                f"keys with a bare `-` glued on, which no Node answers to"
            )
        if p.where == "egress_pool":
            return (
                f"{TF_VARIABLES}: egress_pool's default is empty — every address in the table "
                f"would then be unjudged, not in bounds"
            )
        return (
            f"{TF_VARIABLES}: nodes default: ZERO node rows readable — refusing to compare "
            f"against what would look like an empty table"
        )
    if r is egressmodel.Reason.VAR_UNBALANCED:
        if p.where == "nodes" and p.met and p.met[0] != 'variable "nodes"':
            return (
                f"{TF_VARIABLES}: nodes {p.met[0]} braces do not balance — refusing to "
                f"compare a half-read table"
            )
        return f"{TF_VARIABLES}: `variable \"{p.where}\"` braces do not balance — {_VAR_CANNOT[p.where]}"
    if r is egressmodel.Reason.VAR_UNRECOGNISED:
        if p.where == "nodes":
            return f"{TF_VARIABLES}: nodes default: {p.met[0]} — fix the shape or teach check 17"
        return (
            f"{TF_VARIABLES}: {p.where}'s default is {p.met[0]}, not a quoted string — "
            f"{_VAR_CANNOT[p.where]}"
        )
    if r is egressmodel.Reason.POOL_NOT_CIDR:
        return (
            f"{TF_VARIABLES}: egress_pool is {p.met[0]!r}, not a CIDR block — check 17 "
            f"cannot bound the node table"
        )
    if r is egressmodel.Reason.POOL_NOT_IPV4:
        return (
            f"{TF_VARIABLES}: egress_pool is {p.met[0]!r}, not an IPv4 CIDR block — "
            f"the node table's egress_ip addresses are IPv4, so check 17 cannot bound them"
        )
    if r is egressmodel.Reason.POOL_NOT_NETWORK_ADDRESS:
        return (
            f"{TF_VARIABLES}: egress_pool is {p.met[0]!r}, which is not a network address "
            f"— its network is {p.met[1]}, and that is the one check 17 bounds the table by"
        )
    if r is egressmodel.Reason.POOL_OVERLAPS_LB:
        pool_s, first_s, last_s = p.met
        fp, _, fo = first_s.rpartition(".")
        lp, _, lo = last_s.rpartition(".")
        lb_range = f".{fo}–.{lo}" if fp == lp else f"{first_s}–{last_s}"
        return (
            f"{TF_VARIABLES}: egress_pool {pool_s} overlaps the Cilium load-balancer "
            f"pool {lb_range} ({POOL}) — one address cannot be both a node's SNAT "
            f"source and a service VIP (ADR-0010, ADR-0032); the two pools have to "
            f"stay disjoint"
        )
    if r is egressmodel.Reason.POOL_CAPACITY_EXCEEDED:
        count, num_addrs, pool_s = p.met
        plural = "" if num_addrs == "1" else "es"
        return (
            f"{TF_VARIABLES}: {count} nodes but `egress_pool` holds "
            f"{num_addrs} address{plural} ({pool_s}) — a node beyond the pool has "
            f"nowhere to get an `egress_ip`, and every node is meant to carry one "
            f"(ADR-0032 D2): widen the pool, or retire a node"
        )
    if r is egressmodel.Reason.NODE_DUPLICATE_IP:
        first_host, host, value = p.met
        return (
            f"{TF_VARIABLES}: {first_host} and {host} both declare egress_ip {value} — "
            f"one address, one node (ADR-0032 D2); two nodes announcing one address on "
            f"this segment is an ARP fight, and which of them the router sees is "
            f"whichever spoke last"
        )
    if r is egressmodel.Reason.NODE_IP_INVALID:
        return (
            f"{TF_VARIABLES}: node {p.where}: egress_ip {p.met[0]!r} is not an IP address — "
            f"check 17 cannot place it in the pool {p.met[1]}"
        )
    if r is egressmodel.Reason.NODE_IP_OUTSIDE_POOL:
        return (
            f"{TF_VARIABLES}: node {p.where} has egress_ip {p.met[0]}, outside the pool "
            f"{p.met[1]} declared by `egress_pool` — the router's direct rule covers only "
            f"that pool, so traffic from this address is PROXIED, not direct: the "
            f"silent leak ADR-0032 D5 exists to prevent"
        )
    if r is egressmodel.Reason.NO_POLICY_FILES:
        return (
            f"{EGRESS_POLICY_DIR}/ holds no *.yaml or *.yml — the per-node direct-egress "
            f"policies are gone (ADR-0032 D1)"
        )
    if r is egressmodel.Reason.POLICY_NAME_SHAPE_UNMODELLED:
        field, met_type, want = p.met
        return (
            f"{p.where}: `{field}` is {met_type}, not {want} — the name this policy is "
            f"reported under cannot be read, so it is quoted by document number here"
        )
    if r is egressmodel.Reason.POLICY_SHAPE_UNMODELLED:
        field, met_type, want = p.met
        return (
            f"{p.where}: `{field}` is {met_type}, not {want} — the fields inside it cannot be "
            f"read, so which node this policy gates and which address it egresses through are "
            f"not weighed here"
        )
    if r is egressmodel.Reason.POLICY_NO_SELECTORS:
        return f"{p.where}: policy {p.met[0]}: spec.selectors is empty — it gates nothing"
    if r is egressmodel.Reason.POLICY_SELECTOR_MISSING_HOST:
        return (
            f"{p.where}: policy {p.met[0]}: a selectors[].nodeSelector names no "
            f"{HOSTNAME_LABEL} — check 17 cannot read which node it gates"
        )
    if r is egressmodel.Reason.POLICY_GATEWAY_MISSING_HOST:
        return (
            f"{p.where}: policy {p.met[0]}: egressGateway.nodeSelector names no "
            f"{HOSTNAME_LABEL} — check 17 cannot read its gateway node"
        )
    if r is egressmodel.Reason.POLICY_MISSING_IP:
        return (
            f"{p.where}: policy {p.met[0]}: egressGateway.egressIP is missing or empty — "
            f"an address-less policy SNATs to nothing"
        )
    if r is egressmodel.Reason.POLICY_SELECTOR_MISMATCH:
        pname, gw_host, *sane_src = p.met
        return (
            f"{p.where}: policy {pname}: gates pods on {sane_src} but egresses through "
            f"gateway node {gw_host!r} — the selectors must name exactly ONE hostname, "
            f"the gateway's own (ADR-0032 D1); the gateway node does not own the other "
            f"nodes' egressIPs, so Cilium DROPS the traffic"
        )
    if r is egressmodel.Reason.POLICY_DUPLICATE_HOST:
        names = list(p.met)
        return (
            f"{EGRESS_POLICY_DIR}: hostname {p.where!r} is named by {len(names)} policies "
            f"({names}) — an endpoint would match two and Cilium's choice between them is "
            f"undefined"
        )
    if r is egressmodel.Reason.POLICY_DUPLICATE_IP:
        return (
            f"{EGRESS_POLICY_DIR}: egressIP {p.where} is claimed by policies for "
            f"{list(p.met)} — one address, one node (ADR-0032 D2); two nodes "
            f"announcing one address on this segment is an ARP fight"
        )
    if r is egressmodel.Reason.NODE_IP_UNQUOTED:
        return (
            f"{TF_VARIABLES}: node {p.where!r}: egress_ip is {p.met[0]!r}, not a quoted "
            f"string — check 17 cannot read it"
        )
    if r is egressmodel.Reason.NODE_IP_EMPTY:
        return (
            f"{TF_VARIABLES}: node {p.where} declares an EMPTY egress_ip — every node "
            f"carries one pool address (ADR-0032 D2); add egress_ip or the node's "
            f"gated pods are silently proxied"
        )
    if r is egressmodel.Reason.NODE_MISSING_POLICY:
        return (
            f"{TF_VARIABLES}: {p.where} declares egress_ip {p.met[0]} but no "
            f"CiliumEgressGatewayPolicy in {EGRESS_POLICY_DIR}/ names {p.where} — its "
            f"gated pods match no policy, masquerade to their node IP and are "
            f"PROXIED, and nothing in the cluster goes red (ADR-0032 D6); the canary "
            f"would only say so a quarter of an hour late"
        )
    if r is egressmodel.Reason.NODE_POLICY_IP_MISMATCH:
        tip, row_name, row_ip = p.met
        return (
            f"egress mismatch for {p.where}: the node table ({TF_VARIABLES}) says "
            f"{tip}, policy {row_name} says {row_ip} — one address, one node "
            f"(ADR-0032 D2)"
        )
    if r is egressmodel.Reason.ORPHAN_POLICY:
        pname, host = p.met
        return (
            f"{EGRESS_POLICY_DIR}: policy {pname} names hostname "
            f"{host}, which is not in the node table ({TF_VARIABLES}) — the orphan's "
            f"selectors match nothing and nothing in the cluster says so; delete a retired "
            f"node's policy in the same change (ADR-0032, trap 9)"
        )
    raise AssertionError(r)  # unreachable: every Reason has a sentence here


def egress(snap: Snapshot) -> list[Finding]:
    """Check 17: adapt Snapshot to `egressmodel` and phrase every Problem.

    A policy DOCUMENT's own shape is the model's `POLICY_SHAPE_UNMODELLED` (this check is the
    only reader of `infrastructure/egress-gateway/`), and it is the one shape that also says
    what the comparison may not do: `model.policies_readable` follows the document, never a
    policy's NAME, so an unreadable `metadata` costs the name it would have been reported
    under and leaves every sibling's duplicate-host and duplicate-address finding weighed.
    """
    policy_files = [(snap.rel(pf), snap.docs.get(pf, [])) for pf in snap.files_under(EGRESS_POLICY_DIR)]
    model = egressmodel.read(
        snap.read_text(snap.abs(TF_VARIABLES)),
        policy_files,
        lb_ranges=_lb_ranges(snap),
    )
    return [_find("egress", _egress_message(p)) for p in model.problems]


# ---------- 18. Gate Classes, the Cloudflare side (#333): sets <-> rows/routes
# ADR-0020 (as amended 2026-10-30). The Gate Class decides TWO Cloudflare
# surfaces, and both are DERIVED from this repo's rows and routes:
#   gated_hosts       the Access applications            (access.tf)   gated | sso
#   bypass_host_list  the zone WAF's challenge skip      (waf.tf)      native | machine
# Two derivations, opposite polarity on purpose: `sso` still authenticates at
# the edge, `native`/`machine` cannot answer a browser gate at all.
#
# The Authelia half of the same field is compared to the rows on every run
# (check 4b). This one was not — and the probed failure (#333) is exactly that
# silence: the pivot's `flux-webhook` row carries `edge: machine`, which is what
# keeps GitHub's webhook POST out of the zone's geo challenge. Change it to
# `edge: machin` and the gate stayed GREEN. The row then classifies nothing,
# Terraform's native/machine filter stops matching it, `gated_hosts` is the
# COMPLEMENT of that filter so the name MOVES into the Access applications, and
# the next `terraform apply` both hides the receiver behind a browser login and
# puts the geo challenge back in front of a client that cannot answer either.
# It reads as an outage, not as a config error.
#
# WHAT THIS CHECK NO LONGER SAYS, and why. #333 was written before #331's row
# schema landed, so it validated the pivot's `edge:` itself — a second finding for a
# typo check 1b already reports, in both ResourceSets, from one `value_problems`
# entry. That duplication is gone: the vocabulary judgement (and the Cloudflare
# consequence sentence that belongs with it) is check 1b's, stated once where the
# type of the field is stated. What is left here is what only this check can do —
# comparing the two sets Terraform DERIVES with the rows and routes — and a row
# whose class is out of the four is simply one this derivation declines to place.
#
# THE DECISION: this check READS the Terraform root; it does not execute it.
# `terraform plan`/`validate` would be the real answer and cannot be this one —
# the root needs `CLOUDFLARE_API_TOKEN` (terraform/cloudflare/secrets.sops.yaml,
# decrypted only by `mise run tf-cloudflare-apply`), a state lock in R2 and a
# network. This assertion has to fail in a pre-push hook on a laptop, offline,
# in the same ~minute as every other check, so it parses the two files that
# carry the derivation (`locals.tf`, `variables.tf`) and models what they
# compute. What that costs is stated where it is paid, and since #404 it is paid
# in two modules: `scripts/cfmodel.py` reads the `locals` block and answers what
# the file says Terraform enforces on each Cloudflare surface (placement, or the
# reason it cannot place a name), and `scripts/tfread.py` is still the one HCL
# tokeniser under it — the same reader check 17 uses, extended upward because a
# `locals` block is not a flat map of scalars (`locals_body`/`locals_attrs`/
# `value_end` are the same scan, one level deeper). The reconstruction ASSERTS the
# inputs the HCL reads (`cfmodel.INPUTS`) instead of trusting them: a root that
# stops reading the rows, or the routes, is a finding rather than a comparison
# against a derivation that no longer exists.
#
# WHAT IS COMPARED, and what each direction means:
#   * per hostname, what Terraform would enforce (`gated`? `skip`?) against what
#     the rows say should be enforced. Both directions of both surfaces:
#       gated forward   an Access application in front of a name no row
#                       classifies gated/sso — a browser gate on a name that
#                       never asked for one;
#       gated reverse   a `gated`/`sso` name left EDGE-OPEN, which is the
#                       polarity ADR-0020 inverted, back;
#       skip forward    a WAF exemption no native/machine row accounts for —
#                       the retired hand-kept allowlist's disease;
#       skip reverse    the challenge left on a native/machine name, which IS
#                       the 2026-10-30 outage (measured: every GitHub delivery
#                       `403` with `Cf-Mitigated: challenge`).
#   * the two hand-written exception sets are INPUTS, not drift (CONTEXT.md
#     "Gate Class"): `router-ssh` is a non-HTTP tunnel origin, `geodata` an R2
#     custom domain, and no derivation can reach either. So a name added there
#     with no route is legitimate and this check says nothing about it. What is
#     NOT legitimate: a name that contradicts a row the repo already classifies
#     (`spine` is `sso`, so exempting it from the WAF is a second opinion), a
#     name outside the zone (a typo that exempts nothing), a wildcard (that is
#     the retired wildcard gate), and a hostname typed straight into a DERIVED
#     set — `gated_hosts`/`bypass_host_list` are composed of references, so a
#     literal there is the per-name allowlist coming back.
#
# LABEL `edge`, not a new one: the Gate Class is what all of this is about, and
# `[edge]` is already the label a reader branches on for it (check 4b, the
# SecurityPolicy's own `[gate]`, the Edge ParentRef). The hostname is what the message leads
# with, because a set comparison is about names.
TF_CLOUDFLARE = "terraform/cloudflare"
TF_CLOUDFLARE_LOCALS = f"{TF_CLOUDFLARE}/locals.tf"
TF_CLOUDFLARE_VARIABLES = f"{TF_CLOUDFLARE}/variables.tf"

# The two hand-written exception sets, each paired with the ONE Cloudflare surface it
# feeds (locals.tf). Legitimate because a non-HTTP tunnel origin and an R2 custom domain
# have no HTTPRoute, hence no App Registry row, hence no derivation that could reach them.
# The PHRASE stays here rather than in the model because it names a file (`access.tf`,
# `waf.tf`) and the model may not.
EXCEPTION_SURFACE = {
    "extra_gated_hosts": "the Access applications in access.tf",
    "extra_bypass_hosts": "the zone WAF skip rule in waf.tf",
}

# Names Terraform ENFORCES, all of them derived, each with the phrase its literal-member
# finding uses. A hostname literal in one of these expressions is a hand-written member of
# a derived set. `bypass_hosts` and `bypass_host_list` feed ONE Cloudflare surface but are
# two expressions, so the phrase is per attribute: a literal in the intermediate and a
# literal on the rendered rule are different repairs.
DERIVED_SURFACE = {
    "bypass_hosts": "the route-derived half of the WAF skip",
    "bypass_host_list": "the zone WAF skip rule in waf.tf",
    "gated_hosts": "the Access applications in access.tf",
}

# The shape each enforced set must have, quoted VERBATIM inside the unmodelled-shape
# finding. It is the one thing about the derivation that stays here (#404): the reader
# that decides "not modelled" is `scripts/cfmodel.py`, but the sentence a reader is told
# to match is report text, and report text is this check's.
TF_MODELLED_SHAPE = {
    "bypass_hosts": (
        "`toset(flatten([for owner, hosts in local.all_route_hosts : hosts if "
        'contains(["native", "machine"], lookup(local.gate_class, owner, ""))]))`'
    ),
    "gated_hosts": (
        "`setunion(toset(flatten([for owner, hosts in local.all_route_hosts : hosts if "
        '!contains(["native", "machine"], lookup(local.gate_class, owner, ""))])), '
        "local.extra_gated_hosts)`"
    ),
    "bypass_host_list": (
        "`sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))`"
    ),
}

# A model that could not read the block at all answers this — and the check returns on it
# rather than comparing, exactly as it always has: a row-side finding under an unreadable
# `locals.tf` would read as a second repair for one cause.
_BLOCK_REASONS = (
    cfmodel.Reason.NO_LOCALS_BLOCK,
    cfmodel.Reason.UNBALANCED_LOCALS,
    cfmodel.Reason.UNREADABLE_LOCALS_BODY,
)


def _cf_message(p: cfmodel.Problem, zone: str | None) -> str:
    """The sentence for one `cfmodel.Problem`. Wording, file names and label are OURS.

    Sixteen reasons, sixteen sentences, one function — so a reader of a finding can find
    the sentence that produced it without opening the model, and the two can change for
    different reasons. `met` is the model's token (raw, unquoted); how it is quoted here
    is a decision about the sentence, which is why it is made here.
    """
    at = TF_CLOUDFLARE_LOCALS
    quotes = ", ".join(repr(token) for token in p.met)
    if p.reason is cfmodel.Reason.NO_LOCALS_BLOCK:
        return (
            f"{at}: no `locals {{ ... }}` block — the Gate Class derivation "
            f"(both Cloudflare surfaces, ADR-0020) is not in this file any more, so there is "
            f"nothing to compare the rows against"
        )
    if p.reason is cfmodel.Reason.UNBALANCED_LOCALS:
        return (
            f"{at}: the `locals` block's braces do not balance — refusing to "
            f"compare against a half-read derivation"
        )
    if p.reason is cfmodel.Reason.UNREADABLE_LOCALS_BODY:
        return (
            f"{at}: the `locals` body is not a shape this reader can "
            f"attribute — fix the shape or teach check 18 (the reader is check 17's, one "
            f"level up: it accepts multi-line expressions, not heredocs)"
        )
    if p.reason is cfmodel.Reason.INPUT_ABSENT:
        return (
            f"{at}: the locals block declares no `{p.where}` — check 18 "
            f"reconstructs the Gate Class derivation from these names, so one going away "
            f"silently disables the comparison"
        )
    if p.reason is cfmodel.Reason.INPUT_DROPPED:
        return (
            f"{at}: `{p.where}` no longer names {list(p.met)} — check 18 models "
            f"this derivation, and a root that stopped reading that input would make the "
            f"comparison describe a derivation that no longer exists (teach the check the "
            f"new shape rather than leaving the old one green)"
        )
    if p.reason is cfmodel.Reason.DANGLING_LOCAL:
        return (
            f"{at}: `{p.where}` reads local.{p.met[0]}, which this block "
            f"does not declare — `terraform plan` fails on it, and the hostname set "
            f"it feeds is unknowable offline"
        )
    if p.reason is cfmodel.Reason.EXCEPTION_SET_ABSENT:
        return (
            f"{at}: no `{p.where}` — the hand-written exception set "
            f"{EXCEPTION_SURFACE[p.where]} is fed by is gone, so every name no derivation can reach (the "
            f"non-HTTP tunnel origin, the R2 custom domain — CONTEXT.md \"Gate Class\") "
            f"silently loses its exemption"
        )
    if p.reason is cfmodel.Reason.EXCEPTION_MEMBER_UNRESOLVED:
        return (
            f"{at}: {p.where} names {p.met[0]!r}, which check 18 cannot "
            f"resolve — only ${{var.zone_name}} is expanded (from its default in "
            f"{TF_CLOUDFLARE_VARIABLES}), so this entry's hostname is unknowable and "
            f"the comparison would silently omit it"
        )
    if p.reason is cfmodel.Reason.EXCEPTION_MEMBER_WILDCARD:
        return (
            f"{at}: {p.where} contains the wildcard {p.met[0]!r} — that "
            f"exempts every name in the zone, which is the wildcard gate ADR-0020 "
            f"retired (it also caught Cloudflare-edge names this repo cannot "
            f"classify). Name the origins individually"
        )
    if p.reason is cfmodel.Reason.EXCEPTION_MEMBER_OUTSIDE_ZONE:
        return (
            f"{at}: {p.where} contains {p.met[0]!r}, which is not a "
            f"hostname in {zone} — the tunnel serves no such name, so the entry "
            f"exempts nothing and only a plan diff would ever say so"
        )
    if p.reason is cfmodel.Reason.EXCEPTION_SHAPE_UNMODELLED:
        return (
            f"{at}: `{p.where}` — this shape is not modelled: check 18 reads an "
            f"exception set as `toset([\"<name>.${{var.zone_name}}\", …])` and nothing "
            f"else, and this expression also has {quotes}, whose members it cannot see "
            f"(a variable default is never compared against a row, a `local.` is a "
            f"derivation). The set is NOT compared, on purpose: reading the literals "
            f"beside it as if they were the whole set is how a hand-written exemption of "
            f"a row's own hostname went green (#333 review). Inline the names, or teach "
            f"check 18 the new shape"
        )
    if p.reason is cfmodel.Reason.DERIVED_MEMBER_UNRESOLVED:
        return (
            f"{at}: `{p.where}` names {p.met[0]!r}, which check 18 cannot "
            f"resolve — a set whose member is unknowable is not compared, so it is "
            f"reported rather than skipped"
        )
    if p.reason is cfmodel.Reason.DERIVED_MEMBER_LITERAL:
        return (
            f"{at}: `{p.where}` ({DERIVED_SURFACE[p.where]}) names {p.met[0]} LITERALLY, so "
            f"Terraform enforces a name the rows do not derive — that set is built from "
            f"references (the rows, the routes, the two extra_* sets), and a hand-written "
            f"member is the per-name tunnel allowlist coming back (ADR-0020): add the row, "
            f"or add the name to extra_gated_hosts/extra_bypass_hosts with a comment "
            f"saying why no derivation reaches it"
        )
    if p.reason is cfmodel.Reason.SET_SHAPE_UNMODELLED:
        return (
            f"{at}: `{p.where}` — this shape is not modelled: check 18 models "
            f"this set as {TF_MODELLED_SHAPE[p.where]}, and reads nothing else on purpose — a "
            f"set composed by an operator it does not model is UNKNOWABLE offline, and "
            f"comparing it as if it were empty is how a `setunion` → `setsubtract` on "
            f"`gated_hosts` (every exception silently off the Access surface) and a "
            f"`setunion` → `setintersection` on `bypass_host_list` (every native/machine name "
            f"back under the challenge — the 2026-10-30 outage) both stayed green (#333 "
            f"review). Here the expression has {p.met[0]!r} where the modelled shape does not. "
            f"Teach the check the new shape, or keep the one it models"
        )
    if p.reason is cfmodel.Reason.NO_CLASS_FILTER:
        return (
            f"{at}: `{p.where}` carries no `contains([...], …)` Gate Class "
            f"filter — check 18 cannot read which classes that Cloudflare surface is "
            f"derived from, so the names it would enforce are unknowable"
        )
    if p.reason is cfmodel.Reason.POLARITY_INVERTED:
        # `bypass_hosts` KEEPS its classes, `gated_hosts` is the complementary filter — one
        # inversion of polarity is exactly the 2026-10-30 decision, and losing it silently
        # swaps both surfaces. The sentence differs per surface, so it is picked into a
        # local rather than written as a conditional inside the f-string.
        polarity = (
            "gated_hosts is the COMPLEMENT of the native/machine filter"
            if p.where == "gated_hosts"
            else "bypass_hosts KEEPS its native/machine classes"
        )
        return (
            f"{at}: `{p.where}`'s class filter is "
            f"{'negated' if p.negated else 'not negated'}, but "
            f"{polarity} "
            f"(ADR-0020 §9: the WAF skip is the class, the Access application is "
            f"everything else) — inverting this is how a whole class moves to the wrong "
            f"gate"
        )
    raise AssertionError(p.reason)  # unreachable: every Reason has a sentence here


def requested_by(row: gateclass.GateClass) -> cfmodel.Surface:
    """The surface a ROW's Gate Class asks for (CONTEXT.md "Gate Class", ADR-0020 §9).

    The row side of the comparison, stated ONCE — it used to be written twice, as the
    `rules_skip`/`rules_gated` seeding and again as the `contradicts` expression, and two
    copies of one mapping is two chances for them to disagree. It takes the TABLE's row,
    not the class's name: `{"native", "machine"}` written here was the `waf_skip` column
    re-typed one function away from `gateclass.ROWS`, which is the duplication #412
    retired. A class whose WAF verdict moves now moves one cell there.
    """
    return cfmodel.Surface.WAF_SKIP if row.waf_skip else cfmodel.Surface.ACCESS_APPLICATION


def cloudflare_sets(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []

    # -- the zone, read from its declared default (check 17's reader) --------
    var_text = tfread.hcl_without_comments(snap.read_text(snap.abs(TF_CLOUDFLARE_VARIABLES)))
    zone, problems = _quoted_default_finding(
        var_text,
        "zone_name",
        label="edge",
        where=TF_CLOUDFLARE_VARIABLES,
        cannot="check 18 cannot expand the hostnames the Cloudflare sets are built from",
        empty="every hostname this check compares would then be a bare `.` suffix",
        absent="check 18 cannot expand the ${var.zone_name} every exception-set entry "
        "is written with",
    )
    out.extend(problems)

    # -- the derivation, read by `scripts/cfmodel.py` -----------------------
    # What is left here is an adapter and a wording table: hand the model the file's text
    # and the zone, turn each Problem into its sentence, compare when there is something
    # to compare against. The model names no file and writes no finding — that is the
    # seam (#404), and it is why a parser case can be a string instead of a fixture tree.
    model = cfmodel.read(snap.read_text(snap.abs(TF_CLOUDFLARE_LOCALS)), zone)
    out.extend(_find("edge", _cf_message(p, zone)) for p in model.problems)
    if model.problems and model.problems[0].reason in _BLOCK_REASONS:
        return out  # no readable block: nothing below can be judged, as it never could
    if zone is None:
        return out  # every hostname below is expressed against the zone
    out.extend(_cf_compare(snap, model))
    return out


def _cf_compare(snap: Snapshot, model: cfmodel.CfModel) -> list[Finding]:
    """WHAT TERRAFORM WILL ENFORCE, against what the rows say.

    The second seam: every judgement here needs the rows or the routes, which is what
    makes it a comparison rather than a shape assertion. It holds no set algebra — each
    host on each surface is one `placement`, three-valued, so "Terraform would leave it
    edge-open" is never said about a set nobody read (#333's phantom-empty-set trap).
    """
    out: list[Finding] = []
    access = cfmodel.Surface.ACCESS_APPLICATION
    waf = cfmodel.Surface.WAF_SKIP

    # -- the rows, keyed for the comparison ---------------------------------
    # One derivation for "every row" (`all_rows`), with the pivot's rows kept beside it
    # because the absence rule below is asked of a PIVOT row alone.
    registered = all_rows(snap)
    pivot = {r["name"]: r for r in pivot_rows(snap)}
    hosts_by_owner = route_hosts(snap)
    owner_of = {host: owner for owner, hosts in hosts_by_owner.items() for host in hosts}

    def class_of(host: str) -> gateclass.GateClass | None:
        """The Gate Class TABLE row of the row that owns this host's route, when there is one.

        None is DECLINED here rather than placed: a class outside the vocabulary is check
        1b's finding (one typo, one finding, from the `value_problems` entry that owns the
        vocabulary for both ResourceSets), and a hostname no route serves has no row to
        ask. All this check does with such a host is refuse to derive from it.
        """
        owner = owner_of.get(host)
        row = registered.get(owner) if owner else None
        # Safe: `registered` is `all_rows()`, whose values are mappings by construction (a
        # row that is not one is check 1b's finding), so `row` is a mapping or `None`.
        return gateclass.row((row or {}).get("edge"))

    # An ABSENT class is still this check's, in one narrow case: a PIVOT row that owns a
    # route. Absence is legal on a row with no route (`infrastructure/edge` says so in a
    # comment — its only route is a scratch one, and a class there would gate a name the
    # staged window exists to measure), `route_class` asks that question of App Registry
    # rows only, and 1b requires only the fields its template reads (`edge` is read outside
    # both templates). Terraform's `gate_class` is `try(row.edge, "")` for BOTH registries,
    # so an unclassed route-bearing pivot row lands on the ACCESS side of the complement
    # filter — the same outage the typo above causes, arrived at by leaving the field out.
    for owner in sorted(pivot):
        if pivot[owner].get("edge") is not None:
            continue
        named = ", ".join(sorted(hosts_by_owner.get(owner) or ()))
        if not named:
            continue
        out.append(
            _find(
                "edge",
                f"Infra Pivot row {owner} declares no `edge:` Gate Class, and it owns {named} — "
                f"Terraform reads both registries' rows into `gate_class` with an empty default, "
                f"and `gated_hosts` is the complement of the native/machine filter, so the name "
                f"sits behind an Access application it never asked for and loses the zone WAF "
                f"skip",
            )
        )

    # -- what Terraform will enforce, against what the rows say -------------
    # Both sides take the hand-written exception sets in, because they are INPUTS to the
    # derivation, not drift (CONTEXT.md "Gate Class"): a name no derivation can reach — a
    # non-HTTP tunnel origin, an R2 custom domain — is legitimately on a surface the rows
    # say nothing about. A name that CONTRADICTS a row is judged once, below, instead of
    # twice.
    #
    # Seeded from `SurfaceModel.handwritten`, which is None when the file's set could not
    # be read: an unreadable half contributes nothing to either side, rather than an empty
    # set to both of them.
    want: dict[cfmodel.Surface, set[str]] = {
        model.surface(which).surface: set(model.surface(which).handwritten or ())
        for which in (access, waf)
    }
    for owner, hosts in hosts_by_owner.items():
        row = registered.get(owner)
        if row is None:
            continue  # no registration at all — check 1's finding, not a Cloudflare one
        klass = gateclass.row(row.get("edge"))
        if klass is None:
            continue  # no class at all (reported above when it owns a route), or 1b's typo
        want[requested_by(klass)] |= hosts

    # An exception that contradicts a row: the one case where a hand-written name is not
    # an input but a second opinion.
    for side in model.surfaces:
        for host in sorted(side.handwritten or ()):
            klass = class_of(host)
            if klass is None:
                continue  # no route at all: the legitimate non-HTTP / custom-domain case
            if requested_by(klass) is side.surface:
                continue
            out.append(
                _find(
                    "edge",
                    f"{TF_CLOUDFLARE_LOCALS}: {side.attribute} names {host}, but the row owning that "
                    f"route ({owner_of[host]}) classifies it `{klass.name}` — an exception is an input for a "
                    f"name no derivation can reach (a non-HTTP tunnel origin, an R2 custom "
                    f"domain), never a second opinion about a name the rows already classify "
                    f"(CONTEXT.md \"Gate Class\", ADR-0020 §9: {EXCEPTION_SURFACE[side.attribute]})",
                )
            )

    # -- both surfaces, host by host ---------------------------------------
    # Every hostname a route serves, and every hostname the file writes by hand: the two
    # sides cannot disagree about a name neither of them names.
    candidates: set[str] = set(owner_of)
    for side in model.surfaces:
        candidates |= set(side.handwritten or ())
    for host in sorted(candidates):
        klass = class_of(host)
        if klass is None:
            continue
        gated = model.placement(access, klass.name, host=host)
        skipped = model.placement(waf, klass.name, host=host)
        want_gated, want_skip = host in want[access], host in want[waf]
        disagreement: list[str] = []
        if gated is cfmodel.Placement.PRESENT and not want_gated:
            disagreement.append(
                "Terraform would put an Access application in front of it, but no row "
                "classifies it gated/sso — a browser gate on a name nobody asked to gate"
            )
        if want_gated and gated is cfmodel.Placement.ABSENT:
            disagreement.append(
                "Terraform would leave it EDGE-OPEN although its row says the Edge Gate "
                "applies (gated/sso) — the polarity ADR-0020 inverted, silently"
            )
        if skipped is cfmodel.Placement.PRESENT and not want_skip:
            disagreement.append(
                "Terraform would exempt it from the zone WAF, but no native/machine row and "
                "no hand-written exception accounts for it (ADR-0020 §9)"
            )
        if want_skip and skipped is cfmodel.Placement.ABSENT:
            disagreement.append(
                "Terraform would CHALLENGE it although its row says native/machine — a "
                "client with no browser cannot solve the geo challenge, so that is a 403 "
                "and not a gate (the 2026-10-30 flux-webhook outage)"
            )
        if not disagreement:
            continue
        owner = owner_of.get(host)
        row = registered.get(owner) if owner else None
        who = f" (row {owner}: edge: {row.get('edge')})" if owner and row else ""
        out.append(
            _find(
                "edge",
                f"{host}{who}: " + "; ".join(disagreement) + f" — the rows and "
                f"{TF_CLOUDFLARE_LOCALS} must agree on both surfaces (#333)",
            )
        )
    return out


# ---------------------------------- 19. the commands the docs advertise (#365)
# CLAUDE.md is loaded into every agent's context and the README is the front door, and
# both tell a reader to type things: `mise run <task>`, `bash scripts/<file>`,
# `terraform -chdir=<dir>`. Nothing verified any of it, so a renamed task or a moved
# script silently invalidated every document that named it. Not hypothetical — #361 moved
# the gate, and CLAUDE.md's terraform block went on describing a direnv mapping that no
# longer existed; a document is the last place a reader looks for a stale name.
#
# WHAT IS JUDGED: the FENCED blocks only, and only whether a NAME resolves — the task
# exists or is declared as an alias, the script is a tracked file, the chdir target is a
# tracked directory. Prose carries illustrative commands on purpose ("a row naming
# `profile` now fails lint"), so judging prose would either fire on examples or need an
# escape syntax nothing else in this repository has.
#
# WHAT IS NOT JUDGED, said out loud so a green run is not read as more than it is:
# whether a documented recipe WORKS — its flags, its arguments, the environment it needs
# — and whether the sentence beside it is still true. This check catches a name that
# resolves nowhere; it cannot catch a sentence that lies.
DOC_COMMANDS = ("CLAUDE.md", "README.md")
MISE_CONFIG = ".mise/config.toml"
# `mise run` is spelled task-first in these documents. A flag in that position would be
# read as the task name, so the finding would name the flag — which reads as "teach the
# check", the right first reaction, rather than as a mystery.
MISE_RUN = re.compile(r"\bmise\s+run\s+([A-Za-z0-9][A-Za-z0-9:_.-]*)")
SCRIPT_REF = re.compile(r"\bscripts/[A-Za-z0-9_.-]+")
CHDIR_REF = re.compile(r"-chdir=([A-Za-z0-9_./-]+)")


def fenced_blocks(text: str) -> list[str]:
    """The bodies of a markdown document's fenced code blocks, in order.

    An unterminated fence runs to the end of the document rather than raising: a broken
    fence is a broken document, and the reader should still be told about the names in it.
    """
    bodies: list[str] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith("```"):
            body: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].lstrip().startswith("```"):
                body.append(lines[i])
                i += 1
            bodies.append("\n".join(body))
        i += 1
    return bodies


def mise_task_names(snap: Snapshot) -> set[str] | None:
    """Every task name and declared alias, or None when the table is not tracked.

    Aliases count: `mise run audit-test` is a legal command in this repository because a
    row declares that alias, and a check that only knew task names would report it.
    """
    path = snap.abs(MISE_CONFIG)
    if path not in snap.text:
        return None
    try:
        config = tomllib.loads(snap.text[path])
    except tomllib.TOMLDecodeError as err:
        raise CannotRun(path, err) from None
    names: set[str] = set()
    for name, row in (config.get("tasks") or {}).items():
        names.add(name)
        alias = row.get("alias") if isinstance(row, dict) else None
        if isinstance(alias, str):
            names.add(alias)
        elif isinstance(alias, list):
            names.update(entry for entry in alias if isinstance(entry, str))
    return names


def tracked(snap: Snapshot, rel: str) -> bool:
    """True for a tracked file, or a directory the index has something beneath."""
    return rel in snap.tracked or any(path.startswith(rel + "/") for path in snap.tracked)


def docs(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    names = mise_task_names(snap)
    for doc in DOC_COMMANDS:
        path = snap.abs(doc)
        if path not in snap.text:
            continue  # not tracked: there is no document here to judge
        tasks: list[str] = []
        refs: set[str] = set()
        chdirs: set[str] = set()
        for block in fenced_blocks(snap.text[path]):
            tasks.extend(MISE_RUN.findall(block))
            refs.update(SCRIPT_REF.findall(block))
            chdirs.update(CHDIR_REF.findall(block))
        if tasks and names is None:
            out.append(
                _find(
                    "docs",
                    f"{doc}: {len(tasks)} `mise run` citation(s) cannot be judged — "
                    f"{MISE_CONFIG} is not tracked, so there is no task table to resolve them "
                    f"against",
                )
            )
        elif names is not None:
            for task in sorted(set(tasks)):
                if task not in names:
                    out.append(
                        _find(
                            "docs",
                            f"{doc}: `mise run {task}` — no task or alias by that name in "
                            f"{MISE_CONFIG}; a renamed task leaves every document that cites it "
                            f"stale",
                        )
                    )
        for ref in sorted(refs):
            if not tracked(snap, ref):
                out.append(_find("docs", f"{doc}: `{ref}` — no tracked file or directory at that path"))
        for target in sorted(chdirs):
            if not tracked(snap, target):
                out.append(_find("docs", f"{doc}: `-chdir={target}` — no tracked directory at that path"))
    return out


# ---------------------------- 20. structural YAML key order, owned here (#366)
# The rules for KEY ORDER have lived in `.agents/instructions/sorting.instructions.md`, an
# always-loaded document whose own first line says that without it "the repo drifts" — a
# mechanical rule enforced by prose, which is the arrangement that lets it drift anyway.
# This check takes the STRUCTURAL half of that rule, so the document can stop repeating it:
#
#   top level:  apiVersion -> kind -> metadata -> spec -> status
#   metadata:   name -> namespace -> labels -> annotations -> finalizers
#
# Both tuples below are the ONE declaration; a rule change is an edit here, not a revision
# every agent must re-read. Per-kind field sequences (HelmRelease, HTTPRoute, …) stay in
# that document for now — a larger table, and a later ticket.
#
# WHAT IS JUDGED: the relative order of the keys the table NAMES. A key it does not name is
# ignored rather than placed — `data` on a ConfigMap, `rules` on a Role, `ownerReferences` —
# because the document's own instruction for those is "keep the order the surrounding files
# already use", and inventing an order here would be a second rule.
#
# THE NAMESPACE RULE IS NOT HERE, on purpose: "every namespaced object names its namespace"
# needs to know which kinds are namespaced, and the only place that question is answerable
# is the render, where the schemas are — `scripts/render-namespace-check.py` already
# asserts it there. Restating it here would mean a second hand-kept kind table.
#
# VENDORED FILES ARE EXEMPT, each entry saying where its protocol lives: those are copies
# of upstream documents whose re-vendor procedure is "diff the tag, re-apply these N
# deviations". Their key order is the generator's or upstream's, so reordering one would
# add an undocumented difference to a file whose trustworthiness IS that list (ADR-0017 and
# the snapshot-controller kustomization header). Measured when this check landed: they were
# the only files in the repository that failed the rule.
TOP_LEVEL_ORDER = ("apiVersion", "kind", "metadata", "spec", "status")
METADATA_ORDER = ("name", "namespace", "labels", "annotations", "finalizers")
VENDORED = {
    "infrastructure/snapshot-controller/00-crds.yaml": "vendored external-snapshotter CRDs — re-vendor procedure in that directory's kustomization header",
    "infrastructure/snapshot-controller/10-rbac.yaml": "vendored external-snapshotter RBAC — same header",
    "infrastructure/snapshot-controller/20-controller.yaml": "vendored external-snapshotter controller — same header",
    "infrastructure/storage/truenas-csi-driver.yaml": "vendored truenas-csi driver — ADR-0017; deviations listed in storage/kustomization.yaml",
}


def breaking_pair(document: dict, order: tuple[str, ...]) -> tuple[str, str] | None:
    """The first adjacent pair, among keys the table names, that breaks the declared order."""
    previous: str | None = None
    for key in document:
        if key not in order:
            continue
        if previous is not None and order.index(key) < order.index(previous):
            return previous, key
        previous = key
    return None


def key_order(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    for path in sorted(snap.docs):
        rel = snap.rel(path)
        if rel in VENDORED:
            continue
        documents = snap.docs[path]
        for number, document in enumerate(documents, start=1):
            if not isinstance(document, dict):
                continue  # the reader's shape finding, not this check's
            where = rel if len(documents) == 1 else f"{rel} (document {number})"
            pair = breaking_pair(document, TOP_LEVEL_ORDER)
            if pair is not None:
                out.append(
                    _find(
                        "order",
                        f"{where}: key order — `{pair[1]}` must come before `{pair[0]}` "
                        f"(top level: {' -> '.join(TOP_LEVEL_ORDER)}; check 20 owns this rule, "
                        f"and a vendored file's exemption is the VENDORED table beside it)",
                    )
                )
            metadata = document.get("metadata")
            if isinstance(metadata, dict):
                pair = breaking_pair(metadata, METADATA_ORDER)
                if pair is not None:
                    out.append(
                        _find(
                            "order",
                            f"{where}: key order — metadata.`{pair[1]}` must come before "
                            f"metadata.`{pair[0]}` (metadata: {' -> '.join(METADATA_ORDER)})",
                        )
                    )
    return out


## ---------------------------------------------------------------------------
## The order. Declared last because Python needs the functions defined first;
## the tuple is still the ONE statement of report order.
## ---------------------------------------------------------------------------

# This tuple is the order the OLD module-scope code ran in, which is NOT the
# check numbering: 4b's Gate Class block preceded 5–9 in the file, so their
# findings come first (and 5–9's app-dir rules in turn precede 4b's
# registry-template patch assertions, both of which live in `app_rules`).
# Re-ordering to follow the numbers would silently reorder every failing report,
# and this change promises identical output.
#
# `row_schema` (check 1b, #331) is NEW, and sits beside the two registration checks
# because it judges the same two files: next to `registry`, before `pivot`. It reports
# nothing on this repository (#331's parity criterion), so a report that already had
# findings reads exactly as it did before it existed; a report that gains one gained it
# from a row.
#
# `registration_graph` (check 4d, #332) follows `pivot` because it walks the dep graph
# `pivot` has just checked resolves: unresolvable first, then shape.
#
# Check 18 (the Cloudflare half of the Gate Class, #333) is APPENDED, which is the
# only placement that keeps the promise above: every report that exists today prints in
# the order it printed in before #333. Check 19 (the commands the docs advertise, #365)
# follows it for the same reason, and because it is about the documents rather than about
# anything Flux applies. Check 20 (structural key order, #366) follows that.
#
# The Gate Class is FIVE records since #411 (`route_class`, `authelia_oidc`,
# `gate_bypass`, `gate_policy`, `retired_route_filters`), listed in the order the one
# function printed its findings — so the block still sits exactly where 4b sat and a red
# report changes in its labels alone.
#
# THE NUMBER COLUMN is a citation key, not a position: it is the string a document
# writes after the word "check" (`Check.number`). Three things it deliberately is not:
#
#   * Not renumbered. Check 15 retired with its subject (#228, ADR-0026) and its number
#     stays a hole: ADR-0028, `.mise/config.toml` and `infrastructure/k8tz` still cite it
#     as history, so reusing the number would turn that history into a false claim.
#   * Not invented. `substrate` carries a number no document cites (its own banner
#     says 2, but nothing outside this module mentions it), so it declares `None` — the
#     `None` case the vocabulary allows — rather than a number made up for the table.
#     The Gate Class's four unnumbered checks (#411) declare `None` for the stronger
#     reason: their subject had ONE citation (4b) and does not keep it, and minting four
#     new citation keys is the burden the split exists to remove.
#   * Not the section banner. `app_rules` IS 5–9 in one function, and the only number
#     a document cites of that family is 6 (the parentRefs rule, in
#     `clusters/home/app-registry.yaml` and the edge-parentref component), so that is
#     the number it declares — the one a reader can arrive from.
#
# `scripts/tests/test_lint.py` holds both ends: every number a document cites resolves
# to a record here, and no record claims 15.
ORDER = (
    Check("registry", "1", registry),
    Check("row_schema", "1b", row_schema),
    Check("substrate", None, substrate),
    Check("db_sets", "3", db_sets),
    Check("pivot", "4", pivot),
    Check("registration_graph", "4d", registration_graph),
    Check("route_class", None, route_class),
    Check("authelia_oidc", None, authelia_oidc),
    Check("gate_bypass", "4b", gate_bypass),
    Check("gate_policy", None, gate_policy),
    Check("retired_route_filters", None, retired_route_filters),
    Check("ext_auth_source", "4c", ext_auth_source),
    Check("app_rules", "6", app_rules),
    Check("build_roots", "10", build_roots),
    Check("plain_roots", "10b", plain_roots),
    Check("namespaces", "11", namespaces),
    Check("routes", "12", routes),
    Check("vip_ownership", "13", vip_ownership),
    Check("storage_classes", "14", storage_classes),
    Check("superpowers", "16", superpowers),
    Check("egress", "17", egress),
    Check("cloudflare_sets", "18", cloudflare_sets),
    Check("docs", "19", docs),
    Check("key_order", "20", key_order),
)
