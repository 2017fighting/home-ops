#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The Public Surface Model's contract (`scripts/publicsurface.py`): pure HCL in, diagnostics out.

SEAM — `publicsurface.diagnose(tunnel_text, locals_text, saas_text, *, allowed_hosts=..., paths=...)`.
Every HCL invariant in ADR-0051 and ADR-0053 is exercised here directly over strings without
building the 50-file `SPINE` `FixtureTree`. `scripts/tests/test_lint.py` (`PublicSurfaceTest`)
keeps only the `Snapshot`-level file-presence and `HostClasses` integration cases.

Usage: uv run --script scripts/tests/test_publicsurface.py   (a stage of validate:checks)
"""

from __future__ import annotations

import ast
import pathlib
import sys
import textwrap
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import publicsurface  # noqa: E402


GREEN_LOCALS = textwrap.dedent("""\
    locals {
      public_rows = { for name, row in local.all_rows : name => try(row.public, false) }

      public_hosts = toset(flatten([
        for owner, hosts in local.all_route_hosts : hosts
        if lookup(local.public_rows, owner, false)
      ]))

      preferred_hosts = toset([
        for owner, hosts in local.all_route_hosts : hosts
        if lookup(local.preferred_rows, owner, false)
      ])
      preferred_origin_hosts = { for host in local.preferred_hosts : host => "origin-${host}" }
      preferred_fallback     = "fallback.${var.zone_name}"

      extra_public_hosts = toset(["router-ssh.${var.zone_name}"])

      public_host_list      = sort(tolist(setunion(local.public_hosts, local.extra_public_hosts)))
      public_http_host_list = sort(tolist(local.public_hosts))
      waf_skip_host_list = sort(tolist(setunion(
        local.public_host_list,
        values(local.preferred_origin_hosts),
      )))
    }
""")

GREEN_TUNNEL = textwrap.dedent("""\
    resource "cloudflare_zero_trust_tunnel_cloudflared_config" "edge" {
      config = {
        ingress = concat(
          [for host in local.public_http_host_list : { hostname = host }],
          [for host in local.extra_public_hosts : { hostname = host }],
          [{ service = "http_status:404" }],
        )
      }
    }

    resource "cloudflare_dns_record" "public" {
      for_each = toset(local.public_host_list)
    }
""")

GREEN_SAAS = textwrap.dedent("""\
    resource "cloudflare_custom_hostname" "preferred" {
      for_each = local.preferred_hosts

      hostname             = each.key
      custom_origin_server = local.preferred_origin_hosts[each.key]
    }

    resource "cloudflare_custom_hostname_fallback_origin" "preferred" {
      count  = length(local.preferred_hosts) > 0 ? 1 : 0
      origin = local.preferred_fallback
    }

    resource "cloudflare_dns_record" "preferred_fallback" {
      count   = var.manage_dns && length(local.preferred_hosts) > 0 ? 1 : 0
      name    = local.preferred_fallback
      type    = "A"
      content = "192.0.2.1"
    }
""")


class InterfaceTest(unittest.TestCase):
    """The seam's shape: stdlib and tfread only, no Snapshot/Finding/repo paths."""

    SOURCE = (SCRIPTS / "publicsurface.py").read_text(encoding="utf-8")
    TREE = ast.parse(SOURCE)

    def test_imports_stdlib_and_tfread_only(self) -> None:
        imported: set[str] = set()
        for node in ast.walk(self.TREE):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module.split(".")[0])
        self.assertEqual(
            imported - {"__future__", "collections", "dataclasses", "re", "tfread"},
            set(),
            "publicsurface may import stdlib and tfread only",
        )

    def test_holds_no_finding_or_snapshot(self) -> None:
        names = {node.id for node in ast.walk(self.TREE) if isinstance(node, ast.Name)}
        names |= {node.attr for node in ast.walk(self.TREE) if isinstance(node, ast.Attribute)}
        for forbidden in ("Finding", "Snapshot", "CannotRun", "lintrepo", "checks"):
            self.assertNotIn(forbidden, names)

    def test_no_code_string_names_a_repository_path(self) -> None:
        docstrings: set[str] = set()
        for node in ast.walk(self.TREE):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                doc = ast.get_docstring(node, clean=False)
                if doc is not None:
                    docstrings.add(doc)
        for node in ast.walk(self.TREE):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value not in docstrings:
                for prefix in ("terraform/", "clusters/", "apps/", "infrastructure/"):
                    self.assertNotIn(prefix, node.value)

    def test_gate_delegates_hcl_to_publicsurface_and_uses_hostclasses_directly(self) -> None:
        gate_source = (SCRIPTS / "checks" / "gate.py").read_text(encoding="utf-8")
        gate_tree = ast.parse(gate_source)
        imported = {
            alias.name.split(".")[0]
            for node in ast.walk(gate_tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        self.assertNotIn("tfread", imported)
        self.assertIn("publicsurface", imported)
        self.assertNotIn("def _host_classes", gate_source)


class PublicSurfaceModelTest(unittest.TestCase):
    """Pure HCL invariants for tunnel ingress, locals projections, and SaaS custom hostnames."""

    def test_green_baseline_reads_clean(self) -> None:
        self.assertEqual(publicsurface.diagnose(GREEN_TUNNEL, GREEN_LOCALS, GREEN_SAAS), ())

    def test_wildcard_hostname_in_tunnel_ingress_is_a_diagnostic(self) -> None:
        tunnel = GREEN_TUNNEL.replace(
            "[for host in local.public_http_host_list : { hostname = host }],",
            '[for host in local.public_http_host_list : { hostname = host }],\n'
            '        { hostname = "*.example.com", service = "http_status:404" },',
            1,
        )
        msgs = publicsurface.diagnose(tunnel, GREEN_LOCALS, GREEN_SAAS)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("WILDCARD", msgs[0])

    def test_retired_wildcard_dns_record_and_commented_wildcards_are_ignored(self) -> None:
        tunnel = GREEN_TUNNEL + textwrap.dedent("""\

            // hostname = "*.example.com"
            /* hostname = "*.example.com" */
            resource "cloudflare_dns_record" "wildcard" {
              count = 0
              name  = "*.${var.zone_name}"
            }
        """)
        self.assertEqual(publicsurface.diagnose(tunnel, GREEN_LOCALS, GREEN_SAAS), ())

    def test_stray_hostname_literal_in_tunnel_fires_even_after_string_hash_and_ignores_comments(self) -> None:
        tunnel = GREEN_TUNNEL.replace(
            '[{ service = "http_status:404" }],',
            '[\n        { service = "https://envoy.example.com/#frag", hostname = "rogue.example.com" },\n      ],',
            1,
        )
        tunnel = '// "commented.example.com"\n/* "block.example.com" */\n' + tunnel
        msgs = publicsurface.diagnose(tunnel, GREEN_LOCALS, GREEN_SAAS)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("rogue.example.com", msgs[0])
        self.assertNotIn("commented.example.com", msgs[0])
        self.assertNotIn("block.example.com", msgs[0])

    def test_allowed_hosts_permits_published_route_and_router_ssh(self) -> None:
        tunnel = GREEN_TUNNEL.replace(
            '[{ service = "http_status:404" }],',
            '[\n'
            '        { hostname = "tv.example.com", service = "http_status:404" },\n'
            '        { hostname = "router-ssh.example.com", service = "ssh://192.168.9.1:22" },\n'
            '      ],',
            1,
        )
        self.assertEqual(
            publicsurface.diagnose(
                tunnel,
                GREEN_LOCALS,
                GREEN_SAAS,
                allowed_hosts={"tv.example.com", "router-ssh.example.com"},
            ),
            (),
        )

    def test_tunnel_derivation_must_live_in_the_named_resources_not_comments(self) -> None:
        tunnel_ingress = GREEN_TUNNEL.replace(
            "[for host in local.public_http_host_list : { hostname = host }],",
            '# [for host in local.public_http_host_list : { hostname = host }],\n'
            '        // local.public_http_host_list\n'
            '        { hostname = "router-ssh.example.com", service = "ssh://192.168.9.1:22" },',
            1,
        )
        msgs = publicsurface.diagnose(
            tunnel_ingress, GREEN_LOCALS, GREEN_SAAS, allowed_hosts={"router-ssh.example.com"}
        )
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("local.public_http_host_list", msgs[0])

        tunnel_dns = GREEN_TUNNEL.replace(
            "for_each = toset(local.public_host_list)",
            '/* local.public_host_list */\n  for_each = toset(["router-ssh.example.com"])',
            1,
        )
        msgs = publicsurface.diagnose(
            tunnel_dns, GREEN_LOCALS, GREEN_SAAS, allowed_hosts={"router-ssh.example.com"}
        )
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("local.public_host_list", msgs[0])

    def test_locals_commented_out_row_public_or_extra_public_hosts_is_a_diagnostic(self) -> None:
        locals_no_row_public = GREEN_LOCALS.replace(
            "public_rows = { for name, row in local.all_rows : name => try(row.public, false) }",
            "# row.public\n  public_rows = { for name, row in local.all_rows : name => false }",
            1,
        )
        msgs = publicsurface.diagnose(GREEN_TUNNEL, locals_no_row_public, GREEN_SAAS)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("row.public", msgs[0])

        locals_no_extra = GREEN_LOCALS.replace(
            "public_host_list      = sort(tolist(setunion(local.public_hosts, local.extra_public_hosts)))",
            "// local.extra_public_hosts\n  public_host_list      = sort(tolist(local.public_hosts))",
            1,
        )
        msgs = publicsurface.diagnose(GREEN_TUNNEL, locals_no_extra, GREEN_SAAS)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("local.extra_public_hosts", msgs[0])

    def test_unreadable_or_missing_locals_block_is_a_diagnostic_not_a_traceback(self) -> None:
        msgs = publicsurface.diagnose(GREEN_TUNNEL, "# edge public\nlocals {\n  public_rows = {\n", GREEN_SAAS)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("unbalanced", msgs[0])

    def test_custom_origin_server_must_stay_a_reference(self) -> None:
        saas_wrong_ref = GREEN_SAAS.replace(
            "custom_origin_server = local.preferred_origin_hosts[each.key]",
            'custom_origin_server = "origin-${each.key}.${var.zone_name}"',
            1,
        )
        msgs = publicsurface.diagnose(GREEN_TUNNEL, GREEN_LOCALS, saas_wrong_ref)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("local.preferred_origin_hosts", msgs[0])

        saas_missing_attr = GREEN_SAAS.replace(
            "  custom_origin_server = local.preferred_origin_hosts[each.key]\n",
            "",
            1,
        )
        msgs = publicsurface.diagnose(GREEN_TUNNEL, GREEN_LOCALS, saas_missing_attr)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("no longer sets `custom_origin_server`", msgs[0])

    def test_an_unattributable_custom_hostname_body_is_named_and_does_not_silence_the_file(self) -> None:
        """One shape this reader cannot attribute costs that claim, not the file's others."""
        broken = GREEN_SAAS.replace(
            "  hostname             = each.key\n",
            "  hostname             = each.key\n  custom_origin_server\n",
            1,
        )
        msgs = publicsurface.diagnose(GREEN_TUNNEL, GREEN_LOCALS, broken)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("attributes could not be parsed", msgs[0])
        self.assertIn("local.preferred_origin_hosts", msgs[0])

        both = broken.replace("local.preferred_fallback", "var.fallback_origin")
        msgs = publicsurface.diagnose(GREEN_TUNNEL, GREEN_LOCALS, both)
        self.assertEqual(len(msgs), 2, msgs)
        self.assertTrue(any("no longer reads `local.preferred_fallback`" in m for m in msgs), msgs)

    def test_the_nested_ssl_object_does_not_hide_the_attributes_around_it(self) -> None:
        """`ssl = { … }` is a value, not residue: the expression reader walks over it."""
        declared = textwrap.dedent("""\
        resource "cloudflare_custom_hostname" "preferred" {
          for_each = local.preferred_hosts
          hostname = each.key
          ssl = {
            method                = "txt"
            settings = {
              min_tls_version = "1.0"
            }
          }
          custom_origin_server = local.preferred_origin_hosts[each.key]
        }
        """)
        msgs = publicsurface.diagnose(GREEN_TUNNEL, GREEN_LOCALS, declared)
        self.assertFalse(any("attributes could not be parsed" in m for m in msgs), msgs)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("no longer reads `local.preferred_fallback`", msgs[0])

    def test_hostname_literal_in_saas_tf_is_a_diagnostic_but_testnet_is_not(self) -> None:
        saas_literal = GREEN_SAAS.replace(
            "  origin = local.preferred_fallback",
            '  origin = "fallback.example.com"',
            1,
        )
        msgs = publicsurface.diagnose(GREEN_TUNNEL, GREEN_LOCALS, saas_literal)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("fallback.example.com", msgs[0])

    def test_skip_set_must_include_the_preferred_origin_names(self) -> None:
        locals_no_skip = GREEN_LOCALS.replace("    values(local.preferred_origin_hosts),\n", "", 1)
        msgs = publicsurface.diagnose(GREEN_TUNNEL, locals_no_skip, GREEN_SAAS)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("local.preferred_origin_hosts", msgs[0])

    def test_caller_paths_label_diagnostics_cleanly(self) -> None:
        paths = publicsurface.PublicSurfacePaths(
            locals="tf/locals.tf",
            tunnel="tf/tunnel.tf",
            saas="tf/saas.tf",
        )
        msgs = publicsurface.diagnose(
            'resource "other" "x" {}\n',
            "locals { x = 1 }\n",
            'resource "other" "y" {}\n',
            paths=paths,
        )
        joined = "\n".join(msgs)
        self.assertIn("tf/tunnel.tf:", joined)
        self.assertIn("tf/locals.tf", joined)
        self.assertIn("tf/saas.tf:", joined)


if __name__ == "__main__":
    unittest.main()
