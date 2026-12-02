#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The Gate Class Table's contract (scripts/gateclass.py) and the Authelia Model's
(scripts/autheliamodel.py), #412 — the vocabulary as data, and the table as a model.

THREE SEAMS, one file, because they are one claim. `gateclass.ROWS` / `NAMES` / `row()` /
`is_class()` is the vocabulary; `autheliamodel.read(config_text)` is the reading of the
policy table the vocabulary's first column talks about; and `hostclass.HostClasses` (#441) is
which class a HOSTNAME got, from the row that owns its route. A case here names a ROW of the
table, a SHAPE OF CONFIG TEXT, a HOSTNAME with its rows and routes, or a REAL FILE — never a
check's wording — so a failure lands in the module that broke rather than in check 4b's
sentences. The table is DATA (no import, no repository read, no sentence), which is what lets
its own correctness be a test instead of a finding, and the derivation over it is plain data
in / plain answers out for the same reason.

WHY IT IS A SUITE AND NOT A CONSTANT. The four classes have four consequences each —
Authelia's ext-auth placement, a Cloudflare Access application, the zone WAF's skip, and
whether the row may opt into egress enrollment (ADR-0047 D9). Pre-#412 each was maintained
separately: two literal sets in `scripts/checks/gate.py`, a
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
  * the REAL files as anti-vacuous controls: `terraform/cloudflare/locals.tf` (+ `variables.tf`
    and `enroll.tf`) through `cfmodel.read` and `apps/authelia/configmap.yaml` through
    `autheliamodel.read`, so a table row that disagrees with a derivation fails as a test —
    not as a finding about a repository that is internally consistent. Enrollment rule
    rendering and row-set comparisons live in `cfmodel` + lint check 18 (`test_cfmodel.py` /
    `test_lint.py`).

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
from checks import hostclass  # noqa: E402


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


class HostClassTest(unittest.TestCase):
    """`checks/hostclass.py`: hostname → owner → row → Gate Class, as data (#441).

    THE THIRD SEAM, and the reason it is in this file: it is the SAME CLAIM one level up. The
    table says what each class asks of a gate; this module says which class a hostname got, from
    the row that owns its route. Both answer "what does the edge do with this name", both are
    asserted against real files (`RealFilesTest` below) and both fail as a test rather than as a
    finding about a repository that is internally consistent.

    Every case builds the module from three literals — the App Registry rows, the pivot rows and
    the routes — which is what the plain-data constructor is for. The Snapshot adapter
    (`HostClasses.of`) is exercised through check 4b and check 18 in `test_lint.py`, where a
    repository exists to adapt.
    """

    APPS = {
        "app-gated": {"name": "app-gated", "edge": "gated"},
        "app-native": {"name": "app-native", "edge": "native", "enroll": True},
        "app-quiet": {"name": "app-quiet", "edge": "sso"},
        "edge": {"name": "edge"},
    }
    PIVOT = {"monitoring": {"name": "monitoring", "edge": "sso"}}
    ROUTES = {
        "app-gated": ["gated.example.com"],
        "app-native": ["native.example.com", "native-alt.example.com"],
        "app-quiet": ["quiet.example.com"],
        "monitoring": ["grafana.example.com"],
    }

    def gate(self, apps=None, pivot=None, routes=None) -> hostclass.HostClasses:
        return hostclass.HostClasses(
            self.APPS if apps is None else apps,
            self.PIVOT if pivot is None else pivot,
            self.ROUTES if routes is None else routes,
        )

    ## ---------------------------------------------------------------- the lookup

    def test_a_routed_hostname_carries_its_owner_row_and_class(self):
        gate = self.gate()
        answer = gate.class_of("native.example.com")
        self.assertIsNotNone(answer)
        self.assertEqual(answer.host, "native.example.com")
        self.assertEqual(answer.owner, "app-native")
        self.assertIs(answer.origin, hostclass.Registry.APP)
        self.assertIs(answer.row, self.APPS["app-native"])
        self.assertIs(answer.klass, gateclass.row("native"))

        pivot_answer = gate.class_of("grafana.example.com")
        self.assertIsNotNone(pivot_answer)
        self.assertIs(pivot_answer.origin, hostclass.Registry.PIVOT)
        self.assertIs(gate.row_of("monitoring", origin=hostclass.Registry.PIVOT), self.PIVOT["monitoring"])
        self.assertIsNone(gate.row_of("monitoring", origin=hostclass.Registry.APP))

    def test_a_hostname_no_route_serves_has_no_answer(self):
        """None here is "nothing to classify", not "a row failed to classify"."""
        self.assertIsNone(self.gate().class_of("nowhere.example.com"))

    def test_a_row_with_no_edge_keeps_its_row_and_reports_no_class(self):
        """The three absences are distinguishable, which is why `row` is on the answer.

        A row that declares no `edge:` is check 4b's finding (`route_class`) and a route-bearing
        PIVOT row's is check 18's; both read `row` to say which, so an answer of None would lose
        the difference between them and "no route at all".
        """
        routes = {**self.ROUTES, "edge": ["edge.example.com"]}
        pivot = {**self.PIVOT, "flux-webhook": {"name": "flux-webhook"}}
        routes_with_pivot = {**routes, "flux-webhook": ["flux.example.com"]}
        gate = self.gate(pivot=pivot, routes=routes_with_pivot)
        answer = gate.class_of("edge.example.com")
        self.assertIsNotNone(answer)
        self.assertEqual(answer.owner, "edge")
        self.assertIs(answer.origin, hostclass.Registry.APP)
        self.assertIs(answer.row, self.APPS["edge"])
        self.assertIsNone(answer.klass)
        self.assertEqual(gate.unclassed_routes(hostclass.Registry.APP), [("edge", frozenset({"edge.example.com"}))])
        self.assertEqual(gate.unclassed_routes(hostclass.Registry.PIVOT), [("flux-webhook", frozenset({"flux.example.com"}))])

    def test_an_owner_with_no_row_answers_a_classified_carrying_no_row(self):
        """A route file with no registration: check 1's subject, and this module says so."""
        routes = {**self.ROUTES, "ghost": ["ghost.example.com"]}
        answer = self.gate(routes=routes).class_of("ghost.example.com")
        self.assertIsNotNone(answer)
        self.assertEqual(answer.owner, "ghost")
        self.assertIsNone(answer.origin)
        self.assertIsNone(answer.row)
        self.assertIsNone(answer.klass)

    def test_a_name_both_registries_register_is_classified_by_the_app_row(self):
        """The precedence `all_rows` states, pinned where the derivation now lives."""
        pivot = {**self.PIVOT, "app-gated": {"name": "app-gated", "edge": "native"}}
        answer = self.gate(pivot=pivot).class_of("gated.example.com")
        self.assertEqual(answer.klass, gateclass.row("gated"), "the App Registry row must win")

    def test_hosts_is_every_routed_name_and_hosts_of_is_one_rows(self):
        gate = self.gate()
        self.assertEqual(
            gate.hosts(),
            frozenset(
                {
                    "gated.example.com",
                    "native.example.com",
                    "native-alt.example.com",
                    "quiet.example.com",
                    "grafana.example.com",
                }
            ),
        )
        self.assertEqual(gate.hosts_of("app-native"), frozenset({"native.example.com", "native-alt.example.com"}))
        self.assertEqual(gate.hosts_of("nothing-registers-this"), frozenset())
        self.assertEqual(gate.owner_of("grafana.example.com"), "monitoring")
        self.assertIsNone(gate.owner_of("nowhere.example.com"))

    ## ---------------------------------------------------------------- the port

    def test_ask_of_answers_the_comparisons_three_facts(self):
        ask = self.gate().ask_of("native.example.com")
        self.assertEqual(ask.owner, "app-native")
        self.assertEqual(ask.klass, "native")
        self.assertEqual(ask.surfaces, frozenset({cfmodel.Surface.WAF_SKIP}))
        self.assertTrue(ask.enroll, "the row says `enroll: true`")

    def test_ask_of_is_none_only_when_no_route_serves_the_name(self):
        self.assertIsNone(self.gate().ask_of("nowhere.example.com"))

    def test_ask_of_keeps_the_row_when_it_declares_no_class(self):
        """`klass` None, not None-the-answer: check 18 names the owning row in its messages."""
        routes = {**self.ROUTES, "edge": ["edge.example.com"]}
        ask = self.gate(routes=routes).ask_of("edge.example.com")
        self.assertEqual(ask.owner, "edge")
        self.assertIsNone(ask.klass)
        self.assertEqual(ask.surfaces, frozenset())

    def test_enrolment_is_the_row_field_and_only_on_an_app_registry_row(self):
        """ADR-0047 D1: Terraform derives `enrolled_hosts` from `local.app_rows` alone.

        So the same `enroll: true` on a PIVOT row is not an enrolment, and this is the one
        place that decides it for check 18 — the model used to test `owner in app_names`
        itself, inside `_compare`, one parameter away from the rows it was handed.
        """
        apps = {**self.APPS, "app-quiet": {"name": "app-quiet", "edge": "sso", "enroll": True}}
        pivot = {**self.PIVOT, "monitoring": {"name": "monitoring", "edge": "native", "enroll": True}}
        gate = self.gate(apps=apps, pivot=pivot)
        self.assertTrue(gate.ask_of("quiet.example.com").enroll)
        self.assertFalse(gate.ask_of("grafana.example.com").enroll, "a pivot row cannot enrol")
        self.assertFalse(gate.ask_of("gated.example.com").enroll)

    def test_surfaces_never_asks_for_the_enrolment_surface(self):
        """The enrollment surface is a ROW FIELD, not a class's request (ADR-0047 D9).

        The subject moved here from `test_cfmodel.py` when `diagnose` stopped taking a
        caller-supplied `class_surfaces` mapping (#441): the mapping could name `ENROLL` and the
        model refused it with a `ValueError`. Now the mapping is this module's answer, which
        cannot — asserted for every row rather than for the one shape a caller might write.
        """
        for row in gateclass.ROWS:
            self.assertNotIn(cfmodel.Surface.ENROLL, hostclass.surfaces(row), row.name)

    def test_a_class_asking_for_both_surfaces_says_so(self):
        """Both columns are read, so the partition is the four rows' shape and not a rule.

        A fifth class that wants a WAF skip AND an Access application is one row with two
        `True`s; `requested_by`'s `WAF_SKIP if waf_skip else ACCESS_APPLICATION` would have
        silently given it one of the two.
        """
        both = gateclass.GateClass("both", gateclass.ExtAuth.BYPASS, access_app=True, waf_skip=True, egress=gateclass.Egress.NONE)
        self.assertEqual(
            hostclass.surfaces(both),
            frozenset({cfmodel.Surface.ACCESS_APPLICATION, cfmodel.Surface.WAF_SKIP}),
        )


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
    """Anti-vacuous controls pinning `gateclass.ROWS` against the real repository files.

    Enrollment rule parsing and per-row Cloudflare set comparisons live in `cfmodel` and lint
    check 18 (`test_cfmodel.py` / `test_lint.py`); this class keeps only the vocabulary
    control asserting that `gateclass.ROWS` still matches `locals.tf`, `access_control`, and
    the classes actually used by the registries.
    """

    def cf(self) -> cfmodel.CfModel:
        locals_text = (REPO / "terraform/cloudflare/locals.tf").read_text(encoding="utf-8")
        vars_text = (REPO / "terraform/cloudflare/variables.tf").read_text(encoding="utf-8")
        enroll_text = (REPO / "terraform/cloudflare/enroll.tf").read_text(encoding="utf-8")
        model = cfmodel.read(locals_text, vars_text, enroll_text)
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
        """The fourth column against `cfmodel` plus an anti-vacuous check on real rows."""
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
        opted_in = [name for name, row in rows.items() if row.get("enroll") is True]
        self.assertTrue(opted_in, "no real row opts into enrollment — the control is vacuous")
        may_enroll = {row.name for row in gateclass.ROWS if row.egress is gateclass.Egress.ENROLL}
        for name in opted_in:
            self.assertIn(rows[name].get("edge"), may_enroll, name)

    def test_no_class_is_on_both_inbound_surfaces(self):
        """The Access application and WAF skip are complements over the four classes."""
        model = self.cf()
        for row in gateclass.ROWS:
            access = model.placement(cfmodel.Surface.ACCESS_APPLICATION, row.name, host="probe")
            skip = model.placement(cfmodel.Surface.WAF_SKIP, row.name, host="probe")
            self.assertNotEqual(
                (access is cfmodel.Placement.PRESENT, skip is cfmodel.Placement.PRESENT),
                (True, True),
                row.name,
            )

    def read_registry(self, rel: str) -> dict[str, dict]:
        """One ResourceSet's rows, keyed by name."""
        doc = yaml.safe_load((REPO / rel).read_text(encoding="utf-8"))
        return {
            row["name"]: row
            for row in (doc.get("spec") or {}).get("inputs") or ()
            if isinstance(row, dict) and isinstance(row.get("name"), str)
        }

    def registry_rows(self) -> dict[str, dict]:
        """Both ResourceSets' rows, keyed by name."""
        return {
            **self.read_registry("clusters/home/infra-pivot.yaml"),
            **self.read_registry("clusters/home/app-registry.yaml"),
        }

    def route_hosts(self) -> dict[str, set[str]]:
        """Route hostnames on disk, keyed by owner directory."""
        hosts: dict[str, set[str]] = {}
        for root in ("apps", "infrastructure"):
            for path in sorted((REPO / root).glob("*/httproute.yaml")):
                doc = yaml.safe_load(path.read_text(encoding="utf-8"))
                hosts.setdefault(path.parent.name, set()).update(
                    (doc.get("spec") or {}).get("hostnames") or []
                )
        return hosts

    def hosts_by_class(self) -> dict[str, set[str]]:
        """Every route hostname on disk, grouped via `HostClasses` by Gate Class."""
        gate = hostclass.HostClasses(
            self.read_registry("clusters/home/app-registry.yaml"),
            self.read_registry("clusters/home/infra-pivot.yaml"),
            self.route_hosts(),
        )
        out: dict[str, set[str]] = {}
        for host in gate.hosts():
            classified = gate.class_of(host)
            if classified is not None and classified.klass is not None:
                out.setdefault(classified.klass.name, set()).add(host)
        return out

    def authelia(self) -> autheliamodel.AutheliaModel:
        doc = yaml.safe_load((REPO / "apps/authelia/configmap.yaml").read_text(encoding="utf-8"))
        model = autheliamodel.read(doc.get("data", {}).get("configuration.yml", ""))
        self.assertEqual(model.diagnostics, (), "the real policy table must read clean")
        return model

    def test_the_ext_auth_column_is_what_the_real_policy_table_says(self):
        """Assert `gateclass.ROWS` matches real `access_control` per Gate Class."""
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

    def test_every_class_the_real_rows_use_is_a_row_of_the_table(self):
        """Every class in the registries is in `gateclass.NAMES` and every row is exercised."""
        used = {
            row.get("edge")
            for row in self.registry_rows().values()
            if row.get("edge") is not None
        }
        self.assertTrue(used, "no row declares a Gate Class — the control is vacuous")
        self.assertEqual(sorted(str(c) for c in used - set(gateclass.NAMES)), [])
        self.assertEqual(sorted(set(gateclass.NAMES) - used), [], "a table row nothing uses")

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
