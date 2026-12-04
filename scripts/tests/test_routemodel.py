#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The Route Model's contract (`scripts/routemodel.py`): pure inputs in, diagnostics out.

SEAM — `routemodel.diagnose(route_docs, app_releases)`.
Exercises HTTPRoute document shape validation and HelmRelease backend service/port
derivation without `FixtureTree` or `Snapshot`.

Usage: uv run --script scripts/tests/test_routemodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import routemodel  # noqa: E402


def _route(name: str = "spine", *, svc: str = "spine", port: int | None = 8080) -> dict:
    ref: dict = {"name": svc}
    if port is not None:
        ref["port"] = port
    return {
        "kind": "HTTPRoute",
        "spec": {
            "hostnames": [f"{name}.example.com"],
            "rules": [{"backendRefs": [ref]}],
        },
    }


def _hr(release: str = "spine", services: dict | None = None, global_vals: dict | None = None) -> dict:
    values: dict = {
        "service": services
        if services is not None
        else {"main": {"ports": {"http": {"port": 8080}}}},
    }
    if global_vals is not None:
        values["global"] = global_vals
    return {"kind": "HelmRelease", "spec": {"releaseName": release, "values": values}}


class RouteModelTest(unittest.TestCase):
    def test_green_single_and_multi_service_releases(self):
        routes = [
            ("apps/spine/httproute.yaml", _route("spine", svc="spine", port=8080)),
            ("apps/multi/httproute.yaml", _route("multi", svc="multi-web", port=3000)),
        ]
        apps = {
            "spine": [("helmrelease.yaml", _hr("spine"))],
            "multi": [
                (
                    "helmrelease.yaml",
                    _hr(
                        "multi",
                        services={
                            "web": {"ports": {"http": {"port": 3000}}},
                            "metrics": {"ports": {"http": {"port": 9090}}},
                        },
                    ),
                )
            ],
        }
        self.assertEqual(routemodel.diagnose(routes, apps), ())

    def test_route_document_shape_errors(self):
        msgs = routemodel.diagnose(
            [
                ("infrastructure/fw/httproute.yaml", {"spec": 7}),
                ("apps/a/httproute.yaml", {"spec": {"hostnames": [7], "rules": 7}}),
                ("apps/b/httproute.yaml", {"spec": {"hostnames": ["b.example.com"], "rules": [7, {"backendRefs": 7}]}}),
            ],
            {},
        )
        joined = "\n".join(msgs)
        self.assertIn("infrastructure/fw/httproute.yaml: `spec` is int, not a mapping", joined)
        self.assertIn("apps/a/httproute.yaml: `spec.hostnames[0]` is int, not a hostname", joined)
        self.assertIn("apps/a/httproute.yaml: `spec.rules` is int, not a list", joined)
        self.assertIn("apps/b/httproute.yaml: `spec.rules[0]` is int, not a mapping", joined)
        self.assertIn("apps/b/httproute.yaml: `spec.rules[1].backendRefs` is int, not a list", joined)

    def test_backend_service_and_port_mismatches(self):
        msgs = routemodel.diagnose(
            [
                ("apps/a/httproute.yaml", _route("a", svc="a-web", port=8080)),
                ("apps/b/httproute.yaml", _route("b", svc="b", port=9090)),
                ("apps/c/httproute.yaml", _route("c", svc="c", port=None)),
            ],
            {
                "a": [("helmrelease.yaml", _hr("a"))],
                "b": [("helmrelease.yaml", _hr("b"))],
                "c": [("helmrelease.yaml", _hr("c"))],
            },
        )
        self.assertEqual(len(msgs), 3, msgs)
        self.assertIn("backendRef names service 'a-web'", msgs[0])
        self.assertIn("uses port 9090", msgs[1])
        self.assertIn("has no port", msgs[2])

    def test_helmrelease_naming_escapes_and_shape_errors(self):
        msgs = routemodel.diagnose(
            [
                ("apps/a/httproute.yaml", _route("a")),
                ("apps/b/httproute.yaml", _route("b")),
                ("apps/c/httproute.yaml", _route("c")),
                ("apps/d/httproute.yaml", _route("d")),
            ],
            {
                "a": [],
                "b": [("helmrelease.yaml", {"spec": {"releaseName": "b", "values": {"service": 7}}})],
                "c": [("helmrelease.yaml", _hr("c", global_vals={"alwaysAppendIdentifierToResourceName": True}))],
                "d": [("helmrelease.yaml", _hr("d", services={"main": {"forceRename": "x"}}))],
            },
        )
        joined = "\n".join(msgs)
        self.assertIn("no *helmrelease.yaml to derive its service from", joined)
        self.assertIn("`spec.values.service` is int, not a mapping", joined)
        self.assertIn("alwaysAppendIdentifierToResourceName is set", joined)
        self.assertIn("service.main.forceRename is set", joined)


if __name__ == "__main__":
    unittest.main()
