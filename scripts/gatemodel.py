"""The Gate Model: Gate Class, Authelia policy, OIDC digest, and Envoy edge judgements.

PURE INPUTS IN, DIAGNOSTICS OUT — deepens the Gate Class, Authelia `access_control` and
OIDC digest (`AutheliaModel`), `SecurityPolicy`, retired route-filter, and
`ClientTrafficPolicy` / Ext Auth source rules behind one module over plain data
(`HostClasses`, parsed YAML documents, config text), leaving `scripts/checks/gate.py` as thin
`Snapshot` adapters.

`diagnose(...)` parses `apps/authelia/configmap.yaml`'s `configuration.yml` into `AutheliaModel`
ONCE across all Authelia consumers (`authelia_oidc`, `gate_bypass`, `ext_auth_source`) and keeps
cross-seam details (first-match-wins `access_control` ordering, OIDC crypt(3) alphabet rules,
`NOT_A_MAPPING` skipping, `NetworkScope` checking, `KNOWN_NETWORKS`, and Envoy policy chain
guards) behind one interface.

Opens no files, holds no `Snapshot` or `Finding`, and imports nothing beyond the standard
library, PyYAML (`yaml`, `yamlio`), `gateclass`, `hostclass`, and `yamlshape`.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from enum import Enum

import yaml
import yamlio

import gateclass
import hostclass
import yamlshape

DEFAULT_AUTHELIA_PATH = "apps/authelia/configmap.yaml"
DEFAULT_SECURITY_POLICY_PATH = "infrastructure/edge/securitypolicy.yaml"
DEFAULT_CLIENT_TRAFFIC_POLICY_PATH = "infrastructure/edge/clienttrafficpolicy.yaml"

# The predicates Ext Auth evaluates per request that this model does NOT read, and so the
# reason a rule carrying one leaves its hostname UNKNOWABLE. `resources` is the exception the
# Machine Hop carved out (ADR-0061): in the one anchored-literal shape `PathScope` reads it is a
# VALUE (a path set a row can declare), and in any other shape it stays a cause of its own —
# never a silent whole-host match.
UNMODELLED: tuple[str, ...] = ("domain_regex", "subject", "query", "resources")
NOT_A_MAPPING = "<not a mapping>"

_CRYPT_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789./")

# KNOWN_NETWORKS is the ONE place a network may be named, for BOTH questions a CIDR
# answers (which peer the edge trusts, which network an Authelia rule may scope to).
# Measured, never derived: the terraform root once declared `pod_cidr` (10.42.0.0/16),
# which is NOT what the Nodes report (#165). A LAN-only app needs its client network added
# here first — that friction is the point.
KNOWN_NETWORKS: dict[str, str] = {
    "10.244.0.0/16": "the pod network — `kubectl get nodes -o jsonpath='{.spec.podCIDR}'` "
    "reports 10.244.{0,1,2}.0/24",
}


@dataclass(frozen=True)
class GatePaths:
    """Caller-supplied repository paths inserted into diagnostic messages."""

    authelia_config: str = DEFAULT_AUTHELIA_PATH
    security_policy: str = DEFAULT_SECURITY_POLICY_PATH
    client_traffic_policy: str = DEFAULT_CLIENT_TRAFFIC_POLICY_PATH


@dataclass(frozen=True)
class GateDiagnostic:
    """One Gate/Ext Auth diagnostic tagged with its check name and report label."""

    check: str
    label: str
    message: str


# ------------------------------------------------------------ Authelia Model


class Bypass(Enum):
    """Where `access_control` puts ONE hostname, as far as the text says."""

    BYPASS = "bypass"  # a `policy: bypass` rule names it and nothing shadows that rule
    PARTIAL = "partial"  # a path-scoped `bypass` rule exempts `Verdict.paths`, not the host
    ABSENT = "absent"  # a rule decides otherwise, or the default policy is not bypass
    UNKNOWABLE = "unknowable"  # the text does not let this model place it


@dataclass(frozen=True)
class Diagnostic:
    """One table/rule/OIDC shape problem already formatted for callers.

    `subject` separates the file's three concerns: `"table"` (whole policy table unreadable,
    `blocks_compare=True`), `"rule"` (a non-mapping `rules:` entry), and `"oidc"` (unmodelled
    `identity_providers`/`oidc`/`clients` shape).
    """

    subject: str
    message: str
    blocks_compare: bool = False


@dataclass(frozen=True)
class Cause:
    """ONE reason a hostname cannot be placed, already phrased for callers.

    `field` names which aspect failed (`"table"`, `"networks"`, `"predicate"`, `"domain"`),
    and `message` states the full cause clause.
    """

    field: str
    message: str


@dataclass(frozen=True)
class Verdict:
    """The answer for one hostname: the placement, the rule that decided it, why not.

    `paths` is only ever non-empty on a PARTIAL placement — the Machine Hop (CONTEXT.md):
    the request paths a `gated` hostname leaves out of Ext Auth for a client that cannot
    answer it. Every other placement answers for the whole host, so it carries no paths.
    """

    placement: Bypass
    rule: int | None = None
    shadowed: int | None = None
    causes: tuple[Cause, ...] = ()
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class NetworkScope:
    """One rule's `networks:` as a VALUE: unspecified, listed, or unreadable."""

    class Kind(Enum):
        """The three answers — the one field every consumer switches on."""

        UNSPECIFIED = "unspecified"  # no `networks:` key, or an empty one: every client
        LISTED = "listed"  # the CIDRs the file wrote: a slice of clients
        UNREADABLE = "unreadable"  # not the string or list this model reads

    kind: Kind
    cidrs: tuple[str, ...] = ()
    raw: object = None

    def __post_init__(self) -> None:
        if self.kind is NetworkScope.Kind.LISTED and not self.cidrs:
            raise ValueError("a listed scope carries at least one CIDR; empty is unspecified")
        if self.kind is not NetworkScope.Kind.LISTED and self.cidrs:
            raise ValueError("only a listed scope carries CIDRs")
        if self.kind is NetworkScope.Kind.UNREADABLE and self.raw is None:
            raise ValueError("an unreadable scope carries the value the file wrote")

    @staticmethod
    def unspecified() -> NetworkScope:
        return NetworkScope(NetworkScope.Kind.UNSPECIFIED)

    @staticmethod
    def listed(cidrs: tuple[str, ...]) -> NetworkScope:
        return NetworkScope(NetworkScope.Kind.LISTED, cidrs)

    @staticmethod
    def unreadable(raw: object) -> NetworkScope:
        return NetworkScope(NetworkScope.Kind.UNREADABLE, raw=raw)


@dataclass(frozen=True)
class PathScope:
    """One rule's `resources:` as a VALUE: the whole host, listed paths, or unreadable.

    `resources` was unmodelled until the first app needed it (ADR-0061): it is a REGEX list,
    and a pattern matching a set nobody can enumerate makes its hostname unanswerable. The ONE
    shape this model reads is the anchored LITERAL one the cluster's own policy table writes —
    `^/ext$`, or `^/ext([/?].*)?$` as Authelia's documentation writes it — because that is a
    path a registration row can DECLARE (`machinePaths`) and check 4b can compare. Everything
    else stays UNREADABLE, which is the fail-closed answer: an unreadable `resources:` is a
    `cannot judge` finding, never a silent host-wide bypass.
    """

    class Kind(Enum):
        """The three answers — the one field every consumer switches on."""

        UNSPECIFIED = "unspecified"  # no `resources:` key: the rule answers for the whole host
        LISTED = "listed"  # anchored literal paths: the rule answers for those paths alone
        UNREADABLE = "unreadable"  # a pattern this model cannot turn into a path set

    kind: Kind
    paths: tuple[str, ...] = ()
    raw: object = None

    def __post_init__(self) -> None:
        if self.kind is PathScope.Kind.LISTED and not self.paths:
            raise ValueError("a listed scope carries at least one path; empty is unspecified")
        if self.kind is not PathScope.Kind.LISTED and self.paths:
            raise ValueError("only a listed scope carries paths")
        if self.kind is PathScope.Kind.UNREADABLE and self.raw is None:
            raise ValueError("an unreadable scope carries the value the file wrote")

    @staticmethod
    def unspecified() -> PathScope:
        return PathScope(PathScope.Kind.UNSPECIFIED)

    @staticmethod
    def listed(paths: tuple[str, ...]) -> PathScope:
        return PathScope(PathScope.Kind.LISTED, paths)

    @staticmethod
    def unreadable(raw: object) -> PathScope:
        return PathScope(PathScope.Kind.UNREADABLE, raw=raw)


@dataclass(frozen=True)
class ScopedRule:
    """A `networks:` rule AS WRITTEN: the slice of clients it answers for, and the names."""

    rule: int
    policy: str
    domains: tuple[object, ...]
    networks: tuple[str, ...]


@dataclass(frozen=True)
class OidcClient:
    """One OIDC client: the two fields the digest walk reads, and the claims it asks for."""

    client_id: str
    client_secret: str
    claims: tuple[str, ...] = ()
    claims_policy: str = ""


@dataclass(frozen=True)
class Rule:
    """One `access_control` rule, in the shape both `bypass()` and check 4c read."""

    number: int
    domains: tuple[object, ...]
    predicates: tuple[str, ...]
    bypass: bool
    policy: str
    scope: NetworkScope
    paths: PathScope = PathScope(PathScope.Kind.UNSPECIFIED)


class _Match(Enum):
    """Whether one rule decides, might decide, or cannot apply — the walk's three answers."""

    MATCH = "match"
    MAYBE = "maybe"
    NO_MATCH = "no_match"


@dataclass(frozen=True)
class AutheliaModel:
    """The policy table as data: self-formatted diagnostics and query methods."""

    diagnostics: tuple[Diagnostic, ...]
    bypass_domains: frozenset[str] | None
    scoped_rules: tuple[ScopedRule, ...]
    oidc_clients: tuple[OidcClient, ...]
    rules: tuple[Rule, ...] = ()
    _default_policy: str = field(default="", repr=False, compare=False)

    @property
    def ok(self) -> bool:
        return not self.diagnostics

    @property
    def table_readable(self) -> bool:
        return not any(d.blocks_compare for d in self.diagnostics)

    def diagnostics_for(self, subject: str) -> tuple[Diagnostic, ...]:
        return tuple(d for d in self.diagnostics if d.subject == subject)

    @property
    def path_domains(self) -> frozenset[str]:
        """Every hostname a `resources:`-carrying `bypass` rule names — exempted on PATHS.

        The counterpart of `bypass_domains`, which deliberately excludes them: a path-scoped
        rule does not exempt its hostname, but check 4b still has to weigh the host — so it is
        a candidate there without pretending to be a bypass.
        """
        return frozenset(
            domain.lower()
            for rule in self.rules
            if rule.bypass
            and rule.paths.kind is not PathScope.Kind.UNSPECIFIED
            for domain in rule.domains
            if _literal(domain)
        )

    def bypass(self, host: str) -> Verdict:
        """Whether `access_control` exempts `host` from the gate — ORDER-AWARE.

        A placeable Machine Hop rule exempts its PATHS, not the hostname, so it does not stop
        the walk: the host's own placement is still whatever the first rule that answers for
        the whole host says. When the walk ends with hops and no such rule, the answer is
        PARTIAL — gated everywhere except the declared paths.
        """
        blocking = tuple(d for d in self.diagnostics if d.blocks_compare)
        if blocking:
            return Verdict(Bypass.UNKNOWABLE, causes=(Cause("table", blocking[0].message),))
        unclear: Rule | None = None
        hops: tuple[str, ...] = ()
        for rule in self.rules:
            hop = _hop(rule, host)
            if hop is not None:
                hops = tuple(dict.fromkeys((*hops, *hop)))
                continue
            match = _match(rule, host)
            if match is _Match.NO_MATCH:
                continue
            if rule.bypass and match is _Match.MATCH and unclear is None:
                return Verdict(Bypass.BYPASS, rule=rule.number)
            if rule.bypass:
                stuck = rule if match is not _Match.MATCH else unclear
                assert stuck is not None
                causes = _causes(stuck)
                assert causes, f"rule #{stuck.number} cannot be placed and says why not"
                return Verdict(
                    Bypass.UNKNOWABLE,
                    rule=rule.number,
                    shadowed=unclear.number if unclear is not None else None,
                    causes=causes,
                )
            if match is _Match.MATCH:
                if hops:
                    return Verdict(Bypass.PARTIAL, rule=rule.number, paths=hops)
                return Verdict(
                    Bypass.ABSENT,
                    rule=rule.number,
                    shadowed=_shadowed_below(self.rules, rule.number, host),
                )
            if unclear is None:
                unclear = rule
        if hops:
            return Verdict(Bypass.PARTIAL, paths=hops)
        return Verdict(Bypass.BYPASS if self._default_policy == "bypass" else Bypass.ABSENT)


def _literal(domain: object) -> bool:
    """True when the entry is one hostname: a STRING, with no wildcard to expand."""
    return isinstance(domain, str) and "*" not in domain


# The one `resources:` shape this model reads: an anchored literal path, optionally followed by
# the `([/?].*)?` suffix Authelia's own documentation writes to catch `/ext/` and `/ext?x=1`.
# The literal's charset carries no regex metacharacter, so nothing here can match a set.
_PATH_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~/")
_PATH_SUFFIX = "([/?].*)?"


def _literal_path(pattern: object) -> str | None:
    """The literal path an anchored `resources:` pattern names, or None when it is not one.

    `/` alone is refused on purpose: `^/$` would exempt EVERY request and so be a host-wide
    bypass wearing a path's clothes — the one thing a row's `machinePaths` must never be able
    to declare while check 4b reports its host as `gated`.
    """
    if not isinstance(pattern, str) or len(pattern) < 3:
        return None
    if not (pattern.startswith("^") and pattern.endswith("$")):
        return None
    body = pattern[1:-1]
    if body.endswith(_PATH_SUFFIX):
        body = body[: -len(_PATH_SUFFIX)]
    if body == "/" or not body.startswith("/") or any(ch not in _PATH_CHARS for ch in body):
        return None
    return body


def resources_scope(rule: dict) -> PathScope:
    """One rule's `resources:` AS A VALUE — the ONE normalization of that field."""
    raw = rule.get("resources")
    if raw is None:
        return PathScope.unspecified()
    entries = [raw] if isinstance(raw, str) else raw
    if not isinstance(entries, list) or not entries:
        return PathScope.unreadable(raw)
    paths: list[str] = []
    for entry in entries:
        path = _literal_path(entry)
        if path is None:
            return PathScope.unreadable(raw)
        if path not in paths:
            paths.append(path)
    return PathScope.listed(tuple(paths))


def _hop_shape(rule: Rule) -> bool:
    """Whether this rule's STRUCTURE is one host plus a path set — the shape a row can declare.

    Deliberately narrow: a path-scoped rule is a per-request predicate, so the one shape that
    can be compared with a row is the simplest — `policy: bypass`, ONE literal `domain`, no
    `networks:`, every `resources:` entry an anchored literal path. A rule that is structurally
    this but carries another predicate is refused by `_hop` (it exempts one user, not a hop),
    and `_causes` names that predicate.
    """
    return (
        rule.bypass
        and rule.paths.kind is PathScope.Kind.LISTED
        and rule.scope.kind is NetworkScope.Kind.UNSPECIFIED
        and len(rule.domains) == 1
        and _literal(rule.domains[0])
    )


def _hop(rule: Rule, host: str) -> tuple[str, ...] | None:
    """The paths this rule exempts on `host`, or None when it is not that host's hop."""
    if rule.predicates or not _hop_shape(rule) or str(rule.domains[0]).lower() != host.lower():
        return None
    return rule.paths.paths


def _match(rule: Rule, host: str) -> _Match:
    """Whether `rule` decides for `host`, might, or cannot — ONE switch on the scope."""
    if rule.scope.kind is NetworkScope.Kind.LISTED:
        return _Match.NO_MATCH
    wanted = host.lower()
    named = any(_literal(d) and d.lower() == wanted for d in rule.domains)
    unresolvable = "domain_regex" in rule.predicates or any(not _literal(d) for d in rule.domains)
    host_wide = (
        rule.scope.kind is NetworkScope.Kind.UNSPECIFIED
        and rule.paths.kind is PathScope.Kind.UNSPECIFIED
        and named
        and not rule.predicates
        and not unresolvable
    )
    if host_wide:
        return _Match.MATCH
    if named or unresolvable:
        return _Match.MAYBE
    return _Match.NO_MATCH


def _causes(rule: Rule) -> tuple[Cause, ...]:
    """EVERY reason this rule cannot be placed — one `Cause` per thing the file got wrong."""
    where = f"rule #{rule.number}"
    causes: list[Cause] = []
    if rule.scope.kind is NetworkScope.Kind.UNREADABLE:
        causes.append(
            Cause(
                "networks",
                f"{where} scopes its policy with `networks:` {rule.scope.raw!r}, which is not "
                f"the string or list of CIDRs this check reads — the rule answers for a slice of "
                f"clients nobody can name, and reading that as no scope at all would exempt every "
                f"client instead of the ones the rule meant",
            )
        )
    if rule.predicates:
        quotes = ", ".join(repr(token) for token in rule.predicates)
        causes.append(
            Cause(
                "predicate",
                f"{where} carries {quotes} — a predicate Ext Auth evaluates per request "
                f"(domain_regex/subject/query), which `scripts/gatemodel.py` does not model, so "
                f"whether it exempts this name cannot be answered here",
            )
        )
    if rule.paths.kind is PathScope.Kind.UNREADABLE:
        causes.append(
            Cause(
                "resources",
                f"{where} scopes its policy with `resources:` {rule.paths.raw!r}, which is not "
                f"an anchored LITERAL path (`^/ext$`, or `^/ext([/?].*)?$` as Authelia writes "
                f"it) — a pattern matching a set nobody can enumerate cannot be compared with "
                f"a row's `machinePaths`, and reading it as no path scope at all would exempt "
                f"the whole hostname",
            )
        )
    if rule.paths.kind is PathScope.Kind.LISTED and not _hop_shape(rule):
        causes.append(
            Cause(
                "resources",
                f"{where} scopes `resources:` to {list(rule.paths.paths)} but is not the one "
                f"shape this model places: a Machine Hop must be `policy: bypass` on ONE "
                f"literal `domain`, with no `networks:` and no other predicate (a `subject:` "
                f"would make it one user's exemption, a second domain one nobody declared)",
            )
        )
    unnameable = tuple(d for d in rule.domains if not _literal(d))
    if unnameable:
        quotes = ", ".join(repr(token) for token in unnameable)
        causes.append(
            Cause(
                "domain",
                f"{where} names {quotes}, which is not a literal hostname — the names it exempts "
                f"cannot be resolved, and a wildcard bypass rule exempts names nobody listed",
            )
        )
    return tuple(causes)


def _shadowed_below(rules: tuple[Rule, ...], after: int, host: str) -> int | None:
    """The first bypass rule BELOW `after` that names `host`, or None."""
    for rule in rules:
        if rule.number > after and rule.bypass and _match(rule, host) is _Match.MATCH:
            return rule.number
    return None


def _empty(diagnostics: list[Diagnostic]) -> AutheliaModel:
    """A model that knows nothing — what a text with no readable config answers."""
    return AutheliaModel(
        diagnostics=tuple(diagnostics),
        bypass_domains=None,
        scoped_rules=(),
        oidc_clients=(),
        rules=(),
        _default_policy="",
    )


def _domains(rule: dict) -> tuple[object, ...]:
    """The rule's `domain` AS WRITTEN: one entry, a list of them, or nothing."""
    raw = rule.get("domain")
    if raw is None:
        return ()
    if isinstance(raw, list):
        return tuple(entry for entry in raw if entry is not None)
    return (raw,)


def networks_scope(rule: dict) -> NetworkScope:
    """One rule's `networks:` AS A VALUE — the ONE normalization of that field."""
    raw = rule.get("networks")
    if raw is None:
        return NetworkScope.unspecified()
    if isinstance(raw, str):
        return NetworkScope.listed((raw,))
    if isinstance(raw, list) and raw:
        return NetworkScope.listed(tuple(str(n) for n in raw))
    if isinstance(raw, list):
        return NetworkScope.unspecified()
    return NetworkScope.unreadable(raw)


def _claims(oidc: dict, name: object) -> tuple[str, ...]:
    """The `id_token` claims of the `claims_policy` a client names, or nothing."""
    policies = oidc.get("claims_policies")
    if not isinstance(name, str) or not isinstance(policies, dict):
        return ()
    policy = policies.get(name)
    if not isinstance(policy, dict):
        return ()
    token = policy.get("id_token")
    return tuple(str(c) for c in token) if isinstance(token, list) else ()


def _oidc_shape(at: str, path: str) -> Diagnostic:
    return Diagnostic(
        "oidc",
        f"{at}: `configuration.yml`'s `{path}` is not the mapping or list this model "
        f"reads — the OIDC clients cannot be enumerated, so no `client_secret` digest is "
        f"weighed here; Authelia reads the same shape at config load and crashloops on it",
    )


def _clients(doc: dict, at: str) -> tuple[tuple[OidcClient, ...], Diagnostic | None]:
    """Every OIDC client as written, and the one shape that stopped that being readable."""
    oidc, err = yamlshape.mapping(doc, "identity_providers", "oidc")
    if err is not None:
        return (), _oidc_shape(at, err.field)
    assert oidc is not None
    clients, err = yamlshape.listing(oidc, "clients", prefix="identity_providers.oidc")
    if err is not None:
        return (), _oidc_shape(at, err.field)
    out: list[OidcClient] = []
    for client in clients or ():
        if not isinstance(client, dict):
            out.append(OidcClient(client_id=str(client), client_secret=""))
            continue
        name = client.get("claims_policy")
        policy = name if isinstance(name, str) else ""
        out.append(
            OidcClient(
                client_id=str(client.get("client_id") or ""),
                client_secret=str(client.get("client_secret") or ""),
                claims=_claims(oidc, name),
                claims_policy=policy,
            )
        )
    return tuple(out), None


def _one_line(err: Exception) -> str:
    return " ".join(str(err).split())[:120]


def read_authelia(config_text: str, *, config_file: str = DEFAULT_AUTHELIA_PATH) -> AutheliaModel:
    """The policy table `config_text` states, and self-formatted diagnostics for anything unreadable."""
    at = config_file
    if not isinstance(config_text, str) or not config_text.strip():
        return _empty([
            Diagnostic(
                "table",
                f"{at}: `configuration.yml` is empty or absent — the cluster's ONE policy table "
                f'(CONTEXT.md "Ext Auth") states nothing, so no name\'s ext-auth placement is '
                f"knowable, and the Gate Class table's first column cannot be compared with "
                f"anything",
                blocks_compare=True,
            )
        ])
    try:
        doc = yamlio.load(config_text)
    except yaml.YAMLError as err:
        return _empty([
            Diagnostic(
                "table",
                f"{at}: `configuration.yml` does not parse ({_one_line(err)!r}) — refusing to "
                f"compare a half-read policy table with the rows: an unreadable table and a table "
                f"with no bypass rule are the same answer to a check that only asks membership, "
                f"and only one of them is true",
                blocks_compare=True,
            )
        ])
    if not isinstance(doc, dict):
        return _empty([
            Diagnostic(
                "table",
                f"{at}: `configuration.yml` carries no readable `access_control` "
                f"({type(doc).__name__!r}) — every request that reaches the edge then falls to "
                f"Authelia's own default, and whether a name is bypassed is unknowable offline",
                blocks_compare=True,
            )
        ])

    diagnostics: list[Diagnostic] = []
    access_control = doc.get("access_control")
    raw_rules = access_control.get("rules") if isinstance(access_control, dict) else None
    if not isinstance(raw_rules, list):
        which = "access_control" if access_control is None else "rules"
        diagnostics.append(
            Diagnostic(
                "table",
                f"{at}: `configuration.yml` carries no readable `access_control` ({which!r}) "
                f"— every request that reaches the edge then falls to Authelia's own default, and "
                f"whether a name is bypassed is unknowable offline",
                blocks_compare=True,
            )
        )
        raw_rules = []

    rules: list[Rule] = []
    named_bypass: set[str] = set()
    scoped: list[ScopedRule] = []
    bypass_is_wide = False
    for number, raw in enumerate(raw_rules, 1):
        if not isinstance(raw, dict):
            diagnostics.append(
                Diagnostic(
                    "rule",
                    f"{at}: `configuration.yml`'s `access_control.rules` #{number} is not a mapping — "
                    f"the entry names no `domain` and carries no `policy`, so it can match no hostname "
                    f"and exempts nothing (only `policy: bypass` exempts); it also moves no other "
                    f"name's placement, which is why this is one finding and not a `cannot judge` for "
                    f"every hostname in the table",
                )
            )
            rules.append(Rule(number, (), (NOT_A_MAPPING,), False, "", NetworkScope.unspecified()))
            continue
        policy = str(raw.get("policy") or "")
        scope = networks_scope(raw)
        paths = resources_scope(raw)
        rule = Rule(
            number=number,
            domains=_domains(raw),
            # `resources` leaves the predicate list in the ONE shape this model reads: a listed
            # path set is a value (`PathScope`), not an unmodelled predicate. An UNREADABLE one
            # stays a cause of its own (`_causes`), never a silent host-wide match.
            predicates=tuple(
                k for k in UNMODELLED if k in raw and not (k == "resources" and paths.kind is not PathScope.Kind.UNSPECIFIED)
            ),
            bypass=policy == "bypass",
            policy=policy,
            scope=scope,
            paths=paths,
        )
        rules.append(rule)
        if scope.kind is NetworkScope.Kind.LISTED:
            scoped.append(ScopedRule(number, policy, rule.domains, scope.cidrs))
            continue
        if not rule.bypass:
            continue
        if rule.paths.kind is not PathScope.Kind.UNSPECIFIED:
            # A path-scoped rule exempts PATHS, not the hostname (`path_domains` carries it):
            # enumerating its domain here would call the host ungated and hide the gate a
            # `gated` row's own `machinePaths` is there to describe.
            continue
        for domain in rule.domains:
            if _literal(domain):
                named_bypass.add(domain.lower())
            else:
                bypass_is_wide = True

    clients, client_diag = _clients(doc, at)
    if client_diag is not None:
        diagnostics.append(client_diag)

    return AutheliaModel(
        diagnostics=tuple(diagnostics),
        bypass_domains=None if bypass_is_wide else frozenset(named_bypass),
        scoped_rules=tuple(scoped),
        oidc_clients=clients,
        rules=tuple(rules),
        _default_policy=(
            str(access_control.get("default_policy") or "") if isinstance(access_control, dict) else ""
        ),
    )


def read_authelia_configmap(
    configmap_doc: object,
    *,
    config_file: str = DEFAULT_AUTHELIA_PATH,
) -> AutheliaModel:
    """Parse an Authelia ConfigMap document's `data.configuration.yml` into `AutheliaModel`.

    A `data:` that is not a mapping is read as no text at all, which `read_authelia`
    answers as empty/absent: a shape a file can contain must never be a traceback.
    """
    data = configmap_doc.get("data") if isinstance(configmap_doc, Mapping) else None
    config_text = data.get("configuration.yml", "") if isinstance(data, Mapping) else ""
    return read_authelia(config_text, config_file=config_file)


# ------------------------------------------------------------ Shared helpers


def known_networks_help() -> str:
    """The allowlist WITH its justifications — the why is what a reader needs."""
    return "; ".join(f"{cidr} ({why})" for cidr, why in KNOWN_NETWORKS.items())


def _require_known_network(out: list[str], cidr: str, where: str) -> None:
    """Reject a wildcard, then reject any network this cluster does not have."""
    if cidr in {"0.0.0.0/0", "::/0"}:
        out.append(
            f"{where} uses {cidr} — every peer may then forge X-Forwarded-For (the frp-era "
            f"PROXY-protocol rule this repo deleted for exactly that reason)"
        )
        return
    if cidr not in KNOWN_NETWORKS:
        out.append(
            f"{where} uses {cidr}, which is not a network this cluster has — a CIDR that "
            f"matches nothing fails silently (authelia logs no unmatched rule). Known: "
            f"{known_networks_help()}"
        )


# ----------------------------------------------------------------- route_class


def diagnose_route_class(gate: hostclass.HostClasses, app_names: Iterable[str]) -> tuple[str, ...]:
    """Every route-bearing row must declare an `edge:` Gate Class — in BOTH registries."""
    out: list[str] = []
    unclassed_apps = {name for name, _ in gate.unclassed_routes(hostclass.Registry.APP)}
    for name in sorted(app_names):
        if not gate.hosts_of(name):
            continue
        if name in unclassed_apps or gate.row_of(name, origin=hostclass.Registry.APP) is None:
            out.append(
                f"apps/{name} has an HTTPRoute but its registry row declares no `edge:` "
                f"Gate Class ({' | '.join(gateclass.NAMES)})"
            )
    for name, hosts in gate.unclassed_routes(hostclass.Registry.PIVOT):
        out.append(
            f"Infra Pivot row {name} owns {' | '.join(sorted(hosts))} but "
            f"declares no `edge:` Gate Class ({' | '.join(gateclass.NAMES)}) — without one "
            f"check 4b cannot weigh the Authelia bypass table against it, and `public: true` "
            f"(legal on native/machine only) cannot be judged"
        )
    return tuple(out)


# --------------------------------------------------------------- authelia_oidc


def diagnose_authelia_oidc(model: AutheliaModel) -> tuple[str, ...]:
    """Every OIDC `client_secret` must decode under go-crypt's crypt(3) alphabet."""
    out: list[str] = [d.message for d in model.diagnostics_for("oidc")]
    for client in model.oidc_clients:
        secret = client.client_secret
        parts = secret.split("$")
        cid = client.client_id
        if not secret.startswith("$pbkdf2-"):
            out.append(f"authelia oidc client {cid}: client_secret is not a $pbkdf2-$ digest")
            continue
        if (
            len(parts) != 5
            or parts[1] != "pbkdf2-sha512"
            or not parts[2].isdigit()
            or not parts[3]
            or not parts[4]
        ):
            out.append(
                f"authelia oidc client {cid}: digest {secret[:40]}… is not "
                f"$pbkdf2-sha512$<iter>$<salt>$<key>"
            )
            continue
        for label, part, nbytes in (("salt", parts[3], 16), ("key", parts[4], 64)):
            chars = len(part) * 6 // 8  # raw (unpadded) base64: 4 chars per 3 bytes
            if set(part) - _CRYPT_ALPHABET:
                out.append(
                    f"authelia oidc client {cid}: digest {label} has characters outside the "
                    f"crypt(3) base64 alphabet (A-Za-z0-9./ — go-crypt, NOT standard +/); "
                    f"authelia will crashloop on this config. Regenerate with the header recipe"
                )
            elif chars != nbytes:
                out.append(
                    f"authelia oidc client {cid}: digest {label} is {len(part)} chars "
                    f"({chars}B decoded), expected the {nbytes}B encoding — regenerate"
                )
    return tuple(out)


# --------------------------------------------------------- 4b. gate_bypass


def _authelia_unenumerable(authelia_file: str) -> str:
    return (
        f"{authelia_file}: `configuration.yml`'s bypass rules name at least one domain that is not a "
        f"literal hostname, so the set of bypassed names cannot be enumerated offline — the "
        f"sso/native/machine direction (an app whose row asks for `bypass` and has no rule) is "
        f"declined for this run rather than decided from a list nobody read: a wildcard here "
        f"may be the very exemption such a name is looking for"
    )


def _authelia_cannot_judge(host: str, verdict: Verdict, authelia_file: str) -> list[str]:
    shadow = (
        f"; it sits below rule #{verdict.shadowed}, which may match the name first "
        f"(access_control is first-match-wins)"
        if verdict.shadowed is not None
        else ""
    )
    return [
        f"cannot judge {host}: {cause.message}{shadow} — the Gate Class table's "
        f"ext-auth column says this name's placement is decided by {authelia_file}, and a "
        f"placement nobody can read is not a placement the rows may assume"
        for cause in verdict.causes
    ]


def _authelia_missing(host: str, klass: str, verdict: Verdict, model: AutheliaModel) -> str:
    shadow = (
        f" A bypass rule at #{verdict.shadowed} does name it, but rule #{verdict.rule} matches "
        f"first — access_control is first-match-wins, so that rule never runs."
        if verdict.shadowed is not None
        else ""
    )
    # A `networks:` rule's domains are as-written, so a non-string entry is skipped here.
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


def _declared_hops(row: Mapping[str, object] | None) -> tuple[str, ...]:
    """The `machinePaths` a row declares — the paths it says are its Machine Hop."""
    raw = row.get("machinePaths") if isinstance(row, Mapping) else None
    return tuple(str(p) for p in raw) if isinstance(raw, list) else ()


def _authelia_hop_undeclared(
    host: str,
    owner: str | None,
    row: Mapping[str, object] | None,
    verdict: Verdict,
    authelia_file: str,
) -> str:
    """A path-scoped exemption nothing in the rows asks for: an unreviewed hole in the gate."""
    if owner is None or row is None:
        return (
            f"{authelia_file} exempts {host} at {list(verdict.paths)} from Ext Auth (rule "
            f"#{verdict.rule}), but no row in either ResourceSet owns that hostname — the path "
            f"is ungated and nothing declares it. A Machine Hop is the row field `machinePaths` "
            f"(CONTEXT.md), so either register the app or delete the rule"
        )
    return (
        f"{authelia_file} exempts {host} at {list(verdict.paths)} from Ext Auth (rule "
        f"#{verdict.rule}), but its row ({owner}) declares no `machinePaths` — a `gated` row "
        f"that declares nothing says the WHOLE name sits behind Ext Auth, so this rule opens a "
        f"path the registry does not describe (and nothing states what protects it)"
    )


def _authelia_hop_mismatch(
    host: str,
    owner: str | None,
    hops: tuple[str, ...],
    verdict: Verdict,
    authelia_file: str,
) -> str:
    """A declared Machine Hop the policy table does not state, or states differently."""
    if verdict.placement is Bypass.BYPASS:
        return (
            f"{owner} declares machinePaths {list(hops)}, but {authelia_file} bypasses {host} "
            f"WHOLESALE (rule #{verdict.rule}) — a declared hop is a path exemption, and a "
            f"host-wide `bypass` rule hands every client the web hop too: narrow the rule to "
            f"`resources:` so only the declared paths leave Ext Auth"
        )
    if verdict.placement is Bypass.ABSENT:
        shadow = (
            f" A rule at #{verdict.rule} answers for the whole host first, so a hop rule below "
            f"it never runs (access_control is first-match-wins)."
            if verdict.rule is not None
            else ""
        )
        return (
            f"{owner} declares machinePaths {list(hops)}, but {authelia_file} has no "
            f"path-scoped `bypass` rule for {host} — Ext Auth then challenges the machine hop "
            f"and the extension gets a redirect it cannot follow.{shadow}"
        )
    return (
        f"{owner} declares machinePaths {list(hops)}, but {authelia_file} exempts {host} at "
        f"{list(verdict.paths)} — the row and the policy table must name the SAME paths, or the "
        f"row describes a hop it does not have and a path stays gated (or open) at the edge"
    )


def _authelia_hop_blocked(host: str, klass: str, verdict: Verdict) -> str:
    """A `sso`/`native`/`machine` host the table only exempts on a path: a half-exemption."""
    return (
        f"{host} is {klass} but authelia only exempts it at {list(verdict.paths)} — the Gate "
        f"Class table says `bypass` for {klass}, so the client that cannot answer a browser gate "
        f"is blocked everywhere else on this name. Exempt the hostname whole, not a path of it"
    )


def _authelia_stray(host: str, owner: str | None, row: Mapping[str, object] | None) -> str:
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


def diagnose_gate_bypass(
    gate: hostclass.HostClasses,
    model: AutheliaModel,
    *,
    authelia_file: str = DEFAULT_AUTHELIA_PATH,
) -> tuple[str, ...]:
    """Compare Authelia's `access_control` bypass rules against the Gate Class ext-auth column."""
    if not model.table_readable:
        return tuple(d.message for d in model.diagnostics_for("table"))

    out: list[str] = [d.message for d in model.diagnostics_for("rule")]
    enumerable = model.bypass_domains is not None
    if not enumerable:
        out.append(_authelia_unenumerable(authelia_file))

    candidates = set(gate.hosts())
    if enumerable and model.bypass_domains is not None:
        candidates |= model.bypass_domains
    candidates |= model.path_domains
    for host in sorted(candidates):
        answer = gate.class_of(host)
        owner = answer.owner if answer is not None else None
        row = answer.row if answer is not None else None
        declared = row.get("edge") if row else None
        klass = answer.klass if answer is not None else None
        hops = _declared_hops(row)
        verdict = model.bypass(host)
        if verdict.placement is Bypass.UNKNOWABLE:
            out.extend(_authelia_cannot_judge(host, verdict, authelia_file))
            continue
        if verdict.placement is Bypass.PARTIAL or hops:
            if klass is not None and klass.ext_auth is gateclass.ExtAuth.BYPASS:
                out.append(_authelia_hop_blocked(host, klass.name, verdict))
                continue
            if verdict.placement is Bypass.PARTIAL and not hops:
                out.append(_authelia_hop_undeclared(host, owner, row, verdict, authelia_file))
                continue
            if set(verdict.paths) != set(hops):
                out.append(_authelia_hop_mismatch(host, owner, hops, verdict, authelia_file))
            continue
        if klass is not None and klass.ext_auth is gateclass.ExtAuth.BYPASS:
            if verdict.placement is Bypass.ABSENT and enumerable:
                out.append(_authelia_missing(host, klass.name, verdict, model))
            continue
        if verdict.placement is Bypass.BYPASS:
            if declared is None and answer is not None and answer.origin is hostclass.Registry.PIVOT:
                # Infra Pivot absence is `route_class`'s finding; avoid double-reporting it here.
                continue
            out.append(_authelia_stray(host, owner, row))
    return tuple(out)


# --------------------------------------------------------------- gate_policy


def _gate_policy_identity(sp_file: str, sp: object) -> list[str]:
    out: list[str] = []
    metadata = yamlshape.read_mapping(
        out,
        sp_file,
        sp,
        "metadata",
        why="the namespace this policy lives in cannot be read, so whether it is the "
        "SecurityPolicy in `networking` that gates the edge is not weighed here",
    )
    if metadata is None:
        return out
    kind = sp.get("kind") if isinstance(sp, Mapping) else None
    if kind != "SecurityPolicy" or metadata.get("namespace") != "networking":
        return [f"{sp_file} must declare a SecurityPolicy in `networking`"]
    return []


def _gate_policy_targets(sp_file: str, spec: dict) -> list[str]:
    out: list[str] = []
    targets = yamlshape.read_list(
        out,
        sp_file,
        spec,
        "targetRefs",
        why="which Gateway this policy attaches to cannot be read, so whether the edge "
        "is the object it gates is not weighed here",
    )
    if targets is None:
        return out
    rows_idx, errs = yamlshape.items(targets, "targetRefs", dict)
    if errs:
        return [
            err.format(
                sp_file,
                "a targetRef that is not a mapping names no Gateway, so whether this policy "
                "attaches to the edge is not weighed here",
            )
            for err in errs
        ]
    if not any(t.get("kind") == "Gateway" and t.get("name") == "edge" for _, t in rows_idx):
        return [
            f"{sp_file}: targetRefs must name Gateway `edge` — a route-scoped gate "
            f"makes every app opt IN again, which is the regression ADR-0020 removed "
            f"(5 hand-mounted routes of 28)"
        ]
    return []


def _header_names(sp_file: str, field: str, value: object, out: list[str]) -> set[str] | None:
    entries, errs = yamlshape.list_of(
        value,
        kind=str,
        prefix=field,
        want_list="a list of header names",
        want_item="a header name",
    )
    if errs:
        for err in errs:
            why = (
                "the headers Envoy Gateway forwards cannot be read here, so which of them "
                "this list omits is not weighed"
                if err.field == field
                else "a header is named by a string, so the requirements this list carries "
                "cannot be judged while one of its entries is not one"
            )
            out.append(err.format(sp_file, why))
        return None
    assert entries is not None
    return {entry.lower() for _, entry in entries}


def _gate_policy_ext_auth(sp_file: str, spec: dict) -> list[str]:
    out: list[str] = []
    ext = yamlshape.read_mapping(
        out,
        sp_file,
        spec,
        "extAuth",
        why="whether the gate fails closed, the endpoint it calls and the headers it "
        "forwards cannot be read here, so none of them is weighed",
    )
    if ext is None:
        return out
    if ext.get("failOpen") is not False:
        out.append(
            f"{sp_file}: extAuth.failOpen must be present and false — `false` is Envoy "
            f"Gateway's default AND the switch that keeps a broken Authelia from "
            f"becoming an OPEN edge; an absent key is a decision nobody can read"
        )
    http = yamlshape.read_mapping(
        out,
        sp_file,
        ext,
        "http",
        prefix="extAuth",
        why="the ext-auth path, the Service it reaches and the headers it forwards "
        "cannot be read here, so none of them is weighed",
    )
    if http is None:
        return out
    if http.get("path") != "/api/forward-auth":
        out.append(
            f"{sp_file}: extAuth.http.path is {http.get('path')!r} — the ext-auth "
            f"endpoint is /api/forward-auth (ADR-0078: Casdoor answers it, and the "
            f"`X-Original-URL` header is what makes it reply 401 + Location rather "
            f"than a 302 Envoy turns into a 500)"
        )
    backends = yamlshape.read_list(
        out,
        sp_file,
        http,
        "backendRefs",
        prefix="extAuth.http",
        why="the Service the gate calls for every decision cannot be read, so whether "
        "it reaches casdoor:8000 is not weighed here",
    )
    if backends is not None:
        backend_rows, errs = yamlshape.items(backends, "extAuth.http.backendRefs", dict)
        if errs:
            out.extend(
                err.format(
                    sp_file,
                    "a backendRef that is not a mapping names no Service, so whether the gate "
                    "reaches casdoor:8000 is not weighed here",
                )
                for err in errs
            )
        elif not any(
            b.get("name") == "casdoor" and str(b.get("port")) == "8000" for _, b in backend_rows
        ):
            out.append(f"{sp_file}: extAuth.http.backendRefs must reach casdoor:8000")
    to_auth = _header_names(sp_file, "extAuth.headersToExtAuth", ext.get("headersToExtAuth"), out)
    if to_auth is not None:
        for need in ("cookie", "authorization", "x-forwarded-for", "x-forwarded-proto"):
            if need not in to_auth:
                out.append(
                    f"{sp_file}: extAuth.headersToExtAuth is missing {need!r}. Envoy Gateway's "
                    f"HTTP ext-auth forwards ONLY Host/Method/Path/Content-Length/Authorization "
                    f"unless this list says otherwise, and it only copies what the request "
                    f"carries: no `cookie` = no session ever, no `x-forwarded-for` = the auth "
                    f"server sees the connector pod instead of the client. Neither errors on "
                    f"its own, and neither list can invent a value (ADR-0079 is why the host and "
                    f"the path are read from the subrequest instead)."
                )
    to_backend = _header_names(
        sp_file, "extAuth.http.headersToBackend", http.get("headersToBackend"), out
    )
    if to_backend is not None:
        for need in ("x-forwarded-user", "x-forwarded-groups", "x-forwarded-email"):
            if need not in to_backend:
                out.append(f"{sp_file}: extAuth.http.headersToBackend is missing {need!r}")
    return out


def diagnose_gate_policy(
    sp_doc: object | None,
    *,
    path: str = DEFAULT_SECURITY_POLICY_PATH,
) -> tuple[str, ...]:
    """Assert the Gateway-scoped, fail-closed `SecurityPolicy` and its Ext Auth headers."""
    if sp_doc is None:
        return (f"{path} is missing — nothing gates the edge",)
    out = _gate_policy_identity(path, sp_doc)
    spec = yamlshape.read_mapping(
        out,
        path,
        sp_doc,
        "spec",
        why="the targetRefs, the extAuth block and the header lists that decide the gate "
        "cannot be read here, so not one of them is weighed",
    )
    if spec is None:
        return tuple(out)
    out.extend(_gate_policy_targets(path, spec))
    out.extend(_gate_policy_ext_auth(path, spec))
    return tuple(out)


# ----------------------------------------------------- retired_route_filters


def diagnose_retired_route_filters(
    route_rules: Sequence[tuple[str, Sequence[tuple[int, Mapping]]]],
) -> tuple[str, ...]:
    """Flag HTTPRoutes still mounting the retired `authelia-forward-auth` filter.

    The input is each route's `rel` with the rule mappings `routemodel.read` already
    parsed and indexed (`RouteDoc.rule_mappings`), NOT the raw document (#476): the route
    document's own shape is check 12's, which is why this walk starts at `filters` and
    names only what it meets below it.
    """
    out: list[str] = []
    legacy_filter: set[str] = set()
    for rel, rules in route_rules:
        for ri, rule in rules:
            filters = yamlshape.read_list(
                out,
                rel,
                rule,
                "filters",
                prefix=f"spec.rules[{ri}]",
                why="the filters this route mounts cannot be read, so whether one of "
                "them is the retired authelia-forward-auth is not weighed here",
            )
            if filters is None:
                continue
            for fi, flt in enumerate(filters):
                flt_map = yamlshape.read_mapping(
                    out,
                    rel,
                    flt,
                    prefix=f"spec.rules[{ri}].filters[{fi}]",
                    why="a filter that is not a mapping names no Middleware, so whether "
                    "it is the retired one is not weighed here",
                )
                if flt_map is None:
                    continue
                ext = yamlshape.read_mapping(
                    out,
                    rel,
                    flt_map,
                    "extensionRef",
                    prefix=f"spec.rules[{ri}].filters[{fi}]",
                    why="the Middleware this filter names cannot be read, so whether it "
                    "is the retired one is not weighed here",
                )
                if ext is not None and ext.get("name") == "authelia-forward-auth":
                    legacy_filter.add(rel)

    for rf in sorted(legacy_filter):
        out.append(f"{rf} still mounts the retired per-route authelia-forward-auth filter")
    return tuple(out)


# -------------------------------------------------------- 4c. ext_auth_source


def _client_traffic_policy_identity(ctp_file: str, ctp: object) -> list[str]:
    out: list[str] = []
    metadata = yamlshape.read_mapping(
        out,
        ctp_file,
        ctp,
        "metadata",
        why="the namespace this policy lives in cannot be read, so whether it is the "
        "ClientTrafficPolicy in `networking` that answers for the edge is not "
        "weighed here",
    )
    if metadata is None:
        return out
    kind = ctp.get("kind") if isinstance(ctp, Mapping) else None
    if kind != "ClientTrafficPolicy" or metadata.get("namespace") != "networking":
        return [f"{ctp_file} must declare a ClientTrafficPolicy in `networking`"]
    return []


def _client_ip_trust(ctp_file: str, ctp: object) -> list[str]:
    out: list[str] = []
    spec = yamlshape.read_mapping(
        out,
        ctp_file,
        ctp,
        "spec",
        why="the targetRefs and the client-IP detection this check asserts — the whole "
        "X-Forwarded-For boundary — cannot be read here",
    )
    if spec is None:
        return out
    targets = yamlshape.read_list(
        out,
        ctp_file,
        spec,
        "targetRefs",
        prefix="spec",
        why="which Gateway this policy attaches to cannot be read, so whether the edge "
        "is the object it gates is not weighed here",
    )
    if targets is not None and not any(
        isinstance(t, Mapping) and t.get("kind") == "Gateway" and t.get("name") == "edge"
        for t in targets
    ):
        out.append(f"{ctp_file}: targetRefs must name Gateway `edge`")
    xff = yamlshape.read_mapping(
        out,
        ctp_file,
        spec,
        "clientIPDetection",
        "xForwardedFor",
        prefix="spec",
        why="the edge's client-IP trust is not something this check can judge",
    )
    if xff is None:
        return out
    if "numTrustedHops" in xff:
        out.append(
            f"{ctp_file}: numTrustedHops is set AND trustedCIDRs is the right shape here — "
            f"a hop count assumes one fixed proxy depth, while the tunnel path has one "
            f"proxy in front of the edge and the LAN path has none. They are mutually "
            f"exclusive fields"
        )
    trusted = yamlshape.read_list(
        out,
        ctp_file,
        xff,
        "trustedCIDRs",
        prefix="spec.clientIPDetection.xForwardedFor",
        want="a list of CIDRs",
        why="the peers whose X-Forwarded-For the edge believes cannot be read — which is "
        "not an empty list, where every request collapses to the connector's pod "
        "address",
    )
    if trusted is None:
        return out
    trusted_ips = [str(n) for n in trusted]
    if not trusted_ips:
        out.append(
            f"{ctp_file}: clientIPDetection.xForwardedFor.trustedCIDRs is empty or absent "
            f"— the edge then treats every peer as the client and/or rewrites the chain, "
            f"so every request reaches Authelia as the connector's pod address with "
            f"nothing red anywhere"
        )
    for net in trusted_ips:
        _require_known_network(out, net, f"{ctp_file} clientIPDetection.xForwardedFor.trustedCIDRs")
    return out


def diagnose_ext_auth_source(
    gate: hostclass.HostClasses,
    model: AutheliaModel,
    ctp_doc: object | None,
    *,
    ctp_path: str = DEFAULT_CLIENT_TRAFFIC_POLICY_PATH,
) -> tuple[str, ...]:
    """Assert `access_control` host/network soundness and `ClientTrafficPolicy` XFF trust."""
    out: list[str] = []
    servable_names = gate.hosts()

    for rule in model.rules:
        if NOT_A_MAPPING in rule.predicates:
            continue  # `gate_bypass` reports non-mapping rules; no `policy` or `domain` here
        where = f"authelia access_control rule #{rule.number} ({rule.policy})"
        for host in rule.domains:
            if str(host) not in servable_names:
                out.append(
                    f"{where} names {host}, which no "
                    f"HTTPRoute serves — it guards no real object today, and the day a "
                    f"route with that name appears it exempts it without a word"
                )
        if rule.scope.kind is NetworkScope.Kind.UNREADABLE:
            out.append(
                yamlshape.ShapeError(
                    "networks:",
                    type(rule.scope.raw).__name__,
                    "a string or a list of CIDRs",
                ).format(
                    where,
                    "the network this rule scopes its policy to cannot be weighed against the "
                    "networks this cluster has, and an unreadable scope is not the empty one "
                    "(which is every client)",
                )
            )
            continue
        if rule.scope.cidrs and not rule.domains:
            out.append(
                f"{where} scopes a policy to {list(rule.scope.cidrs)} but "
                f"names no literal `domain` — a `domain_regex` is not accepted for network "
                f"scoping: the rule must name the object it guards, and 'whatever matches the "
                f"regex' is the operator fallback's job (which takes no networks)"
            )
        for net in rule.scope.cidrs:
            _require_known_network(out, net, where)

    if ctp_doc is None:
        out.append(f"{ctp_path} is missing — the edge states no client-IP trust at all")
    else:
        out.extend(_client_traffic_policy_identity(ctp_path, ctp_doc))
        out.extend(_client_ip_trust(ctp_path, ctp_doc))
    return tuple(out)


# --------------------------------------------------- unified single-pass entry


def diagnose(
    gate: hostclass.HostClasses,
    app_names: Iterable[str],
    authelia_configmap_doc: object,
    route_rules: Sequence[tuple[str, Sequence[tuple[int, Mapping]]]],
    security_policy_doc: object | None,
    client_traffic_policy_doc: object | None,
    *,
    paths: GatePaths = GatePaths(),
) -> tuple[GateDiagnostic, ...]:
    """Run every Gate Class / Ext Auth assertion in report order, reading `AutheliaModel` once."""
    model = read_authelia_configmap(authelia_configmap_doc, config_file=paths.authelia_config)
    out: list[GateDiagnostic] = []
    out.extend(
        GateDiagnostic("route_class", "route", msg)
        for msg in diagnose_route_class(gate, app_names)
    )
    out.extend(
        GateDiagnostic("authelia_oidc", "oidc", msg)
        for msg in diagnose_authelia_oidc(model)
    )
    out.extend(
        GateDiagnostic("gate_bypass", "edge", msg)
        for msg in diagnose_gate_bypass(gate, model, authelia_file=paths.authelia_config)
    )
    out.extend(
        GateDiagnostic("gate_policy", "gate", msg)
        for msg in diagnose_gate_policy(security_policy_doc, path=paths.security_policy)
    )
    out.extend(
        GateDiagnostic("retired_route_filters", "retired", msg)
        for msg in diagnose_retired_route_filters(route_rules)
    )
    out.extend(
        GateDiagnostic("ext_auth_source", "edge", msg)
        for msg in diagnose_ext_auth_source(
            gate,
            model,
            client_traffic_policy_doc,
            ctp_path=paths.client_traffic_policy,
        )
    )
    return tuple(out)
