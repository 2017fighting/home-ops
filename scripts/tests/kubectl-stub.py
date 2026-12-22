#!/usr/bin/env python3
# (The shebang STAYS here and nothing under scripts/ starts this file with `uv`: it is copied
# onto PATH as `kubectl` and executed by the kernel through `#!/usr/bin/env python3`, so it cannot
# read the project environment and must stay stdlib-only. Entry points under scripts/ dropped both
# their shebang and their PEP 723 header in #537 for the opposite reason — uv starts them and
# provisions their environment. `scripts/tests/harness.py` therefore still puts a `python3` on the
# controlled PATH.)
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

It serves the three shapes the family actually asks for, and refuses the rest by name:

  get <resource>… -o json   the JSON list, verbatim from <resource>.json. A comma list
                            (`all,cm,secret,…`) is the union of those resources, as kubectl
                            treats it, and `-n <ns>` keeps only that namespace's objects
  api-resources … -o json   the APIResourceList from api-resources.json, verbatim
  get --raw <path>          one apiserver-proxy read — how a member reaches a STORE rather than a
                            resource (the metrics store, through `lookups.prom`). The answer comes
                            from raw.json, keyed by the request's decoded `query` parameter,
                            because a store's path is long and its identity is the query

JSON, and only JSON, because that is what outcome.kubectl_json asks for — the family's
single read verb. Until #334 this stub also rendered a jsonpath name list, a `--no-headers`
table and a `cluster-info` preflight, which existed for one reason: ns-audit was bash and read
the cluster its own way. It is a Python member now, so those three shapes have no caller, and a
stub that keeps answering calls nobody makes is a stub that hides one when it comes back.

Reads:   $STUB_FIXTURES  directory holding <resource>.json, a kubectl list envelope — plus
                         api-resources.json for the one call whose real answer is not a List but
                         an APIResourceList. That one is built per case by the tests rather than
                         committed, because a capture would be a 62 KB discovery document for the
                         two fields the audit reads; see fixtures/README.md
         $STUB_FAIL       comma-separated calls that should fail, to exercise the audits'
                          "cannot run" path: a resource name, or api-resources
Prints:  the requested document on stdout, so the caller parses it exactly as it would parse a
         cluster's answer
"""

import json
import os
import sys
import urllib.parse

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


def document(name: str) -> dict:
    """One fixture file as a JSON document, whole — the APIResourceList shape needs this."""
    if should_fail(name):
        fail(f"simulated failure for {name}")
    path = os.path.join(fixtures_dir(), f"{name}.json")
    if not os.path.exists(path):
        fail(f"no fixture for {name} (expected {path})")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def load(resource: str) -> list:
    """The objects for one resource, or a loud failure naming what is missing."""
    return document(resource)["items"]


def parse(argv: list) -> tuple:
    """(command, resource, output mode, namespace) from a kubectl argument list.

    Handles the flag-with-a-value forms the family uses (`-n <ns>`, `-o <mode>`) so that a
    namespace name is never mistaken for the subcommand or the resource.
    """
    command = resource = mode = namespace = None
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
        if arg.startswith("-"):
            i += 1
            continue
        if command is None:
            command = arg
        elif resource is None:
            resource = arg
        i += 1
    return command, resource, mode, namespace


def raw_answer(path: str) -> str:
    """`kubectl get --raw <apiserver proxy path>`: the store's own answer, keyed by its query.

    Through the proxy is how every store read in this repo works (CONTEXT.md "Read-Only Lookup"),
    so a member whose read is the metrics store asks kubectl and not HTTP. `raw.json` maps the
    decoded `query` parameter to the document the store would answer — the same world the
    in-process recorder is given, so the two levels agree by construction.
    """
    if should_fail("raw"):
        fail("simulated failure for raw")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get("query", [None])[0]
    if query is None:
        fail(f"no query parameter in raw path: {path}")
    answers = document("raw")
    if query not in answers:
        fail(f"no fixture for the query {query.split()[0]} …")
    return json.dumps(answers[query], indent=1) + "\n"


def render(resource: str, mode: str, namespace: str) -> str:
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

    fail("no output mode: expected -o json")


def main(argv: list) -> int:
    if "--raw" in argv:
        index = argv.index("--raw")
        if index + 1 >= len(argv):
            fail("--raw without a path")
        sys.stdout.write(raw_answer(argv[index + 1]))
        return 0

    command, resource, mode, namespace = parse(argv)

    if command == "api-resources":
        # Served as the document the real call returns for `-o json`, not as `-o name`'s text:
        # the family reads everything through kubectl_json, so a name list would be a shape no
        # caller can parse.
        if mode != "json":
            fail("api-resources: expected -o json")
        sys.stdout.write(json.dumps(document("api-resources"), indent=1) + "\n")
        return 0

    if command != "get" or not resource:
        fail(f"unsupported invocation: {' '.join(argv)}")

    sys.stdout.write(render(resource, mode, namespace))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
