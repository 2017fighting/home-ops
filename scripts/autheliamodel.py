#!/usr/bin/env python3
"""The Authelia Model: the cluster's one policy table, read as data.

TEXT IN, A MODEL OUT — and nothing else. `read(config_text)` takes the bytes of
`apps/authelia/configmap.yaml`'s `configuration.yml`, and answers what Authelia's
`access_control` says about a hostname, the `networks:` rules as written, the OIDC clients
and every reason a piece could not be read (#412). It opens no file, names no path, holds
no `Finding`, writes no sentence, and imports nothing but the standard library and PyYAML.
It is `cfmodel`'s contract one guest over: that model reads Terraform's DERIVATION of the
Gate Class, this one reads the hand-written POLICY that answers for it.

WHY THIS MODULE EXISTS. Check 4b used to BE this read: it `yaml.safe_load`ed the config
inline, collected every rule whose policy was `bypass` and which carried no `networks:`,
and compared that set with the rows — and it read the FILE, not the TABLE: Authelia's
`access_control` is a first-match-wins list, so a bypass rule placed below a rule that
matches the same hostname never runs, and the old check counted it as an exemption anyway
(green, and the client it was meant to exempt still meets the gate). Order is not a detail
of this file; it is half of what the file says.

WHAT IT ANSWERS: A PLACEMENT, PER HOSTNAME. The caller's question is not "which rules say
bypass?" but "is this name bypassed, not bypassed, or unknowable?" — so the interface is
that question:

    model = autheliamodel.read(text)
    model.bypass("grafana.example.com")
    # BYPASS (rule 1) | ABSENT (rule 2, or the default policy) | UNKNOWABLE (reason, rule)

THE WALK, stated once because it is the whole safety argument:

    a rule whose `networks:` slice answers for some clients  -> stepped over (scoped_rules)
    a rule that matches literally and carries no predicate   -> decides: BYPASS or ABSENT
    a rule that matches literally but carries a predicate    -> UNKNOWABLE (that subject/query)
    a rule this model cannot evaluate (domain_regex, wildcard) -> it MAY match, so it can
                                                                 shadow a bypass below it
    nothing matched                                          -> the default policy

Only a `bypass` policy can make a name bypassed, which is why a rule that cannot be placed
does not poison every hostname below it: a `one_factor` fallback that may match this host
still leaves "not bypassed" certain, and the model answers ABSENT. It becomes the deciding
rule only when it decisively matches (then the finding can name it) or when a bypass rule
sits below it (then whether the bypass applies is UNKNOWABLE — the 2026-10 shape: an
exemption added below the operator fallback, silently never reached).

AN UNREADABLE PIECE IS NEVER AN EMPTY ONE. Six named reasons, and none of them is allowed
to arrive as "no bypass here": a config text that is missing, unparseable or without
`access_control` makes EVERY hostname UNKNOWABLE (and is also reported once, in
`problems`, because it makes the model as a whole unreadable); a rule carrying a predicate
this model does not read (`domain_regex`, `subject`, `query`, `resources`) or a domain that
is not a literal makes THAT hostname UNKNOWABLE. The check then reports "cannot judge
<host>: <reason>" rather than passing.

WHY THE PER-RULE REASONS ARE NOT IN `problems`. The real file's operator fallback IS a
`domain_regex` with a `subject` — by design, and not a defect — so publishing every
predicate the model stepped over would make the table's own shape a finding. A per-rule
reason reaches the caller through the host it changes the answer for: that is the only place
it matters, and `problems` keeps the reasons that really do disable a whole subject rather
than one answer.

WHY THE SIXTH REASON IS NOT IN `WHOLE_MODEL`. A file can put anything where a mapping or a
sequence was expected, and the model walks three levels of that to reach the OIDC clients
(`identity_providers` → `oidc` → `clients`). The shape it refuses is a `Problem`, because
"no OIDC clients" and "clients nobody can enumerate" are different facts and only the
second is a finding — but it says nothing about the GATE, so it does not make a placement
unknowable: the two subjects are one file, not one answer.

WHAT IT DOES NOT DECIDE: authorization. `networks:`, `subject:` and `query:` are Ext Auth's
semantics, not the gate's placement, so a `networks:` rule is exposed as written
(`scoped_rules`) and the walk steps over it: a LAN carve-out answers for a slice of clients,
while the gate's placement question is about the app. Nor does it render the bypass list —
no mechanism computes a domain list from other files (Flux `postBuild` substitutes a value),
so the list stays hand-typed and this model is what makes the comparison expressible.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from enum import Enum

import yaml


class Reason(Enum):
    """Why a piece of the policy table is not what the model reads. Never a sentence.

    The caller owns the label, the file name and the wording; this module owns only which
    of these six things happened, plus the token worth quoting. Three make the WHOLE model
    unreadable (`problems`, and every placement UNKNOWABLE); two make one HOSTNAME
    unknowable and arrive on the `Verdict` that met them; the last makes the OIDC CLIENT
    list unreadable and arrives in `problems` without touching a placement.
    """

    CONFIG_MISSING = "config_missing"  # the config text is empty
    UNPARSEABLE = "unparseable"  # PyYAML refuses the text
    NO_ACCESS_CONTROL = "no_access_control"  # no `access_control` mapping, or no `rules` list
    UNMODELLED_PREDICATE = "unmodelled_predicate"  # domain_regex / subject / query / resources
    DOMAIN_NOT_LITERAL = "domain_not_literal"  # a `domain` entry that is not one hostname
    OIDC_SHAPE_UNMODELLED = "oidc_shape_unmodelled"  # identity_providers/oidc/clients shape


# The reasons that make every placement unknowable rather than one answer, or none.
# `OIDC_SHAPE_UNMODELLED` is deliberately absent: it disables the CLIENT list, and a
# malformed OIDC block says nothing about where a hostname sits relative to the gate.
WHOLE_MODEL: tuple[Reason, ...] = (
    Reason.CONFIG_MISSING,
    Reason.UNPARSEABLE,
    Reason.NO_ACCESS_CONTROL,
)

# The rule keys that make a match CONDITIONAL on something this model does not read. Each
# is Ext Auth's semantics (who the client is, what it asked for), never the gate's
# placement, which is why they are refused rather than evaluated.
UNMODELLED: tuple[str, ...] = ("domain_regex", "subject", "query", "resources")

# The token an `access_control` rule that is not a mapping carries instead of a predicate:
# a shape the reader refuses, kept so the rule numbering below it stays the file's.
NOT_A_MAPPING = "<not a mapping>"


class Bypass(Enum):
    """Where `access_control` puts ONE hostname, as far as the text says."""

    BYPASS = "bypass"  # a `policy: bypass` rule names it and nothing shadows that rule
    ABSENT = "absent"  # a rule decides otherwise, or the default policy is not bypass
    UNKNOWABLE = "unknowable"  # the text does not let this model place it


@dataclass(frozen=True)
class Problem:
    """One thing that makes the whole model unreadable, and the token the caller may quote.

    `met` is what the reader met — the parser's complaint, or the shape that was not an
    `access_control` block. The caller decides how to quote it.
    """

    reason: Reason
    met: tuple[str, ...] = ()


@dataclass(frozen=True)
class Verdict:
    """The answer for one hostname: the placement, the rule that decided it, why not.

    `rule` is the rule that DECIDED (1-based, as the file orders them) and `shadowed` is
    the bypass rule below it that names this hostname but can never run — the fact the old
    check could not see. Both are None when nothing in the rules decided (the default
    policy did), and `reason` + `met` are set only on UNKNOWABLE.
    """

    placement: Bypass
    rule: int | None = None
    shadowed: int | None = None
    reason: Reason | None = None
    # The tokens as the FILE wrote them, which is why this is not `tuple[str, ...]`: a
    # `domain` entry that is a number or a list is quoted as that, never as the string it
    # would stringify to (the stringifying is the bug this token exists to report).
    met: tuple[object, ...] = ()


@dataclass(frozen=True)
class ScopedRule:
    """A `networks:` rule AS WRITTEN: the slice of clients it answers for, and the names.

    `networks` is what the file scopes to, `domains` the hostnames it names — nothing here
    is resolved, judged or rendered (an entry that is not a string is kept AS WRITTEN, so a
    caller asking whether a rule names a hostname asks `isinstance` first): the caller
    decides what the carve-out means (and check 4c already requires the CIDR to be one the
    cluster has and the names to be served).
    """

    rule: int
    policy: str
    domains: tuple[object, ...]
    networks: tuple[str, ...]


@dataclass(frozen=True)
class OidcClient:
    """One OIDC client: the two fields the digest walk reads, and the claims it asks for.

    `client_secret` is the digest AS WRITTEN (`$pbkdf2-sha512$…`); whether it decodes under
    go-crypt's alphabet is a judgement about the value, which belongs to the check that
    reports it. `claims` is the `id_token` list of the `claims_policy` the client names, and
    empty when it names none (Authelia then emits its required claims only).
    """

    client_id: str
    client_secret: str
    claims: tuple[str, ...] = ()
    claims_policy: str = ""


@dataclass(frozen=True)
class _Rule:
    """One `access_control` rule, in the shape the walk needs. Not part of the interface."""

    number: int
    domains: tuple[object, ...]  # the `domain` entries AS WRITTEN (§ `_domains`)
    predicates: tuple[str, ...]  # UNMODELLED keys present on this rule
    bypass: bool  # `policy: bypass`
    policy: str
    networks: tuple[str, ...]


class _Match(Enum):
    """Whether one rule decides, might decide, or cannot apply — the walk's three answers."""

    MATCH = "match"  # a literal domain names this host and no predicate qualifies it
    MAYBE = "maybe"  # it might: a predicate, a regex or a wildcard is in the way
    NO_MATCH = "no_match"  # it cannot: it names other hostnames, or answers for a slice


@dataclass(frozen=True)
class AutheliaModel:
    """The policy table as data: what could not be read, and the four questions it answers."""

    problems: tuple[Problem, ...]  # what could not be read, in text order: the
    # WHOLE_MODEL reasons make every placement UNKNOWABLE, the rest name one subject
    bypass_domains: frozenset[str] | None  # literal names the bypass rules write; None: a
    # non-literal domain is among them, so the set of bypassed names is unknowable
    scoped_rules: tuple[ScopedRule, ...]  # the `networks:` rules as written
    oidc_clients: tuple[OidcClient, ...]  # id, digest, claims — in file order
    _rules: tuple[_Rule, ...] = field(default=(), repr=False, compare=False)
    _default_policy: str = field(default="", repr=False, compare=False)

    def bypass(self, host: str) -> Verdict:
        """Whether `access_control` exempts `host` from the gate — ORDER-AWARE.

        The walk is the module docstring's lattice: a rule that answers for a slice of
        clients is stepped over, a literal match with no predicate decides, anything this
        model cannot evaluate MAY match (so it can shadow a bypass rule below it), and the
        default policy answers what nothing else did.
        """
        unreadable = tuple(p for p in self.problems if p.reason in WHOLE_MODEL)
        if unreadable:
            return Verdict(Bypass.UNKNOWABLE, reason=unreadable[0].reason, met=unreadable[0].met)
        unclear: _Rule | None = None  # a rule above that might match this hostname
        for rule in self._rules:
            match = _match(rule, host)
            if match is _Match.NO_MATCH:
                continue
            if rule.bypass and match is _Match.MATCH and unclear is None:
                return Verdict(Bypass.BYPASS, rule=rule.number)
            if rule.bypass:
                # Either this rule itself cannot be resolved, or a rule above it might
                # match first: both mean "whether this bypass applies is unknowable".
                stuck = rule if match is not _Match.MATCH else unclear
                assert stuck is not None
                return Verdict(
                    Bypass.UNKNOWABLE,
                    rule=rule.number,
                    shadowed=unclear.number if unclear is not None else None,
                    reason=_reason_of(stuck),
                    met=_met_of(stuck),
                )
            if match is _Match.MATCH:
                # A definite, non-bypass match: this hostname is inside the gate, and a
                # bypass rule below this one names it but can never run.
                return Verdict(
                    Bypass.ABSENT,
                    rule=rule.number,
                    shadowed=_shadowed_below(self._rules, rule.number, host),
                )
            if unclear is None:
                unclear = rule
        return Verdict(Bypass.BYPASS if self._default_policy == "bypass" else Bypass.ABSENT)


def _literal(domain: object) -> bool:
    """True when the entry is one hostname: a STRING, with no wildcard to expand.

    A string is required, not just "no `*`": everything else a YAML file can put under
    `domain` — a number, a list, a mapping — would otherwise be stringified into a
    hostname (`5` into `"5"`) and `DOMAIN_NOT_LITERAL`, the reason that exists so a
    rule's names cannot silently be guessed, would never fire.
    """
    return isinstance(domain, str) and "*" not in domain


def _match(rule: _Rule, host: str) -> _Match:
    """Whether `rule` decides for `host`, might, or cannot.

    A `networks:` rule answers for a slice of clients, so it cannot decide the app's
    placement: the walk steps over it (`scoped_rules` is where it is exposed). Everything
    else is one of two questions — does a literal domain name this host, and does the rule
    carry a predicate this model does not read (or a domain it cannot resolve) — and the
    answers compose into the three-way match.
    """
    if rule.networks:
        return _Match.NO_MATCH
    wanted = host.lower()
    named = any(_literal(d) and d.lower() == wanted for d in rule.domains)
    unresolvable = "domain_regex" in rule.predicates or any(not _literal(d) for d in rule.domains)
    if named and not rule.predicates and not unresolvable:
        return _Match.MATCH
    if named or unresolvable:
        return _Match.MAYBE
    return _Match.NO_MATCH


def _reason_of(rule: _Rule) -> Reason:
    """Which of the two per-hostname reasons this rule met. A non-literal domain wins.

    A domain that is not one hostname is the more concrete fact (and the more dangerous
    one — a `*.` bypass rule exempts names nobody listed), so it is named first.
    """
    if "domain_regex" in rule.predicates:
        return Reason.UNMODELLED_PREDICATE
    if any(not _literal(d) for d in rule.domains):
        return Reason.DOMAIN_NOT_LITERAL
    return Reason.UNMODELLED_PREDICATE


def _met_of(rule: _Rule) -> tuple[object, ...]:
    """The tokens worth quoting for `_reason_of`: the predicate keys, or the domains."""
    if _reason_of(rule) is Reason.DOMAIN_NOT_LITERAL:
        return tuple(d for d in rule.domains if not _literal(d))
    return rule.predicates


def _shadowed_below(rules: tuple[_Rule, ...], after: int, host: str) -> int | None:
    """The first bypass rule BELOW `after` that names `host`, or None.

    Reported beside a rule that matched first: the bypass rule exists in the file, a reader
    will find it, and the reason it does nothing is the rule above it (`access_control` is
    first-match-wins).
    """
    for rule in rules:
        if rule.number > after and rule.bypass and _match(rule, host) is _Match.MATCH:
            return rule.number
    return None


def _empty(problems: list[Problem]) -> AutheliaModel:
    """A model that knows nothing — what a text with no readable config answers."""
    return AutheliaModel(
        problems=tuple(problems),
        bypass_domains=None,
        scoped_rules=(),
        oidc_clients=(),
        _rules=(),
        _default_policy="",
    )


def _domains(rule: dict) -> tuple[object, ...]:
    """The rule's `domain` AS WRITTEN: one entry, a list of them, or nothing.

    Every entry is kept, whatever it is. `_literal` is what decides whether an entry can
    name a hostname, and dropping a shape here would read an unreadable rule as a rule
    that names nothing. `None` is the one value dropped — an absent key and an empty list
    entry both mean the entry names nothing, which is not a claim about a hostname.
    """
    raw = rule.get("domain")
    if raw is None:
        return ()
    if isinstance(raw, list):
        return tuple(entry for entry in raw if entry is not None)
    return (raw,)


def _networks(rule: dict) -> tuple[str, ...]:
    raw = rule.get("networks")
    if isinstance(raw, str):
        return (raw,)
    if isinstance(raw, list):
        return tuple(str(n) for n in raw)
    return ()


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


def _clients(doc: dict) -> tuple[tuple[OidcClient, ...], Problem | None]:
    """Every OIDC client as written, and the one shape that stopped that being readable.

    TWO ANSWERS, because "no clients" and "clients nobody can enumerate" are different
    facts and only the second is a finding. A provider block that is a mapping with no
    `clients` list is the first: a config without OIDC is a legitimate config (the digest
    subject simply has nothing to weigh). A `identity_providers`, an `oidc` or a `clients`
    that is there but not the mapping or the list this model reads is the second — and it
    is a `Problem`, never an exception: the shape arrives from a YAML file, so it can be
    anything, and `(doc.get("identity_providers") or {}).get("oidc")` on `identity_providers:
    7` used to raise `AttributeError` out of `read()` and take the lint down.

    A client that is not a mapping is still a client, with an empty digest: the walk then
    says the secret is not a digest, which is exactly what the file wrote.
    """
    providers = doc.get("identity_providers")
    if providers is not None and not isinstance(providers, dict):
        return (), Problem(Reason.OIDC_SHAPE_UNMODELLED, met=("identity_providers",))
    oidc = (providers or {}).get("oidc")
    if oidc is not None and not isinstance(oidc, dict):
        return (), Problem(Reason.OIDC_SHAPE_UNMODELLED, met=("identity_providers", "oidc"))
    clients = (oidc or {}).get("clients")
    if clients is not None and not isinstance(clients, list):
        return (), Problem(
            Reason.OIDC_SHAPE_UNMODELLED, met=("identity_providers", "oidc", "clients")
        )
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
    """A YAML parser's complaint, flattened: the caller may want to quote it as `met`."""
    return " ".join(str(err).split())[:120]


def read(config_text: str) -> AutheliaModel:
    """The policy table `config_text` states, and every reason it could not be read.

    Total: any string, never raises, no filesystem. A text with no readable
    `access_control` still has its OIDC clients read — the two subjects are one file, and
    the digest walk must not go blind because the gate block went missing — and the
    reverse is true too: an OIDC block this model cannot read is a `Problem` of its own,
    never a reason to answer "unknowable" about a hostname's placement.
    """
    if not isinstance(config_text, str) or not config_text.strip():
        return _empty([Problem(Reason.CONFIG_MISSING)])
    try:
        doc = yaml.safe_load(config_text)
    except yaml.YAMLError as err:
        return _empty([Problem(Reason.UNPARSEABLE, met=(_one_line(err),))])
    if not isinstance(doc, dict):
        return _empty([Problem(Reason.NO_ACCESS_CONTROL, met=(type(doc).__name__,))])

    problems: list[Problem] = []
    access_control = doc.get("access_control")
    raw_rules = access_control.get("rules") if isinstance(access_control, dict) else None
    if not isinstance(raw_rules, list):
        problems.append(
            Problem(
                Reason.NO_ACCESS_CONTROL,
                met=("access_control" if access_control is None else "rules",),
            )
        )
        raw_rules = []

    rules: list[_Rule] = []
    named_bypass: set[str] = set()
    scoped: list[ScopedRule] = []
    bypass_is_wide = False
    for number, raw in enumerate(raw_rules, 1):
        if not isinstance(raw, dict):
            # A rule that is not a mapping is a shape this reader refuses: it names no
            # hostname (`_match` therefore steps over it) and it cannot carry a policy, so
            # it can exempt nothing and shadow nothing — it is kept, with the marker in
            # `predicates` for whoever asks why the rule was read as empty, rather than
            # dropped from the count that numbers the rules below it.
            rules.append(_Rule(number, (), (NOT_A_MAPPING,), False, "", ()))
            continue
        policy = str(raw.get("policy") or "")
        networks = _networks(raw)
        rule = _Rule(
            number=number,
            domains=_domains(raw),
            predicates=tuple(k for k in UNMODELLED if k in raw),
            bypass=policy == "bypass",
            policy=policy,
            networks=networks,
        )
        rules.append(rule)
        if networks:
            scoped.append(ScopedRule(number, policy, rule.domains, networks))
            continue
        if not rule.bypass:
            continue
        for domain in rule.domains:
            if _literal(domain):
                named_bypass.add(domain.lower())
            else:
                bypass_is_wide = True

    clients, client_problem = _clients(doc)
    if client_problem is not None:
        problems.append(client_problem)

    return AutheliaModel(
        problems=tuple(problems),
        bypass_domains=None if bypass_is_wide else frozenset(named_bypass),
        scoped_rules=tuple(scoped),
        oidc_clients=clients,
        _rules=tuple(rules),
        _default_policy=str((access_control or {}).get("default_policy") or "")
        if isinstance(access_control, dict)
        else "",
    )
