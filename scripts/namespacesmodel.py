"""The Namespace Model: who declares a namespace, and whether the pruner may delete it.

PURE INPUTS IN, DIAGNOSTICS OUT — `bridge_problems(apps)` and `declared_problems(declared)`
judge every namespace declaration this repository makes, and return formatted sentences. They
open no files, hold no `Snapshot` or `Finding`, and import nothing beyond the standard
library.

WHAT IS ASSERTED, and why it is a model rather than a check (#476). The rule has two halves
that pull in opposite directions and used to be read in two different places, both coupled to
`Snapshot`:

  * APP namespaces are RENDERED, not declared: the App Registry's `namespace` step creates
    one per row before the app's Kustomization builds into it, so a `namespace.yaml` back in
    an app dir is a second owner of one namespace (`bridge_problems`). The rendered namespace
    is invisible to any walk over this repo's manifests — PyYAML parses the registry as one
    ResourceSet and does not evaluate the Go template — which is why the template's own marker
    lines are asserted in `registrytemplate`, and this model only judges the declarations that
    ARE documents.
  * EVERY namespace this repo declares must carry a prune-disabling LABEL
    (`declared_problems`). Without it the namespace is a legitimate GC target, and deleting
    one takes everything inside it: the app's PVCs and secrets, or for `database` the shared
    cluster and every role Secret.

THE MARKER VOCABULARY IS HERE because it is the subject's, and both readers — this model and
`registrytemplate` — ask the same question of different media (a declared label, a literal
line in a template, an annotation on a rendered Kustomization). Two keys, because they protect
against different controllers: the kustomize key guards anything a Flux Kustomization once
applied, the operator key against flux-operator's GC. A namespace may be owned by either, so
either counts.

LABELS ONLY, deliberately. kustomize-controller itself accepts a label OR an annotation
(fluxcd/pkg ssa/utils/meta.go AnyInMetadata reads both), so an annotated namespace WOULD be
protected — but it would be invisible to `kubectl get ns -l <key>=disabled`, the single query
that answers "is anything unprotected?". A first version accepted either and let an
annotation-only namespace pass; verified, and it silently broke that audit.
"""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence

# The kustomize key guards anything a Flux Kustomization once applied; the operator key
# against flux-operator's GC. Both markers are required wherever this repo states them.
PRUNE_DISABLED_KEY = "kustomize.toolkit.fluxcd.io/prune"
OPERATOR_PRUNE_KEY = "fluxcd.controlplane.io/prune"
PRUNE_DISABLED_VALUE = "disabled"

# The file that RENDERS the app namespaces (its `namespace` step), named in the bridge
# message and used as the default by `registrytemplate.read`.
REGISTRY = "clusters/home/app-registry.yaml"


def has_prune_marker(ns_doc: object) -> bool:
    """True when a Namespace document carries a prune-disabling LABEL.

    Labels only — see the module docstring: the annotation form works but is not selectable,
    and the audit this check exists for is `kubectl get ns -l <key>=disabled`.
    """
    md = ns_doc.get("metadata") if isinstance(ns_doc, Mapping) else None
    if not isinstance(md, Mapping):
        return False
    labels = md.get("labels")
    if not isinstance(labels, Mapping):
        return False
    return any(
        isinstance(labels.get(k), str) and labels[k].lower() == PRUNE_DISABLED_VALUE
        for k in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY)
    )


def bridge_problems(apps: Collection[str], *, registry_path: str = REGISTRY) -> tuple[str, ...]:
    """One sentence per app dir that carries a `namespace.yaml` of its own.

    A bridge file re-declares what the registry renders, and the DIFFERENCE between two
    declarations is the only thing that drifts — it passes kustomize, passes kubeconform, and
    no check but this one sees it (verified silent before the registry took ownership).
    """
    return tuple(
        f"apps/{name}/namespace.yaml: bridge file — app namespaces are rendered by "
        f"the App Registry ({registry_path}, 'namespace' step), not "
        f"declared in the app build. Delete this file; the registry already applies "
        f"the namespace before this app's Kustomization exists"
        for name in sorted(apps)
    )


def declared_problems(
    declared: Mapping[str, Sequence[tuple[str, Mapping]]],
    *,
    excused: Collection[str] = (),
) -> tuple[str, ...]:
    """One sentence per declaring file: no usable name, or a namespace with no prune label.

    `declared` maps a namespace name to `[(declaring file, document)]` — the `""` key holds
    documents whose `metadata.name` is missing or not a string, because a file that declares
    a namespace it cannot name declares one nobody can locate. `excused` are sources another
    finding has already named (a bridge file, which is reported as the duplicate it is), so
    this model does not repeat the same file for a second reason; every OTHER declaring file
    is judged on its own, and a namespace declared twice is reported per file.

    Order: the unnamed documents first (in the order the caller collected them), then the
    named ones in name order — the order the check reported before this was a model.
    """
    out: list[str] = []
    for src, _doc in declared.get("", ()):
        out.append(
            f"{src}: Namespace document has no usable metadata.name — cannot tell which "
            f"namespace it declares"
        )
    for ns_name in sorted(n for n in declared if n):
        for src, doc in declared[ns_name]:
            if src in excused:
                continue
            if not has_prune_marker(doc):
                out.append(
                    f"{src}: Namespace {ns_name!r} lacks the {PRUNE_DISABLED_KEY}: "
                    f"{PRUNE_DISABLED_VALUE} label — this repo declares it, so the pruner "
                    f"may delete it and cascade. Use a label, not an annotation, so "
                    f"`kubectl get ns -l {PRUNE_DISABLED_KEY}=disabled` sees it"
                )
    return tuple(out)
