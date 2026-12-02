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
  * the ENROLLMENT surface (ADR-0047 D9): a surface with no exception set and no class
    partition — the row field places the name, a class filter is not its shape, and an
    omitted field is UNKNOWABLE rather than an answer guessed from a class;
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

  # ADR-0047 D9: one row field, read once, so the route comprehension below can filter on
  # it exactly where it filters on the Gate Class.
  enroll_rows = { for name, row in local.app_rows : name => try(row.enroll, false) }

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

  # The enrollment surface (ADR-0047 D1): derived from the rows, never hand-written.
  enrolled_hosts = toset(flatten([
    for owner, hosts in local.all_route_hosts : hosts
    if lookup(local.enroll_rows, owner, false)
  ]))
}
"""


class ModelCase(unittest.TestCase):
    """One string (usually `GREEN` with one edit) and the model it reads to."""

    def read(
        self,
        text: str = GREEN,
        zone: str | None = ZONE,
        *,
        variables_text: str | None = None,
        enroll_text: str | None = None,
    ) -> cfmodel.CfModel:
        return cfmodel.read(text, variables_text, enroll_text, zone=zone)

    def surface(self, model: cfmodel.CfModel, which: cfmodel.Surface) -> cfmodel.SurfaceModel:
        return model.surface(which)

    def access(self, model: cfmodel.CfModel) -> cfmodel.SurfaceModel:
        return model.surface(cfmodel.Surface.ACCESS_APPLICATION)

    def waf(self, model: cfmodel.CfModel) -> cfmodel.SurfaceModel:
        return model.surface(cfmodel.Surface.WAF_SKIP)

    def subjects(self, model: cfmodel.CfModel) -> list[str]:
        return [d.subject for d in model.diagnostics]

    def messages(self, model: cfmodel.CfModel) -> list[str]:
        return [d.message for d in model.diagnostics]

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
        """No report type crosses this seam: the module answers Diagnostics and Surfaces."""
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
        model = cfmodel.read(GREEN, zone=ZONE)
        self.assertEqual(model.diagnostics, ())
        self.assertTrue(model.ok)
        self.assertTrue(model.comparable)
        self.assertTrue(model.surface(cfmodel.Surface.ACCESS_APPLICATION).knowable)
        self.assertTrue(model.surface(cfmodel.Surface.WAF_SKIP).knowable)
        self.assertTrue(model.surface(cfmodel.Surface.ENROLL).knowable)

    def test_same_text_answers_an_equal_model(self):
        self.assertEqual(cfmodel.read(GREEN, zone=ZONE), cfmodel.read(GREEN, zone=ZONE))


class BlockTest(ModelCase):
    """No readable `locals` block: one blocking diagnostic, and a model that knows nothing."""

    def test_a_text_with_no_locals_block(self):
        model = self.read("resource \"x\" \"y\" {}\n")
        self.assertEqual(len(model.diagnostics), 1)
        self.assertIn("no `locals { ... }` block", model.diagnostics[0].message)
        self.assertFalse(model.comparable)
        self.assertFalse(self.access(model).knowable)
        self.assertFalse(self.waf(model).knowable)
        self.assertFalse(model.surface(cfmodel.Surface.ENROLL).knowable)

    def test_braces_that_never_close(self):
        model = self.read("locals {\n  a = 1\n")
        self.assertEqual(len(model.diagnostics), 1)
        self.assertIn("braces do not balance", model.diagnostics[0].message)
        self.assertFalse(model.comparable)

    def test_a_body_the_reader_cannot_attribute(self):
        model = self.read("locals {\n  a = <<EOF\n  text\n  EOF\n}\n")
        self.assertEqual(len(model.diagnostics), 1)
        self.assertIn("not a shape this reader can attribute", model.diagnostics[0].message)
        self.assertFalse(model.comparable)
        self.assertIsNone(self.access(model).handwritten)
        self.assertIsNone(self.waf(model).handwritten)

    def test_a_block_failure_is_one_diagnostic_not_one_per_surface(self):
        """The block is one cause: five attributes do not each get a refusal."""
        model = self.read("locals {\n")
        self.assertEqual(len(model.diagnostics), 1)


class InputTest(ModelCase):
    """The derivation's provenance: a name gone, a token dropped, a reference dangling."""

    def test_a_modelled_attribute_that_is_gone(self):
        model = self.read(self.edit(
            "  gate_class = merge(", "  gate_class_renamed = merge("
        ))
        absent = [d for d in model.diagnostics if d.subject == "gate_class" and "declares no `gate_class`" in d.message]
        self.assertTrue(absent, model.diagnostics)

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
        absent = [d for d in model.diagnostics if d.subject == "gated_hosts" and "declares no `gated_hosts`" in d.message]
        self.assertEqual([d.subject for d in absent], ["gated_hosts"])
        self.assertFalse(self.access(model).knowable)

    def test_an_attribute_that_stops_naming_an_input(self):
        model = self.read(self.edit('"*/httproute.yaml") :', '"*/routes.yaml") :'))
        dropped = [d for d in model.diagnostics if d.subject == "app_hosts" and "no longer names" in d.message]
        self.assertTrue(dropped, model.diagnostics)
        self.assertIn("*/httproute.yaml", dropped[0].message)

    def test_a_local_the_block_never_declares(self):
        model = self.read(self.edit(
            "  all_route_hosts = merge(local.app_hosts, local.infra_hosts)",
            "  all_route_hosts = merge(local.app_hosts, local.nowhere)",
        ))
        dangling = [d for d in model.diagnostics if "does not declare" in d.message]
        self.assertTrue(dangling, model.diagnostics)
        self.assertTrue(all("local.nowhere" in d.message for d in dangling), dangling)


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
        self.assertTrue(
            any(d.subject == "extra_gated_hosts" and "no `extra_gated_hosts`" in d.message for d in model.diagnostics),
            model.diagnostics,
        )

    def test_a_set_built_from_a_variable_is_not_read_as_its_literals(self):
        """The #333 reproduction: reading the literals beside an unseen piece went green."""
        model = self.read(self.edit(
            'extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            "extra_bypass_hosts = toset(var.tunnel_exceptions)",
        ))
        self.assertIsNone(self.waf(model).handwritten)
        shape = [d for d in model.diagnostics if d.subject == "extra_bypass_hosts" and "not modelled" in d.message]
        self.assertEqual(len(shape), 1, model.diagnostics)
        self.assertIn("var.tunnel_exceptions", shape[0].message)

    def test_a_set_partly_built_from_a_variable_is_not_read_either(self):
        model = self.read(self.edit(
            'extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            'extra_bypass_hosts = setunion(toset(["router-ssh.${var.zone_name}"]), var.more)',
        ))
        self.assertIsNone(self.waf(model).handwritten)
        shape = [d for d in model.diagnostics if d.subject == "extra_bypass_hosts" and "not modelled" in d.message]
        self.assertIn("var.more", shape[0].message)

    def test_one_unresolvable_member_keeps_the_rest_of_the_set(self):
        """A member is unknown; the SET is still read. Two different facts."""
        model = self.read(self.edit(
            'extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])',
            'extra_gated_hosts  = toset(["router-ssh.${var.zone_name}", "x.${var.other}"])',
        ))
        self.assertTrue(any("cannot resolve" in d.message for d in model.diagnostics), model.diagnostics)
        self.assertEqual(self.access(model).handwritten, frozenset({"router-ssh.example.com"}))

    def test_a_wildcard_is_the_retired_gate(self):
        model = self.read(self.edit(
            'extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])',
            'extra_gated_hosts  = toset(["*.${var.zone_name}"])',
        ))
        self.assertTrue(any("contains the wildcard" in d.message for d in model.diagnostics), model.diagnostics)
        self.assertEqual(self.access(model).handwritten, frozenset())

    def test_a_member_outside_the_zone_exempts_nothing(self):
        model = self.read(self.edit(
            'extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])',
            'extra_gated_hosts  = toset(["router-ssh.example.net"])',
        ))
        self.assertTrue(any("not a hostname in" in d.message for d in model.diagnostics), model.diagnostics)


class DerivedSetTest(ModelCase):
    """The enforced half: a typed-in name, an operator swap, a filter that stopped working."""

    def test_a_zone_name_typed_into_a_derived_set(self):
        model = self.read(self.edit(
            "    local.extra_gated_hosts,\n  )",
            '    local.extra_gated_hosts,\n    toset(["smuggled.${var.zone_name}"]),\n  )',
        ))
        literal = [d for d in model.diagnostics if d.subject == "gated_hosts" and "LITERALLY" in d.message]
        self.assertEqual(len(literal), 1, model.diagnostics)
        self.assertIn("smuggled.example.com", literal[0].message)

    def test_a_literal_member_does_not_get_the_shape_refusal_too(self):
        """One edit, one finding: the attribute is already reported more specifically."""
        model = self.read(self.edit(
            "    local.extra_gated_hosts,\n  )",
            '    local.extra_gated_hosts,\n    toset(["smuggled.${var.zone_name}"]),\n  )',
        ))
        self.assertEqual(
            [d for d in model.diagnostics if "this shape is not modelled" in d.message], []
        )

    def test_a_union_that_subtracts_the_exceptions_is_unknown_not_empty(self):
        """A8: `setsubtract` keeps every token and inverts the surface."""
        model = self.read(self.edit(
            "  gated_hosts = setunion(", "  gated_hosts = setsubtract("
        ))
        shape = [d for d in model.diagnostics if d.subject == "gated_hosts" and "this shape is not modelled" in d.message]
        self.assertEqual(len(shape), 1, model.diagnostics)
        self.assertIn("setsubtract", shape[0].message)
        self.assertFalse(self.access(model).knowable)
        self.assertIsNone(self.access(model).filter)

    def test_an_intersection_on_the_waf_skip_is_unknown_not_empty(self):
        model = self.read(self.edit(
            "sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))",
            "sort(tolist(setintersection(local.bypass_hosts, local.extra_bypass_hosts)))",
        ))
        shape = [d for d in model.diagnostics if d.subject == "bypass_host_list" and "this shape is not modelled" in d.message]
        self.assertEqual(len(shape), 1, model.diagnostics)
        self.assertIn("setintersection", shape[0].message)
        self.assertFalse(self.waf(model).knowable)

    def test_the_waf_skip_needs_both_of_its_expressions(self):
        """`bypass_hosts` fine, the rendered rule refused: the surface is still unread."""
        model = self.read(self.edit(
            "sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))",
            "toset([local.bypass_hosts])",
        ))
        self.assertIsNotNone(self.waf(model).filter)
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
        polarity = [d for d in model.diagnostics if d.subject == "bypass_hosts" and "class filter is negated" in d.message]
        self.assertEqual(len(polarity), 1, model.diagnostics)
        waf = self.waf(model).filter
        assert waf is not None
        self.assertFalse(waf.keeps("native"))

    def test_a_negation_dropped_from_the_access_filter_is_reported(self):
        model = self.read(self.edit(
            '      if !contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
            '      if contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
        ))
        polarity = [d for d in model.diagnostics if d.subject == "gated_hosts" and "class filter is not negated" in d.message]
        self.assertEqual(len(polarity), 1, model.diagnostics)

    def test_an_empty_class_list_names_nothing(self):
        model = self.read(self.edit(
            '    if contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
            '    if contains([], lookup(local.gate_class, owner, ""))',
        ))
        self.assertTrue(any("no `contains([...], …)` Gate Class filter" in d.message for d in model.diagnostics), model.diagnostics)
        waf = self.waf(model).filter
        assert waf is not None
        self.assertEqual(waf.classes, frozenset())
        self.assertFalse(waf.keeps("native"))


class EnrollSurfaceTest(ModelCase):
    """The third surface (ADR-0047 D9): derived from a ROW FIELD, not from a Gate Class.

    Everything the first two surfaces are built on assumes a partition of the four classes
    and a hand-written exception set beside it. Enrollment has neither: one row may say
    `enroll: true`, and the set is derived with nothing hand-written next to it. So the
    cases here are the ones that would pass vacuously under the old assumptions — a filter
    read as a class filter, an exception set invented for it, a placement answered from a
    class the file never read.
    """

    def enroll(self, model: cfmodel.CfModel) -> cfmodel.SurfaceModel:
        return model.surface(cfmodel.Surface.ENROLL)

    def test_the_enroll_surface_is_derived_and_has_no_exception_set(self):
        """`attribute is None` is a FACT of the design, not a set that could not be read.

        It is also why an unkept name can be ABSENT here while the same answer on the other
        two surfaces is UNKNOWABLE: nothing besides the comprehension can name a member.
        """
        side = self.enroll(self.read())
        self.assertIsNone(side.attribute)
        self.assertIsNone(side.handwritten, "a hand-written enrollment is the retired per-name allowlist")
        self.assertTrue(side.knowable)
        self.assertIsInstance(side.filter, cfmodel.EnrollFilter)

    def test_the_row_field_places_the_name(self):
        model = self.read()
        self.assertIs(
            model.placement(cfmodel.Surface.ENROLL, "native", host="a", enroll=True),
            cfmodel.Placement.PRESENT,
        )
        self.assertIs(
            model.placement(cfmodel.Surface.ENROLL, "native", host="a", enroll=False),
            cfmodel.Placement.ABSENT,
        )

    def test_the_enroll_surface_reads_the_field_and_not_the_class(self):
        """`locals.tf` filters on the field, so the class decides nothing here.

        That is not a hole: the combination `enroll: true` off `native` is check 1b's row-field
        finding (ADR-0047 D9 — the table's fourth column says which classes may opt in), and a
        model that silently answered ABSENT for it would describe a derivation the file does
        not write.
        """
        model = self.read()
        for cls in ("gated", "sso", "native", "machine"):
            self.assertIs(
                model.placement(cfmodel.Surface.ENROLL, cls, host="a", enroll=True),
                cfmodel.Placement.PRESENT,
                cls,
            )
            self.assertIs(
                model.placement(cfmodel.Surface.ENROLL, cls, host="a", enroll=False),
                cfmodel.Placement.ABSENT,
                cls,
            )

    def test_a_caller_that_does_not_say_whether_the_row_enrolls_gets_unknowable(self):
        """The field is what the surface asks; guessing it from the class would invent an answer."""
        self.assertIs(
            self.read().placement(cfmodel.Surface.ENROLL, "native", host="a"),
            cfmodel.Placement.UNKNOWABLE,
        )

    def test_the_class_filter_is_not_this_surface_s_shape(self):
        """A Gate Class filter on `enrolled_hosts` is refused, not read as an enrollment."""
        model = self.read(
            self.edit(
                "    if lookup(local.enroll_rows, owner, false)",
                '    if contains(["native"], lookup(local.gate_class, owner, ""))',
            )
        )
        shape = [d for d in model.diagnostics if d.subject == "enrolled_hosts" and "not modelled" in d.message]
        self.assertEqual(len(shape), 1, model.diagnostics)
        self.assertFalse(self.enroll(model).knowable)

    def test_the_enroll_filter_is_not_the_waf_s_surface_shape(self):
        """The other direction: the two filters are not interchangeable."""
        model = self.read(
            self.edit(
                '    if contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
                "    if lookup(local.enroll_rows, owner, false)",
            )
        )
        shape = [d for d in model.diagnostics if d.subject == "bypass_hosts" and "not modelled" in d.message]
        self.assertEqual(len(shape), 1, model.diagnostics)
        self.assertFalse(self.waf(model).knowable)

    def test_a_negated_enroll_filter_is_reported_and_still_read(self):
        """A `!` here is the complement of the opt-in set, which is nobody's intent."""
        model = self.read(
            self.edit(
                "    if lookup(local.enroll_rows, owner, false)",
                "    if !lookup(local.enroll_rows, owner, false)",
            )
        )
        polarity = [d for d in model.diagnostics if d.subject == "enrolled_hosts" and "row-field filter is negated" in d.message]
        self.assertEqual(len(polarity), 1, model.diagnostics)
        read = self.enroll(model).filter
        assert isinstance(read, cfmodel.EnrollFilter)
        self.assertTrue(read.keeps(False))
        self.assertFalse(read.keeps(True))

    def test_an_unread_enroll_comprehension_makes_only_that_surface_unknown(self):
        """The surfaces are independent: one refused composition does not move the others."""
        model = self.read(self.edit("    if lookup(local.enroll_rows, owner, false)", "    if true"))
        self.assertFalse(self.enroll(model).knowable)
        self.assertTrue(self.waf(model).knowable)
        self.assertTrue(self.access(model).knowable)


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
        self.assertEqual(model.diagnostics, ())

    def test_no_zone_still_judges_the_root(self):
        """The input and reference assertions do not need a hostname."""
        model = self.read(self.edit("  gate_class = merge(", "  gate_class_x = merge("), zone=None)
        self.assertTrue(any(d.subject == "gate_class" for d in model.diagnostics), model.diagnostics)


class OrderTest(ModelCase):
    """The order check 18 reports in, which is why this tuple must not be sorted."""

    def test_diagnostics_come_out_in_report_order(self):
        model = self.read(
            self.edit(
                "  gate_class = merge(",
                "  gate_class_x = merge(\n    local.nowhere,",
            ).replace(
                'extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])',
                'extra_gated_hosts  = toset(["*.${var.zone_name}"])',
            )
        )
        msgs = self.messages(model)
        self.assertIn("declares no `gate_class`", msgs[0])
        self.assertIn("contains the wildcard", msgs[-1])
        self.assertTrue(all("does not declare" in m for m in msgs[1:-1]), msgs)


class RealTreeTest(unittest.TestCase):
    """The control against the files that are actually there."""

    def test_the_real_derivation_reads_clean(self):
        locals_text = (REPO / "terraform/cloudflare/locals.tf").read_text(encoding="utf-8")
        vars_text = (REPO / "terraform/cloudflare/variables.tf").read_text(encoding="utf-8")
        enroll_text = (REPO / "terraform/cloudflare/enroll.tf").read_text(encoding="utf-8")
        model = cfmodel.read(locals_text, vars_text, enroll_text)
        self.assertTrue(model.ok, model.diagnostics)
        self.assertEqual(model.zone, "example.com")
        self.assertEqual(model.canary_host, "list-probe.example.com")
        self.assertTrue(model.surface(cfmodel.Surface.ACCESS_APPLICATION).knowable)
        self.assertTrue(model.surface(cfmodel.Surface.WAF_SKIP).knowable)
        self.assertTrue(model.surface(cfmodel.Surface.ENROLL).knowable)
        self.assertIs(
            model.placement(cfmodel.Surface.WAF_SKIP, "native", host="a"), cfmodel.Placement.PRESENT
        )
        self.assertIs(
            model.placement(cfmodel.Surface.ACCESS_APPLICATION, "native", host="a"),
            cfmodel.Placement.ABSENT,
        )


class VariablesAndEnrollTest(ModelCase):
    """Reading `variables.tf` (`zone_name`) and `enroll.tf` (`zone_redirect`) inside `cfmodel`."""

    VARIABLES_GREEN = 'variable "zone_name" {\n  type = string\n  default = "example.com"\n}\n'
    LOCALS_WITH_ENROLL = GREEN.replace(
        "  enrolled_hosts = toset(flatten([",
        '  enroll_page = "enroll.${var.zone_name}"\n  enrolled_host_list = sort(tolist(local.enrolled_hosts))\n  enrolled_hosts = toset(flatten([',
    )
    ENROLL_GREEN = r"""\
resource "cloudflare_ruleset" "zone_redirect" {
  zone_id = var.zone_id
  name    = "default"
  kind    = "zone"
  phase   = "http_request_dynamic_redirect"
  rules = concat(
    [
      {
        ref = "list-canary"
        action = "redirect"
        enabled = true
        expression = "(http.host eq \"list-probe.${var.zone_name}\" and not ip.src in $my_vps)"
        action_parameters = {
          from_value = {
            status_code = 302
            target_url = { expression = "concat(\"https://${local.enroll_page}/?canary=\", http.host)" }
          }
        }
      },
      {
        ref = "b715e81d17864490ad906e9843c6d98d"
        action = "redirect"
        enabled = true
        expression = "(http.request.full_uri wildcard r\"https://example.com/*\")"
        action_parameters = {
          from_value = {
            status_code = 301
            target_url = {
              expression = "wildcard_replace(http.request.full_uri, r\"https://example.com/*\", r\"https://www.example.com/$${1}\" )"
            }
            preserve_query_string = true
          }
        }
      },
    ],
    length(local.enrolled_host_list) == 0 ? [] : [
      {
        ref = "enroll-gate"
        action = "redirect"
        enabled = true
        expression = "(http.host in {${join(" ", [for h in local.enrolled_host_list : format("%q", h)])}} and not ip.src in $my_vps)"
        action_parameters = {
          from_value = {
            status_code = 302
            target_url = { expression = "concat(\"https://${local.enroll_page}/?next=\", http.host)" }
            preserve_query_string = false
          }
        }
      },
    ],
  )
}
"""

    def test_variables_and_enroll_read_clean(self):
        model = self.read(
            self.LOCALS_WITH_ENROLL,
            variables_text=self.VARIABLES_GREEN,
            enroll_text=self.ENROLL_GREEN,
        )
        self.assertTrue(model.ok, model.diagnostics)
        self.assertEqual(model.zone, "example.com")
        self.assertEqual(model.canary_host, "list-probe.example.com")
        self.assertTrue(model.surface(cfmodel.Surface.ENROLL).knowable)

    def test_missing_zone_name_variable_leaves_zone_none(self):
        model = self.read(self.LOCALS_WITH_ENROLL, variables_text='variable "other" { default = "x" }\n')
        self.assertIsNone(model.zone)
        self.assertIn("zone_name", self.subjects(model))

    def test_empty_zone_name_variable_leaves_zone_none(self):
        model = self.read(self.LOCALS_WITH_ENROLL, variables_text='variable "zone_name" { default = "" }\n')
        self.assertIsNone(model.zone)
        self.assertIn("zone_name", self.subjects(model))

    def test_literal_host_in_enroll_gate_makes_enroll_surface_unknowable(self):
        bad_enroll = self.ENROLL_GREEN.replace(
            '${join(" ", [for h in local.enrolled_host_list : format("%q", h)])}',
            '"jellyfin.example.com"',
        )
        model = self.read(self.LOCALS_WITH_ENROLL, variables_text=self.VARIABLES_GREEN, enroll_text=bad_enroll)
        self.assertFalse(model.surface(cfmodel.Surface.ENROLL).knowable)
        self.assertIn("enroll_gate", self.subjects(model))

    def test_dropping_my_vps_escape_hatch_is_reported(self):
        bad_enroll = self.ENROLL_GREEN.replace(" and not ip.src in $my_vps", "", 2)
        model = self.read(self.LOCALS_WITH_ENROLL, variables_text=self.VARIABLES_GREEN, enroll_text=bad_enroll)
        self.assertFalse(model.surface(cfmodel.Surface.ENROLL).knowable)
        self.assertTrue(any("my_vps" in d.message for d in model.diagnostics))

    def test_unsorted_enrolled_host_list_makes_enroll_surface_unknowable(self):
        bad_locals = self.LOCALS_WITH_ENROLL.replace(
            "sort(tolist(local.enrolled_hosts))",
            "tolist(local.enrolled_hosts)",
        )
        model = self.read(bad_locals, variables_text=self.VARIABLES_GREEN, enroll_text=self.ENROLL_GREEN)
        self.assertFalse(model.surface(cfmodel.Surface.ENROLL).knowable)
        self.assertIn("enrolled_host_list", self.subjects(model))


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
                model = cfmodel.read(text, zone=zone)
                self.assertIsInstance(model, cfmodel.CfModel, (text, zone))
                self.assertEqual(len(model.surfaces), len(cfmodel.Surface), (text, zone))
                for diagnostic in model.diagnostics:
                    self.assertIsInstance(diagnostic, cfmodel.Diagnostic)
                    self.assertTrue(diagnostic.message)

    def test_an_exception_set_is_fed_by_its_surface_and_no_other(self):
        """The declaration is checked, not assumed: attribute -> surface is one mapping."""
        self.assertEqual(cfmodel.EXCEPTION_SETS["extra_gated_hosts"], cfmodel.Surface.ACCESS_APPLICATION)
        self.assertEqual(cfmodel.EXCEPTION_SETS["extra_bypass_hosts"], cfmodel.Surface.WAF_SKIP)
        for attribute, derived in cfmodel.DERIVED_SETS.items():
            self.assertIsInstance(cfmodel.Surface(derived.surface.value), cfmodel.Surface, attribute)

    def test_the_enroll_surface_has_no_hand_written_exception_set(self):
        """ADR-0047 D9: the set is DERIVED, never hand-written, so there is no extra_* for it.

        One mapping, checked both ways: every exception set feeds exactly one surface, and
        the surface that has none is the enrollment one (a hand-written enrollment could put
        a name behind a gate no row asks for, which is the retired per-name allowlist).
        """
        self.assertEqual(
            set(cfmodel.EXCEPTION_SETS.values()),
            {cfmodel.Surface.ACCESS_APPLICATION, cfmodel.Surface.WAF_SKIP},
        )
        self.assertIsNone(cfmodel.read(GREEN, zone=ZONE).surface(cfmodel.Surface.ENROLL).attribute)


class DiagnoseTest(unittest.TestCase):
    """`cfmodel.diagnose`: pure-data comparison against a PORT, without a Snapshot or a registry.

    The row side arrives as `ask_of` (#441) — the port `cfmodel` declares, which
    `checks/hostclass.HostClasses.ask_of` satisfies in production. The small adapter below is
    the whole of what a caller owes the model: one answer per hostname, plus the candidate set a
    callable cannot enumerate. Building it out of `app_rows`/`pivot_rows`/`route_hosts` here
    keeps every case reading like a repository ("this row, that route") while the model itself
    only ever sees `Ask` values.
    """

    CLASS_SURFACES = {
        "gated": cfmodel.Surface.ACCESS_APPLICATION,
        "sso": cfmodel.Surface.ACCESS_APPLICATION,
        "native": cfmodel.Surface.WAF_SKIP,
        "machine": cfmodel.Surface.WAF_SKIP,
    }
    BASE_APPS = {
        "app-gated": {"name": "app-gated", "edge": "gated"},
        "app-native": {"name": "app-native", "edge": "native", "enroll": True},
        "authelia": {"name": "authelia", "edge": "native"},
    }
    BASE_PIVOT = {
        "monitoring": {"name": "monitoring", "edge": "sso"},
    }
    BASE_ROUTES = {
        "app-gated": ["gated.example.com"],
        "app-native": ["native.example.com"],
        "authelia": ["authelia.example.com"],
        "monitoring": ["grafana.example.com"],
    }

    def diagnose(
        self,
        *,
        locals_text: str = VariablesAndEnrollTest.LOCALS_WITH_ENROLL,
        variables_text: str = VariablesAndEnrollTest.VARIABLES_GREEN,
        enroll_text: str = VariablesAndEnrollTest.ENROLL_GREEN,
        app_rows=None,
        pivot_rows=None,
        route_hosts=None,
        class_surfaces=None,
    ) -> tuple[str, ...]:
        apps = self.BASE_APPS if app_rows is None else app_rows
        pivot = self.BASE_PIVOT if pivot_rows is None else pivot_rows
        routes = self.BASE_ROUTES if route_hosts is None else route_hosts
        by_class = self.CLASS_SURFACES if class_surfaces is None else class_surfaces
        # The precedence the registries themselves state: the App Registry row wins.
        registered = {**pivot, **apps}
        owner_of = {host: owner for owner, hosts in routes.items() for host in hosts}

        def ask_of(host: str) -> cfmodel.Ask | None:
            owner = owner_of.get(host)
            if owner is None:
                return None
            row = registered.get(owner) or {}
            edge = row.get("edge")
            klass = edge if isinstance(edge, str) else None
            surface = by_class.get(klass) if klass is not None else None
            return cfmodel.Ask(
                owner=owner,
                klass=klass,
                surfaces=frozenset({surface}) if surface is not None else frozenset(),
                enroll=row.get("enroll") is True and owner in apps,
            )

        return cfmodel.diagnose(
            locals_text,
            variables_text,
            enroll_text,
            ask_of=ask_of,
            hostnames=set(owner_of),
        )

    def test_clean_derivation_and_rows_answer_empty(self):
        self.assertEqual(self.diagnose(), ())

    def test_the_port_alone_answers_the_comparison(self):
        """The model reads no registry: `Ask` values in, agreement or disagreement out.

        A case that passes a port and no rows is the seam stated as a fact — the canary host is
        the only reason the model needs the owning row's NAME, and it takes it from the same
        `ask_of` answer it weighs the surfaces with.
        """
        self.assertEqual(
            cfmodel.diagnose(
                VariablesAndEnrollTest.LOCALS_WITH_ENROLL,
                VariablesAndEnrollTest.VARIABLES_GREEN,
                VariablesAndEnrollTest.ENROLL_GREEN,
                ask_of=lambda host: (
                    cfmodel.Ask("app-native", "native", frozenset({cfmodel.Surface.WAF_SKIP}), True)
                    if host == "list-canary.example.com"
                    else None
                ),
                hostnames={"list-canary.example.com"},
            ),
            (),
        )

    def test_unreadable_locals_stops_comparison(self):
        messages = self.diagnose(locals_text="resource \"x\" \"y\" {}\n")
        self.assertEqual(len(messages), 1)
        self.assertIn("no `locals { ... }` block", messages[0])

    def test_canary_blast_radius_is_reported(self):
        """A canary hostname a row serves is a canary with blast radius.

        The unclassed-Infra-Pivot-row half of this case moved to `test_lint.py` (#441): the
        model no longer reads a registry, so "which registry the row came from" is check 18's
        question, and `CloudflareEdgeTest` asks it of a real Snapshot.
        """
        messages = self.diagnose(
            route_hosts={**self.BASE_ROUTES, "app-gated": ["gated.example.com", "list-probe.example.com"]},
        )
        self.assertTrue(any("list-canary" in m and "app-gated" in m for m in messages), messages)

    def test_exception_contradiction_and_enroll_loop_guard(self):
        locals_text = VariablesAndEnrollTest.LOCALS_WITH_ENROLL.replace(
            'extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            'extra_bypass_hosts = toset(["router-ssh.${var.zone_name}", "gated.example.com"])',
        )
        messages = self.diagnose(
            locals_text=locals_text,
            app_rows={**self.BASE_APPS, "authelia": {"name": "authelia", "edge": "native", "enroll": True}},
        )
        self.assertTrue(any("extra_bypass_hosts names gated.example.com" in m for m in messages), messages)
        self.assertTrue(any("authelia must never sit on the Enroll Gate" in m for m in messages), messages)


if __name__ == "__main__":
    unittest.main(verbosity=2)
