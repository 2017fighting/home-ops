"""The Gate Model's contract (`scripts/gatemodel.py`): pure inputs in, diagnostics out.

SEAM — `gatemodel.diagnose(...)` and the per-check pure entry points over `HostClasses`,
`HTTPRoute` docs, `SecurityPolicy`, `ClientTrafficPolicy`, the forwarded-header
`EnvoyPatchPolicy` and the EnvoyGateway chart text, without `FixtureTree` or `Snapshot`.
(The policy table is VoidAuth's ProxyAuth Domain table — database state the model cannot
read; the gate shape and the runbook are what lint can weigh, ADR-0091 D3.)

Usage: uv run scripts/tests/test_gatemodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
REPO = SCRIPTS.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import checks  # noqa: E402
import gatemodel  # noqa: E402
from harness import module_imports, module_symbols  # noqa: E402
import hostclass  # noqa: E402
import lintrepo  # noqa: E402


def _gate(
    apps: dict[str, dict] | None = None,
    pivot: dict[str, dict] | None = None,
    routes: dict[str, list[str]] | None = None,
) -> hostclass.HostClasses:
    return hostclass.HostClasses(
        apps if apps is not None else {"spine": {"name": "spine", "edge": "gated"}},
        pivot if pivot is not None else {"flux-webhook": {"name": "flux-webhook", "edge": "machine"}},
        routes
        if routes is not None
        else {"spine": ["spine.example.com"], "flux-webhook": ["flux-webhook.example.com"]},
    )


def _green_sp() -> dict:
    """A SecurityPolicy that satisfies the ADR-0091 gate: fail-closed HTTP to VoidAuth."""
    return {
        "apiVersion": "gateway.envoyproxy.io/v1alpha1",
        "kind": "SecurityPolicy",
        "metadata": {"name": "gate-ext-auth", "namespace": "spine"},
        "spec": {
            "targetRefs": [{"kind": "HTTPRoute", "name": "spine"}],
            "extAuth": {
                "failOpen": False,
                "headersToExtAuth": [
                    "cookie",
                    "authorization",
                    "x-forwarded-for",
                    "x-forwarded-proto",
                ],
                "http": {
                    "backendRefs": [{"name": "voidauth", "namespace": "voidauth", "port": 3000}],
                    "path": "/api/authz/forward-auth",
                    "headersToBackend": [
                        "Remote-User",
                        "Remote-Email",
                        "Remote-Name",
                        "Remote-Groups",
                    ],
                },
            },
        },
    }


def _green_epp() -> dict:
    """The EnvoyPatchPolicy that supplies VoidAuth's two X-Forwarded-* headers (ADR-0091 D4)."""
    return {
        "apiVersion": "gateway.envoyproxy.io/v1alpha1",
        "kind": "EnvoyPatchPolicy",
        "metadata": {"name": "ext-auth-forwarded-headers", "namespace": "networking"},
        "spec": {
            "targetRef": {"kind": "Gateway", "name": "edge"},
            "type": "JSONPatch",
            "jsonPatches": [
                {
                    "name": gatemodel.PATCH_LISTENER,
                    "operation": {
                        "op": "add",
                        "path": gatemodel.PATCH_PATH_FMT.format(index=0),
                        "value": [
                            {"key": "x-forwarded-host", "value": "%REQ(HOST)%"},
                            {"key": "x-forwarded-uri", "value": "%REQ(:PATH)%"},
                        ],
                    },
                },
                {
                    "name": gatemodel.PATCH_LISTENER,
                    "operation": {
                        "op": "remove",
                        "path": gatemodel.PATCH_SERVICE_FMT.format(index=0) + "/path_prefix",
                    },
                },
                {
                    "name": gatemodel.PATCH_LISTENER,
                    "operation": {
                        "op": "add",
                        "path": gatemodel.PATCH_SERVICE_FMT.format(index=0) + "/path_override",
                        "value": "/api/authz/forward-auth",
                    },
                },
            ],
        },
    }


_GREEN_CHART = "config:\n  envoyGateway:\n    extensionApis:\n      enableEnvoyPatchPolicy: true\n"


def _gp(doc: object, app: str = "spine", gated: tuple[str, ...] = ("spine",)) -> tuple[str, ...]:
    """diagnose_gate_policy over one app's securitypolicy.yaml (the gate is per gated app)."""
    return gatemodel.diagnose_gate_policy({f"apps/{app}/securitypolicy.yaml": doc}, list(gated))


def _green_ctp() -> dict:
    return {
        "apiVersion": "gateway.envoyproxy.io/v1alpha1",
        "kind": "ClientTrafficPolicy",
        "metadata": {"name": "edge", "namespace": "networking"},
        "spec": {
            "targetRefs": [{"kind": "Gateway", "name": "edge"}],
            "clientIPDetection": {
                "xForwardedFor": {"trustedCIDRs": ["10.244.0.0/16"]},
            },
        },
    }


def _green_route(rel: str = "apps/spine/httproute.yaml") -> tuple[str, list[tuple[int, dict]]]:
    """One route's pre-parsed rule mappings — what `routemodel.read` hands the gate (#476)."""
    return (
        rel,
        [(0, {"backendRefs": [{"name": "spine", "port": 8080}]})],
    )


class GateModelInterfaceTest(unittest.TestCase):
    """The deep module's own reach: pure inputs only, no `Snapshot` or `Finding`."""

    PATH = SCRIPTS / "gatemodel.py"

    def test_imports_only_pure_dependencies(self):
        imported = module_imports(self.PATH)
        self.assertEqual(
            imported
            - {
                "__future__",
                "collections",
                "dataclasses",
                "gateclass",
                "hostclass",
                "json",
                "yamlshape",
            },
            set(),
            imported,
        )

    def test_holds_no_finding_and_no_snapshot(self):
        names = module_symbols(self.PATH)
        for forbidden in ("Finding", "Snapshot", "CannotRun", "lintrepo", "checks", "cfmodel", "autheliamodel"):
            self.assertNotIn(forbidden, names)

class GateModelTest(unittest.TestCase):
    def test_green_single_pass_answers_no_diagnostic(self):
        diags = gatemodel.diagnose(
            _gate(),
            ["spine"],
            [_green_route()],
            _green_ctp(),
            security_policy_docs={"apps/spine/securitypolicy.yaml": _green_sp()},
            gateway_security_policy_doc=None,
            envoy_patch_policy_doc=_green_epp(),
            envoy_proxy_doc={"spec": {}},
            envoy_gateway_chart_text=_GREEN_CHART,
        )
        self.assertEqual(diags, (), diags)

    def test_checks_evaluate_builds_hostclasses_once_for_gate(self):
        snap = lintrepo.snapshot(REPO)
        with mock.patch("hostclass.HostClasses", wraps=hostclass.HostClasses) as gate_spy:
            findings, _ = checks.evaluate(snap)
        self.assertEqual(findings, [])
        self.assertEqual(gate_spy.call_count, 1)

    def test_route_class_reports_unclassed_app_missing_row_and_unclassed_pivot(self):
        gate = _gate(
            apps={"spine": {"name": "spine"}},
            pivot={"flux-webhook": {"name": "flux-webhook"}},
            routes={
                "spine": ["spine.example.com"],
                "ghost": ["ghost.example.com"],
                "flux-webhook": ["flux-webhook.example.com"],
            },
        )
        msgs = gatemodel.diagnose_route_class(gate, ["spine", "ghost"])
        self.assertEqual(len(msgs), 3, msgs)
        self.assertIn("apps/ghost has an HTTPRoute", "\n".join(msgs))
        self.assertIn("apps/spine has an HTTPRoute", "\n".join(msgs))
        self.assertIn("Infra Pivot row flux-webhook owns flux-webhook.example.com", "\n".join(msgs))

    def test_gate_policy_missing_and_shape_guards(self):
        missing = gatemodel.diagnose_gate_policy({}, ["spine"])
        self.assertEqual(len(missing), 1, missing)
        self.assertIn("apps/spine/securitypolicy.yaml is missing", missing[0])
        self.assertIn(
            "`metadata` is int",
            _gp({"metadata": 7, "spec": _green_sp()["spec"]})[0],
        )
        self.assertIn(
            "`spec` is int",
            _gp(
                {"kind": "SecurityPolicy", "metadata": {"namespace": "spine"}, "spec": 7}
            )[0],
        )

        bad_targets = _green_sp()
        bad_targets["spec"]["targetRefs"] = [7]
        self.assertIn("`targetRefs[0]` is int", _gp(bad_targets)[0])

        bad_ext = _green_sp()
        bad_ext["spec"]["extAuth"] = 7
        msgs = _gp(bad_ext)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("`extAuth` is int", msgs[0])

        bad_headers = _green_sp()
        bad_headers["spec"]["extAuth"]["failOpen"] = True
        bad_headers["spec"]["extAuth"]["http"]["backendRefs"] = [7]
        bad_headers["spec"]["extAuth"]["headersToExtAuth"] = ["cookie", 7]
        joined = "\n".join(_gp(bad_headers))
        self.assertIn("extAuth.failOpen must be present and false", joined)
        self.assertIn("`extAuth.http.backendRefs[0]` is int", joined)
        self.assertIn("`extAuth.headersToExtAuth[1]` is int", joined)

        # The ADR-0085 shape is refused: the gate is HTTP to VoidAuth now, not gRPC to OPA.
        grpc_shape = _green_sp()
        grpc_shape["spec"]["extAuth"]["grpc"] = {
            "backendRefs": [{"name": "opa", "namespace": "opa", "port": 9191}]
        }
        msgs = _gp(grpc_shape)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("extAuth.grpc is the ADR-0085 shape", msgs[0])

        wrong_backend = _green_sp()
        wrong_backend["spec"]["extAuth"]["http"]["backendRefs"] = [
            {"name": "casdoor", "namespace": "casdoor", "port": 8000}
        ]
        msgs = _gp(wrong_backend)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("must reach voidauth/voidauth:3000", msgs[0])

        wrong_path = _green_sp()
        wrong_path["spec"]["extAuth"]["http"]["path"] = "/api/authz/auth-request"
        msgs = _gp(wrong_path)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("extAuth.http.path must be '/api/authz/forward-auth'", msgs[0])

        missing_trusted = _green_sp()
        missing_trusted["spec"]["extAuth"]["http"]["headersToBackend"] = [
            "Remote-User",
            "Remote-Email",
            "Remote-Name",
        ]
        msgs = _gp(missing_trusted)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("headersToBackend is missing ['Remote-Groups']", msgs[0])

        missing_cookie = _green_sp()
        missing_cookie["spec"]["extAuth"]["headersToExtAuth"] = [
            "authorization",
            "x-forwarded-for",
            "x-forwarded-proto",
        ]
        msgs = _gp(missing_cookie)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("headersToExtAuth is missing 'cookie'", msgs[0])

        # x-id-token is NOT required any more: VoidAuth reads the session cookie itself.
        no_id_token = _green_sp()
        self.assertNotIn("x-id-token", no_id_token["spec"]["extAuth"]["headersToExtAuth"])
        self.assertEqual(_gp(no_id_token), ())

        open_gate = _green_sp()
        open_gate["spec"]["extAuth"]["failOpen"] = True
        msgs = _gp(open_gate)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("extAuth.failOpen must be present and false", msgs[0])

    def test_the_patch_adds_the_two_headers_voidauth_needs(self):
        msgs = gatemodel.diagnose_forwarded_headers_patch(None)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("envoypatchpolicy.yaml is missing", msgs[0])

        wrong_listener = _green_epp()
        wrong_listener["spec"]["jsonPatches"][0]["name"] = "networking/edge/other"
        msgs = gatemodel.diagnose_forwarded_headers_patch(wrong_listener)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("no jsonPatch targets listener", msgs[0])

        wrong_path = _green_epp()
        wrong_path["spec"]["jsonPatches"][0]["operation"]["path"] = "/filter_chains/0"
        msgs = gatemodel.diagnose_forwarded_headers_patch(wrong_path)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("no jsonPatch targets listener", msgs[0])

        replaced = _green_epp()
        replaced["spec"]["jsonPatches"][0]["operation"]["op"] = "replace"
        msgs = gatemodel.diagnose_forwarded_headers_patch(replaced)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("must be `add`", msgs[0])

        wrong_value = _green_epp()
        wrong_value["spec"]["jsonPatches"][0]["operation"]["value"][0]["value"] = "$host$"
        msgs = gatemodel.diagnose_forwarded_headers_patch(wrong_value)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("headers_to_add must carry 'x-forwarded-host' = '%REQ(HOST)%'", msgs[0])

        extra = _green_epp()
        extra["spec"]["jsonPatches"][0]["operation"]["value"].append(
            {"key": "x-forwarded-proto", "value": "%REQ(X-FORWARDED-PROTO)%"}
        )
        msgs = gatemodel.diagnose_forwarded_headers_patch(extra)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("headers_to_add carries ['x-forwarded-proto']", msgs[0])

        no_remove = _green_epp()
        no_remove["spec"]["jsonPatches"] = [
            p_ for p_ in no_remove["spec"]["jsonPatches"]
            if not (p_["operation"]["op"] == "remove")
        ]
        msgs = gatemodel.diagnose_forwarded_headers_patch(no_remove)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("no remove patch for", msgs[0])

        no_override = _green_epp()
        no_override["spec"]["jsonPatches"] = [
            p_ for p_ in no_override["spec"]["jsonPatches"]
            if not (p_["operation"]["op"] == "add" and p_["operation"]["path"].endswith("/path_override"))
        ]
        msgs = gatemodel.diagnose_forwarded_headers_patch(no_override)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("path_override", msgs[0])

        self.assertEqual(gatemodel.diagnose_forwarded_headers_patch(_green_epp()), ())

    def test_the_gate_is_per_gated_route(self):
        # a Gateway-scoped extAuth asks every route; VoidAuth's ProxyAuth has no bypass.
        gw = gatemodel.diagnose_gate_policy(
            {"apps/spine/securitypolicy.yaml": _green_sp()},
            ["spine"],
            gateway_doc=_green_sp(),
        )
        self.assertEqual(len(gw), 1, gw)
        self.assertIn("Gateway-scoped SecurityPolicy with an extAuth block", gw[0])

        # a gated row with no policy is a dark name
        missing = gatemodel.diagnose_gate_policy({}, ["spine"])
        self.assertEqual(len(missing), 1, missing)
        self.assertIn("apps/spine/securitypolicy.yaml is missing", missing[0])

        # a non-gated app carrying extAuth breaks its own clients and shifts the patch indices
        non_gated = gatemodel.diagnose_gate_policy(
            {"apps/spine/securitypolicy.yaml": _green_sp(), "apps/other/securitypolicy.yaml": _green_sp()},
            ["spine"],
        )
        self.assertEqual(len(non_gated), 1, non_gated)
        self.assertIn("apps/other/securitypolicy.yaml: carries an extAuth block but the row is not `gated`", non_gated[0])

        green = gatemodel.diagnose_gate_policy(
            {"apps/spine/securitypolicy.yaml": _green_sp()}, ["spine"]
        )
        self.assertEqual(green, ())

        # the patch must carry one entry per gated filter: with 2 gated apps index 1 is required
        epp = _green_epp()
        msgs = gatemodel.diagnose_forwarded_headers_patch(epp, gated_count=2)
        self.assertEqual(len(msgs), 3, msgs)
        joined = "\n".join(msgs)
        self.assertIn("filter index 1", joined)
        self.assertIn("headers_to_add", joined)
        self.assertIn("path_override", joined)

    def test_the_patch_switch_must_be_on(self):
        off = gatemodel.diagnose_patch_switch(
            "config:\n  envoyGateway:\n    extensionApis:\n      enableEnvoyPatchPolicy: false\n"
        )
        self.assertTrue(isinstance(off, tuple) and len(off) == 1, off)
        self.assertIn("enableEnvoyPatchPolicy must be true", off[0])

        self.assertEqual(gatemodel.diagnose_patch_switch(_GREEN_CHART), ())

        self.assertEqual(gatemodel.diagnose_patch_switch(), ())

    def test_retired_route_filters_flags_legacy_filter_and_bad_shapes(self):
        route_rules = [
            (
                "apps/a/httproute.yaml",
                [(0, {"filters": [{"extensionRef": {"name": "authelia-forward-auth"}}]})],
            ),
            ("apps/b/httproute.yaml", [(0, {"filters": [7]})]),
            ("apps/c/httproute.yaml", []),
        ]
        msgs = gatemodel.diagnose_retired_route_filters(route_rules)
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("apps/b/httproute.yaml: `spec.rules[0].filters[0]` is int", msgs[0])
        self.assertIn("apps/a/httproute.yaml still mounts the retired per-route authelia-forward-auth filter", msgs[1])

    def test_ext_auth_source_ctp_guards(self):
        msgs = gatemodel.diagnose_ext_auth_source(None)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("clienttrafficpolicy.yaml is missing", msgs[0])

        bad_ctp = {
            "kind": "ClientTrafficPolicy",
            "metadata": {"name": "edge", "namespace": "networking"},
            "spec": {
                "targetRefs": [{"kind": "Gateway", "name": "other"}],
                "clientIPDetection": {
                    "xForwardedFor": {
                        "numTrustedHops": 1,
                        "trustedCIDRs": [],
                    }
                },
            },
        }
        ctp_msgs = "\n".join(gatemodel.diagnose_ext_auth_source(bad_ctp))
        self.assertIn("targetRefs must name Gateway `edge`", ctp_msgs)
        self.assertIn("numTrustedHops is set", ctp_msgs)
        self.assertIn("trustedCIDRs is empty or absent", ctp_msgs)

        non_list_ctp = _green_ctp()
        non_list_ctp["spec"]["clientIPDetection"]["xForwardedFor"]["trustedCIDRs"] = 7
        non_list_msgs = gatemodel.diagnose_ext_auth_source(non_list_ctp)
        self.assertEqual(len(non_list_msgs), 1, non_list_msgs)
        self.assertIn("`spec.clientIPDetection.xForwardedFor.trustedCIDRs` is int", non_list_msgs[0])

        unknown_net = _green_ctp()
        unknown_net["spec"]["clientIPDetection"]["xForwardedFor"]["trustedCIDRs"] = [
            "10.42.0.0/16",
            "0.0.0.0/0",
        ]
        net_msgs = "\n".join(gatemodel.diagnose_ext_auth_source(unknown_net))
        self.assertIn("10.42.0.0/16, which is not a network this cluster has", net_msgs)
        self.assertIn("uses 0.0.0.0/0", net_msgs)


class TotalTest(unittest.TestCase):
    """The lint's contract at the module that has to honour it: no traceback, ever."""

    def test_every_broken_shape_answers_a_diagnostic_list(self):
        for doc in (None, 7, {}, {"spec": 7}, {"metadata": 7, "spec": {}}, {"spec": {"extAuth": 7}}):
            self.assertIsInstance(gatemodel.diagnose_forwarded_headers_patch(doc), tuple)
            self.assertIsInstance(gatemodel.diagnose_ext_auth_source(doc), tuple)
            self.assertIsInstance(_gp(doc), tuple)
            self.assertIsInstance(gatemodel.diagnose_patch_switch(doc), tuple)


if __name__ == "__main__":
    unittest.main()
