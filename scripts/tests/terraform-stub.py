#!/usr/bin/env python3
# (No PEP 723 header: this is copied onto PATH as `terraform` and executed directly.)
"""A `terraform` test double shared by `test_shim.py` and `test_tfgate.py`.

Reads:
  $STUB_TF_LOG      append `{argv, env: {AWS_*}, cwd}` and exit 0 silently (shim seam)
  $TEST_TF_LOG      append `{argv, env: <extended keys>, cwd}` and honor `$TEST_TF_*`
                    command behaviors (`TEST_TF_VERSION`, `TEST_TF_INIT_RC`,
                    `TEST_TF_PLAN_RC`, `TEST_TF_SHOW_FAIL`, `TEST_TF_PLAN_JSON`,
                    `TEST_TF_APPLY_RC`) for `tfgate` runs.
"""

import json
import os
import pathlib
import sys

SHIM_LOG = os.environ.get("STUB_TF_LOG")
GATE_LOG = os.environ.get("TEST_TF_LOG")
MAPPED = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
GATE_ENV = MAPPED + (
    "TF_VAR_ghcr_username",
    "TF_VAR_ghcr_token",
    "TF_VAR_dockerhub_username",
    "TF_VAR_dockerhub_token",
    "CLOUDFLARE_API_TOKEN",
    "TF_VAR_access_allowed_idp_ids",
    "TF_CLI_CONFIG_FILE",
)


def main():
    args = sys.argv[1:]
    if SHIM_LOG:
        entry = {
            "argv": args,
            "env": {name: os.environ.get(name) for name in MAPPED},
            "cwd": os.getcwd(),
        }
        with open(SHIM_LOG, "a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")

    if GATE_LOG:
        entry = {
            "argv": args,
            "env": {name: os.environ[name] for name in GATE_ENV if name in os.environ},
            "cwd": os.getcwd(),
        }
        with open(GATE_LOG, "a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")

    gate_mode = bool(GATE_LOG) or any(k.startswith("TEST_TF_") for k in os.environ)
    if not gate_mode:
        return 0

    cmd = args[0] if args else ""
    if cmd == "version":
        ver = os.environ.get("TEST_TF_VERSION", "1.17.2")
        print(f"Terraform v{ver}")
        return 0
    if cmd == "init":
        return int(os.environ.get("TEST_TF_INIT_RC", "0"))
    if cmd == "providers":
        return 0
    if cmd == "plan":
        for arg in args:
            if arg.startswith("-out="):
                pathlib.Path(arg.partition("=")[2]).write_text("fake-plan", encoding="utf-8")
        return int(os.environ.get("TEST_TF_PLAN_RC", "0"))
    if cmd == "show":
        if os.environ.get("TEST_TF_SHOW_FAIL") == "1":
            return 1
        print(os.environ.get("TEST_TF_PLAN_JSON", '{"resource_changes": []}'))
        return 0
    if cmd == "apply":
        return int(os.environ.get("TEST_TF_APPLY_RC", "0"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
