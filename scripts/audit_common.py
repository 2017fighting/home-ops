"""The audit family's exit-code contract, in one place.

Not a script — this is imported by the audits beside it. It exists because the same two
functions had been written out three times, and the interesting part was never the code: every
branch below is a judgement about what "cannot run" means, and three copies of a judgement is
three chances for them to disagree without anyone noticing. (The copies had already drifted in
their comments, which is the polite version of the same problem.)

THE CONTRACT, which every member answers in:

    0   clean — nothing to report
    1   found something — a finding, printed on stderr
    2   could not look — missing tool, unreachable cluster, unreadable response

Two success-free answers rather than one, because a caller has to be able to tell "nothing is
wrong" from "I could not see". That distinction was learned the hard way: ns-audit's header
records the version where a failed inspection and a real finding were both exit 1, so a broken
environment read as a detection. The split matches scripts/lint.py, so `mise run <audit>` — and
any scheduled job after it — can branch on the number alone.

`kubectl_json` is the only place a member reads the cluster, which is what makes the offline
contract tests possible: every audit reaches the cluster through nothing else, so stubbing one
command covers all of them. That was a claim with an exception until #334 — ns-audit was bash,
read the cluster its own way (a jsonpath name list, a `--no-headers` table, `cluster-info`, and
`api-resources` as text), and had to reinstate this contract by hand, `die()` included. It is a
Python member now, so the exception is gone and the rule is unqualified. Its own rule stands: a
failed read is never a finding, and it never returns a partial parse.

EVERY LINE THAT CARRIES AN AUDIT'S NAME goes out through the three functions below, which is
why the program name is derived from how the script was invoked rather than passed in: a member
copied from another and not fully renamed would otherwise announce itself under the wrong name,
and a member cannot label its own errors wrongly if it never writes the label. Because
`sys.argv` is process-wide, these still print the *caller's* name.

What does NOT go through them: a member's indented detail lines and its prose blocks (the
remedy text, the KEEP notices). Those are unlabelled by design — they sit under a line that
already says who is speaking. One asymmetry is pre-existing and left alone here: pv-audit and
pvc-audit print their finding heading through `report`, while va-audit's heading is indented
and unlabelled. Labelling it would change that audit's output, and this change exists to alter
none — it is recorded rather than quietly fixed.
"""

import json
import os
import subprocess
import sys
from typing import NoReturn


def program_name() -> str:
    """The name this audit reports under, e.g. "pv-audit".

    Derived from argv[0] because that is the one thing that is always right: the caller
    decides how the script is invoked, and a member passing its own name could pass the wrong
    one. Falls back to "audit" for the degenerate case of an empty argv[0].
    """
    return os.path.basename(sys.argv[0]).removesuffix(".py") or "audit"


def ok_line(text: str) -> None:
    """The one line this audit puts on stdout, prefixed with its name.

    Prefixing here rather than in each member is not tidiness. This is the line a caller
    parses — the whole reason stdout carries exactly one of them — so it must name the audit
    that produced it even if that audit was copied from another and half renamed.
    """
    print(f"{program_name()}: {text}")


def report(text: str) -> None:
    """A finding or diagnostic line on stderr, prefixed with this audit's name."""
    print(f"{program_name()}: {text}", file=sys.stderr)


def die(msg: str) -> NoReturn:
    """Report that this audit could not look, and exit 2.

    The only place exit 2 is produced, so "cannot run" cannot drift into "found something".
    """
    report(msg)
    sys.exit(2)


def kubectl_json(*args: str):
    """kubectl ... -o json, or exit 2 with the reason. Never returns a partial parse."""
    try:
        out = subprocess.run(
            ["kubectl", *args, "-o", "json"], capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        die("kubectl not found in PATH")
    if out.returncode != 0:
        # An unreachable cluster is exit 2, not a finding — see this module's docstring for
        # why that distinction is the whole reason there are three codes rather than two.
        first = out.stderr.strip().splitlines()[0] if out.stderr.strip() else "no stderr"
        die(f"kubectl {' '.join(args)} failed: {first}")
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError as e:
        die(f"kubectl {' '.join(args)} returned unparseable JSON: {e}")
