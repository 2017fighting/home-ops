#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The Egress Model's contract (`scripts/egressmodel.py`): pure inputs in, model out.

SEAM — `egressmodel.read(tf_text, policy_files, lb_ranges)`. Every case here names a shape
of Terraform HCL, CIDR bounds, or parsed policy documents without needing a repository
fixture tree (`FixtureTree` + `SPINE`), so a model failure lands here rather than in check
17's report wording. `test_lint.py` keeps the cross-module `Snapshot` and wording cases.

WHAT IS PINNED:

  * the module's DEPENDENCIES (stdlib + `tfread` only, by AST) and its reach (no `Finding`,
    no `Snapshot`, no `checks`, no hardcoded repository paths in code strings);
  * Terraform variable parsing (`cluster_name`, `egress_pool`, `nodes`): absent, empty,
    unbalanced, unrecognised, non-CIDR, IPv6, host-address normalization, and LB overlap
    across arbitrary IPv4 ranges (decoupled from Check 13's `POOL_PREFIX`);
  * node table bounds: capacity exceeded, duplicate `egress_ip`, invalid IP, outside pool;
  * policy document validation: empty policy files, missing selectors/host/IP, source vs
    gateway mismatch, duplicate host or IP across policies;
  * the policy document's OWN SHAPE: a `spec`, `egressGateway`, a `selectors` entry, its
    `nodeSelector` or its `matchLabels` in another shape is one `POLICY_SHAPE_UNMODELLED`
    (never an exception, never an empty default) and `policies_readable` declines the
    comparison, while an unreadable `metadata` costs the NAME alone and leaves every
    sibling's duplicate-host/duplicate-address finding weighed;
  * bidirectional table↔policy comparison and non-comparable skip when `nodes` or
    `cluster_name` could not be read;
  * the real repository files (`terraform/variables.tf`, `egress-gateway-policy.yaml`,
    `ippool.yaml`) as the anti-vacuous control;
  * totality: broken HCL and malformed policy structures never raise.

Usage: uv run --script scripts/tests/test_egressmodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import ast
import pathlib
import sys
import unittest

import yaml

SCRIPTS = pathlib.Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import egressmodel  # noqa: E402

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
    """The seam's shape: stdlib + tfread only, no Snapshot/Finding/paths."""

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
            imported - {"__future__", "ipaddress", "collections", "dataclasses", "enum", "tfread"},
            set(),
            "egressmodel may import stdlib and tfread only",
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
        model = egressmodel.read(GREEN_TF, GREEN_POLICIES, GREEN_LB)
        self.assertEqual(model.problems, ())
        self.assertTrue(model.comparable)
        self.assertEqual(str(model.pool), "192.168.9.80/30")
        self.assertEqual(model.cluster_prefix, "home")

    def test_missing_or_malformed_pool_cases(self):
        for old, new, reason in (
            ('variable "egress_pool"', 'variable "other"', egressmodel.Reason.VAR_ABSENT),
            ('default = "192.168.9.80/30"', 'default = ""', egressmodel.Reason.VAR_EMPTY),
            ('default = "192.168.9.80/30"', 'default = 42', egressmodel.Reason.VAR_UNRECOGNISED),
            ('default = "192.168.9.80/30"', 'default = "bad-cidr"', egressmodel.Reason.POOL_NOT_CIDR),
            ('default = "192.168.9.80/30"', 'default = "fd00::/120"', egressmodel.Reason.POOL_NOT_IPV4),
        ):
            model = egressmodel.read(GREEN_TF.replace(old, new, 1), GREEN_POLICIES, GREEN_LB)
            self.assertIn(reason, [p.reason for p in model.problems], (old, new))

    def test_host_address_pool_reports_and_still_bounds_table(self):
        tf = GREEN_TF.replace("192.168.9.80/30", "192.168.9.82/30")
        model = egressmodel.read(tf, GREEN_POLICIES, GREEN_LB)
        self.assertEqual([p.reason for p in model.problems], [egressmodel.Reason.POOL_NOT_NETWORK_ADDRESS])
        self.assertEqual(str(model.pool), "192.168.9.80/30")

    def test_lb_overlap_works_for_arbitrary_subnets(self):
        tf = GREEN_TF.replace("192.168.9.80/30", "10.0.5.0/28").replace("192.168.9.80", "10.0.5.2")
        policies = [("policy.yaml", [policy_doc(egress_ip="10.0.5.2")])]
        model = egressmodel.read(tf, policies, [("10.0.5.10", "10.0.5.20")])
        self.assertEqual([p.reason for p in model.problems], [egressmodel.Reason.POOL_OVERLAPS_LB])

    def test_node_bounds_capacity_duplicates_and_outside_pool(self):
        tf = GREEN_TF.replace(
            '"cp-0" = { egress_ip = "192.168.9.80" }',
            '"cp-0" = { egress_ip = "192.168.9.80" }\n'
            '    "cp-1" = { egress_ip = "192.168.9.80" }\n'
            '    "cp-2" = { egress_ip = "192.168.9.99" }\n'
            '    "cp-3" = { egress_ip = "bad-ip" }\n'
            '    "cp-4" = { egress_ip = "192.168.9.81" }',
        )
        model = egressmodel.read(tf, GREEN_POLICIES, GREEN_LB)
        reasons = {p.reason for p in model.problems}
        self.assertTrue(
            {
                egressmodel.Reason.POOL_CAPACITY_EXCEEDED,
                egressmodel.Reason.NODE_DUPLICATE_IP,
                egressmodel.Reason.NODE_IP_OUTSIDE_POOL,
                egressmodel.Reason.NODE_IP_INVALID,
            }
            <= reasons,
            reasons,
        )

    def test_unreadable_nodes_skips_comparison(self):
        tf = GREEN_TF.replace('variable "nodes"', 'variable "nodes_other"')
        model = egressmodel.read(tf, GREEN_POLICIES, GREEN_LB)
        self.assertFalse(model.comparable)
        self.assertEqual([p.reason for p in model.problems], [egressmodel.Reason.VAR_ABSENT])


class PolicyAndComparisonTest(unittest.TestCase):
    """Policy shape invariants and bidirectional table↔policy checks."""

    def test_empty_policy_files_and_missing_fields(self):
        model = egressmodel.read(GREEN_TF, [], GREEN_LB)
        self.assertEqual(
            [p.reason for p in model.problems],
            [egressmodel.Reason.NO_POLICY_FILES, egressmodel.Reason.NODE_MISSING_POLICY],
        )

        bad = policy_doc(src_hosts=[], gw_host=None, egress_ip=None)
        model = egressmodel.read(GREEN_TF, [("bad.yaml", [bad])], GREEN_LB)
        self.assertEqual(
            {p.reason for p in model.problems},
            {
                egressmodel.Reason.POLICY_NO_SELECTORS,
                egressmodel.Reason.POLICY_GATEWAY_MISSING_HOST,
                egressmodel.Reason.POLICY_MISSING_IP,
                egressmodel.Reason.NODE_MISSING_POLICY,
            },
        )

    def test_selector_host_missing_and_mismatch(self):
        missing = policy_doc(src_hosts=[None])
        m1 = egressmodel.read(GREEN_TF, [("p.yaml", [missing])], GREEN_LB)
        self.assertIn(egressmodel.Reason.POLICY_SELECTOR_MISSING_HOST, [p.reason for p in m1.problems])

        mismatch = policy_doc(src_hosts=["home-cp-1"], gw_host="home-cp-0")
        m2 = egressmodel.read(GREEN_TF, [("p.yaml", [mismatch])], GREEN_LB)
        self.assertEqual([p.reason for p in m2.problems], [egressmodel.Reason.POLICY_SELECTOR_MISMATCH])

    def test_duplicate_policy_host_and_ip(self):
        p1 = policy_doc(name="p1", src_hosts=["home-cp-0"], gw_host="home-cp-0", egress_ip="192.168.9.80")
        p2 = policy_doc(name="p2", src_hosts=["home-cp-0"], gw_host="home-cp-0", egress_ip="192.168.9.80")
        model = egressmodel.read(GREEN_TF, [("p.yaml", [p1, p2])], GREEN_LB)
        self.assertEqual(
            [p.reason for p in model.problems],
            [egressmodel.Reason.POLICY_DUPLICATE_HOST, egressmodel.Reason.POLICY_DUPLICATE_IP],
        )

    def test_a_policy_document_shape_is_named_and_declines_the_comparison(self):
        """A document this model cannot read is a REASON, and the comparison steps back.

        Each level a policy document can get wrong — `spec`, `egressGateway`, a `selectors`
        entry, its `nodeSelector`, its `matchLabels`, the `selectors` list itself — is read
        once: the field is named with what it met, and `policies_readable` goes False, so the
        missing row cannot become "this node has no policy" (the accusation the node table's
        own decline exists to prevent, arriving from the policy side). No empty default stands
        in for a value nobody read.
        """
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
            model = egressmodel.read(GREEN_TF, [("p.yaml", [doc])], GREEN_LB)
            shapes = [p for p in model.problems if p.reason is egressmodel.Reason.POLICY_SHAPE_UNMODELLED]
            self.assertEqual(len(shapes), 1, (patch, model.problems))
            self.assertEqual(shapes[0].met[0], field, patch)
            self.assertFalse(model.policies_readable, patch)
            self.assertFalse(model.comparable, patch)
            self.assertNotIn(
                egressmodel.Reason.NODE_MISSING_POLICY, [p.reason for p in model.problems], patch
            )

    def test_an_unreadable_policy_name_costs_the_name_not_the_comparison(self):
        """`metadata: 7` is named, and what can be said about the ROW survives it.

        The comparison reads `gateway_host` and `egress_ip` off a row; a policy's NAME is not
        one of them. So an unreadable name is quoted by document number, and the duplicate
        address two readable siblings claim is still reported — a name must not decide what
        can be said about a neighbour.
        """
        blind = policy_doc(src_hosts=["home-cp-1"], gw_host="home-cp-1", egress_ip="192.168.9.80")
        blind["metadata"] = 7
        siblings = [
            policy_doc(name=f"p{i}", src_hosts=["home-cp-0"], gw_host="home-cp-0", egress_ip="192.168.9.80")
            for i in (1, 2)
        ]
        model = egressmodel.read(GREEN_TF, [("p.yaml", [blind, *siblings])], GREEN_LB)
        names = [p for p in model.problems if p.reason is egressmodel.Reason.POLICY_NAME_SHAPE_UNMODELLED]
        self.assertEqual([p.met[0] for p in names], ["metadata"])
        self.assertTrue(model.policies_readable)
        self.assertIn(egressmodel.Reason.POLICY_DUPLICATE_IP, [p.reason for p in model.problems])
        self.assertIn("document #1", [row.name for row in model.policies])

    def test_table_and_policy_comparison_directions(self):
        mismatch_pol = policy_doc(egress_ip="192.168.9.81")
        orphan_pol = policy_doc(name="orphan", src_hosts=["home-cp-9"], gw_host="home-cp-9", egress_ip="192.168.9.82")
        m1 = egressmodel.read(GREEN_TF, [("p.yaml", [mismatch_pol, orphan_pol])], GREEN_LB)
        self.assertEqual(
            [p.reason for p in m1.problems],
            [egressmodel.Reason.NODE_POLICY_IP_MISMATCH, egressmodel.Reason.ORPHAN_POLICY],
        )

        unquoted_tf = GREEN_TF.replace('"192.168.9.80"', "var.some_ip")
        m2 = egressmodel.read(unquoted_tf, GREEN_POLICIES, GREEN_LB)
        self.assertEqual(
            [p.reason for p in m2.problems],
            [egressmodel.Reason.NODE_IP_UNQUOTED, egressmodel.Reason.ORPHAN_POLICY],
        )


class RealFilesAndTotalTest(unittest.TestCase):
    """Real repository files pass cleanly, and garbage inputs never raise."""

    def test_real_repository_files_read_clean(self):
        tf_text = (REPO / "terraform/variables.tf").read_text(encoding="utf-8")
        policy_docs = list(
            yaml.safe_load_all(
                (REPO / "infrastructure/egress-gateway/egress-gateway-policy.yaml").read_text(encoding="utf-8")
            )
        )
        ippool = yaml.safe_load((REPO / "infrastructure/cilium/ippool.yaml").read_text(encoding="utf-8"))
        lb_ranges = [
            (str(b["start"]), str(b["stop"])) for b in (ippool.get("spec") or {}).get("blocks") or []
        ]
        model = egressmodel.read(
            tf_text,
            [("infrastructure/egress-gateway/egress-gateway-policy.yaml", policy_docs)],
            lb_ranges,
        )
        self.assertEqual(model.problems, ())
        self.assertEqual(len(model.policies), 3)

    def test_malformed_inputs_never_raise(self):
        broken_tf = ("", "{", 'variable "nodes" {', 'variable "egress_pool" { default = "x"', "\x00")
        broken_docs = (
            None,
            "not-a-dict",
            {"kind": "CiliumEgressGatewayPolicy", "metadata": "bad", "spec": "bad"},
            {"kind": "CiliumEgressGatewayPolicy", "spec": {"selectors": "bad", "egressGateway": 5}},
        )
        for tf in broken_tf:
            model = egressmodel.read(tf, [("broken.yaml", broken_docs)], [("bad", "range")])
            self.assertIsInstance(model, egressmodel.EgressModel)


if __name__ == "__main__":
    unittest.main()
