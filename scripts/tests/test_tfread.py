#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The HCL reader's contract: one case per reason, over strings, with no repository.

SEAM — `scripts/tfread.py`'s module interface. Every read answers `Read`: a `value`, or
a `Reason` (`ABSENT`, `EMPTY`, `UNBALANCED`, `UNRECOGNISED`) plus the fragment of
the file worth quoting. That is what a test can cross directly, and it is the point of
the module's existence (#398): the same reader used to be ten functions inside
`scripts/checks/`, where the only way to exercise a parse was to build a fixture repository and
assert on a check's finding.

WHY THIS SUITE EXISTS ALONGSIDE `test_lint.py`. The two answer different questions.
`test_lint.py` pins the REPORT: which labels a damaged tree produces, in which order,
worded how. This suite pins the READER: which obstacle each shape of text hits, and that
nothing a file can contain raises. A check's message is not repeated here, and a finding
is not asserted here — `test_lint.py`'s cases over `terraform/variables.tf`,
`terraform/cloudflare/locals.tf` and the policy files remain the contract for the
callers.

WHAT IS DELIBERATELY ASSERTED HERE, and why each is a promise rather than an observation:

  * `Read` for every failure, never `None`/`""`/`-1` — the three sentinels the module
    replaced, each of which a caller had to know by heart (commit 1 of #398 moved the
    code; commit 2 replaced the sentinels).
  * file shape NEVER raises. The lint's contract excludes tracebacks out of a pre-push
    hook, and a half-read table must arrive as "unreadable" rather than empty: an empty
    set is the one answer that reads as a pass.
  * the fragment is carried, because the callers quote it (`nodes default: row 'cp-0' is
    not a flat …`, `…'s default is '5', not a quoted string`).
  * no dependency on the report: the module imports nothing but the standard library, and
    names no `Finding` — the reader cannot phrase a finding it does not build.

What is NOT here: whether a check uses a reason correctly (its own suite), and whether the
reader models every HCL construct in the repository (it deliberately does not — the
refusal is the contract; `docs/adr/`-level rationale is in the module's header).

Usage: uv run --script scripts/tests/test_tfread.py   (a stage of validate:checks)
"""

import ast
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
sys.path.insert(0, str(SCRIPTS))

import tfread  # noqa: E402


class InterfaceTest(unittest.TestCase):
    """What the module declares about itself: stdlib only, and no `Finding`."""

    def test_the_module_imports_nothing_but_the_standard_library(self):
        tree = ast.parse(pathlib.Path(tfread.__file__).read_text(encoding="utf-8"))
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module.split(".")[0])
        self.assertEqual(names, {"re", "dataclasses", "enum", "typing"}, names)

    def test_the_report_types_are_not_in_scope(self):
        """A reader that could build a `Finding` would own a label and a sentence again."""
        source = pathlib.Path(tfread.__file__).read_text(encoding="utf-8")
        self.assertNotIn("import lintrepo", source)
        self.assertNotIn("Finding(", source)

    def test_ok_is_the_reason_inverted(self):
        self.assertTrue(tfread.Read(value=[]).ok)
        self.assertFalse(tfread.Read(reason=tfread.Reason.ABSENT).ok)


class CommentStrippingTest(unittest.TestCase):
    """`hcl_without_comments`: the brace matcher runs on the result, so comments must go."""

    def test_line_comments_go_and_the_newline_stays(self):
        self.assertEqual(
            tfread.hcl_without_comments('a = 1 # note {\nb = 2 // also {\n'),
            "a = 1 \nb = 2 \n",
        )

    def test_block_comments_go_even_with_a_brace_inside(self):
        self.assertEqual(tfread.hcl_without_comments("a = 1 /* { } */ b = 2"), "a = 1  b = 2")

    def test_a_hash_inside_a_string_is_data(self):
        """A URL fragment and a MAC address are not comments — the reason for a char walk."""
        body = 'url = "http://x/#frag"\nmac = "bc:24:11:09:00:0a"\n'
        self.assertEqual(tfread.hcl_without_comments(body), body)

    def test_an_escaped_quote_does_not_end_the_string(self):
        self.assertEqual(tfread.hcl_without_comments('a = "x\\"y # z"'), 'a = "x\\"y # z"')


class BlockEndTest(unittest.TestCase):
    """`hcl_block_end`: one index, or UNBALANCED — never a -1 a caller must compare."""

    def test_a_balanced_block_reports_its_closing_brace(self):
        text = "{ a = 1 }"
        self.assertEqual(tfread.hcl_block_end(text, 0), tfread.Read(value=text.index("}")))

    def test_an_unclosed_block_is_unbalanced(self):
        self.assertEqual(
            tfread.hcl_block_end("{ a = 1", 0),
            tfread.Read(reason=tfread.Reason.UNBALANCED),
        )

    def test_a_brace_inside_a_string_neither_opens_nor_closes(self):
        text = '{ a = "}" }'
        self.assertEqual(tfread.hcl_block_end(text, 0), tfread.Read(value=len(text) - 1))


class VariableBodyTest(unittest.TestCase):
    """`hcl_variable_body`: ABSENT names the variable; UNBALANCED says the block is half-read."""

    def test_a_present_variable_answers_its_body(self):
        read = tfread.hcl_variable_body('variable "zone" {\n  default = "x"\n}\n', "zone")
        self.assertEqual(read.value, '\n  default = "x"\n')

    def test_a_missing_variable_is_absent_and_names_itself(self):
        read = tfread.hcl_variable_body('variable "other" {}\n', "zone")
        self.assertEqual(read.reason, tfread.Reason.ABSENT)
        self.assertIn('"zone"', read.detail)

    def test_a_half_closed_variable_is_unbalanced_not_absent(self):
        read = tfread.hcl_variable_body('variable "zone" {\n  default = "x"\n', "zone")
        self.assertEqual(read.reason, tfread.Reason.UNBALANCED)

    def test_the_name_is_matched_literally(self):
        """A regex metacharacter in the name must not turn into a pattern."""
        self.assertEqual(
            tfread.hcl_variable_body('variable "a.b" { x = 1 }\n', "a.b").value, " x = 1 "
        )


class AttrsTest(unittest.TestCase):
    """`hcl_attrs`: a flat object's pairs, RAW — and UNRECOGNISED rather than a guess."""

    def test_scalars_are_read_with_their_written_quoting(self):
        read = tfread.hcl_attrs('a = "x y"\n  b = 1\n')
        self.assertEqual(read.value, {"a": '"x y"', "b": "1"})

    def test_an_empty_body_is_an_empty_result_not_a_failure(self):
        self.assertEqual(tfread.hcl_attrs(""), tfread.Read(value={}))

    def test_locals_attrs_accepts_a_single_line_without_trailing_newline(self):
        self.assertEqual(tfread.hcl_locals_attrs(' expression = "a" '), tfread.Read(value={"expression": '"a"'}))

    def test_a_nested_object_is_refused_rather_than_guessed(self):
        """The flat reader's whole point: a nested row is shape drift, not a literal."""
        read = tfread.hcl_attrs('a = "x"\n  nested = { x = 1 }\n')
        self.assertEqual(read.reason, tfread.Reason.UNRECOGNISED)
        self.assertTrue(read.detail.startswith("}"), read.detail)

    def test_a_nested_block_is_skipped_not_refused(self):
        """A `validation { … }` block is legal in a variable body and not an attribute.

        `quoted_default` reads a whole `variable` block, so a validation block beside
        `default` must not turn the answer into UNRECOGNISED — while an attribute whose
        VALUE is an object stays refused (the case above), because that is how a nested
        row in the node table announces shape drift.
        """
        body = 'type = string\n  default = "x"\n  validation {\n    condition = true\n  }\n'
        self.assertEqual(
            tfread.hcl_attrs(body), tfread.Read(value={"type": "string", "default": '"x"'})
        )

    def test_an_unclosed_block_is_still_refused(self):
        """Skipping a block must not swallow a body whose block never closes."""
        read = tfread.hcl_attrs('a = 1\n  validation {\n    condition = true\n')
        self.assertEqual(read.reason, tfread.Reason.UNRECOGNISED)

    def test_an_unclosed_quote_is_refused(self):
        self.assertEqual(tfread.hcl_attrs('a = "x\n'), tfread.Read(
            reason=tfread.Reason.UNRECOGNISED, detail='"x\n'
        ))


class LocalsTest(unittest.TestCase):
    """`hcl_locals_body` / `hcl_locals_attrs`: the multi-line half of the same reader."""

    def test_a_top_level_locals_block_is_found(self):
        read = tfread.hcl_locals_body('locals {\n  a = 1\n}\n')
        self.assertEqual(read.value, "\n  a = 1\n")

    def test_no_locals_block_is_absent(self):
        self.assertEqual(
            tfread.hcl_locals_body("a = 1\n").reason, tfread.Reason.ABSENT
        )

    def test_an_unclosed_locals_block_is_unbalanced(self):
        self.assertEqual(
            tfread.hcl_locals_body("locals {\n  a = 1\n").reason, tfread.Reason.UNBALANCED
        )

    def test_a_multi_line_expression_keeps_its_whole_text(self):
        """The one difference from `hcl_attrs`: `{ for … }`, `toset(flatten([ … ]))`."""
        read = tfread.hcl_locals_attrs('x = toset([\n  "a",\n])\n')
        self.assertEqual(read.value, {"x": 'toset([\n  "a",\n])'})

    def test_residue_is_refused(self):
        read = tfread.hcl_locals_attrs('x = 1\n  } oops\n')
        self.assertEqual(read.reason, tfread.Reason.UNRECOGNISED)


class ResourceBodyTest(unittest.TestCase):
    """`hcl_resource_body`: ABSENT names the resource; UNBALANCED says the block is half-read."""

    def test_a_present_resource_answers_its_body(self):
        text = 'resource "cloudflare_dns_record" "public" {\n  for_each = toset(local.public_host_list)\n}\n'
        read = tfread.hcl_resource_body(text, "cloudflare_dns_record", "public")
        self.assertEqual(read.value, "\n  for_each = toset(local.public_host_list)\n")

    def test_a_missing_resource_is_absent_and_names_itself(self):
        read = tfread.hcl_resource_body('resource "cloudflare_dns_record" "other" {}\n', "cloudflare_dns_record", "public")
        self.assertEqual(read.reason, tfread.Reason.ABSENT)
        self.assertIn("cloudflare_dns_record", read.detail)
        self.assertIn("public", read.detail)

    def test_a_half_closed_resource_is_unbalanced(self):
        read = tfread.hcl_resource_body('resource "cloudflare_dns_record" "public" {\n  zone_id = "x"\n', "cloudflare_dns_record", "public")
        self.assertEqual(read.reason, tfread.Reason.UNBALANCED)


class QuotedDefaultTest(unittest.TestCase):
    """`quoted_default` & `unquote`: four obstacles, four reasons, no sentence."""

    TEXT = 'variable "zone" {\n  default = "eu.example"\n}\n'

    def test_unquote_strips_only_enclosing_double_quotes(self):
        self.assertEqual(tfread.unquote('"192.168.9.80"'), "192.168.9.80")
        self.assertEqual(tfread.unquote('""'), "")
        self.assertIsNone(tfread.unquote("192.168.9.80"))
        self.assertIsNone(tfread.unquote('"unclosed'))

    def test_a_quoted_default_answers_unquoted(self):
        self.assertEqual(tfread.quoted_default(self.TEXT, "zone").value, "eu.example")

    def test_absent_and_unbalanced_survive_from_the_body_read(self):
        self.assertEqual(
            tfread.quoted_default('variable "other" {}\n', "zone").reason, tfread.Reason.ABSENT
        )
        self.assertEqual(
            tfread.quoted_default('variable "zone" { default = "eu"\n', "zone").reason,
            tfread.Reason.UNBALANCED,
        )

    def test_an_empty_default_is_its_own_reason(self):
        """It IS a value, and still unusable — a hostname would carry a bare `-` or `.`."""
        read = tfread.quoted_default('variable "zone" {\n  default = ""\n}\n', "zone")
        self.assertEqual(read.reason, tfread.Reason.EMPTY)

    def test_a_default_that_is_not_a_quoted_string_carries_it_as_written(self):
        read = tfread.quoted_default('variable "zone" {\n  default = 5\n}\n', "zone")
        self.assertEqual(read.reason, tfread.Reason.UNRECOGNISED)
        # `repr`, because the callers interpolate it into "... default is 5, not a quoted
        # string" exactly as the pre-module reader did (`{default!r}`).
        self.assertEqual(read.detail, "'5'")

    def test_a_body_this_reader_refuses_reads_as_an_unknown_default(self):
        read = tfread.quoted_default('variable "zone" {\n  default = { a = 1 }\n}\n', "zone")
        self.assertEqual(read.reason, tfread.Reason.UNRECOGNISED)
        self.assertEqual(read.detail, "None")


class MapDefaultTest(unittest.TestCase):
    """`hcl_map_default`: flat `map(object(...))` defaults, never a partial table."""

    NODES = (
        'variable "nodes" {\n'
        "  type = map(object({\n"
        "    ip = string\n"
        "  }))\n"
        "  default = {\n"
        '    "cp-0" = { vmid = 110, egress_ip = "192.168.9.80" }\n'
        '    cp-1   = { vmid = 111, egress_ip = "192.168.9.81" }\n'
        "  }\n"
        "}\n"
    )

    def test_reads_quoted_and_bare_row_keys(self):
        read = tfread.hcl_map_default(self.NODES, "nodes")
        self.assertEqual(
            read.value,
            {
                "cp-0": {"vmid": "110", "egress_ip": '"192.168.9.80"'},
                "cp-1": {"vmid": "111", "egress_ip": '"192.168.9.81"'},
            },
        )

    def test_absent_and_unbalanced_variable(self):
        self.assertEqual(tfread.hcl_map_default('variable "other" {}', "nodes").reason, tfread.Reason.ABSENT)
        self.assertEqual(
            tfread.hcl_map_default('variable "nodes" {\n  default = {\n', "nodes").reason,
            tfread.Reason.UNBALANCED,
        )

    def test_missing_or_unbalanced_default_map(self):
        self.assertEqual(
            tfread.hcl_map_default('variable "nodes" { type = map(string) }', "nodes").reason,
            tfread.Reason.UNRECOGNISED,
        )
        self.assertEqual(
            tfread.hcl_map_default('variable "nodes" {\n  default = {\n    "cp-0" = { a = 1 }\n', "nodes").reason,
            tfread.Reason.UNBALANCED,
        )

    def test_empty_default_map_is_empty(self):
        read = tfread.hcl_map_default('variable "nodes" { default = {} }', "nodes")
        self.assertEqual(read.reason, tfread.Reason.EMPTY)

    def test_non_flat_row_and_garbage_refuse_whole_table(self):
        nested = 'variable "nodes" {\n  default = {\n    "cp-0" = { a = { b = 1 } }\n  }\n}\n'
        read = tfread.hcl_map_default(nested, "nodes")
        self.assertEqual(read.reason, tfread.Reason.UNRECOGNISED)
        self.assertIn("cp-0", read.detail)
        bad_row = 'variable "nodes" {\n  default = {\n    oops\n  }\n}\n'
        self.assertEqual(tfread.hcl_map_default(bad_row, "nodes").reason, tfread.Reason.UNRECOGNISED)


class ObjectAndGetTest(unittest.TestCase):
    """`hcl_object` and `hcl_get`: nested HCL object reads."""

    def test_hcl_object_parses_attrs_keeping_nested_objects_raw(self):
        raw = '{\n  status_code = 302\n  target_url = {\n    expression = "https://${local.page}/"\n  }\n}'
        read = tfread.hcl_object(raw)
        self.assertTrue(read.ok, read)
        self.assertEqual(read.value["status_code"], "302")
        self.assertTrue(read.value["target_url"].startswith("{"))

    def test_hcl_object_rejects_non_object_residue_and_unbalanced(self):
        self.assertEqual(tfread.hcl_object("[]").reason, tfread.Reason.UNRECOGNISED)
        self.assertEqual(tfread.hcl_object("{ a = 1 } trailing").reason, tfread.Reason.UNRECOGNISED)
        self.assertEqual(tfread.hcl_object("{ a = 1").reason, tfread.Reason.UNBALANCED)

    def test_hcl_get_walks_nested_objects(self):
        attrs = {
            "action_parameters": '{\n  from_value = {\n    status_code = 302\n    target_url = {\n      expression = "x"\n    }\n  }\n}'
        }
        self.assertEqual(
            tfread.hcl_get(attrs, "action_parameters", "from_value", "target_url", "expression").value,
            '"x"',
        )
        self.assertEqual(tfread.hcl_get(attrs, "action_parameters", "missing").reason, tfread.Reason.ABSENT)
        with self.assertRaises(ValueError):
            tfread.hcl_get(attrs)


class TotalTest(unittest.TestCase):
    """Nothing a file can contain raises: the lint's contract, asserted over garbage."""

    BROKEN = (
        "{",
        "}",
        "{}",
        '"',
        "a = ",
        "a = {",
        "variable \"x\" {",
        'resource "a" "b" {',
        "locals {",
        'a = "unclosed',
        "/* unterminated",
        "\x00",
        "variable \"\" {}",
    )

    def test_every_read_answers_rather_than_raising(self):
        for text in self.BROKEN:
            for read in (
                tfread.hcl_block_end(text, 0),
                tfread.hcl_variable_body(text, "x"),
                tfread.hcl_resource_body(text, "a", "b"),
                tfread.hcl_terraform_backend_body(text, "s3"),
                tfread.hcl_attrs(text),
                tfread.hcl_locals_body(text),
                tfread.hcl_locals_attrs(text),
                tfread.quoted_default(text, "x"),
                tfread.hcl_map_default(text, "x"),
                tfread.hcl_object(text),
            ):
                self.assertIsInstance(read, tfread.Read, (text, read))

    def test_a_read_that_failed_always_carries_a_reason(self):
        for text in self.BROKEN:
            for read in (
                tfread.hcl_variable_body(text, "x"),
                tfread.hcl_resource_body(text, "a", "b"),
                tfread.hcl_terraform_backend_body(text, "s3"),
                tfread.hcl_locals_body(text),
                tfread.hcl_locals_attrs(text),
                tfread.quoted_default(text, "x"),
                tfread.hcl_map_default(text, "x"),
            ):
                if not read.ok:
                    self.assertIsNotNone(read.reason, (text, read))
                    self.assertIsNone(read.value, (text, read))


class OutputBodyTest(unittest.TestCase):
    """`hcl_output_body`: one named output out of a file that holds several."""

    TEXT = (
        'output "talos_version" {\n  value = "v1.14.5"\n}\n'
        'output "talos_schematic_id" {\n  value = "abc123"\n}\n'
    )

    def test_a_present_output_answers_its_body_and_not_a_neighbours(self):
        read = tfread.hcl_output_body(self.TEXT, "talos_schematic_id")
        self.assertTrue(read.ok, read)
        self.assertEqual(read.value, '\n  value = "abc123"\n')

    def test_a_missing_output_is_absent_and_names_itself(self):
        read = tfread.hcl_output_body(self.TEXT, "talos_nvidia_schematic_id")
        self.assertEqual(read.reason, tfread.Reason.ABSENT)
        self.assertEqual(read.detail, 'output "talos_nvidia_schematic_id"')

    def test_a_half_closed_output_is_unbalanced(self):
        read = tfread.hcl_output_body('output "talos_schematic_id" {\n  value = "a"\n', "talos_schematic_id")
        self.assertEqual(read.reason, tfread.Reason.UNBALANCED)

    def test_the_name_is_matched_literally(self):
        """A regex-metacharacter in an output name must not turn into a wildcard."""
        text = 'output "talos_schematic_id" {\n  value = "a"\n}\n'
        self.assertEqual(tfread.hcl_output_body(text, "talos.schematic").reason, tfread.Reason.ABSENT)


class TerraformBackendBodyTest(unittest.TestCase):
    """`hcl_terraform_backend_body`: `terraform { backend "<type>" { ... } }`."""

    def test_reads_backend_s3_attrs_and_nested_endpoints(self):
        text = tfread.hcl_without_comments(
            '# terraform { backend "s3" { bucket = "wrong" } }\n'
            'terraform {\n'
            '  backend "s3" {\n'
            '    bucket = "home-ops-tfstate"\n'
            '    key = "terraform/terraform.tfstate"\n'
            '    endpoints = {\n'
            '      s3 = "https://acct.r2.cloudflarestorage.com"\n'
            '    }\n'
            '  }\n'
            '}\n'
        )
        body = tfread.hcl_terraform_backend_body(text, "s3")
        self.assertTrue(body.ok, body)
        attrs = tfread.hcl_locals_attrs(body.value)
        self.assertTrue(attrs.ok, attrs)
        self.assertEqual(tfread.unquote(attrs.value["bucket"]), "home-ops-tfstate")
        endpoint = tfread.hcl_get(attrs.value, "endpoints", "s3")
        self.assertTrue(endpoint.ok, endpoint)
        self.assertEqual(tfread.unquote(endpoint.value), "https://acct.r2.cloudflarestorage.com")

    def test_missing_and_unbalanced_blocks_report_reasons(self):
        self.assertEqual(
            tfread.hcl_terraform_backend_body('resource "x" "y" {}', "s3").reason,
            tfread.Reason.ABSENT,
        )
        self.assertEqual(
            tfread.hcl_terraform_backend_body('terraform { backend "s3" { bucket = "a"', "s3").reason,
            tfread.Reason.UNBALANCED,
        )


if __name__ == "__main__":
    unittest.main()
