"""The Host Class: which row owns a hostname, and what that row's `edge:` asks of the gates.

WHY THIS MODULE EXISTS (#441). Every check that asks "which gate holds this name?" needs the
same three steps — find the row that owns the route, read its `edge:` field, and ask the
**Gate Class Table** what that class asks of the gate in question.

WHAT IT ANSWERS, and nothing else — the seam is the derivation, not the comparison. This
module says what the ROWS ask for. It holds no Authelia bypass verdict and no Terraform
placement: that is `autheliamodel`'s answer, and `gatemodel` compares them against each other.

THE INTERFACE, seven methods over indexes built once at construction:

    class_of(host)              the Host Class (owner, origin, row, Gate Class row), or None
                                when no route serves the name; a row that declares no `edge:`
                                keeps its `Classified` with `klass` None, because whose
                                finding that absence is depends on which registry the row came
                                from (`Registry.APP` vs `Registry.PIVOT`)
    owner_of(host)              the row that owns the route, or None
    hosts()                     every hostname a route serves, both Flux roots
    hosts_of(owner)             one row's hostnames
    public_hosts()              every routed hostname whose owning row declares `public: true`
    row_of(owner, *, origin=…)  one registered row (optionally scoped to APP or PIVOT), or None
    unclassed_routes(origin)    sorted `(owner, hosts)` for route-bearing rows in `origin`
                                declaring no `edge:`

PURE DATA IN — NO SNAPSHOT. `HostClasses(app_rows, pivot, route_hosts)` is the one constructor;
`checks._common.hostclasses_of(snap)` is the `Snapshot` adapter. Keeping this module free of
`lintrepo` and `checks` lets pure models (`gatemodel`) and contract tests import it directly.

THE PRECEDENCE IS `all_rows`'S: the App Registry row wins a name both ResourceSets register
(`{**pivot, **app}`), because that is the row the Gate Class is read from and because a
collision is a bug in its own right — both templates render one `metadata.name`, so Flux
would see one object with two owners whatever this map says.
"""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

import gateclass


class Registry(Enum):
    """Which ResourceSet owns a registered row (`App Registry` vs `Infra Pivot`)."""

    APP = "app"
    PIVOT = "pivot"


@dataclass(frozen=True)
class Classified:
    """Which row owns a hostname, which registry it lives in, and its Gate Class.

    THREE-VALUED on purpose, because the three absences are different findings: `row is None`
    (and `origin is None`) means no ResourceSet registers the owner (check 1's finding),
    `klass is None` with a row means the row declares no class or a value no `Gate Class Table`
    row matches (`route_class` or check 1b's typo), and no `Classified` at all means no route
    serves the name (nothing to classify).

    `row` is the registry row as written, not a projection of it — a caller that needs another
    field of the same row reads it here rather than looking the row up a second time.
    """

    host: str
    owner: str
    origin: Registry | None
    row: Mapping[str, object] | None
    klass: gateclass.GateClass | None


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
        # Hostname -> owner. A name two routes serve is owned by the later one, matching
        # `checks._common.route_hosts`; no such name exists today.
        self._owner_of: dict[str, str] = {
            host: owner for owner, hosts in self._routes.items() for host in hosts
        }

    ## ---------------------------------------------------------------- the hostnames

    def hosts(self) -> frozenset[str]:
        """Every hostname a route serves, from either Flux root."""
        return frozenset(self._owner_of)

    def hosts_of(self, owner: str) -> frozenset[str]:
        """The hostnames one row's route(s) serve — empty for a row with no route."""
        return self._routes.get(owner, frozenset())

    def public_hosts(self) -> frozenset[str]:
        """Every routed hostname whose registered owning row declares `public: true`."""
        return frozenset(
            host
            for owner, row in self._registered.items()
            if row.get("public") is True
            for host in self._routes.get(owner, ())
        )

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
        """`host`'s Host Class — None only when no route serves the name."""
        owner = self._owner_of.get(host)
        if owner is None:
            return None
        row = self._registered.get(owner)
        origin = self._origin.get(owner)
        klass = gateclass.row(row.get("edge")) if row is not None else None
        return Classified(host, owner, origin, row, klass)
