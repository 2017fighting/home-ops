"""The PersistentVolume shape's contract: three spellings of "where the data is", in one order.

Both storage audits print this string for a human who is about to delete something (ADR-0016), so a
wrong answer is not cosmetic — it sends the reader to the wrong dataset. The precedence is the whole
subject: the substrate's static NFS volumes carry `csi.volumeAttributes.nfsPath`, a plain NFS volume
carries `spec.nfs`, and everything truenas-csi provisions carries a `volumeHandle` that IS the
dataset path. A reader that walked only one of them would report the other kind as "not on a
dataset", which is the noise that trains a reader to ignore the audit.

Stdlib only, and deliberately not `storagemodel.py`: that module imports PyYAML, and `pvc-audit`
reads no YAML, so a shared formatter there would make every run of it pay a parser.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import pvshape  # noqa: E402


class TheBacking(unittest.TestCase):
    def test_a_static_nfs_volume_is_server_colon_path(self):
        self.assertEqual(
            pvshape.pv_backing({"spec": {"nfs": {"server": "192.168.9.4", "path": "/mnt/nova/data/media"}}}),
            "192.168.9.4:/mnt/nova/data/media",
        )

    def test_the_substrate_spelling_wins_when_both_are_present(self):
        """`csi.volumeAttributes.nfsPath` is the substrate's own record of the mount."""
        self.assertEqual(
            pvshape.pv_backing(
                {
                    "spec": {
                        "csi": {"volumeAttributes": {"nfsServer": "192.168.9.4", "nfsPath": "/mnt/nova/data/media"}},
                        "nfs": {"server": "elsewhere", "path": "/ignored"},
                    }
                }
            ),
            "192.168.9.4:/mnt/nova/data/media",
        )

    def test_a_csi_volume_falls_back_to_its_handle(self):
        """For truenas-csi the handle IS the dataset or zvol path."""
        self.assertEqual(
            pvshape.pv_backing({"spec": {"csi": {"volumeHandle": "nova/home-ops/nfs/snap30d/pvc-1234"}}}),
            "nova/home-ops/nfs/snap30d/pvc-1234",
        )

    def test_a_volume_with_nothing_to_say_is_a_dash(self):
        self.assertEqual(pvshape.pv_backing({"spec": {}}), "-")

    def test_an_absent_volume_is_a_dash_rather_than_an_error(self):
        """The callers pass `pvs.get(name)` — a claim whose volume is gone is not a crash."""
        self.assertEqual(pvshape.pv_backing(None), "-")


if __name__ == "__main__":
    unittest.main()
