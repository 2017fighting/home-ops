#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The VIP Ownership Model's contract (`scripts/vipmodel.py`): pure inputs in, diagnostics out.

SEAM — `vipmodel.diagnose(pool_doc, pool_text, scan_files, *, pool_path=...)` and
`vipmodel.parse_ippool_blocks(pool_doc, *, pool_path=...)`.
Exercises Cilium LB pool bounds, comment table sync, and ADR-0010 ownership rules without
`FixtureTree` or `Snapshot`.

Usage: uv run --script scripts/tests/test_vipmodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import textwrap
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import vipmodel  # noqa: E402
import yamlio  # noqa: E402

GREEN_POOL_TEXT = textwrap.dedent("""\
    #   .64  Edge VIP     envoy-edge   pinned in envoyproxy.yaml
    #   .65-.79  free
    apiVersion: cilium.io/v2alpha1
    kind: CiliumLoadBalancerIPPool
    metadata:
      name: default-pool
      annotations:
        home-ops.example.com/vip-ownership: |
          - address: 192.168.9.64
            owner: envoy-edge
            pinned_in: infrastructure/edge/envoyproxy.yaml
            consumers:
              - apps/spine/httproute.yaml
    spec:
      blocks:
        - start: 192.168.9.64
          stop: 192.168.9.79
""")

GREEN_POOL_DOC = yamlio.load(GREEN_POOL_TEXT)


class VipModelTest(unittest.TestCase):
    def test_green_control(self):
        scan = [
            ("infrastructure/edge/envoyproxy.yaml", "loadBalancerIP: 192.168.9.64\n"),
            ("docs/adr/0010.md", "The edge sits on 192.168.9.64.\n"),
        ]
        self.assertEqual(vipmodel.diagnose(GREEN_POOL_DOC, GREEN_POOL_TEXT, scan), ())

    def test_pool_spec_and_blocks_shape_errors(self):
        blocks, msgs = vipmodel.parse_ippool_blocks({"spec": 7})
        self.assertEqual(blocks, [])
        self.assertIn("`spec` is int, not a mapping", msgs[0])

        blocks, msgs = vipmodel.parse_ippool_blocks({"spec": {"blocks": []}})
        self.assertEqual(blocks, [])
        self.assertIn("spec.blocks is missing or empty", msgs[0])

        bounds, msgs = vipmodel.pool_bounds({"spec": {"blocks": [{"start": "bad", "stop": "bad"}]}})
        self.assertEqual(bounds, [])
        self.assertIn("non-numeric start/stop", msgs[0])

    def test_metadata_and_consumers_shape_errors(self):
        doc = {
            "metadata": 7,
            "spec": {"blocks": [{"start": "192.168.9.64", "stop": "192.168.9.79"}]},
        }
        msgs = vipmodel.diagnose(doc, "", [])
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("`metadata` is int", msgs[0])
        self.assertNotIn("missing the", msgs[0])

        bad_consumers_text = GREEN_POOL_TEXT.replace(
            "consumers:\n          - apps/spine/httproute.yaml",
            "consumers: 7",
        )
        msgs = vipmodel.diagnose(
            yamlio.load(bad_consumers_text),
            bad_consumers_text,
            [("apps/spine/httproute.yaml", "vip: 192.168.9.64\n")],
        )
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("`row 192.168.9.64: consumers` is int, not a list", msgs[0])

    def test_comment_table_sync_and_consumer_ownership(self):
        bad_comment = GREEN_POOL_TEXT.replace("envoy-edge", "someone-else", 1)
        msgs = vipmodel.diagnose(GREEN_POOL_DOC, bad_comment, [])
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("comment row says 'someone-else'", msgs[0])

        scan = [
            ("infrastructure/edge/envoyproxy.yaml", "loadBalancerIP: 192.168.9.65\n"),
            ("apps/other/cm.yaml", "addr: 192.168.9.64\n# comment 192.168.9.66\n"),
            ("docs/notes.md", "Stale prose mention 192.168.9.67\n"),
        ]
        msgs = vipmodel.diagnose(GREEN_POOL_DOC, GREEN_POOL_TEXT, scan)
        self.assertEqual(len(msgs), 4, msgs)
        joined = "\n".join(msgs)
        self.assertIn("uses VIP 192.168.9.65, which the ownership table", joined)
        self.assertIn("VIP 192.168.9.64 is owned by 'envoy-edge'", joined)
        self.assertIn("comment names VIP 192.168.9.66", joined)
        self.assertIn("comment names VIP 192.168.9.67", joined)


if __name__ == "__main__":
    unittest.main()
