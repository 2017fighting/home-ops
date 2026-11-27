#!/usr/bin/env python3
"""The lint's checks: every numbered invariant, each a function of a Snapshot.

A check takes a `Snapshot`, returns findings, and does nothing else. It opens no
file, runs no command, and reads no state that an earlier check happened to
leave behind: every fact it argues about is either in the snapshot or derived by
one of the named helpers at the top. That is the depth this module has — the
interface is "snapshot in, findings out", and behind it sit the numbered
invariants whose rationale fills the comments below.

The numbering is the one this repository cites. CONTEXT.md, five manifests and
several ADRs name `scripts/lint.py check 13`, `check 4b`, `check 10` by number,
so the numbers are kept — including the hole at 15, which retired with its
subject in #228 (ADR-0026) and is deliberately not reused. 19 (the commands the
docs advertise) and 20 (structural key order) are the newest; 19 judges the
front-door documents, 20 the manifests' own field order. `scripts/lint.py`
still holds the ordered list, so what runs when is visible from the entry point.
"""

from __future__ import annotations

import difflib
import ipaddress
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
from lintrepo import Snapshot

import tfread


def _find(check: str, msg: str) -> Finding:
    return Finding(check, msg)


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

# The four Gate Classes (CONTEXT.md "Gate Class", ADR-0020), in the order that
# vocabulary lists them, and the same four as a set. ONE declaration: check 1b is the
# only place a row's `edge:` is JUDGED (both ResourceSets, one `value_problems` entry),
# and `VALID_EDGE` is the membership test the checks that CONSUME the field use —
# `gate_classes` (4b) to decide what the Authelia side can classify, `cloudflare_sets`
# (18) to decide which rows Terraform's derivation can place at all. Nothing else
# re-states the vocabulary; a second copy is how the pivot's `edge: machin` stayed
# green (#331).
GATE_CLASSES = ("gated", "sso", "native", "machine")
VALID_EDGE = set(GATE_CLASSES)
# Roles that bypass forward-auth without being an app row: the portal itself (a
# forward-auth in front of the page that issues forward-auth sessions is a
# redirect loop) and the routes that are not App Registry rows at all. An INFRA
# row's hostnames never enter check 4b's derived set (that loop reads the App
# Registry only), so this set is the ONLY thing that keeps the two directions of
# the Authelia bypass list agreeing for them: without the entry, a bypass rule in
# apps/authelia/configmap.yaml is reported as unclassified-and-therefore-ungated.
NON_APP_BYPASS = {"authelia.example.com", "flux-webhook.example.com", "grafana.example.com", "punch.example.com"}


def rows(snap: Snapshot) -> dict[str, dict]:
    """The App Registry's input rows, keyed by name.

    A row that is not a mapping, or that carries no string `name`, is left OUT rather
    than crashing every caller: `name` is the key of the whole interface and check 1b
    reports the row. Before #331 this lookup raised, so a row written one indentation
    level short was a traceback out of the pre-push gate — the one answer this file's
    contract excludes (see db_sets).
    """
    doc = snap.first_doc(snap.abs(REGISTRY))
    return {
        r["name"]: r
        for r in (doc.get("spec", {}).get("inputs") or [])
        if isinstance(r, dict) and isinstance(r.get("name"), str)
    }


def substrate_rows(snap: Snapshot) -> set[str]:
    doc = snap.first_doc(snap.abs(SUBSTRATE))
    return {r["name"] for r in (doc.get("spec", {}).get("inputs") or [])}


def pivot_rows(snap: Snapshot) -> list[dict]:
    """The Infra Pivot's input rows — the same guard as `rows`, for the same reason."""
    return [
        r
        for r in (snap.first_doc(snap.abs(PIVOT)).get("spec", {}).get("inputs") or [])
        if isinstance(r, dict) and isinstance(r.get("name"), str)
    ]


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
    """Hostnames each owner's route(s) serve — one derivation, four consumers."""
    hosts: dict[str, set[str]] = {}
    for path in route_files(snap):
        doc = snap.first_doc(path)
        spec = doc.get("spec") or {}
        hosts.setdefault(path.parent.name, set()).update(spec.get("hostnames") or [])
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
    """`edge`: one of the four Gate Classes (CONTEXT.md, ADR-0020)."""
    if value in GATE_CLASSES:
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
            f"{' | '.join(GATE_CLASSES)} (CONTEXT.md 'Gate Class', ADR-0020), and nothing "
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
        inputs = (doc.get("spec") or {}).get("inputs") or []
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
    out: list[Finding] = []
    member = substrate_rows(snap)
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
    cluster_doc = snap.first_doc(snap.abs(f"{CNPG_DIR}/cluster.yaml"))
    role_list = (cluster_doc.get("spec", {}).get("managed", {}) or {}).get("roles", [])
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
        if route in snap.docs and (snap.first_doc(route).get("spec") or {}).get("parentRefs"):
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
            chart = hr.get("spec", {}).get("chart")
            chart_ref = hr.get("spec", {}).get("chartRef")
            if (
                chart
                or not chart_ref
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
            dpo = hr.get("spec", {}).get("values", {}).get("defaultPodOptions") or {}
            for key in ("nodeSelector", "affinity", "tolerations"):
                if key in dpo:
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
    reg_template = snap.first_doc(snap.abs(REGISTRY))
    app_step = next(
        (
            st
            for st in ((reg_template.get("spec") or {}).get("steps") or [])
            if isinstance(st, dict) and st.get("name") == "app"
        ),
        None,
    )
    edge_patches = [
        pt
        for res in ((app_step or {}).get("resources") or [])
        if isinstance(res, dict) and res.get("kind") == "Kustomization"
        for pt in (res.get("spec", {}).get("patches") or [])
        if isinstance(pt, dict) and (pt.get("target") or {}).get("kind") == "HTTPRoute"
    ]
    if not edge_patches:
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
        pr = ((doc or {}).get("spec") or {}).get("parentRefs")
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


# ------------------------------------------------------- 4b. Gate Classes
# ADR-0020. Two gates: Cloudflare Access (Edge Gate, owned by Terraform) and
# Authelia's entrypoint forward-auth. Which of them applies is per app, and that is
# the `edge:` field on the row — CONTEXT.md "Gate Class". BOTH ResourceSets' rows can
# carry it (check 1b's schema says so); this check judges the App Registry's, because
# Authelia's `access_control` is a table of NAMES and an app name is a route.
#
# The Authelia half of the field is checked HERE: Terraform derives the Access
# applications from the same rows, so the rows stay the one input, and this check is
# what keeps the hand-written bypass list honest against them. The Cloudflare half is
# check 18 (`cloudflare_sets`), which reads `terraform/cloudflare/` and compares the
# two sets it derives with the same rows and routes — two surfaces of one field, not
# two opinions about it.
def gate_classes(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    reg = rows(snap)
    hosts = route_hosts(snap)
    legacy_filter: set[str] = set()
    for path in route_files(snap):
        spec = snap.first_doc(path).get("spec") or {}
        for rule in spec.get("rules") or []:
            for flt in rule.get("filters") or []:
                if (flt.get("extensionRef") or {}).get("name") == "authelia-forward-auth":
                    legacy_filter.add(snap.rel(path))

    # Every route-bearing app says which gates it passes through.
    for name in sorted(snap.apps):
        if hosts.get(name) and "edge" not in reg.get(name, {}):
            out.append(
                _find(
                    "edge",
                    f"apps/{name} has an HTTPRoute but its registry row declares no `edge:` "
                    f"Gate Class (gated | sso | native | machine)",
                )
            )

    # The Authelia bypass list, read from the single policy table.
    authelia = snap.abs(AUTHELIA)
    config_text = snap.first_doc(authelia).get("data", {}).get("configuration.yml", "")
    try:
        authelia_cfg = yaml.safe_load(config_text) or {}
    except yaml.YAMLError as err:
        raise CannotRun(authelia, err) from None
    bypass_domains: set[str] = set()
    ac_rules = (authelia_cfg.get("access_control") or {}).get("rules") or []

    # Every OIDC client_secret digest must decode under go-crypt's ALPHABET — crypt(3)
    # style (A-Za-z0-9 plus . and /), NOT standard base64 (+ and /). A hand-minted
    # digest with '+' crashed the new authelia replica at config load ("salt value
    # that can't be decoded: illegal base64 data at input byte 6") while the old
    # replica kept serving a config without the client — surfacing as invalid_client
    # at the app, 15 minutes late (2026-11-13, homarr first login). Generate with the
    # recipe in the header comment, never by hand.
    alphabet = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789./")
    oidc = (authelia_cfg.get("identity_providers") or {}).get("oidc") or {}
    for client in oidc.get("clients") or []:
        secret = str(client.get("client_secret") or "")
        parts = secret.split("$")
        cid = client.get("client_id")
        if not secret.startswith("$pbkdf2-"):
            out.append(_find("edge", f"authelia oidc client {cid}: client_secret is not a $pbkdf2-$ digest"))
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
                    "edge",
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
                        "edge",
                        f"authelia oidc client {cid}: digest {label} has characters outside the "
                        f"crypt(3) base64 alphabet (A-Za-z0-9./ — go-crypt, NOT standard +/); "
                        f"authelia will crashloop on this config. Regenerate with the header recipe",
                    )
                )
            elif chars != nbytes:
                out.append(
                    _find(
                        "edge",
                        f"authelia oidc client {cid}: digest {label} is {len(part)} chars "
                        f"({chars}B decoded), expected the {nbytes}B encoding — regenerate",
                    )
                )

    for rule in ac_rules:
        if rule.get("policy") != "bypass" or rule.get("networks"):
            continue  # a network-scoped bypass is the LAN carve-out, not an app gate
        dom = rule.get("domain")
        for d in [dom] if isinstance(dom, str) else (dom or []):
            bypass_domains.add(str(d))

    derived = set(NON_APP_BYPASS)
    # Everything except `gated` bypasses forward-auth — `sso` because the app runs its
    # own OIDC login, `native`/`machine` because the client cannot answer a browser
    # gate at all. (The Cloudflare side is narrower — native/machine are the zone WAF's
    # skip, gated/sso the Access applications — and it is check 18's comparison.)
    for name, row in reg.items():
        if row.get("edge") in {"sso", "native", "machine"}:
            derived.update(hosts.get(name, set()))
    for host in sorted(bypass_domains - derived):
        out.append(
            _find(
                "edge",
                f"authelia bypasses {host} but no registry row classifies it "
                f"sso/native/machine (and it is not a non-app route) — a `gated` app listed "
                f"here is ungated",
            )
        )
    for host in sorted(derived - bypass_domains):
        out.append(
            _find(
                "edge",
                f"{host} is sso/native/machine but authelia has no bypass rule for it — "
                f"forward-auth will block a client that cannot answer it",
            )
        )

    # The gate itself: the SecurityPolicy — Gateway-scoped, fail-closed, the ext-authz
    # endpoint, and the header sets a decision depends on (ADR-0030 D3).
    #
    # This replaced a string match: the Traefik gate WAS one `--entryPoints.websecure
    # .http.middlewares=…@kubernetescrd` argument, so the check had to scrape a Helm
    # values blob to prove the edge was gated. The object is now the assertion, and the
    # checks below are the ones whose failure is SILENT rather than red: an omitted
    # `cookie` logs everybody out with no error, an omitted `x-forwarded-for` hides
    # every client behind the connector's pod address, and a `failOpen` that is merely
    # absent is a default nobody reads.
    sp_file = f"{EDGE}/securitypolicy.yaml"
    if not snap.exists(sp_file):
        out.append(_find("edge", f"{sp_file} is missing — nothing gates the edge"))
    else:
        sp = snap.first_doc(snap.abs(sp_file))
        sp_spec = sp.get("spec") or {}
        if sp.get("kind") != "SecurityPolicy" or ((sp.get("metadata") or {}).get("namespace") != "networking"):
            out.append(_find("edge", f"{sp_file} must declare a SecurityPolicy in `networking`"))
        if not any(
            (t or {}).get("kind") == "Gateway" and (t or {}).get("name") == "edge"
            for t in (sp_spec.get("targetRefs") or [])
        ):
            out.append(
                _find(
                    "edge",
                    f"{sp_file}: targetRefs must name Gateway `edge` — a route-scoped gate "
                    f"makes every app opt IN again, which is the regression ADR-0020 removed "
                    f"(5 hand-mounted routes of 28)",
                )
            )
        ext = sp_spec.get("extAuth") or {}
        if ext.get("failOpen") is not False:
            out.append(
                _find(
                    "edge",
                    f"{sp_file}: extAuth.failOpen must be present and false — `false` is Envoy "
                    f"Gateway's default AND the switch that keeps a broken Authelia from "
                    f"becoming an OPEN edge; an absent key is a decision nobody can read",
                )
            )
        http = ext.get("http") or {}
        if http.get("path") != "/api/authz/ext-authz/":
            out.append(
                _find(
                    "edge",
                    f"{sp_file}: extAuth.http.path is {http.get('path')!r} — the ext_authz "
                    f"endpoint is /api/authz/ext-authz/ (the forward-auth endpoint answers a "
                    f"different request shape)",
                )
            )
        if not any(
            isinstance(b, dict) and b.get("name") == "authelia" and str(b.get("port")) == "9091"
            for b in (http.get("backendRefs") or [])
        ):
            out.append(_find("edge", f"{sp_file}: extAuth.http.backendRefs must reach authelia:9091"))
        to_auth = {str(h).lower() for h in (ext.get("headersToExtAuth") or [])}
        for need in ("cookie", "authorization", "x-forwarded-for", "x-forwarded-proto"):
            if need not in to_auth:
                out.append(
                    _find(
                        "edge",
                        f"{sp_file}: extAuth.headersToExtAuth is missing {need!r}. Envoy Gateway's "
                        f"HTTP ext-authz forwards ONLY Host/Method/Path/Content-Length/Authorization "
                        f"unless this list says otherwise: no `cookie` = no session ever, no "
                        f"`x-forwarded-for` = Authelia sees the connector pod instead of the client. "
                        f"Neither errors.",
                    )
                )
        to_backend = {str(h).lower() for h in (http.get("headersToBackend") or [])}
        for need in ("remote-user", "remote-groups", "remote-email", "remote-name"):
            if need not in to_backend:
                out.append(_find("edge", f"{sp_file}: extAuth.http.headersToBackend is missing {need!r}"))

    # The per-route distribution is retired (2026-10-29): a leftover filter names a
    # Middleware that no longer exists in any namespace, which Traefik answers with 500.
    for rf in sorted(legacy_filter):
        out.append(_find("edge", f"{rf} still mounts the retired per-route authelia-forward-auth filter"))
    return out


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
#      forge its own source address.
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
    authelia = snap.abs(AUTHELIA)
    config_text = snap.first_doc(authelia).get("data", {}).get("configuration.yml", "")
    try:
        authelia_cfg = yaml.safe_load(config_text) or {}
    except yaml.YAMLError as err:
        raise CannotRun(authelia, err) from None
    ac_rules = (authelia_cfg.get("access_control") or {}).get("rules") or []
    servable_names = {h for hosts in route_hosts(snap).values() for h in hosts} | NON_APP_BYPASS

    for idx, rule in enumerate(ac_rules, 1):
        policy = rule.get("policy")
        dom = rule.get("domain")
        domains = [dom] if isinstance(dom, str) else list(dom or [])
        nets = [str(n) for n in (rule.get("networks") or [])]
        for host in domains:
            if str(host) not in servable_names:
                out.append(
                    _find(
                        "edge",
                        f"authelia access_control rule #{idx} ({policy}) names {host}, which no "
                        f"HTTPRoute serves (and is not one of the non-route names in "
                        f"NON_APP_BYPASS) — it guards no real object today, and the day a route "
                        f"with that name appears it exempts it without a word",
                    )
                )
        if nets and not domains:
            out.append(
                _find(
                    "edge",
                    f"authelia access_control rule #{idx} ({policy}) scopes a policy to {nets} but "
                    f"names no literal `domain` — a `domain_regex` is not accepted for network "
                    f"scoping: the rule must name the object it guards, and 'whatever matches the "
                    f"regex' is the operator fallback's job (which takes no networks)",
                )
            )
        for net in nets:
            require_known_network(out, net, f"authelia access_control rule #{idx} ({policy})")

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
        ctp_spec = ctp.get("spec") or {}
        if ctp.get("kind") != "ClientTrafficPolicy" or ((ctp.get("metadata") or {}).get("namespace") != "networking"):
            out.append(_find("edge", f"{ctp_file} must declare a ClientTrafficPolicy in `networking`"))
        if not any(
            (t or {}).get("kind") == "Gateway" and (t or {}).get("name") == "edge"
            for t in (ctp_spec.get("targetRefs") or [])
        ):
            out.append(_find("edge", f"{ctp_file}: targetRefs must name Gateway `edge`"))
        xff = (ctp_spec.get("clientIPDetection") or {}).get("xForwardedFor") or {}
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
        trusted_ips = [str(n) for n in (xff.get("trustedCIDRs") or [])]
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


def referenced_files(kdoc) -> set[str]:
    """Paths the kustomization references, normalised relative to its own root.

    A reference names a PATH, so it vouches for that path and nothing else.
    """
    if not isinstance(kdoc, dict):
        return set()
    raw = []
    for key in REFERENCE_KEYS:
        for entry in kdoc.get(key) or []:
            if isinstance(entry, str):
                raw.append(entry)
    for key in GENERATOR_KEYS:
        for gen in kdoc.get(key) or []:
            if not isinstance(gen, dict):
                continue
            for f in gen.get("files") or []:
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
                entry = str(f)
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
        refs = referenced_files(kdoc)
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
    steps = (reg.get("spec") or {}).get("steps")
    if not isinstance(steps, list) or not steps:
        out.append(
            _find(
                "namespace",
                "clusters/home/app-registry.yaml: spec.steps is missing — app namespaces are "
                "rendered from it, and a flat `resources` list cannot order the namespace "
                "before the app's own Kustomization builds into it",
            )
        )
    else:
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
            found_ks = False
            for res in app_step.get("resources") or []:
                if not (isinstance(res, dict) and res.get("kind") == "Kustomization"):
                    continue
                found_ks = True
                ann = ((res.get("metadata") or {}).get("annotations")) or {}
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
            hr_spec = hr.get("spec", {}) if isinstance(hr, dict) else {}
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
            services = ((hr_spec.get("values") or {}).get("service") or {})
            global_vals = (hr_spec.get("values") or {}).get("global") or {}
            if isinstance(global_vals, dict) and global_vals.get("alwaysAppendIdentifierToResourceName"):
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
                k: v
                for k, v in (services.items() if isinstance(services, dict) else [])
                if isinstance(v, dict) and v.get("enabled", True) is not False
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
        for rule in ((route.get("spec") or {}).get("rules") or []):
            for ref in rule.get("backendRefs") or []:
                if not isinstance(ref, dict):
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
    block_list = pool_doc.get("spec", {}).get("blocks")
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
    annot = (pool_doc.get("metadata") or {}).get("annotations") or {}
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
            files = {r.get("pinned_in")} | set(r.get("consumers") or [])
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
                continue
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
                continue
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
                for key, payload in ((doc.get("data") or {}).items()):
                    if not isinstance(payload, str) or not any(
                        k in payload for k in STORAGE_CLASS_KEYS + SNAPSHOT_CLASS_KEYS
                    ):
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
# TWO HALVES, as check 18 has: `_egress_table` reads both declarations and reports
# what each says about its OWN shape (a policy with no selectors, two policies on one
# address, an unreadable node table), and `_egress_compare` compares them — only when
# both were read. Assembling them is all `egress()` does. The split is #398's, and it
# exists because the read and the cross-check fail differently: "can I judge this at
# all" and "is it right".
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


# The node table's row pattern: check 17's walk over one map literal, not a reading
# rule. `tfread` reads bodies; what a row of THAT table looks like is check 17's
# knowledge of variables.tf.
HCL_MAP_ROW_RE = re.compile(r'(?:"([^"]*)"|([A-Za-z_][-\w]*))\s*=\s*\{')


@dataclass(frozen=True)
class PolicyRow:
    """One `CiliumEgressGatewayPolicy` document, as the policy file states it.

    Only what the COMPARISON asks of a policy: which node it egresses through, the
    address it SNATs to, and the name a finding quotes. Its selectors are judged in the
    read half (`_egress_policy_rows`) and are not carried: the comparison has no use for
    a source hostname, since equality between the two selectors is a shape question.
    """

    name: str  # `metadata.name`, or "document #N"
    gateway_host: str | None  # the node it egresses through
    egress_ip: str | None  # the address it SNATs to


@dataclass(frozen=True)
class EgressTable:
    """The two declarations as they read, plus what each said about its OWN shape.

    THE READ HALF of check 17 (#398). `nodes` is the Terraform table as written — map key
    ("cp-0") to raw attrs — and is `None` when it could not be read at all: comparing
    against a phantom empty table would accuse every correct policy of orphanhood, which
    is the silent direction this check exists to close. `findings` are the shape failures
    that make a comparison unsafe — about the node table, or about a policy and its
    siblings — reported BEFORE it, and the comparison's absence is their only consequence.
    """

    cluster_prefix: str | None
    nodes: dict[str, dict[str, str]] | None
    policies: tuple[PolicyRow, ...]
    findings: tuple[Finding, ...]

    @property
    def comparable(self) -> bool:
        """Both sides read, and the table is not empty — otherwise there is nothing to judge."""
        return bool(self.cluster_prefix) and bool(self.nodes)


def _egress_policy_rows(snap: Snapshot, out: list[Finding]) -> list[PolicyRow]:
    """Every policy document's row, plus the findings about the file's own shape.

    The whole build root is read, not just today's one file: it is a plain root Flux
    autodetects, so a second policy file would apply just as silently as a second document
    in this one. Appends to `out` rather than returning findings — the caller assembles
    them in report order (see `require_known_network`).
    """
    rows: list[PolicyRow] = []
    policy_files = snap.files_under(EGRESS_POLICY_DIR)
    if not policy_files:
        out.append(
            _find(
                "egress",
                f"{EGRESS_POLICY_DIR}/ holds no *.yaml or *.yml — the per-node direct-egress "
                f"policies are gone (ADR-0032 D1)",
            )
        )
    for pf in policy_files:
        prel = snap.rel(pf)
        for pi, doc in enumerate(snap.docs.get(pf, []), 1):
            if not (isinstance(doc, dict) and doc.get("kind") == "CiliumEgressGatewayPolicy"):
                continue  # the build root may carry other manifests; policies are this subject
            pname = ((doc.get("metadata") or {}).get("name")) or f"document #{pi}"
            spec = doc.get("spec") or {}
            gw = spec.get("egressGateway") or {}
            gw_host = ((gw.get("nodeSelector") or {}).get("matchLabels") or {}).get(HOSTNAME_LABEL)
            ip = gw.get("egressIP")
            src_hosts = [
                ((((_s or {}).get("nodeSelector") or {}).get("matchLabels") or {}).get(HOSTNAME_LABEL))
                for _s in (spec.get("selectors") or [])
            ]
            # Shape first: a document missing its hostname or address cannot be judged on
            # content, and must not be silently dropped from the comparison either — each
            # unreadable piece is its own finding.
            if not src_hosts:
                out.append(_find("egress", f"{prel}: policy {pname}: spec.selectors is empty — it gates nothing"))
            if any(h is None for h in src_hosts):
                out.append(
                    _find(
                        "egress",
                        f"{prel}: policy {pname}: a selectors[].nodeSelector names no "
                        f"{HOSTNAME_LABEL} — check 17 cannot read which node it gates",
                    )
                )
            if not (isinstance(gw_host, str) and gw_host):
                out.append(
                    _find(
                        "egress",
                        f"{prel}: policy {pname}: egressGateway.nodeSelector names no "
                        f"{HOSTNAME_LABEL} — check 17 cannot read its gateway node",
                    )
                )
            if not (isinstance(ip, str) and ip):
                out.append(
                    _find(
                        "egress",
                        f"{prel}: policy {pname}: egressGateway.egressIP is missing or empty — "
                        f"an address-less policy SNATs to nothing",
                    )
                )
            # D1 / trap 2: the source and gateway selectors are two fields with one
            # meaning, and the assertion is EQUALITY, not membership — exactly one
            # distinct source hostname, and it the gateway's own. Split them and the
            # gateway node does not own the egressIP, so Cilium DROPS the traffic
            # (`No Egress IP configured`) — loud on the wire, but nothing offline
            # ever compares the two fields. A second source hostname (cp-1's policy
            # also gating cp-2's pods) is the same split wearing a list: the gateway
            # does not own that node's address either, and the extra node's pods
            # match this policy AS WELL AS their own — the two-policy endpoint
            # match whose winner Cilium never defined.
            sane_src = sorted({h for h in src_hosts if isinstance(h, str) and h})
            if sane_src and gw_host and (len(sane_src) != 1 or sane_src[0] != gw_host):
                out.append(
                    _find(
                        "egress",
                        f"{prel}: policy {pname}: gates pods on {sane_src} but egresses through "
                        f"gateway node {gw_host!r} — the selectors must name exactly ONE hostname, "
                        f"the gateway's own (ADR-0032 D1); the gateway node does not own the other "
                        f"nodes' egressIPs, so Cilium DROPS the traffic",
                    )
                )
            rows.append(
                PolicyRow(
                    name=pname,
                    gateway_host=gw_host if isinstance(gw_host, str) and gw_host else None,
                    egress_ip=ip if isinstance(ip, str) and ip else None,
                )
            )

    readable = [row for row in rows if row.gateway_host and row.egress_ip]
    by_host: dict[str, list[str]] = {}
    by_ip: dict[str, list[str]] = {}
    for row in readable:
        by_host.setdefault(row.gateway_host, []).append(row.name)
        by_ip.setdefault(row.egress_ip, []).append(row.gateway_host)
    for host in sorted(by_host):
        if len(by_host[host]) > 1:
            names = by_host[host]
            out.append(
                _find(
                    "egress",
                    f"{EGRESS_POLICY_DIR}: hostname {host!r} is named by {len(names)} policies "
                    f"({names}) — an endpoint would match two and Cilium's choice between them is "
                    f"undefined",
                )
            )
    for ip in sorted(by_ip):
        if len(by_ip[ip]) > 1:
            out.append(
                _find(
                    "egress",
                    f"{EGRESS_POLICY_DIR}: egressIP {ip} is claimed by policies for "
                    f"{sorted(by_ip[ip])} — one address, one node (ADR-0032 D2); two nodes "
                    f"announcing one address on this segment is an ARP fight",
                )
            )
    return rows


def _egress_pool(
    snap: Snapshot, tf_text: str
) -> tuple[ipaddress.IPv4Network | None, list[Finding]]:
    """The declared direct-egress pool — or None, with the findings that stopped it.

    Read from the same file as the table it bounds (`var.egress_pool`), so ONE CIDR
    serves Terraform's own validation and this check. None means "not readable", never
    "no bounds": every leg that uses the pool is skipped rather than judged against
    nothing, and the finding above says which failure did it.

    The overlap leg lives here rather than in `_egress_bounds` because it is a fact about
    the DECLARATION alone — it reads nothing from the node table, so a table nobody can
    parse cannot hide a pool sitting on top of the service VIPs. Its bounds come from
    `ippool.yaml` via check 13's reader, which owns that pool's own shape and reports a
    malformed one; this says nothing when they did not parse.
    """
    out: list[Finding] = []
    pool_read, problems = _quoted_default_finding(
        tf_text,
        "egress_pool",
        label="egress",
        where=TF_VARIABLES,
        cannot="check 17 cannot bound the node table's egress_ip addresses",
        empty="every address in the table would then be unjudged, not in bounds",
        absent="the direct-egress pool itself is gone, so nothing bounds the node table "
        "(ADR-0032 D2)",
    )
    out.extend(problems)
    if pool_read is None:
        return None, out

    try:
        parsed = ipaddress.ip_network(pool_read, strict=False)
    except ValueError:
        out.append(
            _find(
                "egress",
                f"{TF_VARIABLES}: egress_pool is {pool_read!r}, not a CIDR block — check 17 "
                f"cannot bound the node table",
            )
        )
        return None, out
    # The table is IPv4 and `ipaddress` happily returns a v6 network for one; every
    # comparison below is between that network's addresses and a node's, which raises
    # across families. Named here, so the bounds are abandoned rather than the check
    # tracebacking out of a pre-push hook.
    if parsed.version != 4:
        out.append(
            _find(
                "egress",
                f"{TF_VARIABLES}: egress_pool is {pool_read!r}, not an IPv4 CIDR block — "
                f"the node table's egress_ip addresses are IPv4, so check 17 cannot bound them",
            )
        )
        return None, out
    # A host address as the pool (`192.168.9.82/30`) is normalised by `ipaddress`; the
    # bounds would then use a network nobody declared, and every finding would name it
    # back as if it were theirs. The written value and the network are both reported,
    # and the bounds use the network — `strict=False` above is what lets them run at all.
    if str(parsed) != pool_read:
        out.append(
            _find(
                "egress",
                f"{TF_VARIABLES}: egress_pool is {pool_read!r}, which is not a network address "
                f"— its network is {parsed}, and that is the one check 17 bounds the table by",
            )
        )

    for lo, hi in pool_bounds(snap)[0]:
        first = ipaddress.ip_address(f"{POOL_PREFIX}{lo}")
        last = ipaddress.ip_address(f"{POOL_PREFIX}{hi}")
        if parsed.network_address <= last and first <= parsed.broadcast_address:
            out.append(
                _find(
                    "egress",
                    f"{TF_VARIABLES}: egress_pool {parsed} overlaps the Cilium load-balancer "
                    f"pool .{lo}–.{hi} ({POOL}) — one address cannot be both a node's SNAT "
                    f"source and a service VIP (ADR-0010, ADR-0032); the two pools have to "
                    f"stay disjoint",
                )
            )
            break
    return parsed, out


def _unquote(raw: str) -> str | None:
    """The text inside a quoted HCL scalar, or None when the value is not one.

    ONE statement of the rule the bounds check and the comparison both need: the read
    half parses a row to place its address in the pool, the comparison parses it to
    compare with a policy. Only the COMPARISON reports a non-quoted value — it is the
    side with a policy to disagree with, and a row nobody can read is its shape failure.
    """
    if isinstance(raw, str) and len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        return raw[1:-1]
    return None


def _egress_bounds(
    nodes: dict[str, dict[str, str]], pool: ipaddress.IPv4Network, cluster_prefix: str | None
) -> list[Finding]:
    """The node table's addresses against the pool that bounds them (ADR-0032 D2).

    Facts about the DECLARATION — the table and the pool are the same file — so they are
    judged here, in the read half: a node whose address is wrong is wrong whether or not
    its policy could be read. The comparison half stays about table <-> policy.

    `cluster_prefix` is `None` when `cluster_name` could not be read: the node is then
    named by its map key ("cp-0" rather than "home-cp-0"), because a missing prefix is
    its own finding and no reason to stop judging the addresses.
    """
    out: list[Finding] = []
    # Capacity first: it is the table as a whole, and it explains why a node below may
    # have nowhere to get an address at all. Every row counts — see the docstring.
    if len(nodes) > pool.num_addresses:
        plural = "" if pool.num_addresses == 1 else "es"
        out.append(
            _find(
                "egress",
                f"{TF_VARIABLES}: {len(nodes)} nodes but `egress_pool` holds "
                f"{pool.num_addresses} address{plural} ({pool}) — a node beyond the pool has "
                f"nowhere to get an `egress_ip`, and every node is meant to carry one "
                f"(ADR-0032 D2): widen the pool, or retire a node",
            )
        )
    seen: dict[str, str] = {}  # address -> the first host that claimed it
    for key, attrs in nodes.items():
        raw = attrs.get("egress_ip", '""')
        value = _unquote(raw)
        if not value:
            continue  # unreadable: the comparison reports it; empty: it reports that too
        host = f"{cluster_prefix}-{key}" if cluster_prefix else key
        if value in seen:
            out.append(
                _find(
                    "egress",
                    f"{TF_VARIABLES}: {seen[value]} and {host} both declare egress_ip {value} — "
                    f"one address, one node (ADR-0032 D2); two nodes announcing one address on "
                    f"this segment is an ARP fight, and which of them the router sees is "
                    f"whichever spoke last",
                )
            )
        else:
            seen[value] = host
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            out.append(
                _find(
                    "egress",
                    f"{TF_VARIABLES}: node {host}: egress_ip {value!r} is not an IP address — "
                    f"check 17 cannot place it in the pool {pool}",
                )
            )
            continue
        if address not in pool:
            out.append(
                _find(
                    "egress",
                    f"{TF_VARIABLES}: node {host} has egress_ip {value}, outside the pool "
                    f"{pool} declared by `egress_pool` — the router's direct rule covers only "
                    f"that pool, so traffic from this address is PROXIED, not direct: the "
                    f"silent leak ADR-0032 D5 exists to prevent",
                )
            )
    return out


def _egress_table(snap: Snapshot) -> EgressTable:
    """READ both declarations and report their own shape. No cross-check happens here.

    Every failure below leaves `nodes` as None (never `{}`) so the comparison is
    skipped rather than run against a table with a hole in it — and every failure in
    either file is reported NOW, before the comparison, because a policy's shape is a
    fact about that policy and not a consequence of the table.
    """
    out: list[Finding] = []
    tf_text = tfread.hcl_without_comments(snap.read_text(snap.abs(TF_VARIABLES)))

    # The hostname prefix (see the normalization note above): cluster_name's own
    # default, so renaming the cluster fails HERE with a named finding rather than
    # making every policy look like an orphan.
    cluster_prefix, problems = _quoted_default_finding(
        tf_text,
        "cluster_name",
        label="egress",
        where=TF_VARIABLES,
        cannot="check 17 cannot turn node keys into hostnames",
        empty="node hostnames would be keys with a bare `-` glued on, which no Node "
        "answers to",
    )
    out.extend(problems)

    pool, pool_findings = _egress_pool(snap, tf_text)
    out.extend(pool_findings)

    # The node table: `"cp-0" = { vmid = ..., egress_ip = "..." }` rows. Consumed
    # left-to-right with balanced braces, so a nested object inside one row is that
    # row's shape drift (reported via tfread.hcl_attrs) rather than a phantom row.
    nodes: dict[str, dict[str, str]] | None = None
    nodes_body = tfread.hcl_variable_body(tf_text, "nodes")
    if nodes_body.reason is tfread.Reason.ABSENT:
        out.append(
            _find(
                "egress",
                f"{TF_VARIABLES}: no `variable \"nodes\"` block — the direct-pool node table "
                f"itself is gone (ADR-0032 D2)",
            )
        )
    elif nodes_body.reason is tfread.Reason.UNBALANCED:
        out.append(
            _find(
                "egress",
                f"{TF_VARIABLES}: `variable \"nodes\"` braces do not balance — refusing to "
                f"compare a half-read node table",
            )
        )
    else:
        dm = re.search(r"default\s*=\s*\{", nodes_body.value)
        if not dm:
            out.append(
                _find(
                    "egress",
                    f"{TF_VARIABLES}: the nodes variable has no `default = {{ ... }}` map literal "
                    f"to read",
                )
            )
        else:
            dend = tfread.hcl_block_end(nodes_body.value, dm.end() - 1)
            if not dend.ok:
                out.append(
                    _find(
                        "egress",
                        f"{TF_VARIABLES}: the nodes default map's braces do not balance — "
                        f"refusing to compare a half-read table",
                    )
                )
            else:
                node_rows: dict[str, dict[str, str]] = {}
                dbody = nodes_body.value[dm.end() : dend.value]
                pos = 0
                while True:
                    while pos < len(dbody) and dbody[pos] in " \t\r\n,":
                        pos += 1
                    if pos >= len(dbody):
                        break
                    rm = HCL_MAP_ROW_RE.match(dbody, pos)
                    if not rm:
                        out.append(
                            _find(
                                "egress",
                                f"{TF_VARIABLES}: nodes default: unrecognized content where a "
                                f'`"name" = {{ ... }}` row should be: {dbody[pos : pos + 40]!r}… — '
                                f"fix the shape or teach check 17",
                            )
                        )
                        break
                    key = rm.group(1) or rm.group(2)
                    rend = tfread.hcl_block_end(dbody, rm.end() - 1)
                    if not rend.ok:
                        out.append(
                            _find(
                                "egress",
                                f"{TF_VARIABLES}: nodes default: row {key!r} braces do not "
                                f"balance — refusing to read past it",
                            )
                        )
                        break
                    rattrs = tfread.hcl_attrs(dbody[rm.end() : rend.value])
                    if not rattrs.ok:
                        # The row is UNKNOWABLE, not policy-less: stop reading the
                        # table here, like the sibling shape failures above — the
                        # loop must not `continue` on an unmoved cursor (it would
                        # rematch this row forever), and comparing against a table
                        # with a hole in it would accuse the row's own (correct)
                        # policy of orphanhood. Skipping it silently would be the
                        # empty-set trap in miniature.
                        out.append(
                            _find(
                                "egress",
                                f"{TF_VARIABLES}: nodes default: row {key!r} is not a flat "
                                f"`attr = value` object this reader can parse — fix the shape "
                                f"or teach check 17",
                            )
                        )
                        break
                    node_rows[key] = rattrs.value
                    pos = rend.value + 1
                if not node_rows:
                    out.append(
                        _find(
                            "egress",
                            f"{TF_VARIABLES}: nodes default: ZERO node rows readable — refusing "
                            f"to compare against what would look like an empty table",
                        )
                    )
                else:
                    nodes = node_rows

    if pool is not None and nodes:
        out.extend(_egress_bounds(nodes, pool, cluster_prefix))

    return EgressTable(
        cluster_prefix=cluster_prefix,
        nodes=nodes,
        policies=tuple(_egress_policy_rows(snap, out)),
        findings=tuple(out),
    )


def _egress_compare(table: EgressTable) -> list[Finding]:
    """COMPARE the node table with the policies — only ever on a table that was read.

    The read half already refused a half-parsed table, so every finding here is a real
    disagreement between two declarations the checks could see in full. Both directions,
    because both are silent in the cluster: a node with no policy (its gated pods are
    proxied) and a policy with no node (its selectors match nothing).
    """
    out: list[Finding] = []
    policies_by_host: dict[str, list[PolicyRow]] = {}
    for row in table.policies:
        if row.gateway_host and row.egress_ip:
            policies_by_host.setdefault(row.gateway_host, []).append(row)

    table_by_host: dict[str, str] = {}  # full hostname -> egress_ip ("" when none)
    for key, attrs in table.nodes.items():
        # A missing egress_ip is the type's own default (`optional(string, "")`),
        # so absent and `""` mean the same thing here: no pool address.
        raw = attrs.get("egress_ip", '""')
        value = _unquote(raw)
        if value is None:
            out.append(
                _find(
                    "egress",
                    f"{TF_VARIABLES}: node {key!r}: egress_ip is {raw!r}, not a quoted "
                    f"string — check 17 cannot read it",
                )
            )
            continue
        table_by_host[f"{table.cluster_prefix}-{key}"] = value
    for host in sorted(table_by_host):
        tip = table_by_host[host]
        if not tip:
            out.append(
                _find(
                    "egress",
                    f"{TF_VARIABLES}: node {host} declares an EMPTY egress_ip — every node "
                    f"carries one pool address (ADR-0032 D2); add egress_ip or the node's "
                    f"gated pods are silently proxied",
                )
            )
            continue
        mine = policies_by_host.get(host, [])
        if not mine:
            out.append(
                _find(
                    "egress",
                    f"{TF_VARIABLES}: {host} declares egress_ip {tip} but no "
                    f"CiliumEgressGatewayPolicy in {EGRESS_POLICY_DIR}/ names {host} — its "
                    f"gated pods match no policy, masquerade to their node IP and are "
                    f"PROXIED, and nothing in the cluster goes red (ADR-0032 D6); the canary "
                    f"would only say so a quarter of an hour late",
                )
            )
        else:
            for row in mine:
                if row.egress_ip != tip:
                    out.append(
                        _find(
                            "egress",
                            f"egress mismatch for {host}: the node table ({TF_VARIABLES}) says "
                            f"{tip}, policy {row.name} says {row.egress_ip} — one address, one node "
                            f"(ADR-0032 D2)",
                        )
                    )
    for host in sorted(set(policies_by_host) - set(table_by_host)):
        out.append(
            _find(
                "egress",
                f"{EGRESS_POLICY_DIR}: policy {policies_by_host[host][0].name} names hostname "
                f"{host}, which is not in the node table ({TF_VARIABLES}) — the orphan's "
                f"selectors match nothing and nothing in the cluster says so; delete a retired "
                f"node's policy in the same change (ADR-0032, trap 9)",
            )
        )
    return out


def egress(snap: Snapshot) -> list[Finding]:
    """Check 17: two declarations, read separately and compared only when both were read."""
    table = _egress_table(snap)
    out = list(table.findings)
    if table.comparable:
        out.extend(_egress_compare(table))
    return out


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
# compute. What that costs is stated where it is paid: the reading half is
# `scripts/tfread.py` — the same HCL reader check 17 uses, extended upward because
# a `locals` block is not a flat map of scalars (`locals_body`/`locals_attrs`/
# `value_end` are the same scan, one level deeper) — and the reconstruction
# ASSERTS the inputs the HCL reads (TF_DERIVATION) instead of trusting them: a root
# that stops reading the rows, or the routes, is a finding rather than a comparison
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
# SecurityPolicy, the Edge ParentRef). The hostname is what the message leads
# with, because a set comparison is about names.
TF_CLOUDFLARE = "terraform/cloudflare"
TF_CLOUDFLARE_LOCALS = f"{TF_CLOUDFLARE}/locals.tf"
TF_CLOUDFLARE_VARIABLES = f"{TF_CLOUDFLARE}/variables.tf"

# The two hand-written exception sets, each paired with the ONE Cloudflare
# surface it feeds (locals.tf). Legitimate because a non-HTTP tunnel origin and
# an R2 custom domain have no HTTPRoute, hence no App Registry row, hence no
# derivation that could reach them.
TF_EXTRA_SETS = {
    "extra_gated_hosts": "the Access applications in access.tf",
    "extra_bypass_hosts": "the zone WAF skip rule in waf.tf",
}

# Names Terraform ENFORCES, all of them derived. A hostname literal in one of
# these expressions is a hand-written member of a derived set.
TF_DERIVED_SETS = {
    "bypass_hosts": "the route-derived half of the WAF skip",
    "bypass_host_list": "the zone WAF skip rule in waf.tf",
    "gated_hosts": "the Access applications in access.tf",
}

# The attributes the reconstruction models, each with the tokens that prove it
# still reads the same input. A check that models a derivation must assert the
# derivation is the one it models: change `app_hosts` to a different glob, or
# stop merging the pivot's rows into `gate_class`, and the comparison below
# would be describing a root that no longer exists — silently, in the direction
# that reads as a pass.
TF_DERIVATION = {
    "app_rows": ("clusters/home/app-registry.yaml",),
    "infra_rows": ("clusters/home/infra-pivot.yaml",),
    "app_hosts": ('fileset("${local.repo}/apps"', "*/httproute.yaml"),
    "infra_hosts": ('fileset("${local.repo}/infrastructure"', "*/httproute.yaml"),
    "gate_class": ("local.app_rows", "local.infra_rows", "row.edge"),
    "all_route_hosts": ("local.app_hosts", "local.infra_hosts"),
    "bypass_hosts": ("local.all_route_hosts", "local.gate_class"),
    "bypass_host_list": ("local.bypass_hosts", "local.extra_bypass_hosts"),
    "gated_hosts": ("local.all_route_hosts", "local.gate_class", "local.extra_gated_hosts"),
}

HCL_INTERPOLATION_RE = re.compile(r"\$\{([^{}]*)\}")
HCL_LOCAL_REF_RE = re.compile(r"\blocal\.([A-Za-z_]\w*)")
HCL_CONTAINS_LIST_RE = re.compile(r"contains\(\s*\[([^\]]*)\]")
HCL_NEGATED_CONTAINS_RE = re.compile(r"!\s*contains\(")


# What an exception-set expression may be built from, as tokens OUTSIDE its string
# literals: `toset([...])` around a comma-separated list of literals, and nothing
# else. This is the ONE shape `locals.tf` writes both exception sets in, and the
# comparison reads members ONLY out of it — a `var.`/`local.` reference, another
# function or a bare identifier is a piece whose members this reader cannot see,
# and `_cf_exception_shape` names it rather than letting the literals beside it
# stand in for the set.
EXCEPTION_LIST_RE = re.compile(r"^toset\(\s*\[\s*\]\s*\)$|^(?:toset\(\s*)?\[\s*(?:\"(?:[^\"\\]|\\.)*\"\s*,?\s*)+\](?:\s*\)?$)")
HCL_OUTSIDE_STRINGS_RE = re.compile(r'"(?:[^"\\]|\\.)*"|([^\"]+)')


def _cf_exception_shape(expr: str, name: str) -> str | None:
    """Why `expr` is not an exception set this check can read in full, or None.

    An exception set (`extra_gated_hosts`, `extra_bypass_hosts`) is the ONE place
    a hostname is legitimately hand-written, so it is written as a literal list and
    read as one. Anything else in the expression — `toset(var.tunnel_exceptions)`,
    `setunion(toset([...]), var.more)` — has members this reader cannot see: the
    variable's default lives in `variables.tf` and is never compared against a
    row, and a `local.` is a derivation. Reproduced on the real tree (the #333
    review): `extra_bypass_hosts = toset(var.tunnel_exceptions)` with a default
    naming an `sso` row's hostname left the gate GREEN while that row's WAF skip
    was written by hand — the "second opinion about a row" finding, missed.

    Read CLOSED: the expression must be nothing but `toset(["…", …])`, and every
    token outside the literals must be one of `toset`, `[`, `]`, `,`. What is
    returned is the finding text, naming the first piece that is none of those —
    the repair is either to inline the names or to teach the check the new shape,
    and a reader needs to know WHICH piece to start from. `None` means the whole
    expression is the modelled shape (an empty list included: that is a real,
    readable, empty set).
    """
    stripped = expr.strip()
    if EXCEPTION_LIST_RE.match(stripped):
        return None
    outside = "".join(
        m.group(1) or "" for m in HCL_OUTSIDE_STRINGS_RE.finditer(stripped)
    )
    residue = sorted(
        {
            token
            for token in re.split(r"[\s,\[\]()]+", outside)
            if token and token != "toset"
        }
    )
    named = ", ".join(repr(t) for t in residue) if residue else repr(stripped[:40])
    return (
        f"{TF_CLOUDFLARE_LOCALS}: `{name}` — this shape is not modelled: check 18 reads an "
        f"exception set as `toset([\"<name>.${{var.zone_name}}\", …])` and nothing "
        f"else, and this expression also has {named}, whose members it cannot see "
        f"(a variable default is never compared against a row, a `local.` is a "
        f"derivation). The set is NOT compared, on purpose: reading the literals "
        f"beside it as if they were the whole set is how a hand-written exemption of "
        f"a row's own hostname went green (#333 review). Inline the names, or teach "
        f"check 18 the new shape"
    )


def zone_expand(literal: str, zone: str) -> str | None:
    """One HCL literal with `${var.zone_name}` spliced in, or None.

    Every exception-set entry is written with the zone interpolated, so the
    comparison needs the zone's VALUE — read from `variables.tf`'s own default,
    the same way check 17 reads `cluster_name` rather than assuming it. Any
    other interpolation (`${var.other}`) is unresolvable here and answered with
    None: the alternative is a set that silently omits the name.
    """
    text = HCL_INTERPOLATION_RE.sub(
        lambda m: zone if m.group(1).strip() == "var.zone_name" else m.group(0), literal
    )
    return None if "${" in text else text


def is_zone_hostname(name: str, zone: str) -> bool:
    """True when `name` is the zone itself or a name inside it."""
    return name == zone or name.endswith("." + zone)


# A tiny HCL EXPRESSION reader for the `locals` block, and the composition it models.
#
# WHY A PARSER RATHER THAN MORE REGEXES. `TF_DERIVATION` asserted that references still
# APPEAR in an attribute's text, which is a provenance check and not a semantics one:
# `setunion(…, local.extra_gated_hosts)` → `setsubtract(…, local.extra_gated_hosts)` keeps
# every token and inverts the surface (`router-ssh` drops out of the Access applications);
# `setunion` → `setintersection` on `bypass_host_list` turns the WAF skip into the
# intersection of a route-derived set with a non-route exception set — the empty set — so
# every native/machine name is challenged, the 2026-10-30 outage reached by editing an
# operator instead of a filter. Both reproduced on the real `locals.tf` with the gate
# GREEN (#333 review, A8). A regex over the text cannot tell those apart from the real
# shape; a reader that turns the expression into structure can, and the model below
# RECOGNISES only the structures the file uses — `setunion`, `toset`, `flatten`, `sort`,
# `tolist`, one `for … if` comprehension filtered on `contains([...], lookup(...))`, and
# `local.`/`var.` references — and answers "this shape is not modelled" for everything
# else. That is the proportion the review asked for: a handful of shapes, refused loudly.
#
# The parse is intentionally shallow and total: it never raises on well-formed HCL it
# does not understand, it produces a node the recogniser then declines to match. The
# ONE thing it refuses is text it cannot tokenise at all (an unclosed string, a stray
# bracket), which the recogniser treats as unmodelled too.


# ------------------------------------------------------- the composition model
# The three attributes Terraform ENFORCES (TF_DERIVED_SETS), each with the structure this
# check recognises. Written as a predicate over the parsed node so the shape is stated once
# and the finding can say precisely which piece did not match.
#
#   bypass_hosts       toset(flatten([for owner, hosts in local.all_route_hosts : hosts
#                                    if contains([C…], lookup(local.gate_class, owner, ""))]))
#                      — the routes whose owner's class is in C, as a flat set. The filter
#                      KEEPS C.
#   gated_hosts        setunion(toset(flatten([for owner, hosts in local.all_route_hosts : hosts
#                                    if !contains([C…], lookup(local.gate_class, owner, ""))])),
#                            local.extra_gated_hosts)
#                      — the routes whose owner's class is NOT in C, UNION the hand-written
#                      exceptions. The filter EXCLUDES C: the complement.
#   bypass_host_list   sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))
#                      — the route-derived skip set UNION its exceptions, ordered for waf.tf.
#
# `local.all_route_hosts`, `local.gate_class` and `local.extra_*` are themselves derived
# (TF_DERIVATION asserts their inputs), so the model stops at the reference: it checks
# THAT the composition reads them, not what they compute — one level, because that is
# the level an operator swap lives at.

def _is_call(node, name: str, arity: int | None = None) -> bool:
    return (
        node is not None
        and node.kind == "call"
        and node.name == name
        and (arity is None or len(node.args) == arity)
    )


def _is_ref(node, name: str) -> bool:
    return node is not None and node.kind == "ref" and node.name == name


def _class_filter(node, negated: bool):
    """Match `contains([c…], lookup(local.gate_class, <var>, ""))`, under `!` or not.

    Returns (matched, classes_read). The class LIST is read, not judged: which classes
    a surface keeps is the comparison's question, answered per host against the rows
    (a filter narrowed to `["native"]` reports the `machine` names it challenges, which
    says more than a refusal would). What is judged HERE is the lookup: a filter that
    does not place a route under its owner's ROW (`lookup(local.gate_class, owner, "")`)
    is not the class filter at all.
    """
    if negated:
        if not (_is_call(node, "!") and len(node.args) == 1):
            return False, ()
        node = node.args[0]
    elif _is_call(node, "!"):
        return False, ()
    if not _is_call(node, "contains", 2):
        return False, ()
    lst, lookup = node.args
    if lst.kind != "list" or not _is_call(lookup, "lookup", 3):
        return False, ()
    if not (_is_ref(lookup.args[0], "local.gate_class") and lookup.args[1].kind == "ref"):
        return False, ()
    if not (lookup.args[2].kind == "string" and lookup.args[2].text == '""'):
        return False, ()
    if any(it.kind != "string" for it in lst.items):
        return False, ()
    return True, tuple(it.text[1:-1] for it in lst.items)


def _route_comprehension(node, negated: bool | None = None):
    """Match `toset(flatten([for owner, hosts in local.all_route_hosts : hosts if FILTER]))`.

    The comprehension's key may be named anything; its VALUE must be the ranged value
    (`hosts`) and the thing ranged must be `local.all_route_hosts`, because that is the
    map keyed by route OWNER — the one place a hostname is placed under a row. The
    filter is the class filter (`_class_filter`); `negated` pins which polarity when
    given, and None accepts either and reports the one found. Returns
    `(matched, classes_read, negated_read)`.
    """
    if not (_is_call(node, "toset", 1) and _is_call(node.args[0], "flatten", 1)):
        return False, (), False
    comp = node.args[0].args[0]
    if comp is None or comp.kind != "comp":
        return False, (), False
    key, val, iterated, value, cond = comp.body
    if not (_is_ref(iterated, "local.all_route_hosts") and _is_ref(value, val) and key):
        return False, (), False
    if cond is None:
        return False, (), False
    for polarity in ((negated,) if negated is not None else (False, True)):
        matched, read = _class_filter(cond, negated=polarity)
        if matched:
            return True, read, polarity
    return False, (), False


def _composition_problem(name: str, expr: str, node) -> str | None:
    """Why `name`'s expression is not the composition this check models, or None.

    The three shapes are matched in full; a mismatch anywhere is the same finding,
    with the CALLEE that was met where the model expected another one — the piece a
    reader has to look at first. Text that did not even tokenise is unmodelled too.
    """

    def unmodelled(met: str) -> str:
        return (
            f"{TF_CLOUDFLARE_LOCALS}: `{name}` — this shape is not modelled: check 18 models "
            f"this set as {TF_MODELLED_SHAPE[name]}, and reads nothing else on purpose — a "
            f"set composed by an operator it does not model is UNKNOWABLE offline, and "
            f"comparing it as if it were empty is how a `setunion` → `setsubtract` on "
            f"`gated_hosts` (every exception silently off the Access surface) and a "
            f"`setunion` → `setintersection` on `bypass_host_list` (every native/machine name "
            f"back under the challenge — the 2026-10-30 outage) both stayed green (#333 "
            f"review). Here the expression has {met!r} where the modelled shape does not. "
            f"Teach the check the new shape, or keep the one it models"
        )

    if node is None:
        return unmodelled(expr.strip()[:40])
    if name == "bypass_hosts":
        ok = _route_comprehension(node)[0]
        if ok:
            return None
        callee = node.name if node.kind == "call" else node.kind
        return unmodelled(callee)
    if name == "gated_hosts":
        if not _is_call(node, "setunion", 2):
            return unmodelled(node.name if node.kind == "call" else node.kind)
        # Either polarity is the modelled SHAPE; which one `gated_hosts` keeps is the
        # comparison's judgement (the polarity finding, and every host it moves).
        ok = _route_comprehension(node.args[0])[0]
        if not ok:
            return unmodelled(
                node.args[0].name if node.args[0].kind == "call" else node.args[0].kind
            )
        if not _is_ref(node.args[1], "local.extra_gated_hosts"):
            return unmodelled(
                node.args[1].name if node.args[1].kind == "ref" else node.args[1].kind
            )
        return None
    if name == "bypass_host_list":
        if not (_is_call(node, "sort", 1) and _is_call(node.args[0], "tolist", 1)):
            return unmodelled(node.name if node.kind == "call" else node.kind)
        union = node.args[0].args[0]
        if not _is_call(union, "setunion", 2):
            return unmodelled(union.name if union.kind == "call" else union.kind)
        first, second = union.args
        if not (_is_ref(first, "local.bypass_hosts") and _is_ref(second, "local.extra_bypass_hosts")):
            return unmodelled(
                ", ".join(a.name or a.kind for a in (first, second))
            )
        return None
    return unmodelled(name)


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


@dataclass(frozen=True)
class CfComposition:
    """What `_cf_composition` read of the three enforced attributes.

    `composed[name]` is True only when the WHOLE expression is the modelled shape:
    the operators, the comprehension's filter and the references. A False one is a
    finding in `findings` and contributes NOTHING to the comparison — its members are
    unknowable offline, and a set compared as if it were empty is the finding-free
    inversion this model exists to refuse. `filters[name]` carries the class list
    and polarity each route comprehension READS, so the comparison places a host by
    the filter the file writes rather than by the one the check assumes.
    """

    composed: dict[str, bool]
    filters: dict[str, tuple[tuple[str, ...], bool]]
    findings: list[Finding]

    @classmethod
    def of(cls, attrs: dict[str, str], quiet: frozenset[str] = frozenset()) -> "CfComposition":
        """Read the three enforced attributes; `quiet` names those whose refusal is not printed.

        A name in `quiet` is still MODELLED — `composed[name]` is False for an unmodelled
        shape, so the comparison still places no host on it — but its finding is left out,
        for a caller that has already reported that attribute more specifically (a literal
        member, a dropped input). One edit, one finding.
        """
        composed: dict[str, bool] = {}
        filters: dict[str, tuple[tuple[str, ...], bool]] = {}
        findings: list[Finding] = []
        for name in TF_DERIVED_SETS:
            expr = attrs.get(name)
            if expr is None:
                continue  # `_cf_shape`'s input assertion reports the missing name
            problem = _composition_problem(name, expr, tfread.hcl_parse(expr).value)
            composed[name] = problem is None
            if problem:
                if name not in quiet:
                    findings.append(_find("edge", problem))
                continue
            if name in ("bypass_hosts", "gated_hosts"):
                # The route comprehension is the whole expression for `bypass_hosts`
                # and the FIRST argument of `gated_hosts`' union; the polarity is
                # read AS WRITTEN, never the one this surface is expected to have —
                # the comparison judges the difference, per host.
                node = tfread.hcl_parse(expr).value
                matched, read, negated = _route_comprehension(
                    node if name == "bypass_hosts" else node.args[0]
                )
                if matched:
                    filters[name] = (read, negated)
        return cls(composed=composed, filters=filters, findings=findings)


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

    # -- the locals block carrying the derivation ---------------------------
    locals_text = tfread.hcl_without_comments(snap.read_text(snap.abs(TF_CLOUDFLARE_LOCALS)))
    body = tfread.hcl_locals_body(locals_text)
    if body.reason is tfread.Reason.ABSENT:
        out.append(
            _find(
                "edge",
                f"{TF_CLOUDFLARE_LOCALS}: no `locals {{ ... }}` block — the Gate Class derivation "
                f"(both Cloudflare surfaces, ADR-0020) is not in this file any more, so there is "
                f"nothing to compare the rows against",
            )
        )
        return out
    if body.reason is tfread.Reason.UNBALANCED:
        out.append(
            _find(
                "edge",
                f"{TF_CLOUDFLARE_LOCALS}: the `locals` block's braces do not balance — refusing to "
                f"compare against a half-read derivation",
            )
        )
        return out
    attrs = tfread.hcl_locals_attrs(body.value)
    if not attrs.ok:
        out.append(
            _find(
                "edge",
                f"{TF_CLOUDFLARE_LOCALS}: the `locals` body is not a shape this reader can "
                f"attribute — fix the shape or teach check 18 (the reader is check 17's, one "
                f"level up: it accepts multi-line expressions, not heredocs)",
            )
        )
        return out

    # From here the check is TWO seams, each a function of what was read above:
    # the derivation's SHAPE (`_cf_shape`: is this root the one the check models?)
    # and the comparison (`_cf_compare`: what it enforces, against the rows). Split
    # because they fail differently — the first answers "can I judge this at all",
    # the second "is it right" — and because `cloudflare_sets` was one 390-line
    # body changing for nine unrelated reasons. Assembly is all that is left here.
    #
    # The shape pass runs WHATEVER the zone says, because its first half judges the
    # root rather than hostnames (which inputs it reads, which locals it names) —
    # that half used to run before the zone gate too, and a root that stopped
    # reading its rows must be reported even when the zone is unreadable. The
    # hostname-bearing half, and the comparison, need the zone; the shape pass
    # takes `None` to mean "skip those" and this returns once it has spoken.
    shape = _cf_shape(attrs.value, zone)
    out.extend(shape.findings)
    if zone is None:
        return out  # every hostname below is expressed against the zone
    out.extend(_cf_compare(snap, shape))
    return out


@dataclass(frozen=True)
class CfShape:
    """What `_cf_shape` read of a `locals` block, plus what it could not read.

    Every member is the input `_cf_compare` needs, so a value the shape pass could
    not read is `None`/absent HERE rather than a silently empty set there — the
    distinction check 17's "empty-set trap" note is about. `findings` are the
    shape findings themselves, reported before the comparison's.
    """

    findings: list[Finding]
    # The hand-written exception sets that were read in full, keyed by attribute.
    extras: dict[str, set[str]]
    # (classes, negated) per class filter, or None where the filter was unreadable.
    skip_filter: tuple[set[str], bool] | None
    gated_filter: tuple[set[str], bool] | None
    # What the three enforced attributes are COMPOSED of (`CfComposition`): a set
    # whose expression is not the modelled shape is unmodelled there, and the
    # comparison then places no host on that surface — see `_cf_compare`.
    composition: "CfComposition | None" = None


def _hostnames(
    attrs: dict[str, str], name: str, zone: str, require_zone: bool
) -> Iterator[tuple[str | None, str]]:
    """(hostname, raw-literal) per string in `attrs[name]`, expanded against `zone`.

    `(None, raw)` for a literal this reader cannot resolve. `require_zone`
    distinguishes the two kinds of expression that carry hostnames: an exception
    SET is nothing but zone hostnames, so a literal that is not one is the finding
    itself (a typo exempts nothing); a DERIVED set also carries class names
    (`contains(["native", "machine"], …)`), so only zone hostnames are members
    there.
    """
    expr = attrs.get(name)
    if expr is None:
        return
    for literal in tfread.hcl_string_literals(expr):
        resolved = zone_expand(literal, zone)
        if resolved is None:
            yield None, literal
        elif not require_zone or is_zone_hostname(resolved, zone):
            yield resolved, literal


def _cf_shape(attrs: dict[str, str], zone: str | None) -> CfShape:
    """THE DERIVATION'S SHAPE: is this root the one the check models?

    Everything here is a judgement about `locals.tf` alone — no row, no route. A
    finding means the comparison below cannot trust the sets it would derive, and
    each one is phrased as the repair. What is READ (and handed on in `CfShape`)
    is only what was readable in full; an expression this pass could not read is
    absent from the result, never present as an empty set.

    `zone` is None when `variables.tf` did not yield one (already reported): the
    half that expands hostnames is then skipped — exactly as the whole tail of
    this check used to be — while the input and reference assertions still run,
    because they judge the root and not a name.
    """
    out: list[Finding] = []

    # -- the derivation's inputs, asserted rather than assumed --------------
    for name, tokens in TF_DERIVATION.items():
        expr = attrs.get(name)
        if expr is None:
            out.append(
                _find(
                    "edge",
                    f"{TF_CLOUDFLARE_LOCALS}: the locals block declares no `{name}` — check 18 "
                    f"reconstructs the Gate Class derivation from these names, so one going away "
                    f"silently disables the comparison",
                )
            )
            continue
        missing = [t for t in tokens if t not in expr]
        if missing:
            out.append(
                _find(
                    "edge",
                    f"{TF_CLOUDFLARE_LOCALS}: `{name}` no longer names {missing} — check 18 models "
                    f"this derivation, and a root that stopped reading that input would make the "
                    f"comparison describe a derivation that no longer exists (teach the check the "
                    f"new shape rather than leaving the old one green)",
                )
            )

    # A reference to a local the block does not declare is a root that cannot
    # plan — and, worse for this check, a set whose members are unknowable.
    for name, expr in attrs.items():
        for ref in sorted(set(HCL_LOCAL_REF_RE.findall(expr))):
            if ref not in attrs:
                out.append(
                    _find(
                        "edge",
                        f"{TF_CLOUDFLARE_LOCALS}: `{name}` reads local.{ref}, which this block "
                        f"does not declare — `terraform plan` fails on it, and the hostname set "
                        f"it feeds is unknowable offline",
                    )
                )

    if zone is None:
        return CfShape(out, {}, None, None)  # nothing below is readable without the zone

    # -- the hand-written exception sets: legitimate INPUTS -----------------
    extras: dict[str, set[str]] = {}
    for name, surface in TF_EXTRA_SETS.items():
        if name not in attrs:
            out.append(
                _find(
                    "edge",
                    f"{TF_CLOUDFLARE_LOCALS}: no `{name}` — the hand-written exception set "
                    f"{surface} is fed by is gone, so every name no derivation can reach (the "
                    f"non-HTTP tunnel origin, the R2 custom domain — CONTEXT.md \"Gate Class\") "
                    f"silently loses its exemption",
                )
            )
            continue
        usable: set[str] = set()
        for host, raw in _hostnames(attrs, name, zone, require_zone=False):
            if host is None:
                out.append(
                    _find(
                        "edge",
                        f"{TF_CLOUDFLARE_LOCALS}: {name} names {raw!r}, which check 18 cannot "
                        f"resolve — only ${{var.zone_name}} is expanded (from its default in "
                        f"{TF_CLOUDFLARE_VARIABLES}), so this entry's hostname is unknowable and "
                        f"the comparison would silently omit it",
                    )
                )
                continue
            if host == "*" or host.startswith("*."):
                out.append(
                    _find(
                        "edge",
                        f"{TF_CLOUDFLARE_LOCALS}: {name} contains the wildcard {host!r} — that "
                        f"exempts every name in the zone, which is the wildcard gate ADR-0020 "
                        f"retired (it also caught Cloudflare-edge names this repo cannot "
                        f"classify). Name the origins individually",
                    )
                )
                continue
            if not is_zone_hostname(host, zone):
                out.append(
                    _find(
                        "edge",
                        f"{TF_CLOUDFLARE_LOCALS}: {name} contains {host!r}, which is not a "
                        f"hostname in {zone} — the tunnel serves no such name, so the entry "
                        f"exempts nothing and only a plan diff would ever say so",
                    )
                )
                continue
            usable.add(host)
        # FAIL CLOSED on the set's SHAPE: an expression that is not the modelled
        # `toset([...])` is left OUT of the comparison entirely rather than emptied.
        # The literals beside an unreadable piece are not the set — `setunion(toset([...],
        # var.more)` has two readable names and a third this reader never sees — and a
        # partial set compared as a whole one is the finding this check missed
        # (reproduced: a variable default naming an `sso` row's hostname, gate GREEN).
        # The finding above names the piece; this is the refusal. A literal that IS
        # in the list but does not resolve (`${var.other_name}`) is different: it is
        # one reported member of an otherwise readable list, and the rest of that
        # list is still compared — which is what the case above has always asserted.
        shape_problem = _cf_exception_shape(attrs[name], name)
        if shape_problem:
            out.append(_find("edge", shape_problem))
            continue
        extras[name] = usable

    # -- a hand-written member of a DERIVED set -----------------------------
    for name, surface in TF_DERIVED_SETS.items():
        for host, raw in _hostnames(attrs, name, zone, require_zone=True):
            if host is None:
                out.append(
                    _find(
                        "edge",
                        f"{TF_CLOUDFLARE_LOCALS}: `{name}` names {raw!r}, which check 18 cannot "
                        f"resolve — a set whose member is unknowable is not compared, so it is "
                        f"reported rather than skipped",
                    )
                )
                continue
            out.append(
                _find(
                    "edge",
                    f"{TF_CLOUDFLARE_LOCALS}: `{name}` ({surface}) names {host} LITERALLY, so "
                    f"Terraform enforces a name the rows do not derive — that set is built from "
                    f"references (the rows, the routes, the two extra_* sets), and a hand-written "
                    f"member is the per-name tunnel allowlist coming back (ADR-0020): add the row, "
                    f"or add the name to extra_gated_hosts/extra_bypass_hosts with a comment "
                    f"saying why no derivation reaches it",
                )
            )

    # -- how the enforced sets are COMPOSED, and what each filter keeps -------
    # The composition first (`CfComposition`): a set built by an operator this check
    # does not model is unknowable, and its refusal finding is the whole answer for
    # that surface. Only a set whose comprehension IS the modelled class filter has a
    # class list and a polarity worth judging — the model hands both back as written.
    #
    # Then the polarity, which is a judgement rather than a read: `bypass_hosts`
    # KEEPS the classes in its `contains([...])` list, `gated_hosts` keeps the ones
    # its `!contains` EXCLUDES. Reading both — rather than assuming one implies the
    # other — is what makes the only interesting drift visible: the two filters
    # going out of step leaves a hostname on neither surface, or on both.
    # One finding per edit: a set whose provenance or whose literal membership is
    # already reported above does not get the composition's refusal as well. The
    # composition is still marked unmodelled for that set, so the comparison places
    # no host on it — the refusal is in the RESULT, just not printed twice.
    already_reported = {
        f.msg.split("`")[1] for f in out if f.msg.startswith(TF_CLOUDFLARE_LOCALS) and "`" in f.msg
    }
    composition = CfComposition.of(attrs, quiet=already_reported)
    out.extend(composition.findings)
    skip_filter = _cf_class_filter(attrs, "bypass_hosts", composition, out)
    gated_filter = _cf_class_filter(attrs, "gated_hosts", composition, out)

    return CfShape(
        findings=out,
        extras=extras,
        skip_filter=skip_filter,
        gated_filter=gated_filter,
        composition=composition,
    )


def _cf_class_filter(
    attrs: dict[str, str], name: str, composition: "CfComposition", out: list[Finding]
) -> tuple[set[str], bool] | None:
    """(classes, negated) for the class filter `name`'s comprehension keeps, or None.

    The filter comes from `CfComposition`, which read the comprehension as structure:
    `(classes, negated)` as written, when the comprehension is the modelled class
    filter. None — and a finding — when it is not, because a filter the model could
    not place under a row is one the comparison cannot apply either. The polarity
    finding is unchanged: `bypass_hosts` KEEPS its classes, `gated_hosts` is the
    complementary filter, and one inversion of polarity is exactly the 2026-10-30
    decision — losing it silently swaps both surfaces.
    """
    read = composition.filters.get(name)
    if read is None:
        # Unmodelled, or modelled with no `if` at all: either way the composition pass
        # (or the provenance pass before it) has already said so about THIS attribute,
        # and a second finding for the same edit would read as a second repair. Silent
        # here; None is what keeps the comparison from placing a host under a filter
        # nobody read.
        return None, False
    classes, negated = set(read[0]), read[1]
    if not classes:
        out.append(
            _find(
                "edge",
                f"{TF_CLOUDFLARE_LOCALS}: `{name}` carries no `contains([...], …)` Gate Class "
                f"filter — check 18 cannot read which classes that Cloudflare surface is "
                f"derived from, so the names it would enforce are unknowable",
            )
        )
    elif negated != (name == "gated_hosts"):
        # `bypass_hosts` KEEPS its classes, `gated_hosts` is the complementary
        # filter — one inversion of polarity is exactly the 2026-10-30
        # decision, and losing it silently swaps both surfaces. The polarity
        # sentence differs per surface, so it is picked into a local rather than
        # written as a conditional inside the f-string.
        polarity = (
            "gated_hosts is the COMPLEMENT of the native/machine filter"
            if name == "gated_hosts"
            else "bypass_hosts KEEPS its native/machine classes"
        )
        out.append(
            _find(
                "edge",
                f"{TF_CLOUDFLARE_LOCALS}: `{name}`'s class filter is "
                f"{'negated' if negated else 'not negated'}, but "
                f"{polarity} "
                f"(ADR-0020 §9: the WAF skip is the class, the Access application is "
                f"everything else) — inverting this is how a whole class moves to the wrong "
                f"gate",
            )
        )
    return classes, negated


def _cf_compare(snap: Snapshot, shape: CfShape) -> list[Finding]:
    """WHAT TERRAFORM WILL ENFORCE, against what the rows say.

    The second seam: every judgement here needs the rows or the routes, which is
    what makes it a comparison rather than a shape assertion. Takes what
    `_cf_shape` could read — and only that: a filter or a composed set the shape
    pass refused is absent from `shape`, and a host it would have placed is then
    placed on NEITHER surface here rather than guessed at.
    """
    out: list[Finding] = []
    extras = shape.extras
    tf_skip_classes, skip_negated = shape.skip_filter or (None, False)
    tf_gated_classes, gated_negated = shape.gated_filter or (None, False)
    # A surface whose set is composed by an operator the model refused is UNKNOWABLE,
    # not empty: `_cf_shape` has reported the refusal, and this seam neither places a
    # host on that surface nor reports a per-host disagreement about it — "Terraform
    # would CHALLENGE it" would be a guess about a set nobody read. Both halves of the
    # skip surface must be modelled for it to be known: `bypass_hosts` derives the
    # route names and `bypass_host_list` is what waf.tf renders.
    composed = (shape.composition.composed if shape.composition else {}) or {}
    skip_unknown = not (composed.get("bypass_hosts") and composed.get("bypass_host_list"))
    gated_unknown = not composed.get("gated_hosts")

    # -- the rows, keyed for the comparison ---------------------------------
    # One derivation for "every row" (`all_rows`), with the pivot's rows kept beside
    # it because the absence rule below is asked of a PIVOT row alone.
    registered = all_rows(snap)
    pivot = {r["name"]: r for r in pivot_rows(snap)}
    hosts_by_owner = route_hosts(snap)
    owner_of = {host: owner for owner, hosts in hosts_by_owner.items() for host in hosts}

    def row_of(owner: str) -> dict | None:
        return registered.get(owner)

    # A row whose class is out of the vocabulary is NOT reported here: check 1b's row
    # schema owns that judgement for BOTH ResourceSets, from one `value_problems`
    # entry, and its message carries the Cloudflare consequence this check used to
    # state in a second finding. One typo, one finding — a reader who saw both would
    # read two repairs into one. All this check does with such a row is decline to
    # derive anything from it (`if cls not in VALID_EDGE: continue`, below), because
    # a class outside Terraform's filters classifies nothing on either side.
    #
    # An ABSENT class is still this check's, in one narrow case: a PIVOT row that owns
    # a route. Absence is legal on a row with no route (`infrastructure/edge` says so
    # in a comment — its only route is a scratch one, and a class there would gate a
    # name the staged window exists to measure), check 4b asks the question of App
    # Registry rows only, and 1b requires only the fields its template reads (`edge`
    # is read outside both templates). Terraform's `gate_class` is `try(row.edge, "")`
    # for BOTH registries, so an unclassed route-bearing pivot row lands on the ACCESS
    # side of the complement filter — the same outage the typo above causes, arrived at
    # by leaving the field out rather than by misspelling it.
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
    # Both sides take the hand-written exception sets in, because they are
    # INPUTS to the derivation, not drift (CONTEXT.md "Gate Class"): a name no
    # derivation can reach — a non-HTTP tunnel origin, an R2 custom domain — is
    # legitimately on a surface the rows say nothing about. A name that
    # CONTRADICTS a row is judged once, below, instead of twice.
    tf_gated = set(extras.get("extra_gated_hosts", set())) if not gated_unknown else set()
    tf_skip = set(extras.get("extra_bypass_hosts", set())) if not skip_unknown else set()
    rules_gated = set(extras.get("extra_gated_hosts", set()))
    rules_skip = set(extras.get("extra_bypass_hosts", set()))
    for owner, hosts in hosts_by_owner.items():
        row = row_of(owner)
        if row is None:
            continue  # no registration at all — check 1's finding, not a Cloudflare one
        cls = row.get("edge")
        # A row this check cannot place: no class at all (reported above when it owns a
        # route), or one outside the four (check 1b's finding, for either ResourceSet).
        if cls not in VALID_EDGE:
            continue
        if not skip_unknown and tf_skip_classes is not None and (cls in tf_skip_classes) != skip_negated:
            tf_skip |= hosts
        if not gated_unknown and tf_gated_classes is not None and (cls in tf_gated_classes) != gated_negated:
            tf_gated |= hosts
        if cls in {"native", "machine"}:
            rules_skip |= hosts
        else:
            rules_gated |= hosts

    for name, surface in TF_EXTRA_SETS.items():
        for host in sorted(extras.get(name, set())):
            owner = owner_of.get(host)
            row = row_of(owner) if owner else None
            cls = (row or {}).get("edge")
            if cls not in VALID_EDGE:
                continue  # no route at all: the legitimate non-HTTP / custom-domain case
            contradicts = name == "extra_bypass_hosts" and cls in {"gated", "sso"}
            contradicts = contradicts or (name == "extra_gated_hosts" and cls in {"native", "machine"})
            if contradicts:
                out.append(
                    _find(
                        "edge",
                        f"{TF_CLOUDFLARE_LOCALS}: {name} names {host}, but the row owning that "
                        f"route ({owner}) classifies it `{cls}` — an exception is an input for a "
                        f"name no derivation can reach (a non-HTTP tunnel origin, an R2 custom "
                        f"domain), never a second opinion about a name the rows already classify "
                        f"(CONTEXT.md \"Gate Class\", ADR-0020 §9: {surface})",
                    )
                )

    for host in sorted(tf_gated | tf_skip | rules_gated | rules_skip):
        want_gated, is_gated = host in rules_gated, host in tf_gated
        want_skip, is_skip = host in rules_skip, host in tf_skip
        disagreement: list[str] = []
        if not gated_unknown:
            if is_gated and not want_gated:
                disagreement.append(
                    "Terraform would put an Access application in front of it, but no row "
                    "classifies it gated/sso — a browser gate on a name nobody asked to gate"
                )
            if want_gated and not is_gated:
                disagreement.append(
                    "Terraform would leave it EDGE-OPEN although its row says the Edge Gate "
                    "applies (gated/sso) — the polarity ADR-0020 inverted, silently"
                )
        if not skip_unknown:
            if is_skip and not want_skip:
                disagreement.append(
                    "Terraform would exempt it from the zone WAF, but no native/machine row and "
                    "no hand-written exception accounts for it (ADR-0020 §9)"
                )
            if want_skip and not is_skip:
                disagreement.append(
                    "Terraform would CHALLENGE it although its row says native/machine — a "
                    "client with no browser cannot solve the geo challenge, so that is a 403 "
                    "and not a gate (the 2026-10-30 flux-webhook outage)"
                )
        if not disagreement:
            continue
        owner = owner_of.get(host)
        row = row_of(owner) if owner else None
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
ORDER = (
    registry,
    row_schema,
    substrate,
    db_sets,
    pivot,
    registration_graph,
    gate_classes,
    ext_auth_source,
    app_rules,
    build_roots,
    plain_roots,
    namespaces,
    routes,
    vip_ownership,
    storage_classes,
    superpowers,
    egress,
    cloudflare_sets,
    docs,
    key_order,
)
