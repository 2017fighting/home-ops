# Audit test fixtures

Captured from the **live** cluster, not invented — the audits' logic is a judgement about
real object shapes, and a hand-written fixture would test the author's model of the API
instead of the API. The audit member suites (`scripts/tests/test_<member>.py`, sharing
`auditharness.py`) read these through a stubbed `kubectl` (`scripts/tests/kubectl-stub.py`) so the
tests stay offline and can ride `validate.sh`.

## What the stub serves, and what it refuses

The stub answers the two shapes the family asks for — `-o json`, the format
`sources.kubectl_json` reads, and `get --raw <apiserver proxy path>` for the one member whose read
is the metrics store rather than a resource — and it fails loudly on anything else, including a
resource or a query it has no fixture for. `raw.json` maps the request's decoded `query` parameter
to the document the store would answer, and the harness derives it from the same world its
in-process recorder is given, so the two levels cannot disagree about what they are looking at. Until #334 it also rendered a jsonpath name list, a `--no-headers` table
and the `cluster-info` preflight, because ns-audit was bash and read the cluster three other
ways; the member is Python now, so those went with the script rather than lingering as calls
nobody makes. Its own docstring is the reference; the property worth knowing here is that it
never answers with an empty list it was not given, because an audit cannot tell "the cluster has
nothing" from "the double invented nothing".

## How they were captured

```bash
kubectl get pvc -A -o json
kubectl get pv -o json
kubectl get statefulset -A -o json
kubectl get volumeattachment -o json
kubectl get ns -o json
kubectl get nodes -o json
kubectl -n spegel get daemonset -o json
kubectl get pods -A -o json
```

The last two were added with `spegel-verify.py` (#239), which is also the one member that reads
files **on the nodes** — through `talosctl`, not the cluster API — so its node-side fixtures are
not here: `SPEGEL_NODE_FILES` in the test file holds them inline, because they are a few lines of
TOML whose only real content is the `{{NODE}}` placeholder the `talosctl` stub substitutes.

Each object is verbatim except `metadata.managedFields`, which is dropped — it is several
KB per object, changes on every write, and no audit reads it. The three files below that say
**trimmed** are the exception, and each names the fields it kept.

## What is in them, and why exactly these

The library is a *subset* chosen so every way a real object can be accounted for is
represented at least once; more objects would only add bytes, since the checks are
per-object. It is also internally consistent on purpose: every `volumeattachment`'s
`persistentVolumeName` and every `pvc`'s `volumeName` exists in `pv.json`, so the
"clean cluster" case in the tests is clean by construction rather than by luck.

- `pvc.json` (8) — three Flux inventory label families, because three exist and a rule
  that knew only one would report the other two:
  `outline/outline-legacy-inline` (`helm.toolkit.fluxcd.io/name` — **synthesized**, see
  the note below), `hath/hath-cache` (`kustomize.toolkit.fluxcd.io/name`), `autosubs/media`
  (`resourceset.fluxcd.controlplane.io/name`); two controller-owned
  (`database/pg-cluster-1` by CNPG's `Cluster`, `monitoring/vmsingle-…` by `VMSingle`);
  **two StatefulSet claims with neither a label nor an owner** —
  `database/valkey-data-…-0` and `monitoring/vmalertmanager-…-0` — which are the false
  positives the whole design has to avoid; and `openlist/openlist-old-data`, the one
  claim nothing accounts for (issue #85).

  **The `helm.toolkit.fluxcd.io/name` sample is the one SYNTHETIC object here**, and it
  is named as such rather than passed off as a capture. That family has no live producer
  any more: ADR-0055 moved every app-template claim into a file of its own, and
  `homarr`'s claim — the last chart-named one, and this file's exemplar since ADR-0036 —
  went with the app (ADR-0064). The rule survives in `pvc-audit.py` because re-inlining
  a `persistence:` block would resurrect the generator silently, so the fixture stays and
  only the names change: `outline-legacy-inline`, uid and PV `pvc-00000000-…-aa`, so no
  real app is described by a claim it does not have.
- `pv.json` (9) — the volumes behind the claims above, plus a static NFS PV and an
  iSCSI PV so both volume shapes appear. The synthetic claim's PV
  (`pvc-00000000-…-aa`) is synthetic for the same reason.
- `statefulset.json` (2) — **trimmed** to `metadata.{name,namespace}` and
  `spec.volumeClaimTemplates[].metadata.name`, the only fields `pvc-audit.py` reads.
  The untrimmed operator bodies are ~9 KB each of irrelevant spec. This is the one place
  fidelity was traded away, and only because the audit's read surface is two fields.
- `volumeattachment.json` (4) — real attachments, all healthy. The two **stuck** ones
  this audit was written for were cleared on 2026-10-13 and are recorded in issue #84
  (`pvc-75f6cf32-…` on `home-cp-0` from `2026-07-14T13:49:54Z`, `pvc-39dd55da-…` on
  `home-cp-2` from `2026-07-15T13:52:49Z`, both holding
  `external-attacher/csi-truenas-io`), so the tests *derive* that shape from a captured
  attachment instead — `terminating()` in the test file says so.
- `ns.json` (43) — **trimmed** to `metadata.name`, the only field `pv-audit.py` reads from
  a namespace (it uses the live set to flag a `claimRef` whose namespace no longer exists).
  Kept because a missing fixture is an error in the stub, and that audit asks for
  namespaces: without this file its contract tests would fail for the wrong reason.
  One coupling to know about: the namespace audit's *clean* case pairs this capture with the
  repo's declarations as they are **now**, so removing an app from the repo can fail that test
  while the audit is behaving correctly — the leftover namespace really is undeclared. The
  failure means "re-capture, and expect the audit to report it", not "the audit broke".
  ADR-0023 is that case: `hapi-hub` was dropped from this file in the same commit that removed
  its App Registry row, so the capture follows the retirement rather than the pre-retirement
  cluster (the namespace itself was deleted by hand, the registry's prune being disarmed).
  ADR-0031 repeats it for `javdb-rss`, and `iyuu`'s decommission (2026-11-28) is a third — that
  one also re-captured the file in full, which is why it carries every live namespace again
  rather than the 39-of-48 slice the previous capture had drifted to. `homarr` is the fourth
  (ADR-0064), dropped here in the same commit as its App Registry row; this capture was never
  re-taken in full, so the number is the slice rather than the live count. Three names have left
  the slice since and only the last of them updated this line — `lldap` and `dynacat` (both
  2026-12-14) went without it, `oh-my-mdc` (ADR-0083) is the fifth counted drop — which is why it
  now reads 43 rather than the 46 the sentence above wrote down.
- `nodes.json` (3) and `daemonset.json` (1) — the cluster as `spegel-verify.py` sees it, so its
  clean case is a real node set and a real Spegel DaemonSet status. **Trimmed**, like
  `statefulset.json` and for the same reason: the captures are 92 KB and 12 KB of taints,
  conditions, capacity and pod templates, and the audit reads `metadata.name`,
  `status.addresses[]` (nodes) and `status.{desiredNumberScheduled,numberReady}` (the DaemonSet) —
  nothing else.

  The finding that member exists for is not in these files at all: it is the *absence* of
  `/etc/cri/conf.d/hosts/_default/hosts.toml` on the nodes, which `scripts/tests/talosctl-stub.py`
  expresses by simply not having the fixture — the shape the real `talosctl read` produces for a
  file Talos has pruned (ADR-0027 addendum 3).
- `pods.json` (4) — **trimmed** to `metadata.{name,namespace}`, `status.phase` and
  `spec.{initContainers,containers}[].{name,image}`, the whole of image-audit.py's read
  surface (#267); the untrimmed capture is several KB of probes, env and volumes per pod.
  A **subset chosen for the shapes, not the count**: a Running pod with the injected
  k8tz init container *and* a retired app image (`metrics-server`, the #267 headline),
  a Running multi-container hit with no init container at all (`truenas-csi-node`, the
  DaemonSet leg), a post-wash Running pod whose k8tz init is already upstream
  (`authelia`, the clean shape the wash converges to), and one **Succeeded** pod still
  carrying retired refs (`vaultwarden`'s pre-wash replica) — the phase guard, kept
  deliberately so the clean case proves a terminated pod is not a finding rather than
  assuming it. No live pod carried `ephemeralContainers` at capture time, so that leg
  is derived in the tests (`with_ephemeral`), like the namespace audit's invented kinds.

  The one coupling to know about: this capture predates the #267 live wash, so it is
  the family's only fixture whose **finding case is the capture verbatim** — the clean
  case rewrites the retired refs to the upstreams the mirror stood in for
  (`upstreamed()` in the test file, the same edit the wash applies per controller).
  After the wash completes and `mise run image-audit` reads green, a re-capture of the
  same four pods would invert that (capture = clean), and either way a re-capture must
  keep one terminated pod with retired refs or the phase-guard test loses its subject
  (it asserts the precondition, so it will say so rather than silently pass).

## Constructed inputs, as opposed to captures

Not everything a test feeds the stub is a capture, and the difference is deliberate. These are
built inside the tests rather than committed here:

- **the undeclared namespace** (`zz-audit-test-declared-nowhere`) — a real cluster must not have
  one, since the whole point of the audit is to report it. Named so that a fixture which ever
  gains it is a mistake rather than a coincidence.
- **the built-in kinds a namespace's contents are counted from** (`all`, `cm`, `secret`, `sa`,
  `role`, `rolebinding`) — empty lists, which is what "a namespace holding nothing but the
  auto-created defaults" means. Committing them as captures would assert that the cluster has
  no Pods or ConfigMaps anywhere, which is not a fact worth freezing.
- **`api-resources`** — constructed per case by `api_resources()` in the test file, because a
  capture would be a 62 KB discovery document and the audit reads two fields of it (`name`,
  `namespaced`). It is an `APIResourceList`, the document the real call returns for `-o json`:
  the audit reads it through the family's read verb, so a name list would be a shape no caller can
  parse (#334). The tests supply a kind the cluster really has
  (`httproutes.gateway.networking.k8s.io`) and its fixture, to drive the audit's second pass over
  custom kinds.

Everything in the table above is a capture, trimmed only as described.

## One place where a missing fixture does not fail loudly

The stub refuses a resource it has no fixture for, and a test asserts that. But the namespace
audit *deliberately* tolerates a failure in one call — the "what is inside this namespace" count,
which must not abort the whole report on an RBAC denial or a Terminating namespace (its own
docstring records the bash original that died exactly that way). So for that call, and only that
one, a failing read is reported as a finding whose contents could not be read, rather than
ending the run. Worth knowing before adding a fixture here: the absence shows up as that wording,
not as an error.

## Refreshing

Re-run the commands above and re-apply the selection (the object names are listed in the member
suite that uses each fixture, and in the bullets here). Check the consistency property
above before committing: a fixture where a claim's volume is missing from `pv.json` turns
the "clean" case into a finding and the test failure will look like a real bug.

## The recorded outputs (`audit/`)

`audit/<program>/<clean|finding>.json` is one member's whole output — `exit`, `stdout` and
`stderr` — for the two cases the shared contract runs. Eight programmes are recorded, one directory
each, in two batches:

- **six from before #450** (the refactor that moved the report into `outcome`): `ns`, `pv`, `pvc`,
  `va`, `image`, `spegel`. Captured from the CLIs as they stood BEFORE that change, so the family's
  `test_the_recorded_clean_and_finding_output_is_unchanged` is a real before/after there: same
  verdicts, same bytes, one protocol instead of seven.
- **two recorded at #44**: `dataset` and `sizing`. These have no before — they were the members the
  harness could not reach, which is why neither had ever been compared against anything. `sizing`'s
  `clean` document is also the record of a defect: it read `sizing-audit: sizing-audit: OK …` until
  that change, and the golden is what now pins the prefix to one.

`render-namespace-check`'s went with the member in #477 — its subject was a directory of renders,
which the build-root renderer now judges as it produces them.

The **empty-read** case is deliberately not recorded. #450 unified its six phrasings to the two
family templates in `outcome` (`refuse_empty`, `refuse_blank_derivation`), so those lines
are the one place the output is allowed to differ; the shared contract still pins the exit code
and the member-specific subject there.

Re-record with:

```bash
# one member, one directory: which golden moves is what the run says
UPDATE_GOLDEN=1 uv run scripts/tests/test_pv_audit.py
```

That rewrites that member's goldens from the current binary — which is why it belongs to a change
that says why the output moved, and never to a change that just needed the suite green.
