#!/usr/bin/env python3
"""The Authelia Model: the cluster's one policy table, read as data.

TEXT IN, A MODEL OUT — and nothing else. `read(config_text)` takes the bytes of
`apps/authelia/configmap.yaml`'s `configuration.yml`, and answers what Authelia's
`access_control` says about a hostname, every parsed rule (`rules`), the `networks:` rules
as written, the OIDC clients and every reason a piece could not be read (#412). It opens
no file, names no path, holds no `Finding`, writes no sentence, and imports nothing but the
standard library and PyYAML. It is `cfmodel`'s contract one guest over: that model reads
Terraform's DERIVATION of the Gate Class, this one reads the hand-written POLICY that
answers for it.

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
    a rule whose `networks:` cannot be read                 -> scope UNREADABLE, so the hosts
                                                              it names are UNKNOWABLE (below)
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

AN UNREADABLE PIECE IS NEVER AN EMPTY ONE. Eight named reasons, and none of them is
allowed to arrive as "no bypass here": a config text that is missing, unparseable or
without `access_control` makes EVERY hostname UNKNOWABLE (and is also reported once, in
`problems`, because it makes the model as a whole unreadable); a rule carrying a predicate
this model does not read (`domain_regex`, `subject`, `query`, `resources`), a domain that
is not a literal, or a `networks:` scope that is not the string or list it reads makes
THAT hostname UNKNOWABLE. A rule can carry more than one of those at once, so the reason
travels as one `Cause` PER CAUSE: the check reports one "cannot judge <host>: <reason>"
per cause rather than passing, and never one sentence quoting two fields as if they were
one.

WHY THE PER-RULE REASONS ARE NOT IN `problems`. The real file's operator fallback IS a
`domain_regex` with a `subject` — by design, and not a defect — so publishing every
predicate the model stepped over would make the table's own shape a finding. A per-rule
reason reaches the caller through the host it changes the answer for: that is the only place
it matters, and `problems` keeps the reasons that really do disable a whole subject rather
than one answer.

WHY AN UNREADABLE `networks:` IS NOT "NO `networks:`" — THE DECISION (#414). The two are
one field apart and opposite in consequence: `networks: []` answers for every client
(no scope), while `networks: 7` answers for a slice of clients NOBODY CAN NAME. Reading
the second as the first turned a LAN carve-out into a global bypass exemption — the one
direction this table must never fail in, because it fails by exempting — so a scope the
model cannot read makes the hostnames the rule names UNKNOWABLE, the same class as a
predicate it does not read. Absent scope still means absent: only a value that is not a
string or a list is refused, and a rule whose scope is unreadable is not exposed in
`scoped_rules` (there is no slice to expose) while still naming its hosts in
`bypass_domains`, so a caller asking about those hosts gets "cannot judge" instead of
silence. It is also its OWN reason (`NETWORKS_UNREADABLE`) rather than a token riding on
`UNMODELLED_PREDICATE`: a scope and a predicate are two fields a rule can carry at once,
and a sentence about one may not quote the other (that garbling is #414's third finding).

WHY THE SCOPE IS A VALUE. `networks:` has THREE answers (none, a slice, a slice nobody
can read) and the reader used to return `tuple | None`, a pair the model then kept as two
fields of `_Rule` and branched on at four places. `NetworkScope` is one value carrying
the state, and it is public because check 4c asks the same question of the same rule:
when 4c read the key inline, a value of any other shape became the EMPTY list — the one
reading above that is forbidden — so the two checks disagreed about a rule they both read.

WHY A RULE THAT IS NOT A MAPPING IS IN `problems` AND NOT A PER-HOST REASON (#414).
`rules: [7]` used to be stepped over in silence: it names no `domain`, so no hostname's
answer changes, and the walk is right to move past it — but "nobody can read this entry"
is exactly the fact `problems` exists to publish, so it is a reason of its own. It is NOT
in `WHOLE_MODEL` and it never reaches a `Verdict`: it names no hostname to abstain about,
and it carries no `policy`, so it cannot exempt one (only `policy: bypass` can, and a
number has no keys at all).

WHY THE OIDC SHAPE AND A JUNK RULE ARE NOT IN `WHOLE_MODEL`. A file can put anything where
a mapping or a sequence was expected, and the model walks three levels of that to reach the
OIDC clients (`identity_providers` → `oidc` → `clients`). The shape it refuses is a
`Problem`, because "no OIDC clients" and "clients nobody can enumerate" are different
facts and only the second is a finding — but it says nothing about the GATE, so it does not
make a placement unknowable: the two subjects are one file, not one answer. The same holds
for a `rules:` entry that is not a mapping, one level down and for the same reason: a
garbage rule is a fact about the list, not about where any hostname sits relative to the
gate.

WHAT IT DOES NOT DECIDE: authorization. `networks:`, `subject:` and `query:` are Ext Auth's
semantics, not the gate's placement, so a READABLE `networks:` rule is exposed as written
(`scoped_rules`) and the walk steps over it: a LAN carve-out answers for a slice of clients,
while the gate's placement question is about the app. A `networks:` value that cannot be
read is the exception stated above — it is refused rather than exposed, because "some
clients" and "every client" are not the same policy. Nor does it render the bypass list —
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
    of these eight things happened, plus the token worth quoting. Three make the WHOLE
    model unreadable (`problems`, and every placement UNKNOWABLE); three make one HOSTNAME
    unknowable and arrive on the `Verdict` that met them, one `Cause` each; two name ONE
    SUBJECT the model could not read and arrive in `problems` without touching a placement
    — the OIDC client list, and a `rules:` entry that is not a mapping.
    """

    CONFIG_MISSING = "config_missing"  # the config text is empty
    UNPARSEABLE = "unparseable"  # PyYAML refuses the text
    NO_ACCESS_CONTROL = "no_access_control"  # no `access_control` mapping, or no `rules` list
    UNMODELLED_PREDICATE = "unmodelled_predicate"  # domain_regex / subject / query / resources
    DOMAIN_NOT_LITERAL = "domain_not_literal"  # a `domain` entry that is not one hostname
    NETWORKS_UNREADABLE = "networks_unreadable"  # a `networks:` value that is not the scope
    OIDC_SHAPE_UNMODELLED = "oidc_shape_unmodelled"  # identity_providers/oidc/clients shape
    RULE_SHAPE_UNMODELLED = "rule_shape_unmodelled"  # a `rules:` entry that is not a mapping


# The reasons that make every placement unknowable rather than one answer, or none.
# `OIDC_SHAPE_UNMODELLED` and `RULE_SHAPE_UNMODELLED` are deliberately absent: each disables
# ONE SUBJECT (the client list, the rule list) and says nothing about where a hostname sits
# relative to the gate.
WHOLE_MODEL: tuple[Reason, ...] = (
    Reason.CONFIG_MISSING,
    Reason.UNPARSEABLE,
    Reason.NO_ACCESS_CONTROL,
)

# The rule keys that make a match CONDITIONAL on something this model does not read. Each
# is Ext Auth's semantics (who the client is, what it asked for), never the gate's
# placement, which is why they are refused rather than evaluated.
UNMODELLED: tuple[str, ...] = ("domain_regex", "subject", "query", "resources")

# The tokens a rule carries instead of what the model reads: a shape the reader refuses,
# kept so the rule numbering below it stays the file's, and quoted back to the caller so a
# finding can say WHICH field it could not read.
NOT_A_MAPPING = "<not a mapping>"


class Bypass(Enum):
    """Where `access_control` puts ONE hostname, as far as the text says."""

    BYPASS = "bypass"  # a `policy: bypass` rule names it and nothing shadows that rule
    ABSENT = "absent"  # a rule decides otherwise, or the default policy is not bypass
    UNKNOWABLE = "unknowable"  # the text does not let this model place it


@dataclass(frozen=True)
class Problem:
    """One piece of the table the model could not read, and the token the caller may quote.

    `met` is what the reader met — the parser's complaint, the shape that was not an
    `access_control` block, the path into an OIDC block that is not the mapping or list this
    model reads, or the number of a `rules:` entry that is not a mapping. The caller decides
    how to quote it, and whether the reason disables a placement at all (`WHOLE_MODEL`) —
    most of them disable one subject instead.
    """

    reason: Reason
    met: tuple[str, ...] = ()


@dataclass(frozen=True)
class Cause:
    """ONE reason a rule cannot be placed, and the tokens worth quoting FOR IT.

    A list on the `Verdict`, not a single pair, because a rule can be wrong twice: a
    `domain_regex` and a `networks:` value nobody can read are two fields and two facts,
    and one sentence about both describes neither (#414). `met` is what the FILE wrote.
    """

    reason: Reason
    met: tuple[object, ...] = ()


@dataclass(frozen=True)
class Verdict:
    """The answer for one hostname: the placement, the rule that decided it, why not.

    `rule` is the rule that DECIDED (1-based, as the file orders them) and `shadowed` is
    the bypass rule below it that names this hostname but can never run — the fact the old
    check could not see. Both are None when nothing in the rules decided (the default
    policy did), and `causes` is filled only on UNKNOWABLE, one `Cause` per thing that made
    it so.
    """

    placement: Bypass
    rule: int | None = None
    shadowed: int | None = None
    causes: tuple[Cause, ...] = ()

    @property
    def reason(self) -> Reason | None:
        """The FIRST cause's reason — for a caller that wants one answer, and for tests."""
        return self.causes[0].reason if self.causes else None

    @property
    def met(self) -> tuple[object, ...]:
        """The first cause's tokens — see `causes` for the whole answer.

        The tokens as the FILE wrote them, which is why this is not `tuple[str, ...]`: a
        `domain` entry that is a number or a list is quoted as that, never as the string it
        would stringify to (the stringifying is the bug this token exists to report).
        """
        return self.causes[0].met if self.causes else ()


@dataclass(frozen=True)
class NetworkScope:
    """One rule's `networks:` as a VALUE: unspecified, listed, or unreadable.

    THREE answers, because the two the reader used to fold together are one field apart and
    opposite in consequence: `networks: []` (or no key) answers for every client — no scope
    — while `networks: 7` answers for a slice of clients NOBODY CAN NAME (module
    docstring). Neither is a `Reason`: a readable scope is not a problem at all.

    The invariants are structural, which is the point of the value: `LISTED` always carries
    at least one CIDR (an empty `networks:` is `UNSPECIFIED`), nothing but `LISTED` carries
    CIDRs, and `UNREADABLE` always carries the value the file wrote — there is no unreadable
    scope with nothing in it, and no parallel bool to forget to set. Construct one through
    the three class methods; `__post_init__` refuses the combinations they cannot produce.
    """

    class Kind(Enum):
        """The three answers — the one field every consumer switches on."""

        UNSPECIFIED = "unspecified"  # no `networks:` key, or an empty one: every client
        LISTED = "listed"  # the CIDRs the file wrote: a slice of clients
        UNREADABLE = "unreadable"  # not the string or list this model reads

    kind: Kind
    cidrs: tuple[str, ...] = ()  # LISTED only: what the rule answers for, as written
    raw: object = None  # UNREADABLE only: the value the file wrote, never None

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
class Rule:
    """One `access_control` rule, in the shape both `bypass()` and check 4c read."""

    number: int
    domains: tuple[object, ...]  # the `domain` entries AS WRITTEN (§ `_domains`)
    predicates: tuple[str, ...]  # UNMODELLED keys present on this rule (or NOT_A_MAPPING)
    bypass: bool  # `policy: bypass`
    policy: str
    # The `networks:` value as ONE answer (§ `NetworkScope`): readable scope, no scope, or
    # scope nobody can read — never a pair of fields a caller has to keep in step.
    scope: NetworkScope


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
    rules: tuple[Rule, ...] = ()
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
            return Verdict(Bypass.UNKNOWABLE, causes=(Cause(unreadable[0].reason, unreadable[0].met),))
        unclear: Rule | None = None  # a rule above that might match this hostname
        for rule in self.rules:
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
                causes = _causes(stuck)
                # A rule the walk cannot place always has a cause — that is what MAYBE
                # means. Checked rather than assumed because the caller reports one
                # finding PER cause, and an empty tuple would be the silence this module
                # exists to prevent.
                assert causes, f"rule #{stuck.number} cannot be placed and says why not"
                return Verdict(
                    Bypass.UNKNOWABLE,
                    rule=rule.number,
                    shadowed=unclear.number if unclear is not None else None,
                    causes=causes,
                )
            if match is _Match.MATCH:
                # A definite, non-bypass match: this hostname is inside the gate, and a
                # bypass rule below this one names it but can never run.
                return Verdict(
                    Bypass.ABSENT,
                    rule=rule.number,
                    shadowed=_shadowed_below(self.rules, rule.number, host),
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


def _match(rule: Rule, host: str) -> _Match:
    """Whether `rule` decides for `host`, might, or cannot — ONE switch on the scope.

    A readable `networks:` rule answers for a slice of clients, so it cannot decide the
    app's placement: the walk steps over it (`scoped_rules` is where it is exposed).
    Everything else is one of two questions — does a literal domain name this host, and
    does the rule carry a predicate this model does not read (or a domain it cannot
    resolve) — and the answers compose into the three-way match. An UNREADABLE scope is
    the third state: the rule still names this host, but the slice of clients it answers
    for is unknown, so it MAY match rather than deciding, and it can never MATCH —
    unreadable scope is not absent scope.
    """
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
    """EVERY reason this rule cannot be placed — one `Cause` per thing the file got wrong.

    Per CAUSE, not per rule: a rule can carry a `domain_regex` AND a `networks:` nobody can
    read, and those are two fields with two sentences (a check that joined them quoted a
    predicate as a scope — #414). The order is the order this module reads a rule in: the
    scope (who the rule answers for), then the predicates, then the names. A domain that is
    not one hostname is the more concrete fact, and the more dangerous one (a `*.` bypass
    rule exempts names nobody listed) — but it does not outrank a cause that decides whether
    the rule applies to this client at all.
    """
    causes: list[Cause] = []
    if rule.scope.kind is NetworkScope.Kind.UNREADABLE:
        causes.append(Cause(Reason.NETWORKS_UNREADABLE, (rule.scope.raw,)))
    if rule.predicates:
        causes.append(Cause(Reason.UNMODELLED_PREDICATE, rule.predicates))
    unnameable = tuple(d for d in rule.domains if not _literal(d))
    if unnameable:
        causes.append(Cause(Reason.DOMAIN_NOT_LITERAL, unnameable))
    return tuple(causes)


def _shadowed_below(rules: tuple[Rule, ...], after: int, host: str) -> int | None:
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
        rules=(),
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


def networks_scope(rule: dict) -> NetworkScope:
    """One rule's `networks:` AS A VALUE — the ONE normalization of that field.

    Public because TWO readers ask it of the same rule: the walk below, and check 4c, which
    weighs the CIDRs and the "scopes a policy but names no object" shape. They must agree
    about what one rule says; when 4c read the key inline (`rule.get("networks") if
    isinstance(..., list) else []`), a value in any other shape became the EMPTY list —
    which is the one reading the module docstring forbids.

    `networks: []` is NO scope (every client), not a listed scope with nothing in it: an
    empty slice and an absent one answer the same question the same way. Only a value that
    is neither a string nor a list is refused.
    """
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

    The idiom this reader used to share with `checks.py` is gone (#416): `(providers or
    {}).get("oidc")` only fell back on a FALSY value, so `identity_providers: 7` reached
    `.get` on an int. The guards below have ALREADY answered the shape, so each read is a
    plain `.get` on a value a guard proved is `None` or a mapping — absent reads as nothing,
    and another shape is the `Problem` returned above.
    """
    providers = doc.get("identity_providers")
    if providers is not None and not isinstance(providers, dict):
        return (), Problem(Reason.OIDC_SHAPE_UNMODELLED, met=("identity_providers",))
    oidc = providers.get("oidc") if providers else None
    if oidc is not None and not isinstance(oidc, dict):
        return (), Problem(Reason.OIDC_SHAPE_UNMODELLED, met=("identity_providers", "oidc"))
    clients = oidc.get("clients") if oidc else None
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

    rules: list[Rule] = []
    named_bypass: set[str] = set()
    scoped: list[ScopedRule] = []
    bypass_is_wide = False
    for number, raw in enumerate(raw_rules, 1):
        if not isinstance(raw, dict):
            # A rule that is not a mapping is a shape this reader refuses. It names no
            # hostname (`_match` therefore steps over it) and it cannot carry a policy, so
            # it can exempt nothing and shadow nothing — but it is NOT stepped over in
            # silence any more (#414): a reason of its own says so, one Problem per entry,
            # and the rule is kept (with the marker in `predicates`) so the numbering below
            # it stays the file's.
            problems.append(Problem(Reason.RULE_SHAPE_UNMODELLED, met=(f"#{number}",)))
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
            # A readable scope is exposed AS WRITTEN and the walk steps over the rule; an
            # UNREADABLE one is not exposed (there is no slice to expose) and falls through
            # to the names below, so a caller asking about them gets "cannot judge".
            scoped.append(ScopedRule(number, policy, rule.domains, scope.cidrs))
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
        rules=tuple(rules),
        _default_policy=(
            str(access_control.get("default_policy") or "") if isinstance(access_control, dict) else ""
        ),
    )
