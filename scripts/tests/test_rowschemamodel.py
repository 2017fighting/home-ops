"""The Row Schema Model's contract (`scripts/rowschemamodel.py`): pure inputs in, diagnostics out.

SEAM — `rowschemamodel.diagnose(rosters, *, hosts_of, external_readers, ...)`.
Every schema declaration, template-read, comment-stripping, citation, value-type, and
cross-field invariant (#331, ADR-0051/0052) is exercised directly over in-memory docs and
strings without `FixtureTree`, `Snapshot`, or global monkey-patching.

Usage: uv run scripts/tests/test_rowschemamodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import dataclasses
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import gateclass  # noqa: E402
from harness import module_imports  # noqa: E402
import rowschemamodel  # noqa: E402


def _registry_doc(inputs: list[dict], *, extra_template: str = "") -> dict:
    return {
        "spec": {
            "inputs": inputs,
            "steps": [
                {
                    "resourcesTemplate": (
                        "metadata:\n"
                        "  name: << inputs.name >>\n"
                        "  labels:\n"
                        + extra_template
                        + '    <<- range $k, $v := inputs | dig "extraNsLabels" (dict) >>\n'
                        "    << $k >>: << $v | quote >>\n"
                        "    <<- end >>\n"
                    )
                },
                {
                    "resourcesTemplate": (
                        "spec:\n"
                        "  path: ./<< inputs.path >>\n"
                        '  dependsOn: << inputs | dig "deps" list | toJson >>\n'
                    )
                },
            ],
        }
    }


def _pivot_doc(inputs: list[dict], *, extra_template: str = "") -> dict:
    return {
        "spec": {
            "inputs": inputs,
            "resources": [
                {
                    "metadata": {"name": "<< inputs.name >>"},
                    "spec": {
                        "path": "./<< inputs.path >>",
                        "sourceRef": {"name": '<< inputs | dig "source" "flux-system" >>'},
                        "timeout": '<< inputs | dig "timeout" "5m" >>',
                        "wait": '<< inputs | dig "wait" true >>',
                        "dependsOn": '<< inputs | dig "deps" list | toJson >>',
                        "extra": extra_template,
                    },
                }
            ],
        }
    }


GREEN_EXTERNAL = {"terraform/cloudflare/locals.tf": "local.public_hosts\nlocal.preferred_hosts\nlocal.mtls_host_list\n"}


class RowSchemaInterfaceTest(unittest.TestCase):
    def test_imports_stdlib_and_the_pure_models_only(self):
        imported = module_imports(SCRIPTS / "rowschemamodel.py")
        allowed = {
            "__future__",
            "collections",
            "dataclasses",
            "difflib",
            "gateclass",
            "re",
            "reporead",
            "tfread",
            "yamlshape",
        }
        self.assertEqual(imported - allowed, set())

    def test_vocabulary_and_schemas_agree(self):
        self.assertEqual(len(rowschemamodel.SCHEMAS), 2)
        self.assertEqual(len({s.where for s in rowschemamodel.SCHEMAS}), 2)
        for schema in rowschemamodel.SCHEMAS:
            self.assertTrue(set(schema.fields) <= set(rowschemamodel.ROW_FIELDS))
        self.assertEqual(
            {field for schema in rowschemamodel.SCHEMAS for field in schema.fields},
            set(rowschemamodel.ROW_FIELDS),
        )
        for field, entry in rowschemamodel.ROW_FIELDS.items():
            self.assertIn(entry.kind, rowschemamodel.ROW_VALIDATORS, f"ROW_FIELDS[{field!r}].kind")


class RowSchemaContractTest(unittest.TestCase):
    def _rosters(
        self,
        reg_rows: list[dict] | None = None,
        pivot_rows: list[dict] | None = None,
        *,
        reg_extra: str = "",
        pivot_extra: str = "",
        schemas: tuple[rowschemamodel.RowSchema, rowschemamodel.RowSchema] = rowschemamodel.SCHEMAS,
    ) -> tuple[rowschemamodel.RosterInput, ...]:
        reg_schema, pivot_schema = schemas
        reg_inputs = (
            reg_rows
            if reg_rows is not None
            else [{"name": "rauthy", "path": "apps/rauthy", "edge": "native"}]
        )
        piv_inputs = (
            pivot_rows
            if pivot_rows is not None
            else [{"name": "edge", "path": "infrastructure/edge"}]
        )
        return (
            rowschemamodel.RosterInput(reg_schema, _registry_doc(reg_inputs, extra_template=reg_extra)),
            rowschemamodel.RosterInput(pivot_schema, _pivot_doc(piv_inputs, extra_template=pivot_extra)),
        )

    def test_green_control_has_no_diagnostics(self):
        diags = rowschemamodel.diagnose(
            self._rosters(),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
        )
        self.assertEqual(diags, ())

    def test_declared_field_never_read_by_template_is_reported_without_global_mutation(self):
        reg_schema, pivot_schema = rowschemamodel.SCHEMAS
        custom_reg = rowschemamodel.RowSchema(
            where=reg_schema.where,
            template=reg_schema.template,
            label=reg_schema.label,
            fields=reg_schema.fields + ("timeout",),
        )
        diags = rowschemamodel.diagnose(
            self._rosters(schemas=(custom_reg, pivot_schema)),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
        )
        self.assertEqual(len(diags), 1, diags)
        label, msg = diags[0]
        self.assertEqual(label, "registry")
        self.assertIn("declares 'timeout', which this template never reads", msg)

    def test_undescribed_kind_in_row_fields_reports_schema_diagnostic(self):
        orig = rowschemamodel.ROW_FIELDS["edge"]
        custom_fields = {
            **rowschemamodel.ROW_FIELDS,
            "edge": dataclasses.replace(orig, kind="gate_class"),  # type: ignore[arg-type]
        }
        diags = rowschemamodel.diagnose(
            self._rosters(),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
            row_fields=custom_fields,
        )
        self.assertEqual(len(diags), 1, diags)
        self.assertEqual(diags[0][0], "schema")
        self.assertIn("'gate_class', which is not one of ROW_VALIDATORS", diags[0][1])
        self.assertEqual(
            rowschemamodel.value_problems(rowschemamodel.SCHEMAS[0], "edge", "machin", row_fields=custom_fields),
            [],
        )

    def test_roster_naming_unknown_field_reports_diagnostic_and_survives(self):
        reg_schema, pivot_schema = rowschemamodel.SCHEMAS
        custom_reg = rowschemamodel.RowSchema(
            where=reg_schema.where,
            template=reg_schema.template,
            label=reg_schema.label,
            fields=reg_schema.fields + ("mystery",),
        )
        diags = rowschemamodel.diagnose(
            self._rosters(schemas=(custom_reg, pivot_schema)),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
        )
        self.assertEqual(len(diags), 1, diags)
        self.assertEqual(diags[0][0], "registry")
        self.assertIn("SCHEMAS declares 'mystery', which ROW_FIELDS does not describe", diags[0][1])
        self.assertEqual(rowschemamodel.value_problems(custom_reg, "mystery", "x"), [])

    def test_yaml_comment_naming_field_does_not_satisfy_template_reads(self):
        reg_schema, pivot_schema = rowschemamodel.SCHEMAS
        custom_reg = rowschemamodel.RowSchema(
            where=reg_schema.where,
            template=reg_schema.template,
            label=reg_schema.label,
            fields=reg_schema.fields + ("timeout",),
        )
        diags = rowschemamodel.diagnose(
            self._rosters(
                reg_rows=[{"name": "app", "path": "apps/app", "timeout": "30m"}],
                reg_extra='    # (was: << inputs | dig "timeout" "5m" >>)\n',
                schemas=(custom_reg, pivot_schema),
            ),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
        )
        self.assertEqual(len(diags), 1, diags)
        self.assertIn("declares 'timeout', which this template never reads", diags[0][1])

    def test_quoted_hash_does_not_hide_subsequent_template_read(self):
        reg_schema, pivot_schema = rowschemamodel.SCHEMAS
        custom_reg = rowschemamodel.RowSchema(
            where=reg_schema.where,
            template=reg_schema.template,
            label=reg_schema.label,
            fields=reg_schema.fields + ("timeout",),
        )
        diags = rowschemamodel.diagnose(
            self._rosters(
                reg_rows=[{"name": "app", "path": "apps/app", "timeout": "30m"}],
                reg_extra='    note: "a # b" # trailing\n    timeout: << inputs | dig "timeout" "5m" >>\n',
                schemas=(custom_reg, pivot_schema),
            ),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
        )
        self.assertEqual(diags, ())

        bad = rowschemamodel.diagnose(
            self._rosters(
                reg_rows=[{"name": "app", "path": "apps/app", "timeout": "30min"}],
                reg_extra='    note: "a # b"\n    timeout: << inputs | dig "timeout" "5m" >>\n',
                schemas=(custom_reg, pivot_schema),
            ),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
        )
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("expected a Go duration", bad[0][1])

    def test_template_read_missing_from_schema_is_reported(self):
        diags = rowschemamodel.diagnose(
            self._rosters(pivot_extra='<< inputs | dig "retry" "10s" >>'),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
        )
        self.assertEqual(len(diags), 1, diags)
        self.assertIn("the template reads 'retry' but ROW_FIELDS does not describe it", diags[0][1])

    def test_external_citation_also_read_in_template_is_reported(self):
        diags = rowschemamodel.diagnose(
            self._rosters(reg_extra='    published: << inputs | dig "public" false >>\n'),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
        )
        self.assertEqual(len(diags), 1, diags)
        self.assertIn("'public' is declared read OUTSIDE the template", diags[0][1])

    def test_missing_and_stale_external_reader_citations(self):
        missing = rowschemamodel.diagnose(
            self._rosters(),
            hosts_of=lambda _: (),
            external_readers={},
        )
        # `public` and `preferred` cite the file in both rosters; `edge` cites nothing.
        # THREE fields cite `locals.tf` since ADR-0063 (`public`, `preferred`, `mtls`), and both
        # rosters declare each of them: six citations, not the four ADR-0052 left behind.
        self.assertEqual(len(missing), 6, missing)
        self.assertIn("which this commit does not have", missing[0][1])

        stale = rowschemamodel.diagnose(
            self._rosters(),
            hosts_of=lambda _: (),
            external_readers={"terraform/cloudflare/locals.tf": "row.public\n"},
        )
        self.assertEqual(len(stale), 4, stale)
        # Sorted by field name: `mtls`, `preferred`, `public` — one finding each, per roster.
        self.assertIn("no longer mentions 'mtls'", stale[0][1])
        self.assertIn("no longer mentions 'preferred'", stale[1][1])

    def test_a_citation_satisfied_only_by_an_hcl_comment_is_stale(self):
        """The hole `edge` used to fall through: a `# …` note is not a reader.

        `terraform/cloudflare/locals.tf` carries a paragraph saying ADR-0051 removed `edge`
        from that file. While that field cited the file, an unstripped substring search
        matched the note and the stale citation stayed green — a citation checked against
        the comment announcing it was wrong. Stripped, both cited fields are stale and the
        report says which field, not merely that the file changed.
        """
        diags = rowschemamodel.diagnose(
            self._rosters(),
            hosts_of=lambda _: (),
            external_readers={
                "terraform/cloudflare/locals.tf": (
                    "# `public` and `preferred` were read here before ADR-0051;\n"
                    "/* preferred too */\n"
                    "locals {\n  unrelated = 1\n}\n"
                )
            },
        )
        self.assertEqual(len(diags), 6, diags)
        self.assertTrue(all("outside its comments" in msg for _, msg in diags), diags)

    def test_a_live_mention_in_the_same_file_still_satisfies_the_citation(self):
        """The other half of stripping: code that mentions the field is a reader."""
        diags = rowschemamodel.diagnose(
            self._rosters(),
            hosts_of=lambda _: (),
            external_readers={
                "terraform/cloudflare/locals.tf": (
                    "# public and preferred are both names below\n"
                    "locals {\n"
                    "  public_rows    = local.all_rows\n"
                    "  preferred_rows = local.all_rows\n"
                    "  mtls_rows      = local.all_rows\n"
                    "}\n"
                )
            },
        )
        self.assertEqual(diags, ())

    def test_a_field_cannot_both_cite_a_reader_and_say_none_reads_it(self):
        """One field, one answer: the two declarations are the same claim about one question."""
        custom = {
            **rowschemamodel.ROW_FIELDS,
            "public": dataclasses.replace(
                rowschemamodel.ROW_FIELDS["public"], no_external_reader="nothing reads it"
            ),
        }
        diags = rowschemamodel.diagnose(
            self._rosters(),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
            row_fields=custom,
        )
        self.assertEqual(len(diags), 1, diags)
        self.assertEqual(diags[0][0], "schema")
        self.assertIn("'public' cites terraform/cloudflare/locals.tf", diags[0][1])
        self.assertIn("AND says no file does", diags[0][1])

    def test_a_declared_unread_field_is_not_the_inert_field_finding(self):
        """`edge` renders nothing and is read nowhere: the declaration is what keeps it legal.

        Without `no_external_reader` the same schema field is the inert-field finding, so
        this pins the exemption to the sentence rather than to the field's name.
        """
        custom = {
            **rowschemamodel.ROW_FIELDS,
            "edge": dataclasses.replace(rowschemamodel.ROW_FIELDS["edge"], no_external_reader=""),
        }
        diags = rowschemamodel.diagnose(
            (
                rowschemamodel.RosterInput(
                    rowschemamodel.SCHEMAS[0],
                    _registry_doc([{"name": "rauthy", "path": "apps/rauthy", "edge": "native"}]),
                ),
                rowschemamodel.RosterInput(
                    rowschemamodel.SCHEMAS[1],
                    _pivot_doc([{"name": "edge", "path": "infrastructure/edge"}]),
                ),
            ),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
            row_fields=custom,
        )
        self.assertEqual([label for label, _ in diags], ["registry", "pivot"])
        self.assertTrue(all("declares 'edge', which this template never reads" in msg for _, msg in diags), diags)

    def test_unknown_field_hints_typo_and_other_roster_and_retired_tombstone(self):
        diags = rowschemamodel.diagnose(
            self._rosters(
                reg_rows=[
                    {"name": "a", "path": "apps/a", "extraNsLabel": {}},
                    {"name": "b", "path": "apps/b", "timeout": "30m"},
                ],
                pivot_rows=[
                    {"name": "edge", "path": "infrastructure/edge", "profile": "gpu"},
                ],
            ),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
        )
        labels = [label for label, _ in diags]
        self.assertEqual(labels, ["registry", "registry", "profile"])
        self.assertIn("Did you mean 'extraNsLabels'?", diags[0][1])
        self.assertIn("is a field of the pivot rows", diags[1][1])
        self.assertIn("`profile` is retired (#217", diags[2][1])

    def test_field_validators_and_missing_required_field(self):
        diags = rowschemamodel.diagnose(
            self._rosters(
                reg_rows=[
                    {"name": "a", "edge": "sso"},
                    {"name": "b", "path": "./apps/b", "edge": "so", "deps": ["edge", {"name": "ok", "retry": 1}]},
                    {"name": "c", "path": "apps/c", "extraNsLabels": {rowschemamodel.PRUNE_DISABLED_KEY: "enabled", "k": {"nested": 1}}},
                ],
                pivot_rows=[
                    {"name": "edge", "path": "infrastructure/edge", "edge": "machin", "wait": "no", "timeout": 30},
                ],
            ),
            hosts_of=lambda _: (),
            external_readers=GREEN_EXTERNAL,
        )
        msgs = "\n".join(m for _, m in diags)
        self.assertIn("declares no 'path'", msgs)
        self.assertIn("missingkey=error", msgs)
        self.assertIn("with no leading `./`", msgs)
        self.assertIn("declares edge: 'so'", msgs)
        self.assertIn("declares deps entry #1: 'edge' — not an object", msgs)
        self.assertIn("carrying ['retry']", msgs)
        self.assertIn("OVERRIDES the template's prune-disabled marker", msgs)
        self.assertIn("both sides must be strings", msgs)
        self.assertIn("declares edge: 'machin', which is not a Gate Class", msgs)
        for name in gateclass.NAMES:
            self.assertIn(name, msgs)
        self.assertIn("expected bare true or false", msgs)
        self.assertIn("expected a Go duration", msgs)

    def test_public_and_preferred_conjunction_rules(self):
        diags = rowschemamodel.diagnose(
            self._rosters(
                reg_rows=[
                    {"name": "voidauth", "path": "apps/voidauth", "edge": "native", "public": True},
                    {"name": "sso_app", "path": "apps/sso_app", "edge": "sso", "public": True},
                    {"name": "priv_pref", "path": "apps/priv_pref", "edge": "sso", "preferred": True},
                    {"name": "no_route", "path": "apps/no_route", "edge": "native", "public": True},
                    {"name": "false_pub", "path": "apps/false_pub", "edge": "native", "public": False},
                    {"name": "str_pref", "path": "apps/str_pref", "edge": "native", "public": True, "preferred": "saas.sin.fan"},
                    {"name": "ok_pub", "path": "apps/ok_pub", "edge": "native", "public": True, "preferred": True},
                ]
            ),
            hosts_of=lambda n: ("ok.example.com",) if n in ("voidauth", "sso_app", "str_pref", "ok_pub") else (),
            external_readers=GREEN_EXTERNAL,
        )
        msgs_by_row = [(label, msg) for label, msg in diags]
        joined = "\n".join(msg for _, msg in msgs_by_row)
        self.assertIn("row 'voidauth' declares public: true on `voidauth`", joined)
        self.assertIn("row 'sso_app' declares public: true on edge: 'sso'", joined)
        self.assertIn("row 'priv_pref' declares `preferred` without `public: true`", joined)
        self.assertIn("row 'no_route' declares public: true but no route hostname derives from it", joined)
        self.assertIn("row 'false_pub' declares public: False", joined)
        self.assertIn("row 'str_pref' declares preferred: 'saas.sin.fan'", joined)
        self.assertNotIn("row 'ok_pub'", joined)

    def test_gate_groups_is_the_gated_admission_on_both_ends(self):
        """ADR-0085 D6: `gateGroups` is mandatory on `gated`, refused elsewhere, and literal."""
        diags = rowschemamodel.diagnose(
            self._rosters(
                reg_rows=[
                    {"name": "ok_gated", "path": "apps/ok_gated", "edge": "gated", "gateGroups": ["friends"]},
                    {"name": "no_groups", "path": "apps/no_groups", "edge": "gated"},
                    {"name": "empty", "path": "apps/empty", "edge": "gated", "gateGroups": []},
                    {"name": "wild", "path": "apps/wild", "edge": "gated", "gateGroups": ["*"]},
                    {"name": "twice", "path": "apps/twice", "edge": "gated", "gateGroups": ["friends", "friends"]},
                    {"name": "bypassed", "path": "apps/bypassed", "edge": "sso", "gateGroups": ["friends"]},
                    {"name": "routeless", "path": "apps/routeless", "edge": "gated", "gateGroups": ["friends"]},
                ]
            ),
            hosts_of=lambda n: () if n == "routeless" else ("ok.example.com",),
            external_readers=GREEN_EXTERNAL,
        )
        joined = "\n".join(msg for _, msg in diags)
        self.assertIn("row 'no_groups' is `edge: gated` but declares no gateGroups", joined)
        self.assertIn("row 'empty' declares gateGroups: []", joined)
        self.assertIn("row 'wild' declares gateGroups entry '*'", joined)
        self.assertIn("row 'twice' declares gateGroups with a repeated entry", joined)
        self.assertIn("row 'bypassed' declares gateGroups on edge: 'sso'", joined)
        self.assertIn("row 'routeless' declares gateGroups but no route hostname derives from it", joined)
        self.assertNotIn("row 'ok_gated'", joined)

    def test_non_mapping_resourceset_shapes_and_non_mapping_row(self):
        reg_schema, pivot_schema = rowschemamodel.SCHEMAS
        rosters = (
            rowschemamodel.RosterInput(reg_schema, {"spec": 7}),
            rowschemamodel.RosterInput(pivot_schema, _pivot_doc(["not-a-dict"])),  # type: ignore[list-item]
        )
        diags = rowschemamodel.diagnose(rosters, hosts_of=lambda _: (), external_readers=GREEN_EXTERNAL)
        self.assertEqual(len(diags), 2, diags)
        self.assertIn("`spec` is int, not a mapping", diags[0][1])
        self.assertIn("input row #1 is 'not-a-dict', not a mapping with a `name`", diags[1][1])


if __name__ == "__main__":
    unittest.main()
