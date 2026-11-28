"""The lint's checks: every numbered invariant, each a function of a Snapshot.

Organized by domain submodule (`registration`, `gate`, `roots`, `storage_vip`, `docs_order`)
behind one package interface: `ORDER` (the canonical check list) and `evaluate(snap)`.
"""

from __future__ import annotations

from lintrepo import Finding
from lintrepo import Snapshot

from . import docs_order as docs_order
from . import gate as gate
from . import registration as registration
from . import roots as roots
from . import storage_vip as storage_vip
from ._common import LABELS as LABELS
from ._common import Check as Check
from ._common import _read_level as _read_level
from ._common import all_rows as all_rows
from ._common import deps_of as deps_of
from ._common import pivot_rows as pivot_rows
from ._common import rows as rows
from ._common import substrate_rows as substrate_rows
from .docs_order import SUPERPOWERS_FROZEN as SUPERPOWERS_FROZEN
from .docs_order import VENDORED as VENDORED
from .docs_order import docs as docs
from .docs_order import key_order as key_order
from .docs_order import superpowers as superpowers
from .gate import authelia_oidc as authelia_oidc
from .gate import cloudflare_sets as cloudflare_sets
from .gate import ext_auth_source as ext_auth_source
from .gate import gate_bypass as gate_bypass
from .gate import gate_policy as gate_policy
from .gate import requested_by as requested_by
from .gate import retired_route_filters as retired_route_filters
from .gate import route_class as route_class
from .registration import ROW_FIELDS as ROW_FIELDS
from .registration import ROW_VALIDATORS as ROW_VALIDATORS
from .registration import SCHEMAS as SCHEMAS
from .registration import RowField as RowField
from .registration import RowSchema as RowSchema
from .registration import app_rules as app_rules
from .registration import pivot as pivot
from .registration import registration_graph as registration_graph
from .registration import registry as registry
from .registration import row_schema as row_schema
from .registration import substrate as substrate
from .registration import value_problems as value_problems
from .roots import build_roots as build_roots
from .roots import namespaces as namespaces
from .roots import plain_roots as plain_roots
from .roots import routes as routes
from .storage_vip import db_sets as db_sets
from .storage_vip import egress as egress
from .storage_vip import pg_apps as pg_apps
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
# anything Flux applies. Check 20 (structural key order, #366) follows that.
#
# The Gate Class is FIVE records since #411 (`route_class`, `authelia_oidc`,
# `gate_bypass`, `gate_policy`, `retired_route_filters`), listed in the order the one
# function printed its findings — so the block still sits exactly where 4b sat and a red
# report changes in its labels alone.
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
    Check("registry", "1", registry),
    Check("row_schema", "1b", row_schema),
    Check("substrate", None, substrate),
    Check("db_sets", "3", db_sets),
    Check("pivot", "4", pivot),
    Check("registration_graph", "4d", registration_graph),
    Check("route_class", None, route_class),
    Check("authelia_oidc", None, authelia_oidc),
    Check("gate_bypass", "4b", gate_bypass),
    Check("gate_policy", None, gate_policy),
    Check("retired_route_filters", None, retired_route_filters),
    Check("ext_auth_source", "4c", ext_auth_source),
    Check("app_rules", "6", app_rules),
    Check("build_roots", "10", build_roots),
    Check("plain_roots", "10b", plain_roots),
    Check("namespaces", "11", namespaces),
    Check("routes", "12", routes),
    Check("vip_ownership", "13", vip_ownership),
    Check("storage_classes", "14", storage_classes),
    Check("superpowers", "16", superpowers),
    Check("egress", "17", egress),
    Check("cloudflare_sets", "18", cloudflare_sets),
    Check("docs", "19", docs),
    Check("key_order", "20", key_order),
)


def evaluate(snap: Snapshot) -> tuple[list[Finding], dict[str, int]]:
    """Run every check in `ORDER`, prepend touched shape findings, and compute report counts."""
    findings: list[Finding] = []
    for check in ORDER:
        findings.extend(check.fn(snap))
    findings[:0] = snap.shape_report()
    counts = {
        "apps": len(snap.apps),
        "substrate": len(substrate_rows(snap, []) or ()),
        "databases": len(pg_apps(snap)),
    }
    return findings, counts
