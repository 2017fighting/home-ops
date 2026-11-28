#!/usr/bin/env python3
"""The Authelia Model: the cluster's one policy table, read as data.

TEXT IN, A MODEL OUT — `read(config_text, *, labels=...)` takes the bytes of
`apps/authelia/configmap.yaml`'s `configuration.yml`, and answers what Authelia's
`access_control` says about a hostname (`bypass(host)`), every parsed rule (`rules`),
the `networks:` rules as written (`scoped_rules`), the OIDC clients (`oidc_clients`), and
self-formatted `Diagnostic` / `Cause` entries for everything it could not read. It opens no
file, holds no `Snapshot` or `Finding`, and imports nothing beyond the standard library
and PyYAML.

THE WALK, stated once because it is the whole safety argument:

    a rule whose `networks:` slice answers for some clients  -> stepped over (scoped_rules)
    a rule whose `networks:` cannot be read                 -> scope UNREADABLE, so the hosts
                                                               it names are UNKNOWABLE
    a rule that matches literally and carries no predicate   -> decides: BYPASS or ABSENT
    a rule that matches literally but carries a predicate    -> UNKNOWABLE (that subject/query)
    a rule this model cannot evaluate (domain_regex, wildcard) -> it MAY match, so it can
                                                                  shadow a bypass below it
    nothing matched                                          -> the default policy
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from enum import Enum

import yaml

UNMODELLED: tuple[str, ...] = ("domain_regex", "subject", "query", "resources")
NOT_A_MAPPING = "<not a mapping>"


class Bypass(Enum):
    """Where `access_control` puts ONE hostname, as far as the text says."""

    BYPASS = "bypass"  # a `policy: bypass` rule names it and nothing shadows that rule
    ABSENT = "absent"  # a rule decides otherwise, or the default policy is not bypass
    UNKNOWABLE = "unknowable"  # the text does not let this model place it


@dataclass(frozen=True)
class AutheliaLabels:
    """Caller-supplied file labels inserted into diagnostic messages."""

    config_file: str = "configuration.yml"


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
    """The answer for one hostname: the placement, the rule that decided it, why not."""

    placement: Bypass
    rule: int | None = None
    shadowed: int | None = None
    causes: tuple[Cause, ...] = ()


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

    def bypass(self, host: str) -> Verdict:
        """Whether `access_control` exempts `host` from the gate — ORDER-AWARE."""
        blocking = tuple(d for d in self.diagnostics if d.blocks_compare)
        if blocking:
            return Verdict(Bypass.UNKNOWABLE, causes=(Cause("table", blocking[0].message),))
        unclear: Rule | None = None
        for rule in self.rules:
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
                return Verdict(
                    Bypass.ABSENT,
                    rule=rule.number,
                    shadowed=_shadowed_below(self.rules, rule.number, host),
                )
            if unclear is None:
                unclear = rule
        return Verdict(Bypass.BYPASS if self._default_policy == "bypass" else Bypass.ABSENT)


def _literal(domain: object) -> bool:
    """True when the entry is one hostname: a STRING, with no wildcard to expand."""
    return isinstance(domain, str) and "*" not in domain


def _match(rule: Rule, host: str) -> _Match:
    """Whether `rule` decides for `host`, might, or cannot — ONE switch on the scope."""
    if rule.scope.kind is NetworkScope.Kind.LISTED:
        return _Match.NO_MATCH
    wanted = host.lower()
    named = any(_literal(d) and d.lower() == wanted for d in rule.domains)
    unresolvable = "domain_regex" in rule.predicates or any(not _literal(d) for d in rule.domains)
    if rule.scope.kind is NetworkScope.Kind.UNSPECIFIED and named and not rule.predicates and not unresolvable:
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
                f"(domain_regex/subject/query/resources), which `scripts/autheliamodel.py` does not "
                f"model, so whether it exempts this name cannot be answered here",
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
    providers = doc.get("identity_providers")
    if providers is not None and not isinstance(providers, dict):
        return (), _oidc_shape(at, "identity_providers")
    oidc = providers.get("oidc") if providers else None
    if oidc is not None and not isinstance(oidc, dict):
        return (), _oidc_shape(at, "identity_providers.oidc")
    clients = oidc.get("clients") if oidc else None
    if clients is not None and not isinstance(clients, list):
        return (), _oidc_shape(at, "identity_providers.oidc.clients")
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


def read(config_text: str, *, labels: AutheliaLabels = AutheliaLabels()) -> AutheliaModel:
    """The policy table `config_text` states, and self-formatted diagnostics for anything unreadable."""
    at = labels.config_file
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
        doc = yaml.safe_load(config_text)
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
        rule = Rule(
            number=number,
            domains=_domains(raw),
            predicates=tuple(k for k in UNMODELLED if k in raw),
            bypass=policy == "bypass",
            policy=policy,
            scope=scope,
        )
        rules.append(rule)
        if scope.kind is NetworkScope.Kind.LISTED:
            scoped.append(ScopedRule(number, policy, rule.domains, scope.cidrs))
            continue
        if not rule.bypass:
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
