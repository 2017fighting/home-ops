#!/usr/bin/env python3
# (No PEP 723 header on purpose: unlike the audits and this directory's test runner, this file
# is not started by `uv run --script` — it is copied onto PATH as `kubectl` and executed
# directly, so there is no environment for anything to provision.)
"""A `kubectl` that answers from JSON fixtures instead of a cluster.

This is the seam the audit tests sit on: every member of the family reaches the cluster only
through `kubectl`, so a stub on PATH lets each member's whole public contract — exit code, the
single OK line on stdout, what a finding says on stderr — be asserted offline. That is what
lets these tests ride scripts/validate.sh, whose contract is that it never touches a cluster.

Deliberately NOT forgiving: a call whose fixture is missing is an error, not an empty result,
and so is an output format this stub does not implement. An audit that grows a new cluster
dependency or asks for a new rendering should fail loudly here so the fixture or the format
gets added on purpose — a silent empty list would let a typo, or an unintended call, pass as
"nothing found", which is the failure shape every header in this family is written against.

It serves the shapes the family actually asks for, and refuses the rest by name:

  get <resource> -o json          the JSON list, verbatim from <resource>.json
  get <resource> -o jsonpath=…    names, one per line — the one expression used, matched
                                  exactly so a different one fails loudly rather than
                                  silently rendering something else
  get <resource> --no-headers     a table row per object, `kind/name`, which is what the
                                  namespace audit's "is this namespace empty" filter matches
  get <a>,<b>,… --no-headers      the union of those resources, as kubectl treats a list
  api-resources …                 resource names, from the api-resources fixture
  cluster-info                    succeeds, since the namespace audit uses it as a preflight

Reads:   $STUB_FIXTURES  directory holding <resource>.json (a kubectl list envelope) and
                         api-resources.json — that one is constructed rather than captured,
                         because the real call returns text; see fixtures/README.md
         $STUB_FAIL       comma-separated calls that should fail, to exercise the audits'
                          "cannot run" path: a resource name, or cluster-info/api-resources
Prints:  the requested rendering on stdout, so the caller parses it exactly as it would
         parse a cluster's answer
"""

import json
import os
import sys

# The one jsonpath the family uses, compared exactly: `kubectl get ns -o jsonpath=…` in
# ns-audit.sh. Anything else is a call this stub cannot answer honestly, and saying so is
# better than emitting names for a request that asked for something else.
NAMES_JSONPATH = '{range .items[*]}{.metadata.name}{"\\n"}{end}'

VALUE_FLAGS = ("-n", "--namespace", "-o", "--output")


def fail(message: str) -> None:
    print(f"kubectl-stub: {message}", file=sys.stderr)
    sys.exit(1)


def should_fail(name: str) -> bool:
    """Whether this call is one the test asked to fail, to exercise "cannot run"."""
    return name in os.environ.get("STUB_FAIL", "").split(",")


def fixtures_dir() -> str:
    path = os.environ.get("STUB_FIXTURES")
    if not path:
        fail("STUB_FIXTURES must point at a fixture directory")
    return path


def load(resource: str) -> list:
    """The objects for one resource, or a loud failure naming what is missing."""
    if should_fail(resource):
        fail(f"simulated failure for {resource}")
    path = os.path.join(fixtures_dir(), f"{resource}.json")
    if not os.path.exists(path):
        fail(f"no fixture for {resource} (expected {path})")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)["items"]


def parse(argv: list) -> tuple:
    """(command, resource, output mode, headers, namespace) from a kubectl argument list.

    Handles the flag-with-a-value forms the family uses (`-n <ns>`, `-o <mode>`) so that a
    namespace name is never mistaken for the subcommand or the resource.
    """
    command = resource = mode = namespace = None
    headers = True
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in VALUE_FLAGS:
            if arg in ("-o", "--output"):
                mode = argv[i + 1] if i + 1 < len(argv) else fail("-o without a value")
            elif arg in ("-n", "--namespace"):
                namespace = argv[i + 1] if i + 1 < len(argv) else fail("-n without a value")
            i += 2
            continue
        if arg.startswith("--output=") or arg.startswith("-o="):
            mode = arg.split("=", 1)[1]
            i += 1
            continue
        if arg.startswith("--namespace="):
            namespace = arg.split("=", 1)[1]
            i += 1
            continue
        if arg == "--no-headers":
            headers = False
            i += 1
            continue
        if arg.startswith("-"):
            i += 1
            continue
        if command is None:
            command = arg
        elif resource is None:
            resource = arg
        i += 1
    return command, resource, mode, headers, namespace


def render(resource: str, mode: str, headers: bool, namespace: str) -> str:
    """The objects for `resource`, rendered the way the caller asked for."""
    objects = [o for part in resource.split(",") for o in load(part)]

    if namespace is not None:
        # A per-namespace request means that namespace's objects. Without this the stub would
        # answer with the whole cluster's, which for the namespace audit's "what is in here"
        # count is the difference between "this namespace holds something" and "some namespace
        # somewhere does" — a distinction its finding wording turns on. `-A` leaves this None.
        objects = [o for o in objects if (o.get("metadata") or {}).get("namespace") == namespace]

    if mode == "json":
        return json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}, indent=1) + "\n"

    if mode and mode.startswith("jsonpath="):
        expression = mode[len("jsonpath=") :]
        if expression != NAMES_JSONPATH:
            fail(f"unsupported jsonpath {expression!r} — this stub renders names only")
        return "".join(f"{o['metadata']['name']}\n" for o in objects)

    if not headers:
        # `kind/name`, as kubectl prints a multi-kind request — which is what ns-audit.sh's
        # filter for the auto-created defaults matches on (`configmap/kube-root-ca.crt`).
        return "".join(f"{o['kind'].lower()}/{o['metadata']['name']}\n" for o in objects)

    fail("no output mode: expected -o json, -o jsonpath=…, or --no-headers")


def main(argv: list) -> int:
    command, resource, mode, headers, namespace = parse(argv)

    if command == "cluster-info":
        if should_fail("cluster-info"):
            fail("simulated failure for cluster-info")
        print("Kubernetes control plane is running at https://stub.invalid")
        return 0

    if command == "api-resources":
        names = [o["metadata"]["name"] for o in load("api-resources")]
        sys.stdout.write("".join(f"{n}\n" for n in names))
        return 0

    if command != "get" or not resource:
        fail(f"unsupported invocation: {' '.join(argv)}")

    sys.stdout.write(render(resource, mode, headers, namespace))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
