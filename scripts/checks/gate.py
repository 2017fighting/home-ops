"""Gate Class checks: route_class, authelia_oidc, 4b (gate_bypass), retired filters, gate_policy, 4c, and 18."""

from __future__ import annotations

from lintrepo import Finding
from lintrepo import Snapshot

import autheliamodel
import cfmodel
import gateclass
import tfread
from ._common import (
    AUTHELIA,
    EDGE,
    _find,
    _unreadable_shape,
    all_rows,
    pivot_rows,
    route_files,
    route_hosts,
    rows,
)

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
    return autheliamodel.read(
        config_text, labels=autheliamodel.AutheliaLabels(config_file=AUTHELIA)
    )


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
    out.extend(_find("oidc", d.message) for d in model.diagnostics_for("oidc"))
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
    if not model.table_readable:
        # No readable policy table: nothing below can be placed, and one cause is one
        # finding — the rule check 18 follows for an unreadable `locals` block. The model's
        # other diagnostics are NOT this subject's: an OIDC block it cannot read is
        # `authelia_oidc`'s finding.
        return [_find("edge", d.message) for d in model.diagnostics_for("table")]

    # A `rules:` entry the model could not read is THIS check's finding, once per entry
    # (#414) — not a `cannot judge` per hostname.
    out.extend(_find("edge", d.message) for d in model.diagnostics_for("rule"))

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
        f"cannot judge {host}: {cause.message}{shadow} — the Gate Class table's "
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
    model = cfmodel.read(
        snap.read_text(snap.abs(TF_CLOUDFLARE_LOCALS)),
        zone,
        labels=cfmodel.CfLabels(
            locals_file=TF_CLOUDFLARE_LOCALS,
            variables_file=TF_CLOUDFLARE_VARIABLES,
        ),
    )
    out.extend(_find("edge", d.message) for d in model.diagnostics)
    if not model.comparable or zone is None:
        return out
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


