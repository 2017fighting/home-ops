"""The Storage Model: StorageClass and VolumeSnapshotClass reference validation.

PURE INPUTS IN, DIAGNOSTICS OUT — `diagnose(manifest_docs)` discovers every declared
`StorageClass` and `VolumeSnapshotClass`, checks every `storageClass` / `storageClassName`
reference and `volumeSnapshot.className` reference (including embedded YAML payloads inside
ConfigMap `data` for `valuesFrom`), and returns formatted diagnostic sentences. It opens no
files, holds no `Snapshot` or `Finding`, and imports nothing beyond the standard library,
PyYAML, and `yamlshape`.
"""

from __future__ import annotations

from collections.abc import Iterator
from collections.abc import Sequence

import yaml
import yamlio

import yamlshape

STORAGE_CLASS_KEYS = ("storageClass", "storageClassName")
SNAPSHOT_CLASS_KEYS = ("className",)
SNAPSHOT_CLASS_PARENT = "volumeSnapshot"


def storage_refs(
    node: object,
    path: str = "",
    parent_key: str = "",
    in_configmap_data: bool = False,
) -> Iterator[tuple[str, str, str]]:
    """Yield `(dotted-path, value, kind)` for every storage or snapshot class reference."""
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{path}.{k}" if path else str(k)
            if in_configmap_data:
                yield from storage_refs(v, here, str(k), True)
            elif k in STORAGE_CLASS_KEYS and isinstance(v, str) and v:
                yield here, v, "storage"
            elif k in SNAPSHOT_CLASS_KEYS and parent_key == SNAPSHOT_CLASS_PARENT and isinstance(v, str) and v:
                yield here, v, "snapshot"
            else:
                yield from storage_refs(v, here, str(k), False)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            yield from storage_refs(item, f"{path}[{i}]", parent_key, in_configmap_data)


def diagnose(manifest_docs: Sequence[tuple[str, Sequence[object]]]) -> tuple[str, ...]:
    """Verify every storage and snapshot class reference across `(rel_path, docs)` pairs."""
    out: list[str] = []
    declared: set[str] = set()
    declared_snapshot: set[str] = set()

    for _, docs in manifest_docs:
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            kind = doc.get("kind")
            if kind not in ("StorageClass", "VolumeSnapshotClass"):
                continue
            md = doc.get("metadata")
            name = md.get("name") if isinstance(md, dict) else None
            if isinstance(name, str) and name:
                (declared if kind == "StorageClass" else declared_snapshot).add(name)

    declared_by_kind = {"storage": declared, "snapshot": declared_snapshot}
    label_by_kind = {"storage": "storage class", "snapshot": "VolumeSnapshotClass"}

    for kind, decl in declared_by_kind.items():
        if not decl:
            out.append(
                f"no {label_by_kind[kind]} is declared anywhere in the repo, yet references "
                f"to one exist — the declaration was removed or is unreadable, so this check "
                f"cannot validate {label_by_kind[kind]} references"
            )

    for rel, docs in manifest_docs:
        for doc in docs:
            if not isinstance(doc, dict) or doc.get("kind") in ("StorageClass", "VolumeSnapshotClass"):
                continue
            refs = list(storage_refs(doc, in_configmap_data=(doc.get("kind") == "ConfigMap")))
            for where, value, kind in refs:
                decl = declared_by_kind[kind]
                if value not in decl:
                    out.append(
                        f"{rel}: {where} names {label_by_kind[kind]} {value!r}, which the "
                        f"repo does not declare (declared: {sorted(decl)}) — "
                        + (
                            "the claim would never bind"
                            if kind == "storage"
                            else "recovery points would silently not be created"
                        )
                    )
            if doc.get("kind") == "ConfigMap":
                data, data_err = yamlshape.mapping(doc, "data")
                if data_err is not None:
                    out.append(
                        data_err.format(
                            rel,
                            "a ConfigMap's values (where a `valuesFrom` payload carries a class "
                            "reference) cannot be read, so nothing inside this one is weighed here",
                        )
                    )
                for key, payload in (data if data is not None else {}).items():
                    if not isinstance(payload, str) or not any(
                        k in payload for k in STORAGE_CLASS_KEYS + SNAPSHOT_CLASS_KEYS
                    ):
                        continue
                    try:
                        embedded = yamlio.load(payload)
                    except yaml.YAMLError:
                        continue
                    for where, value, kind in storage_refs(embedded, f"data.{key}", in_configmap_data=False):
                        decl = declared_by_kind[kind]
                        if value not in decl:
                            out.append(
                                f"{rel}: {where} (a ConfigMap value consumed via valuesFrom) "
                                f"names {label_by_kind[kind]} {value!r}, which the repo does "
                                f"not declare (declared: {sorted(decl)})"
                            )
    return tuple(out)
