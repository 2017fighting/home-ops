"""The Row Schema Model: ResourceSet registration schema and template contract (#331).

PURE INPUTS IN, DIAGNOSTICS OUT — `diagnose(rosters, *, hosts_of, ...)` validates `ROW_FIELDS`
and `SCHEMAS` against each ResourceSet template's actual `inputs.*` / `dig` / `index` reads,
verifies external reader citations, and checks every registration row's fields, types, and
cross-field invariants (ADR-0051/0052). It opens no files, holds no `Snapshot` or `Finding`,
and imports nothing beyond the standard library, `tfread`, `gateclass`, and `yamlshape`.

A CITATION IS A LIVE MENTION, not a note. A field that renders nothing in either template
cites the file outside them that reads it, and the cited text is checked with HCL comments
stripped (`live_reader_text`): `terraform/cloudflare/locals.tf` carries a `# edge: …`
paragraph recording that ADR-0051 TOOK that reader away, and a citation satisfied by that
paragraph would be exactly the stale claim it denies. `edge` therefore cites no file at
all — its `no_external_reader` sentence is the declaration, checked as a claim rather than
inferred from an empty tuple.

WHY A PURE MODEL: `scripts/checks/registration.py` previously mixed ~840 lines of schema tables,
comment stripping, template scanning, and row validation into the `Snapshot` check module,
forcing `RowSchemaTest` to boot a 50-file `FixtureTree` and monkey-patch module globals.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass

import gateclass
from reporead import APP_REGISTRY as REGISTRY_PATH
from reporead import INFRA_PIVOT as PIVOT_PATH
from reporead import OPERATOR_PRUNE_KEY as OPERATOR_PRUNE_KEY
from reporead import PRUNE_DISABLED_KEY as PRUNE_DISABLED_KEY
from reporead import strip_yaml_comments as strip_yaml_comments
import tfread
import yamlshape

RowProblems = list[tuple[str, str]]


@dataclass(frozen=True)
class RowField:
    """One entry of the registration vocabulary: what it holds, and who reads it.

    A field's reader is either a cited file outside both templates (`readers`) or the
    sentence saying no file outside them reads it (`no_external_reader`) — one or the other,
    never both, because they are one claim about the same question.
    """

    kind: Callable[["RowSchema", str, object], RowProblems]
    why: str
    readers: tuple[str, ...] = ()
    no_external_reader: str = ""


@dataclass(frozen=True)
class RowSchema:
    """One ResourceSet's row interface: the file, the template, the permitted fields."""

    where: str
    template: str
    label: str
    fields: tuple[str, ...]


@dataclass(frozen=True)
class RosterInput:
    """One ResourceSet's parsed document for a given `RowSchema`."""

    schema: RowSchema
    doc: object


# Flux's `dependsOn` entry is a CrossNamespaceObjectReference: these four keys, nothing else.
DEP_KEYS = ("apiVersion", "kind", "name", "namespace")

# `inputs.name` / `inputs | dig "name" <default>` / `index inputs "name"` — the three
# forms sprig/Go templates reach a row field by, and the only ones this repo uses.
INPUT_DOT_RE = re.compile(r"\binputs\.([A-Za-z_]\w*)")
INPUT_DIG_RE = re.compile(r'\binputs\s*\|\s*dig\s+"([A-Za-z_]\w*)"')
INPUT_INDEX_RE = re.compile(r'\bindex\s+\$?inputs\s+"([A-Za-z_]\w*)"')

# A Go duration — what a Flux Kustomization's `timeout` takes.
DURATION_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?(?:ns|us|\u00b5s|ms|s|m|h))+$")


def _text_field(schema: RowSchema, field: str, value: object) -> RowProblems:
    """A non-empty string (`name`, `source`) — the shape both templates interpolate."""
    if not isinstance(value, str) or not value:
        return [(schema.label, f"declares {field}: {value!r} — expected a non-empty string")]
    return []


def _path_field(schema: RowSchema, field: str, value: object) -> RowProblems:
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


def _gate_class_field(schema: RowSchema, field: str, value: object) -> RowProblems:
    """`edge`: one of the four Gate Classes (CONTEXT.md, ADR-0020, `scripts/gateclass.py`)."""
    if gateclass.is_class(value):
        return []
    return [
        (
            "edge",
            f"declares edge: {value!r}, which is not a Gate Class — the four are "
            f"{' | '.join(gateclass.NAMES)} (CONTEXT.md 'Gate Class', ADR-0020, "
            f"`scripts/gateclass.py`), and nothing outside that set classifies the row — "
            f"check 4c cannot decide its ext-auth requirement (`native`/`machine` vs "
            f"`sso`/`gated`), so forward-auth alignment on that hostname goes unverified",
        )
    ]


def _timeout_field(schema: RowSchema, field: str, value: object) -> RowProblems:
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


def _wait_field(schema: RowSchema, field: str, value: object) -> RowProblems:
    """`wait`: a bare boolean — the template renders it into `spec.wait`."""
    if not isinstance(value, bool):
        return [(schema.label, f"declares wait: {value!r} — expected bare true or false")]
    return []


def _labels_field(schema: RowSchema, field: str, value: object) -> RowProblems:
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


def _preferred_field(schema: RowSchema, field: str, value: object) -> RowProblems:
    """`preferred`: bare `true`, like `public` — the target is infrastructure, not a row (ADR-0052)."""
    if value is True:
        return []
    return [
        (
            schema.label,
            f"declares {field}: {value!r} — expected bare true, or no `{field}` key at all "
            f"(an absent key IS the no). The target is not a row property: every preferred name "
            f"resolves through the same `cdn.<zone>` hop, whose own CNAME is "
            f"`var.preferred_cname` (ADR-0052)",
        )
    ]


def _public_field(schema: RowSchema, field: str, value: object) -> RowProblems:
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


def _mtls_field(schema: RowSchema, field: str, value: object) -> RowProblems:
    """`mtls`: bare `true`, like `public` — a permission on the row, not a knob (ADR-0063)."""
    if value is True:
        return []
    return [
        (
            schema.label,
            f"declares {field}: {value!r} — expected bare true, or no `{field}` key at all (an "
            f"absent key IS the no). The Client Certificate Gate is a permission the row either "
            f"carries or does not: its only reader is `try(row.mtls, false)` in "
            f"terraform/cloudflare/locals.tf, which cannot tell `false` from the key being "
            f"absent — drop the key instead of writing a decision nothing derives from",
        )
    ]


# A literal request path a Machine Hop may name: charset with no regex metacharacter, so
# gatemodel can compare it with the anchored pattern the policy table writes.
MACHINE_PATH_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~/")


def _machine_paths_field(schema: RowSchema, field: str, value: object) -> RowProblems:
    """`machinePaths`: the request paths a `gated` row leaves out of Ext Auth (ADR-0061)."""
    if not isinstance(value, list) or not value:
        return [
            (
                schema.label,
                f"declares {field}: {value!r} — expected a NON-EMPTY list of literal request "
                f"paths (`machinePaths: ['/ext']`), the hop a client that cannot answer a "
                f"browser gate dials (CONTEXT.md 'Machine Hop'). A rule with no paths is a "
                f"host-wide bypass, which is the `machine` Gate Class, not this field",
            )
        ]
    problems: RowProblems = []
    seen: set[str] = set()
    for path in value:
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or path == "/"
            or any(ch not in MACHINE_PATH_CHARS for ch in path)
        ):
            problems.append(
                (
                    schema.label,
                    f"declares {field} entry {path!r} — expected a LITERAL request path like "
                    f"`/ext` (leading slash, no regex metacharacter). `/` itself is refused: "
                    f"`^/$` exempts every request, so it would be a whole-name bypass wearing a "
                    f"path's clothes, and check 4c would report the host as `gated` while "
                    f"nothing of it is",
                )
            )
            continue
        if path in seen:
            problems.append(
                (
                    schema.label,
                    f"declares {field} entry {path!r} twice — one hop, one entry; check 4c "
                    f"compares the SET against the policy table's `resources:`, so a repeat is "
                    f"noise that reads as two hops",
                )
            )
        seen.add(path)
    return problems


def _deps_field(schema: RowSchema, field: str, value: object) -> RowProblems:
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


# A bare directory group name, as the OIDC `groups` claim carries it: no `*`, no wildcard, no
# DN, no `cn=` — the string Rauthy writes into the token (CONTEXT.md "User Directory").
GATE_GROUP_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _gate_groups_field(schema: RowSchema, field: str, value: object) -> RowProblems:
    """`gateGroups`: the Rauthy groups a `gated` row admits (ADR-0085 D6)."""
    if not isinstance(value, list) or not value:
        return [
            (
                schema.label,
                f"declares {field}: {value!r} — expected a NON-EMPTY list of bare Rauthy group "
                f"names (`gateGroups: [admins]`). An empty or absent list IS the hole this "
                f"field closes: the gate then asks for a signed token and admits every account "
                f"that can sign in, including a self-registered one that never joined a group "
                f"(ADR-0084 D5)",
            )
        ]
    problems: RowProblems = []
    for group in value:
        if not isinstance(group, str) or not GATE_GROUP_RE.fullmatch(group):
            problems.append(
                (
                    schema.label,
                    f"declares {field} entry {group!r} — expected a bare group name as the "
                    f"directory spells it (`friends`, `GrafanaAdmin`), which is the string "
                    f"Rauthy puts in the ID token's `groups` claim (CONTEXT.md 'User "
                    f"Directory'), not a DN and not `cn=`. `*` and any wildcard are refused: "
                    f"'every account' is the state this field replaced, and a name no account "
                    f"holds denies rather than admits",
                )
            )
    named = [g for g in value if isinstance(g, str)]
    if len(set(named)) != len(named):
        problems.append(
            (
                schema.label,
                f"declares {field} with a repeated entry ({value!r}) — a group named twice "
                f"admits exactly the same people as once; list it once",
            )
        )
    return problems


ROW_VALIDATORS: tuple[Callable[[RowSchema, str, object], RowProblems], ...] = (
    _text_field,
    _path_field,
    _gate_class_field,
    _timeout_field,
    _wait_field,
    _labels_field,
    _deps_field,
    _public_field,
    _preferred_field,
    _mtls_field,
    _machine_paths_field,
    _gate_groups_field,
)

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
        "is the `class` row in the gate's policy table (`apps/opa/configmap.yaml`, ADR-0085). Since "
        "ADR-0051 it has no Cloudflare consequence either — the public surface is the "
        "row's `public` field, not its class",
        no_external_reader=(
            "no file outside the two templates reads `edge`, and none should: ADR-0051 retired "
            "its Cloudflare consequence (`terraform/cloudflare/locals.tf` derives nothing from "
            "it), so the field's meaning survives in CONTEXT.md and `gateclass.py` and its one "
            "remaining consequence — the gate's policy table, check 4c — is not rendered from a "
            "row by either template"
        ),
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
        "the row's PREFERRED-IP HOP (ADR-0052) — bare `true`, legal only with `public: true`. "
        "The row's names then resolve through `cdn.<zone>` (a DNS-only CNAME at a community "
        "edge list) instead of a proxied CNAME at the tunnel, and Terraform adds the Cloudflare "
        "for SaaS custom hostname plus the Worker route that keep the name served: a tunnel "
        "cannot be a SaaS origin (Cloudflare resolves it to its own IPs and answers 1016), so "
        "the Worker fetches `<origin>-<name>.<zone>` instead. Renders NOTHING in Kubernetes, so "
        "its reader is cited outside both templates",
        readers=("terraform/cloudflare/locals.tf",),
    ),
    "mtls": RowField(
        _mtls_field,
        "the row's CLIENT CERTIFICATE GATE (ADR-0063) — `true` or absent, legal only on an "
        "`edge: native` row that also says `public: true` (`conjunction_problems` holds that "
        "half, because it needs the row). It renders NOTHING in Kubernetes: Terraform derives "
        "TWO more surfaces from this field (`local.mtls_host_list`) — the Cloudflare-managed "
        "CA's hostname association, and the zone WAF's `block` on "
        "`not cf.tls_client_auth.cert_verified`, which must be ordered ABOVE the public-name "
        "skip or it never runs. A name is published either way; the certificate decides who "
        "may ENTER, which is the first credential this edge checks that a scanner can neither "
        "guess nor brute-force",
        readers=("terraform/cloudflare/locals.tf",),
    ),
    "machinePaths": RowField(
        _machine_paths_field,
        "the row's MACHINE HOP (ADR-0061) — the request paths this `gated` name leaves out of "
        "Ext Auth for a client that cannot answer a browser gate (PiSwitch's `/ext`, where the "
        "extension dials with a bearer token). Legal on `edge: gated` only (`conjunction_problems` "
        "holds that half, because it needs the row): `sso`/`native`/`machine` are exempt whole, "
        "and a path rule on one of those halves an exemption that must be whole. It renders "
        "NOTHING in Kubernetes and nothing else in this repo reads it as text — the policy "
        "table's `paths` is written by hand in `apps/opa/configmap.yaml`, and "
        "check 4c compares the two, which is the whole point of declaring it here",
        no_external_reader=(
            "no file outside the two templates reads `machinePaths`, and none should: what it "
            "describes is the OPA table's `paths`, which is hand-written config "
            "rather than rendered from a row. The declaration exists so check 4c can weigh "
            "the path-scoped exemption against something a reviewer agreed to (the same "
            "shape `edge` has: a row field with no renderer and one consumer that compares it "
            "with the policy table)"
        ),
    ),
    "gateGroups": RowField(
        _gate_groups_field,
        "the gate's ADMISSION (ADR-0085 D6) — which Rauthy groups a `gated` name lets in, "
        "checked by OPA against the ID token's `groups` claim. Mandatory on `edge: gated` "
        "(`conjunction_problems` holds that half, because it needs the row) and refused "
        "everywhere else. It is the shape Authelia's `subject:` rule had — and the value that "
        "reproduces it is `admins`, the operator's group, because `user:zhao` was the whole "
        "of that admission (`group:friends` was a template nothing instantiated) — and its "
        "absence was a hole: the gate asked only for a signed token, so a self-registered "
        "account in no group (Rauthy's `[user_registration] enable = true`) reached every "
        "gated name by signing up. It renders NOTHING in Kubernetes — the policy table's "
        "`groups` is written by hand in `apps/opa/configmap.yaml`, and check 4c compares "
        "the two, exactly as `machinePaths`/`paths` are compared",
        no_external_reader=(
            "no file outside the two templates reads `gateGroups`, and none should: what it "
            "describes is the OPA table's `groups`, which is hand-written config rather than "
            "anything rendered from a row. The declaration exists so check 4c can weigh the "
            "admission OPA enforces against the one a reviewer agreed to (the same shape "
            "`machinePaths` has: a row field with no renderer and one consumer that compares "
            "it with the policy table)"
        ),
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

RETIRED_FIELDS: dict[str, tuple[str, str]] = {
    "profile": (
        "profile",
        "`profile` is retired (#217, with the whole Workload Profile vocabulary) — "
        "scheduling is expressed by resource limits alone (nvidia.com/gpu is the GPU pin); "
        "remove the field",
    ),
}

SCHEMAS = (
    RowSchema(
        where=REGISTRY_PATH,
        template="spec.steps",
        label="registry",
        fields=(
            "name",
            "path",
            "edge",
            "public",
            "preferred",
            "mtls",
            "machinePaths",
            "gateGroups",
            "deps",
            "extraNsLabels",
        ),
    ),
    RowSchema(
        where=PIVOT_PATH,
        template="spec.resources",
        label="pivot",
        fields=(
            "name",
            "path",
            "edge",
            "public",
            "preferred",
            "mtls",
            "machinePaths",
            "gateGroups",
            "deps",
            "source",
            "timeout",
            "wait",
        ),
    ),
)

# Public names that must never carry `public: true` because they serve the IdP before any session.
# `rauthy` stays until its retire PR (ADR-0091): the check is a name set, not a lookup of
# "which row is the IdP", so a retired name in it is harmless and a missing one is not.
PROTECTED_PUBLIC_NAMES = ("rauthy", "voidauth")


def undescribed_kind(
    field: str,
    row_fields: Mapping[str, RowField] = ROW_FIELDS,
) -> str | None:
    """Why `row_fields[field].kind` is not a validator, or None when it is one."""
    entry = row_fields.get(field)
    if entry is None:
        return f"ROW_FIELDS does not describe {field!r}"
    if not callable(entry.kind) or entry.kind not in ROW_VALIDATORS:
        return (
            f"ROW_FIELDS[{field!r}].kind is {entry.kind!r}, which is not one of "
            f"ROW_VALIDATORS — the field would be accepted without being checked"
        )
    return None


def _template_strings(node: object) -> Iterator[str]:
    """Every string in a parsed subtree — the text a template is written in."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _template_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _template_strings(value)


def live_reader_text(path: str, text: str) -> str:
    """A cited reader's text with HCL comments removed — a citation needs a LIVE mention.

    The defect this closes: `edge` used to cite `terraform/cloudflare/locals.tf`, whose
    paragraph announcing that ADR-0051 removed `edge` from that file is a `#` comment. An
    unstripped substring search matched that paragraph, so the citation stayed green against
    the very note saying it was stale. `.tf` readers are stripped; any other file is passed
    through whole, because HCL's `//` rule would eat a URL inside a YAML scalar.
    """
    return tfread.hcl_without_comments(text) if path.endswith(".tf") else text


def template_reads(doc: object) -> dict[str, bool]:
    """Return `{field: has_default}` for every row key read by a ResourceSet's template."""
    # Callers pass parsed ResourceSet docs; non-dict docs or non-dict `spec` are already reported by diagnose().
    raw_spec = doc.get("spec") if isinstance(doc, dict) else None
    if not isinstance(raw_spec, dict):
        return {}
    spec = {k: v for k, v in raw_spec.items() if k not in ("inputs", "inputsFrom")}
    reads: dict[str, bool] = {}
    for text in _template_strings(spec):
        text = strip_yaml_comments(text)
        for match in INPUT_DIG_RE.finditer(text):
            reads[match.group(1)] = True
        for regex in (INPUT_DOT_RE, INPUT_INDEX_RE):
            for match in regex.finditer(text):
                reads.setdefault(match.group(1), False)
    return reads


def value_problems(
    schema: RowSchema,
    field: str,
    value: object,
    row_fields: Mapping[str, RowField] = ROW_FIELDS,
) -> RowProblems:
    """`(label, problem)` for one field's value — empty when well typed or undescribed."""
    entry = row_fields.get(field)
    if entry is None or not callable(entry.kind) or entry.kind not in ROW_VALIDATORS:
        return []
    return entry.kind(schema, field, value)


def unknown_field_hint(
    field: str,
    schema: RowSchema,
    *,
    schemas: Sequence[RowSchema] = SCHEMAS,
    row_fields: Mapping[str, RowField] = ROW_FIELDS,
) -> str:
    """Guidance for an unpermitted row key: another roster's field, a close typo, or valid fields."""
    elsewhere = [
        other.label
        for other in schemas
        if other.where != schema.where and field in other.fields
    ]
    if elsewhere:
        return (
            f"{field!r} is a field of the {'/'.join(elsewhere)} rows, not of this "
            f"registration — a field belongs to the template that renders it"
        )
    if field not in row_fields:
        near = difflib.get_close_matches(field, sorted(schema.fields), n=1)
        if near:
            return f"Did you mean {near[0]!r}?"
    return f"Row fields: {', '.join(schema.fields)}"


def _machine_paths_row_problems(schema: RowSchema, row: dict, served: Collection[str]) -> RowProblems:
    """A Machine Hop is a `gated` name's exception, and it needs a name to be an exception on."""
    problems: RowProblems = []
    klass = gateclass.row(row.get("edge"))
    if klass is None or klass.ext_auth is not gateclass.ExtAuth.NONE:
        problems.append(
            (
                schema.label,
                f"declares machinePaths on edge: {row.get('edge')!r} — a Machine Hop is a path "
                f"a GATED name leaves out of Ext Auth, so it belongs to `gated` alone (the one "
                f"class whose ext-auth column is `none`). On `sso`/`native`/`machine` the name "
                f"is already exempt whole, and a path-scoped rule there halves an exemption "
                f"that must be whole — check 4c reports exactly that. Give the row "
                f"`edge: gated`, or drop the field",
            )
        )
    if not served:
        problems.append(
            (
                schema.label,
                f"declares machinePaths but no route hostname derives from it — check 4c "
                f"weighs the hop against the hostname `apps/{row.get('name')}/httproute.yaml` "
                f"serves, so with that file missing, untracked or empty nothing compares with "
                f"the policy table and the declared hop is a claim nobody checks",
            )
        )
    return problems


def _mtls_row_problems(schema: RowSchema, row: dict, served: Collection[str]) -> RowProblems:
    """The Client Certificate Gate is a permission on a PUBLISHED `native` name, and only that."""
    problems: RowProblems = []
    if row.get("public") is not True:
        problems.append(
            (
                schema.label,
                "declares mtls without `public: true` — the certificate gate is a second "
                "permission, not a way to publish: `local.mtls_host_list` selects from the rows "
                "that are already public (terraform/cloudflare/locals.tf), so without "
                "`public: true` the name has no record to gate and `mtls.tf` has nothing to "
                "associate. Add `public: true` (ADR-0063 D1), or drop `mtls`",
            )
        )
    klass = gateclass.row(row.get("edge"))
    if klass is None or klass.name != "native":
        problems.append(
            (
                schema.label,
                f"declares mtls on edge: {row.get('edge')!r} — legal on `native` alone "
                f"(ADR-0063 D1). `machine` is refused for a fact rather than a rule: this "
                f"repo's one machine client is GitHub's webhook, which cannot present a "
                f"certificate (its credential stays the Receiver's HMAC token), and `gated`/"
                f"`sso` names are browsers — a certificate in front of a browser app is a "
                f"support burden (the Firefox extension and Safari plugin rows of ADR-0063's "
                f"fact 2), not a gate. Give the row `edge: native`, or drop `mtls`",
            )
        )
    if not served:
        problems.append(
            (
                schema.label,
                "declares mtls but no route hostname derives from it — the association and the "
                "WAF rule are both keyed on the hostnames of "
                f"`apps/{row.get('name')}/httproute.yaml`, so with that file missing, untracked "
                "or empty the gate exists for no name while the row claims it",
            )
        )
    return problems


def _gate_groups_row_problems(schema: RowSchema, row: dict, served: Collection[str]) -> RowProblems:
    """The gate's admission belongs to a `gated` name that has a name to admit people to."""
    problems: RowProblems = []
    klass = gateclass.row(row.get("edge"))
    gated = klass is not None and klass.ext_auth is gateclass.ExtAuth.NONE
    if gated and "gateGroups" not in row:
        problems.append(
            (
                schema.label,
                "is `edge: gated` but declares no gateGroups — the policy table's row for it "
                "must name the groups it admits, and an admission nothing declared is the "
                "state ADR-0085 D6 closed: the gate then asks for a signed token and admits "
                "every account that can sign in, self-registered included. Write "
                "`gateGroups: [admins]`",
            )
        )
    if "gateGroups" in row and not gated:
        problems.append(
            (
                schema.label,
                f"declares gateGroups on edge: {row.get('edge')!r} — the gate's ADMISSION "
                f"belongs to `gated` alone: `sso`/`native`/`machine` names are not asked by "
                f"Ext Auth at all, so a group list here names a condition nothing in "
                f"apps/opa/configmap.yaml reads (check 4c refuses the row for the same "
                f"reason). Give the row `edge: gated`, or drop the field",
            )
        )
    if "gateGroups" in row and not served:
        problems.append(
            (
                schema.label,
                f"declares gateGroups but no route hostname derives from it — the admission "
                f"is stated per HOSTNAME in apps/opa/configmap.yaml's hosts.json, so with "
                f"`apps/{row.get('name')}/httproute.yaml` missing, untracked or empty the list "
                f"admits nobody while the row claims it (check 4c cannot see a host either)",
            )
        )
    return problems


def conjunction_problems(
    schema: RowSchema,
    row: dict,
    served: Collection[str],
    *,
    protected_public_names: Collection[str] = PROTECTED_PUBLIC_NAMES,
) -> RowProblems:
    """Cross-field row invariants that single-field validators cannot judge (ADR-0051/0052)."""
    problems: RowProblems = []
    if "preferred" in schema.fields and "preferred" in row and row.get("public") is not True:
        problems.append(
            (
                schema.label,
                "declares `preferred` without `public: true` — the 优选 hop only changes HOW a "
                "published name resolves (a DNS-only CNAME at `cdn.<zone>` instead of a proxied "
                "one at the tunnel, ADR-0052), and a row without `public: true` has no record at "
                "all (ADR-0051), so `local.preferred_hosts` skips it. Add `public: true`, or "
                "drop `preferred`",
            )
        )
    if "machinePaths" in row:
        problems.extend(_machine_paths_row_problems(schema, row, served))
    problems.extend(_gate_groups_row_problems(schema, row, served))
    if "mtls" in row:
        problems.extend(_mtls_row_problems(schema, row, served))
    if "public" not in schema.fields or row.get("public") is not True:
        return problems
    if row.get("name") in protected_public_names:
        problems.append(
            (
                "edge",
                f"declares public: true on `{row.get('name')}` — the IdP answers before any session, so "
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


def diagnose(
    rosters: Sequence[RosterInput],
    *,
    hosts_of: Callable[[str], Collection[str]],
    external_readers: Mapping[str, str | None] = (),
    row_fields: Mapping[str, RowField] = ROW_FIELDS,
    retired_fields: Mapping[str, tuple[str, str]] = RETIRED_FIELDS,
    protected_public_names: Collection[str] = PROTECTED_PUBLIC_NAMES,
) -> tuple[tuple[str, str], ...]:
    """Return `(label, message)` pairs for schema declarations, template reads, citations, and rows."""
    out: RowProblems = []
    schemas = tuple(roster.schema for roster in rosters)

    for field in sorted(row_fields):
        entry = row_fields[field]
        undescribed = undescribed_kind(field, row_fields)
        if undescribed:
            out.append(
                (
                    "schema",
                    f"checks.ROW_FIELDS: {undescribed}. A field whose validator this module "
                    f"cannot call is accepted on any row without being checked — silence, "
                    f"which reads as a pass; point `kind` at a function in ROW_VALIDATORS",
                )
            )
        if entry.readers and entry.no_external_reader:
            out.append(
                (
                    "schema",
                    f"checks.ROW_FIELDS: {field!r} cites {', '.join(entry.readers)} as reading "
                    f"it outside the templates AND says no file does — one field, one answer: "
                    f"cite the file that reads it, or use `no_external_reader` alone, so the "
                    f"citation check has something to verify",
                )
            )

    for roster in rosters:
        schema = roster.schema
        doc = roster.doc
        spec, spec_err = yamlshape.mapping(doc, "spec")
        if spec_err is not None:
            out.append(
                (
                    schema.label,
                    spec_err.format(
                        schema.where,
                        "the row set and the template this schema describes cannot be read, so no row "
                        "of this ResourceSet is weighed here",
                    ),
                )
            )
            continue

        inputs, inputs_err = yamlshape.listing(spec, "inputs", prefix="spec")
        if inputs_err is not None:
            out.append(
                (
                    schema.label,
                    inputs_err.format(
                        schema.where,
                        "every registration row is an entry of it, so this ResourceSet's row set is not "
                        "weighed here",
                    ),
                )
            )
        row_list = inputs if inputs is not None else []
        reads = template_reads(doc)
        declared = set(schema.fields)
        rendered_by = f"{schema.where} {schema.template}"

        for field in sorted(declared - set(row_fields)):
            out.append(
                (
                    schema.label,
                    f"{rendered_by}: SCHEMAS declares {field!r}, which ROW_FIELDS does not "
                    f"describe — nothing states that field's type, so a row carrying it is "
                    f"accepted unchecked (and the description below would name a field it "
                    f"cannot read). Add the ROW_FIELDS entry, or drop the field from this "
                    f"roster",
                )
            )
        declared &= set(row_fields)
        external = {f for f in declared if row_fields[f].readers}
        # A field this repo DECLARES unread outside both templates (`edge` since ADR-0051):
        # not read by the template, and that is the whole intent — so it is exempt from the
        # inert-field finding below, on the record rather than by an empty `readers` nobody
        # can tell apart from an oversight.
        unread_outside = {
            f for f in declared if row_fields[f].no_external_reader and f not in external
        }

        for field in sorted(declared - set(reads) - external - unread_outside):
            out.append(
                (
                    schema.label,
                    f"{rendered_by}: the row schema declares {field!r}, which this template "
                    f"never reads — a row carrying it renders exactly as if the field were "
                    f"absent, the inert-field failure this schema exists to make red. Read it "
                    f"here, cite the file outside that reads it, or — when genuinely nothing "
                    f"does — say so on its ROW_FIELDS entry (`no_external_reader`), or drop it "
                    f"from SCHEMAS and ROW_FIELDS together",
                )
            )
        for field in sorted(set(reads) - declared):
            why = (
                "ROW_FIELDS does not describe it, so no row value is ever type-checked"
                if field not in row_fields
                else "the schema does not list it, so no row may carry it"
            )
            out.append(
                (
                    schema.label,
                    f"{rendered_by}: the template reads {field!r} but {why} — a field the "
                    f"template reads IS the row interface; declare it or stop reading it",
                )
            )
        for field in sorted(declared & set(reads) & external):
            out.append(
                (
                    schema.label,
                    f"{rendered_by}: {field!r} is declared read OUTSIDE the template "
                    f"({', '.join(row_fields[field].readers)}) and the template reads it too — "
                    f"drop the citation or the template read, so the interface says one thing",
                )
            )
        for field in sorted(declared):
            for path in row_fields[field].readers:
                reader_text = external_readers.get(path)
                if reader_text is None:
                    out.append(
                        (
                            schema.label,
                            f"{field!r} is declared read outside the template by {path}, which "
                            f"this commit does not have — the reader moved, so the field's "
                            f"citation (checks.ROW_FIELDS) is stale; update it rather than "
                            f"widening this lint's scope",
                        )
                    )
                    continue
                if field not in live_reader_text(path, reader_text):
                    out.append(
                        (
                            schema.label,
                            f"{field!r} is declared read outside the template by {path}, which "
                            f"no longer mentions {field!r} outside its comments — the reader "
                            f"stopped reading the field (or never did), so the citation "
                            f"(checks.ROW_FIELDS) is stale; point it at the file that reads it, "
                            f"or drop the citation",
                        )
                    )

        for idx, row in enumerate(row_list, 1):
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                out.append(
                    (
                        schema.label,
                        f"{schema.where}: input row #{idx} is {row!r}, not a mapping with a "
                        f"`name` — every row is a registration, and `name` is its key",
                    )
                )
                continue
            name = row["name"]
            for field in sorted(set(row) - declared):
                if field in retired_fields:
                    label, text = retired_fields[field]
                    out.append((label, f"{schema.where}: row {name!r}: {text}"))
                    continue
                out.append(
                    (
                        schema.label,
                        f"{schema.where}: row {name!r} carries {field!r}, which the template "
                        f"that renders this registration ({rendered_by}) never reads — the "
                        f"row renders exactly as if the field were absent, so a typo here "
                        f"changes nothing on the cluster. "
                        + unknown_field_hint(field, schema, schemas=schemas, row_fields=row_fields),
                    )
                )
            for field in schema.fields:
                if field not in row:
                    continue
                for label, problem in value_problems(schema, field, row[field], row_fields=row_fields):
                    out.append((label, f"{schema.where}: row {name!r} {problem}"))
            for label, problem in conjunction_problems(
                schema,
                row,
                hosts_of(name),
                protected_public_names=protected_public_names,
            ):
                out.append((label, f"{schema.where}: row {name!r} {problem}"))
            for field in sorted(f for f in declared if f in reads and not reads[f]):
                if field not in row:
                    out.append(
                        (
                            schema.label,
                            f"{schema.where}: row {name!r} declares no {field!r} "
                            f"({row_fields[field].why}) — this template reads it with no "
                            f"`dig` default, so the operator's `missingkey=error` render fails "
                            f"on the row",
                        )
                    )
    return tuple(out)
