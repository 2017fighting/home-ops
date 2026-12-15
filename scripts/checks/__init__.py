"""The lint's checks: every numbered invariant, each a function of a Snapshot.

Organized by domain submodule (`registration`, `gate`, `roots`, `storage_vip`, `docs_order`)
behind one package interface. THE PACKAGE SURFACE IS FOUR THINGS AND NO MORE (2026-12-01,
architecture review candidate 4):

  the contract    `ORDER` and `evaluate(snap)` — what `scripts/lint.py` calls;
  the checks      the standalone functions `ORDER` records (each addressable as `checks.<name>`)
                  plus the six batch-evaluated `gate.GATE_CHECKS` (`fn=None`, run once via
                  `checks.gate.evaluate_all(snap)`) — `unrecorded_checks()` walks THIS module's
                  public surface and `ReportContractTest` asserts every record matches either
                  `checks.<name>` or `gate.GATE_CHECKS`;
  the vocabulary  `LABELS` — the one declaration of what a `Finding.check` may be, which
                  the static scan of every `_find` literal in the tree is checked against;
  the projections  `rows`, `pivot_rows`, `all_rows`, `deps_of`, `substrate_rows` — a
                  Snapshot's registered rows and their deps, the one reading a caller
                  outside the checks (a test, a future `check N` subcommand) may want.

Everything else a submodule owns — `VENDORED`, the
shape readers — is that submodule's business and is reached as `checks.registration.X`,
`checks.docs_order.X`. The names `evaluate` itself needs (`Check`, `pg_apps`, the two
lintrepo types) are imported under private aliases for the same reason: they are the
implementation, not the interface. Until this cut the package re-exported all 50 names,
and 20 of them had no reader: a 50-line interface over zero implementation, the deletion
test's textbook pass-through. The submodules are part of the surface too — `checks.registration.X` is the one
spelling for a submodule's own names — and the `X as X` form throughout is ruff's documented
spelling of "re-exported on purpose" (F401 would otherwise read the interface as dead imports).
"""

from __future__ import annotations

# The reader's two types, under private names: `evaluate`'s signature and `Check`'s
# field types name them, but a caller reaches them as `lintrepo.Finding` — they are not
# this package's to hand out. The same goes for `Check` and `pg_apps`: used by
# `evaluate`, not part of what a caller learns.
from lintrepo import Finding as _Finding
from lintrepo import Snapshot as _Snapshot

from . import casdoor as casdoor
from . import docs_order as docs_order
from . import domain as domain
from . import gate as gate
from . import loader as loader
from . import registration as registration
from . import roots as roots
from . import storage_vip as storage_vip
from ._common import LABELS as LABELS
from ._common import all_rows as all_rows
from ._common import deps_of as deps_of
from ._common import pivot_rows as pivot_rows
from ._common import rows as rows
from ._common import substrate_rows as substrate_rows
from ._common import Check as _Check
from .casdoor import casdoor_init as casdoor_init
from .docs_order import adr_numbers as adr_numbers
from .docs_order import docs as docs
from .docs_order import key_order as key_order
from .docs_order import sops_recipient as sops_recipient
from .docs_order import superpowers as superpowers
from .domain import cluster_domain as cluster_domain
from .gate import public_surface as public_surface
from .loader import yaml_door as yaml_door
from .registration import app_rules as app_rules
from .registration import pivot as pivot
from .registration import registration_graph as registration_graph
from .registration import registry as registry
from .registration import row_schema as row_schema
from .registration import substrate as substrate
from .roots import build_roots as build_roots
from .roots import namespaces as namespaces
from .roots import plain_roots as plain_roots
from .roots import routes as routes
from .storage_vip import db_sets as db_sets
from .storage_vip import egress as egress
from .storage_vip import pg_apps as _pg_apps
from .storage_vip import protocol_boundary as protocol_boundary
from .storage_vip import storage_classes as storage_classes
from .storage_vip import vip_ownership as vip_ownership

## ---------------------------------------------------------------------------
## The order. Declared last because Python needs the functions defined first;
## the tuple is still the ONE statement of report order.
## ---------------------------------------------------------------------------

# This tuple is the order the OLD module-scope code ran in, which is NOT the
# check numbering: 4b's Gate Class block preceded 5–9 in the file, so their
# findings come first (and 5–9's app-dir rules in turn precede 4b's
# registry-template patch assertions, both of which live in `app_rules`).
# Re-ordering to follow the numbers would silently reorder every failing report,
# and this change promises identical output.
#
# `row_schema` (check 1b, #331) is NEW, and sits beside the two registration checks
# because it judges the same two files: next to `registry`, before `pivot`. It reports
# nothing on this repository (#331's parity criterion), so a report that already had
# findings reads exactly as it did before it existed; a report that gains one gained it
# from a row.
#
# `registration_graph` (check 4d, #332) follows `pivot` because it walks the dep graph
# `pivot` has just checked resolves: unresolvable first, then shape.
#
# Check 18 (the Cloudflare half of the Gate Class, #333) is APPENDED, which is the
# only placement that keeps the promise above: every report that exists today prints in
# the order it printed in before #333. Check 19 (the commands the docs advertise, #365)
# follows it for the same reason, and because it is about the documents rather than about
# anything Flux applies. Check 20 (structural key order, #366) follows that, 21 (the SOPS
# recipient, ADR-0054) after it, and 23 (ADR numbering, 2026-12-10) last — all appended for
# the same reason: every report that existed before 23 prints in the order it printed in
# without it. Check 24 (the protocol boundary, ADR-0075) is appended after 23 on the same
# rule, and it sits away from 14 in the order for it: the two read the same files but a
# report's shape is not worth re-ordering for tidiness.
#
# The Gate Class is FIVE records (#411; ADR-0078 retired the sixth — `authelia_oidc`,
# whose subject was Authelia's pbkdf2 `client_secret` digest and Casdoor's plaintext
# comparison does not have one): `route_class`, `gate_bypass`, `gate_policy`,
# `retired_route_filters` and `ext_auth_source`, listed in the order the one function
# printed its findings — so the block still sits exactly where 4b sat and a red report
# changes in its labels alone.
#
# THE NUMBER COLUMN is a citation key, not a position: it is the string a document
# writes after the word "check" (`Check.number`). Three things it deliberately is not:
#
#   * Not renumbered. Check 15 retired with its subject (#228, ADR-0026) and its number
#     stays a hole: ADR-0028, `.mise/config.toml` and `infrastructure/k8tz` still cite it
#     as history, so reusing the number would turn that history into a false claim.
#   * Not invented. `substrate` carries a number no document cites (its own banner
#     says 2, but nothing outside this module mentions it), so it declares `None` — the
#     `None` case the vocabulary allows — rather than a number made up for the table.
#     The Gate Class's four unnumbered checks (#411) declare `None` for the stronger
#     reason: their subject had ONE citation (4b) and does not keep it, and minting four
#     new citation keys is the burden the split exists to remove.
#   * Not the section banner. `app_rules` IS 5–9 in one function, and the only number
#     a document cites of that family is 6 (the parentRefs rule, in
#     `clusters/home/app-registry.yaml` and the edge-parentref component), so that is
#     the number it declares — the one a reader can arrive from.
#
# `scripts/tests/test_lint.py` holds both ends: every number a document cites resolves
# to a record here, and no record claims 15.
ORDER = (
    _Check("registry", "1", registry),
    _Check("row_schema", "1b", row_schema),
    _Check("substrate", None, substrate),
    _Check("db_sets", "3", db_sets),
    _Check("pivot", "4", pivot),
    _Check("registration_graph", "4d", registration_graph),
    _Check("route_class", None),
    _Check("gate_bypass", "4b"),
    _Check("gate_policy", None),
    _Check("retired_route_filters", None),
    _Check("ext_auth_source", "4c"),
    _Check("app_rules", "6", app_rules),
    _Check("build_roots", "10", build_roots),
    _Check("plain_roots", "10b", plain_roots),
    _Check("namespaces", "11", namespaces),
    _Check("routes", "12", routes),
    _Check("vip_ownership", "13", vip_ownership),
    _Check("storage_classes", "14", storage_classes),
    _Check("superpowers", "16", superpowers),
    _Check("egress", "17", egress),
    _Check("public_surface", None, public_surface),
    _Check("docs", "19", docs),
    _Check("key_order", "20", key_order),
    _Check("sops_recipient", "21", sops_recipient),
    _Check("yaml_door", "22", yaml_door),
    _Check("adr_numbers", "23", adr_numbers),
    _Check("protocol_boundary", "24", protocol_boundary),
    # 25 (Casdoor's two init_data layers agree, ADR-0077) is appended on the same rule.
    _Check("casdoor_init", "25", casdoor_init),
    # 26 (the Cluster Domain is a substitution, ADR-0082) is appended on the same rule.
    _Check("cluster_domain", "26", cluster_domain),
)


def evaluate(snap: _Snapshot) -> tuple[list[_Finding], dict[str, int]]:
    """Run every check in `ORDER`, prepend touched shape findings, and compute report counts."""
    findings: list[_Finding] = []
    gate_results: dict[str, list[_Finding]] | None = None
    for check in ORDER:
        if check.fn is not None:
            findings.extend(check.fn(snap))
        else:
            if gate_results is None:
                gate_results = gate.evaluate_all(snap)
            findings.extend(gate_results[check.name])
    findings[:0] = snap.shape_report()
    counts = {
        "apps": len(snap.apps),
        "substrate": len(substrate_rows(snap, []) or ()),
        "databases": len(_pg_apps(snap)),
    }
    return findings, counts
