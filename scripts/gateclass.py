"""The Gate Class Table: four rows, two verdicts each, and no opinion about anything else.

WHY THIS MODULE EXISTS. The Gate Class is ONE field (`edge:` on a registration row) and the
consequences it has for the gates are stated here, once:

    class    ext-auth  public
    gated    none      none
    sso      bypass    none
    native   bypass    public?
    machine  bypass    public?

Until ADR-0051 there were four columns and two Cloudflare products behind them: every
`gated`/`sso` row earned its own Cloudflare Access application and every `native`/`machine`
row a zone-WAF skip, both DERIVED from this field by `terraform/cloudflare/locals.tf`. That
design assumed the whole zone was published. The public edge is now an explicit allowlist
(three names, ADR-0051), so the only Cloudflare consequence left is the WAF skip — and it
follows the ROW FIELD `public: true`, not the class.

WHAT IT IS: THE VOCABULARY, AS DATA. `NAMES` is the four values `edge:` may take, and
`row()`/`is_class()` is the membership test — check 1b validates a row's `edge:` with it, and
every check that CONSUMES the field asks `row()` what the class asks of the gate it is about.
Nothing else lives here: no repository read, no path, no `Finding`, no sentence, no import at
all beyond the standard library. A fifth class is one row here plus whatever each file needs,
which is the point.

WHAT IT DOES NOT DECIDE. It reads no file: the gate's policy table is VoidAuth's ProxyAuth
Domain table, database state this repo cannot read (ADR-0091 D3), and the runbook holds the
rows. Nor is it a policy: it says where a name is PLACED, never who may reach it (that is
Ext Auth's business, decided by the ProxyAuth row's groups).

WHY THE TWO BYPASS CLASSES ARE NOT ONE. `native` and `machine` agree on both columns and they
stay two rows because they differ in the one fact the gates cannot see: whether somebody signs
in. That is what decides whether an app's login is backed by the directory at all (jellyfin's LDAP
plugin; CONTEXT.md "Gate Class"), and a merged value would make the table unable to say it. Since ADR-0051 that
difference also decides who may ask for `public: true` — a `native` client is a phone or a TV
that cannot hold a tailnet tunnnel, a `machine` one is a third party that will never have one.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ExtAuth(Enum):
    """What the edge's ext-auth placement must say about a name of this class.

    Two values: a class either carries no `ext_authz` placement at all (the gate never asks)
    or it does (and then the edge's ext-auth policy asks on every request, which is the gate
    the class is paying for). Since ADR-0091 the placement is Envoy's `extAuth.http` and the
    decision is VoidAuth's ProxyAuth, whose Domain table lives in its database (the runbook
    holds the rows).
    """

    NONE = "none"  # no bypass row: the request is authorized by the gate
    BYPASS = "bypass"  # a whole-host bypass row answers before the gate does


class Public(Enum):
    """What a row of this class may say about PUBLIC EXPOSURE (ADR-0051).

    Two values and no third: `public?` is "this class may carry `public: true`", `none` is
    "it may not". The field is a property of ONE ROW — this name stays on the internet after
    the tailnet took the rest — not of the class, so there is deliberately no fifth Gate
    Class: what a client can do has not changed, only whether the internet may reach it.
    Stating it as a column keeps the row-field rule readable off the table (check 1b
    rejects `public: true` on a class whose cell is `none`) instead of as a literal set
    somewhere else.
    """

    NONE = "none"  # this class may not be published: it has no browserless client
    OPT_IN = "public?"  # this class may carry `public: true` on a row


@dataclass(frozen=True)
class GateClass:
    """One class and its two verdicts — ext-auth, and who may be published.

    `public` is a yes/no-per-row permission, not a third gate, and it is the LAST field
    because every `ROWS` entry below is positional.
    """

    name: str
    ext_auth: ExtAuth
    public: Public


# THE TABLE, in the order CONTEXT.md lists the classes. The order is the glossary's, not a
# precedence: no class outranks another, and the four are a partition of the field's values.
ROWS: tuple[GateClass, ...] = (
    GateClass("gated", ExtAuth.NONE, public=Public.NONE),
    GateClass("sso", ExtAuth.BYPASS, public=Public.NONE),
    GateClass("native", ExtAuth.BYPASS, public=Public.OPT_IN),
    GateClass("machine", ExtAuth.BYPASS, public=Public.OPT_IN),
)

# The four values `edge:` may take, derived from the rows so a fifth class is one row.
NAMES: tuple[str, ...] = tuple(row.name for row in ROWS)


def row(name: object) -> GateClass | None:
    """The row for one `edge:` value, or None when the value classifies nothing.

    None is not an error here: a typo'd class is check 1b's finding (one typo, one
    finding, from the field's own validator), and a check that CONSUMES the field only
    needs to know that it must decline to derive from it.
    """
    for candidate in ROWS:
        if candidate.name == name:
            return candidate
    return None


def is_class(value: object) -> bool:
    """True when `value` is one of the four Gate Classes — the membership test itself.

    Any object, never an exception: a row's `edge:` arrives from YAML, so it can be a
    number, a list or nothing at all, and every one of those answers False rather than
    raising out of a check.
    """
    return row(value) is not None
