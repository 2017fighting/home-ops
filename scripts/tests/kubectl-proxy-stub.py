#!/usr/bin/env python3
# (No PEP 723 header on purpose, like kubectl-stub.py beside it: this file is copied onto PATH as
# `kubectl` and executed directly, so there is no environment for anything to provision.)
"""A `kubectl` that answers `get --raw` from the environment instead of a cluster.

This is the seam `scripts/lookups.py` reaches the two stores through — the apiserver's service
proxy, which is the whole point of that module (no port-forward, no local port, no background
process). It records each path asked for, so a case can assert the proxy path a surface built:
the namespace, the Service, its port, the store's own path and the query string's encoding.

Serves ONE invocation, and refuses the rest by name: `get --raw <path>`. It is deliberately NOT
kubectl-stub.py — that one serves the audit family's read verb (`get <resource> -o json`) and
would refuse this call, because the two seams are different questions ("what is in the cluster?"
vs "what does a store say?"). Merging them would make each stub answer for the other's mistakes.

Reads:   $STUB_KUBECTL_LOG   append a JSON line per call: {"argv": [...]}
         $STUB_KUBECTL_BODY  the response text to print (required unless the call should fail)
         $STUB_KUBECTL_FAIL  the stderr line to fail with, and exit 1 — the "could not look" path
Prints:  the body on stdout, unmodified — the module's own rendering is what a case asserts
"""

import json
import os
import sys


def fail(message: str) -> None:
    print(f"kubectl-stub: {message}", file=sys.stderr)
    sys.exit(1)


def main(argv: list) -> int:
    if len(argv) != 3 or argv[0] != "get" or argv[1] != "--raw":
        fail(f"unsupported invocation: {' '.join(argv)}")

    log = os.environ.get("STUB_KUBECTL_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": argv}) + "\n")

    if os.environ.get("STUB_KUBECTL_FAIL"):
        fail(os.environ["STUB_KUBECTL_FAIL"])

    body = os.environ.get("STUB_KUBECTL_BODY")
    if body is None:
        fail("STUB_KUBECTL_BODY is unset — a case that expects an answer must supply one")
    sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
