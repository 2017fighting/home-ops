#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The Gate Class Table's contract (scripts/gateclass.py) and the Authelia Model's
(scripts/autheliamodel.py), #412 — the vocabulary as data, and the table as a model.

TWO SEAMS, one file, because they are one claim. `gateclass.ROWS` / `NAMES` / `row()` /
`is_class()` is the vocabulary; `autheliamodel.read(config_text)` is the reading of the
policy table the vocabulary's first column talks about. A case here names a ROW of the
table, a SHAPE OF CONFIG TEXT, or a REAL FILE — never a check's wording — so a failure
lands in the module that broke rather than in check 4b's sentences. The table is DATA
(no import, no repository read, no sentence), which is what lets its own correctness be a
test instead of a finding.

WHY IT IS A SUITE AND NOT A CONSTANT. The four classes have four consequences each —
Authelia's ext-auth placement, a Cloudflare Access application, the zone WAF's skip, and
whether the row may opt into egress enrollment (ADR-0047 D9). Pre-#412 each was maintained
separately: two literal sets in `scripts/checks.py`, a
derivation in `terraform/cloudflare/locals.tf`, and 18 hand-typed hostnames in
`apps/authelia/configmap.yaml`. Nothing stated the RELATION, so `gated` and `sso` were
indistinguishable from either file: both sit on the Access surface, and the difference
between them lived only in a comment beside a set. The table states it once; the model is
what makes the first column comparable at all.

WHAT IS PINNED, in the order the classes appear below:

  * each module's reach by AST: `gateclass` imports nothing, `autheliamodel` the standard
    library and PyYAML, and neither holds a `Finding`, a `Snapshot` or a path in a value;
  * the four rows and their four verdicts, as literals (the table IS the claim);
  * `NAMES`/`is_class()` — the one membership test every consumer uses;
  * the model: the placement question, the ORDERING lattice (`access_control` is
    first-match-wins), the named reasons (one case each — the ones a placement may meet,
    and the two shapes that may not: the OIDC client list and a rule that is not a
    mapping), the `networks:` rules as written and the scope this model REFUSES to read as
    absent (#414), the OIDC clients, and totality (no string, no value, ever raises);
  * the REAL files as anti-vacuous controls: `terraform/cloudflare/locals.tf` through
    `cfmodel.read` and `apps/authelia/configmap.yaml` through `autheliamodel.read`, so a
    table row that disagrees with a derivation fails as a test — not as a finding about a
    repository that is internally consistent. That includes the FOURTH column: the enrollment
    surface is asked for a real route hostname both ways (present when its row opts in,
    absent when the same row does not), and one row — `jellyfin` — really opts in (#425),
    which is what makes the gate rule's host set non-empty.
  * the GATE RULE itself (#425): `terraform/cloudflare/enroll.tf` read as text, because it
    is the one file where a hostname typed instead of derived decides who may reach an app
    at all, and `terraform plan` cannot be asked offline.

Usage: uv run --script scripts/tests/test_gateclass.py   (a stage of validate:checks)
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

import autheliamodel  # noqa: E402
import cfmodel  # noqa: E402
import gateclass  # noqa: E402
import lintrepo  # noqa: E402
import tfread  # noqa: E402


class InterfaceTest(unittest.TestCase):
    """The table's own reach: what it may import, and what it must never do."""

    SOURCE = (SCRIPTS / "gateclass.py").read_text(encoding="utf-8")
    TREE = ast.parse(SOURCE)

    def test_imports_nothing_but_the_standard_library(self):
        """The vocabulary cannot read a file, a row or a model — that is the whole point."""
        imported: set[str] = set()
        for node in ast.walk(self.TREE):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module.split(".")[0])
        self.assertEqual(imported - {"__future__", "dataclasses", "enum"}, set())

    def test_holds_no_finding_and_no_repository_reader(self):
        names = {node.id for node in ast.walk(self.TREE) if isinstance(node, ast.Name)}
        names |= {node.attr for node in ast.walk(self.TREE) if isinstance(node, ast.Attribute)}
        for forbidden in ("Finding", "Snapshot", "CannotRun", "lintrepo", "checks", "cfmodel", "autheliamodel"):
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
                self.assertNotIn("apps/", node.value)
                self.assertNotIn("terraform/", node.value)


class RowTest(unittest.TestCase):
    """The four rows, four verdicts each — the table itself, as literals."""

    def test_the_four_classes_are_the_four_names(self):
        self.assertEqual(gateclass.NAMES, ("gated", "sso", "native", "machine"))

    def test_one_row_per_class_and_no_others(self):
        self.assertEqual(tuple(row.name for row in gateclass.ROWS), gateclass.NAMES)
        self.assertEqual(len(gateclass.ROWS), len(gateclass.NAMES))

    def test_the_table(self):
        """Every cell, pinned: this is the relation nothing in the repo used to state."""
        want = {
            #           ext-auth             access app  waf skip  egress
            "gated": (gateclass.ExtAuth.NONE, True, False, gateclass.Egress.NONE),
            "sso": (gateclass.ExtAuth.BYPASS, True, False, gateclass.Egress.NONE),
            "native": (gateclass.ExtAuth.BYPASS, False, True, gateclass.Egress.ENROLL),
            "machine": (gateclass.ExtAuth.BYPASS, False, True, gateclass.Egress.NONE),
        }
        got = {
            row.name: (row.ext_auth, row.access_app, row.waf_skip, row.egress)
            for row in gateclass.ROWS
        }
        self.assertEqual(got, want)

    def test_the_egress_column_is_the_enrollment_field(self):
        """ADR-0047 D9: `enroll: true` is legal on `native` and on nothing else.

        The values are the ADR's own spellings, because the column is read as a claim about
        one ROW FIELD: `enroll?` is "this class may opt in", and `none` is "this class may
        not", which is not the same statement as "no opinion" — a class outside the two
        would leave the row-field rule with nothing to check the field against.
        """
        self.assertEqual({value.value for value in gateclass.Egress}, {"none", "enroll?"})
        self.assertEqual(
            {row.name for row in gateclass.ROWS if row.egress is gateclass.Egress.ENROLL},
            {"native"},
        )
        self.assertEqual(
            {row.name for row in gateclass.ROWS if row.egress is gateclass.Egress.NONE},
            {"gated", "sso", "machine"},
        )

    def test_gated_and_sso_differ_only_in_ext_auth(self):
        """The distinction neither file could express: same Cloudflare surface, one verdict apart."""
        gated = gateclass.row("gated")
        sso = gateclass.row("sso")
        assert gated is not None and sso is not None
        self.assertIsNot(gated.ext_auth, sso.ext_auth)
        self.assertEqual(
            (gated.access_app, gated.waf_skip, gated.egress),
            (sso.access_app, sso.waf_skip, sso.egress),
        )

    def test_native_and_machine_are_mechanically_identical(self):
        """They are separate rows because a human differs — CONTEXT.md says so, and the
        table must not quietly merge them into one value.

        The three Cloudflare/Authelia cells agree; `egress` is the FIRST column where the
        human shows up in the table itself (ADR-0047 D9: `machine` has nobody to send to the
        enrollment page, so it may never opt in). That is the argument for keeping two rows,
        stated in a cell instead of in a sentence beside the table.
        """
        native = gateclass.row("native")
        machine = gateclass.row("machine")
        assert native is not None and machine is not None
        self.assertNotEqual(native.name, machine.name)
        self.assertEqual(
            (native.ext_auth, native.access_app, native.waf_skip),
            (machine.ext_auth, machine.access_app, machine.waf_skip),
        )
        self.assertIs(native.egress, gateclass.Egress.ENROLL)
        self.assertIs(machine.egress, gateclass.Egress.NONE)

    def test_the_ext_auth_column_is_the_one_bypass_rule(self):
        """One bypass rule in `access_control` covers three classes and not the fourth."""
        bypass = {row.name for row in gateclass.ROWS if row.ext_auth is gateclass.ExtAuth.BYPASS}
        self.assertEqual(bypass, {"sso", "native", "machine"})


class MembershipTest(unittest.TestCase):
    """`is_class()` is the membership test check 1b validates a row with."""

    def test_every_name_is_a_class(self):
        for name in gateclass.NAMES:
            self.assertTrue(gateclass.is_class(name))

    def test_anything_else_is_not(self):
        for value in ("", "Gated", "native ", "profile", None, 0, True, ["gated"], {"gated"}):
            self.assertFalse(gateclass.is_class(value), value)

    def test_a_row_is_looked_up_by_name_and_unknown_names_answer_none(self):
        self.assertIs(gateclass.row("native"), gateclass.ROWS[2])
        self.assertIsNone(gateclass.row("gated2"))


ZONE = "example.com"

# The real `apps/authelia/configmap.yaml` reduced to what the model reads: the ONE bypass
# rule (the portal plus one `sso` client), the operator fallback, and one OIDC client. Every
# case below is this string with ONE anchored edit, so a case that reports two reasons is
# reporting a real second consequence rather than a fixture that was already broken.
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


class AutheliaModelCase(unittest.TestCase):
    """One config text (usually `GREEN` with one edit) and the model it reads to."""

    def read(self, text: str = GREEN) -> autheliamodel.AutheliaModel:
        return autheliamodel.read(text)

    def edit(self, old: str, new: str) -> str:
        self.assertIn(old, GREEN, "the case patches an anchor the green text does not have")
        return GREEN.replace(old, new, 1)

    def subjects(self, model: autheliamodel.AutheliaModel) -> list[str]:
        return [d.subject for d in model.diagnostics]


class AutheliaInterfaceTest(unittest.TestCase):
    """The model's own reach: text in, a model out, no finding, no path."""

    SOURCE = (SCRIPTS / "autheliamodel.py").read_text(encoding="utf-8")
    TREE = ast.parse(SOURCE)

    def test_imports_the_standard_library_and_pyyaml_and_nothing_else(self):
        """The dependency list IS the reach: no `checks`, no `lintrepo`, no filesystem."""
        imported: set[str] = set()
        for node in ast.walk(self.TREE):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module.split(".")[0])
        self.assertEqual(
            imported - {"__future__", "dataclasses", "enum", "typing", "yaml", "yamlshape"},
            set(),
            "autheliamodel may import the standard library, PyYAML, and yamlshape only",
        )

    def test_holds_no_finding_and_no_snapshot(self):
        names = {node.id for node in ast.walk(self.TREE) if isinstance(node, ast.Name)}
        names |= {node.attr for node in ast.walk(self.TREE) if isinstance(node, ast.Attribute)}
        for forbidden in ("Finding", "Snapshot", "CannotRun", "lintrepo", "checks", "cfmodel", "gateclass"):
            self.assertNotIn(forbidden, names)

    def test_no_code_string_names_a_repository_path(self):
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
                self.assertNotIn("apps/", node.value, "the model must not name a path")

    def test_the_entry_point_is_read_and_it_takes_text(self):
        """`read(config_text) -> AutheliaModel`: one argument, the file's bytes as a str."""
        self.assertTrue(callable(autheliamodel.read))
        self.assertIsInstance(autheliamodel.read(GREEN), autheliamodel.AutheliaModel)
        self.assertIsInstance(autheliamodel.read(""), autheliamodel.AutheliaModel)

    def test_the_green_text_is_what_the_model_expects(self):
        """The control: the reduced real config reads with nothing to report."""
        model = self.read_model()
        self.assertEqual(model.diagnostics, ())
        self.assertTrue(model.ok)
        self.assertTrue(model.table_readable)
        self.assertIs(model.bypass("authelia.example.com").placement, autheliamodel.Bypass.BYPASS)
        self.assertIs(model.bypass("unlisted.example.com").placement, autheliamodel.Bypass.ABSENT)

    def read_model(self, text: str = GREEN) -> autheliamodel.AutheliaModel:
        return autheliamodel.read(text)

    def test_same_text_answers_an_equal_model(self):
        self.assertEqual(autheliamodel.read(GREEN), autheliamodel.read(GREEN))


class BypassTest(AutheliaModelCase):
    """`bypass(host)` — the placement question, and the rule that decided it."""

    def test_a_listed_name_is_bypassed_by_rule_one(self):
        verdict = self.read().bypass("grafana.example.com")
        self.assertIs(verdict.placement, autheliamodel.Bypass.BYPASS)
        self.assertEqual(verdict.rule, 1)
        self.assertEqual(verdict.causes, ())

    def test_a_name_no_rule_names_is_not_bypassed_by_the_default_policy(self):
        """The fallback rule is a MAYBE (a regex we do not read), and it cannot make a
        name bypassed — its policy is `one_factor`, so the answer is certain either way."""
        verdict = self.read().bypass("lanraragi.example.com")
        self.assertIs(verdict.placement, autheliamodel.Bypass.ABSENT)
        self.assertIsNone(verdict.rule)

    def test_hostnames_are_matched_case_insensitively(self):
        self.assertIs(
            self.read().bypass("Grafana.Raenzo.COM").placement, autheliamodel.Bypass.BYPASS
        )

    def test_the_named_bypass_hostnames_are_the_literals_the_rules_write(self):
        model = self.read()
        self.assertEqual(
            model.bypass_domains, frozenset({"authelia.example.com", "grafana.example.com"})
        )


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
        self.assertIs(verdict.placement, autheliamodel.Bypass.ABSENT)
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
        self.assertIs(self.read(text).bypass("grafana.example.com").placement, autheliamodel.Bypass.BYPASS)

    def test_a_bypass_below_a_rule_that_might_match_is_unknowable(self):
        text = self.edit(
            "identity_providers:",
            "    - domain: 'quiet.example.com'\n"
            "      policy: 'bypass'\n"
            "identity_providers:",
        )
        verdict = self.read(text).bypass("quiet.example.com")
        self.assertIs(verdict.placement, autheliamodel.Bypass.UNKNOWABLE)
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
        self.assertIs(model.bypass("a.example.com").placement, autheliamodel.Bypass.UNKNOWABLE)

    def test_config_text_that_does_not_parse(self):
        model = self.read("access_control: [\n")
        self.assertFalse(model.table_readable)
        self.assertIn("does not parse", model.diagnostics[0].message)
        self.assertIs(model.bypass("a.example.com").placement, autheliamodel.Bypass.UNKNOWABLE)

    def test_no_access_control(self):
        model = self.read("session:\n  cookies: []\n")
        self.assertFalse(model.table_readable)
        self.assertIn("no readable `access_control`", model.diagnostics[0].message)
        self.assertIs(model.bypass("a.example.com").placement, autheliamodel.Bypass.UNKNOWABLE)

    def test_an_unmodelled_predicate_makes_a_host_unknowable_never_bypassed(self):
        text = self.edit(
            "        - 'grafana.example.com'\n",
            "        - 'grafana.example.com'\n        - 'friends.example.com'\n",
        ).replace(
            "      policy: 'bypass'",
            "      subject: 'group:friends'\n      policy: 'bypass'",
        )
        verdict = self.read(text).bypass("friends.example.com")
        self.assertIs(verdict.placement, autheliamodel.Bypass.UNKNOWABLE)
        self.assertEqual([c.field for c in verdict.causes], ["predicate"])
        self.assertIn("'subject'", verdict.causes[0].message)

    def test_a_domain_that_is_not_a_literal(self):
        text = self.edit("        - 'grafana.example.com'", "        - '*.example.com'")
        verdict = self.read(text).bypass("grafana.example.com")
        self.assertIs(verdict.placement, autheliamodel.Bypass.UNKNOWABLE)
        self.assertEqual([c.field for c in verdict.causes], ["domain"])
        self.assertIsNone(self.read(text).bypass_domains)

    def test_a_domain_that_is_a_number_is_not_a_hostname(self):
        text = self.edit("        - 'grafana.example.com'", "        - 5")
        model = self.read(text)
        verdict = model.bypass("grafana.example.com")
        self.assertIs(verdict.placement, autheliamodel.Bypass.UNKNOWABLE)
        self.assertEqual([c.field for c in verdict.causes], ["domain"])
        self.assertIn("names 5,", verdict.causes[0].message)
        self.assertIsNone(model.bypass_domains)
        self.assertIsNot(model.bypass("5").placement, autheliamodel.Bypass.BYPASS)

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
        """A rule can be wrong twice, and the two facts do not share a field (#414)."""
        text = self.edit(
            "      policy: 'bypass'",
            "      domain_regex: '^grafana\\..*$'\n      networks: 7\n      policy: 'bypass'",
        )
        verdict = self.read(text).bypass("grafana.example.com")
        self.assertIs(verdict.placement, autheliamodel.Bypass.UNKNOWABLE)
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
        self.assertIs(model.bypass("grafana.example.com").placement, autheliamodel.Bypass.BYPASS)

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
            self.assertNotEqual(
                model.bypass(host).placement, autheliamodel.Bypass.UNKNOWABLE, host
            )

    def test_a_rule_that_is_not_a_mapping_is_a_diagnostic_and_moves_no_placement(self):
        text = self.edit("  rules:\n", "  rules:\n    - 7\n")
        model = self.read(text)
        self.assertEqual(self.subjects(model), ["rule"])
        self.assertIn("#1 is not a mapping", model.diagnostics[0].message)
        self.assertTrue(model.table_readable)
        verdict = model.bypass("grafana.example.com")
        self.assertIs(verdict.placement, autheliamodel.Bypass.BYPASS)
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
        self.assertIs(model.bypass("grafana.example.com").placement, autheliamodel.Bypass.ABSENT)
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
        self.assertIs(verdict.placement, autheliamodel.Bypass.UNKNOWABLE)
        self.assertEqual([c.field for c in verdict.causes], ["networks"])
        self.assertIn("`networks:` 7", verdict.causes[0].message)
        self.assertEqual(
            model.bypass_domains, frozenset({"authelia.example.com", "grafana.example.com"})
        )
        self.assertIs(model.bypass("nobody.example.com").placement, autheliamodel.Bypass.ABSENT)

    def test_an_empty_networks_list_is_not_unreadable_scope(self):
        text = self.edit("      policy: 'bypass'", "      networks: []\n      policy: 'bypass'")
        model = self.read(text)
        self.assertEqual(model.diagnostics, ())
        self.assertEqual(model.scoped_rules, ())
        self.assertIs(model.bypass("grafana.example.com").placement, autheliamodel.Bypass.BYPASS)

    def test_unreadable_scope_above_a_bypass_rule_can_shadow_it(self):
        text = self.edit(
            "  rules:\n",
            "  rules:\n"
            "    - domain: 'grafana.example.com'\n"
            "      networks: {lan: true}\n"
            "      policy: 'one_factor'\n",
        )
        verdict = self.read(text).bypass("grafana.example.com")
        self.assertIs(verdict.placement, autheliamodel.Bypass.UNKNOWABLE)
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
        self.assertIs(model.rules[1].scope.kind, autheliamodel.NetworkScope.Kind.UNSPECIFIED)


class NetworkScopeTest(AutheliaModelCase):
    """`networks:` as a VALUE: one normalization, three states, no `tuple | None`.

    The reader used to answer `tuple | None` (`None` = unreadable), which the model then
    carried as TWO fields of `_Rule` and branched on at four places — the shape the review
    called a Data Clump beside a Repeated Switch. One value answers it once, and the third
    state is what makes "unreadable is never empty" structural: `NetworkScope.unreadable`
    cannot be built without the value the file wrote, and `networks: []` is not a listed
    scope with nothing in it — it is no scope at all.

    Public because TWO readers ask it: this model's walk, and check 4c, which weighs the
    CIDRs and the domain-less-scope shape. When 4c read the key inline, a value in any
    other shape became the EMPTY list — the reading #414 forbids.
    """

    def test_an_absent_or_empty_scope_is_no_scope(self):
        for rule in ({}, {"networks": []}, {"networks": None}):
            scope = autheliamodel.networks_scope(rule)
            self.assertIs(scope.kind, autheliamodel.NetworkScope.Kind.UNSPECIFIED, rule)
            self.assertEqual(scope.cidrs, ())
            self.assertIsNone(scope.raw)

    def test_a_string_or_a_list_is_the_scope_the_file_wrote(self):
        for rule in (
            {"networks": "10.244.0.0/16"},
            {"networks": ["10.244.0.0/16"]},
        ):
            scope = autheliamodel.networks_scope(rule)
            self.assertIs(scope.kind, autheliamodel.NetworkScope.Kind.LISTED, rule)
            self.assertEqual(scope.cidrs, ("10.244.0.0/16",))

    def test_a_value_that_is_not_a_string_or_a_list_is_unreadable(self):
        scope = autheliamodel.networks_scope({"networks": 7})
        self.assertIs(scope.kind, autheliamodel.NetworkScope.Kind.UNREADABLE)
        self.assertEqual(scope.raw, 7)
        self.assertEqual(scope.cidrs, ())

    def test_an_unreadable_scope_cannot_be_built_without_the_value_it_refused(self):
        """The invariant lives in the TYPE: there is no unreadable scope with no value."""
        with self.assertRaises(ValueError):
            autheliamodel.NetworkScope(autheliamodel.NetworkScope.Kind.UNREADABLE)
        with self.assertRaises(ValueError):
            autheliamodel.NetworkScope(autheliamodel.NetworkScope.Kind.LISTED, ())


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
        """Total: the walk needs an id and a digest, and neither may be a traceback."""
        text = self.edit(
            "      - client_id: 'grafana'",
            "      - 'outline'\n      - client_id: 'grafana'",
        )
        model = self.read(text)
        self.assertEqual([c.client_id for c in model.oidc_clients], ["outline", "grafana"])
        self.assertEqual(model.oidc_clients[0].client_secret, "")

    def test_a_config_with_no_clients_answers_an_empty_tuple(self):
        """No `clients` list is a legitimate config: this file is not required to run an
        OIDC provider, so the walk has nothing to weigh and says so with an empty tuple."""
        text = GREEN.split("    clients:\n", 1)[0]
        self.assertEqual(self.read(text).oidc_clients, ())

    def test_the_clients_read_even_when_access_control_is_gone(self):
        """Two subjects, one file: the digest walk must not go blind because the gate did."""
        text = GREEN.replace(
            "access_control:\n  default_policy: 'deny'\n  rules:\n"
            "    - domain:\n        - 'authelia.example.com'\n        - 'grafana.example.com'\n      policy: 'bypass'\n"
            "    - domain_regex: '^.*\\.raenzo\\.com$'\n      subject: 'user:zhao'\n      policy: 'one_factor'\n",
            "",
        )
        model = self.read(text)
        self.assertEqual(self.subjects(model), ["table"])
        self.assertEqual([c.client_id for c in model.oidc_clients], ["grafana"])


class RealFilesTest(unittest.TestCase):
    """The control against the files that are actually there — the anti-vacuous cases.

    A table of eight cells can be wrong in a way no inline fixture notices: it can describe
    a derivation and a policy table that do not exist. So both real files are read —
    `terraform/cloudflare/locals.tf` through `cfmodel.read`, `apps/authelia/configmap.yaml`
    through `autheliamodel.read` — and every row's columns are asserted against them. A
    table row that disagrees with either file fails HERE, as a test, instead of arriving as
    a finding about a repository that is internally consistent. The gate RULE (#425) has no
    model of its own: `terraform/cloudflare/enroll.tf` is read as text, which is the layer
    every check in this repo reads Terraform at.
    """

    def zone(self) -> str:
        """The zone, read the way check 18 reads it: `variables.tf`'s own default."""
        text = tfread.hcl_without_comments(
            (REPO / "terraform/cloudflare/variables.tf").read_text(encoding="utf-8")
        )
        read = tfread.quoted_default(text, "zone_name")
        self.assertTrue(read.ok, read)
        return read.value

    def cf(self) -> cfmodel.CfModel:
        text = (REPO / "terraform/cloudflare/locals.tf").read_text(encoding="utf-8")
        model = cfmodel.read(text, self.zone())
        self.assertEqual(model.diagnostics, (), "the real derivation must read clean")
        return model

    def test_the_cloudflare_columns_are_what_terraform_derives(self):
        model = self.cf()
        for row in gateclass.ROWS:
            access = model.placement(cfmodel.Surface.ACCESS_APPLICATION, row.name, host="probe")
            skip = model.placement(cfmodel.Surface.WAF_SKIP, row.name, host="probe")
            self.assertIs(
                access,
                cfmodel.Placement.PRESENT if row.access_app else cfmodel.Placement.ABSENT,
                (row.name, access),
            )
            self.assertIs(
                skip,
                cfmodel.Placement.PRESENT if row.waf_skip else cfmodel.Placement.ABSENT,
                (row.name, skip),
            )

    def test_the_egress_column_is_what_terraform_derives(self):
        """The FOURTH column, against the same real file (ADR-0047 D9).

        Two claims. The derivation filters on the row FIELD, not on the Gate Class, so a row
        that does not opt in is on no enrollment surface for ANY class — a `cfmodel` that
        ignored the field would answer PRESENT there and fail. And which classes may carry the
        field is check 1b's rule (the table's `enroll?` cell), so that half is asserted against
        the REAL registry rather than against a literal: exactly one row opts in, and every row
        that does opts in on a class the table says may.
        """
        model = self.cf()
        enroll = cfmodel.Surface.ENROLL
        for row in gateclass.ROWS:
            self.assertIs(
                model.placement(enroll, row.name, host="probe", enroll=False),
                cfmodel.Placement.ABSENT,
                (row.name, "a row that does not enroll is on no enrollment surface"),
            )
            self.assertIs(
                model.placement(enroll, row.name, host="probe", enroll=True),
                cfmodel.Placement.PRESENT,
                (row.name, "the derivation answers the ROW FIELD, not the class"),
            )

        rows = self.registry_rows()
        opted_in = {name: row for name, row in rows.items() if row.get("enroll") is True}
        may_enroll = {row.name for row in gateclass.ROWS if row.egress is gateclass.Egress.ENROLL}
        for name, row in opted_in.items():
            self.assertIn(
                row.get("edge"),
                may_enroll,
                (name, "an opted-in row whose class the table's `egress` cell says may not enroll"),
            )

        # And the per-hostname control, on the names the tree really serves: placement follows
        # the row's OWN field, so neither a model that ignored it nor one that guessed it from
        # the class can pass.
        for owner, served in self.route_hosts().items():
            row = rows.get(owner) or {}
            for host in sorted(served):
                self.assertIs(
                    model.placement(enroll, row.get("edge") or "", host=host, enroll=row.get("enroll") is True),
                    cfmodel.Placement.PRESENT if row.get("enroll") is True else cfmodel.Placement.ABSENT,
                    (owner, host),
                )

    def test_a_native_host_is_enrolled_only_when_its_row_opts_in(self):
        """The membership claim BOTH ways, on a hostname the tree really serves.

        The opted-in half is the question the redirect rule asks: `jellyfin` says
        `enroll: true` (#425), every other row says nothing, and both halves come from the
        real `locals.tf` through `cfmodel.read` — a model that ignored the row field would
        answer ABSENT for the first and PRESENT for nothing.
        """
        model = self.cf()
        native = sorted(self.hosts_by_class().get("native", set()))
        self.assertTrue(native, "no native route hostname — the control is vacuous")
        host = native[0]
        self.assertIs(
            model.placement(cfmodel.Surface.ENROLL, "native", host=host, enroll=True),
            cfmodel.Placement.PRESENT,
            host,
        )
        self.assertIs(
            model.placement(cfmodel.Surface.ENROLL, "native", host=host, enroll=False),
            cfmodel.Placement.ABSENT,
            host,
        )
        # Both ways on the REAL tree: a native hostname that opted in (jellyfin, immich, …) and
        # one that did not (`authelia`, the loop guard's row).
        enrolled = set(self.enrolled_hosts())
        opted = {host for host in native if host in enrolled}
        self.assertTrue(opted, "no native hostname is enrolled — the control is vacuous")
        self.assertTrue(set(native) - opted, "every native hostname is enrolled — the other half is vacuous")

    def test_no_class_is_on_both_inbound_surfaces(self):
        """The Access application and the WAF skip are complements over the four classes —
        a name is behind one of those two INBOUND surfaces or the other, never both (the
        non-HTTP tunnel origin's `extra_*` exemption is the one deliberate exception, and it
        is not a row).

        The enrollment surface is not a third member of that partition: it overlaps the WAF
        skip for `native` by design (an enrolled address keeps skipping the geo challenge), and
        it is not inbound at all — CONTEXT.md's **Egress Enrollment** is about which egress an
        inbound request arrives from, so the complement claim is stated about the two surfaces
        it holds for.
        """
        model = self.cf()
        for row in gateclass.ROWS:
            access = model.placement(cfmodel.Surface.ACCESS_APPLICATION, row.name, host="probe")
            skip = model.placement(cfmodel.Surface.WAF_SKIP, row.name, host="probe")
            self.assertNotEqual(
                (access is cfmodel.Placement.PRESENT, skip is cfmodel.Placement.PRESENT),
                (True, True),
                row.name,
            )

    def registry_rows(self) -> dict[str, dict]:
        """Both ResourceSets' rows, keyed by name — the same merge the lint does."""
        merged: dict[str, dict] = {}
        for rel in ("clusters/home/infra-pivot.yaml", "clusters/home/app-registry.yaml"):
            doc = yaml.safe_load((REPO / rel).read_text(encoding="utf-8"))
            for row in lintrepo.resourceset_inputs(doc):
                merged[row["name"]] = row
        return merged

    def route_hosts(self) -> dict[str, set[str]]:
        """Every tracked route hostname, keyed by the directory that owns the route file.

        The same input `locals.tf` reads (`local.app_hosts`/`local.infra_hosts`), and the only
        hostname source this suite needs: which of those names a surface holds is the MODEL's
        answer below, never a filter re-run here.
        """
        hosts: dict[str, set[str]] = {}
        for rel in sorted(lintrepo.git_ls_files(REPO)):
            parts = rel.split("/")
            if len(parts) != 3 or parts[0] not in ("apps", "infrastructure") or parts[2] != "httproute.yaml":
                continue
            doc = yaml.safe_load((REPO / rel).read_text(encoding="utf-8"))
            hosts.setdefault(parts[1], set()).update((doc.get("spec") or {}).get("hostnames") or [])
        return hosts

    def hosts_by_class(self) -> dict[str, set[str]]:
        """Every tracked route hostname, grouped by the Gate Class of the row that owns it."""
        rows = self.registry_rows()
        out: dict[str, set[str]] = {}
        for owner, served in self.route_hosts().items():
            cls = (rows.get(owner) or {}).get("edge")
            if not gateclass.is_class(cls):
                continue
            out.setdefault(cls, set()).update(served)
        return out

    def authelia(self) -> autheliamodel.AutheliaModel:
        doc = yaml.safe_load((REPO / "apps/authelia/configmap.yaml").read_text(encoding="utf-8"))
        model = autheliamodel.read(doc.get("data", {}).get("configuration.yml", ""))
        self.assertEqual(model.diagnostics, (), "the real policy table must read clean")
        return model

    def test_the_ext_auth_column_is_what_the_real_policy_table_says(self):
        """Per hostname, not per class: the Authelia side is hand-typed, so the claim is
        about the names the rows actually serve."""
        model = self.authelia()
        hosts = self.hosts_by_class()
        for row in gateclass.ROWS:
            served = hosts.get(row.name, set())
            self.assertTrue(served, f"no real route hostname for class {row.name} — the control is vacuous")
            for host in sorted(served):
                verdict = model.bypass(host)
                self.assertIs(
                    verdict.placement,
                    autheliamodel.Bypass.BYPASS
                    if row.ext_auth is gateclass.ExtAuth.BYPASS
                    else autheliamodel.Bypass.ABSENT,
                    (row.name, host, verdict),
                )

    def test_the_enroll_rule_is_the_one_that_decides(self):
        """ADR-0047 D3's two requirements on `apps/authelia/configmap.yaml`, which no check can
        see: check 4b only asks whether a `gated` host is absent from the bypass list — the
        answer is ABSENT whether the rule is missing, shadowed by the `domain_regex`
        fallback, or carrying a `subject`.

        So the assertions are the model's own: the deciding rule must be a literal one (a
        rule with a predicate reports `rule is None`), and it must sit ABOVE the fallback
        that matches every name in the zone. Those two are what make
        `policy: 'one_factor'` reachable for friends at all — the fallback's `subject:
        'user:zhao'` would lock every friend out of the one page that enrolls them.
        """
        model = self.authelia()
        verdict = model.bypass("enroll.example.com")
        self.assertIs(
            verdict.placement,
            autheliamodel.Bypass.ABSENT,
            "a gated name asks for no bypass rule — check 4b's expectation",
        )
        self.assertIsNotNone(verdict.rule, "the enrollment rule must decide, not the default policy")
        fallback = next(r for r in model.rules if "domain_regex" in r.predicates)
        self.assertLess(verdict.rule, fallback.number, "the enrollment rule must sit ABOVE the fallback")
        self.assertEqual([c.field for c in verdict.causes], [], "no subject / networks on this rule")

    def test_the_enroll_page_is_a_gated_row_that_serves_a_route(self):
        """The rule guards a real object (check 4c's half), and the row it belongs to is
        `gated` — the page is behind both gates and enrolls nobody itself."""
        rows = self.registry_rows()
        self.assertEqual((rows.get("enroll") or {}).get("edge"), "gated")
        route = REPO / "apps/enroll/httproute.yaml"
        self.assertTrue(route.is_file(), "apps/enroll/httproute.yaml is what the rule guards")
        doc = yaml.safe_load(route.read_text(encoding="utf-8"))
        self.assertEqual((doc.get("spec") or {}).get("hostnames"), ["enroll.example.com"])

    def test_every_class_the_real_rows_use_is_a_row_of_the_table(self):
        """The vocabulary covers the tree, and the tree covers the vocabulary.

        Both directions matter. A class a row declares but the table lacks is the typo
        check 1b reports; a row of the table no row uses means the table describes a
        placement nothing on the tree exercises — one of the two columns would then be
        asserted only against a synthetic "probe" hostname, which is how a table stops
        describing the repository (a fifth class arrives WITH its placement, or not at
        all).
        """
        used = {
            row.get("edge")
            for row in self.registry_rows().values()
            if row.get("edge") is not None
        }
        self.assertTrue(used, "no row declares a Gate Class — the control is vacuous")
        self.assertEqual(sorted(str(c) for c in used - set(gateclass.NAMES)), [])
        self.assertEqual(sorted(set(gateclass.NAMES) - used), [], "a table row nothing uses")

    # -- the gate rule itself (#425, ADR-0047 D1/D8) -----------------------
    # The third surface stops being an empty set here, so what lands in the file that
    # renders it is asserted the way every check in this repo reads Terraform: as TEXT.
    # `terraform plan` cannot be the answer (R2 state, plus a token that exists only inside
    # the apply gate), and the one mistake that matters — a hostname typed into the rule
    # instead of derived from the rows — is visible in the bytes.

    # The gate lives in the WAF phase, not the redirect phase: `ip.src in $my_vps` is reliable
    # there and is NOT reliable in `http_request_dynamic_redirect` on every PoP (ADR-0047's third
    # amendment carries the measurement). `enroll.tf` still owns the redirect PHASE — it holds
    # the adopted dashboard rule — so both files are read here.
    GATE_TF = "terraform/cloudflare/waf.tf"
    RULESET_TF = "terraform/cloudflare/enroll.tf"
    GATE_REF = "block-unenrolled-egress"

    def gate_tf(self) -> str:
        """`waf.tf` as text, refusing a missing file rather than passing vacuously."""
        path = REPO / self.GATE_TF
        self.assertTrue(path.is_file(), f"{self.GATE_TF} holds the Egress Gate (ADR-0047)")
        return path.read_text(encoding="utf-8")

    def gate_hcl(self) -> str:
        """`waf.tf` with its comments stripped — the readers' view.

        A claim about what Terraform is TOLD may not be satisfied by a comment beside it,
        which is why every assertion below reads the stripped text.
        """
        return tfread.hcl_without_comments(self.gate_tf())

    def ruleset_hcl(self) -> str:
        """`enroll.tf` with its comments stripped — the redirect phase's owner."""
        return tfread.hcl_without_comments((REPO / self.RULESET_TF).read_text(encoding="utf-8"))

    def rule_expression(self, ref: str) -> str:
        """The `expression = "…"` of the ONE rule carrying `ref`, escapes undone.

        Addressed by REF, not by a substring of the expression: `waf.tf` holds five rules whose
        expressions share fragments, so a substring finds the wrong one the day a rule is
        edited. The value is read by `tfread.hcl_template`, which keeps a `${…}` interpolation
        whole — no check here parses HCL itself (`scripts/tfread.py`'s header).
        """
        text = self.gate_hcl()
        at = text.find(f'"{ref}"')
        self.assertGreaterEqual(at, 0, f"{self.GATE_TF}: no rule carries ref {ref!r}")
        line = next(
            (c.strip() for c in text[at:].splitlines() if c.strip().startswith("expression")),
            None,
        )
        self.assertIsNotNone(line, f"rule {ref!r} has no expression")
        read = tfread.hcl_template(line.partition("=")[2])
        self.assertTrue(read.ok, read)
        return read.value

    def gate_expression(self) -> str:
        return self.rule_expression(self.GATE_REF)

    # The ONE interpolation the rule renders: `local.enrolled_host_list` (sorted in locals.tf)
    # quoted with `%q` into the `http.host in {...}` set.
    LIST_INTERPOLATION = '${join(" ", [for h in local.enrolled_host_list : format("%q", h)])}'

    def enrolled_hosts(self) -> list[str]:
        """The gate's answer set, as the DERIVATION answers it — one question per real hostname.

        `local.enrolled_host_list` is `sort(tolist(local.enrolled_hosts))`, and what
        `local.enrolled_hosts` keeps is exactly what `cfmodel` models, so the expected set is
        the model's placements over the hostnames the tree really serves. Re-deriving the
        filter here (row field → hostname) would be a second, unmodelled copy of `locals.tf` —
        the seam this suite exists to avoid, since a change to the derivation would then have
        to be made twice before anything failed.
        """
        model = self.cf()
        rows = self.registry_rows()
        return sorted(
            host
            for owner, served in self.route_hosts().items()
            for host in served
            if model.placement(
                cfmodel.Surface.ENROLL,
                (rows.get(owner) or {}).get("edge") or "",
                host=host,
                enroll=(rows.get(owner) or {}).get("enroll") is True,
            )
            is cfmodel.Placement.PRESENT
        )

    def rendered_expression(self, expression: str, hosts: list[str]) -> str:
        """The rule's expression with its ONE interpolation rendered from `hosts`."""
        self.assertEqual(expression.count("${"), 1, f"the gate renders one interpolation: {expression}")
        self.assertIn(self.LIST_INTERPOLATION, expression)
        rendered = " ".join(f'"{host}"' for host in hosts)
        return expression.replace(self.LIST_INTERPOLATION, rendered)

    def test_the_gate_rule_renders_the_derived_host_set(self):
        """The expression is RENDERED from `local.enrolled_host_list`, never typed.

        A literal hostname here is the retired per-name allowlist coming back in the one place
        where it decides who may reach an app at all — and nothing else in the tree would
        contradict it. So the claim is the RENDERED expression: `hosts` is the model's answer
        for the names the tree serves (`enrolled_hosts`), and substituting it must reproduce
        the file byte for byte. A typed-in name, a stale local or a changed derivation all move
        what this expects. Why the rule is a Single Redirect rather than a WAF rule is
        ADR-0047's (facts 1-2); this pins that it is in that phase and nowhere else.
        """
        expression = self.gate_expression()
        hosts = self.enrolled_hosts()
        self.assertTrue(hosts, "no hostname is enrolled — the control is vacuous")
        self.assertNotIn('"jellyfin.example.com"', expression, "no hostname is typed into the rule")
        self.assertEqual(
            self.rendered_expression(expression, hosts),
            "(http.host in {" + " ".join(f'"{host}"' for host in hosts) + "} and not ip.src in $my_vps)",
        )
        self.assertRegex(self.gate_hcl(), r'phase\s*=\s*"http_request_firewall_custom"')
        # The redirect phase is still this root's — it holds an adopted dashboard rule — but it
        # must not carry a second form of the gate: two forms is how one of them silently stops
        # being true (ADR-0047's third amendment records the swap back).
        self.assertNotIn(self.LIST_INTERPOLATION, self.ruleset_hcl(), "the gate does not live in the redirect phase")

    def test_the_gate_iterates_the_sorted_list(self):
        """A `toset` has no iteration order, so an unsorted `join()` rewrites the expression —
        and dirties the plan — between runs for no change of meaning.

        The sort is stated ONCE, in the derivation (`local.enrolled_host_list`), exactly as
        `bypass_host_list` already is; a rule that iterated `local.enrolled_hosts` directly
        would be the same bug on the new surface.
        """
        text = tfread.hcl_without_comments((REPO / "terraform/cloudflare/locals.tf").read_text(encoding="utf-8"))
        body = tfread.hcl_locals_body(text)
        self.assertTrue(body.ok, body)
        attrs = tfread.hcl_locals_attrs(body.value)
        self.assertTrue(attrs.ok, attrs)
        self.assertIn("enrolled_host_list", attrs.value, "the rule renders a local the block must declare")
        self.assertEqual(" ".join(attrs.value["enrolled_host_list"].split()), "sort(tolist(local.enrolled_hosts))")
        expression = self.gate_expression()
        self.assertIn("local.enrolled_host_list", expression)
        self.assertNotIn("local.enrolled_hosts", expression, "iterate the SORTED list, not the toset")

    def test_the_gate_keeps_the_operator_escape_hatch(self):
        """`not ip.src in $my_vps` — ADR-0047 D8's argument lives there; this pins the half.

        The second half of the expression is hand-written on purpose (a dashboard list,
        referenced by name), and softening it is what turns the first apply into a self-lockout.
        """
        self.assertIn("not ip.src in $my_vps", self.gate_expression())

    def test_the_gate_sits_above_the_native_skip(self):
        """ORDER IS THE DECISION, the same one the two blocks at the top of the file answer to.

        A `skip` with `ruleset = "current"` ends the phase, so a gate placed BELOW
        `bypass-class-skip` never runs for the very hosts it names — the gate would read as
        installed and do nothing. This pins the position rather than the intent.

        The 302 form (`concat("https://${local.enroll_page}/?next=", http.host)` — the page's name
        from ONE local, the host from the request) is deliberately absent: it was the shipped
        shape until the list reference turned out to be PoP-dependent, and ADR-0047's third
        amendment is where it comes back from.
        """
        order = [
            self.gate_hcl().find(f'"{ref}"')
            for ref in ("block-unenrolled-egress", "bypass-class-skip")
        ]
        self.assertTrue(all(at >= 0 for at in order), f"a rule is missing from {self.GATE_TF}")
        self.assertLess(order[0], order[1], "the block must be evaluated before the skip that ends the phase")
        self.assertNotIn("action      = \"redirect\"", self.gate_expression())

    def test_the_enroll_page_is_not_in_the_gated_set(self):
        """A redirect on the page itself is a loop, so the one page you need while everything
        redirects stays out of the set (ADR-0047 D6).

        Membership is derived, so it stays out by not opting in — asserted both on the set
        the rule renders and on the row that owns the page.
        """
        route = REPO / "apps/enroll/httproute.yaml"
        doc = yaml.safe_load(route.read_text(encoding="utf-8"))
        self.assertEqual((doc.get("spec") or {}).get("hostnames"), ["enroll.example.com"])
        self.assertNotIn("enroll.example.com", self.enrolled_hosts())
        self.assertIsNot(self.registry_rows()["enroll"].get("enroll"), True)

    def test_the_gate_renders_every_opted_in_row_and_only_those(self):
        """The row field is the ONLY edit that closes a name, and this is the whole set.

        Every `native` row a browser on the same egress can stand in for — the TV, the photos,
        the model gateway, the phone's notifications, the password manager. `authelia` is absent
        on purpose (the loop guard below). A name here that no row opted into, or one missing
        that did, fails this line, which is what makes adding or removing a row a deliberate
        two-file edit instead of a YAML change nobody notices.
        """
        self.assertIs(self.registry_rows()["jellyfin"].get("enroll"), True)
        self.assertEqual(
            self.enrolled_hosts(),
            [
                "immich.example.com",
                "jellyfin.example.com",
                "magpie.example.com",
                "ntfy.example.com",
                "vaultwarden.example.com",
            ],
        )

    def test_the_idp_can_never_be_gated(self):
        """`authelia` is `native` for exactly one reason: the IdP answers before any session.

        Gating it closes the enrollment page's own login — the gate sends the browser to the
        enroll page, the enroll page asks Access, Access federates to Authelia, and Authelia
        is behind the gate. A loop, not a preference, which is why the field on that row is a
        mistake this suite refuses rather than one a reader has to remember.
        """
        rows = self.registry_rows()
        self.assertEqual(rows["authelia"].get("edge"), "native")
        self.assertIsNot(rows["authelia"].get("enroll"), True)
        self.assertNotIn("authelia.example.com", self.enrolled_hosts())

    def test_the_adopted_dashboard_rule_is_declared_and_outside_the_conditional(self):
        """Adopting this ruleset made the root the owner of a rule it did not write.

        Measured 2026-11-29: the phase's entry point already existed and held one
        dashboard-written rule — `example.com/*` → `www.example.com/${1}`, ref
        `b715e81d…`. A ruleset's `rules` list is the WHOLE truth about the phase, so
        declaring only the gate deletes that redirect on the first apply. Same reason
        `waf.tf` carries its two dashboard rules verbatim.

        The ordering assertion is the load-bearing one: the adopted rule sits in the
        `concat` OUTSIDE the `enrolled_hosts` conditional, so the rollback (empty set →
        `rules = []`) removes the gate without removing the apex redirect.
        """
        hcl = " ".join(self.ruleset_hcl().split())
        self.assertIn('"b715e81d17864490ad906e9843c6d98d"', hcl, "the adopted rule is declared")
        self.assertIn("http_request_dynamic_redirect", hcl, "and it stays in the phase it was written for")
        self.assertNotIn(self.LIST_INTERPOLATION, hcl, "the gate is not here (see the WAF block)")
        for token in (
            'http.request.full_uri wildcard r\\"https://example.com/*\\"',
            "wildcard_replace(",
            "www.example.com/$${1}",
            "status_code = 301",
            "preserve_query_string = true",
        ):
            self.assertIn(token, hcl, f"the adopted apex→www rule lost {token!r}")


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
    # A mapping or a sequence replaced by a scalar at each level the model's `.get`
    # chain walks. Every one of these used to reach the model as an empty answer at
    # best and as an `AttributeError` out of `read()` at worst.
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
        # `None` and `0` are here because the caller reads the key out of a ConfigMap and
        # a missing `configuration.yml` is exactly that value: the model answers, the
        # caller reports.
        for text in (*BROKEN, None, 0, b"x"):
            model = autheliamodel.read(text)  # type: ignore[arg-type]
            self.assertIsInstance(model, autheliamodel.AutheliaModel, text)
            self.assertIsInstance(model.bypass("a.example.com"), autheliamodel.Verdict, text)
            for diagnostic in model.diagnostics:
                self.assertIsInstance(diagnostic, autheliamodel.Diagnostic)
                self.assertTrue(diagnostic.message)

    def test_a_cause_is_carried_exactly_when_the_host_is_unknowable(self):
        """The lattice's invariant: a placed host has no cause, an unplaceable one names it."""
        for text in (GREEN, "", "access_control:\n  rules: 7\n", BROKEN[7]):
            model = autheliamodel.read(text)
            for host in ("authelia.example.com", "nobody.example.com"):
                verdict = model.bypass(host)
                self.assertEqual(
                    bool(verdict.causes),
                    verdict.placement is autheliamodel.Bypass.UNKNOWABLE,
                    (text, host, verdict),
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
