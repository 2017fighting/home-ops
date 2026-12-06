#!/usr/bin/env python3
# (The shebang STAYS here, and nothing starts this file with `uv`: it is copied onto PATH as `uv`
# and executed by the kernel through `#!/usr/bin/env python3`, so it cannot read the project
# environment and must stay stdlib-only. Same case as kubectl-stub.py and sops-stub.py — the entry
# points under scripts/ dropped their shebangs in #537 because uv starts THEM, which is the
# opposite relationship.)
"""A `uv` that resolves nothing: it records the call and hands the script to this interpreter.

WHY IT EXISTS (#537). The two remaining shell adapters (`scripts/query.sh` and
`scripts/bin/terraform` — the tf-apply/tf-snapshot pass-throughs were retired in #546) name a
runner on PATH instead of `python3`, because mise no longer promises an interpreter. Two suites
run those adapters over a PATH they build — `test_lookups.py` (`bash scripts/query.sh`) and
`test_shim.py` (`scripts/bin/terraform`) — and a REAL uv would drag three things into a case that
is supposed to be hermetic: a project environment it may decide to sync (a network fetch on a cold
cache), a `.venv` next to a checkout the test just built in a temp directory, and ~60ms per call.
The stub keeps the case offline and instant.

It does not weaken the assertion, because it RECORDS the call: a case can still say "the adapter
passes `--project <repo root>` and names `lookups.py`", which is the part of the adapter's contract
that the interpreter swap actually changed. What it cannot say is that uv's own flags are spelled
correctly for this uv version — `bash scripts/validate.sh` runs every adapter against the real uv
through the stage list, which is where that is true or not.

It forwards to `sys.executable` rather than looking up `python3` on PATH — the rule
`scripts/tests/harness.py` states for its controlled PATH: the subject must run under the
interpreter running the suite, or "it works here" is a claim about a different interpreter.

Reads:   $STUB_UV_LOG   file to append one JSON line per call to: {"argv": [...]}. Absent: the call
                        still runs, it just is not recorded
Prints:  whatever the script prints — this file adds nothing to stdout or stderr
Exits:   the script's own status (`exec`, so signals and status are the subject's, not this file's)
"""

import json
import os
import sys

# Options that consume the next token. Anything else starting with `-` is a flag with no value, so
# the first non-option token is the script and everything after it is the script's own argv.
VALUE_FLAGS = ("--project", "--directory", "--python", "--with", "--env-file", "-p")
# The adapters spell `uv run …` (that is the only subcommand any of them uses), so the stub has to
# step over it before it is looking at flags.
SUBCOMMANDS = ("run",)


def split_script(argv: list[str]) -> tuple[str | None, list[str]]:
    """The script `uv run` was asked to run, and the arguments meant for it."""
    i = 0
    while i < len(argv):
        token = argv[i]
        if token in VALUE_FLAGS:
            i += 2
            continue
        if token.startswith("-"):
            i += 1
            continue
        return token, argv[i + 1 :]
    return None, []


def main(argv: list[str]) -> None:
    if argv and argv[0] in SUBCOMMANDS:
        argv = argv[1:]
    log = os.environ.get("STUB_UV_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": argv}) + "\n")

    script, rest = split_script(argv)
    if script is None:
        print(f"uv-stub: no script in {argv!r} — this stub runs one script, like `uv run`", file=sys.stderr)
        sys.exit(2)
    # `exec`, not `subprocess`: the adapter above used `exec` to reach us, and a wrapper that
    # returned its child's status through an extra hop would report the wrong process to `kill`.
    os.execv(sys.executable, [sys.executable, script, *rest])


if __name__ == "__main__":
    main(sys.argv[1:])
