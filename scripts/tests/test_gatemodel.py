"""The Gate Model's contract (`scripts/gatemodel.py`): pure inputs in, diagnostics out.

SEAM — `gatemodel.diagnose(...)` and the per-check pure entry points over `HostClasses`,
`HTTPRoute` docs, `SecurityPolicy`, `ClientTrafficPolicy` and the OPA hosts table, without
`FixtureTree` or `Snapshot`. (The Casdoor Site/Application/Permission readers retired with
Casdoor on 2026-12-16.)

Usage: uv run scripts/tests/test_gatemodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import json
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
        apps if apps is not None else {"spine": {"name": "spine", "edge": "sso"}},
        pivot if pivot is not None else {"flux-webhook": {"name": "flux-webhook", "edge": "machine"}},
        routes
        if routes is not None
        else {"spine": ["spine.example.com"], "flux-webhook": ["flux-webhook.example.com"]},
    )


# The Rego's two load-bearing mentions (ADR-0085 D6): check 4c asserts the policy READS the
# table's `groups`, so every fixture ConfigMap carries a stub that names both sides. It is a
# mention check, not an evaluation — these tests never run OPA.
REGO_GROUPS = (
    "package envoy.authz\n"
    "permitted if { row.class == \"bypass\" }\n"
    "permitted if { row.class == \"gated\"; some g in row.groups; some held in claims.groups; g == held }\n"
)


def _hosts_cm(rows: dict[str, str], *, groups: list[str] | None = None) -> dict:
    """The OPA policy ConfigMap with a hosts table (host -> "gated" | "bypass")."""
    hosts = {}
    for host, klass in rows.items():
        entry: dict = {"class": klass}
        if klass == "gated":
            entry["paths"] = []
            entry["groups"] = ["friends"] if groups is None else groups
        hosts[host] = entry
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "opa-policy", "namespace": "opa"},
        "data": {"policy.rego": REGO_GROUPS, "hosts.json": json.dumps({"hosts": hosts})},
    }


def _green_sp() -> dict:
    return {
        "apiVersion": "gateway.envoyproxy.io/v1alpha1",
        "kind": "SecurityPolicy",
        "metadata": {"name": "edge", "namespace": "networking"},
        "spec": {
            "targetRefs": [{"kind": "Gateway", "name": "edge"}],
            "extAuth": {
                "failOpen": False,
                "headersToExtAuth": [
                    "cookie",
                    "authorization",
                    "x-forwarded-for",
                    "x-forwarded-proto",
                    "x-id-token",
                ],
                "grpc": {
                    "backendRefs": [{"name": "opa", "namespace": "opa", "port": 9191}],
                },
            },
        },
    }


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
            _green_sp(),
            _green_ctp(),
            opa_table_doc=_hosts_cm({"spine.example.com": "bypass", "flux-webhook.example.com": "bypass"}),
            envoy_proxy_doc={
                "spec": {"filterOrder": [{"name": "envoy.filters.http.oauth2", "before": "envoy.filters.http.ext_authz"}]}
            },
            gated_policies={},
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
        self.assertEqual(
            gatemodel.diagnose_gate_policy(None),
            ("infrastructure/edge/securitypolicy.yaml is missing — nothing gates the edge",),
        )
        self.assertIn(
            "`metadata` is int",
            gatemodel.diagnose_gate_policy({"metadata": 7, "spec": _green_sp()["spec"]})[0],
        )
        self.assertIn(
            "`spec` is int",
            gatemodel.diagnose_gate_policy({"kind": "SecurityPolicy", "metadata": {"namespace": "networking"}, "spec": 7})[0],
        )

        bad_targets = _green_sp()
        bad_targets["spec"]["targetRefs"] = [7]
        self.assertIn("`targetRefs[0]` is int", gatemodel.diagnose_gate_policy(bad_targets)[0])

        bad_ext = _green_sp()
        bad_ext["spec"]["extAuth"] = 7
        msgs = gatemodel.diagnose_gate_policy(bad_ext)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("`extAuth` is int", msgs[0])

        bad_headers = _green_sp()
        bad_headers["spec"]["extAuth"]["failOpen"] = True
        bad_headers["spec"]["extAuth"]["grpc"]["backendRefs"] = [7]
        bad_headers["spec"]["extAuth"]["headersToExtAuth"] = ["cookie", 7]
        joined = "\n".join(gatemodel.diagnose_gate_policy(bad_headers))
        self.assertIn("extAuth.failOpen must be present and false", joined)
        self.assertIn("`extAuth.grpc.backendRefs[0]` is int", joined)
        self.assertIn("`extAuth.headersToExtAuth[1]` is int", joined)

        wrong_backend = _green_sp()
        wrong_backend["spec"]["extAuth"]["grpc"]["backendRefs"] = [
            {"name": "casdoor", "namespace": "casdoor", "port": 8000}
        ]
        wrong_backend["spec"]["extAuth"]["headersToExtAuth"] = ["cookie"]
        joined = "\n".join(gatemodel.diagnose_gate_policy(wrong_backend))
        self.assertIn("must reach opa/opa:9191", joined)
        self.assertIn("missing 'x-id-token'", joined)

        old_shape = _green_sp()
        old_shape["spec"]["extAuth"]["http"] = {"path": "/api/forward-auth"}
        self.assertIn(
            "extAuth.http is the pre-ADR-0085 shape",
            "\n".join(gatemodel.diagnose_gate_policy(old_shape)),
        )

    def test_hosts_table_against_the_registry_edge_column(self):
        gate = _gate(
            apps={
                "spine": {"name": "spine", "edge": "sso"},
                "lounge": {"name": "lounge", "edge": "gated", "gateGroups": ["friends"]},
            },
            pivot={},
            routes={"spine": ["spine.example.com"], "lounge": ["lounge.example.com"]},
        )
        good = _hosts_cm({"spine.example.com": "bypass", "lounge.example.com": "gated"})
        self.assertEqual(gatemodel.diagnose_hosts_table(gate, good), ())

        missing = _hosts_cm({"spine.example.com": "bypass"})
        msgs = gatemodel.diagnose_hosts_table(gate, missing)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("no row for lounge.example.com", msgs[0])
        self.assertIn("fail-closed", msgs[0])

        wrong_class = _hosts_cm({"spine.example.com": "gated", "lounge.example.com": "gated"})
        msgs = gatemodel.diagnose_hosts_table(gate, wrong_class)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("spine.example.com is class sso", msgs[0])
        self.assertIn("not 'bypass'", msgs[0])

        stray = _hosts_cm(
            {"spine.example.com": "bypass", "lounge.example.com": "gated", "ghost.example.com": "bypass"}
        )
        msgs = gatemodel.diagnose_hosts_table(gate, stray)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("ghost.example.com, which no HTTPRoute serves", msgs[0])

        self.assertIn("is missing", gatemodel.diagnose_hosts_table(gate, None)[0])
        self.assertIn("does not parse", gatemodel.diagnose_hosts_table(gate, {"data": {"hosts.json": "{"}})[0])

    def test_the_admission_is_a_group_list_on_both_sides(self):
        """ADR-0085 D6: a gated row admits GROUPS, and the registry row declares the same list.

        The hole this closes is the one the rule before it left open: `claims` alone admits
        any account that can sign in, and Rauthy's self-service registration means that is a
        stranger with a new password.
        """
        gate = _gate(
            apps={"lounge": {"name": "lounge", "edge": "gated", "gateGroups": ["friends"]}},
            pivot={},
            routes={"lounge": ["lounge.example.com"]},
        )
        self.assertEqual(gatemodel.diagnose_hosts_table(gate, _hosts_cm({"lounge.example.com": "gated"})), ())

        # A gated row with no `groups`: the Rego rule is undefined and nobody can enter.
        no_groups = _hosts_cm({"lounge.example.com": "gated"})
        no_groups["data"]["hosts.json"] = json.dumps(
            {"hosts": {"lounge.example.com": {"class": "gated", "paths": []}}}
        )
        msgs = gatemodel.diagnose_hosts_table(gate, no_groups)
        # Two: the missing key, and the drift it leaves against the row's declaration.
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("`hosts[\'lounge.example.com\'].groups` is None", msgs[0])
        self.assertIn("self-registered", msgs[0])

        # An EMPTY list is the hole itself, refused at the table rather than trusted.
        empty = _hosts_cm({"lounge.example.com": "gated"}, groups=[])
        msgs = gatemodel.diagnose_hosts_table(gate, empty)
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("NON-EMPTY list", msgs[0])

        # The table and the row disagree: OPA enforces one list, a reviewer agreed to another.
        drifted = _hosts_cm({"lounge.example.com": "gated"}, groups=["admins"])
        msgs = gatemodel.diagnose_hosts_table(gate, drifted)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("admits groups ['admins'] but its registry row declares gateGroups ['friends']", msgs[0])

        # A `bypass` row asking for groups names a condition nothing reads (the class still
        # has to agree, so the fixture row stays `gated`-shaped apart from the key).
        bypass_groups = _hosts_cm({"lounge.example.com": "gated"})
        bypass_groups["data"]["hosts.json"] = json.dumps(
            {"hosts": {"lounge.example.com": {"class": "bypass", "groups": ["friends"]}}}
        )
        msgs = gatemodel.diagnose_hosts_table(gate, bypass_groups)
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("is a `bypass` row and carries `groups`", msgs[0])
        self.assertIn("is class gated but its row says 'bypass'", msgs[1])

        # A row with no `gateGroups` at all versus a table that has one.
        unadmitted = _gate(
            apps={"lounge": {"name": "lounge", "edge": "gated"}},
            pivot={},
            routes={"lounge": ["lounge.example.com"]},
        )
        msgs = gatemodel.diagnose_hosts_table(unadmitted, _hosts_cm({"lounge.example.com": "gated"}))
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("declares gateGroups []", msgs[0])

    def test_the_rego_must_read_the_table_groups(self):
        """A `groups` list nothing reads is a gate that admits everyone, stated in data."""
        gate = _gate(
            apps={"lounge": {"name": "lounge", "edge": "gated", "gateGroups": ["friends"]}},
            pivot={},
            routes={"lounge": ["lounge.example.com"]},
        )
        doc = _hosts_cm({"lounge.example.com": "gated"})
        doc["data"]["policy.rego"] = "package envoy.authz\npermitted if { row.class == \"gated\"; claims }\n"
        msgs = gatemodel.diagnose_hosts_table(gate, doc)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("never reads row.groups and claims.groups", msgs[0])
        self.assertIn("decorative", msgs[0])

        del doc["data"]["policy.rego"]
        msgs = gatemodel.diagnose_hosts_table(gate, doc)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("`data['policy.rego']` is empty or absent", msgs[0])

    def test_the_jwks_request_uses_keys_this_opa_accepts(self):
        """The defect that made the gate 403 for everyone: `cache_duration` is not a v1 key.

        Measured 2026-12-16 against opa 1.23.2 — `http.send` answers
        `eval_type_error: … invalid request parameters(s): {"cache_duration"}` with
        `status_code: 0`, and the policy's `raise_error: false` swallows it, so the JWKS never
        loads and every gated host denies. A mention check, like the group one.
        """
        gate = _gate(
            apps={"lounge": {"name": "lounge", "edge": "gated", "gateGroups": ["admins"]}},
            pivot={},
            routes={"lounge": ["lounge.example.com"]},
        )
        doc = _hosts_cm({"lounge.example.com": "gated"}, groups=["admins"])

        # Both keys wrong at once: the v0 name, and `force_cache` with no duration.
        doc["data"]["policy.rego"] = (
            'package envoy.authz\n'
            'jwks := body if { r := http.send({"url": u, "cache": true, "force_cache": true, '
            '"cache_duration": "300s", "raise_error": false}); body := r.body }\n'
            'permitted if { some g in row.groups; some h in claims.groups; g == h }\n'
        )
        msgs = gatemodel.diagnose_hosts_table(gate, doc)
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn('passes `"cache_duration"` to http.send', msgs[0])
        self.assertIn("403 to everybody", msgs[0])
        self.assertIn("'force_cache' set but 'force_cache_duration_seconds'", msgs[1])

        doc["data"]["policy.rego"] = (
            'package envoy.authz\n'
            'jwks := body if { r := http.send({"url": u, "force_cache": true, "raise_error": false}); body := r.body }\n'
            'permitted if { some g in row.groups; some h in claims.groups; g == h }\n'
        )
        msgs = gatemodel.diagnose_hosts_table(gate, doc)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("'force_cache' set but 'force_cache_duration_seconds'", msgs[0])

        doc["data"]["policy.rego"] = (
            'package envoy.authz\n'
            'jwks := body if { r := http.send({"url": u, "force_cache": true, '
            '"force_cache_duration_seconds": 300, "raise_error": false}); body := r.body }\n'
            'permitted if { some g in row.groups; some h in claims.groups; g == h }\n'
        )
        self.assertEqual(gatemodel.diagnose_hosts_table(gate, doc), ())

    def test_filter_order_put_oauth2_before_ext_authz(self):
        good = {"spec": {"filterOrder": [{"name": "envoy.filters.http.oauth2", "before": "envoy.filters.http.ext_authz"}]}}
        self.assertEqual(gatemodel.diagnose_filter_order(good), ())
        missing = {"spec": {}}
        msgs = gatemodel.diagnose_filter_order(missing)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("spec.filterOrder must place envoy.filters.http.oauth2 before", msgs[0])
        self.assertIn("is missing", gatemodel.diagnose_filter_order(None)[0])

    def test_gated_policy_needs_oidc_and_the_same_ext_auth(self):
        gate = _gate(
            apps={"lounge": {"name": "lounge", "edge": "gated", "gateGroups": ["friends"]}},
            pivot={},
            routes={"lounge": ["lounge.example.com"]},
        )
        ext = _green_sp()["spec"]["extAuth"]

        def policy(**oidc_over):
            oidc = {
                "provider": {"issuer": "https://idm.example.com/auth/v1/"},
                "forwardIDToken": {"header": "x-id-token"},
                "cookieDomain": "example.com",
                "clientSecret": {"name": "edge-oidc-client"},
            }
            oidc.update(oidc_over)
            return {
                "spec": {
                    "targetRefs": [{"kind": "HTTPRoute", "name": "lounge"}],
                    "extAuth": ext,
                    "oidc": oidc,
                }
            }

        self.assertEqual(
            gatemodel.diagnose_gated_policies(gate, ["lounge"], {"lounge": policy()}, gateway_ext_auth=ext), ()
        )
        msgs = gatemodel.diagnose_gated_policies(gate, ["lounge"], {}, gateway_ext_auth=ext)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("apps/lounge/securitypolicy.yaml is missing", msgs[0])

        broken = policy(forwardIDToken={"header": "x-other"}, cookieDomain="")
        joined = "\n".join(
            gatemodel.diagnose_gated_policies(gate, ["lounge"], {"lounge": broken}, gateway_ext_auth=ext)
        )
        self.assertIn("oidc.forwardIDToken.header must be 'x-id-token'", joined)
        self.assertIn("oidc.cookieDomain is unset", joined)

        other_ext = dict(ext, failOpen=True)
        drifted = policy()
        drifted["spec"]["extAuth"] = other_ext
        self.assertIn(
            "the route-level extAuth block differs",
            "\n".join(
                gatemodel.diagnose_gated_policies(gate, ["lounge"], {"lounge": drifted}, gateway_ext_auth=ext)
            ),
        )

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
        for doc in (None, 7, {}, {"data": 7}, {"data": {"hosts.json": "{"}}, {"data": {"hosts.json": "[]"}}):
            self.assertIsInstance(gatemodel.diagnose_hosts_table(_gate(), doc), tuple)
            self.assertIsInstance(gatemodel.diagnose_ext_auth_source(doc), tuple)
            self.assertIsInstance(gatemodel.diagnose_filter_order(doc), tuple)
            self.assertIsInstance(gatemodel.diagnose_gate_policy(doc), tuple)


if __name__ == "__main__":
    unittest.main()
