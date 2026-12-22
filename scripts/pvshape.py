"""The PersistentVolume shape: where a volume's bytes actually live, said once.

`pv_backing` answers the one question both storage audits print — "where is this PV's data, so a
reader can go and look before deleting anything" — and it is not a read: it is a formatting rule
over a document already in hand. Two members (`pv-audit`, `pvc-audit`) render it, and the rule has
three spellings of one fact in a fixed precedence:

    csi.volumeAttributes.nfsPath   the substrate's static NFS volumes (`<server>:<path>`)
    spec.nfs                       a plain NFS volume (`<server>:<path>`)
    csi.volumeHandle               everything truenas-csi provisions (the handle IS the dataset or
                                   zvol path, which is why this is the fallback rather than a label)

Three sources and an order is exactly the shape that drifts when it is copied, and a wrong answer
here is not cosmetic: it is the string a human uses to find the dataset before deleting a volume
(ADR-0016). Deliberately its own module rather than a line in either audit: it is the one thing
`pv` and `pvc` genuinely share, and it must stay stdlib-only so `pvc-audit` (which reads no YAML)
pays no parser for it. `storagemodel.py` is the other candidate home and is not this: that module
judges StorageClass references and imports PyYAML.
"""

from __future__ import annotations

from typing import Any


def pv_backing(pv: dict[str, Any] | None) -> str:
    """Where a PersistentVolume's data lives, for a reader who has to inspect or delete it."""
    if not pv:
        return "-"
    spec = pv.get("spec") or {}
    attrs = (spec.get("csi") or {}).get("volumeAttributes") or {}
    if attrs.get("nfsPath"):
        return f"{attrs.get('nfsServer')}:{attrs.get('nfsPath')}"
    nfs = spec.get("nfs") or {}
    if nfs:
        return f"{nfs.get('server')}:{nfs.get('path')}"
    return (spec.get("csi") or {}).get("volumeHandle") or "-"
