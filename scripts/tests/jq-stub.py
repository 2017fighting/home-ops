#!/usr/bin/env python3
# (No PEP 723 header on purpose, like kubectl-stub.py beside it: this file is copied onto PATH as
# `jq` and executed directly, so there is no environment for anything to provision.)
"""A `jq` that answers from the environment instead of filtering anything.

The PVE surface's second seam. What the module owns is not jq's filter language — that is jq's —
but that the caller's filter reaches jq at all and that jq's OWN exit status cannot escape as the
lookup's status. So this stub records the filter it was asked for, and `$STUB_JQ_FAIL` reproduces
the statuses that used to leak: 3 for a filter that does not compile, 2 for a usage error.

Reads:   $STUB_JQ_LOG     append a JSON line per call: {"argv": [...], "stdin": "..."}
         $STUB_JQ_BODY    the text to print; unset means "echo the input", which is how a case
                          proves the answer came back from jq rather than from curl
         $STUB_JQ_FAIL    an exit status to fail with (3 = compile error, 2 = usage), with a
                          jq-shaped stderr line so the caller's message reads like the real thing
Prints:  the body (or the input) on stdout
"""

import json
import os
import sys


def main(argv: list) -> int:
    stdin = sys.stdin.read()
    log = os.environ.get("STUB_JQ_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": argv, "stdin": stdin}) + "\n")

    fail = os.environ.get("STUB_JQ_FAIL")
    if fail:
        print(f"jq: error (at <stdin>:1): {argv[0] if argv else ''} is not defined", file=sys.stderr)
        return int(fail)

    sys.stdout.write(os.environ.get("STUB_JQ_BODY", stdin))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
