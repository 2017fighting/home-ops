#!/usr/bin/env python3
# (No PEP 723 header, on purpose: this file is copied onto PATH as `sops` and executed
# directly, so there is no `uv run --script` environment to provision — the same reason
# kubectl-stub.py carries none.)
"""A `sops` that answers from a value table instead of decrypting anything.

The seam scripts/tests/test_shim.py sits on. `scripts/bin/terraform` reads the R2 credential
with exactly ONE call shape — `sops -d --extract '["<KEY>"]' <file>` — so a stub that serves
that shape and refuses every other shape lets the shim's whole contract be asserted offline:
which file it asks about, which keys it needs, and what it does when the answer is missing,
unreadable, or empty.

Deliberately NOT forgiving: an invocation this stub does not implement is an error (exit 3),
not an empty answer. A shim that grows a second call shape — a `--output-type json`, a
`--extract` spelling this does not parse — should fail loudly here, so the stub gets extended
on purpose instead of silently returning a value that means nothing.

The VALUE comes from the credential file itself: a decrypted sops document is a flat
`KEY: value` mapping, so this stub reads the file the shim names and prints the key it asked for.
That is what lets two throwaway checkouts hold DIFFERENT credentials, which is the only way to
prove which checkout's file a run actually read. $STUB_SOPS_VALUES overrides a key, for the
cases that need an empty or fixed answer.

Reads:   the credential file the shim named (flat `KEY: value` lines) — the value source
         $STUB_SOPS_VALUES  JSON object overriding any key -> the exact bytes to print
         $STUB_SOPS_FAIL    comma-separated keys, or `all`, whose decryption should fail
         $STUB_SOPS_LOG     file to append one JSON line per call: {argv, file, key}

Prints:  the value on stdout, exactly as sops would; nothing on success but that.
Exit:    0 answered — 1 asked to fail (the undecryptable case) — 3 a shape this stub refuses.
"""

import json
import os
import pathlib
import re
import sys

LOG = os.environ.get("STUB_SOPS_LOG")
VALUES = json.loads(os.environ.get("STUB_SOPS_VALUES") or "{}")
FAIL = {part.strip() for part in (os.environ.get("STUB_SOPS_FAIL") or "").split(",") if part.strip()}


def refuse(reason):
    print(f"sops-stub: {reason}", file=sys.stderr)
    raise SystemExit(3)


def parse(argv):
    """`-d --extract '["KEY"]' FILE`, and nothing else."""
    key = path = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "-d":
            i += 1
        elif arg == "--extract":
            if i + 1 >= len(argv):
                refuse("--extract with no value")
            key = argv[i + 1]
            i += 2
        elif arg.startswith("--extract="):
            key = arg.partition("=")[2]
            i += 1
        elif arg.startswith("-"):
            refuse(f"unsupported flag {arg!r} in {argv!r}")
        else:
            path = arg
            i += 1
    if key is None or path is None:
        refuse(f"not `-d --extract <KEY> <FILE>`: {argv!r}")
    match = re.fullmatch(r'\["([A-Z_]+)"\]', key)
    if match is None:
        refuse(f"--extract is not a one-key lookup: {key!r}")
    return match.group(1), path


def value_for(key, path):
    if key in VALUES:
        return VALUES[key]
    document = {}
    for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition(":")
        if sep:
            document[name.strip()] = value.strip()
    if key not in document:
        refuse(f"{key} is not in {path}")
    return document[key]


def main():
    key, path = parse(sys.argv[1:])
    if LOG:
        with open(LOG, "a", encoding="utf-8") as log:
            log.write(json.dumps({"argv": sys.argv[1:], "file": path, "key": key}) + "\n")
    if "all" in FAIL or key in FAIL:
        print(f"sops-stub: cannot decrypt {path}", file=sys.stderr)
        return 1
    print(value_for(key, path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
