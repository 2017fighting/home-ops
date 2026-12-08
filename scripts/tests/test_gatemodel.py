"""The Gate Model's contract (`scripts/gatemodel.py`): pure inputs in, diagnostics out.

SEAM — `gatemodel.diagnose(...)`, `gatemodel.read_authelia(...)`, and the per-check pure
entry points over `HostClasses`, `AutheliaModel`, `HTTPRoute` docs, `SecurityPolicy`, and
`ClientTrafficPolicy` without `FixtureTree` or `Snapshot`.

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

VALID_DIGEST = "$pbkdf2-sha512$310000$" + ("A" * 22) + "$" + ("B" * 86)

GREEN = """\
---
access_control:
  default_policy: 'deny'
  rules:
    - domain:
        - 'authelia.example.com'
        - 'grafana.example.com'
      policy: 'bypass'
    - domain_regex: '^.*\\.raenzo\\.com$'
      subject: 'user:zhao'
      policy: 'one_factor'
identity_providers:
  oidc:
    claims_policies:
      grafana:
        id_token: ['groups', 'email']
    clients:
      - client_id: 'grafana'
        client_secret: '$pbkdf2-sha512$310000$yNYANulWf/skkJoAYJo6Hw$orgCEdA/6tkkWqcbre3/E13C.b7nlc7hYZFc.EW0qAKTcuUjiUvXhFUhEV2VIOC729i47hMTCg0XSX5CrF4jsw'
        claims_policy: 'grafana'
"""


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
        "  default_policy: 'deny'\n"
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
                "enum",
                "gateclass",
                "hostclass",
                "yaml",
                "yamlio",
                "yamlshape",
            },
            set(),
        )

    def test_holds_no_finding_and_no_snapshot(self):
        names = module_symbols(self.PATH)
        for forbidden in ("Finding", "Snapshot", "CannotRun", "lintrepo", "checks", "cfmodel", "autheliamodel"):
            self.assertNotIn(forbidden, names)

    def test_entry_point_read_authelia_answers_equal_models_for_same_text(self):
        self.assertIsInstance(gatemodel.read_authelia(GREEN), gatemodel.AutheliaModel)
        self.assertIsInstance(gatemodel.read_authelia(""), gatemodel.AutheliaModel)
        self.assertEqual(gatemodel.read_authelia(GREEN), gatemodel.read_authelia(GREEN))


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
        with mock.patch("gatemodel.read_authelia", wraps=gatemodel.read_authelia) as read_spy:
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

    def test_checks_evaluate_parses_authelia_and_builds_hostclasses_once_for_gate(self):
        snap = lintrepo.snapshot(REPO)
        with (
            mock.patch("gatemodel.read_authelia", wraps=gatemodel.read_authelia) as read_spy,
            mock.patch("hostclass.HostClasses", wraps=hostclass.HostClasses) as gate_spy,
        ):
            findings, _ = checks.evaluate(snap)
        self.assertEqual(findings, [])
        self.assertEqual(read_spy.call_count, 1)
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
        bad_table = gatemodel.read_authelia_configmap({"data": 7})
        msgs = gatemodel.diagnose_gate_bypass(_gate(), bad_table)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("empty or absent", msgs[0])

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

    def test_gate_bypass_machine_hop_is_declared_compared_and_undeclared(self):
        """ADR-0061: a path-scoped exemption is only legal where a row declares it."""
        hop_rule = (
            "    - domain: 'piswitch.example.com'\n"
            "      policy: 'bypass'\n"
            "      resources: ['^/ext$']\n"
        )

        def model(*rules: str) -> gatemodel.AutheliaModel:
            text = "access_control:\n  default_policy: deny\n  rules:\n" + "".join(rules)
            return gatemodel.read_authelia_configmap(_authelia_cm(text))

        hop = model(hop_rule)

        def gate(rows: dict[str, dict], routes: dict[str, list[str]]) -> hostclass.HostClasses:
            return hostclass.HostClasses(rows, {}, routes)

        declared = {"piswitch": {"name": "piswitch", "edge": "gated", "machinePaths": ["/ext"]}}
        routes = {"piswitch": ["piswitch.example.com"]}
        self.assertEqual(gatemodel.diagnose_gate_bypass(gate(declared, routes), hop), ())

        undeclared = {"piswitch": {"name": "piswitch", "edge": "gated"}}
        msgs = gatemodel.diagnose_gate_bypass(gate(undeclared, routes), hop)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("declares no `machinePaths`", msgs[0])

        wrong = {"piswitch": {"name": "piswitch", "edge": "gated", "machinePaths": ["/admin"]}}
        msgs = gatemodel.diagnose_gate_bypass(gate(wrong, routes), hop)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("must name the SAME paths", msgs[0])

        # No rule at all: the extension hop would be challenged, and nothing says so.
        quiet = model("    - domain: 'elsewhere.example.com'\n      policy: 'one_factor'\n")
        msgs = gatemodel.diagnose_gate_bypass(gate(declared, routes), quiet)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("has no path-scoped `bypass` rule", msgs[0])

        # A hop on a hostname no row owns: an exemption nobody declared.
        msgs = gatemodel.diagnose_gate_bypass(gate({}, {"ghost": ["piswitch.example.com"]}), hop)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("no row in either ResourceSet owns that hostname", msgs[0])

        # A `sso` row: the name must be exempt WHOLE, so half an exemption is a finding.
        sso_row = {"piswitch": {"name": "piswitch", "edge": "sso"}}
        msgs = gatemodel.diagnose_gate_bypass(gate(sso_row, routes), hop)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("only exempts it at ['/ext']", msgs[0])

        # A declared hop plus a host-wide bypass: the web hop is ungated too.
        whole = model(hop_rule, "    - domain: 'piswitch.example.com'\n      policy: 'bypass'\n")
        msgs = gatemodel.diagnose_gate_bypass(gate(declared, routes), whole)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("WHOLESALE", msgs[0])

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


class AutheliaModelCase(unittest.TestCase):
    """One config text (usually `GREEN` with one edit) and the model it reads to."""

    def read(self, text: str = GREEN) -> gatemodel.AutheliaModel:
        return gatemodel.read_authelia(text)

    def edit(self, old: str, new: str) -> str:
        self.assertIn(old, GREEN, "the case patches an anchor the green text does not have")
        return GREEN.replace(old, new, 1)

    def subjects(self, model: gatemodel.AutheliaModel) -> list[str]:
        return [d.subject for d in model.diagnostics]


class BypassTest(AutheliaModelCase):
    """`bypass(host)` — the placement question, and the rule that decided it."""

    def test_a_listed_name_is_bypassed_by_rule_one(self):
        verdict = self.read().bypass("grafana.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.BYPASS)
        self.assertEqual(verdict.rule, 1)
        self.assertEqual(verdict.causes, ())

    def test_a_name_no_rule_names_is_not_bypassed_by_the_default_policy(self):
        verdict = self.read().bypass("lanraragi.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.ABSENT)
        self.assertIsNone(verdict.rule)

    def test_hostnames_are_matched_case_insensitively(self):
        self.assertIs(self.read().bypass("Grafana.Raenzo.COM").placement, gatemodel.Bypass.BYPASS)

    def test_the_named_bypass_hostnames_are_the_literals_the_rules_write(self):
        model = self.read()
        self.assertEqual(model.bypass_domains, frozenset({"authelia.example.com", "grafana.example.com"}))


class OrderingTest(AutheliaModelCase):
    """The lattice: `access_control` is first-match-wins, so ORDER is part of the answer."""

    def test_a_bypass_below_a_matching_rule_is_shadowed_and_answers_absent(self):
        text = self.edit(
            "  rules:\n",
            "  rules:\n"
            "    - domain: 'grafana.example.com'\n"
            "      policy: 'one_factor'\n",
        )
        verdict = self.read(text).bypass("grafana.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.ABSENT)
        self.assertEqual(verdict.rule, 1)
        self.assertEqual(verdict.shadowed, 2)

    def test_the_same_two_rules_swapped_bypass(self):
        text = self.edit(
            "  rules:\n",
            "  rules:\n"
            "    - domain: 'grafana.example.com'\n"
            "      policy: 'bypass'\n"
            "    - domain: 'grafana.example.com'\n"
            "      policy: 'one_factor'\n",
        )
        self.assertIs(self.read(text).bypass("grafana.example.com").placement, gatemodel.Bypass.BYPASS)

    def test_a_bypass_below_a_rule_that_might_match_is_unknowable(self):
        text = self.edit(
            "identity_providers:",
            "    - domain: 'quiet.example.com'\n"
            "      policy: 'bypass'\n"
            "identity_providers:",
        )
        verdict = self.read(text).bypass("quiet.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.UNKNOWABLE)
        self.assertEqual(verdict.rule, 3)
        self.assertEqual(verdict.shadowed, 2)
        self.assertEqual([c.field for c in verdict.causes], ["predicate"])

    def test_a_bypass_rule_that_does_not_name_the_host_is_stepped_over(self):
        verdict = self.read().bypass("unlisted.example.com")
        self.assertIsNone(verdict.shadowed)


class ReasonTest(AutheliaModelCase):
    """The causes a PLACEMENT cannot be read — one case each, all of them UNKNOWABLE."""

    def test_config_text_missing(self):
        model = self.read("")
        self.assertFalse(model.table_readable)
        self.assertEqual(self.subjects(model), ["table"])
        self.assertIn("empty or absent", model.diagnostics[0].message)
        self.assertIs(model.bypass("a.example.com").placement, gatemodel.Bypass.UNKNOWABLE)

    def test_config_text_that_does_not_parse(self):
        model = self.read("access_control: [\n")
        self.assertFalse(model.table_readable)
        self.assertIn("does not parse", model.diagnostics[0].message)
        self.assertIs(model.bypass("a.example.com").placement, gatemodel.Bypass.UNKNOWABLE)

    def test_no_access_control(self):
        model = self.read("session:\n  cookies: []\n")
        self.assertFalse(model.table_readable)
        self.assertIn("no readable `access_control`", model.diagnostics[0].message)
        self.assertIs(model.bypass("a.example.com").placement, gatemodel.Bypass.UNKNOWABLE)

    def test_an_unmodelled_predicate_makes_a_host_unknowable_never_bypassed(self):
        text = self.edit(
            "        - 'grafana.example.com'\n",
            "        - 'grafana.example.com'\n        - 'friends.example.com'\n",
        ).replace(
            "      policy: 'bypass'",
            "      subject: 'group:friends'\n      policy: 'bypass'",
        )
        verdict = self.read(text).bypass("friends.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.UNKNOWABLE)
        self.assertEqual([c.field for c in verdict.causes], ["predicate"])
        self.assertIn("'subject'", verdict.causes[0].message)

    def test_a_domain_that_is_not_a_literal(self):
        text = self.edit("        - 'grafana.example.com'", "        - '*.example.com'")
        verdict = self.read(text).bypass("grafana.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.UNKNOWABLE)
        self.assertEqual([c.field for c in verdict.causes], ["domain"])
        self.assertIsNone(self.read(text).bypass_domains)

    def test_a_domain_that_is_a_number_is_not_a_hostname(self):
        text = self.edit("        - 'grafana.example.com'", "        - 5")
        model = self.read(text)
        verdict = model.bypass("grafana.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.UNKNOWABLE)
        self.assertEqual([c.field for c in verdict.causes], ["domain"])
        self.assertIn("names 5,", verdict.causes[0].message)
        self.assertIsNone(model.bypass_domains)
        self.assertIsNot(model.bypass("5").placement, gatemodel.Bypass.BYPASS)

    def test_a_domain_that_is_a_nested_list_is_not_a_hostname(self):
        text = self.edit("        - 'grafana.example.com'", "        - ['a.example.com']")
        verdict = self.read(text).bypass("grafana.example.com")
        self.assertEqual([c.field for c in verdict.causes], ["domain"])
        self.assertIn("['a.example.com']", verdict.causes[0].message)

    def test_a_domain_that_is_a_mapping_is_not_a_hostname(self):
        text = self.edit("        - 'grafana.example.com'", "        - {name: grafana}")
        verdict = self.read(text).bypass("grafana.example.com")
        self.assertEqual([c.field for c in verdict.causes], ["domain"])
        self.assertIn("{'name': 'grafana'}", verdict.causes[0].message)

    def test_a_domain_that_is_a_bare_scalar_is_not_a_hostname(self):
        text = self.edit(
            "    - domain:\n        - 'authelia.example.com'\n        - 'grafana.example.com'\n",
            "    - domain: 5\n",
        )
        model = self.read(text)
        self.assertIsNone(model.bypass_domains)
        verdict = model.bypass("grafana.example.com")
        self.assertEqual([c.field for c in verdict.causes], ["domain"])
        self.assertIn("names 5,", verdict.causes[0].message)

    def test_two_causes_are_two_answers_not_one_sentence(self):
        text = self.edit(
            "      policy: 'bypass'",
            "      domain_regex: '^grafana\\..*$'\n      networks: 7\n      policy: 'bypass'",
        )
        verdict = self.read(text).bypass("grafana.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.UNKNOWABLE)
        self.assertEqual([c.field for c in verdict.causes], ["networks", "predicate"])
        self.assertIn("`networks:` 7", verdict.causes[0].message)
        self.assertIn("'domain_regex'", verdict.causes[1].message)


class ShapeTest(AutheliaModelCase):
    """A shape the model does not read is a `Diagnostic` — never a traceback, never an empty answer."""

    def without_oidc(self) -> str:
        self.assertIn("identity_providers:", GREEN)
        return GREEN.split("identity_providers:", 1)[0]

    def test_identity_providers_that_is_not_a_mapping(self):
        model = self.read(self.without_oidc() + "identity_providers: 7\n")
        self.assertEqual(self.subjects(model), ["oidc"])
        self.assertIn("`identity_providers`", model.diagnostics[0].message)
        self.assertEqual(model.oidc_clients, ())
        self.assertIs(model.bypass("grafana.example.com").placement, gatemodel.Bypass.BYPASS)

    def test_identity_providers_that_is_a_sequence(self):
        model = self.read(self.without_oidc() + "identity_providers: [one, two]\n")
        self.assertEqual(self.subjects(model), ["oidc"])
        self.assertEqual(model.oidc_clients, ())

    def test_oidc_that_is_not_a_mapping(self):
        model = self.read(self.without_oidc() + "identity_providers:\n  oidc: 7\n")
        self.assertEqual(self.subjects(model), ["oidc"])
        self.assertIn("`identity_providers.oidc`", model.diagnostics[0].message)

    def test_clients_that_is_not_a_sequence(self):
        model = self.read(self.without_oidc() + "identity_providers:\n  oidc:\n    clients: 7\n")
        self.assertEqual(self.subjects(model), ["oidc"])
        self.assertIn("`identity_providers.oidc.clients`", model.diagnostics[0].message)

    def test_a_client_secret_that_is_not_a_string_is_still_weighed(self):
        text = self.edit(
            "        client_secret: '$pbkdf2-sha512$310000$yNYANulWf/skkJoAYJo6Hw$"
            "orgCEdA/6tkkWqcbre3/E13C.b7nlc7hYZFc.EW0qAKTcuUjiUvXhFUhEV2VIOC729i47hMTCg0XSX5CrF4jsw'",
            "        client_secret: [1]",
        )
        model = self.read(text)
        self.assertEqual(model.diagnostics, ())
        self.assertEqual(model.oidc_clients[0].client_secret, "[1]")

    def test_an_unreadable_oidc_block_does_not_make_a_placement_unknowable(self):
        model = self.read(self.without_oidc() + "identity_providers: 7\n")
        self.assertTrue(model.table_readable)
        for host in ("grafana.example.com", "nobody.example.com"):
            self.assertNotEqual(model.bypass(host).placement, gatemodel.Bypass.UNKNOWABLE, host)

    def test_a_rule_that_is_not_a_mapping_is_a_diagnostic_and_moves_no_placement(self):
        text = self.edit("  rules:\n", "  rules:\n    - 7\n")
        model = self.read(text)
        self.assertEqual(self.subjects(model), ["rule"])
        self.assertIn("#1 is not a mapping", model.diagnostics[0].message)
        self.assertTrue(model.table_readable)
        verdict = model.bypass("grafana.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.BYPASS)
        self.assertEqual(verdict.rule, 2)

    def test_a_rule_shape_problem_is_one_per_junk_rule(self):
        text = self.edit("  rules:\n", "  rules:\n    - 7\n    - []\n")
        model = self.read(text)
        self.assertEqual(self.subjects(model), ["rule", "rule"])
        self.assertIn("#1 is not a mapping", model.diagnostics[0].message)
        self.assertIn("#2 is not a mapping", model.diagnostics[1].message)


class ScopedRuleTest(AutheliaModelCase):
    """The `networks:` carve-out: exposed AS WRITTEN when readable, REFUSED when not."""

    def test_a_network_scoped_bypass_is_reported_and_not_read_as_a_bypass(self):
        text = self.edit(
            "      policy: 'bypass'",
            "      networks: ['10.244.0.0/16']\n      policy: 'bypass'",
        )
        model = self.read(text)
        self.assertEqual(len(model.scoped_rules), 1)
        scoped = model.scoped_rules[0]
        self.assertEqual(scoped.rule, 1)
        self.assertEqual(scoped.networks, ("10.244.0.0/16",))
        self.assertIn("grafana.example.com", scoped.domains)
        self.assertIs(model.bypass("grafana.example.com").placement, gatemodel.Bypass.ABSENT)
        self.assertEqual(model.bypass_domains, frozenset())
        self.assertEqual(model.diagnostics, ())

    def test_a_config_with_no_scoped_rule_says_so_with_an_empty_tuple(self):
        self.assertEqual(self.read().scoped_rules, ())

    def test_a_networks_value_of_the_wrong_type_is_unreadable_scope(self):
        text = self.edit(
            "      policy: 'bypass'",
            "      networks: 7\n      policy: 'bypass'",
        )
        model = self.read(text)
        self.assertEqual(model.scoped_rules, (), "an unreadable scope is not exposed as written")
        verdict = model.bypass("grafana.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.UNKNOWABLE)
        self.assertEqual([c.field for c in verdict.causes], ["networks"])
        self.assertIn("`networks:` 7", verdict.causes[0].message)
        self.assertEqual(model.bypass_domains, frozenset({"authelia.example.com", "grafana.example.com"}))
        self.assertIs(model.bypass("nobody.example.com").placement, gatemodel.Bypass.ABSENT)

    def test_an_empty_networks_list_is_not_unreadable_scope(self):
        text = self.edit("      policy: 'bypass'", "      networks: []\n      policy: 'bypass'")
        model = self.read(text)
        self.assertEqual(model.diagnostics, ())
        self.assertEqual(model.scoped_rules, ())
        self.assertIs(model.bypass("grafana.example.com").placement, gatemodel.Bypass.BYPASS)

    def test_unreadable_scope_above_a_bypass_rule_can_shadow_it(self):
        text = self.edit(
            "  rules:\n",
            "  rules:\n"
            "    - domain: 'grafana.example.com'\n"
            "      networks: {lan: true}\n"
            "      policy: 'one_factor'\n",
        )
        verdict = self.read(text).bypass("grafana.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.UNKNOWABLE)
        self.assertEqual(verdict.rule, 2)
        self.assertEqual(verdict.shadowed, 1)
        self.assertIn("{'lan': True}", verdict.causes[0].message)

    def test_rules_expose_every_rule_with_policy_domains_and_scope(self):
        """Check 4c reads `model.rules` so non-bypass rules use the same rule and scope parser."""
        model = self.read()
        self.assertEqual(len(model.rules), 2)
        self.assertEqual(model.rules[0].policy, "bypass")
        self.assertEqual(model.rules[0].domains, ("authelia.example.com", "grafana.example.com"))
        self.assertEqual(model.rules[1].policy, "one_factor")
        self.assertEqual(model.rules[1].predicates, ("domain_regex", "subject"))
        self.assertIs(model.rules[1].scope.kind, gatemodel.NetworkScope.Kind.UNSPECIFIED)


class MachineHopTest(AutheliaModelCase):
    """`resources:` in ONE narrow shape (ADR-0061): a path set, never a whole-host bypass."""

    HOP = (
        "access_control:\n"
        "  default_policy: deny\n"
        "  rules:\n"
        "    - domain: 'piswitch.example.com'\n"
        "      policy: 'bypass'\n"
        "      resources:\n"
        "        - '^/ext$'\n"
    )

    def test_an_anchored_literal_path_is_partial_not_bypass(self):
        model = self.read(self.HOP)
        self.assertEqual(model.diagnostics, ())
        verdict = model.bypass("piswitch.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.PARTIAL)
        self.assertEqual(verdict.paths, ("/ext",))
        self.assertEqual(verdict.causes, ())

    def test_the_hostname_is_a_path_domain_and_not_a_bypassed_one(self):
        model = self.read(self.HOP)
        self.assertEqual(model.bypass_domains, frozenset())
        self.assertEqual(model.path_domains, frozenset({"piswitch.example.com"}))

    def test_the_documented_query_suffix_reads_as_the_same_path(self):
        text = self.HOP.replace("'^/ext$'", "'^/ext([/?].*)?$'")
        self.assertEqual(self.read(text).bypass("piswitch.example.com").paths, ("/ext",))

    def test_anything_but_an_anchored_literal_is_unknowable(self):
        for pattern in ("'/ext'", "'^/e.*$'", "'^/$'", "'^/[a-z]+$'"):
            with self.subTest(pattern=pattern):
                model = self.read(self.HOP.replace("'^/ext$'", pattern))
                verdict = model.bypass("piswitch.example.com")
                self.assertIs(verdict.placement, gatemodel.Bypass.UNKNOWABLE, pattern)
                self.assertEqual([c.field for c in verdict.causes], ["resources"], pattern)

    def test_a_second_predicate_leaves_the_rule_unknowable(self):
        text = self.HOP.replace("      policy: 'bypass'\n", "      policy: 'bypass'\n      subject: 'user:zhao'\n")
        verdict = self.read(text).bypass("piswitch.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.UNKNOWABLE)
        self.assertEqual([c.field for c in verdict.causes], ["predicate"])

    def test_one_rule_may_not_hop_two_hostnames(self):
        text = self.HOP.replace(
            "    - domain: 'piswitch.example.com'\n",
            "    - domain: ['piswitch.example.com', 'other.example.com']\n",
        )
        verdict = self.read(text).bypass("piswitch.example.com")
        self.assertIs(verdict.placement, gatemodel.Bypass.UNKNOWABLE)
        self.assertEqual([c.field for c in verdict.causes], ["resources"])

    def test_a_non_bypass_path_rule_exempts_nothing(self):
        verdict = self.read(self.HOP.replace("policy: 'bypass'", "policy: 'one_factor'")).bypass(
            "piswitch.example.com"
        )
        self.assertIs(verdict.placement, gatemodel.Bypass.ABSENT)

    def test_a_hop_below_an_answering_rule_never_runs(self):
        text = (
            "access_control:\n"
            "  default_policy: deny\n"
            "  rules:\n"
            "    - domain: 'piswitch.example.com'\n"
            "      policy: 'one_factor'\n"
            "    - domain: 'piswitch.example.com'\n"
            "      policy: 'bypass'\n"
            "      resources: ['^/ext$']\n"
        )
        self.assertIs(self.read(text).bypass("piswitch.example.com").placement, gatemodel.Bypass.ABSENT)

    def test_a_hop_plus_a_host_wide_bypass_is_a_plain_bypass(self):
        verdict = self.read(self.HOP + "    - domain: 'piswitch.example.com'\n      policy: 'bypass'\n").bypass(
            "piswitch.example.com"
        )
        self.assertIs(verdict.placement, gatemodel.Bypass.BYPASS)
        self.assertEqual(verdict.paths, ())


class NetworkScopeTest(AutheliaModelCase):
    """`networks:` as a VALUE: one normalization, three states, no `tuple | None`."""

    def test_an_absent_or_empty_scope_is_no_scope(self):
        for rule in ({}, {"networks": []}, {"networks": None}):
            scope = gatemodel.networks_scope(rule)
            self.assertIs(scope.kind, gatemodel.NetworkScope.Kind.UNSPECIFIED, rule)
            self.assertEqual(scope.cidrs, ())
            self.assertIsNone(scope.raw)

    def test_a_string_or_a_list_is_the_scope_the_file_wrote(self):
        for rule in (
            {"networks": "10.244.0.0/16"},
            {"networks": ["10.244.0.0/16"]},
        ):
            scope = gatemodel.networks_scope(rule)
            self.assertIs(scope.kind, gatemodel.NetworkScope.Kind.LISTED, rule)
            self.assertEqual(scope.cidrs, ("10.244.0.0/16",))

    def test_a_value_that_is_not_a_string_or_a_list_is_unreadable(self):
        scope = gatemodel.networks_scope({"networks": 7})
        self.assertIs(scope.kind, gatemodel.NetworkScope.Kind.UNREADABLE)
        self.assertEqual(scope.raw, 7)
        self.assertEqual(scope.cidrs, ())

    def test_an_unreadable_scope_cannot_be_built_without_the_value_it_refused(self):
        with self.assertRaises(ValueError):
            gatemodel.NetworkScope(gatemodel.NetworkScope.Kind.UNREADABLE)
        with self.assertRaises(ValueError):
            gatemodel.NetworkScope(gatemodel.NetworkScope.Kind.LISTED, ())


class OidcClientTest(AutheliaModelCase):
    """`oidc_clients` — id, digest and claims: what the digest walk reads."""

    def test_the_clients_are_read_with_their_digest_and_claims(self):
        model = self.read()
        self.assertEqual(len(model.oidc_clients), 1)
        client = model.oidc_clients[0]
        self.assertEqual(client.client_id, "grafana")
        self.assertTrue(client.client_secret.startswith("$pbkdf2-sha512$"))
        self.assertEqual(client.claims, ("groups", "email"))
        self.assertEqual(client.claims_policy, "grafana")

    def test_a_client_with_no_claims_policy_claims_the_empty_list(self):
        text = self.edit("        claims_policy: 'grafana'\n", "")
        client = self.read(text).oidc_clients[0]
        self.assertEqual(client.claims, ())
        self.assertEqual(client.claims_policy, "")

    def test_a_client_that_is_not_a_mapping_is_still_a_client(self):
        text = self.edit(
            "      - client_id: 'grafana'",
            "      - 'outline'\n      - client_id: 'grafana'",
        )
        model = self.read(text)
        self.assertEqual([c.client_id for c in model.oidc_clients], ["outline", "grafana"])
        self.assertEqual(model.oidc_clients[0].client_secret, "")

    def test_a_config_with_no_clients_answers_an_empty_tuple(self):
        text = GREEN.split("    clients:\n", 1)[0]
        self.assertEqual(self.read(text).oidc_clients, ())

    def test_the_clients_read_even_when_access_control_is_gone(self):
        text = GREEN.replace(
            "access_control:\n  default_policy: 'deny'\n  rules:\n"
            "    - domain:\n        - 'authelia.example.com'\n        - 'grafana.example.com'\n      policy: 'bypass'\n"
            "    - domain_regex: '^.*\\.raenzo\\.com$'\n      subject: 'user:zhao'\n      policy: 'one_factor'\n",
            "",
        )
        model = self.read(text)
        self.assertEqual(self.subjects(model), ["table"])
        self.assertEqual([c.client_id for c in model.oidc_clients], ["grafana"])


BROKEN = (
    "",
    "   \n",
    "\x00",
    "access_control:",
    "access_control: []",
    "access_control:\n  rules: 7\n",
    "access_control:\n  rules:\n    - 7\n",
    "access_control:\n  rules:\n    - domain: {a: b}\n      policy: 'bypass'\n",
    "access_control:\n  rules:\n    - domain_regex: '['\n      policy: 'bypass'\n",
    "- a\n- b\n",
    "identity_providers:\n  oidc:\n    clients: [1, 'x', []]\n",
    "identity_providers:\n  oidc:\n    clients:\n      - client_id: [1]\n",
    "identity_providers: 7\n",
    "identity_providers: [1, 2]\n",
    "identity_providers:\n  oidc: 7\n",
    "identity_providers:\n  oidc:\n    clients: 7\n",
    "identity_providers:\n  oidc:\n    claims_policies: 7\n    clients:\n      - client_id: x\n        claims_policy: y\n",
    "access_control:\n  default_policy: 7\n  rules:\n    - domain: 5\n      policy: 'bypass'\n",
    "access_control:\n  rules:\n    - domain: [5, ['a']]\n      policy: 'bypass'\n",
)


class TotalTest(unittest.TestCase):
    """The lint's contract at the module that has to honour it: no traceback, ever."""

    def test_every_broken_text_answers_a_model(self):
        for text in (*BROKEN, None, 0, b"x"):
            model = gatemodel.read_authelia(text)  # type: ignore[arg-type]
            self.assertIsInstance(model, gatemodel.AutheliaModel, text)
            self.assertIsInstance(model.bypass("a.example.com"), gatemodel.Verdict, text)
            for diagnostic in model.diagnostics:
                self.assertIsInstance(diagnostic, gatemodel.Diagnostic)
                self.assertTrue(diagnostic.message)

    def test_a_cause_is_carried_exactly_when_the_host_is_unknowable(self):
        for text in (GREEN, "", "access_control:\n  rules: 7\n", BROKEN[7]):
            model = gatemodel.read_authelia(text)
            for host in ("authelia.example.com", "nobody.example.com"):
                verdict = model.bypass(host)
                self.assertEqual(
                    bool(verdict.causes),
                    verdict.placement is gatemodel.Bypass.UNKNOWABLE,
                    (text, host, verdict),
                )


if __name__ == "__main__":
    unittest.main()
