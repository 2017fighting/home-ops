"""The Gate Model: Gate Class, Casdoor's Site table, and Envoy edge judgements.

PURE INPUTS IN, DIAGNOSTICS OUT — deepens the Gate Class, Casdoor's `sites[]`/`permissions[]`
(`GateModel`), `SecurityPolicy`, retired route-filter, and `ClientTrafficPolicy` / Ext Auth
source rules behind one module over plain data (`HostClasses`, parsed YAML documents, the
`init_data.json` text), leaving `scripts/checks/gate.py` as thin `Snapshot` adapters.

`diagnose(...)` parses `apps/casdoor/init-data-configmap.yaml`'s embedded `init-data.json` into
`GateModel` ONCE across every consumer (`gate_bypass`, `ext_auth_source`) and keeps the
cross-seam details (which Application a Site names and who its Permission admits, the one
`publicPaths` shape that answers for a whole hostname, `NOT_A_MAPPING` skipping,
`NetworkScope`-free network checking, `KNOWN_NETWORKS`, and Envoy policy chain guards) behind
one interface.

WHERE THE POLICY TABLE WENT (ADR-0078). It was Authelia's `access_control` — one ConfigMap,
first-match-wins — and it is `init_data.json`'s `sites[]` now: one row per hostname, naming the
`casdoorApplication` that answers for it, plus `publicPaths` for the paths the gate never sees.
The ORDER dimension this model used to carry has no counterpart: a Site is a lookup, not a
walk, so placement is a property of the one entry (or of its absence, which answers 403).

Opens no files, holds no `Snapshot` or `Finding`, and imports nothing beyond the standard
library, `gateclass`, `hostclass`, and `yamlshape`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from enum import Enum

import gateclass
import hostclass
import yamlshape

DEFAULT_INIT_DATA_PATH = "apps/casdoor/init-data-configmap.yaml"
DEFAULT_SECURITY_POLICY_PATH = "infrastructure/edge/securitypolicy.yaml"
DEFAULT_CLIENT_TRAFFIC_POLICY_PATH = "infrastructure/edge/clienttrafficpolicy.yaml"

# The two Applications the gate itself answers with (ADR-0078). `gate` names its people in a
# Permission's `users`; `gate-bypass` grants `*`, which `IsUserHit` reads as everyone.
GATE_APPLICATION = "gate"
BYPASS_APPLICATION = "gate-bypass"

# The one `publicPaths` entry that answers for the WHOLE hostname. Measured 2026-12-13: the
# Permission alone does not bypass an anonymous visitor (`CheckLoginPermission` runs only after
# a cookie exists), so a bypass Site must list this; anything else is a path-scoped exemption
# — the Machine Hop's home.
WHOLE_HOST = "/"

NOT_A_MAPPING = "<not a mapping>"

# KNOWN_NETWORKS is the ONE place a network may be named, for the one question a CIDR still
# answers after ADR-0078: which peers the edge believes when it reads X-Forwarded-For. The
# Site table has no `networks:` (Casdoor's forward-auth evaluates no client IP predicate), so
# the allowlist is the ClientTrafficPolicy's business alone now.
# Measured, never derived: the terraform root once declared `pod_cidr` (10.42.0.0/16), which is
# NOT what the Nodes report (#165). A LAN-only app needs its client network added here first —
# that friction is the point.
KNOWN_NETWORKS: dict[str, str] = {
    "10.244.0.0/16": "the pod network — `kubectl get nodes -o jsonpath='{.spec.podCIDR}'` "
    "reports 10.244.{0,1,2}.0/24",
}


@dataclass(frozen=True)
class GatePaths:
    """Caller-supplied repository paths inserted into diagnostic messages."""

    init_data: str = DEFAULT_INIT_DATA_PATH
    security_policy: str = DEFAULT_SECURITY_POLICY_PATH
    client_traffic_policy: str = DEFAULT_CLIENT_TRAFFIC_POLICY_PATH


@dataclass(frozen=True)
class GateDiagnostic:
    """One Gate/Ext Auth diagnostic tagged with its check name and report label."""

    check: str
    label: str
    message: str


# --------------------------------------------------------------- Gate Model


@dataclass(frozen=True)
class Diagnostic:
    """One table/entry shape problem already formatted for callers.

    `subject` separates the file's four concerns: `"table"` (the whole `init-data.json`
    unreadable or carrying no `sites`, `blocks_compare=True`), `"site"`, `"application"` and
    `"permission"` (one entry of that collection with a shape this model cannot read).
    """

    subject: str
    message: str
    blocks_compare: bool = False


class Exposure(Enum):
    """What ONE Site's `publicPaths` says about the gate, as far as the text says.

    The two axes are separate on purpose: whether a request reaches the gate at all is
    `publicPaths` (Casdoor answers a listed path before it authenticates), and who may pass
    when it does is the `casdoorApplication`'s Permission. A Site can be `WHOLE` and still
    name `gate`; that is a name nobody ever asks about, which check 4b reports.
    """

    NONE = "none"  # every request reaches the gate
    PARTIAL = "partial"  # the listed paths answer 200 unauthenticated — a Machine Hop
    WHOLE = "whole"  # `/` is listed: the hostname never reaches the gate


@dataclass(frozen=True)
class Site:
    """One `sites[]` entry: the hostname, the Application that answers, the public paths."""

    owner: str
    name: str
    domain: str
    application: str
    public_paths: tuple[str, ...]

    @property
    def exposure(self) -> Exposure:
        """Whether the gate is asked for the whole hostname, some of it, or none of it."""
        if WHOLE_HOST in self.public_paths:
            return Exposure.WHOLE
        if self.public_paths:
            return Exposure.PARTIAL
        return Exposure.NONE


@dataclass(frozen=True)
class Application:
    """One `applications[]` entry, as far as this model reads it."""

    name: str
    client_id: str
    redirect_uris: tuple[str, ...]


@dataclass(frozen=True)
class Permission:
    """One `permissions[]` entry: who it admits, and what it admits them to."""

    name: str
    users: tuple[str, ...]
    resources: tuple[str, ...]
    effect: str
    state: str
    enabled: bool


@dataclass(frozen=True)
class GateModel:
    """The policy table as data: self-formatted diagnostics and query methods."""

    diagnostics: tuple[Diagnostic, ...]
    sites: tuple[Site, ...]
    applications: tuple[Application, ...]
    permissions: tuple[Permission, ...]
    _by_domain: Mapping[str, Site] = field(default_factory=dict, repr=False, compare=False)

    @property
    def ok(self) -> bool:
        return not self.diagnostics

    @property
    def table_readable(self) -> bool:
        return not any(d.blocks_compare for d in self.diagnostics)

    def diagnostics_for(self, subject: str) -> tuple[Diagnostic, ...]:
        return tuple(d for d in self.diagnostics if d.subject == subject)

    @property
    def site_domains(self) -> frozenset[str]:
        """Every hostname a Site names, lowercased."""
        return frozenset(self._by_domain)

    @property
    def application_names(self) -> frozenset[str]:
        return frozenset(a.name for a in self.applications)

    def site(self, host: str) -> Site | None:
        """The Site for `host`, or None.

        A duplicated `domain:` is check 4c's finding; this answers with the first entry in
        file order, which is the one a reader meets first and not necessarily the one
        Casdoor's loader keeps.
        """
        return self._by_domain.get(host.lower())

    def permissions_for(self, application: str) -> tuple[Permission, ...]:
        """Every Permission whose `resources` names `application`."""
        return tuple(p for p in self.permissions if application in p.resources)


def _empty(diagnostics: list[Diagnostic]) -> GateModel:
    """A model that knows nothing — what a text with no readable table answers."""
    return GateModel(diagnostics=tuple(diagnostics), sites=(), applications=(), permissions=())


def _one_line(err: Exception) -> str:
    return " ".join(str(err).split())[:120]


def _sites(raw: object, at: str, diagnostics: list[Diagnostic]) -> tuple[Site, ...]:
    """Every `sites[]` entry this model can read; one diagnostic per entry it cannot."""
    if raw is None:
        diagnostics.append(
            Diagnostic(
                "table",
                f"{at}: `init-data.json` carries no `sites` — a hostname with no Site answers 403 "
                f"(Casdoor has no 'ungated' answer), so no name's ext-auth placement is knowable "
                f"and the Gate Class table's first column cannot be compared with anything",
                blocks_compare=True,
            )
        )
        return ()
    if not isinstance(raw, list):
        diagnostics.append(
            Diagnostic(
                "table",
                f"{at}: `sites` is {type(raw).__name__}, not a list — refusing to compare a "
                f"half-read Site table with the rows: an unreadable table and a table with no "
                f"entry for a name are the same answer to a check that only asks membership, and "
                f"only one of them is true",
                blocks_compare=True,
            )
        )
        return ()
    out: list[Site] = []
    entries, errs = yamlshape.items(raw, "sites", dict)
    for err in errs:
        diagnostics.append(
            Diagnostic(
                "site",
                err.format(
                    at,
                    "the entry names no `domain` and no `casdoorApplication`, so it answers for "
                    "no hostname — it gates nothing and leaves no other name's placement moved",
                ),
            )
        )
    for index, entry in entries:
        domain = entry.get("domain")
        if not isinstance(domain, str) or not domain.strip():
            diagnostics.append(
                Diagnostic(
                    "site",
                    f"{at}: `sites[{index}].domain` is {domain!r}, not a hostname — Casdoor looks "
                    f"a Site up by domain, so an entry without one answers for nothing",
                )
            )
            continue
        application = entry.get("casdoorApplication")
        if not isinstance(application, str) or not application:
            diagnostics.append(
                Diagnostic(
                    "site",
                    f"{at}: `sites[{index}]` ({domain}) has casdoorApplication "
                    f"{application!r}, not an application name — a Site with no Application is a "
                    f"403 on every request, which is the name being unreachable rather than gated",
                )
            )
            application = ""
        paths = _public_paths(entry.get("publicPaths"), domain, at, index, diagnostics)
        out.append(
            Site(
                owner=str(entry.get("owner") or ""),
                name=str(entry.get("name") or ""),
                domain=domain,
                application=application,
                public_paths=paths,
            )
        )
    return tuple(out)


def _public_paths(
    raw: object,
    domain: str,
    at: str,
    index: int,
    diagnostics: list[Diagnostic],
) -> tuple[str, ...]:
    """One Site's `publicPaths` AS A VALUE — the one normalization of that field."""
    if raw is None:
        return ()
    if isinstance(raw, list) and all(isinstance(p, str) for p in raw):
        return tuple(raw)
    diagnostics.append(
        Diagnostic(
            "site",
            f"{at}: `sites[{index}]` ({domain}) has `publicPaths` {raw!r}, not a list of request "
            f"paths — read as the empty list, which is the conservative reading (no path answers "
            f"before the gate), but the paths it meant are open only by whatever the file "
            f"actually says",
        )
    )
    return ()


def _applications(raw: object, at: str, diagnostics: list[Diagnostic]) -> tuple[Application, ...]:
    """Every `applications[]` entry this model can read; one diagnostic each it cannot."""
    if raw is None:
        diagnostics.append(
            Diagnostic(
                "application",
                f"{at}: `init-data.json` carries no `applications` — every Site's "
                f"`casdoorApplication` then names nothing, and Casdoor refuses every login (a "
                f"Site cannot answer without the Application it names)",
            )
        )
        return ()
    if not isinstance(raw, list):
        diagnostics.append(
            Diagnostic(
                "application",
                f"{at}: `applications` is {type(raw).__name__}, not a list — whether a Site's "
                f"`casdoorApplication` exists cannot be weighed here",
            )
        )
        return ()
    out: list[Application] = []
    entries, errs = yamlshape.items(raw, "applications", dict)
    for err in errs:
        diagnostics.append(
            Diagnostic(
                "application",
                err.format(at, "the entry names no Application, so no Site can resolve to it"),
            )
        )
    for index, entry in entries:
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            diagnostics.append(
                Diagnostic(
                    "application",
                    f"{at}: `applications[{index}].name` is {name!r}, not an application name — "
                    f"a Site naming it resolves to nothing",
                )
            )
            continue
        redirects = entry.get("redirectUris")
        uris = tuple(r for r in redirects if isinstance(r, str)) if isinstance(redirects, list) else ()
        out.append(
            Application(
                name=name,
                client_id=str(entry.get("clientId") or ""),
                redirect_uris=uris,
            )
        )
    return tuple(out)


def _permissions(raw: object, at: str, diagnostics: list[Diagnostic]) -> tuple[Permission, ...]:
    """Every `permissions[]` entry this model can read; one diagnostic each it cannot."""
    if raw is None:
        diagnostics.append(
            Diagnostic(
                "permission",
                f"{at}: `init-data.json` carries no `permissions` — `CheckLoginPermission` is "
                f"deny-by-default, so no Site's Application admits anyone and every gated login "
                f"is refused",
            )
        )
        return ()
    if not isinstance(raw, list):
        diagnostics.append(
            Diagnostic(
                "permission",
                f"{at}: `permissions` is {type(raw).__name__}, not a list — who may pass each "
                f"Site's Application cannot be weighed here",
            )
        )
        return ()
    out: list[Permission] = []
    entries, errs = yamlshape.items(raw, "permissions", dict)
    for err in errs:
        diagnostics.append(
            Diagnostic(
                "permission",
                err.format(at, "the entry grants nothing, so it decides nothing"),
            )
        )
    for index, entry in entries:
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            diagnostics.append(
                Diagnostic(
                    "permission",
                    f"{at}: `permissions[{index}].name` is {name!r}, not a permission name — "
                    f"nothing can refer to it, so it grants nothing",
                )
            )
            continue
        out.append(
            Permission(
                name=name,
                users=_strings(entry.get("users")),
                resources=_strings(entry.get("resources")),
                effect=str(entry.get("effect") or ""),
                state=str(entry.get("state") or ""),
                enabled=entry.get("isEnabled") is True,
            )
        )
    return tuple(out)


def _strings(raw: object) -> tuple[str, ...]:
    """A string list AS WRITTEN: every string it holds, or nothing when it is not a list."""
    return tuple(entry for entry in raw if isinstance(entry, str)) if isinstance(raw, list) else ()


def read_init_data(text: object, *, init_data_file: str = DEFAULT_INIT_DATA_PATH) -> GateModel:
    """The policy table `text` states, and self-formatted diagnostics for anything unreadable."""
    at = init_data_file
    if not isinstance(text, str) or not text.strip():
        return _empty([
            Diagnostic(
                "table",
                f"{at}: `init-data.json` is empty or absent — the cluster's ONE policy table "
                f'(CONTEXT.md "Ext Auth") states nothing, so no name\'s ext-auth placement is '
                f"knowable, and the Gate Class table's first column cannot be compared with "
                f"anything",
                blocks_compare=True,
            )
        ])
    try:
        doc = json.loads(text)
    except ValueError as err:
        return _empty([
            Diagnostic(
                "table",
                f"{at}: `init-data.json` does not parse ({_one_line(err)!r}) — refusing to "
                f"compare a half-read policy table with the rows: an unreadable table and a table "
                f"with no Site for a name are the same answer to a check that only asks "
                f"membership, and only one of them is true",
                blocks_compare=True,
            )
        ])
    if not isinstance(doc, dict):
        return _empty([
            Diagnostic(
                "table",
                f"{at}: `init-data.json` carries no readable `sites` ({type(doc).__name__!r}) — "
                f"whether a name is gated is unknowable offline, and a request still reaches the "
                f"gate it no longer has a table for",
                blocks_compare=True,
            )
        ])

    diagnostics: list[Diagnostic] = []
    sites = _sites(doc.get("sites"), at, diagnostics)
    applications = _applications(doc.get("applications"), at, diagnostics)
    permissions = _permissions(doc.get("permissions"), at, diagnostics)
    by_domain: dict[str, Site] = {}
    for site in sites:
        by_domain.setdefault(site.domain.lower(), site)
    return GateModel(
        diagnostics=tuple(diagnostics),
        sites=sites,
        applications=applications,
        permissions=permissions,
        _by_domain=by_domain,
    )


def read_init_data_configmap(
    configmap_doc: object,
    *,
    init_data_file: str = DEFAULT_INIT_DATA_PATH,
) -> GateModel:
    """Parse an init-data ConfigMap's `data["init-data.json"]` into `GateModel`.

    A `data:` that is not a mapping is read as no text at all, which `read_init_data`
    answers as empty/absent: a shape a file can contain must never be a traceback.
    """
    data = configmap_doc.get("data") if isinstance(configmap_doc, Mapping) else None
    text = data.get("init-data.json", "") if isinstance(data, Mapping) else ""
    return read_init_data(text, init_data_file=init_data_file)


# ------------------------------------------------------------ Shared helpers


def known_networks_help() -> str:
    """The allowlist WITH its justifications — the why is what a reader needs."""
    return "; ".join(f"{cidr} ({why})" for cidr, why in KNOWN_NETWORKS.items())


def _require_known_network(out: list[str], cidr: str, where: str) -> None:
    """Reject a wildcard, then reject any network this cluster does not have."""
    if cidr in {"0.0.0.0/0", "::/0"}:
        out.append(
            f"{where} uses {cidr} — every peer may then forge X-Forwarded-For (the frp-era "
            f"PROTOCOL rule this repo deleted for exactly that reason)"
        )
        return
    if cidr not in KNOWN_NETWORKS:
        out.append(
            f"{where} uses {cidr}, which is not a network this cluster has — a CIDR that "
            f"matches nothing fails silently. Known: {known_networks_help()}"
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
            f"check 4b cannot weigh the Site table against it, and `public: true` "
            f"(legal on native/machine only) cannot be judged"
        )
    return tuple(out)


# --------------------------------------------------------- 4b. gate_bypass


def _declared_hops(row: Mapping[str, object] | None) -> tuple[str, ...]:
    """The `machinePaths` a row declares — the paths it says are its Machine Hop."""
    raw = row.get("machinePaths") if isinstance(row, Mapping) else None
    return tuple(str(p) for p in raw) if isinstance(raw, list) else ()


def _no_site(host: str, klass: str, init_data_file: str) -> str:
    """A registered name the Site table does not mention: 403, whatever the class asked."""
    return (
        f"{host} is {klass} but {init_data_file} declares no Site for it — a request to a "
        f"hostname with no Site answers 403 (Casdoor has no 'ungated' answer: "
        f"`HandleForwardAuth` looks the Site up and forbids when there is none), so the name is "
        f"unreachable rather than served with or without the gate"
    )


def _wrong_application(host: str, klass: str, site: Site, expected: str) -> str:
    """A Site whose Application admits someone other than the class says may pass."""
    if site.application == BYPASS_APPLICATION:
        consequence = (
            f"`{BYPASS_APPLICATION}`'s Permission grants `*`, so the name is ASKED and every "
            f"logged-in person passes it — the {klass} class says nobody should be asked"
        )
    else:
        consequence = (
            f"`{expected}` is the Application whose Permission names who may pass ({expected} "
            f"today: people/zhao), so this Site answers with another Application's grant"
        )
    return (
        f"{host} is {klass} but its Site names casdoorApplication {site.application!r}, not "
        f"{expected!r} — {consequence}"
    )


def _bypass_not_whole(host: str, klass: str, site: Site) -> str:
    """A bypass-classed name the Site still gates, because no public path covers it."""
    shown = repr(list(site.public_paths)) if site.public_paths else "absent"
    return (
        f"{host} is {klass} (never asked) but its Site's publicPaths is {shown} — "
        f"`HandleForwardAuth` answers 200 only for a path the Site lists, and every other path "
        f"meets the login redirect BEFORE the Permission is consulted, so the name the class "
        f'calls bypassed is gated everywhere it does not name. A whole-host bypass is '
        f'`publicPaths: ["/"]` (measured 2026-12-13: the Permission alone redirects an anonymous '
        f"visitor)"
    )


def _gate_open(host: str, klass: str, site: Site, hops: tuple[str, ...]) -> str:
    """A `gated` name whose Site hands part or all of it to the public."""
    if site.exposure is Exposure.WHOLE:
        detail = 'publicPaths ["/"] makes the WHOLE hostname public'
    else:
        detail = f"publicPaths {list(site.public_paths)} exempts those paths"
    tail = (
        f" — the row declares machinePaths {list(hops)}, which is a path set, not the whole name"
        if hops
        else " — and no `machinePaths` on the row declares a path the gate is meant to leave out"
    )
    return (
        f"{host} is {klass} but its Site's {detail} — Casdoor answers a listed public path "
        f"before it authenticates and returns 200 with no identity headers, so a name the "
        f"registry says sits behind Ext Auth is served to whoever can reach the edge{tail}"
    )


def _hop_absent(host: str, owner: str, hops: tuple[str, ...]) -> str:
    """A declared Machine Hop the Site does not grant: the extension meets the login redirect."""
    return (
        f"{owner} declares machinePaths {list(hops)}, but {host}'s Site lists no public path — "
        f"Casdoor asks the gate on every request, so the hop the row describes does not exist and "
        f"the client that cannot answer a browser gate gets a redirect it cannot follow"
    )


def _hop_mismatch(host: str, owner: str, hops: tuple[str, ...], site: Site) -> str:
    """A declared Machine Hop whose paths are not the ones the Site leaves out."""
    return (
        f"{owner} declares machinePaths {list(hops)}, but {host}'s Site is public at "
        f"{list(site.public_paths)} — the row and the Site must name the SAME paths, or a path "
        f"stays gated that the row calls exempt, or opens one the row does not declare"
    )


def _hop_undeclared(
    host: str,
    owner: str | None,
    row: Mapping[str, object] | None,
    site: Site,
    init_data_file: str,
) -> str:
    """A path-scoped exemption nothing in the rows asks for: an unreviewed hole in the gate."""
    paths = list(site.public_paths)
    if owner is None or row is None:
        return (
            f"{init_data_file} leaves {host} public at {paths}, but no row in either ResourceSet "
            f"owns that hostname — the paths are ungated and nothing declares them. A Machine Hop "
            f"is the row field `machinePaths` (CONTEXT.md), so either register the app or drop "
            f"the public path"
        )
    return (
        f"{init_data_file} leaves {host} public at {paths}, but its row ({owner}) declares no "
        f"`machinePaths` — a `gated` row that declares nothing says the WHOLE name sits behind "
        f"Ext Auth, so these paths are opened without the registry saying what protects them"
    )


def _stray(
    host: str,
    owner: str | None,
    row: Mapping[str, object] | None,
    init_data_file: str,
) -> str:
    """A Site that bypasses a name whose class is not `bypass`."""
    if owner is None:
        return (
            f"{init_data_file} bypasses {host} with a public path but no row in either "
            f"ResourceSet classifies it sso/native/machine — a `gated` app listed here is "
            f"ungated, and so is a name nothing registers"
        )
    if row is None:
        return (
            f"{init_data_file} bypasses {host} with a public path but {owner} has no row in "
            f"either ResourceSet — check 1 names the app with no registration, and this Site is "
            f"what leaves its name ungated in the meantime"
        )
    declared = row.get("edge")
    if declared is None:
        return (
            f"{init_data_file} bypasses {host} with a public path but its row ({owner}) declares "
            f"no `edge:` Gate Class — that absence is `route_class`'s finding, and the Site "
            f"cannot be compared with a class the row does not state, so this is what leaves the "
            f"name ungated"
        )
    return (
        f"{init_data_file} bypasses {host} with a public path but its row ({owner}) declares "
        f"edge: {declared!r}, which is not a Gate Class — check 1b names the typo, and the Site "
        f"leaves a name ungated that the registry does not place"
    )


def diagnose_gate_bypass(
    gate: hostclass.HostClasses,
    model: GateModel,
    *,
    init_data_file: str = DEFAULT_INIT_DATA_PATH,
) -> tuple[str, ...]:
    """Compare Casdoor's `sites[]` against the Gate Class ext-auth column."""
    if not model.table_readable:
        return tuple(d.message for d in model.diagnostics_for("table"))

    out: list[str] = [d.message for d in model.diagnostics_for("site")]
    candidates = set(gate.hosts()) | model.site_domains
    for host in sorted(candidates):
        answer = gate.class_of(host)
        owner = answer.owner if answer is not None else None
        row = answer.row if answer is not None else None
        klass = answer.klass if answer is not None else None
        hops = _declared_hops(row)
        site = model.site(host)
        if site is None:
            if klass is not None:
                out.append(_no_site(host, klass.name, init_data_file))
            continue
        if klass is None:
            # No class derived: `route_class` owns a route-bearing row that declares none, and
            # check 1b owns a typo. What 4b can still say is that the Site hands the name to
            # everyone — the one direction that makes an unplaced name reachable.
            if site.exposure is Exposure.NONE:
                continue
            if answer is not None and answer.origin is hostclass.Registry.PIVOT:
                continue  # Infra Pivot absence is `route_class`'s finding; avoid double-reporting.
            out.append(_stray(host, owner, row, init_data_file))
            continue
        if klass.ext_auth is gateclass.ExtAuth.BYPASS:
            if site.exposure is not Exposure.WHOLE:
                out.append(_bypass_not_whole(host, klass.name, site))
                continue
            if site.application != BYPASS_APPLICATION:
                out.append(_wrong_application(host, klass.name, site, BYPASS_APPLICATION))
            continue
        # `gated` — the class whose ext-auth column is `none`: every request is asked.
        if site.exposure is Exposure.WHOLE:
            out.append(_gate_open(host, klass.name, site, hops))
            continue
        if hops:
            if site.exposure is Exposure.NONE:
                out.append(_hop_absent(host, owner or host, hops))
            elif set(site.public_paths) != set(hops):
                out.append(_hop_mismatch(host, owner or host, hops, site))
            continue
        if site.exposure is Exposure.PARTIAL:
            out.append(_hop_undeclared(host, owner, row, site, init_data_file))
            continue
        if site.application != GATE_APPLICATION:
            out.append(_wrong_application(host, klass.name, site, GATE_APPLICATION))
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
            f"Gateway's default AND the switch that keeps an unreachable auth server from "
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
            f"so every request reaches the auth server as the connector's pod address with "
            f"nothing red anywhere"
        )
    for net in trusted_ips:
        _require_known_network(out, net, f"{ctp_file} clientIPDetection.xForwardedFor.trustedCIDRs")
    return out


def _permission_problems(model: GateModel, application: str, init_data_file: str) -> list[str]:
    """One gate Application's Permission: it must exist, grant, and admit who it says."""
    granting = tuple(
        p
        for p in model.permissions_for(application)
        if p.effect == "Allow" and p.enabled and p.state == "Approved"
    )
    out: list[str] = []
    if not model.permissions_for(application):
        out.append(
            f"{init_data_file}: Application {application!r} has no Permission naming it in "
            f"`resources` — `CheckLoginPermission` is deny-by-default, so no login passes any "
            f"Site that names it"
        )
        return out
    if not granting:
        out.append(
            f"{init_data_file}: Application {application!r} has Permissions but none is an "
            f"enabled, Approved `effect: Allow` — every one of them denies, so the Sites naming "
            f"it admit nobody"
        )
        return out
    if application == BYPASS_APPLICATION and not any("*" in p.users for p in granting):
        out.append(
            f"{init_data_file}: {BYPASS_APPLICATION!r}'s Allow Permission does not list `*` in "
            f"`users` — `IsUserHit` reads `*` as everyone, so without it the Site admits only the "
            f"people it names and the whole `bypass` Gate Class (sso/native/machine) is a claim "
            f"the policy table contradicts"
        )
    if application == GATE_APPLICATION and not any(p.users for p in granting):
        out.append(
            f"{init_data_file}: {GATE_APPLICATION!r}'s Allow Permission names no user — the gate "
            f"then admits nobody who signs in, which is the operator fallback disappearing "
            f"without a word"
        )
    return out


def diagnose_ext_auth_source(
    gate: hostclass.HostClasses,
    model: GateModel,
    ctp_doc: object | None,
    *,
    init_data_file: str = DEFAULT_INIT_DATA_PATH,
    ctp_path: str = DEFAULT_CLIENT_TRAFFIC_POLICY_PATH,
) -> tuple[str, ...]:
    """Assert the Site table's own soundness and `ClientTrafficPolicy` XFF trust.

    Four questions the Site table cannot answer about itself: does the name it guards exist
    (a Site for a hostname no route serves is dead today and live the day a route appears),
    can its Application be read, does that Application have a Permission that grants, and is
    the grant the one the Application's name promises.
    """
    out: list[str] = []
    for subject in ("site", "application", "permission"):
        out.extend(d.message for d in model.diagnostics_for(subject))

    servable = gate.hosts()
    seen: set[str] = set()
    for site in model.sites:
        domain = site.domain.lower()
        if domain in seen:
            out.append(
                f"{init_data_file} declares two Sites for {site.domain} — Casdoor looks a Site "
                f"up by domain, so which one answers is whichever its loader saw last, and the "
                f"two can disagree about the Application or the public paths"
            )
            continue
        seen.add(domain)
        if domain not in servable:
            out.append(
                f"{init_data_file} declares a Site for {site.domain}, which no HTTPRoute "
                f"serves — it guards nothing today, and it gates (or, for "
                f"`{BYPASS_APPLICATION}`, ungates) the name SILENTLY the day a route appears "
                f"under it"
            )

    if not model.diagnostics_for("application"):
        for name in sorted({s.application for s in model.sites if s.application}):
            if name not in model.application_names:
                out.append(
                    f"{init_data_file}: a Site names casdoorApplication {name!r}, which is not an "
                    f"Application in the same file — Casdoor answers 403 for a Site whose "
                    f"Application it cannot find"
                )
    if not model.diagnostics_for("permission"):
        for application in (GATE_APPLICATION, BYPASS_APPLICATION):
            if application in model.application_names:
                out.extend(_permission_problems(model, application, init_data_file))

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
    init_data_configmap_doc: object,
    route_rules: Sequence[tuple[str, Sequence[tuple[int, Mapping]]]],
    security_policy_doc: object | None,
    client_traffic_policy_doc: object | None,
    *,
    paths: GatePaths = GatePaths(),
) -> tuple[GateDiagnostic, ...]:
    """Run every Gate Class / Ext Auth assertion in report order, reading `GateModel` once."""
    model = read_init_data_configmap(init_data_configmap_doc, init_data_file=paths.init_data)
    out: list[GateDiagnostic] = []
    out.extend(
        GateDiagnostic("route_class", "route", msg)
        for msg in diagnose_route_class(gate, app_names)
    )
    out.extend(
        GateDiagnostic("gate_bypass", "edge", msg)
        for msg in diagnose_gate_bypass(gate, model, init_data_file=paths.init_data)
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
            init_data_file=paths.init_data,
            ctp_path=paths.client_traffic_policy,
        )
    )
    return tuple(out)
