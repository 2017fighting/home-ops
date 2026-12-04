#!/usr/bin/env python3
# (No PEP 723 header on purpose, like kubectl-stub.py beside it: this file is copied onto PATH as
# `curl` and executed directly, so there is no environment for anything to provision.)
"""A `curl` that answers from the environment instead of a hypervisor.

The PVE surface's seam: `scripts/lookups.py` builds an `Authorization: PVEAPIToken=...` request
and asks this program for the body. Recording the whole argv is what lets a case assert the
things that are actually the module's decisions — that the token travels as a header and not in
the URL, that `-k` appears only when `PROXMOX_VE_INSECURE=true`, and that the endpoint's trailing
slash was normalised rather than doubled.

Reads:   $STUB_CURL_LOG   append a JSON line per call: {"argv": [...]}
         $STUB_CURL_BODY  the response text to print (the default is the empty body)
         $STUB_CURL_FAIL  the reason to fail with — printed as curl's own `curl: (6) ...` line,
                          exit 6, which is curl's "couldn't resolve host" status
Prints:  the body on stdout, unmodified
"""

import json
import os
import sys


def main(argv: list) -> int:
    log = os.environ.get("STUB_CURL_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": argv}) + "\n")

    if os.environ.get("STUB_CURL_FAIL"):
        print(f"curl: (6) {os.environ['STUB_CURL_FAIL']}", file=sys.stderr)
        return 6

    sys.stdout.write(os.environ.get("STUB_CURL_BODY", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
