"""Server-side dry-run of every rendered root against the LIVE API (#488 retro, 2026-12-05).

WHY THIS EXISTS. validate.sh is green on a manifest the cluster will refuse. It renders and
schema-validates, and a schema is a SHAPE: it cannot see a CEL rule evaluated against the
object that already exists. On 2026-12-05 PR #519 renamed 14 `Database.spec.cluster` fields;
that path carries `self == oldSelf` ("cluster reference is immutable after creation"); every
offline stage passed; Flux's dry-run refused the whole `infra-database-cluster` Kustomization
and `main` sat Ready=False until #520. The PR body said "all objects pass a server-side
dry-run" — and the command that would have caught it WAS run, on ONE new file, never on the
rendered directory. The check existed. It was not wired to the directory.

So this runs it on every render validate.sh already produced (the index-named files listed in
`manifest.json` — no second render), through `kubectl apply --dry-run=server`, which is the only local judge
of admission: CRD `x-kubernetes-validations`, webhooks, immutable fields, required-on-update.
Verified against the exact #519 shape on 2026-12-05: a throwaway Database with a changed
`spec.cluster` comes back `Invalid value: cluster reference is immutable after creation`.

WHAT IT DOES NOT DO, stated so a green never overstates:
  - it applies nothing (server-side dry-run runs admission and storage validation, then
    discards — the API server's own contract, and the reason this is safe on a live cluster);
  - SOPS documents are ciphertext off-cluster and are SKIPPED, counted, and named in the OK
    line, because a `resource mapping not found for kind ENC[` is a fact about the reader, not
    the manifest — Flux decrypts them in-cluster first. TWO shapes count as ciphertext, and
    the second one was a hole until 2026-12-05: a FULLY encrypted document (every key is
    `ENC[…]`, so even `kind` is), and a PARTIALLY encrypted one produced by the repo's
    `encrypted_regex` convention (`apps/headlamp/headlamp-oidc-secret.sops.yaml` encrypts
    `data`/`stringData` only). The latter has a readable `kind` and a `sops:` metadata block
    no API knows, so the server refuses it with `strict decoding error: unknown field "sops"`
    — per the first rule that refusal was reported, but its stderr line also carries kubectl's
    `last-applied-configuration` warning, the warning filter below dropped it, and the OK line
    went on to claim the object had been accepted. It had not: the count was 375 where 374
    were judged;
  - it needs a kubeconfig and a reachable cluster. CI has neither, and the lefthook pre-push
    hook has both. Absent either, it SKIPs (exit 0, stderr, with the reason) — the contract
    the audit family's `Skipped` answer set, for the same reason: a skip must never read as a pass.

THE ONE EXEMPTION (#576), and why it is not a hole. A brand-new app cannot pass a live-API
judgement: the App Registry renders its Namespace at MERGE time, so until that merge is applied
every object in the new root is refused with `namespaces "<app>" not found` — measured on the
PiSwitch deploy, 2026-12-08, three refusals from one root. The workarounds are both worse: a
hand-run `kubectl create namespace` writes to the cluster to judge the cluster (and is invisible
to git, so the repo's own removal runbook and ADR-0016's `ns-audit` then disagree with reality),
and `LEFTHOOK=0` disarms the whole stage, exactly the check #488 added after the
`Database.spec.cluster` incident.

So one narrow refusal is not a finding: `namespaces "<ns>" not found`, when `<ns>` is the
namespace `clusters/home/app-registry.yaml` declares for the VERY ROOT this render was made from
(`spec.inputs[].path` ← the row, `spec.inputs[].name` → the Namespace it renders). The pairing is
the whole guard: it is the same commit that declares the namespace and adds the root, so nothing
is created and nothing is assumed — and a typo stays red, because `apps/foo`'s manifests naming
`fob` still find no row pairing `fob` with `apps/foo`. Each render's identity comes from the
pass's `manifest.json` record (ADR-0097), so this is decided per record in the attribution pass
that already knows which render a refusal came from. An exempted object was NOT accepted, so the
OK line counts it apart from the accepted ones and names it on stderr, exactly as it does
ciphertext.

THE EXEMPTION'S SECOND PAIRING — the Hardlink Substrate (2026-12-20). A NEW MEDIA APP has one
object that does not live in its own root: the `media` PVC the substrate ResourceSet renders for
it, in the render whose manifest record is `kind: resourceset` and `name: hardlink-substrate`.
Measured on the `mdcng` deploy: the app root's four objects were excused and that one refusal
failed the stage, so adding a media app could not push where a non-media app could. The
substrate record has no root to pair with, so it is paired by MEMBERSHIP instead: a refusal from
that render is excused for `<ns>` exactly when `clusters/home/hardlink-substrate.yaml` has a row
NAMED `<ns>` AND the App Registry has a row of the same name — the registry row renders the
Namespace, the substrate row renders the PVC into it, and the same commit adds both. The
intersection is the guard: membership is not registration (CONTEXT.md › Hardlink Substrate), and
a substrate name the registry does not know has no Namespace coming, so its refusal stays a
finding. No other ResourceSet render is paired — the registry's own render holds every
Namespace, and pairing it would excuse a typo in any of them.

CRDs the cluster does not have installed are reported by the API as `no matches for kind`;
those are a FINDING, not a skip — a root that declares a kind nothing installs would fail
Flux's dry-run too, and that is exactly the class this stage exists to surface before push.

PARALLELISM. The API — not the client — is the ceiling, and the pool's job is to reach it. Measured
2026-12-06 against the live cluster over these 374 objects: one invocation 26.9s, two 17.1s, four
13.3s, eight 13.4s — the API saturates near 2x the serial time, and past four workers there is
nothing left to win. What the pass could win was the invocation count and the balance, both of which
the old shape (one kubectl per render) had backwards: 57 invocations took 24.0s and 64 (a split into
16-document chunks) took 23.4s, because each process costs ~0.75s before its first object — TLS,
auth, reading the discovery cache — and the pool still ran at the speed of the render that carried 56
of the 374 documents. So the pass spends ONE invocation per worker, each carrying whole renders, and
pays for attribution only when something is refused: a refused bundle has its renders re-judged one
at a time, which is the only shape that can still name the file a refusal came from.
Each worker gets its OWN `KUBECACHEDIR` under a temporary root: kubectl's discovery cache is written
by every process, and concurrent writers to one directory are a race this stage has no business
relying on. The cost is one discovery round-trip per worker, in parallel.

Usage: uv run scripts/server-dry-run.py <rendered-dir> [--kubectl PATH] [--jobs N]
Exit:   0 ok or skipped — 1 the API rejected at least one object — 2 cannot run
       (including a missing or unparseable `<rendered-dir>/manifest.json`)
"""

from __future__ import annotations

import argparse
import collections
from collections.abc import Collection
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from outcome import Outcome, emit, run_cli  # noqa: E402
from manifests import yaml as require_yaml  # noqa: E402
import rendereddocs  # noqa: E402
import rendermanifest  # noqa: E402
import reporead  # noqa: E402

PROGRAM = "server-dry-run"
# The checkout this script lives in: the exemption below is decided from the App Registry, which
# no argument names (the rendered directory is a temp dir), so the reader is anchored to the code.
REPOSITORY = pathlib.Path(__file__).resolve().parent.parent
# The Hardlink Substrate's ResourceSet — the ONE render without a root that the exemption pairs
# (see "THE EXEMPTION'S SECOND PAIRING" in the module docstring). Its membership rows are the
# apps whose `media` PVC it renders, one namespace each. It is identified by its manifest
# record (`kind == "resourceset"`, `name == "hardlink-substrate"`), never by its filename.
SUBSTRATE = "clusters/home/hardlink-substrate.yaml"
SUBSTRATE_NAME = "hardlink-substrate"
# The key `registry_declarations` files the substrate's membership under: NOT a root path (no row
# points at it), and bracketed so it can never collide with one. `declared_for` recognises it.
SUBSTRATE_KEY = "<substrate>"
# THE ONE REFUSAL THIS STAGE EXCUSES — see "THE ONE EXEMPTION" in the module docstring. Anchored
# at the end of the line on purpose: kubectl reports the first error per object, so a line that
# ENDS here was refused for the missing namespace and nothing else. A line that carries another
# verdict after this sentence keeps it (that refusal has a reason of its own).
NAMESPACE_NOT_FOUND = re.compile(r'namespaces? "(?P<ns>[^"]+)" not found\s*$')
# kubectl warns, on every apply, that a resource created by something other than `kubectl
# apply` lacks this annotation. It is noise about kubectl's bookkeeping, never a verdict.
WARNING = "last-applied-configuration"
# Measured, not guessed: 4 and 8 workers were identical, 16 slower (2026-12-05), and the API
# saturates near 2x (2026-12-06) — more than this buys nothing. The ceiling is also a courtesy
# to the API server every pre-push talks to.
MAX_WORKERS = reporead.MAX_JOBS

_cache = threading.local()


def _cache_dir(root: pathlib.Path) -> str:
    """One `KUBECACHEDIR` per worker thread, reused across the renders that thread judges."""
    path = getattr(_cache, "dir", None)
    if path is None:
        path = tempfile.mkdtemp(dir=str(root), prefix="kube-cache-")
        _cache.dir = path
    return path


def _docs(path: pathlib.Path, yamlio) -> tuple[list[tuple[int, object]], list[str]]:
    """Every YAML document in a rendered file, with its 1-based index — and the parse errors."""
    import yaml

    try:
        with path.open(encoding="utf-8") as handle:
            return list(enumerate(yamlio.load_all(handle), start=1)), []
    except yaml.YAMLError as err:  # a render nobody can parse is validate.sh's finding, not ours
        return [], [f"{path.name}: unparseable render ({err.__class__.__name__})"]


@dataclass(frozen=True)
class Bundle:
    """One kubectl invocation: the renders it carries, and their judged documents.

    A bundle is a TRANSPORT unit, not a finding unit. Nothing about it reaches the report: a
    refusal anywhere inside one is attributed by re-running that bundle's renders one at a time
    (`_attribute`), which costs a second pass only on a red.
    """

    index: int
    renders: tuple[tuple[pathlib.Path, tuple[dict, ...]], ...]

    @property
    def docs(self) -> tuple[dict, ...]:
        return tuple(doc for _, docs in self.renders for doc in docs)

    @property
    def label(self) -> str:
        return f"bundle {self.index} ({len(self.renders)} render(s), {len(self.docs)} object(s))"


def _bundles(judged: dict[pathlib.Path, list[dict]], workers: int) -> list[Bundle]:
    """Spread every render over `workers` bundles, balanced by document count.

    Longest render first, emptiest bundle next: the greedy balance. Splitting by document count
    is not splitting by COST — a Kustomization dry-run costs ~330ms against a ConfigMap's ~1ms —
    but the counts are what a bundle's wall clock follows in practice, because the slow kinds are
    the ones every render carries (each app rendering a Kustomization, a HelmRelease, a
    namespace) and splitting a bundle only moves a document from one worker's stream to another's.
    """
    buckets: list[list[tuple[pathlib.Path, tuple[dict, ...]]]] = [[] for _ in range(workers)]
    load = [0] * workers
    for path, docs in sorted(judged.items(), key=lambda item: -len(item[1])):
        lightest = load.index(min(load))
        buckets[lightest].append((path, tuple(docs)))
        load[lightest] += len(docs)
    return [Bundle(index=i, renders=tuple(bucket)) for i, bucket in enumerate(buckets) if bucket]


def _run_kubectl_apply(
    argv: list[str],
    stream: str,
    env: dict[str, str],
    cwd: pathlib.Path,
) -> tuple[int, str, bool]:
    """Run one `kubectl apply` process; returns `(returncode, stderr, timed_out)`."""
    try:
        proc = subprocess.run(argv, input=stream, capture_output=True, text=True, cwd=cwd, timeout=120, env=env)
    except subprocess.TimeoutExpired:
        return 1, "", True
    return proc.returncode, proc.stderr, False


def _apply(
    docs: tuple[dict, ...] | list[dict],
    *,
    kubectl: str,
    cwd: pathlib.Path,
    cache_root: pathlib.Path,
    runner=_run_kubectl_apply,
) -> tuple[int, list[str], list[str], str]:
    """One `kubectl apply --dry-run=server` over `docs`.

    Returns `(exit code, refusal lines, every stderr line, reason)`: `refusal lines` drops
    kubectl's own missing-annotation warning, `every stderr line` keeps it (so a refusal whose
    only stderr WAS a warning cannot vanish), and `reason` is a sentence when the invocation
    answered nothing at all.

    The stream is fed with explicit `---` separators — `kubectl apply -f -` reads a stream, and
    two adjacent mappings with no separator are one malformed document that kubectl reports as a
    single confusing error (learned the hard way in this very session).
    """
    stream = rendereddocs.dump_stream(docs)
    env = dict(os.environ)
    env["KUBECACHEDIR"] = _cache_dir(cache_root)
    rc, stderr, timed_out = runner([kubectl, "apply", "--dry-run=server", "-f", "-", "-o", "name"], stream, env, cwd)
    if timed_out:
        return 1, [], [], "kubectl apply --dry-run=server did not answer within 120s"
    lines = [line.strip() for line in stderr.strip().splitlines() if line.strip()]
    return rc, [line for line in lines if WARNING not in line], lines, ""


def registry_declarations(repo: pathlib.Path) -> tuple[dict[str, frozenset[str]], str | None]:
    """`root path -> the namespaces the App Registry declares for it`, plus why it was not read.

    ONE file, `reporead.APP_REGISTRY`, because that is the registry this stage is excusing: the
    infra pivot's rows declare no Namespace, so reading them would only widen the exemption past
    what anything needs. An unreadable registry is NOT an error here — it means "no exemption",
    the red direction, and the sentence comes back so the report can say the exemption was off.
    Silence would leave a new app failing with no hint that a helper had not looked.

    Plus the substrate's second pairing, filed under `SUBSTRATE_KEY`: the membership names that
    are ALSO registry rows, which is the set the substrate render's refusals are excused for. Read
    AFTER the registry and intersected with it, so the guard (membership ∩ registration) is one
    expression and a substrate that cannot be read widens nothing — it only drops the pairing.
    """
    import yaml
    import yamlio

    path = repo / reporead.APP_REGISTRY
    try:
        with path.open(encoding="utf-8") as handle:
            documents = list(yamlio.load_all(handle))
    except OSError as err:
        return {}, f"{reporead.APP_REGISTRY}: unreadable ({err.strerror or err.__class__.__name__})"
    except yaml.YAMLError as err:
        return {}, f"{reporead.APP_REGISTRY}: unparseable ({err.__class__.__name__})"
    rows: dict[str, set[str]] = {}
    registered: set[str] = set()
    for doc in documents:
        if isinstance(doc, dict) and doc.get("kind") == "ResourceSet":
            for row in reporead.resourceset_inputs(doc):
                registered.add(row["name"])
                app_path = row.get("path")
                if isinstance(app_path, str) and app_path.strip("./"):
                    rows.setdefault(app_path.strip("./"), set()).add(row["name"])
    declared = {app_path: frozenset(names) for app_path, names in rows.items()}
    # The substrate pairing: excused only where a membership row and a registry row share a name.
    try:
        with (repo / SUBSTRATE).open(encoding="utf-8") as handle:
            documents = list(yamlio.load_all(handle))
    except OSError:
        documents = []  # no substrate here: no pairing, and nothing to widen
    except yaml.YAMLError:
        documents = []
    members = {
        row["name"]
        for doc in documents
        if isinstance(doc, dict) and doc.get("kind") == "ResourceSet"
        for row in reporead.resourceset_inputs(doc)
    }
    declared[SUBSTRATE_KEY] = frozenset(members & registered)
    return declared, None


def declared_for(
    record: rendermanifest.Record, declarations: dict[str, Collection[str]]
) -> frozenset[str]:
    """The namespaces the registry declares for THIS render's record — the exemption's whole scope.

    Two pairings and no more: a root record by its `root` path, and the substrate record
    (`kind: resourceset`, `name: hardlink-substrate`) by membership ∩ registration under
    `SUBSTRATE_KEY`. Every other ResourceSet record has no root and no pairing, so it returns
    nothing — the registry's own record above all.
    """
    if record.is_resourceset:
        if record.name == SUBSTRATE_NAME:
            return frozenset(declarations.get(SUBSTRATE_KEY, ()))
        return frozenset()
    if record.root is None:
        return frozenset()
    return frozenset(declarations.get(record.root, ()))


def _exempted(line: str, declared: Collection[str]) -> str | None:
    """The namespace a refusal line is excused by, or None when it stays a finding (#576)."""
    match = NAMESPACE_NOT_FOUND.search(line)
    if match is None or match.group("ns") not in declared:
        return None
    return match.group("ns")


def _attributed(
    name: str,
    rc: int,
    refusals: list[str],
    lines: list[str],
    reason: str,
    declared: Collection[str] = (),
) -> tuple[list[str], list[str]]:
    """Turn one invocation's answer into the finding lines for the render it was fed.

    An exit of 0 is a pass whatever stderr carried — kubectl prints deprecation notices on a
    stream it accepted (`cilium.io/v2alpha1 CiliumLoadBalancerIPPool is deprecated`, met
    2026-12-06), and a warning is not a verdict. Past that, three shapes in the order they can
    happen: the API said why (verbatim, prefixed with the render), it timed out (the reason), or it
    failed with nothing but kubectl's own warnings — which is a refusal the reader must still see.
    `apps/headlamp`'s partially-encrypted Secret did exactly that on 2026-12-05 (`strict decoding
    error: unknown field "sops"`), and this stage reported the object as ACCEPTED; a finding with
    the raw stderr is the only honest answer to "kubectl failed and I have nothing to quote" — it
    cannot be a skip, and it cannot be silence.

    Returns `(findings, excused namespaces)`: the two halves of one render's answer, split by the
    ONE exemption the module docstring argues. A namespace that comes back excused is neither a
    finding nor a pass — it is reported to the caller so the OK line can count and name it.
    """
    if rc == 0:
        return [], []
    if reason:
        return [f"{name}: {reason}"], []
    if refusals:
        findings: list[str] = []
        excused: list[str] = []
        for line in refusals:
            namespace = _exempted(line, declared)
            if namespace is None:
                findings.append(f"{name}: {line}")
            else:
                excused.append(namespace)
        return findings, excused
    raw = " ".join(lines)[:400] or "(no stderr)"
    return (
        [f"{name}: kubectl exited {rc} and every stderr line was a missing-annotation warning — raw stderr: {raw}"],
        [],
    )


def _attribute(
    bundle: Bundle,
    *,
    records: Mapping[str, rendermanifest.Record],
    kubectl: str,
    cwd: pathlib.Path,
    cache_root: pathlib.Path,
    declarations: dict[str, Collection[str]] | None = None,
    runner=_run_kubectl_apply,
) -> tuple[list[str], list[tuple[rendermanifest.Record, str]]]:
    """Re-run a refused bundle one render at a time, so each refusal names its record.

    The happy path never gets here, which is the whole reason the pass can afford to send several
    renders per invocation: attribution costs a second pass, and only on a red — where a developer
    is reading the output anyway. If the re-run refuses nothing, the bundle's own answer is
    reported instead (a flake is still a finding, never a pass).

    Returns the same two halves `_attributed` does, gathered over the bundle's renders: the findings
    name their render's record, and each excused namespace is paired with the record that asked for
    it (#576).
    """
    findings: list[str] = []
    excused: list[tuple[rendermanifest.Record, str]] = []
    declared = declarations if declarations is not None else {}

    def _one(item: tuple[pathlib.Path, tuple[dict, ...]]) -> tuple[list[str], list[str]]:
        path, docs = item
        record = records[path.name]
        rc, refusals, lines, reason = _apply(docs, kubectl=kubectl, cwd=cwd, cache_root=cache_root, runner=runner)
        return _attributed(record.label, rc, refusals, lines, reason, declared_for(record, declared))

    # In parallel, because this is a second pass over work the bundle already did once: serial, a
    # red at `--jobs 1` cost 73s against the 27s a green takes (measured 2026-12-06), and the
    # developer reading the failure is the one paying it.
    with ThreadPoolExecutor(max_workers=max(1, min(len(bundle.renders), MAX_WORKERS))) as pool:
        for (path, _docs), (lines, namespaces) in zip(bundle.renders, pool.map(_one, bundle.renders)):
            findings.extend(lines)
            excused.extend((records[path.name], namespace) for namespace in namespaces)
    return findings, excused


def dry_run(
    renders: list[pathlib.Path],
    *,
    kubectl: str,
    cwd: pathlib.Path,
    jobs: int = 4,
    declarations: dict[str, Collection[str]] | None = None,
    runner=_run_kubectl_apply,
) -> Outcome:
    require_yaml(PROGRAM)  # the stage's declared dependency, in its own words
    import yamlio

    # The one exemption (#576), read once: root path -> the namespaces the App Registry declares
    # for it. `None` means "read the registry this checkout has"; a caller passing `{}` turns the
    # exemption off, which is what the contract suite does except where it is testing it.
    if declarations is None:
        declarations, registry_problem = registry_declarations(REPOSITORY)
    else:
        registry_problem = None

    # The render's identity is the pass's manifest record, never its filename (ADR-0097). A
    # missing or unparseable manifest is "cannot run", not a pass with the exemption off.
    try:
        manifest = rendermanifest.read(cwd)
    except rendermanifest.ManifestError as err:
        return Outcome.could_not_look(str(err))
    records = {record.file: record for record in manifest}

    if not renders:
        # Exit 2, not 1: nothing was judged, and "nothing to judge" is a fact about the
        # DIRECTORY this was handed, not about the cluster. The family's rule for an empty
        # read (pv-audit): a green over nothing is the silent failure, and a red that names
        # the cluster would be a lie about who could not look.
        return Outcome.could_not_look(
            f"no renders found under {cwd} — pass the directory validate.sh wrote, not an empty one"
        )
    names = {path.name for path in renders}
    unrecorded = sorted(names - set(records))
    failed_present = sorted(name for name in names if name in records and records[name].failure is not None)
    missing = sorted(record.file for record in manifest if record.failure is None and record.file not in names)
    if unrecorded or failed_present or missing:
        parts = []
        if unrecorded:
            parts.append(f"unrecorded render(s): {', '.join(unrecorded)}")
        if failed_present:
            parts.append(f"file(s) present for failed record(s): {', '.join(failed_present)}")
        if missing:
            parts.append(f"missing render file(s): {', '.join(missing)}")
        return Outcome.could_not_look(f"manifest and renders disagree under {cwd} — {'; '.join(parts)}")

    # Partition first, so one ciphertext document never turns into a kubectl error, and so
    # the OK line can say how much was actually judged. The rule itself lives in `rendereddocs`,
    # shared with the kubeconform pass this same directory feeds.
    judged: dict[pathlib.Path, list[dict]] = {}
    skipped: dict[pathlib.Path, int] = {}
    unparsed: list[str] = []
    for path in renders:
        docs, errors = _docs(path, yamlio)
        unparsed.extend(errors)
        split = rendereddocs.judgeable(doc for _, doc in docs)
        if split.kept:
            judged[path] = list(split.kept)
        if split.ciphertext:
            skipped[path] = split.ciphertext

    if unparsed:
        return Outcome.found(
            findings=unparsed,
            summary=f"{len(unparsed)} render(s) could not be parsed — fix the render, not this stage",
        )
    if not judged:
        return Outcome.skip(
            "every document in the renders is SOPS ciphertext; nothing is judgeable off-cluster",
            notes=sorted(f"{records[p.name].label}: {n} ciphertext doc(s)" for p, n in skipped.items()),
        )

    # Bundles, not renders: one invocation per worker, each carrying whole renders. See
    # PARALLELISM in the module docstring for the measurement that made this the shape.
    workers = max(1, min(jobs, MAX_WORKERS, len(judged)))
    bundles = _bundles(judged, workers)
    refused: list[str] = []
    excused: list[tuple[rendermanifest.Record, str]] = []
    total = 0
    with tempfile.TemporaryDirectory(prefix="dry-run-kubecache-") as cache_root:
        cache = pathlib.Path(cache_root)
        with ThreadPoolExecutor(max_workers=len(bundles)) as pool:
            futures = [
                pool.submit(_apply, bundle.docs, kubectl=kubectl, cwd=cwd, cache_root=cache, runner=runner)
                for bundle in bundles
            ]
            # The pools' answers are collected in bundle order and the findings are sorted again
            # below, so the report a developer reads never depends on which call answered first.
            answers = [future.result() for future in futures]
        for bundle, (rc, refusals, _lines, reason) in zip(bundles, answers):
            total += len(bundle.docs)
            if rc == 0 and not reason:
                continue
            # One invocation carried several renders, so the refusal it produced names no file.
            # The renders are re-judged one at a time — and if that finds nothing, the bundle's
            # own answer is reported rather than a green: a flake is still a finding. The ONE
            # answer that is neither: an exempted namespace (#576) — the refusal is fully
            # explained by the registry row this same commit adds, so the bundle's raw line must
            # not be reported over it.
            findings, namespaces = _attribute(
                bundle,
                records=records,
                kubectl=kubectl,
                cwd=cwd,
                cache_root=cache,
                declarations=declarations,
                runner=runner,
            )
            refused.extend(findings)
            excused.extend(namespaces)
            if not findings and not namespaces:
                refused.append(f"{bundle.label}: {' '.join(refusals or ['refused, with no stderr'])[:400]}")
    refused.sort()

    if refused:
        return Outcome.found(
            findings=refused,
            notes=[f"{registry_problem} — no new-app namespace exemption applied"] if registry_problem else [],
            summary=(
                f"{len(refused)} object(s) refused by the live API — Flux's dry-run would "
                f"refuse the same Kustomization and block every object in it"
            ),
            epilogue="admission is the only judge of CEL rules, webhooks and immutable fields; "
            "the offline gate cannot see them",
        )
    counts = collections.Counter(excused)
    notes = sorted(
        f"{records[p.name].label}: {n} ciphertext doc(s) skipped (SOPS; Flux decrypts in-cluster)"
        for p, n in skipped.items()
    )
    if registry_problem is not None:
        notes.append(f"{registry_problem} — no new-app namespace exemption applied")
    # Named per render AND namespace, so the reader can see what the OK line is counting: these
    # objects were refused for a namespace that exists in this commit and not yet in the cluster.
    notes.extend(
        f"{record.label}: {count} object(s) judged against namespace {namespace!r} — "
        + (
            f"{SUBSTRATE} names it as a member AND {reporead.APP_REGISTRY} declares its Namespace, "
            "both in the same commit (the registry's Namespace step creates it; the substrate's PVC "
            "waits for it)"
            if record.is_resourceset and record.name == SUBSTRATE_NAME
            else f"{reporead.APP_REGISTRY} declares it for this root in the same commit "
            "(its Namespace step creates it)"
        )
        + "; the object itself was not accepted, only unblocked from this one refusal"
        for (record, namespace), count in sorted(
            counts.items(), key=lambda item: (item[0][0].file, item[0][1])
        )
    )
    return Outcome.clean(
        f"OK ({total - sum(counts.values())} object(s) across {len(judged)} render(s) accepted by the live API"
        + (f"; {sum(counts.values())} judged against a namespace this commit declares" if counts else "")
        + (f"; {sum(skipped.values())} ciphertext skipped" if skipped else "")
        + ")",
        notes=notes,
    )


def main(
    argv: list[str] | None = None,
    *,
    which=shutil.which,
    run_probe=None,
    runner=_run_kubectl_apply,
    declarations: dict[str, Collection[str]] | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog=PROGRAM, description=__doc__.split("\n\n")[0])
    parser.add_argument("rendered_dir", type=pathlib.Path, help="the renders directory buildroots.py wrote (with manifest.json)")
    parser.add_argument("--kubectl", default=os.environ.get("KUBECTL", "kubectl"))
    # `$JOBS` is validate.sh's one parallelism knob; `mise run validate:server-dry-run` passes
    # no job count at all, so the default has to come from the environment as well.
    parser.add_argument(
        "--jobs",
        type=int,
        default=reporead.parse_jobs(os.environ.get("JOBS"), default=4, max_jobs=MAX_WORKERS),
        help=f"concurrent kubectl invocations (max {MAX_WORKERS})",
    )
    args = parser.parse_args(argv)
    jobs = reporead.parse_jobs(args.jobs, default=4, max_jobs=MAX_WORKERS)

    def run() -> int:
        if which(args.kubectl) is None:
            return emit(PROGRAM, Outcome.skip(f"no {args.kubectl} on PATH — CI has none; pre-push has"))
        # A present-but-unreachable cluster is a SKIP too, not a failure: this stage is a
        # privilege of a machine with kubeconfig, never a precondition for pushing. The
        # `version` call is the cheapest liveness probe that also exercises credentials.
        probe = (
            subprocess.run([args.kubectl, "version", "-o", "json"], capture_output=True, text=True, timeout=20)
            if run_probe is None
            else run_probe(args.kubectl)
        )
        if probe.returncode != 0:
            reason = probe.stderr.strip().splitlines()
            return emit(
                PROGRAM,
                Outcome.skip(
                    "no reachable cluster / no kubeconfig — CI has none; pre-push does",
                    notes=reason[:2],
                ),
            )
        renders = sorted(args.rendered_dir.glob("*.yaml"))
        return emit(
            PROGRAM,
            dry_run(
                renders,
                kubectl=args.kubectl,
                cwd=args.rendered_dir,
                jobs=jobs,
                declarations=declarations,
                runner=runner,
            ),
        )

    return run_cli(PROGRAM, run)


if __name__ == "__main__":
    sys.exit(main())
