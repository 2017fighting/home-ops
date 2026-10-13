# Audit test fixtures

Captured from the **live** cluster, not invented — the audits' logic is a judgement about
real object shapes, and a hand-written fixture would test the author's model of the API
instead of the API. `scripts/tests/test_audits.py` reads these through a stubbed `kubectl`
(`scripts/tests/kubectl-stub.sh`) so the tests stay offline and can ride `validate.sh`.

## How they were captured

```bash
kubectl get pvc -A -o json
kubectl get pv -o json
kubectl get statefulset -A -o json
kubectl get volumeattachment -o json
kubectl get ns -o json
```

Each object is verbatim except `metadata.managedFields`, which is dropped — it is several
KB per object, changes on every write, and no audit reads it. Nothing else is altered.

## What is in them, and why exactly these

The library is a *subset* chosen so every way a real object can be accounted for is
represented at least once; more objects would only add bytes, since the checks are
per-object. It is also internally consistent on purpose: every `volumeattachment`'s
`persistentVolumeName` and every `pvc`'s `volumeName` exists in `pv.json`, so the
"clean cluster" case in the tests is clean by construction rather than by luck.

- `pvc.json` (8) — three Flux inventory label families, because three exist and a rule
  that knew only one would report the other two:
  `gitea/gitea` (`helm.toolkit.fluxcd.io/name`), `hath/hath-cache`
  (`kustomize.toolkit.fluxcd.io/name`), `autosubs/media`
  (`resourceset.fluxcd.controlplane.io/name`); two controller-owned
  (`database/pg-cluster-1` by CNPG's `Cluster`, `monitoring/vmsingle-…` by `VMSingle`);
  **two StatefulSet claims with neither a label nor an owner** —
  `database/valkey-data-…-0` and `monitoring/vmalertmanager-…-0` — which are the false
  positives the whole design has to avoid; and `openlist/openlist-old-data`, the one
  claim nothing accounts for (issue #85).
- `pv.json` (10) — the volumes behind the claims above, plus a static NFS PV and an
  iSCSI PV so both volume shapes appear.
- `statefulset.json` (2) — **trimmed** to `metadata.{name,namespace}` and
  `spec.volumeClaimTemplates[].metadata.name`, the only fields `pvc-audit.py` reads.
  The untrimmed operator bodies are ~9 KB each of irrelevant spec. This is the one place
  fidelity was traded away, and only because the audit's read surface is two fields.
- `volumeattachment.json` (6) — real attachments, all healthy. The two **stuck** ones
  this audit was written for were cleared on 2026-10-13 and are recorded in issue #84
  (`pvc-75f6cf32-…` on `home-cp-0` from `2026-07-14T13:49:54Z`, `pvc-39dd55da-…` on
  `home-cp-2` from `2026-07-15T13:52:49Z`, both holding
  `external-attacher/csi-truenas-io`), so the tests *derive* that shape from a captured
  attachment instead — `terminating()` in the test file says so.
- `ns.json` (50) — **trimmed** to `metadata.name`, the only field `pv-audit.py` reads from
  a namespace (it uses the live set to flag a `claimRef` whose namespace no longer exists).
  Kept because a missing fixture is an error in the stub, and that audit asks for
  namespaces: without this file its contract tests would fail for the wrong reason.

## Refreshing

Re-run the commands above and re-apply the selection (the object names are listed in
`scripts/tests/test_audits.py` and in the bullets here). Check the consistency property
above before committing: a fixture where a claim's volume is missing from `pv.json` turns
the "clean" case into a finding and the test failure will look like a real bug.
