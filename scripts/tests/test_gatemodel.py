#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The Gate Model's contract (`scripts/gatemodel.py`): pure inputs in, diagnostics out.

SEAM — `gatemodel.diagnose(...)` and its per-check pure entry points over `HostClasses`,
`AutheliaModel`, `HTTPRoute` docs, `SecurityPolicy`, and `ClientTrafficPolicy` without
`FixtureTree` or `Snapshot`.

Usage: uv run --script scripts/tests/test_gatemodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import autheliamodel  # noqa: E402
import gatemodel  # noqa: E402
import hostclass  # noqa: E402

VALID_DIGEST = "$pbkdf2-sha512$310000$" + ("A" * 22) + "$" + ("B" * 86)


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


def _authelia_cm(config_yaml: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "authelia-config", "namespace": "authelia"},
        "data": {"configuration.yml": config_yaml},
    }


def _green_config_yaml(*, extra_rules: str = "", extra_top: str = "") -> str:
    return (
        f"{extra_top}"
        "access_control:\n"
        "  default_policy: deny\n"
        "  rules:\n"
        f"{extra_rules}"
        "    - domain:\n"
        "        - 'spine.example.com'\n"
        "        - 'flux-webhook.example.com'\n"
        "      policy: 'bypass'\n"
    )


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
                ],
                "http": {
                    "path": "/api/authz/ext-authz/",
                    "backendRefs": [{"name": "authelia", "port": 9091}],
                    "headersToBackend": [
                        "remote-user",
                        "remote-groups",
                        "remote-email",
                        "remote-name",
                    ],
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


class GateModelTest(unittest.TestCase):
    def test_green_single_pass_reads_authelia_model_once(self):
        gate = _gate()
        cm = _authelia_cm(
            _green_config_yaml(
                extra_top=(
                    "identity_providers:\n"
                    "  oidc:\n"
                    "    clients:\n"
                    "      - client_id: grafana\n"
                    f"        client_secret: '{VALID_DIGEST}'\n"
                )
            )
        )
        with mock.patch("gatemodel.autheliamodel.read", wraps=autheliamodel.read) as read_spy:
            diags = gatemodel.diagnose(
                gate,
                ["spine"],
                cm,
                [_green_route()],
                _green_sp(),
                _green_ctp(),
            )
        self.assertEqual(diags, ())
        self.assertEqual(read_spy.call_count, 1)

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

    def test_authelia_oidc_checks_shape_alphabet_and_decoded_lengths(self):
        bad_alpha = "$pbkdf2-sha512$310000$" + ("A" * 21) + "+$" + ("B" * 86)
        bad_len = "$pbkdf2-sha512$310000$" + ("A" * 10) + "$" + ("B" * 86)
        cfg = _green_config_yaml(
            extra_top=(
                "identity_providers:\n"
                "  oidc:\n"
                "    clients:\n"
                "      - client_id: plain\n"
                "        client_secret: 'not-a-digest'\n"
                "      - client_id: badfmt\n"
                "        client_secret: '$pbkdf2-sha256$1$aa$bb'\n"
                "      - client_id: badalpha\n"
                f"        client_secret: '{bad_alpha}'\n"
                "      - client_id: badlen\n"
                f"        client_secret: '{bad_len}'\n"
            )
        )
        model = gatemodel.read_authelia_configmap(_authelia_cm(cfg))
        msgs = gatemodel.diagnose_authelia_oidc(model)
        self.assertEqual(len(msgs), 4, msgs)
        self.assertIn("not a $pbkdf2-$ digest", msgs[0])
        self.assertIn("is not $pbkdf2-sha512$<iter>$<salt>$<key>", msgs[1])
        self.assertIn("crypt(3) base64 alphabet", msgs[2])
        self.assertIn("expected the 16B encoding", msgs[3])

        unreadable = gatemodel.read_authelia_configmap(_authelia_cm("identity_providers: 7\naccess_control:\n  rules: []\n"))
        oidc_msgs = gatemodel.diagnose_authelia_oidc(unreadable)
        self.assertEqual(len(oidc_msgs), 1, oidc_msgs)
        self.assertIn("`identity_providers` is not the mapping or list", oidc_msgs[0])

    def test_gate_bypass_handles_unreadable_table_shadowing_causes_and_strays(self):
        # Unreadable table suppresses per-host noise
        bad_table = gatemodel.read_authelia_configmap({"data": 7})
        msgs = gatemodel.diagnose_gate_bypass(_gate(), bad_table)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("empty or absent", msgs[0])

        # Non-mapping rule + unenumerable wildcard + shadowed + missing + stray shapes
        cfg = (
            "access_control:\n"
            "  default_policy: deny\n"
            "  rules:\n"
            "    - 7\n"
            "    - domain: 'spine.example.com'\n"
            "      policy: 'one_factor'\n"
            "    - domain: 'spine.example.com'\n"
            "      policy: 'bypass'\n"
            "    - domain: ['gated.example.com', 'ghost.example.com', 'unclassed.example.com', 'typo.example.com', 'pivot-unclassed.example.com', 'orphan.example.com']\n"
            "      policy: 'bypass'\n"
        )
        gate = _gate(
            apps={
                "spine": {"name": "spine", "edge": "sso"},
                "gated": {"name": "gated", "edge": "gated"},
                "unclassed": {"name": "unclassed"},
                "typo": {"name": "typo", "edge": "bogus"},
            },
            pivot={"pivot-unclassed": {"name": "pivot-unclassed"}},
            routes={
                "spine": ["spine.example.com"],
                "gated": ["gated.example.com"],
                "unclassed": ["unclassed.example.com"],
                "typo": ["typo.example.com"],
                "pivot-unclassed": ["pivot-unclassed.example.com"],
                "ghost": ["ghost.example.com"],
            },
        )
        model = gatemodel.read_authelia_configmap(_authelia_cm(cfg))
        msgs = gatemodel.diagnose_gate_bypass(gate, model)
        joined = "\n".join(msgs)
        self.assertIn("`access_control.rules` #1 is not a mapping", joined)
        self.assertIn("A bypass rule at #3 does name it, but rule #2 matches first", joined)
        self.assertIn("authelia bypasses gated.example.com", joined)
        self.assertIn("authelia bypasses ghost.example.com but ghost has no row", joined)
        self.assertIn("authelia bypasses orphan.example.com but no row in either ResourceSet", joined)
        self.assertIn("its row (unclassed) declares no `edge:`", joined)
        self.assertIn("declares edge: 'bogus'", joined)
        self.assertNotIn("pivot-unclassed.example.com", joined)

    def test_gate_bypass_wildcard_declines_missing_side_and_multi_cause_splits(self):
        cfg_wild = (
            "access_control:\n"
            "  default_policy: deny\n"
            "  rules:\n"
            "    - domain: 'spine.example.com'\n"
            "      policy: 'one_factor'\n"
            "    - domain: '*.example.com'\n"
            "      policy: 'bypass'\n"
        )
        msgs = gatemodel.diagnose_gate_bypass(_gate(), gatemodel.read_authelia_configmap(_authelia_cm(cfg_wild)))
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("cannot be enumerated", msgs[0])
        self.assertTrue(msgs[1].startswith("cannot judge flux-webhook.example.com:"), msgs[1])

        cfg_two = (
            "access_control:\n"
            "  default_policy: deny\n"
            "  rules:\n"
            "    - domain_regex: '^grafana'\n"
            "      networks: 7\n"
            "      domain: 'spine.example.com'\n"
            "      policy: 'bypass'\n"
        )
        msgs_two = gatemodel.diagnose_gate_bypass(_gate(), gatemodel.read_authelia_configmap(_authelia_cm(cfg_two)))
        judged = [m for m in msgs_two if m.startswith("cannot judge spine.example.com:")]
        self.assertEqual(len(judged), 2, judged)

        cfg_scoped = (
            "access_control:\n"
            "  default_policy: deny\n"
            "  rules:\n"
            "    - domain: 'spine.example.com'\n"
            "      networks: ['10.244.0.0/16']\n"
            "      policy: 'bypass'\n"
        )
        msgs_scoped = gatemodel.diagnose_gate_bypass(
            _gate(pivot={}, routes={"spine": ["spine.example.com"]}),
            gatemodel.read_authelia_configmap(_authelia_cm(cfg_scoped)),
        )
        self.assertEqual(len(msgs_scoped), 1, msgs_scoped)
        self.assertIn("scoped to ['10.244.0.0/16']", msgs_scoped[0])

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
        bad_headers["spec"]["extAuth"]["http"]["path"] = "/wrong"
        bad_headers["spec"]["extAuth"]["http"]["backendRefs"] = [7]
        bad_headers["spec"]["extAuth"]["headersToExtAuth"] = ["cookie", 7]
        bad_headers["spec"]["extAuth"]["http"]["headersToBackend"] = ["remote-user"]
        joined = "\n".join(gatemodel.diagnose_gate_policy(bad_headers))
        self.assertIn("extAuth.failOpen must be present and false", joined)
        self.assertIn("extAuth.http.path is '/wrong'", joined)
        self.assertIn("`extAuth.http.backendRefs[0]` is int", joined)
        self.assertIn("`extAuth.headersToExtAuth[1]` is int", joined)
        self.assertIn("headersToBackend is missing 'remote-groups'", joined)

    def test_retired_route_filters_flags_legacy_filter_and_bad_shapes(self):
        """The input is `RouteDoc.rule_mappings` (#476) — already parsed, index included.

        `apps/c` states a `spec` that is not a mapping: that document has no rule mappings,
        so it arrives as an empty list and check 12 owns the sentence about it.
        """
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

    def test_ext_auth_source_rules_networks_and_ctp_guards(self):
        cfg = (
            "access_control:\n"
            "  default_policy: deny\n"
            "  rules:\n"
            "    - 7\n"
            "    - domain: 'ghost.example.com'\n"
            "      policy: 'bypass'\n"
            "    - networks: 7\n"
            "      policy: 'one_factor'\n"
            "    - networks: ['10.42.0.0/16', '0.0.0.0/0']\n"
            "      policy: 'one_factor'\n"
        )
        model = gatemodel.read_authelia_configmap(_authelia_cm(cfg))
        msgs = gatemodel.diagnose_ext_auth_source(_gate(), model, None)
        joined = "\n".join(msgs)
        self.assertIn("ghost.example.com, which no HTTPRoute serves", joined)
        self.assertIn("`networks:` is int", joined)
        self.assertIn("scopes a policy to ['10.42.0.0/16', '0.0.0.0/0'] but names no literal `domain`", joined)
        self.assertIn("10.42.0.0/16, which is not a network this cluster has", joined)
        self.assertIn("uses 0.0.0.0/0", joined)
        self.assertIn("clienttrafficpolicy.yaml is missing", joined)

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
        ctp_msgs = "\n".join(
            gatemodel.diagnose_ext_auth_source(
                _gate(),
                gatemodel.read_authelia_configmap(_authelia_cm(_green_config_yaml())),
                bad_ctp,
            )
        )
        self.assertIn("targetRefs must name Gateway `edge`", ctp_msgs)
        self.assertIn("numTrustedHops is set", ctp_msgs)
        self.assertIn("trustedCIDRs is empty or absent", ctp_msgs)

        non_list_ctp = _green_ctp()
        non_list_ctp["spec"]["clientIPDetection"]["xForwardedFor"]["trustedCIDRs"] = 7
        non_list_msgs = gatemodel.diagnose_ext_auth_source(
            _gate(),
            gatemodel.read_authelia_configmap(_authelia_cm(_green_config_yaml())),
            non_list_ctp,
        )
        self.assertEqual(len(non_list_msgs), 1, non_list_msgs)
        self.assertIn("`spec.clientIPDetection.xForwardedFor.trustedCIDRs` is int", non_list_msgs[0])


if __name__ == "__main__":
    unittest.main()
