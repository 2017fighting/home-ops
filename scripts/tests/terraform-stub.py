#!/usr/bin/env python3
# (No PEP 723 header: this is copied onto PATH as `terraform` and executed directly.)
"""A `terraform` that records how it was launched, then exits 0.

The second half of scripts/tests/test_shim.py's seam. The shim's job ends the moment it
`exec`s the real binary, so what the test needs to know is exactly what that binary would have
received: the argv, and the two `AWS_*` names the shim is supposed to have mapped. This stub
writes all three, per call, as one JSON line — and answers every argv without judging it,
because the shim must not be opinionated about terraform's arguments (that is the real
binary's business, and a stub that refused one would be asserting an opinion nobody wrote).

Reads:   $STUB_TF_LOG  file to append one JSON line per call: {argv, env, cwd}
Prints:  nothing, so a caller's stdout stays whatever it would be with the real binary silent
Exit:    0 always — the shim's exit status is what the test asserts on, not this stub's
"""

import json
import os
import sys

LOG = os.environ.get("STUB_TF_LOG")
MAPPED = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")


def main():
    if not LOG:
        return 0
    entry = {
        "argv": sys.argv[1:],
        "env": {name: os.environ.get(name) for name in MAPPED},
        "cwd": os.getcwd(),
    }
    with open(LOG, "a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
