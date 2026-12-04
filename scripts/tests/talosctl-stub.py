#!/usr/bin/env python3
# (No PEP 723 header on purpose, same reason as kubectl-stub.py beside it: this file is copied
# onto PATH as `talosctl` and executed directly, so nothing provisions an environment for it.)
"""A `talosctl` that answers `read` from fixture files instead of a node.

The second seam the audit tests sit on, added when the family gained a member that cannot ask
the cluster API: spegel-verify asserts things about files ON the nodes (`/etc/cri/conf.d/...`),
which only the Talos machine API can read. Without a stub that member would be the one audit
whose contract is only ever verified live — and its contract is exactly the part that has to
survive an edit (see test_spegel_verify.py's header).

Deliberately NOT forgiving, for the same reason kubectl-stub.py is not: a `read` whose fixture
is missing is an error, not empty content, and so is a subcommand this stub does not implement.
The one shape it serves:

    talosctl -n <ip> read <path>      the fixture for <path>, on stdout

Reads:   $STUB_FILES  directory holding one file per node path, named by flattening the path:
                     /etc/cri/conf.d/hosts/_default/hosts.toml becomes
                     etc__cri__conf.d__hosts___default__hosts.toml
         $STUB_FAIL   comma-separated node IPs that should answer as unreachable, to exercise
                      "could not look" (exit 2) — kept apart from "the file is not there",
                      which is a finding (exit 1). The whole reason this stub exists is that
                      those two are different answers.

A fixture's text may contain `{{NODE}}`, replaced with the `-n` address. That is how a
per-node file is expressed without a fixture per node: the real file names the node's own IP
(`http://192.168.9.10:30020`), so the fixture says `http://{{NODE}}:30020`.

Prints:  the fixture's text on stdout, exactly as `talosctl read` would
"""

import os
import sys

VALUE_FLAGS = ("-n", "--nodes", "-e", "--endpoints")


def fail(message: str) -> None:
    print(f"talosctl-stub: {message}", file=sys.stderr)
    sys.exit(1)


def should_fail(node: str) -> bool:
    """Whether this node is one the test asked to be unreachable."""
    return node in os.environ.get("STUB_FAIL", "").split(",")


def files_dir() -> str:
    path = os.environ.get("STUB_FILES")
    if not path:
        fail("STUB_FILES must point at a fixture directory")
    return path


def fixture_name(node_path: str) -> str:
    return node_path.strip("/").replace("/", "__")


def parse(argv: list) -> tuple:
    """(node, subcommand, path) from a talosctl argument list.

    Handles `-n <ip>` and its `--nodes=<ip>` spelling, so a flag value can never be mistaken
    for the subcommand.
    """
    node = subcommand = None
    rest = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in VALUE_FLAGS:
            node = argv[i + 1] if i + 1 < len(argv) else fail(f"{arg} without a value")
            i += 2
            continue
        if arg.startswith("--nodes=") or arg.startswith("--endpoints="):
            node = arg.split("=", 1)[1]
            i += 1
            continue
        if arg.startswith("-"):
            i += 1
            continue
        if subcommand is None:
            subcommand = arg
        else:
            rest.append(arg)
        i += 1
    return node, subcommand, (rest[0] if rest else None)


def main(argv: list) -> int:
    node, subcommand, path = parse(argv)

    if subcommand != "read" or not path:
        fail(f"unsupported invocation: {' '.join(argv)} (this stub serves `read <path>` only)")
    if not node:
        fail("no node given — use -n <ip>")
    if should_fail(node):
        fail(f"simulated unreachable node {node}")

    fixture = os.path.join(files_dir(), fixture_name(path))
    if not os.path.exists(fixture):
        # The shape a real missing file takes, because the auditor has to classify it as a
        # finding rather than as "cannot look" — see spegel-verify.py's read_talos().
        print(f"rpc error: code = Unknown desc = open {path}: no such file or directory", file=sys.stderr)
        return 1

    with open(fixture, encoding="utf-8") as fh:
        sys.stdout.write(fh.read().replace("{{NODE}}", node))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
