"""Build-root discovery, plain-root kustomization synthesis, and rendering (#335).

THE SINGLE AUTHORITY for both questions a Flux build root asks in this repo:

  1. WHICH DIRECTORIES AND RESOURCESETS ARE BUILD ROOTS?
     - Kustomization roots: directories under `apps/`, `infrastructure/`, `clusters/` holding a
       `kustomization.yaml` whose `kind` is not `Component`.
     - Plain roots: app directories (`apps/<name>`) and immediate subdirs of `infrastructure/`
       plus `clusters/home` that hold no `kustomization.yaml` and directly contain YAML files.
       For gated listing/rendering (`--list`, `--render-all`), only tracked directories with at
       least one tracked `*.yaml` file are renderable, matching what CI sees (`reporead`).
     - ResourceSets (`--render-all`): tracked immediate `clusters/home/*.yaml` files carrying a
       `ResourceSet` document (`flux-operator build resourceset -f <file>`). Kustomize renders
       only the ResourceSet CR itself, never its `<< ... >>` Go template, so offline rendering
       turns template syntax/sprig errors and missing `spec.inputs` fields into local failures
       instead of first executing in-cluster. Parsed via YAML rather than regex so CRLF or
       quoting cannot cause a silent skip.

  2. HOW IS ONE ROOT RENDERED?
     - Kustomization root (`kustomization.yaml` present): `kustomize build <dir>`.
     - Plain root (no `kustomization.yaml`): synthesize a temporary `Kustomization` listing every
       direct `*.yaml` by absolute path and run `kustomize build --load-restrictor
       LoadRestrictionsNone`. Listing every `*.yaml` explicitly is STRICTER than Flux's
       `--autodetect` on purpose: a non-manifest `*.yaml` fails locally instead of being silently
       dropped in-cluster (`scripts/checks/roots.py`, check 10b).
     - `--render-all` attributes every failed kustomize/plain root and ResourceSet directly on
       stderr and exits 1 (omitting partial output files) rather than spilling sidecar files.

  3. AND IS WHAT IT RENDERED DEPLOYABLE AT ALL? Every namespaced object must name its namespace
     (`sorting.instructions.md`). See NAMESPACE GUARDRAIL below: `kustomize build` renders happily
     without one and kubeconform cannot complain — `metadata.namespace` is optional in every
     schema — so until 2026-12-05 the first object to notice was Flux's server-side apply, in the
     cluster, at deploy time. It reads the RENDERS, not the sources: a plain app directory is a
     Flux-synthesised root with no kustomization to inspect, and the field's presence in the render
     is the exact thing Flux will send.

GATED VS LOCAL INTERACTION:
  - `--list` and `--render-all` read git's index via `reporead.git_ls_files` so `validate.sh`
    renders the exact same tracked tree CI validates — and since #477 that includes each plain
    root's FILE list, which used to be a disk listing: a stray untracked manifest beside an app
    is not what Flux applies, so it is neither rendered nor judged by the pass.
  - Single-directory `<build-root-dir>` (`mise run render <dir>`) reads the directory on disk so a
    contributor can iterate on a new or untracked directory before `git add`.

NOT THE LINT'S (2026-12-05). This module read the index through `scripts/lintrepo.py` until the
reader moved to `scripts/reporead.py`: the render pass wants "which paths does git track", and
`lintrepo` answers a second question (the lint's scope) with a second vocabulary
(`CannotRun`). `classify_snapshot` accepts anything shaped like `SnapshotLike` below, so
`checks/roots.py` can still hand it the lint's snapshot without this module importing the lint.

Usage — run through the repository's one project environment; there is no shell adapter
between this module and its two callers (`scripts/validate.sh` and `mise run render`):

  uv run --quiet --locked scripts/buildroots.py --list [repo-root]
  uv run --quiet --locked scripts/buildroots.py --render-all <out-dir> [--jobs N] [--repo ROOT]
      [--require-resourcesets] [--flux-operator BIN] [--conform-out DIR]
  uv run --quiet --locked scripts/buildroots.py <build-root-dir>
"""

from __future__ import annotations

import argparse
from collections.abc import Collection
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from dataclasses import field as dataclass_field
import os
import pathlib
import re
import subprocess
import sys
import tempfile
from typing import Protocol
from typing import TextIO

import yaml
import yamlio
import rendereddocs
import rendermanifest
import clusterdomain

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import reporead  # noqa: E402


class BuildRootsError(Exception):
    """Raised when build-root discovery or rendering cannot proceed."""

    def __init__(self, message: str, *, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PlainRootListing:
    """One plain root's files as Flux autodetects them, and what the offline pass renders.

    THE ONE SPELLING of the listing rule. Flux applies every direct `*.yaml` and `*.yml` and
    recurses into subdirectories without their own `kustomization.yaml`; the offline renderer
    lists the direct `*.yaml` flat. `files` is what it renders, and `yml` / `subdirs` are what
    Flux would apply that it cannot render — check 10b reports those from THIS record too, so
    the `.yml` and nested-subdirectory consequence is decided here, once.
    """

    path: str
    is_app: bool
    files: tuple[str, ...]
    yml: tuple[str, ...] = ()
    subdirs: tuple[str, ...] = ()


@dataclass(frozen=True)
class RootInventory:
    """Classified build roots and ResourceSets for one repository state."""

    kustomization_roots: tuple[str, ...]
    plain_roots: tuple[PlainRootListing, ...]
    renderable_plain_roots: tuple[str, ...]
    resourcesets: tuple[str, ...] = ()
    # One plain root's direct TRACKED `*.yaml` file names. `--render-all` synthesizes from this
    # rather than from a directory listing, so the root list and each root's FILE list come from
    # the same index: a stray untracked manifest beside an app is neither rendered nor judged,
    # which is the promise this module's header makes and, until 2026-12-05, did not keep.
    plain_files: Mapping[str, tuple[str, ...]] = dataclass_field(default_factory=dict)
    # Directories strictly beneath a kustomization root that carry their own `kustomization.yaml`.
    # The root list alone does not answer "whose tree is this file in": a nested build root is
    # judged by its OWN pass, and a Component's tree is not the enclosing root's either (the root
    # names it in `components:`, a key check 10 does not read). Keyed by kustomization root, one
    # entry per root, empty where nothing sits beneath it.
    nested_roots: Mapping[str, tuple[str, ...]] = dataclass_field(default_factory=dict)

    @property
    def renderable_roots(self) -> tuple[str, ...]:
        """All renderable kustomization/plain build roots in deterministic order."""
        return (*self.kustomization_roots, *self.renderable_plain_roots)

    def owns_file(self, rel_dir: str, rel: str) -> bool:
        """True when `rel` (repo-relative) belongs to `rel_dir`'s own tree.

        False when a nested kustomization sits between them: that directory is a build root of
        its own (or a Component), so its tree is judged there rather than here. The file-boundary
        check (`scripts/checks/roots.py`, check 10) states the rule; this answers it, so the check
        does not walk a path's parents looking for kustomizations of its own.
        """
        return not any(
            rel == nested or rel.startswith(f"{nested}/")
            for nested in self.nested_roots.get(rel_dir, ())
        )


def _is_component_docs(docs: list[object]) -> bool:
    for doc in docs:
        if doc is None:
            continue
        return isinstance(doc, dict) and doc.get("kind") == "Component"
    return False


def _is_resourceset_docs(docs: list[object]) -> bool:
    return any(isinstance(doc, dict) and doc.get("kind") == "ResourceSet" for doc in docs)


def _is_clusters_home_yaml(rel: str) -> bool:
    parts = pathlib.PurePosixPath(rel).parts
    return (
        len(parts) == 3
        and parts[0] == "clusters"
        and parts[1] == "home"
        and parts[2].endswith(".yaml")
        and parts[2] != "kustomization.yaml"
    )


def _read_yaml_docs(root: pathlib.Path, rel: str) -> list[object]:
    path = root / rel
    try:
        return list(yamlio.load_all(path.read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError) as err:
        raise BuildRootsError(f"cannot read/parse {rel}: {err}", code=2) from err


def classify_roots(
    tracked: Collection[str],
    component_kustomizations: Collection[str],
    resourcesets: Collection[str] = (),
) -> RootInventory:
    """Classify kustomization roots, plain roots, and ResourceSets from tracked paths."""
    component_set = set(component_kustomizations)
    rset_set = set(resourcesets)
    kustomization_dirs: list[str] = []
    app_names: set[str] = set()
    infra_dirs: set[str] = set()
    has_clusters_home = False
    direct_files: dict[str, set[str]] = {}
    direct_yaml_files: dict[str, set[str]] = {}
    # Every directory the index has beneath a manifest root, including an ancestor that holds no
    # direct files of its own: a depth-2 nested directory is still a subdirectory of the plain
    # root above it, and Flux applies its manifests while the flat render ignores them.
    all_dirs: set[str] = set()
    matched_resourcesets: list[str] = []

    for rel in sorted(tracked):
        if rel in rset_set and _is_clusters_home_yaml(rel):
            matched_resourcesets.append(rel)
        parts = pathlib.PurePosixPath(rel).parts
        if len(parts) < 2 or parts[0] not in reporead.MANIFEST_ROOTS:
            continue
        parent = "/".join(parts[:-1])
        all_dirs.update("/".join(parts[:depth]) for depth in range(1, len(parts)))
        direct_files.setdefault(parent, set()).add(parts[-1])
        if parts[-1].endswith(".yaml"):
            direct_yaml_files.setdefault(parent, set()).add(parts[-1])

        if parts[0] == "apps" and len(parts) >= 3:
            app_names.add(parts[1])
        elif parts[0] == "infrastructure" and len(parts) >= 3:
            infra_dirs.add(f"infrastructure/{parts[1]}")
        elif parts[0] == "clusters" and parts[1] == "home" and len(parts) >= 3:
            has_clusters_home = True

        if parts[-1] == "kustomization.yaml" and rel not in component_set:
            kustomization_dirs.append(parent)

    plain_entries: list[tuple[str, bool]] = [(f"apps/{name}", True) for name in sorted(app_names)]
    non_app_candidates: list[str] = sorted(infra_dirs)
    if has_clusters_home:
        non_app_candidates.append("clusters/home")
    for rel_dir in non_app_candidates:
        if "kustomization.yaml" in direct_files.get(rel_dir, ()):
            continue
        if any(name.endswith((".yaml", ".yml")) for name in direct_files.get(rel_dir, ())):
            plain_entries.append((rel_dir, False))

    # The one plain-root listing rule: direct *.yaml files are what the offline pass renders,
    # while direct *.yml files and immediate subdirectories without their own kustomization.yaml
    # are what Flux applies that the flat *.yaml listing misses. Check 10b consumes this record,
    # so the consequence (.yml and nested dirs are lint errors) is stated here and nowhere else.
    plain_listings = tuple(
        PlainRootListing(
            path=rel_dir,
            is_app=is_app,
            files=tuple(sorted(direct_yaml_files.get(rel_dir, ()))),
            yml=tuple(
                sorted(name for name in direct_files.get(rel_dir, ()) if name.endswith(".yml"))
            ),
            subdirs=tuple(
                sorted(
                    pathlib.PurePosixPath(other).name
                    for other in all_dirs
                    if pathlib.PurePosixPath(other).parent == pathlib.PurePosixPath(rel_dir)
                    and "kustomization.yaml" not in direct_files.get(other, ())
                )
            ),
        )
        for rel_dir, is_app in plain_entries
    )
    # An app dir that carries a kustomization.yaml is a kustomization root, not also a plain
    # root: rendering it twice would write two manifest records for one root.
    renderable_plain = tuple(
        listing.path
        for listing in plain_listings
        if listing.files and "kustomization.yaml" not in direct_files.get(listing.path, ())
    )
    # EVERY directory carrying a kustomization.yaml, whatever its kind: a Component is not a build
    # root of its own, but its tree is still not the enclosing root's to judge, exactly as a nested
    # root's is not — so both are what a root's own boundary excludes.
    all_kustomization_dirs = set(kustomization_dirs) | {
        "/".join(pathlib.PurePosixPath(rel).parts[:-1]) for rel in component_set
    }
    nested_roots = {
        root_dir: tuple(
            sorted(
                other
                for other in all_kustomization_dirs
                if other != root_dir and other.startswith(f"{root_dir}/")
            )
        )
        for root_dir in sorted(set(kustomization_dirs))
    }
    return RootInventory(
        kustomization_roots=tuple(sorted(set(kustomization_dirs))),
        plain_roots=plain_listings,
        renderable_plain_roots=renderable_plain,
        resourcesets=tuple(matched_resourcesets),
        plain_files={listing.path: listing.files for listing in plain_listings},
        nested_roots=nested_roots,
    )


class SnapshotLike(Protocol):
    """What `classify_snapshot` needs: the tracked paths and the parsed documents beside them.

    Three members, because that is the whole of what the classification reads — a file set and
    two lookups over it. `lintrepo.Snapshot` satisfies it structurally, which is the point: the
    lint's checks are the caller (`checks/roots.py`), and this module states its need instead of
    importing the gate that imports it.
    """

    tracked: frozenset[str]
    docs: Mapping[pathlib.Path, list]

    def rel(self, path: pathlib.Path) -> str: ...


def classify_snapshot(snap: "SnapshotLike") -> RootInventory:
    """Classify build roots and ResourceSets from an already-loaded repository snapshot.

    `SnapshotLike` is a structural type rather than `lintrepo.Snapshot` on purpose (see this
    module's header): the lint's checks are the production caller, and importing the lint to
    annotate a parameter would make the renderer depend on the gate that imports it.
    """
    component_kustomizations = {
        snap.rel(path)
        for path in snap.docs
        if path.name == "kustomization.yaml" and _is_component_docs(snap.docs[path])
    }
    resourcesets = {
        snap.rel(path)
        for path in snap.docs
        if _is_clusters_home_yaml(snap.rel(path)) and _is_resourceset_docs(snap.docs[path])
    }
    return classify_roots(snap.tracked, component_kustomizations, resourcesets=resourcesets)


def discover_tracked(repo_root: pathlib.Path) -> RootInventory:
    """Discover tracked build roots and ResourceSets from git's index at `repo_root`."""
    root = repo_root.resolve()
    if not root.is_dir():
        raise BuildRootsError(f"no such directory: {repo_root}", code=2)
    try:
        tracked = reporead.git_ls_files(root)
    except reporead.RepoReadError as err:
        raise BuildRootsError(str(err), code=2) from err

    manifest_prefixes = tuple(f"{r}/" for r in reporead.MANIFEST_ROOTS)
    component_kustomizations: set[str] = set()
    resourcesets: set[str] = set()
    for rel in sorted(tracked):
        if _is_clusters_home_yaml(rel):
            if _is_resourceset_docs(_read_yaml_docs(root, rel)):
                resourcesets.add(rel)
            continue
        if not rel.startswith(manifest_prefixes):
            continue
        if pathlib.PurePosixPath(rel).name != "kustomization.yaml":
            continue
        if _is_component_docs(_read_yaml_docs(root, rel)):
            component_kustomizations.add(rel)

    return classify_roots(tracked, component_kustomizations, resourcesets=resourcesets)


def _plain_kustomization_yaml(files: list[pathlib.Path]) -> str:
    lines = [
        "apiVersion: kustomize.config.k8s.io/v1beta1",
        "kind: Kustomization",
        "resources:",
    ]
    lines.extend(f"  - {path}" for path in files)
    return "\n".join(lines) + "\n"


def _run_renderer(cmd: list[str], *, missing_msg: str) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as err:
        raise BuildRootsError(missing_msg, code=2) from err
    return proc.returncode, proc.stdout, proc.stderr


def render_dir(
    directory: pathlib.Path | str,
    *,
    plain_files: Collection[pathlib.Path] | None = None,
) -> tuple[int, str, str]:
    """Render one kustomization root or plain root, returning `(returncode, stdout, stderr)`.

    `plain_files` is the file list for a PLAIN root, and it is what separates the two callers: the
    gated pass hands in the tracked `*.yaml` files it discovered (`--render-all`), while the
    single-directory mode leaves it `None` and the disk is listed, so a contributor can iterate on
    a directory before `git add`. A kustomization root ignores it — there the kustomization decides.
    """
    raw = str(directory)
    path = pathlib.Path(raw)
    if not path.is_dir():
        raise BuildRootsError(f"no such directory: {raw}", code=1)

    if (path / "kustomization.yaml").is_file():
        return _run_renderer(
            ["kustomize", "build", str(path)],
            missing_msg="kustomize not found in PATH",
        )

    abs_dir = path.resolve()
    files = (
        sorted(plain_files)
        if plain_files is not None
        else sorted(entry for entry in abs_dir.iterdir() if entry.is_file() and entry.suffix == ".yaml")
    )
    if not files:
        label = raw.rstrip("/") or "/"
        raise BuildRootsError(
            f"{label} has no kustomization.yaml and no *.yaml — not a build root",
            code=1,
        )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = pathlib.Path(tmp)
        (tmp_path / "kustomization.yaml").write_text(
            _plain_kustomization_yaml(files),
            encoding="utf-8",
        )
        return _run_renderer(
            ["kustomize", "build", "--load-restrictor", "LoadRestrictionsNone", tmp],
            missing_msg="kustomize not found in PATH",
        )


def render_resourceset(
    path: pathlib.Path | str,
    *,
    flux_operator: str | None = None,
) -> tuple[int, str, str]:
    """Render one ResourceSet manifest offline via `flux-operator build resourceset`."""
    flux_bin = flux_operator or os.environ.get("FLUX_OPERATOR") or "flux-operator"
    return _run_renderer(
        [flux_bin, "build", "resourceset", "-f", str(path)],
        missing_msg=f"{flux_bin} not found (set FLUX_OPERATOR=<path>); mise install provides it",
    )


# ---------------------------------------------------------------------------
# NAMESPACE GUARDRAIL
# ---------------------------------------------------------------------------
# It lives in the render pass because that is where the evidence is (#477). It used to be its own
# audit-family member (`scripts/render-namespace-check.py`, stage-separate, reading the scratch
# directory this pass had just written): two `uv` processes and a second parse of every rendered
# YAML file to answer a question the renderer could answer as it rendered. The judgement is
# unchanged — same table, same sentences, same "a kind nobody listed is a finding" posture — and
# so is the incident behind it: `configMapGenerator` without a `namespace:` key, 2026-11-17,
# "ConfigMap/pve-freeze-watchdog-622g6c624d namespace not specified: the server could not find the
# requested resource", with every offline check in the repo green.
#
# Kinds that are cluster-scoped and therefore legitimately carry no namespace. Grouped by why they
# are here, so the next addition has an obvious shelf to sit on. Anything absent from this set is
# REQUIRED to set metadata.namespace, and the failure mode of that rule is the safe one: a kind
# missing from the table fails the pass, and the fix is to add it — with the argument that it is
# cluster-scoped — in review.
CLUSTER_SCOPED = {
    # core / rbac / admission
    "Namespace",
    "Node",
    "PersistentVolume",
    "ComponentStatus",
    "CustomResourceDefinition",
    "APIService",
    "PriorityClass",
    "RuntimeClass",
    "StorageClass",
    "VolumeAttachment",
    "CSIDriver",
    "CSINode",
    "ClusterRole",
    "ClusterRoleBinding",
    "ValidatingWebhookConfiguration",
    "MutatingWebhookConfiguration",
    "ValidatingAdmissionPolicy",
    "ValidatingAdmissionPolicyBinding",
    "IngressClass",
    "FlowSchema",
    "PriorityLevelConfiguration",
    "TokenReview",
    "SelfSubjectAccessReview",
    "SelfSubjectRulesReview",
    "SubjectAccessReview",
    # snapshot.storage
    "VolumeSnapshotClass",
    "VolumeSnapshotContent",
    # gateway API
    "GatewayClass",
    # Cilium
    "CiliumClusterwideNetworkPolicy",
    "CiliumEgressGatewayPolicy",
    "CiliumLoadBalancerIPPool",
    "CiliumL2AnnouncementPolicy",
    "CiliumBGPClusterConfig",
    "CiliumBGPAdvertisement",
    "CiliumBGPPeerConfig",
    "CiliumNode",
    "CiliumEndpointSlice",
    "CiliumIdentity",
    "CiliumCIDRGroup",
    # cert-manager / external-secrets / sops
    "ClusterIssuer",
    "ClusterExternalSecret",
    "ClusterSecretStore",
    "ClusterPushSecret",
    # Flux operator
    "ResourceSetInputProvider",
    # Kyverno (retired, but a leftover manifest should still be checked, not crash)
    "ClusterPolicy",
    "ClusterCleanupPolicy",
}

# A List wrapping other objects (kustomize does not emit these, but a hand-written one would
# otherwise pass as "a resource with no namespace" and mask its items).
LIST_KINDS = {"List", "SecretList", "ConfigMapList"}

# kustomize's generated-name suffix (`-622g6c624d`). Only used to sharpen the message.
GENERATED_NAME = re.compile(r"-[a-z0-9]{9,10}$")


@dataclass(frozen=True)
class Namespaces:
    """What the guardrail found in one render: the objects it read, and the ones missing a field.

    `warnings` and `findings` are already `"<render file>: "`-prefixed lines, because the render
    file is not derivable from the object and it is the only thing that leads a reader back to the
    source. A warning is also a finding (an object with no `kind` cannot be classified at all).
    """

    checked: int
    warnings: tuple[str, ...] = ()
    findings: tuple[str, ...] = ()


def namespaceless(doc: dict, render: str) -> list[str]:
    """The finding lines for one object that lives in a namespace but does not name it."""
    kind = doc.get("kind", "<no kind>")
    if kind in CLUSTER_SCOPED:
        return []
    meta = doc.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    name = meta.get("name", "<no name>")
    if meta.get("namespace"):
        return []
    # kustomize appends a 9-10 char hash to generated names (`pve-freeze-watchdog-622g6c624d`),
    # which is the one hint a reader needs: the field had to come from the generator entry.
    hint = ""
    if GENERATED_NAME.search(str(name)):
        hint = " (generated name — look for a configMapGenerator/secretGenerator without `namespace:`)"
    return [f"{render}: {kind}/{name} has no metadata.namespace{hint}"]


def _parse_render(text: str, render: str) -> list[object]:
    """Parse a rendered YAML stream once, raising `BuildRootsError` attributed to `render`."""
    try:
        return list(yamlio.load_all(text))
    except yaml.YAMLError as err:
        raise BuildRootsError(f"cannot read/parse {render}: {err}", code=1) from err


def check_namespaces_docs(docs: list[object], render: str) -> Namespaces:
    """Judge already-parsed documents from one render."""
    checked = 0
    warnings: list[str] = []
    findings: list[str] = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        kind = doc.get("kind")
        if kind in LIST_KINDS:
            for item in doc.get("items") or []:
                checked += 1
                if isinstance(item, dict):
                    findings += namespaceless(item, render)
            continue
        if not kind:
            warnings.append(f"{render}: object with no kind — cannot classify it")
            findings.append(f"{render}: object with no kind")
            continue
        checked += 1
        findings += namespaceless(doc, render)
    return Namespaces(checked=checked, warnings=tuple(warnings), findings=tuple(findings))


def check_namespaces(text: str, render: str) -> Namespaces:
    """Judge one render's text. A render nobody can parse is the RENDER's failure, not a verdict.

    Called on the renderer's own stdout rather than on the file it was written to: the bytes are
    the same, and this way a broken render is attributed to the root that produced it instead of
    to whatever read the directory later.
    """
    return check_namespaces_docs(_parse_render(text, render), render)


@dataclass(frozen=True)
class Rendered:
    """One root's render: its manifest record, and what the pass learned from it.

    `failure` and `namespaces` are mutually exclusive by construction — a root that failed never
    reached the guardrail — which is why the failure carries the header its block is printed under.
    The render's identity lives in the manifest (`file`, `kind`, `root`/`name`); the filename is
    only its index in the pass.
    """

    file: str
    kind: str
    root: str | None = None
    name: str | None = None
    failure: str | None = None
    header: str = ""
    namespaces: Namespaces = Namespaces(0)
    # The render text a schema pass may read (`--conform-out`): every document an offline judge
    # can see, and how many were withheld from it. Empty text means the whole render was
    # ciphertext, and no file is written for it — a schema pass over nothing judges nothing.
    conform: str = ""
    withheld: int = 0

    def record(self) -> rendermanifest.Record:
        """The manifest record this render contributes, in render order."""
        return rendermanifest.Record(
            file=self.file,
            kind=self.kind,
            root=self.root,
            name=self.name,
            conform=self.file if self.conform else None,
            failure=self.header if self.failure is not None else None,
        )


def _rendered_ok(
    label: str,
    stdout: str,
    *,
    file: str,
    kind: str,
    root: str | None = None,
    name: str | None = None,
    want_conform: bool,
) -> Rendered:
    """Parse one successful render once for both the namespace guardrail and `--conform-out`.

    When nothing in the stream was withheld (`judged.dropped == 0`), reuse `stdout` verbatim
    instead of re-serializing every clean manifest through pure-Python `yaml.safe_dump`.
    `label` is what the findings name: the root path or the ResourceSet file, never the render
    index that is the only thing the filename carries.
    """
    docs = _parse_render(stdout, label)
    namespaces = check_namespaces_docs(docs, label)
    if not want_conform:
        return Rendered(file=file, kind=kind, root=root, name=name, namespaces=namespaces)
    conform = rendereddocs.conform_text(docs, stdout)
    return Rendered(
        file=file,
        kind=kind,
        root=root,
        name=name,
        namespaces=namespaces,
        conform=conform.text,
        withheld=conform.withheld,
    )


def _write_failure(err: TextIO, header: str, stderr: str) -> None:
    print(header, file=err)
    for line in stderr.splitlines():
        print(f"    {line}", file=err)


def render_all(
    repo_root: pathlib.Path,
    out_dir: pathlib.Path,
    *,
    jobs: int,
    require_resourcesets: bool = False,
    flux_operator: str | None = None,
    conform_dir: pathlib.Path | None = None,
    err_stream: TextIO | None = None,
) -> int:
    """Discover tracked build roots and ResourceSets, render them to `out_dir`, and check namespaces.

    Successful renders land as `NNN.yaml` and each root's identity is one `manifest.json` record:
    the source `root` path or ResourceSet `name`, its `kind`, the `conform` file the schema pass
    may read, and the `failure` header when a render failed and left no file. Any failing root
    omits partial output, prints its attributed error to `err_stream` (default stderr), and makes
    this function return `1` — and so does any namespace finding, because a render that Flux's
    apply will reject is not a pass. One scratch directory, one parse per file, one process: the
    guardrail's findings name the root they came from.

    `conform_dir` writes the same renders a SECOND time with the documents no offline judge can
    see withheld (`rendereddocs`): the kubeconform pass reads that directory. Without it the
    schema pass spends real time asking two catalogs for a schema for `kind: ENC[...]` and getting
    404s it can never cache (measured 2026-12-06: 5.3s of a 9.0s pass). `out_dir` keeps every
    document because `server-dry-run` counts and names the ciphertext it skipped — a skip a
    reader cannot see is a skip that reads as a verdict.
    """
    err = sys.stderr if err_stream is None else err_stream
    root = repo_root.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if conform_dir is not None:
        conform_dir.mkdir(parents=True, exist_ok=True)
    inv = discover_tracked(root)
    roots = inv.renderable_roots
    rsets = inv.resourcesets
    workers = max(1, jobs)
    # The Cluster Domain submap is read ONCE per pass, before the pool starts: decryption is a
    # subprocess and the renders are threads, so reading it inside `_run_root` would race 35
    # sops calls for one value. `note` carries the no-key explanation, printed below beside the
    # counts — never swallowed, because a fallback value that reads as a normal render is the
    # one thing this pass must not do (ADR-0082, `server-dry-run`'s skip contract).
    domain_note: list[str] = []
    domain = clusterdomain.values(root, note=domain_note)
    print(f":: rendering {len(roots)} build roots on {workers} workers", flush=True)
    for line in domain_note:
        print(f":: {line}", file=err)

    def _run_root(item: tuple[int, str]) -> Rendered:
        idx, rel = item
        file = f"{idx:03d}.yaml"
        out_path = out_dir / file
        # The FILES come from the index for a plain root, not from the disk: a stray untracked
        # manifest beside an app is not what Flux applies, so it is not what this pass renders or
        # judges (`.gitignore`d scratch included).
        tracked_here = inv.plain_files.get(rel)
        rc, stdout, stderr = render_dir(
            root / rel,
            plain_files=None if tracked_here is None else [root / rel / name for name in tracked_here],
        )
        if rc != 0:
            out_path.unlink(missing_ok=True)
            return Rendered(
                file=file,
                kind=rendermanifest.ROOT,
                root=rel,
                failure=stderr,
                header=f":: {rel} — kustomize build FAILED",
            )
        # Substituted BEFORE the namespace guardrail and the conform copy read it: both judge
        # the bytes Flux would apply, and an un-substituted `hostname: x.${cluster_domain}` is
        # not merely unjudgeable, it is refused by the API server (`$`/`{` are not host name
        # characters). See `scripts/clusterdomain.py` for why the token never reaches a file.
        stdout = clusterdomain.substitute(stdout, domain)
        out_path.write_text(stdout, encoding="utf-8")
        return _rendered_ok(
            rel,
            stdout,
            file=file,
            kind=rendermanifest.ROOT,
            root=rel,
            want_conform=conform_dir is not None,
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        rendered = list(pool.map(_run_root, enumerate(roots)))

    # Sequential ResourceSet pass: a small handful of files (~40ms total) continuing monotonic
    # numbering right after the kustomize renders so kubeconform sorts everything deterministically.
    if rsets or require_resourcesets:
        print(f":: ResourceSet render: {len(rsets)} file(s)", flush=True)
    failures: list[tuple[str, str]] = []
    if require_resourcesets and not rsets:
        # A pass that promises to render ResourceSets and matched none is a pass that checked
        # nothing — the same rule as a stage whose selector stopped matching.
        failures.append((":: no ResourceSets matched in clusters/home", ""))

    idx = len(roots)
    for rset in rsets:
        file = f"{idx:03d}.yaml"
        name = pathlib.PurePosixPath(rset).stem
        idx += 1
        out_path = out_dir / file
        rc, stdout, stderr = render_resourceset(root / rset, flux_operator=flux_operator)
        if rc != 0:
            out_path.unlink(missing_ok=True)
            rendered.append(
                Rendered(
                    file=file,
                    kind=rendermanifest.RESOURCESET,
                    name=name,
                    failure=stderr,
                    header=f":: {rset} — ResourceSet render FAILED",
                )
            )
            continue
        stdout = clusterdomain.substitute(stdout, domain)
        out_path.write_text(stdout, encoding="utf-8")
        rendered.append(
            _rendered_ok(
                rset,
                stdout,
                file=file,
                kind=rendermanifest.RESOURCESET,
                name=name,
                want_conform=conform_dir is not None,
            )
        )

    failures = [(r.header, r.failure or "") for r in rendered if r.failure is not None] + failures
    warnings = [line for r in rendered for line in r.namespaces.warnings]
    findings = [line for r in rendered for line in r.namespaces.findings]
    checked = sum(r.namespaces.checked for r in rendered)

    # The schema pass's input (`--conform-out`): the same renders with the documents no offline
    # judge can see withheld. Written only when there is something left to judge — a file of
    # nothing but withheld documents would make kubeconform count a file it did not read.
    if conform_dir is not None:
        wrote = 0
        withheld = 0
        for r in rendered:
            withheld += r.withheld
            if r.failure is not None or not r.conform:
                continue
            (conform_dir / r.file).write_text(r.conform, encoding="utf-8")
            wrote += 1
        print(
            f":: conform: {wrote} render(s) for the schema pass, {withheld} ciphertext document(s) "
            "withheld (no schema exists for a kind that is ciphertext)",
            flush=True,
        )

    # The ONE statement of every render's identity (ADR-0097): beside the renders, in the same
    # order they were produced. Written even on failures so a failed root still has a record.
    rendermanifest.write(out_dir, (r.record() for r in rendered))

    for header, stderr in failures:
        _write_failure(err, header, stderr)
    for line in warnings:
        print(f":: {line}", file=err)
    for line in findings:
        print(f":: {line}", file=err)
    if findings:
        print(
            f":: {len(findings)} object(s) live in a namespace but do not name one; kustomize and "
            "kubeconform both accept this and Flux's apply is where it breaks",
            file=err,
        )
    elif checked:
        print(
            f":: namespaces: {checked} rendered object(s) in {len(rendered) - len(failures)} render(s), "
            "every namespaced one names its namespace",
            flush=True,
        )
    return 1 if failures or findings else 0


def _default_jobs() -> int:
    cpu_default = min(reporead.MAX_JOBS, max(1, os.cpu_count() or 4))
    return reporead.parse_jobs(os.environ.get("JOBS"), default=cpu_default, max_jobs=reporead.MAX_JOBS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="buildroots.py",
        description="Discover and render Flux build roots (kustomization, plain, or ResourceSet).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--list",
        action="store_true",
        help="List tracked renderable build roots (stdout, one per line)",
    )
    mode.add_argument(
        "--render-all",
        metavar="OUT_DIR",
        help="Render every tracked build root (and tracked ResourceSets) into OUT_DIR",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=_default_jobs(),
        help="Worker count for --render-all",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository root for --render-all (default: current directory)",
    )
    parser.add_argument(
        "--require-resourcesets",
        action="store_true",
        help="Fail --render-all if zero ResourceSet files exist under clusters/home",
    )
    parser.add_argument(
        "--conform-out",
        metavar="DIR",
        default=None,
        help="Also write --render-all renders with the documents no offline judge can see withheld",
    )
    parser.add_argument(
        "--flux-operator",
        default=None,
        help="flux-operator binary for ResourceSet rendering (default: FLUX_OPERATOR env or flux-operator)",
    )
    parser.add_argument(
        "target",
        nargs="?",
        help="Repo root (with --list) or single build-root directory to render",
    )
    args = parser.parse_args(argv)

    try:
        if args.list:
            repo = pathlib.Path(args.target or args.repo)
            for rel in discover_tracked(repo).renderable_roots:
                print(rel)
            return 0
        if args.render_all is not None:
            return render_all(
                pathlib.Path(args.repo),
                pathlib.Path(args.render_all),
                jobs=args.jobs,
                require_resourcesets=args.require_resourcesets,
                flux_operator=args.flux_operator,
                conform_dir=None if args.conform_out is None else pathlib.Path(args.conform_out),
            )
        if not args.target:
            print(
                "buildroots: usage: uv run scripts/buildroots.py "
                "[--list [root] | --render-all <out> | <build-root-dir>]",
                file=sys.stderr,
            )
            return 2
        rc, stdout, stderr = render_dir(args.target)
        if rc != 0:
            if stderr:
                sys.stderr.write(stderr)
            return rc
        # Same substitution as the gated pass, from the cwd's repository: `mise run render
        # <dir>` is the render a contributor READS, and a reader looking at `${cluster_domain}`
        # would have to hold the whole value in their head to check a route.
        note: list[str] = []
        sys.stdout.write(clusterdomain.substitute(stdout, clusterdomain.values(pathlib.Path.cwd(), note=note)))
        for line in note:
            print(f":: {line}", file=sys.stderr)
        return 0
    except BuildRootsError as err:
        print(f"buildroots: {err}", file=sys.stderr)
        return err.code


if __name__ == "__main__":
    raise SystemExit(main())
