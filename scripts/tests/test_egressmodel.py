#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The Egress Model's contract (`scripts/egressmodel.py`): pure inputs in, diagnostics out.

SEAM — `egressmodel.diagnose(tf_text, policy_files, lb_ranges, *, paths=...)`. Every case
here exercises Terraform HCL parsing, CIDR bounds, policy document shape guards, and
bidirectional table↔policy comparison without needing a repository fixture tree (`FixtureTree`
+ `SPINE`), asserting directly on the diagnostic messages returned by `diagnose()`.

Usage: uv run --script scripts/tests/test_egressmodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import ast
import pathlib
import sys
import unittest

SCRIPTS = pathlib.Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import egressmodel  # noqa: E402
import yamlio  # noqa: E402

GREEN_TF = """\
variable "cluster_name" {
  type    = string
  default = "home"
}

variable "egress_pool" {
  type    = string
  default = "192.168.9.80/30"
}

variable "nodes" {
  type = map(object({
    egress_ip = optional(string, "")
  }))
  default = {
    "cp-0" = { egress_ip = "192.168.9.80" }
  }
}
"""


def policy_doc(
    name: str = "direct-egress-home-cp-0",
    src_hosts: list[str | None] | None = None,
    gw_host: str | None = "home-cp-0",
    egress_ip: str | None = "192.168.9.80",
) -> dict:
    if src_hosts is None:
        src_hosts = ["home-cp-0"]
    selectors = []
    for h in src_hosts:
        if h is None:
            selectors.append({"podSelector": {"matchLabels": {"home-ops.example.com/egress": "direct"}}})
        else:
            selectors.append(
                {
                    "podSelector": {"matchLabels": {"home-ops.example.com/egress": "direct"}},
                    "nodeSelector": {"matchLabels": {egressmodel.HOSTNAME_LABEL: h}},
                }
            )
    gw: dict = {}
    if gw_host is not None:
        gw["nodeSelector"] = {"matchLabels": {egressmodel.HOSTNAME_LABEL: gw_host}}
    if egress_ip is not None:
        gw["egressIP"] = egress_ip
    return {
        "apiVersion": "cilium.io/v2",
        "kind": "CiliumEgressGatewayPolicy",
        "metadata": {"name": name},
        "spec": {"selectors": selectors, "egressGateway": gw},
    }


GREEN_POLICIES = [("policy.yaml", [policy_doc()])]
GREEN_LB = [("192.168.9.64", "192.168.9.79")]


class InterfaceTest(unittest.TestCase):
    """The seam's shape: stdlib, tfread, and yamlshape only, no Snapshot/Finding/paths."""

    SOURCE = (SCRIPTS / "egressmodel.py").read_text(encoding="utf-8")
    TREE = ast.parse(SOURCE)

    def test_imports_stdlib_and_tfread_only(self):
        imported: set[str] = set()
        for node in ast.walk(self.TREE):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module.split(".")[0])
        self.assertEqual(
            imported - {"__future__", "ipaddress", "collections", "dataclasses", "tfread", "yamlshape"},
            set(),
            "egressmodel may import stdlib, tfread, and yamlshape only",
        )

    def test_holds_no_finding_or_snapshot(self):
        names = {node.id for node in ast.walk(self.TREE) if isinstance(node, ast.Name)}
        names |= {node.attr for node in ast.walk(self.TREE) if isinstance(node, ast.Attribute)}
        for forbidden in ("Finding", "Snapshot", "CannotRun", "lintrepo", "checks"):
            self.assertNotIn(forbidden, names)

    def test_no_code_string_names_a_repository_path(self):
        docstrings: set[str] = set()
        for node in ast.walk(self.TREE):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                doc = ast.get_docstring(node, clean=False)
                if doc is not None:
                    docstrings.add(doc)
        for node in ast.walk(self.TREE):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value not in docstrings:
                self.assertNotIn("terraform/", node.value)
                self.assertNotIn("infrastructure/", node.value)
                self.assertNotIn("192.168.9.", node.value)


class PoolAndTableTest(unittest.TestCase):
    """Terraform variable parsing, CIDR validation, and LB-pool disjointness."""

    def test_green_baseline_reads_clean(self):
        self.assertEqual(egressmodel.diagnose(GREEN_TF, GREEN_POLICIES, GREEN_LB), ())

    def test_missing_or_malformed_pool_cases(self):
        for old, new, needle in (
            ('variable "egress_pool"', 'variable "other"', 'no `variable "egress_pool"` block'),
            ('default = "192.168.9.80/30"', 'default = ""', "egress_pool's default is empty"),
            ('default = "192.168.9.80/30"', "default = 42", "not a quoted string"),
            ('default = "192.168.9.80/30"', 'default = "bad-cidr"', "not a CIDR block"),
            ('default = "192.168.9.80/30"', 'default = "fd00::/120"', "not an IPv4 CIDR block"),
        ):
            msgs = egressmodel.diagnose(GREEN_TF.replace(old, new, 1), GREEN_POLICIES, GREEN_LB)
            self.assertTrue(any(needle in m for m in msgs), (old, new, msgs))

    def test_host_address_pool_reports_and_still_bounds_table(self):
        tf = GREEN_TF.replace("192.168.9.80/30", "192.168.9.82/30")
        msgs = egressmodel.diagnose(tf, GREEN_POLICIES, GREEN_LB)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("not a network address", msgs[0])
        self.assertIn("192.168.9.80/30", msgs[0])

    def test_lb_overlap_works_for_arbitrary_subnets(self):
        tf = GREEN_TF.replace("192.168.9.80/30", "10.0.5.0/28").replace("192.168.9.80", "10.0.5.2")
        policies = [("policy.yaml", [policy_doc(egress_ip="10.0.5.2")])]
        msgs = egressmodel.diagnose(tf, policies, [("10.0.5.10", "10.0.5.20")])
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("overlaps the Cilium load-balancer pool .10–.20", msgs[0])

    def test_node_bounds_capacity_duplicates_and_outside_pool(self):
        tf = GREEN_TF.replace(
            '"cp-0" = { egress_ip = "192.168.9.80" }',
            '"cp-0" = { egress_ip = "192.168.9.80" }\n'
            '    "cp-1" = { egress_ip = "192.168.9.80" }\n'
            '    "cp-2" = { egress_ip = "192.168.9.99" }\n'
            '    "cp-3" = { egress_ip = "bad-ip" }\n'
            '    "cp-4" = { egress_ip = "192.168.9.81" }',
        )
        joined = "\n".join(egressmodel.diagnose(tf, GREEN_POLICIES, GREEN_LB))
        for needle in (
            "5 nodes but `egress_pool` holds 4 addresses",
            "both declare egress_ip 192.168.9.80",
            "outside the pool 192.168.9.80/30",
            "is not an IP address",
        ):
            self.assertIn(needle, joined)

    def test_unreadable_nodes_skips_comparison(self):
        tf = GREEN_TF.replace('variable "nodes"', 'variable "nodes_other"')
        msgs = egressmodel.diagnose(tf, GREEN_POLICIES, GREEN_LB)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn('no `variable "nodes"` block', msgs[0])


class PolicyAndComparisonTest(unittest.TestCase):
    """Policy shape invariants and bidirectional table↔policy checks."""

    def test_empty_policy_files_and_missing_fields(self):
        msgs = egressmodel.diagnose(GREEN_TF, [], GREEN_LB)
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("holds no *.yaml or *.yml", msgs[0])
        self.assertIn("no CiliumEgressGatewayPolicy", msgs[1])

        bad = policy_doc(src_hosts=[], gw_host=None, egress_ip=None)
        joined = "\n".join(egressmodel.diagnose(GREEN_TF, [("bad.yaml", [bad])], GREEN_LB))
        for needle in (
            "spec.selectors is empty",
            "egressGateway.nodeSelector names no",
            "egressGateway.egressIP is missing or empty",
            "no CiliumEgressGatewayPolicy",
        ):
            self.assertIn(needle, joined)

    def test_a_node_with_no_address_and_a_node_no_policy_names(self):
        """The two "nothing is gated" directions, both of them the table's to state.

        An empty row is ADR-0032 D2's half — a node with no pool address has nothing to SNAT
        from — and a node whose address no policy names is D6's: its gated pods masquerade to
        the node IP and nothing in the cluster goes red. Both were only asserted through the
        lint's fixture tree until #475; they are the model's sentences, so they are asserted
        here, beside the comparison they belong to.
        """
        empty = GREEN_TF.replace('"cp-0" = { egress_ip = "192.168.9.80" }', '"cp-0" = { egress_ip = "" }')
        msgs = egressmodel.diagnose(empty, GREEN_POLICIES, GREEN_LB)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("declares an EMPTY egress_ip", msgs[0])

        two = GREEN_TF.replace(
            '"cp-0" = { egress_ip = "192.168.9.80" }',
            '"cp-0" = { egress_ip = "192.168.9.80" }\n    "cp-1" = { egress_ip = "192.168.9.81" }',
        )
        msgs = egressmodel.diagnose(two, GREEN_POLICIES, GREEN_LB)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("but no CiliumEgressGatewayPolicy", msgs[0])
        self.assertIn("PROXIED", msgs[0])

    def test_selector_host_missing_and_mismatch(self):
        missing = policy_doc(src_hosts=[None])
        m1 = egressmodel.diagnose(GREEN_TF, [("p.yaml", [missing])], GREEN_LB)
        self.assertTrue(any("selectors[].nodeSelector names no" in m for m in m1), m1)

        mismatch = policy_doc(src_hosts=["home-cp-1"], gw_host="home-cp-0")
        m2 = egressmodel.diagnose(GREEN_TF, [("p.yaml", [mismatch])], GREEN_LB)
        self.assertEqual(len(m2), 1, m2)
        self.assertIn("gates pods on ['home-cp-1'] but egresses through gateway node 'home-cp-0'", m2[0])

    def test_duplicate_policy_host_and_ip(self):
        p1 = policy_doc(name="p1", src_hosts=["home-cp-0"], gw_host="home-cp-0", egress_ip="192.168.9.80")
        p2 = policy_doc(name="p2", src_hosts=["home-cp-0"], gw_host="home-cp-0", egress_ip="192.168.9.80")
        msgs = egressmodel.diagnose(GREEN_TF, [("p.yaml", [p1, p2])], GREEN_LB)
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("is named by 2 policies", msgs[0])
        self.assertIn("ARP fight", msgs[1])

    def test_a_policy_document_shape_is_named_and_declines_the_comparison(self):
        """A document this model cannot read names the field and declines comparison."""
        cases = (
            ({"spec": 7}, "policy document #1: spec"),
            ({"spec": {"selectors": 7}}, "policy document #1: spec.selectors"),
            ({"spec": {"selectors": [7]}}, "policy document #1: spec.selectors[0]"),
            ({"spec": {"egressGateway": 7}}, "policy document #1: spec.egressGateway"),
            (
                {"spec": {"egressGateway": {"nodeSelector": 7}}},
                "policy document #1: spec.egressGateway.nodeSelector",
            ),
            (
                {"spec": {"selectors": [{"nodeSelector": {"matchLabels": 7}}]}},
                "policy document #1: spec.selectors[0].nodeSelector.matchLabels",
            ),
        )
        for patch, field in cases:
            doc = {"apiVersion": "cilium.io/v2", "kind": "CiliumEgressGatewayPolicy", **patch}
            msgs = egressmodel.diagnose(GREEN_TF, [("p.yaml", [doc])], GREEN_LB)
            shape_msgs = [m for m in msgs if "not the" not in m and "not a " in m and field in m]
            self.assertEqual(len(shape_msgs), 1, (patch, msgs))
            self.assertFalse(any("no CiliumEgressGatewayPolicy" in m for m in msgs), (patch, msgs))

    def test_an_unreadable_policy_name_costs_the_name_not_the_comparison(self):
        """`metadata: 7` is named, and sibling duplicate-IP / comparison checks survive."""
        blind = policy_doc(src_hosts=["home-cp-1"], gw_host="home-cp-1", egress_ip="192.168.9.80")
        blind["metadata"] = 7
        siblings = [
            policy_doc(name=f"p{i}", src_hosts=["home-cp-0"], gw_host="home-cp-0", egress_ip="192.168.9.80")
            for i in (1, 2)
        ]
        msgs = egressmodel.diagnose(GREEN_TF, [("p.yaml", [blind, *siblings])], GREEN_LB)
        self.assertTrue(any("`metadata` is int, not a mapping" in m for m in msgs), msgs)
        self.assertTrue(any("ARP fight" in m for m in msgs), msgs)

    def test_table_and_policy_comparison_directions(self):
        mismatch_pol = policy_doc(egress_ip="192.168.9.81")
        orphan_pol = policy_doc(name="orphan", src_hosts=["home-cp-9"], gw_host="home-cp-9", egress_ip="192.168.9.82")
        m1 = egressmodel.diagnose(GREEN_TF, [("p.yaml", [mismatch_pol, orphan_pol])], GREEN_LB)
        self.assertEqual(len(m1), 2, m1)
        self.assertIn("egress mismatch for home-cp-0", m1[0])
        self.assertIn("names hostname home-cp-9, which is not in the node table", m1[1])

        unquoted_tf = GREEN_TF.replace('"192.168.9.80"', "var.some_ip")
        m2 = egressmodel.diagnose(unquoted_tf, GREEN_POLICIES, GREEN_LB)
        self.assertEqual(len(m2), 2, m2)
        self.assertIn("not a quoted string", m2[0])
        self.assertIn("not in the node table", m2[1])

    def test_caller_paths_parameterize_diagnostic_labels(self):
        paths = egressmodel.EgressPaths(
            variables="custom/vars.tf",
            policy_dir="custom/policies",
            lb_pool="custom/pool.yaml",
        )
        msgs = egressmodel.diagnose(
            GREEN_TF.replace('variable "nodes"', 'variable "other"'),
            [],
            GREEN_LB,
            paths=paths,
        )
        self.assertTrue(any(m.startswith("custom/vars.tf:") for m in msgs), msgs)
        self.assertTrue(any(m.startswith("custom/policies/") for m in msgs), msgs)


class RealFilesAndTotalTest(unittest.TestCase):
    """Real repository files pass cleanly, and garbage inputs never raise."""

    def test_real_repository_files_read_clean(self):
        tf_text = (REPO / "terraform/variables.tf").read_text(encoding="utf-8")
        policy_docs = list(
            yamlio.load_all(
                (REPO / "infrastructure/egress-gateway/egress-gateway-policy.yaml").read_text(encoding="utf-8")
            )
        )
        ippool = yamlio.load((REPO / "infrastructure/cilium/ippool.yaml").read_text(encoding="utf-8"))
        lb_ranges = [
            (str(b["start"]), str(b["stop"])) for b in (ippool.get("spec") or {}).get("blocks") or []
        ]
        msgs = egressmodel.diagnose(
            tf_text,
            [("infrastructure/egress-gateway/egress-gateway-policy.yaml", policy_docs)],
            lb_ranges,
            paths=egressmodel.EgressPaths(
                variables="terraform/variables.tf",
                policy_dir="infrastructure/egress-gateway",
                lb_pool="infrastructure/cilium/ippool.yaml",
            ),
        )
        self.assertEqual(msgs, ())

    def test_malformed_inputs_never_raise(self):
        broken_tf = ("", "{", 'variable "nodes" {', 'variable "egress_pool" { default = "x"', "\x00")
        broken_docs = (
            None,
            "not-a-dict",
            {"kind": "CiliumEgressGatewayPolicy", "metadata": "bad", "spec": "bad"},
            {"kind": "CiliumEgressGatewayPolicy", "spec": {"selectors": "bad", "egressGateway": 5}},
        )
        for tf in broken_tf:
            msgs = egressmodel.diagnose(tf, [("broken.yaml", broken_docs)], [("bad", "range")])
            self.assertIsInstance(msgs, tuple)
            self.assertTrue(all(isinstance(m, str) for m in msgs))


if __name__ == "__main__":
    unittest.main()
