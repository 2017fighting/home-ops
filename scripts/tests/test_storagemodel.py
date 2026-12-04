#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The Storage Model's contract (`scripts/storagemodel.py`): pure inputs in, diagnostics out.

SEAM — `storagemodel.diagnose(manifest_docs)`.
Exercises StorageClass / VolumeSnapshotClass discovery, PVC / HelmRelease / Backup
reference resolution, ConfigMap `valuesFrom` embedded YAML scanning, and ConfigMap `data`
shape errors without `FixtureTree` or `Snapshot`.

Usage: uv run --script scripts/tests/test_storagemodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import storagemodel  # noqa: E402

CLASSES = [
    (
        "infrastructure/storage/classes.yaml",
        [
            {"kind": "StorageClass", "metadata": {"name": "truenas-nfs-retain"}},
            {"kind": "VolumeSnapshotClass", "metadata": {"name": "truenas-csi"}},
        ],
    )
]


class StorageModelTest(unittest.TestCase):
    def test_valid_references_and_arbitrary_configmap_keys_pass(self):
        docs = CLASSES + [
            (
                "apps/spine/hr.yaml",
                [
                    {
                        "kind": "HelmRelease",
                        "spec": {
                            "values": {
                                "persistence": {"data": {"storageClassName": "truenas-nfs-retain"}},
                                "static": {"storageClassName": ""},
                            }
                        },
                    }
                ],
            ),
            (
                "apps/spine/cm.yaml",
                [
                    {
                        "kind": "ConfigMap",
                        "data": {
                            "storageClass": "arbitrary-user-key",
                            "raw.txt": "not: [yaml: storageClassName",
                            "values.yaml": "persistence:\n  data:\n    storageClassName: truenas-nfs-retain\n",
                        },
                    }
                ],
            ),
            (
                "infrastructure/db/backup.yaml",
                [{"kind": "Backup", "spec": {"volumeSnapshot": {"className": "truenas-csi"}}}],
            ),
        ]
        self.assertEqual(storagemodel.diagnose(docs), ())

    def test_missing_storage_or_snapshot_class_declaration_is_reported(self):
        msgs = storagemodel.diagnose([("apps/spine/pvc.yaml", [{"kind": "PersistentVolumeClaim"}])])
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("no storage class is declared", msgs[0])
        self.assertIn("no VolumeSnapshotClass is declared", msgs[1])

    def test_unresolved_storage_snapshot_and_valuesfrom_references(self):
        docs = CLASSES + [
            ("apps/spine/hr.yaml", [{"kind": "HelmRelease", "spec": {"persistence": {"storageClassName": "typo"}}}]),
            ("infra/db/backup.yaml", [{"kind": "Backup", "spec": {"volumeSnapshot": {"className": "snap-typo"}}}]),
            (
                "apps/spine/cm.yaml",
                [
                    {
                        "kind": "ConfigMap",
                        "data": {"values.yaml": "persistence:\n  storageClass: cm-typo\n"},
                    }
                ],
            ),
        ]
        msgs = storagemodel.diagnose(docs)
        self.assertEqual(len(msgs), 3, msgs)
        self.assertIn("the claim would never bind", msgs[0])
        self.assertIn("recovery points would silently not be created", msgs[1])
        self.assertIn("consumed via valuesFrom", msgs[2])

    def test_configmap_non_mapping_data_reports_shape_error(self):
        for bad in (7, ["a", "b"]):
            msgs = storagemodel.diagnose(CLASSES + [("apps/spine/cm.yaml", [{"kind": "ConfigMap", "data": bad}])])
            self.assertEqual(len(msgs), 1, msgs)
            self.assertIn("`data` is", msgs[0])
            self.assertIn("not a mapping", msgs[0])


if __name__ == "__main__":
    unittest.main()
