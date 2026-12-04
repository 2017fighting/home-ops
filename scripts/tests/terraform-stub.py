#!/usr/bin/env python3
# (No PEP 723 header: this is copied onto PATH as `terraform` and executed directly.)
"""A `terraform` test double for `test_shim.py` — the shim seam, and nothing else.

Reads `$STUB_TF_LOG` and appends `{argv, env: {AWS_*}, cwd}` before exiting 0 silently, which
is what the shim's five answers need: "did the pair reach terraform, and which pair?".

It used to answer `version`, `init`, `plan`, `show` and `apply` as well, driven by `$TEST_TF_*`
variables, because `test_tfgate.py` drove the whole gate through a `PATH` stub. That suite now
injects a `Runner` instead (#474), so the gate half of this file had no reader left — and a
stub answering questions nobody asks is a second definition of the answer waiting to disagree
with the first. Deliberately NOT forgiving below `$STUB_TF_LOG`: the shim must never depend on
terraform's output, so anything it prints would be a lie this file invents.
"""

import json
import os
import sys

LOG = os.environ.get("STUB_TF_LOG")
MAPPED = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")


def main() -> int:
    if LOG:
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
