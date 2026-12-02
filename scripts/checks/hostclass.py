"""The Host Class: which row owns a hostname, and what that row's `edge:` asks of the gates.

WHY THIS MODULE EXISTS (#441). Every check that asks "which gate holds this name?" needs the
same three steps — find the row that owns the route, read its `edge:` field, and ask the
**Gate Class Table** what that class asks of the gate in question. Until this cut each caller
built them itself: check 4b (`gate_bypass`) in `checks/gate.py:219` with `owner_of`, a
`registered` lookup and `gateclass.row`; check 18 in `cfmodel.py:1148` with a second
`owner_of`, its own `class_of`, and a third copy of the class→surface mapping one function
away (`requested_by`, `checks/gate.py:934`). Three spellings of one derivation is three
places to change when a fifth class arrives, and two of them are compared against each other
for a living.

WHAT IT ANSWERS, and nothing else — the seam is the derivation, not the comparison. This
module says what the ROWS ask for. It holds no Authelia bypass verdict and no Terraform
placement: those are `autheliamodel`'s and `cfmodel`'s answers, and check 4b and check 18 are
the adapters that compare one against the other. That separation is check 18's whole purpose
— it exists to distrust Terraform's derivation rather than restate it — so a shared `diff`
here would make one repo fault yield two findings and would couple the policy table's
first-match-wins ladder to `locals.tf`'s lattice. The row→class step is not the evidence
being weighed; it is what both sides are weighed against.

THE INTERFACE, seven methods over indexes built once at construction:

    class_of(host)              the Host Class (owner, origin, row, Gate Class row), or None
                                when no route serves the name; a row that declares no `edge:`
                                keeps its `Classified` with `klass` None, because whose
                                finding that absence is depends on which registry the row came
                                from (`Registry.APP` vs `Registry.PIVOT`)
    owner_of(host)              the row that owns the route, or None
    hosts()                     every hostname a route serves, both Flux roots
    hosts_of(owner)             one row's hostnames
    row_of(owner, *, origin=…)  one registered row (optionally scoped to APP or PIVOT), or None
    unclassed_routes(origin)    sorted `(owner, hosts)` for route-bearing rows in `origin`
                                declaring no `edge:`
    ask_of(host)                a `cfmodel.Ask`, which is the port check 18's comparison consumes

and one function beside the class, because it is a fact about the TABLE and not about a
repository: `surfaces(klass)` — what that class asks of the Cloudflare surfaces, reading BOTH
columns (`access_app` and `waf_skip`) so neither is a stored derived fact.

`ask_of` is `class_of` PROJECTED into `cfmodel`'s vocabulary, and the projection is the
reason both exist: the class name, its surfaces and the row's `enroll:` field are what the
Cloudflare comparison weighs, nothing else of the row is. Check 18 reads `ask_of` (its canary
and disagreement messages name the owning row whatever the class is, so an unclassified row
must still answer); check 4b reads `class_of`, which keeps the row so it can say which
absence it met.

DATA IN, NOT A SNAPSHOT — with one adapter. `HostClasses(app_rows, pivot, route_hosts)` is
the real constructor: the same plain projections `cfmodel` and the two models already take,
so a case asserts it with two literals and a dict. `of(snap)` is the Snapshot adapter, one
line over the projections `checks/_common.py` owns — the pattern `Snapshot.from_index`
already sets, where both adapters go through one constructor and nothing in the result
records which one built it.

THE PRECEDENCE IS `all_rows`'S: the App Registry row wins a name both ResourceSets register
(`{**pivot, **app}`), because that is the row the Gate Class is read from and because a
collision is a bug in its own right — both templates render one `metadata.name`, so Flux
would see one object with two owners whatever this map says. `test_no_name_is_registered_by_both_resourcesets`
pins that no such name exists today.

Not a seam for the ROW RULES: "a route-bearing app declares no `edge:`" (`route_class`) and
"an enrolled row serves no hostname" (check 1b's `conjunction_problems`) are findings about a
ROW, labelled `[route]` and `[edge]`, and they stay where their labels live. They read
`hosts_of()` here, so the projection is shared even though the judgement is not.
"""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

import cfmodel
import gateclass

from lintrepo import Snapshot

from ._common import pivot_rows
from ._common import route_hosts
from ._common import rows


class Registry(Enum):
    """Which ResourceSet owns a registered row (`App Registry` vs `Infra Pivot`)."""

    APP = "app"
    PIVOT = "pivot"


@dataclass(frozen=True)
class Classified:
    """Which row owns a hostname, which registry it lives in, and its Gate Class.

    THREE-VALUED on purpose, because the three absences are different findings and a caller
    lost the difference twice before this existed: `row is None` (and `origin is None`) means
    no ResourceSet registers the owner (check 1's finding), `klass is None` with a row means
    the row declares no class or a value no `Gate Class Table` row matches (check 4b's
    `route_class`, check 18's unclassed pivot check, or check 1b's typo), and no `Classified`
    at all means no route serves the name (nothing to classify). A caller that only needs the
    verdict reads `klass`; one that has to name the absence reads `origin` and `row`.

    `row` is the registry row as written, not a projection of it — the caller that needs
    another field of the same row reads it here rather than looking the row up a second time,
    which is the second lookup this module exists to remove.
    """

    host: str
    owner: str
    origin: Registry | None
    row: Mapping[str, object] | None
    klass: gateclass.GateClass | None



def surfaces(klass: gateclass.GateClass) -> frozenset[cfmodel.Surface]:
    """The Cloudflare surfaces one class asks for — BOTH columns, not one and its complement.

    `access_app` and `waf_skip` are two independent cells of the table (ADR-0020 §9): the
    partition is the shape of the current four rows, not a rule, so a class that wanted both
    would be one row with two `True`s and this function would say so. Reading only `waf_skip`
    and calling `ACCESS_APPLICATION` its complement — what `requested_by` did — stores the
    partition as an inference, which is how a future fifth class would acquire a surface nobody
    gave it.

    Module-level rather than a method because it is a fact about the TABLE and not about a
    repository: a caller with a `GateClass` in hand asks it directly, and `Classified.klass` is
    one way to have one.
    """
    asked = set()
    if klass.access_app:
        asked.add(cfmodel.Surface.ACCESS_APPLICATION)
    if klass.waf_skip:
        asked.add(cfmodel.Surface.WAF_SKIP)
    return frozenset(asked)


class HostClasses:
    """Every routed hostname, the row that owns it, and what that row's `edge:` asks for."""

    def __init__(
        self,
        app_rows: Mapping[str, Mapping[str, object]],
        pivot: Mapping[str, Mapping[str, object]],
        route_hosts: Mapping[str, Collection[str]],
    ) -> None:
        """Index the three projections once: names, owners, and the hostnames per owner."""
        # The precedence, stated once: the App Registry row wins (see the module docstring).
        self._registered: dict[str, Mapping[str, object]] = {**pivot, **app_rows}
        self._origin: dict[str, Registry] = {
            **{name: Registry.PIVOT for name in pivot},
            **{name: Registry.APP for name in app_rows},
        }
        self._routes: dict[str, frozenset[str]] = {
            owner: frozenset(hosts) for owner, hosts in route_hosts.items()
        }
        # Hostname -> owner. A name two routes serve is owned by the later one, which is what
        # the caller-side comprehension this replaces did; no such name exists today.
        self._owner_of: dict[str, str] = {
            host: owner for owner, hosts in self._routes.items() for host in hosts
        }

    @classmethod
    def of(cls, snap: Snapshot) -> HostClasses:
        """The Snapshot adapter — the only caller of the projections this module reads."""
        return cls(
            rows(snap),
            {r["name"]: r for r in pivot_rows(snap)},
            route_hosts(snap),
        )

    ## ---------------------------------------------------------------- the hostnames

    def hosts(self) -> frozenset[str]:
        """Every hostname a route serves, from either Flux root."""
        return frozenset(self._owner_of)

    def hosts_of(self, owner: str) -> frozenset[str]:
        """The hostnames one row's route(s) serve — empty for a row with no route."""
        return self._routes.get(owner, frozenset())

    def owner_of(self, host: str) -> str | None:
        """The row that owns `host`'s route, or None when no route serves it."""
        return self._owner_of.get(host)

    def row_of(self, owner: str, *, origin: Registry | None = None) -> Mapping[str, object] | None:
        """The registered row for `owner` (optionally constrained to one ResourceSet), or None."""
        if origin is not None and self._origin.get(owner) is not origin:
            return None
        return self._registered.get(owner)

    def unclassed_routes(self, origin: Registry) -> list[tuple[str, frozenset[str]]]:
        """Sorted `(owner, hosts)` for route-bearing rows in `origin` that declare no `edge:`."""
        out: list[tuple[str, frozenset[str]]] = []
        for owner in sorted(self._origin):
            if self._origin[owner] is not origin:
                continue
            hosts = self._routes.get(owner)
            if not hosts:
                continue
            if self._registered[owner].get("edge") is not None:
                continue
            out.append((owner, hosts))
        return out

    def class_of(self, host: str) -> Classified | None:
        """`host`'s Host Class — None only when no route serves the name.

        A row that declares no `edge:`, or one whose value no class matches, answers a
        `Classified` with `klass` None rather than no answer: the absence is a finding about
        the ROW, and whose finding it is depends on which registry the row came from — a
        route-bearing Infra Pivot row is check 18's (Terraform reads both registries into one
        `gate_class` map with an empty default, so the name silently loses the WAF skip and
        gains an Access application), an App Registry row is check 4b's (`route_class`), and a
        typo'd value is check 1b's. One cause, one finding — so this declines to classify and
        hands the caller the origin and row it needs to say which.
        """
        owner = self._owner_of.get(host)
        if owner is None:
            return None
        row = self._registered.get(owner)
        origin = self._origin.get(owner)
        klass = gateclass.row(row.get("edge")) if row is not None else None
        return Classified(host, owner, origin, row, klass)

    ## ---------------------------------------------------------------- the class's ask

    def ask_of(self, host: str) -> cfmodel.Ask | None:
        """What `host`'s owning row asks of the Cloudflare surfaces — None when no row owns it.

        The `Ask` is `cfmodel`'s vocabulary, because `cfmodel` states the port it needs
        (#441 Q13): this module satisfies that port structurally and neither module imports
        the other's types. `enroll` is the ROW FIELD as the comparison needs it — true only on
        an App Registry row that says `enroll: true`, because Terraform derives
        `local.enrolled_hosts` from `local.app_rows` alone (ADR-0047 D1).
        """
        answer = self.class_of(host)
        if answer is None:
            return None
        return cfmodel.Ask(
            owner=answer.owner,
            klass=answer.klass.name if answer.klass is not None else None,
            surfaces=surfaces(answer.klass) if answer.klass is not None else frozenset(),
            enroll=bool(answer.row) and answer.row.get("enroll") is True and answer.origin is Registry.APP,
        )
