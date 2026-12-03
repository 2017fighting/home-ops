"""Checks 1, 1b, 2, 4, 4d, 5-9: registration ResourceSets, substrate, dep graph, and app rules."""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Iterator
from dataclasses import dataclass

import yaml
from lintrepo import Finding
from lintrepo import Snapshot

import gateclass
import yamlshape
from . import hostclass
from ._common import (
    OPERATOR_PRUNE_KEY,
    PIVOT,
    PRUNE_DISABLED_KEY,
    REGISTRY,
    _find,
    _read_list,
    _read_mapping,
    _shape_finding,
    all_rows,
    dep_names,
    helmrelease_text,
    helmreleases,
    pivot_rows,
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


def _preferred_field(schema: "RowSchema", field: str, value: object) -> RowProblems:
    """`preferred`: the BARE CNAME target, as a DNS name — not a URL, not `true` (ADR-0052).

    The value IS the resolution target, so the shape is the check: it is copied verbatim into
    `cloudflare_dns_record.preferred[*].content` (`terraform/cloudflare/tunnel.tf`), where a
    scheme (`https://…`), a path, or a trailing dot is either rejected by the API or silently
    becomes a different record. Lower case is required because Terraform compares the string
    to its own state: an upper-case name would show a permanent diff for one record whose
    meaning never changed.
    """
    if isinstance(value, str) and PREFERRED_TARGET_RE.match(value):
        return []
    return [
        (
            schema.label,
            f"declares {field}: {value!r} — expected a bare, lower-case DNS name such as "
            f"`cloudflare.182682.xyz` (ADR-0052). The value is copied straight into the "
            f"record's `content` (`terraform/cloudflare/tunnel.tf`), so a scheme, a path, a "
            f"port, an underscore, a trailing dot or upper case is refused here rather than "
            f"becoming a CNAME that resolves nowhere — and `true` is refused because the field "
            f"carries the target, not a switch (unlike `public: true`, its reader cannot "
            f"invent one)",
        )
    ]


def _public_field(schema: "RowSchema", field: str, value: object) -> RowProblems:
    """`public`: bare `true`, and only `true` — absent is how a row stays private (ADR-0051)."""
    if value is True:
        return []
    return [
        (
            schema.label,
            f"declares {field}: {value!r} — expected bare true, or no `{field}` key at all "
            f"(an absent key IS the no). ADR-0051 legalises exactly `true`, so `false` is "
            f"refused on purpose rather than by oversight: it reads as a decision nobody took, "
            f"and its only reader (`try(row.public, false)` in terraform/cloudflare/locals.tf) "
            f"cannot tell it from the key being absent, so the row would say something the "
            f"derivation never sees — drop the key instead",
        )
    ]


def conjunction_problems(schema: "RowSchema", row: dict, served: Collection[str]) -> RowProblems:
    """Problems a row's fields have only IN COMBINATION — judged on the ROW, not on a value.

    A `RowField.kind` validator is called with `(schema, field, value)` and sees no other key,
    so a rule that spans two fields cannot live in one (it would have to guess at a row it
    cannot see). This is where such a rule goes. There are three: two are ADR-0051's and one
    is ADR-0052's.

    * `public: true` keeps a name on the internet, and only the class whose Gate Class Table
      cell says `public?` may ask — a `gated`/`sso` name behind no Cloudflare Access
      application any more would be an app publishing its own login page to the world, which
      is exactly the state ADR-0051 is leaving.
    * a published row must SERVE a hostname. Terraform derives the tunnel ingress and the DNS
      records from the route files whose directory is named after the row
      (`local.public_hosts`), so a row with no readable `apps/<name>/httproute.yaml` publishes
      NOTHING — the row would say "public" and the derivation would name no host.
    * `preferred` needs `public: true` (ADR-0052), and that one is checked BEFORE the early
      return below: it is the row that early return would otherwise wave through, whose
      target `local.preferred_hosts` never reads.

    `served` is that row's route hostnames (`hostclass.HostClasses.hosts_of`), passed in rather
    than read here so this stays a judgement about a row. A roster that does not declare
    `public` at all is left alone: the unknown-key finding already names the field, and one
    key is one finding.
    """
    # `preferred` (ADR-0052) is judged BEFORE the `public` early return below, because the
    # row that matters here is exactly the one that early return would wave through: a
    # resolution target on a name no record exists for. `local.preferred_hosts` walks the
    # PUBLIC rows, so the target would never be read — a row stating something no derivation
    # sees, which is #331's inert-field failure in a new place.
    problems: RowProblems = []
    if "preferred" in schema.fields and "preferred" in row and row.get("public") is not True:
        problems.append(
            (
                schema.label,
                "declares `preferred` without `public: true` — 优选 only changes HOW a "
                "published name resolves (a DNS-only CNAME at the target instead of a proxied "
                "CNAME at the tunnel, ADR-0052), and a row without `public: true` has no record "
                "at all (ADR-0051) — so `local.preferred_hosts` skips it and the target is "
                "never consulted. Add `public: true`, or drop `preferred`",
            )
        )
    if "public" not in schema.fields or row.get("public") is not True:
        return problems
    if row.get("name") == "authelia":
        problems.append(
            (
                "edge",
                "declares public: true on `authelia` — the IdP answers before any session, so "
                "publishing it means publishing every app's login page, and it would sit in "
                "front of the tailnet-only names it is the issuer for (ADR-0051)",
            )
        )
    klass = gateclass.row(row.get("edge"))
    if klass is not None and klass.public is not gateclass.Public.OPT_IN:
        may = " / ".join(f"`{row_.name}`" for row_ in gateclass.ROWS if row_.public is gateclass.Public.OPT_IN)
        problems.append(
            (
                "edge",
                f"declares public: true on edge: {klass.name!r} — public exposure is legal on "
                f"{may} only (ADR-0051, the Gate Class Table's `public` column): those are the "
                f"classes whose clients cannot join a tailnet. A `gated`/`sso` name is a browser "
                f"app, and with the per-row Cloudflare Access application retired there is no "
                f"edge gate left in front of it — publishing one publishes its own login page "
                f"to the internet. Terraform derives the ingress, DNS and WAF skip from the row "
                f"FIELD and not from the class, so this row would publish a name its class says "
                f"must not be — drop `public`, or make the class `native` if the app really is one",
            )
        )
    if not served:
        problems.append(
            (
                "edge",
                f"declares public: true but no route hostname derives from it — "
                f"`local.public_hosts` (terraform/cloudflare/locals.tf) is built from the "
                f"`spec.hostnames` of `apps/{row.get('name')}/httproute.yaml`, so with that file "
                f"missing, untracked or empty this row publishes NOTHING and the name it meant to "
                f"publish does not resolve at all. Give the app its HTTPRoute, or drop `public` "
                f"until it has one",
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
    _public_field,
    _preferred_field,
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
        "the row's Gate Class (CONTEXT.md, ADR-0020 as amended by ADR-0051) — "
        "gated | sso | native | machine. It renders nothing in Kubernetes: the K8s side "
        "follows from the absence of a bypass rule in authelia's access_control. Since "
        "ADR-0051 it has no Cloudflare consequence either — the public surface is the "
        "row's `public` field, not its class. That root still names it — one line saying "
        "so — because the citation is what records that `edge` has no external reader, and "
        "a silent absence is what a reader has to re-derive",
        readers=("terraform/cloudflare/locals.tf",),
    ),
    "public": RowField(
        _public_field,
        "the row's PUBLIC EXPOSURE (ADR-0051) — `true` or absent, and legal on an `edge: "
        "native`/`machine` row alone (`conjunction_problems` holds that half, because it needs "
        "the row). It renders NOTHING in Kubernetes: Terraform derives the tunnel ingress, the "
        "DNS records and the zone WAF's skip rule from this field (`local.public_hosts`), which "
        "is why its reader is cited outside both templates — and why the same rule requires the "
        "row to SERVE a hostname, or it would publish nothing",
        readers=("terraform/cloudflare/locals.tf",),
    ),
    "preferred": RowField(
        _preferred_field,
        "the row's PREFERRED-IP RESOLUTION (ADR-0052) — a bare DNS name, the community Cloudflare "
        "edge list this row's names CNAME to (`cloudflare.182682.xyz`), or absent. Terraform "
        "then publishes the name's record DNS-ONLY pointing there (`local.preferred_hosts`) "
        "instead of a proxied CNAME at the tunnel, and a Cloudflare for SaaS custom hostname "
        "(`saas.tf`) keeps the name answering from this zone, since a DNS-only answer makes the "
        "CLIENT's resolver choose the edge. Legal only on a public row (`conjunction_problems`): "
        "an unpublished name has no record for the target to answer to. Renders NOTHING in "
        "Kubernetes",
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
        fields=("name", "path", "edge", "public", "preferred", "deps", "extraNsLabels"),
    ),
    RowSchema(
        where=PIVOT,
        template="spec.resources",
        label="pivot",
        fields=("name", "path", "edge", "public", "preferred", "deps", "source", "timeout", "wait"),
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

# A bare DNS name, the shape a CNAME `content` takes: labels of lower-case letters, digits and
# interior hyphens, at least two of them, no trailing dot. Deliberately narrower than RFC 1035
# (no `_`-prefixed labels, no IDN in punycode-encoded form is fine, no upper case) — a
# `preferred` value is copied into a record verbatim (ADR-0052), so the strict shape IS the
# check that keeps a mistyped URL or a zone-relative shorthand from becoming a dead CNAME.
PREFERRED_TARGET_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")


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
    # The route hostnames per owner, read ONCE through the **Host Class** module (#441): a
    # published row must serve at least one, and that is a rule about the row (ADR-0051,
    # `conjunction_problems`). The projection is the module's; the judgement stays here.
    gate = hostclass.HostClasses.of(snap)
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
        spec = _read_mapping(
            out,
            schema.label,
            schema.where,
            doc,
            "spec",
            why="the row set and the template this schema describes cannot be read, so no row "
            "of this ResourceSet is weighed here",
        )
        if spec is None:
            continue
        inputs = _read_list(
            out,
            schema.label,
            schema.where,
            spec,
            "inputs",
            prefix="spec",
            why="every registration row is an entry of it, so this ResourceSet's row set is not "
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
            # THEN the fields against each other: a rule one `kind` cannot see (ADR-0047 D9).
            for label, problem in conjunction_problems(schema, row, gate.hosts_of(name)):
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
        kspec = _read_mapping(
            out,
            "edge",
            REGISTRY,
            res,
            "spec",
            prefix="the app step's resources[]",
            why="the `patches` list lives under it, so whether one of them owns the edge identity "
            "is not weighed here",
        )
        if kspec is None:
            chain_readable = False
            continue
        patches = _read_list(
            out,
            "edge",
            REGISTRY,
            kspec,
            "patches",
            prefix="the app step's ",
            why="the patches this template applies cannot be read, so whether one of them owns the "
            "edge identity is not weighed here",
        )
        if patches is None:
            chain_readable = False
            continue
        for pi, pt in enumerate(patches):
            pt_map = _read_mapping(
                out,
                "edge",
                REGISTRY,
                pt,
                prefix=f"the app step's patches[{pi}]",
                why="a patch entry that is not one applies nothing, so the HTTPRoute "
                "patch this check asserts may be missing",
            )
            if pt_map is None:
                chain_readable = False
                continue
            target = _read_mapping(
                out,
                "edge",
                REGISTRY,
                pt_map,
                "target",
                prefix="the app step's patches[]",
                why="a patch target that is not one names no kind, so whether this is "
                "the HTTPRoute patch that owns the edge identity is not weighed here",
            )
            if target is None:
                chain_readable = False
                continue
            if target.get("kind") == "HTTPRoute":
                edge_patches.append(pt_map)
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
            continue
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
            continue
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
            continue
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
    return out


