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

# The protocol boundary (ADR-0075, check 24). A class says what a volume IS by its
# `parameters.protocol`; the two block values below are the ones that cannot carry a
# second writer. The name prefix is deliberately NOT the source: `truenas-iscsi-*` is a
# naming convention this repo happens to keep, and a class that says `protocol: nvmeof`
# while being called something else would still be a block volume.
BLOCK_PROTOCOLS = frozenset({"iscsi", "nvmeof"})
MANY_WRITERS = "ReadWriteMany"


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


def class_protocols(manifest_docs: Sequence[tuple[str, Sequence[object]]]) -> dict[str, str]:
    """Every declared StorageClass's `parameters.protocol`, lowercased.

    A class that declares none is simply absent from the answer — "which protocol" is what
    such a class has not said, and `protocol_problems` declines to accuse it rather than
    guessing from its name.
    """
    protocols: dict[str, str] = {}
    for _, docs in manifest_docs:
        for doc in docs:
            if not isinstance(doc, dict) or doc.get("kind") != "StorageClass":
                continue
            md = doc.get("metadata")
            name = md.get("name") if isinstance(md, dict) else None
            params = doc.get("parameters")
            proto = params.get("protocol") if isinstance(params, dict) else None
            if isinstance(name, str) and isinstance(proto, str) and proto:
                protocols[name] = proto.lower()
    return protocols


def claims(node: object, where: str = "") -> Iterator[tuple[str, object, object]]:
    """Yield `(where, access_modes, storage_class_name)` for every claim shape in a document.

    Two shapes declare a claim: a `PersistentVolumeClaim` itself, and a workload's
    `spec.volumeClaimTemplates` (which is how `agent-swarm` and every StatefulSet say it —
    the class lives in a chart value, the claim's name is the pod's). Both are judged,
    because the mistake this check exists for is a *manifest* pairing a shared claim with a
    block class, and the template is where half of this repo's claims are written.
    """
    if not isinstance(node, dict):
        return
    spec = node.get("spec")
    if node.get("kind") == "PersistentVolumeClaim" and isinstance(spec, dict):
        yield f"{where}spec" if where else "spec", spec.get("accessModes"), spec.get("storageClassName")
    if isinstance(spec, dict) and isinstance(spec.get("volumeClaimTemplates"), list):
        for i, template in enumerate(spec["volumeClaimTemplates"]):
            tspec = template.get("spec") if isinstance(template, dict) else None
            if isinstance(tspec, dict):
                yield (
                    f"{where}spec.volumeClaimTemplates[{i}].spec",
                    tspec.get("accessModes"),
                    tspec.get("storageClassName"),
                )


def protocol_problems(manifest_docs: Sequence[tuple[str, Sequence[object]]]) -> tuple[str, ...]:
    """A `ReadWriteMany` claim on a block class — the one pairing that cannot work (ADR-0075).

    Not a tuning mismatch: two Nodes mounting one zvol is corruption, and the failure mode is
    silent until it is not (two write caches, one block device). The driver has no guard, the
    API server has no opinion, and the claim binds happily — so the only place this is
    catchable is here, offline, before the merge.
    """
    protocols = class_protocols(manifest_docs)
    if not protocols:
        return ()
    out: list[str] = []
    for rel, docs in manifest_docs:
        for doc in docs:
            for where, modes, class_name in claims(doc):
                if not isinstance(class_name, str) or not class_name:
                    continue
                proto = protocols.get(class_name)
                if proto is None or proto not in BLOCK_PROTOCOLS:
                    continue
                if not isinstance(modes, list) or MANY_WRITERS not in modes:
                    continue
                out.append(
                    f"{rel}: {where}.accessModes is {MANY_WRITERS} while {where}.storageClassName "
                    f"names {class_name!r}, whose parameters.protocol is {proto!r} — a block volume "
                    f"has one writer, so a second Node mounting this claim corrupts it silently "
                    f"(ADR-0075); a shared volume is NFS, and a single-writer one is "
                    f"{MANY_WRITERS.replace('Many', 'Once')}"
                )
    return tuple(out)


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
