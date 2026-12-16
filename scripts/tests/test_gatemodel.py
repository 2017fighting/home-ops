"""The Gate Model's contract (`scripts/gatemodel.py`): pure inputs in, diagnostics out.

SEAM — `gatemodel.diagnose(...)`, `gatemodel.read_init_data(...)`, and the per-check pure
entry points over `HostClasses`, `GateModel`, `HTTPRoute` docs, `SecurityPolicy`, and
`ClientTrafficPolicy` without `FixtureTree` or `Snapshot`.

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


def _site(
    domain: str,
    application: str = "gate-bypass",
    public: tuple[str, ...] | None = ("/",),
) -> dict:
    """One `sites[]` entry — a whole-host bypass unless the caller says otherwise."""
    entry: dict = {
        "owner": "people",
        "name": domain,
        "domain": domain,
        "casdoorApplication": application,
    }
    if public is not None:
        entry["publicPaths"] = list(public)
    return entry


def _permission(
    name: str,
    users: tuple[str, ...],
    resources: tuple[str, ...] | None = None,
    *,
    effect: str = "Allow",
    state: str = "Approved",
    enabled: bool = True,
) -> dict:
    return {
        "name": name,
        "users": list(users),
        "resources": list(resources if resources is not None else (name,)),
        "effect": effect,
        "state": state,
        "isEnabled": enabled,
    }


def _green_table() -> dict:
    """The two Applications the gate answers with, their Permissions, and both rows' Sites."""
    return {
        "sites": [_site("spine.example.com"), _site("flux-webhook.example.com")],
        "applications": [{"name": "gate"}, {"name": "gate-bypass"}],
        "permissions": [
            _permission("gate", ("people/zhao",)),
            _permission("gate-bypass", ("*",)),
        ],
    }


def _init_data(**overrides: object) -> dict:
    table = _green_table()
    table.update(overrides)
    return table


def _cm(table: object) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "casdoor-init-data", "namespace": "casdoor"},
        "data": {"init-data.json": json.dumps(table)},
    }


def _model(table: object) -> gatemodel.GateModel:
    return gatemodel.read_init_data_configmap(_cm(table))


def _hosts_cm(rows: dict[str, str]) -> dict:
    """The OPA policy ConfigMap with a hosts table (host -> "gated" | "bypass")."""
    hosts = {}
    for host, klass in rows.items():
        entry: dict = {"class": klass}
        if klass == "gated":
            entry["paths"] = []
        hosts[host] = entry
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "opa-policy", "namespace": "opa"},
        "data": {"hosts.json": json.dumps({"hosts": hosts})},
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
                "enum",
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

    def test_entry_point_read_init_data_answers_equal_models_for_same_text(self):
        text = json.dumps(_green_table())
        self.assertIsInstance(gatemodel.read_init_data(text), gatemodel.GateModel)
        self.assertIsInstance(gatemodel.read_init_data(""), gatemodel.GateModel)
        self.assertEqual(gatemodel.read_init_data(text), gatemodel.read_init_data(text))

    def test_configmap_reader_reads_the_embedded_init_data_json(self):
        model = _model(_green_table())
        self.assertTrue(model.ok, model.diagnostics)
        self.assertEqual(model.site_domains, frozenset({"spine.example.com", "flux-webhook.example.com"}))
        self.assertEqual(model.application_names, frozenset({"gate", "gate-bypass"}))

    def test_configmap_reader_treats_an_unreadable_data_block_as_absent(self):
        for doc in ({"data": 7}, {}, None, {"data": {}}):
            model = gatemodel.read_init_data_configmap(doc)
            self.assertEqual([d.subject for d in model.diagnostics], ["table"], doc)
            self.assertTrue(model.diagnostics[0].blocks_compare)


class ExposureTest(unittest.TestCase):
    """One Site's `publicPaths` is the axis that says whether the gate is asked at all."""

    def test_whole_host_partial_and_asked(self):
        table = _init_data(
            sites=[
                _site("whole.example.com", public=("/",)),
                _site("hop.example.com", "gate", public=("/ext",)),
                _site("asked.example.com", "gate", public=()),
                _site("absent.example.com", "gate", public=None),
            ]
        )
        model = _model(table)
        self.assertIs(model.site("whole.example.com").exposure, gatemodel.Exposure.WHOLE)
        self.assertIs(model.site("hop.example.com").exposure, gatemodel.Exposure.PARTIAL)
        self.assertIs(model.site("asked.example.com").exposure, gatemodel.Exposure.NONE)
        self.assertIs(model.site("absent.example.com").exposure, gatemodel.Exposure.NONE)
        self.assertIsNone(model.site("nobody.example.com"))


class GateModelTest(unittest.TestCase):
    def test_green_single_pass_reads_gate_model_once(self):
        with mock.patch(
            "gatemodel.read_init_data_configmap", wraps=gatemodel.read_init_data_configmap
        ) as read_spy:
            diags = gatemodel.diagnose(
                _gate(),
                ["spine"],
                _cm(_green_table()),
                [_green_route()],
                _green_sp(),
                _green_ctp(),
            )
        self.assertEqual(diags, ())
        self.assertEqual(read_spy.call_count, 1)

    def test_checks_evaluate_parses_init_data_and_builds_hostclasses_once_for_gate(self):
        snap = lintrepo.snapshot(REPO)
        with (
            mock.patch(
                "gatemodel.read_init_data_configmap", wraps=gatemodel.read_init_data_configmap
            ) as read_spy,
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

    def test_gate_bypass_handles_unreadable_table_and_entry_shapes(self):
        bad_table = gatemodel.read_init_data_configmap({"data": 7})
        msgs = gatemodel.diagnose_gate_bypass(_gate(), bad_table)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("empty or absent", msgs[0])

        # A `sites:` that is not a list is a table finding, not one per hostname.
        msgs = gatemodel.diagnose_gate_bypass(_gate(), _model({"sites": 7}))
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("`sites` is int, not a list", msgs[0])

        # A non-mapping entry is reported, and the host it was meant to place reads as no Site.
        msgs = gatemodel.diagnose_gate_bypass(_gate(), _model({"sites": [7]}))
        joined = "\n".join(msgs)
        self.assertIn("`sites[0]` is int, not a mapping", joined)
        self.assertIn("spine.example.com is sso but", joined)
        self.assertIn("declares no Site for it", joined)

    def test_gate_bypass_missing_site_is_a_403_for_both_classes(self):
        for klass in ("gated", "sso", "native", "machine"):
            gate = _gate(apps={"spine": {"name": "spine", "edge": klass}}, pivot={})
            msgs = gatemodel.diagnose_gate_bypass(gate, _model({"sites": []}))
            self.assertEqual(len(msgs), 1, (klass, msgs))
            self.assertIn(f"spine.example.com is {klass} but", msgs[0])
            self.assertIn("declares no Site for it", msgs[0])
            self.assertIn("403", msgs[0])

    def test_gate_bypass_application_axis_matches_the_class(self):
        # gated names `gate`; bypass classes name `gate-bypass`.
        gated = _gate(apps={"spine": {"name": "spine", "edge": "gated"}}, pivot={})
        msgs = gatemodel.diagnose_gate_bypass(
            gated, _model(_init_data(sites=[_site("spine.example.com", public=())]))
        )
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("names casdoorApplication 'gate-bypass', not 'gate'", msgs[0])
        self.assertIn("grants `*`", msgs[0])

        self.assertEqual(
            gatemodel.diagnose_gate_bypass(
                gated,
                _model(_init_data(sites=[_site("spine.example.com", "gate", public=())])),
            ),
            (),
        )

        bypass = _gate(apps={"spine": {"name": "spine", "edge": "sso"}}, pivot={})
        msgs = gatemodel.diagnose_gate_bypass(
            bypass, _model(_init_data(sites=[_site("spine.example.com", "gate")]))
        )
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("names casdoorApplication 'gate', not 'gate-bypass'", msgs[0])

    def test_gate_bypass_class_needs_a_whole_host_public_path(self):
        """Measured 2026-12-13: a Permission alone still redirects an anonymous visitor."""
        bypass = _gate(apps={"spine": {"name": "spine", "edge": "sso"}}, pivot={})
        for paths in ((), ("/ext",)):
            msgs = gatemodel.diagnose_gate_bypass(
                bypass, _model(_init_data(sites=[_site("spine.example.com", public=paths)]))
            )
            self.assertEqual(len(msgs), 1, (paths, msgs))
            self.assertIn("is sso (never asked)", msgs[0])
            self.assertIn('publicPaths: ["/"]', msgs[0])

    def test_gate_bypass_gated_name_handed_to_the_public_is_a_stray(self):
        gated = _gate(apps={"spine": {"name": "spine", "edge": "gated"}}, pivot={})
        msgs = gatemodel.diagnose_gate_bypass(
            gated, _model(_init_data(sites=[_site("spine.example.com", "gate", public=("/",))]))
        )
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("makes the WHOLE hostname public", msgs[0])
        self.assertIn("no `machinePaths`", msgs[0])

    def test_gate_bypass_machine_hop_is_declared_compared_and_undeclared(self):
        """ADR-0061: a path-scoped exemption is only legal where a row declares it."""
        routes = {"piswitch": ["piswitch.example.com"]}

        def hop_gate(rows: dict[str, dict]) -> hostclass.HostClasses:
            return hostclass.HostClasses(rows, {}, routes)

        def hop_site(paths: tuple[str, ...] = ("/ext",), public: tuple[str, ...] | None = None) -> gatemodel.GateModel:
            return _model(
                _init_data(
                    sites=[
                        _site("piswitch.example.com", "gate", public=paths if public is None else public)
                    ]
                )
            )

        declared = {"piswitch": {"name": "piswitch", "edge": "gated", "machinePaths": ["/ext"]}}
        self.assertEqual(gatemodel.diagnose_gate_bypass(hop_gate(declared), hop_site()), ())

        undeclared = {"piswitch": {"name": "piswitch", "edge": "gated"}}
        msgs = gatemodel.diagnose_gate_bypass(hop_gate(undeclared), hop_site())
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("declares no `machinePaths`", msgs[0])

        wrong = {"piswitch": {"name": "piswitch", "edge": "gated", "machinePaths": ["/admin"]}}
        msgs = gatemodel.diagnose_gate_bypass(hop_gate(wrong), hop_site())
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("must name the SAME paths", msgs[0])

        # The row declares a hop and the Site exempts nothing: the extension meets the redirect.
        msgs = gatemodel.diagnose_gate_bypass(hop_gate(declared), hop_site(paths=()))
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("lists no public path", msgs[0])

        # The row declares a hop and the Site hands the whole name to the public.
        msgs = gatemodel.diagnose_gate_bypass(hop_gate(declared), hop_site(public=("/",)))
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("makes the WHOLE hostname public", msgs[0])
        self.assertIn("machinePaths ['/ext'], which is a path set", msgs[0])

        # A hop on a hostname no row owns: an exemption nobody declared.
        msgs = gatemodel.diagnose_gate_bypass(hop_gate({}), hop_site())
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("has no row in either ResourceSet", msgs[0])

        # A `sso` row: the name must be exempt WHOLE, so a path is a half exemption.
        sso_row = {"piswitch": {"name": "piswitch", "edge": "sso"}}
        msgs = gatemodel.diagnose_gate_bypass(hop_gate(sso_row), hop_site())
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("(never asked)", msgs[0])

    def test_gate_bypass_strays_for_unregistered_unclassed_and_typo_rows(self):
        gate = _gate(
            apps={
                "unclassed": {"name": "unclassed"},
                "typo": {"name": "typo", "edge": "bogus"},
            },
            pivot={"pivot-unclassed": {"name": "pivot-unclassed"}},
            routes={
                "ghost": ["ghost.example.com"],
                "unclassed": ["unclassed.example.com"],
                "typo": ["typo.example.com"],
                "pivot-unclassed": ["pivot-unclassed.example.com"],
            },
        )
        model = _model(
            _init_data(
                sites=[
                    _site("ghost.example.com"),
                    _site("unclassed.example.com"),
                    _site("typo.example.com"),
                    _site("pivot-unclassed.example.com"),
                    _site("orphan.example.com"),
                ]
            )
        )
        joined = "\n".join(gatemodel.diagnose_gate_bypass(gate, model))
        self.assertIn("ghost.example.com with a public path but ghost has no row", joined)
        self.assertIn("its row (unclassed) declares no `edge:`", joined)
        self.assertIn("declares edge: 'bogus'", joined)
        self.assertIn("orphan.example.com with a public path but no row in either ResourceSet", joined)
        # A classless PIVOT row is `route_class`'s finding, not a second one here.
        self.assertNotIn("pivot-unclassed", joined)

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
            apps={"spine": {"name": "spine", "edge": "sso"}, "lounge": {"name": "lounge", "edge": "gated"}},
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
            apps={"lounge": {"name": "lounge", "edge": "gated"}},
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

    def test_ext_auth_source_sites_are_served_and_unique(self):
        model = _model(
            _init_data(
                sites=[
                    _site("spine.example.com"),
                    _site("flux-webhook.example.com"),
                    _site("ghost.example.com"),
                    _site("spine.example.com", "gate", public=()),
                ]
            )
        )
        msgs = gatemodel.diagnose_ext_auth_source(_gate(), model, _green_ctp())
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("declares a Site for ghost.example.com, which no HTTPRoute serves", msgs[0])
        self.assertIn("declares two Sites for spine.example.com", msgs[1])

    def test_ext_auth_source_site_application_must_exist(self):
        model = _model(
            _init_data(
                sites=[_site("spine.example.com"), _site("flux-webhook.example.com", "nowhere")],
            )
        )
        msgs = gatemodel.diagnose_ext_auth_source(_gate(), model, _green_ctp())
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("names casdoorApplication 'nowhere'", msgs[0])

    def test_ext_auth_source_permission_must_grant_and_admit_who_it_claims(self):
        model = _model(
            _init_data(
                permissions=[
                    _permission("gate", ("people/zhao",), effect="Deny"),
                    _permission("gate-bypass", ("people/zhao",)),
                ]
            )
        )
        msgs = gatemodel.diagnose_ext_auth_source(_gate(), model, _green_ctp())
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("'gate' has Permissions but none is an enabled, Approved `effect: Allow`", msgs[0])
        self.assertIn("'gate-bypass''s Allow Permission does not list `*`", msgs[1])

        none = _model(_init_data(permissions=[]))
        msgs = gatemodel.diagnose_ext_auth_source(_gate(), none, _green_ctp())
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("'gate' has no Permission naming it in `resources`", msgs[0])

        empty_gate = _model(_init_data(permissions=[_permission("gate", ()), _permission("gate-bypass", ("*",))]))
        msgs = gatemodel.diagnose_ext_auth_source(_gate(), empty_gate, _green_ctp())
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("'gate''s Allow Permission names no user", msgs[0])

    def test_ext_auth_source_ctp_guards(self):
        model = _model(_green_table())
        msgs = gatemodel.diagnose_ext_auth_source(_gate(), model, None)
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
        ctp_msgs = "\n".join(gatemodel.diagnose_ext_auth_source(_gate(), model, bad_ctp))
        self.assertIn("targetRefs must name Gateway `edge`", ctp_msgs)
        self.assertIn("numTrustedHops is set", ctp_msgs)
        self.assertIn("trustedCIDRs is empty or absent", ctp_msgs)

        non_list_ctp = _green_ctp()
        non_list_ctp["spec"]["clientIPDetection"]["xForwardedFor"]["trustedCIDRs"] = 7
        non_list_msgs = gatemodel.diagnose_ext_auth_source(_gate(), model, non_list_ctp)
        self.assertEqual(len(non_list_msgs), 1, non_list_msgs)
        self.assertIn("`spec.clientIPDetection.xForwardedFor.trustedCIDRs` is int", non_list_msgs[0])

        unknown_net = _green_ctp()
        unknown_net["spec"]["clientIPDetection"]["xForwardedFor"]["trustedCIDRs"] = [
            "10.42.0.0/16",
            "0.0.0.0/0",
        ]
        net_msgs = "\n".join(gatemodel.diagnose_ext_auth_source(_gate(), model, unknown_net))
        self.assertIn("10.42.0.0/16, which is not a network this cluster has", net_msgs)
        self.assertIn("uses 0.0.0.0/0", net_msgs)


BROKEN = (
    "",
    "   \n",
    "\x00",
    "not json",
    "[]",
    "[1, 2]",
    "7",
    '{"sites": 7}',
    '{"sites": [7]}',
    '{"sites": [{"domain": 7}]}',
    '{"sites": [{"domain": "a", "casdoorApplication": 7, "publicPaths": 7}]}',
    '{"sites": [{"domain": "a", "casdoorApplication": "gate", "publicPaths": [7]}]}',
    '{"sites": [], "applications": 7}',
    '{"sites": [], "permissions": 7}',
    '{"sites": [], "applications": [{"name": 7}]}',
    '{"sites": [], "permissions": [{"name": 7}]}',
    '{"sites": [], "applications": [], "permissions": []}',
)


class TotalTest(unittest.TestCase):
    """The lint's contract at the module that has to honour it: no traceback, ever."""

    def test_every_broken_text_answers_a_model(self):
        for text in (*BROKEN, None, 0, b"x"):
            model = gatemodel.read_init_data(text)  # type: ignore[arg-type]
            self.assertIsInstance(model, gatemodel.GateModel, text)
            self.assertIsInstance(model.site("a.example.com"), (gatemodel.Site, type(None)), text)
            for diagnostic in model.diagnostics:
                self.assertIsInstance(diagnostic, gatemodel.Diagnostic)
                self.assertTrue(diagnostic.message)

    def test_a_comparison_is_refused_exactly_when_the_table_is_unreadable(self):
        for text in ("", "not json", "[]", '{"sites": 7}', json.dumps(_green_table())):
            model = gatemodel.read_init_data(text)
            self.assertEqual(
                bool([d for d in model.diagnostics if d.blocks_compare]),
                not model.table_readable,
                text,
            )
            if not model.table_readable:
                self.assertTrue(all("empty or absent" in m or "does not parse" in m or "`sites`" in m
                                    for m in gatemodel.diagnose_gate_bypass(_gate(), model)))


if __name__ == "__main__":
    unittest.main()
