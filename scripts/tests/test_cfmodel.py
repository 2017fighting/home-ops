#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The Cloudflare Model's contract (scripts/cfmodel.py, #404): text in, a model out.

SEAM — `read(locals_text, zone)`. One case here names a SHAPE OF TEXT, not a damaged
repository, so a failure lands in the module that broke rather than in check 18's wording.
That is why this is its own suite and its own stage: `test_lint.py`'s `CloudflareEdgeTest`
keeps the cases that need rows and routes (the comparison), and this file keeps the ones
that need nothing but a string.

WHAT IS PINNED, in the order the classes appear below:

  * the module's DEPENDENCIES (stdlib + `tfread` only, by AST) and its reach (no
    `Finding`, no path, no `Snapshot`) — the seam is only real if the module cannot read
    the world;
  * the block-level refusals, each ONE problem and a model that knows nothing;
  * the derivation's inputs: a name gone, a token dropped, a `local.` that was never
    declared;
  * the exception sets: expand, keep a real empty set distinct from an absent one, fail
    CLOSED on a shape they do not model, and report a member they cannot expand without
    discarding the rest of the list;
  * the derived sets: a literal member, an operator swap, a filter that stops placing a
    route under its row;
  * the class filter: both polarities as written, an empty class list, an inverted one;
  * the PLACEMENT LATTICE — the whole safety argument — one case per line;
  * the real `terraform/cloudflare/locals.tf`, so a case that passes because nothing was
    read cannot pass the suite;
  * the report order, and totality: every string, every zone, never a traceback.

Usage: uv run --script scripts/tests/test_cfmodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import ast
import pathlib
import sys
import unittest

SCRIPTS = pathlib.Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import cfmodel  # noqa: E402

ZONE = "example.com"

# The derivation the real `locals.tf` writes, reduced to one attribute per surface. Every
# case below is this string with ONE anchored edit, so a case that reports two problems is
# reporting a real second consequence rather than a fixture that was already broken.
GREEN = """\
locals {
  repo = "${path.module}/../.."

  app_rows   = { for r in yamldecode(file("${local.repo}/clusters/home/app-registry.yaml")).spec.inputs : r.name => r }
  infra_rows = { for r in yamldecode(file("${local.repo}/clusters/home/infra-pivot.yaml")).spec.inputs : r.name => r }

  app_hosts = {
    for f in fileset("${local.repo}/apps", "*/httproute.yaml") :
    dirname(f) => try(yamldecode(file("${local.repo}/apps/${f}")).spec.hostnames, [])
  }
  infra_hosts = {
    for f in fileset("${local.repo}/infrastructure", "*/httproute.yaml") :
    dirname(f) => try(yamldecode(file("${local.repo}/infrastructure/${f}")).spec.hostnames, [])
  }

  gate_class = merge(
    { for name, row in local.app_rows : name => try(row.edge, "") },
    { for name, row in local.infra_rows : name => try(row.edge, "") },
  )

  all_route_hosts = merge(local.app_hosts, local.infra_hosts)

  bypass_hosts = toset(flatten([
    for owner, hosts in local.all_route_hosts : hosts
    if contains(["native", "machine"], lookup(local.gate_class, owner, ""))
  ]))

  extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])
  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])

  bypass_host_list = sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))

  gated_hosts = setunion(
    toset(flatten([
      for owner, hosts in local.all_route_hosts : hosts
      if !contains(["native", "machine"], lookup(local.gate_class, owner, ""))
    ])),
    local.extra_gated_hosts,
  )
}
"""


class ModelCase(unittest.TestCase):
    """One string (usually `GREEN` with one edit) and the model it reads to."""

    def read(self, text: str = GREEN, zone: str | None = ZONE) -> cfmodel.CfModel:
        return cfmodel.read(text, zone)

    def surface(self, model: cfmodel.CfModel, which: cfmodel.Surface) -> cfmodel.SurfaceModel:
        return model.surface(which)

    def access(self, model: cfmodel.CfModel) -> cfmodel.SurfaceModel:
        return model.surface(cfmodel.Surface.ACCESS_APPLICATION)

    def waf(self, model: cfmodel.CfModel) -> cfmodel.SurfaceModel:
        return model.surface(cfmodel.Surface.WAF_SKIP)

    def reasons(self, model: cfmodel.CfModel) -> list[cfmodel.Reason]:
        return [p.reason for p in model.problems]

    def edit(self, old: str, new: str) -> str:
        self.assertIn(old, GREEN, "the case patches an anchor the green text does not have")
        return GREEN.replace(old, new, 1)


class InterfaceTest(unittest.TestCase):
    """The seam's own shape: what it may import, and what it must never do."""

    SOURCE = (SCRIPTS / "cfmodel.py").read_text(encoding="utf-8")
    TREE = ast.parse(SOURCE)

    def test_imports_the_standard_library_and_tfread_and_nothing_else(self):
        """The dependency list IS the reach: no `checks`, no `lintrepo`, no filesystem."""
        imported: set[str] = set()
        for node in ast.walk(self.TREE):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module.split(".")[0])
        self.assertEqual(
            imported - {"__future__", "re", "dataclasses", "enum", "typing", "tfread"},
            set(),
            "cfmodel may import the standard library and tfread only",
        )

    def test_holds_no_finding_and_no_snapshot(self):
        """No report type crosses this seam: the module answers Problems, and nothing else."""
        names = {node.id for node in ast.walk(self.TREE) if isinstance(node, ast.Name)}
        names |= {node.attr for node in ast.walk(self.TREE) if isinstance(node, ast.Attribute)}
        for forbidden in ("Finding", "Snapshot", "CannotRun", "lintrepo", "checks"):
            self.assertNotIn(forbidden, names)

    def test_no_code_string_names_a_repository_path(self):
        """A path in a docstring is history; a path in a VALUE would be a dependency."""
        docstrings = set()
        for node in ast.walk(self.TREE):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and node.body:
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                    docstrings.add(id(first.value))
        for node in ast.walk(self.TREE):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) in docstrings:
                    continue
                self.assertNotIn("terraform/", node.value, "the model must not name a path")

    def test_the_green_text_is_what_the_model_expects(self):
        """The control: the reduced real derivation reads with nothing to report."""
        model = cfmodel.read(GREEN, ZONE)
        self.assertEqual(model.problems, ())
        self.assertTrue(model.surface(cfmodel.Surface.ACCESS_APPLICATION).knowable)
        self.assertTrue(model.surface(cfmodel.Surface.WAF_SKIP).knowable)

    def test_same_text_answers_an_equal_model(self):
        self.assertEqual(cfmodel.read(GREEN, ZONE), cfmodel.read(GREEN, ZONE))


class BlockTest(ModelCase):
    """No readable `locals` block: one problem, and a model that knows nothing."""

    def test_a_text_with_no_locals_block(self):
        model = self.read("resource \"x\" \"y\" {}\n")
        self.assertEqual(self.reasons(model), [cfmodel.Reason.NO_LOCALS_BLOCK])
        self.assertFalse(self.access(model).knowable)
        self.assertFalse(self.waf(model).knowable)

    def test_braces_that_never_close(self):
        model = self.read("locals {\n  a = 1\n")
        self.assertEqual(self.reasons(model), [cfmodel.Reason.UNBALANCED_LOCALS])

    def test_a_body_the_reader_cannot_attribute(self):
        model = self.read("locals {\n  a = <<EOF\n  text\n  EOF\n}\n")
        self.assertEqual(self.reasons(model), [cfmodel.Reason.UNREADABLE_LOCALS_BODY])
        self.assertIsNone(self.access(model).handwritten)
        self.assertIsNone(self.waf(model).handwritten)

    def test_a_block_failure_is_one_problem_not_one_per_surface(self):
        """The block is one cause: five attributes do not each get a refusal."""
        model = self.read("locals {\n")
        self.assertEqual(len(model.problems), 1)


class InputTest(ModelCase):
    """The derivation's provenance: a name gone, a token dropped, a reference dangling."""

    def test_a_modelled_attribute_that_is_gone(self):
        model = self.read(self.edit(
            "  gate_class = merge(", "  gate_class_renamed = merge("
        ))
        self.assertIn(cfmodel.Reason.INPUT_ABSENT, self.reasons(model))
        absent = [p for p in model.problems if p.reason is cfmodel.Reason.INPUT_ABSENT][0]
        self.assertEqual(absent.where, "gate_class")

    def test_a_derived_set_that_is_gone_is_still_reported(self):
        """Its tokens are no longer asserted; its ABSENCE still is — and the surface dies."""
        model = self.read(self.edit(
            '''  gated_hosts = setunion(
    toset(flatten([
      for owner, hosts in local.all_route_hosts : hosts
      if !contains(["native", "machine"], lookup(local.gate_class, owner, ""))
    ])),
    local.extra_gated_hosts,
  )
''',
            "",
        ))
        absent = [p for p in model.problems if p.reason is cfmodel.Reason.INPUT_ABSENT]
        self.assertEqual([p.where for p in absent], ["gated_hosts"])
        self.assertFalse(self.access(model).knowable)

    def test_an_attribute_that_stops_naming_an_input(self):
        model = self.read(self.edit('"*/httproute.yaml") :', '"*/routes.yaml") :'))
        dropped = [p for p in model.problems if p.reason is cfmodel.Reason.INPUT_DROPPED]
        self.assertTrue(dropped, self.reasons(model))
        self.assertEqual(dropped[0].where, "app_hosts")
        self.assertIn("*/httproute.yaml", dropped[0].met)

    def test_a_local_the_block_never_declares(self):
        model = self.read(self.edit(
            "  all_route_hosts = merge(local.app_hosts, local.infra_hosts)",
            "  all_route_hosts = merge(local.app_hosts, local.nowhere)",
        ))
        dangling = [p for p in model.problems if p.reason is cfmodel.Reason.DANGLING_LOCAL]
        self.assertTrue(dangling, self.reasons(model))
        self.assertEqual([p.met[0] for p in dangling], ["nowhere"])


class ExceptionSetTest(ModelCase):
    """The hand-written half: legitimate INPUTS, read closed, failing closed."""

    def test_a_readable_set_expands_the_zone(self):
        model = self.read()
        self.assertEqual(self.access(model).handwritten, frozenset({"router-ssh.example.com"}))
        self.assertEqual(self.waf(model).handwritten, frozenset({"router-ssh.example.com"}))

    def test_an_empty_set_is_a_real_empty_set(self):
        """`toset([])` is present and empty; a missing attribute is None. Not the same fact."""
        model = self.read(self.edit(
            'extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])',
            "extra_gated_hosts  = toset([])",
        ))
        self.assertEqual(self.access(model).handwritten, frozenset())
        self.assertTrue(self.access(model).knowable)

    def test_an_absent_set_is_unknown_never_empty(self):
        model = self.read(self.edit(
            '  extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])\n', ""
        ))
        self.assertIsNone(self.access(model).handwritten)
        self.assertIn(cfmodel.Reason.EXCEPTION_SET_ABSENT, self.reasons(model))

    def test_a_set_built_from_a_variable_is_not_read_as_its_literals(self):
        """The #333 reproduction: reading the literals beside an unseen piece went green."""
        model = self.read(self.edit(
            'extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            "extra_bypass_hosts = toset(var.tunnel_exceptions)",
        ))
        self.assertIsNone(self.waf(model).handwritten)
        shape = [p for p in model.problems if p.reason is cfmodel.Reason.EXCEPTION_SHAPE_UNMODELLED]
        self.assertEqual(shape[0].where, "extra_bypass_hosts")
        self.assertIn("var.tunnel_exceptions", shape[0].met)

    def test_a_set_partly_built_from_a_variable_is_not_read_either(self):
        model = self.read(self.edit(
            'extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            'extra_bypass_hosts = setunion(toset(["router-ssh.${var.zone_name}"]), var.more)',
        ))
        self.assertIsNone(self.waf(model).handwritten)
        shape = [p for p in model.problems if p.reason is cfmodel.Reason.EXCEPTION_SHAPE_UNMODELLED]
        self.assertIn("var.more", shape[0].met)

    def test_one_unresolvable_member_keeps_the_rest_of_the_set(self):
        """A member is unknown; the SET is still read. Two different facts."""
        model = self.read(self.edit(
            'extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])',
            'extra_gated_hosts  = toset(["router-ssh.${var.zone_name}", "x.${var.other}"])',
        ))
        self.assertIn(cfmodel.Reason.EXCEPTION_MEMBER_UNRESOLVED, self.reasons(model))
        self.assertEqual(self.access(model).handwritten, frozenset({"router-ssh.example.com"}))

    def test_a_wildcard_is_the_retired_gate(self):
        model = self.read(self.edit(
            'extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])',
            'extra_gated_hosts  = toset(["*.${var.zone_name}"])',
        ))
        self.assertIn(cfmodel.Reason.EXCEPTION_MEMBER_WILDCARD, self.reasons(model))
        self.assertEqual(self.access(model).handwritten, frozenset())

    def test_a_member_outside_the_zone_exempts_nothing(self):
        model = self.read(self.edit(
            'extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])',
            'extra_gated_hosts  = toset(["router-ssh.example.net"])',
        ))
        self.assertIn(cfmodel.Reason.EXCEPTION_MEMBER_OUTSIDE_ZONE, self.reasons(model))


class DerivedSetTest(ModelCase):
    """The enforced half: a typed-in name, an operator swap, a filter that stopped working."""

    def test_a_zone_name_typed_into_a_derived_set(self):
        model = self.read(self.edit(
            "    local.extra_gated_hosts,\n  )",
            '    local.extra_gated_hosts,\n    toset(["smuggled.${var.zone_name}"]),\n  )',
        ))
        literal = [p for p in model.problems if p.reason is cfmodel.Reason.DERIVED_MEMBER_LITERAL]
        self.assertEqual(literal[0].where, "gated_hosts")
        self.assertEqual(literal[0].met, ("smuggled.example.com",))

    def test_a_literal_member_does_not_get_the_shape_refusal_too(self):
        """One edit, one finding: the attribute is already reported more specifically."""
        model = self.read(self.edit(
            "    local.extra_gated_hosts,\n  )",
            '    local.extra_gated_hosts,\n    toset(["smuggled.${var.zone_name}"]),\n  )',
        ))
        self.assertEqual(
            [r for r in self.reasons(model) if r is cfmodel.Reason.SET_SHAPE_UNMODELLED], []
        )

    def test_a_union_that_subtracts_the_exceptions_is_unknown_not_empty(self):
        """A8: `setsubtract` keeps every token and inverts the surface."""
        model = self.read(self.edit(
            "  gated_hosts = setunion(", "  gated_hosts = setsubtract("
        ))
        shape = [p for p in model.problems if p.reason is cfmodel.Reason.SET_SHAPE_UNMODELLED]
        self.assertEqual(shape[0].where, "gated_hosts")
        self.assertEqual(shape[0].met, ("setsubtract",))
        self.assertFalse(self.access(model).knowable)
        self.assertIsNone(self.access(model).filter)

    def test_an_intersection_on_the_waf_skip_is_unknown_not_empty(self):
        model = self.read(self.edit(
            "sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))",
            "sort(tolist(setintersection(local.bypass_hosts, local.extra_bypass_hosts)))",
        ))
        shape = [p for p in model.problems if p.reason is cfmodel.Reason.SET_SHAPE_UNMODELLED]
        self.assertEqual(shape[0].where, "bypass_host_list")
        self.assertEqual(shape[0].met, ("setintersection",))
        self.assertFalse(self.waf(model).knowable)

    def test_the_waf_skip_needs_both_of_its_expressions(self):
        """`bypass_hosts` fine, the rendered rule refused: the surface is still unread."""
        model = self.read(self.edit(
            "sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))",
            "toset([local.bypass_hosts])",
        ))
        self.assertIsNotNone(self.waf(model).filter)  # the comprehension itself read fine
        self.assertFalse(self.waf(model).knowable)


class FilterTest(ModelCase):
    """The class filter: read AS WRITTEN, and judged against the surface's Gate Class."""

    def test_both_polarities_are_read_as_written(self):
        model = self.read()
        waf = self.waf(model).filter
        access = self.access(model).filter
        assert waf is not None and access is not None
        self.assertTrue(waf.keeps("native"))
        self.assertTrue(waf.keeps("machine"))
        self.assertFalse(waf.keeps("gated"))
        self.assertFalse(access.keeps("native"))
        self.assertTrue(access.keeps("gated"))
        self.assertTrue(access.keeps("sso"))

    def test_a_negation_added_to_the_waf_filter_is_reported_and_still_read(self):
        model = self.read(self.edit(
            '    if contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
            '    if !contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
        ))
        polarity = [p for p in model.problems if p.reason is cfmodel.Reason.POLARITY_INVERTED]
        self.assertEqual(polarity[0].where, "bypass_hosts")
        self.assertTrue(polarity[0].negated)
        # ... and the filter is still exposed as written, which is what lets the
        # comparison place hosts by the file rather than by what the check assumes.
        waf = self.waf(model).filter
        assert waf is not None
        self.assertFalse(waf.keeps("native"))

    def test_a_negation_dropped_from_the_access_filter_is_reported(self):
        model = self.read(self.edit(
            '      if !contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
            '      if contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
        ))
        polarity = [p for p in model.problems if p.reason is cfmodel.Reason.POLARITY_INVERTED]
        self.assertEqual(polarity[0].where, "gated_hosts")
        self.assertFalse(polarity[0].negated)

    def test_an_empty_class_list_names_nothing(self):
        model = self.read(self.edit(
            '    if contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
            '    if contains([], lookup(local.gate_class, owner, ""))',
        ))
        self.assertIn(cfmodel.Reason.NO_CLASS_FILTER, self.reasons(model))
        waf = self.waf(model).filter
        assert waf is not None
        self.assertEqual(waf.classes, frozenset())
        self.assertFalse(waf.keeps("native"))


class PlacementTest(ModelCase):
    """The lattice: the whole safety argument, one line per branch."""

    def test_a_kept_class_is_present_and_an_unkept_one_absent(self):
        model = self.read()
        self.assertIs(model.placement(cfmodel.Surface.WAF_SKIP, "native", host="a"), cfmodel.Placement.PRESENT)
        self.assertIs(model.placement(cfmodel.Surface.WAF_SKIP, "sso", host="a"), cfmodel.Placement.ABSENT)
        self.assertIs(model.placement(cfmodel.Surface.ACCESS_APPLICATION, "sso", host="a"), cfmodel.Placement.PRESENT)
        self.assertIs(model.placement(cfmodel.Surface.ACCESS_APPLICATION, "native", host="a"), cfmodel.Placement.ABSENT)

    def test_a_hand_written_name_is_present_whatever_its_class(self):
        model = self.read()
        host = "router-ssh.example.com"
        for cls in ("gated", "sso", "native", "machine"):
            self.assertIs(
                model.placement(cfmodel.Surface.WAF_SKIP, cls, host=host), cfmodel.Placement.PRESENT
            )

    def test_an_unreadable_set_only_removes_certainty_one_way(self):
        """The composition is known: a kept host is PRESENT, an unkept one is UNKNOWABLE."""
        model = self.read(self.edit(
            '  extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])\n', ""
        ))
        self.assertIs(
            model.placement(cfmodel.Surface.ACCESS_APPLICATION, "sso", host="a"),
            cfmodel.Placement.PRESENT,
        )
        self.assertIs(
            model.placement(cfmodel.Surface.ACCESS_APPLICATION, "native", host="a"),
            cfmodel.Placement.UNKNOWABLE,
        )

    def test_an_unmodelled_composition_dominates_a_hand_written_name(self):
        """A8's whole point: a `setsubtract` can remove the exceptions, so nothing is known."""
        model = self.read(self.edit("  gated_hosts = setunion(", "  gated_hosts = setsubtract("))
        self.assertIs(
            model.placement(cfmodel.Surface.ACCESS_APPLICATION, "gated", host="router-ssh.example.com"),
            cfmodel.Placement.UNKNOWABLE,
        )

    def test_placement_is_unknowable_exactly_when_the_surface_is_not_knowable(self):
        """The invariant, over every fixture this file builds."""
        for text in (GREEN, self.edit("  gated_hosts = setunion(", "  gated_hosts = setsubtract("),
                     self.edit("sort(tolist(setunion(", "toset(setunion(")):
            model = self.read(text)
            for which in (cfmodel.Surface.ACCESS_APPLICATION, cfmodel.Surface.WAF_SKIP):
                placements = {
                    model.placement(which, cls, host=h)
                    for cls in ("gated", "sso", "native", "machine")
                    for h in ("a", "router-ssh.example.com")
                }
                self.assertEqual(
                    cfmodel.Placement.UNKNOWABLE not in placements,
                    model.surface(which).knowable and model.surface(which).handwritten is not None,
                    (which, placements),
                )

    def test_no_zone_places_nothing_and_reports_no_member(self):
        model = self.read(zone=None)
        for which in (cfmodel.Surface.ACCESS_APPLICATION, cfmodel.Surface.WAF_SKIP):
            self.assertIs(model.placement(which, "gated", host="a"), cfmodel.Placement.UNKNOWABLE)
        self.assertEqual(
            [r for r in self.reasons(model)
             if r in (cfmodel.Reason.EXCEPTION_MEMBER_WILDCARD,
                      cfmodel.Reason.EXCEPTION_MEMBER_OUTSIDE_ZONE,
                      cfmodel.Reason.EXCEPTION_MEMBER_UNRESOLVED)], []
        )

    def test_no_zone_still_judges_the_root(self):
        """The input and reference assertions do not need a hostname."""
        model = self.read(self.edit("  gate_class = merge(", "  gate_class_x = merge("), zone=None)
        self.assertIn(cfmodel.Reason.INPUT_ABSENT, self.reasons(model))


class OrderTest(ModelCase):
    """The order check 18 reports in, which is why this tuple must not be sorted."""

    def test_problems_come_out_in_report_order(self):
        model = self.read(
            self.edit(
                "  gate_class = merge(",
                "  gate_class_x = merge(\n    local.nowhere,",
            ).replace(
                'extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])',
                'extra_gated_hosts  = toset(["*.${var.zone_name}"])',
            )
        )
        order = [p.reason for p in model.problems]
        # One rename, and the references to the old name are the consequence: the input
        # assertion first (it names the attribute), then the dangling references (sorted
        # by attribute in file order — `gate_class` is read by two comprehensions), then
        # the member problems, then the composition. That is the report's order.
        self.assertEqual(order[0], cfmodel.Reason.INPUT_ABSENT)
        self.assertEqual(order[-1], cfmodel.Reason.EXCEPTION_MEMBER_WILDCARD)
        self.assertEqual(
            {r for r in order[1:-1]}, {cfmodel.Reason.DANGLING_LOCAL}
        )


class RealTreeTest(unittest.TestCase):
    """The control against the file that is actually there.

    A suite of strings can pass while reading nothing; this case cannot. It also fails
    when the real derivation changes shape — which is the moment a human must teach the
    model, and is exactly the drift `TF_DERIVATION` used to catch by token.
    """

    def test_the_real_derivation_reads_clean(self):
        text = (REPO / "terraform/cloudflare/locals.tf").read_text(encoding="utf-8")
        model = cfmodel.read(text, ZONE)
        self.assertEqual(model.problems, ())
        self.assertTrue(model.surface(cfmodel.Surface.ACCESS_APPLICATION).knowable)
        self.assertTrue(model.surface(cfmodel.Surface.WAF_SKIP).knowable)
        self.assertIs(
            model.placement(cfmodel.Surface.WAF_SKIP, "native", host="a"), cfmodel.Placement.PRESENT
        )
        self.assertIs(
            model.placement(cfmodel.Surface.ACCESS_APPLICATION, "native", host="a"),
            cfmodel.Placement.ABSENT,
        )


BROKEN = (
    "",
    "{",
    "locals {",
    "locals {}",
    "locals { a = ",
    'locals { a = "unclosed }',
    "locals { a = <<EOF\n}\n",
    "\x00",
    "locals {\n  a = 1\n}\nlocals {\n  b = 2\n}\n",
    'locals { extra_gated_hosts = toset(["*.${var.zone_name}"]) }',
    'locals { gated_hosts = setsubtract(x, y) }',
)


class TotalTest(unittest.TestCase):
    """The lint's contract at the module that has to honour it: no traceback, ever."""

    def test_every_broken_text_answers_a_model(self):
        for text in BROKEN:
            for zone in (ZONE, None):
                model = cfmodel.read(text, zone)
                self.assertIsInstance(model, cfmodel.CfModel, (text, zone))
                self.assertEqual(len(model.surfaces), 2, (text, zone))
                for problem in model.problems:
                    self.assertIsInstance(problem.reason, cfmodel.Reason)

    def test_an_exception_set_is_fed_by_its_surface_and_no_other(self):
        """The declaration is checked, not assumed: attribute → surface is one mapping."""
        self.assertEqual(cfmodel.EXCEPTION_SETS["extra_gated_hosts"], cfmodel.Surface.ACCESS_APPLICATION)
        self.assertEqual(cfmodel.EXCEPTION_SETS["extra_bypass_hosts"], cfmodel.Surface.WAF_SKIP)
        for attribute, (surface, _negated) in cfmodel.DERIVED_SETS.items():
            self.assertIsInstance(cfmodel.Surface(surface.value), cfmodel.Surface, attribute)


if __name__ == "__main__":
    unittest.main(verbosity=2)
