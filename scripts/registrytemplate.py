"""The App Registry Template: what the ResourceSet renders, asserted in ONE module.

PURE INPUTS IN, DIAGNOSTICS OUT — `read(doc)` projects `clusters/home/app-registry.yaml`'s
`spec.steps` once, and the two diagnostic functions each own one check's subject:

    namespace_problems(t)   the 'namespace' step renders every app namespace with BOTH
                            prune markers, unconditionally, and the 'app' step's rendered
                            Kustomization carries BOTH prune annotations (check 11)
    edge_problems(t)        the 'app' step's Kustomization applies an HTTPRoute patch, and
                            that patch's `spec.parentRefs` is the edge identity (check 6)

It opens no files, holds no `Snapshot` or `Finding`, and imports nothing beyond the standard
library, PyYAML, `yamlshape`, and `reporead` (where the registry path and prune markers live).

WHY ONE MODULE (#476). Ownership of this template used to be split three ways — the projection
in `checks._common`, the namespace step and prune markers in `checks/roots.py`, the HTTPRoute
patch chain in `checks/registration.py` — so "what the registry renders" was answered in
three files that had to agree about the same deeply nested walk. The walk now happens once
here, with the two SUBJECTS as functions, and each check keeps only its label: `roots.py`
files `namespace_problems` under `[namespace]`, `registration.py` files `edge_problems` under
`[edge]`.

A SHAPE PROBLEM IS A SENTENCE, not a `Finding`: which label a malformed step or patch reports
under is the CALLER's decision (the two functions are filed under different ones), and the
sentence already names the file, the field, what it met, and what assertion was therefore
declined (`yamlshape.ShapeError.format`).

THE MARKERS ARE LOAD-BEARING LITERALS. PyYAML parses this file as one ResourceSet document
and does not evaluate the Go template inside `spec.steps`, so no `kind: Namespace` document is
collected from it and no walk over this repo's manifests can see the namespaces it renders.
Their protection is asserted HERE, through the template's unconditional marker lines — which
is why `merge` is not used and why the lines are literals rather than row data.
"""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field

from reporead import APP_REGISTRY as REGISTRY
from reporead import OPERATOR_PRUNE_KEY as OPERATOR_PRUNE_KEY
from reporead import PRUNE_DISABLED_KEY as PRUNE_DISABLED_KEY
from reporead import PRUNE_DISABLED_VALUE as PRUNE_DISABLED_VALUE
import yamlio
import yamlshape

# The steps that must exist: `namespace` creates the namespace before the app's own
# Kustomization builds into it, and `app` is where every row's Kustomization is rendered.
REQUIRED_STEPS = ("namespace", "app")

# The edge identity, asserted as a value rather than inferred: the parentRefs the `app` step's
# HTTPRoute patch must state (CONTEXT.md "Edge ParentRef").
EDGE_PARENT_REFS = [{"name": "edge", "namespace": "networking", "sectionName": "websecure"}]


@dataclass(frozen=True)
class Template:
    """One read of the App Registry document: the slots both subjects project.

    `steps_problem` and `patch_chain_problems` are pre-rendered sentences; `None` / empty
    means the level was readable. `app_kustomization_annotations` pairs each rendered
    Kustomization's annotation map with the sentence explaining why it could not be read
    (`annotations: 7`), so the namespace subject can name one or the other per entry.
    """

    path: str = REGISTRY
    spec_readable: bool = True
    steps: list | None = None
    steps_problem: str | None = None
    namespace_step: dict | None = None
    app_step: dict | None = None
    app_kustomization_annotations: tuple[tuple[dict | None, str | None], ...] = ()
    http_route_patches: tuple[dict, ...] = ()
    patch_chain_problems: tuple[str, ...] = field(default_factory=tuple)
    patch_chain_readable: bool = True

    @property
    def step_names(self) -> list[object]:
        """Every step's `name`, in file order, for the "no 'app' step" sentence."""
        return [s.get("name") for s in (self.steps or ()) if isinstance(s, dict)]


def read(doc: object, *, path: str = REGISTRY) -> Template:
    """Project the registry's `spec`, steps, prune annotations and HTTPRoute patches once.

    Absent levels read as empty (`yamlshape`'s rule); a PRESENT level in another shape is
    named, and the assertion that needed it is declined rather than guessed at.
    """
    raw_spec = doc.get("spec") if isinstance(doc, Mapping) else None
    spec_readable = raw_spec is None or isinstance(raw_spec, dict)
    spec = (raw_spec or {}) if spec_readable else None

    steps: list | None = None
    steps_problem: str | None = None
    if spec_readable:
        steps, steps_err = yamlshape.listing(spec, "steps", prefix="spec")
        if steps_err is not None:
            steps_problem = steps_err.format(
                path,
                "the steps that render the app namespaces — and the prune markers they carry — cannot "
                "be read, so neither they nor the markers are weighed here",
            )

    ns_step = next(
        (s for s in (steps or ()) if isinstance(s, dict) and s.get("name") == "namespace"),
        None,
    )
    app_step = next(
        (s for s in (steps or ()) if isinstance(s, dict) and s.get("name") == "app"),
        None,
    )
    raw_resources = app_step.get("resources") if isinstance(app_step, dict) else None
    app_resources = raw_resources if isinstance(raw_resources, list) else None
    kustomizations = tuple(
        res
        for res in (app_resources or ())
        if isinstance(res, dict) and res.get("kind") == "Kustomization"
    )

    ann_entries: list[tuple[dict | None, str | None]] = []
    http_route_patches: list[dict] = []
    patch_problems: list[str] = []
    patch_chain_readable = app_step is not None and isinstance(app_resources, list)

    for res in kustomizations:
        ann, ann_err = yamlshape.mapping(res, "metadata", "annotations", prefix="resources[]")
        ann_entries.append(
            (
                ann,
                None
                if ann_err is None
                else ann_err.format(
                    f"{path} app step",
                    "the annotations that decide whether removing a row prunes this app "
                    "cannot be read, so neither marker is weighed here",
                ),
            )
        )

        kspec, err = yamlshape.mapping(res, "spec", prefix="the app step's resources[]")
        if kspec is None:
            patch_chain_readable = False
            if err is not None:
                patch_problems.append(
                    err.format(
                        path,
                        "the `patches` list lives under it, so whether one of them owns the edge identity "
                        "is not weighed here",
                    )
                )
            continue
        patches, err = yamlshape.listing(kspec, "patches", prefix="the app step's ")
        if patches is None:
            patch_chain_readable = False
            if err is not None:
                patch_problems.append(
                    err.format(
                        path,
                        "the patches this template applies cannot be read, so whether one of them owns the "
                        "edge identity is not weighed here",
                    )
                )
            continue
        for pi, pt in enumerate(patches):
            pt_map, err = yamlshape.mapping(pt, prefix=f"the app step's patches[{pi}]")
            if pt_map is None:
                patch_chain_readable = False
                if err is not None:
                    patch_problems.append(
                        err.format(
                            path,
                            "a patch entry that is not one applies nothing, so the HTTPRoute "
                            "patch this check asserts may be missing",
                        )
                    )
                continue
            target, err = yamlshape.mapping(pt_map, "target", prefix="the app step's patches[]")
            if target is None:
                patch_chain_readable = False
                if err is not None:
                    patch_problems.append(
                        err.format(
                            path,
                            "a patch target that is not one names no kind, so whether this is "
                            "the HTTPRoute patch that owns the edge identity is not weighed here",
                        )
                    )
                continue
            if target.get("kind") == "HTTPRoute":
                http_route_patches.append(pt_map)

    return Template(
        path=path,
        spec_readable=spec_readable,
        steps=steps,
        steps_problem=steps_problem,
        namespace_step=ns_step,
        app_step=app_step,
        app_kustomization_annotations=tuple(ann_entries),
        http_route_patches=tuple(http_route_patches),
        patch_chain_problems=tuple(patch_problems),
        patch_chain_readable=patch_chain_readable,
    )


def namespace_problems(tmpl: Template) -> tuple[str, ...]:
    """The registry's namespace ownership: two steps, both markers, both annotation keys.

    A step list in ANOTHER shape is named (`steps_problem`) and the sentences it would have
    produced are declined; an ABSENT step list keeps its old sentence ("spec.steps is
    missing"), because absent is a fact about the file rather than a shape nobody can read.
    """
    out: list[str] = []
    if tmpl.steps_problem is not None:
        out.append(tmpl.steps_problem)
    elif tmpl.spec_readable and tmpl.steps is not None and not tmpl.steps:
        out.append(
            f"{tmpl.path}: spec.steps is missing — app namespaces are "
            f"rendered from it, and a flat `resources` list cannot order the namespace "
            f"before the app's own Kustomization builds into it"
        )
    elif tmpl.spec_readable and tmpl.steps is not None:
        for required in REQUIRED_STEPS:
            if required not in tmpl.step_names:
                out.append(
                    f"{tmpl.path}: no {required!r} step (found "
                    f"{tmpl.step_names}) — the steps exist so the namespace is created before "
                    f"the app's own Kustomization builds into it"
                )
        ns_step = tmpl.namespace_step
        if ns_step is not None:
            tpl = ns_step.get("resourcesTemplate")
            if not isinstance(tpl, str):
                out.append(
                    f"{tmpl.path}: the 'namespace' step must use "
                    f"resourcesTemplate — the template owns the mandatory prune labels so a "
                    f"row cannot omit them"
                )
            else:
                for key in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY):
                    if f"{key}: {PRUNE_DISABLED_VALUE}" not in tpl:
                        out.append(
                            f"{tmpl.path}: the namespace template lacks "
                            f"the literal `{key}: {PRUNE_DISABLED_VALUE}` line — both markers "
                            f"are required, and they must be unconditional so no row can "
                            f"render an unprotected namespace"
                        )
        # The rendered Kustomization must carry BOTH prune annotations, or row removal
        # misbehaves in opposite directions: without the operator key the operator's GC
        # DELETES it (empirically verified 2026-10-10 — the kustomize key does not stay the
        # operator's GC) and the KS deletion finalizer prunes the app's objects, the exact
        # destruction the manual-runbook documents exist to prevent; without the kustomize
        # key, root-sync-era prune is rearmed.
        if tmpl.app_step is not None:
            # An empty or non-list `resources` yields no Kustomizations (`found_ks = False`),
            # triggering the explicit sentence below rather than falling silently green.
            found_ks = False
            for ann, problem in tmpl.app_kustomization_annotations:
                found_ks = True
                if problem is not None:
                    out.append(problem)
                    continue
                if ann is None:
                    continue  # an absent annotations map carries no marker to read
                for key in (PRUNE_DISABLED_KEY, OPERATOR_PRUNE_KEY):
                    if ann.get(key) != PRUNE_DISABLED_VALUE:
                        out.append(
                            f"{tmpl.path}: the 'app' step's Kustomization "
                            f"lacks annotation {key}: {PRUNE_DISABLED_VALUE} — without BOTH, "
                            f"removing a row either GCs the Kustomization and prunes the app "
                            f"(operator key missing) or rearms kustomize-controller prune "
                            f"(kustomize key missing)"
                        )
            if not found_ks:
                out.append(
                    f"{tmpl.path}: the 'app' step renders no Kustomization "
                    f"— every row's Kustomization is rendered here, and an empty or reshaped "
                    f"resources list would silently stop asserting the prune annotations"
                )
    return tuple(out)


def edge_problems(tmpl: Template) -> tuple[str, ...]:
    """The `app` step's HTTPRoute patch: it exists, it parses, and it states the edge identity.

    The template patch is the ONLY source of the edge identity, and it is applied
    cluster-side — unlike the component it replaced, it does NOT flow through the offline
    kustomize render, so a typo here reaches the cluster with nothing else having checked it.
    """
    out: list[str] = list(tmpl.patch_chain_problems)
    if not tmpl.http_route_patches and tmpl.patch_chain_readable:
        out.append(
            f"{tmpl.path}: the app step's Kustomization has no "
            f"HTTPRoute patch — the edge identity is applied from there now (no app "
            f"carries an edge-parentref component), so without it every route reaches "
            f"the cluster with NO parentRefs and never attaches"
        )
    for pt in tmpl.http_route_patches:
        out.extend(_edge_patch_body_problems(tmpl.path, pt))
    return tuple(out)


def _edge_patch_body_problems(path: str, pt: Mapping) -> list[str]:
    """Validate one `app` step `HTTPRoute` patch YAML body and its expected `spec.parentRefs`."""
    out: list[str] = []
    body = pt.get("patch")
    if not isinstance(body, str):
        return [f"{path}: the HTTPRoute patch body is not a string"]
    try:
        doc = yamlio.load(body)
    except Exception as err:
        return [f"{path}: the HTTPRoute patch body does not parse: {err}"]
    # A patch BODY is a document decoded from a string, so an empty/null body (`None`) or a
    # scalar/list is a body shape error, and `spec: 7` inside it is caught below.
    if doc is None:
        return [
            yamlshape.ShapeError("the HTTPRoute patch body", "NoneType", "a mapping").format(
                path,
                "the parentRefs it states are the single source of the edge identity, so "
                "they are not weighed here",
            )
        ]
    body_doc, err = yamlshape.mapping(doc, prefix="the HTTPRoute patch body")
    if err is not None:
        return [
            err.format(
                path,
                "the parentRefs it states are the single source of the edge identity, so "
                "they are not weighed here",
            )
        ]
    assert body_doc is not None
    pr_spec, err = yamlshape.mapping(body_doc, "spec", prefix="the HTTPRoute patch body's ")
    if err is not None:
        return [
            err.format(
                path,
                "the parentRefs it states are the single source of the edge identity, so they are "
                "not weighed here",
            )
        ]
    assert pr_spec is not None
    parent_refs = pr_spec.get("parentRefs")
    if parent_refs != EDGE_PARENT_REFS:
        out.append(
            f"{path}: the HTTPRoute patch parentRefs is {parent_refs!r}, "
            f"expected {EDGE_PARENT_REFS!r} — this is the single source of the edge identity for "
            f"every app route (CONTEXT.md 'Edge ParentRef'); the values are asserted, "
            f"not inferred"
        )
    return out


# ------------------------------------------------------------------ namespaces


def has_prune_marker(ns_doc: object) -> bool:
    """True when a Namespace document carries a prune-disabling LABEL.

    Labels only: annotation-only namespaces are invisible to `kubectl get ns -l <key>=disabled`.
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
    """One sentence per app dir that carries a `namespace.yaml` of its own."""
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
    """One sentence per declaring file: no usable name, or a namespace with no prune label."""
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
