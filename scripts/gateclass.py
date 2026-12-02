#!/usr/bin/env python3
"""The Gate Class Table: four rows, four verdicts each, and no opinion about anything else.

WHY THIS MODULE EXISTS. The Gate Class is ONE field (`edge:` on a registration row) with
four statements of its consequences, and until #412 nobody stated the relation between
them: `scripts/checks/gate.py` held `{"sso", "native", "machine"}` (Authelia bypasses these) and
`{"native", "machine"}` (the zone WAF skips these), `terraform/cloudflare/locals.tf`
DERIVED the Cloudflare surfaces from the field again, and
`apps/authelia/configmap.yaml` wrote the bypass list by hand. The ext-auth norm survived
only as a comment beside a literal set ("Everything except `gated` bypasses forward-auth").

The table is that statement, once, for both gates:

    class    ext-auth  access app  waf skip  egress
    gated    none      yes         no        none
    sso      bypass    yes         no        none
    native   bypass    no          yes       enroll?
    machine  bypass    no          yes       none

WHAT IT IS: THE VOCABULARY, AS DATA. `NAMES` is the four values `edge:` may take, and
`row()`/`is_class()` is the membership test — check 1b validates a row's `edge:` with it, and
every check that CONSUMES the field asks `row()` what the class asks of the gate it is about.
Nothing else lives here: no repository read, no path, no `Finding`, no sentence, no import at
all beyond the standard library. A fifth class is one row here plus whatever each file needs,
which is the point — the four consequences used to be four separate edits in three files with
nothing to say they moved together.

WHAT IT DOES NOT DECIDE. It reads no file: whether Terraform's derivation, Authelia's
`access_control` and the rows agree is a comparison (check 18, check 4b), not a table. The
three Cloudflare columns are therefore a CLAIM about two real files, and the claim is
asserted by `scripts/tests/test_gateclass.py` against the real
`terraform/cloudflare/locals.tf` (through `cfmodel.read`) and the real configmap (through
`autheliamodel.read`) — a row disagreeing with a derivation fails as a test, not as a
finding about a repository that is internally consistent. Nor is it a policy: it says where
a name is PLACED, never who may reach it (that is Ext Auth's, decided in
`access_control` by `domain`/`subject`/`networks`).

WHY THE TWO BYPASS CLASSES ARE NOT ONE. `native` and `machine` agree on every gate column
(ext-auth, Access application, WAF skip) and they stay two rows because they differ in the
one fact the gates cannot see: whether somebody signs in. That is what decides whether an
app needs lldap-backed credentials (CONTEXT.md "Gate Class"), and a merged value would make
the table unable to say it. Since ADR-0047 D9 that difference has a COLUMN of its own —
`egress` — because a `machine` client has nobody to send to an enrollment page, so the one
column where the two rows disagree is the column about the human.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ExtAuth(Enum):
    """What Authelia's `access_control` must say about a name of this class.

    Two values, and they are the file's own vocabulary: a class either has a `bypass`
    rule naming its hostnames or it has none (and then the edge's ext-auth policy asks
    Authelia on every request, which is the gate the class is paying for).
    """

    NONE = "none"  # no bypass rule: the request is authorized by access_control
    BYPASS = "bypass"  # a `policy: bypass` rule names the hostname


class Egress(Enum):
    """What a row of this class may say about EGRESS ENROLLMENT (ADR-0047 D9).

    Two values and no third: `enroll?` is "this class may carry `enroll: true`", `none` is
    "it may not". The field is a property of ONE ROW — an address gets let in for a while —
    not of the class, so there is deliberately no fifth Gate Class: what a client can do has
    not changed, only whether an egress has been admitted. Stating it as a column keeps the
    row-field rule readable off the table (check 1b rejects `enroll: true` on a class whose
    cell is `none`) instead of as a second literal set somewhere else.
    """

    NONE = "none"  # this class may not enroll: it has no opt-in
    ENROLL = "enroll?"  # this class may carry `enroll: true` on a row


@dataclass(frozen=True)
class GateClass:
    """One class and its four verdicts — ext-auth, the two Cloudflare columns, and egress.

    `access_app` and `waf_skip` are the two Cloudflare surfaces ADR-0020 §9 decided
    (`gated`/`sso` → one Access application per route hostname; `native`/`machine` → the
    zone WAF's `skip` rule), stated here as yes/no rather than as a `cfmodel.Surface`:
    this module knows the Gate Class, not Terraform's derivation, and importing the
    model's vocabulary would make the table a second reader of `locals.tf`. `egress` is the
    same kind of statement about ADR-0047's third surface — a yes/no-per-row permission, not
    a fourth gate — and it is the LAST field because every `ROWS` entry below is positional.
    """

    name: str
    ext_auth: ExtAuth
    access_app: bool
    waf_skip: bool
    egress: Egress


# THE TABLE, in the order CONTEXT.md lists the classes. The order is the glossary's, not a
# precedence: no class outranks another, and the four are a partition of the field's values.
ROWS: tuple[GateClass, ...] = (
    GateClass("gated", ExtAuth.NONE, access_app=True, waf_skip=False, egress=Egress.NONE),
    GateClass("sso", ExtAuth.BYPASS, access_app=True, waf_skip=False, egress=Egress.NONE),
    GateClass("native", ExtAuth.BYPASS, access_app=False, waf_skip=True, egress=Egress.ENROLL),
    GateClass("machine", ExtAuth.BYPASS, access_app=False, waf_skip=True, egress=Egress.NONE),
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
