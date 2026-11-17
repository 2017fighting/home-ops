#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Contract tests for scripts/render-namespace-check.py.

SEAM — THE CLI, over a directory of renders. The checker has no library surface
worth reaching into: its whole job is "given what kustomize produced, name every
namespaced object that forgot its namespace", and its public interface is the
audit family's three codes plus the single OK line on stdout. So every test here
writes a rendered directory, runs the script as a subprocess, and asserts on the
exit code and the streams. That is also the seam validate.sh uses, so a passing
test and a passing gate mean the same thing.

WHY THE REGRESSION CASE IS A CONFIGMAP GENERATOR. The bug this exists for
(2026-11-17) was `configMapGenerator` without `namespace:`: kustomize emits
`pve-freeze-watchdog-622g6c624d` with no namespace, kubeconform accepts it
(namespace is optional in the schema), and Flux's server-side apply refuses it —
the first signal arrived from the cluster. The first case below is that exact
render, hash suffix and all.

DELIBERATELY OUT OF SCOPE: whether rendering itself worked (that is validate.sh,
whose renders feed this), and whether the live cluster has healthy objects (that
is `mise run ns-audit` and its siblings). What is not out of scope is that a
missing namespace is reported as a finding rather than as a crash, and that an
empty or unreadable input is "could not look" (2) rather than "clean" (0) — the
same distinction scripts/audit_common.py argues for.

Usage: uv run --script scripts/tests/test_render_namespace_check.py   (also in validate.sh)
"""

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "render-namespace-check.py")


def run(directory: str | None) -> subprocess.CompletedProcess:
    args = [sys.executable, SCRIPT] if directory is None else [sys.executable, SCRIPT, directory]
    return subprocess.run(args, capture_output=True, text=True, check=False)


class RenderNamespaceCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, name: str, body: str) -> None:
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as fh:
            fh.write(textwrap.dedent(body))

    def test_generated_configmap_without_namespace_fails(self) -> None:
        """The 2026-11-17 shape, hash suffix included."""
        self.write(
            "001__infrastructure__pve-freeze-watchdog.yaml",
            """\
            ---
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: pve-freeze-watchdog-622g6c624d
            """,
        )
        out = run(self.dir)
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("ConfigMap/pve-freeze-watchdog-622g6c624d has no metadata.namespace", out.stderr)
        self.assertIn("configMapGenerator", out.stderr)
        self.assertEqual(out.stdout.strip(), "")

    def test_namespaced_object_passes(self) -> None:
        self.write(
            "001__apps__whoami.yaml",
            """\
            ---
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: whoami
              namespace: whoami
            """,
        )
        out = run(self.dir)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(out.stdout.startswith("render-namespace-check: OK"), out.stdout)
        self.assertIn("1 rendered object(s)", out.stdout)

    def test_cluster_scoped_kinds_are_exempt(self) -> None:
        self.write(
            "001__infrastructure__cilium.yaml",
            """\
            ---
            apiVersion: cilium.io/v2alpha1
            kind: CiliumLoadBalancerIPPool
            metadata:
              name: default-pool
            ---
            apiVersion: rbac.authorization.k8s.io/v1
            kind: ClusterRole
            metadata:
              name: something
            ---
            apiVersion: v1
            kind: Namespace
            metadata:
              name: monitoring
            """,
        )
        out = run(self.dir)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_unknown_kind_without_namespace_fails(self) -> None:
        """The allowlist's failure mode is the safe one: unknown means 'demand a namespace'."""
        self.write(
            "001__apps__app.yaml",
            """\
            ---
            apiVersion: example.com/v1
            kind: Widget
            metadata:
              name: w
            """,
        )
        out = run(self.dir)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("Widget/w", out.stderr)

    def test_list_items_are_unwrapped(self) -> None:
        self.write(
            "001__apps__list.yaml",
            """\
            ---
            apiVersion: v1
            kind: List
            items:
              - apiVersion: v1
                kind: ConfigMap
                metadata:
                  name: loose
            """,
        )
        out = run(self.dir)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("ConfigMap/loose has no metadata.namespace", out.stderr)

    def test_empty_directory_is_could_not_look(self) -> None:
        out = run(self.dir)
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn("empty pass is not a clean one", out.stderr)

    def test_missing_argument_is_could_not_look(self) -> None:
        out = run(None)
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn("usage:", out.stderr)

    def test_unparseable_render_is_could_not_look(self) -> None:
        self.write("001__apps__broken.yaml", "kind: [unclosed\n")
        out = run(self.dir)
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn("unparseable YAML", out.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
