#!/usr/bin/env python3
# (No PEP 723 header, on purpose: this file is copied onto PATH as `sops` and executed
# directly, so there is no `uv run --script` environment to provision — the same reason
# kubectl-stub.py carries none.)
"""A `sops` that answers from a value table instead of decrypting anything.

The seam `scripts/tests/test_shim.py` and `scripts/tests/test_tfgate.py` sit on:

  1. `sops -d --extract '["<KEY>"]' <file>` — the one shape `scripts/bin/terraform` uses;
  2. `sops -d --output-type json <file>` — single-pass JSON decryption used by `scripts/tfgate.py`
     (plus `--input-type yaml /dev/stdin` used by `scripts/ntfy-credentials-check.py`);
  3. `sops -e --age <recipient> --input-type binary --output-type binary <file>` — binary snapshot
     encryption used by `scripts/tfgate.py`'s R2 archive upload.

Deliberately NOT forgiving: an invocation this stub does not implement is an error (exit 3),
not an empty answer. Every supported shape respects $STUB_SOPS_FAIL and logs to $STUB_SOPS_LOG.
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


def _take_flag_value(argv, i, flag):
    if "=" in argv[i]:
        return argv[i].partition("=")[2], i + 1
    if i + 1 >= len(argv):
        refuse(f"{flag} with no value")
    return argv[i + 1], i + 2


def parse(argv):
    """Parse one of the three supported sops shapes, or refuse with exit 3."""
    action = None
    key = path = output_type = input_type = age = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-d", "-e"):
            if action is not None:
                refuse(f"multiple actions in {argv!r}")
            action = arg
            i += 1
        elif arg == "--extract" or arg.startswith("--extract="):
            key, i = _take_flag_value(argv, i, "--extract")
        elif arg == "--output-type" or arg.startswith("--output-type="):
            output_type, i = _take_flag_value(argv, i, "--output-type")
        elif arg == "--input-type" or arg.startswith("--input-type="):
            input_type, i = _take_flag_value(argv, i, "--input-type")
        elif arg == "--age" or arg.startswith("--age="):
            age, i = _take_flag_value(argv, i, "--age")
        elif arg.startswith("-"):
            refuse(f"unsupported flag {arg!r} in {argv!r}")
        else:
            if path is not None:
                refuse(f"multiple file arguments in {argv!r}")
            path = arg
            i += 1
    if path is None or action is None:
        refuse(f"not a supported sops invocation: {argv!r}")
    if action == "-d":
        if key is not None and output_type is None and input_type is None and age is None:
            match = re.fullmatch(r'\["([A-Z0-9_]+)"\]', key)
            if match is None:
                refuse(f"--extract is not a one-key lookup: {key!r}")
            return "extract", {"key": match.group(1), "path": path}
        if (
            output_type == "json"
            and key is None
            and age is None
            and input_type in (None, "yaml")
        ):
            return "json", {"path": path}
        refuse(f"unsupported -d shape: {argv!r}")
    if age and input_type == "binary" and output_type == "binary" and key is None:
        return "encrypt", {"path": path, "age": age}
    refuse(f"unsupported -e shape: {argv!r}")


def _unquote(value: str) -> str:
    """One level of matching quotes, as YAML would take off a scalar.

    Not a parser — `name: value` on one line is the whole grammar (`VALUES` carries anything
    else). It exists so a fixture can spell a value the way the REAL file must: a JSON array
    has to be written as a quoted scalar (`'["a","b"]'`), because sops would hand back a list
    for an unquoted one and `read_sops_json` refuses a non-string.
    """
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _read_document(path):
    document = {}
    text = sys.stdin.read() if path == "/dev/stdin" else pathlib.Path(path).read_text(encoding="utf-8")
    for line in text.splitlines():
        name, sep, value = line.partition(":")
        if sep:
            document[name.strip()] = _unquote(value.strip())
    document.update(VALUES)
    return document


def value_for(key, path):
    document = _read_document(path)
    if key not in document:
        refuse(f"{key} is not in {path}")
    return document[key]


def main():
    mode, opts = parse(sys.argv[1:])
    path = opts["path"]
    if LOG:
        entry = {"argv": sys.argv[1:], "file": path}
        if mode == "extract":
            entry["key"] = opts["key"]
        else:
            entry["mode"] = mode
        with open(LOG, "a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")

    if mode == "extract":
        key = opts["key"]
        if "all" in FAIL or key in FAIL:
            print(f"sops-stub: cannot decrypt {path}", file=sys.stderr)
            return 1
        print(value_for(key, path))
        return 0

    if mode == "json":
        if "all" in FAIL or "json" in FAIL:
            print(f"sops-stub: cannot decrypt {path}", file=sys.stderr)
            return 1
        print(json.dumps(_read_document(path)))
        return 0

    if "all" in FAIL or "encrypt" in FAIL:
        print(f"sops-stub: cannot encrypt {path}", file=sys.stderr)
        return 1
    payload = b"SOPS-AGE:" + opts["age"].encode("utf-8") + b"\n" + pathlib.Path(path).read_bytes()
    sys.stdout.buffer.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
