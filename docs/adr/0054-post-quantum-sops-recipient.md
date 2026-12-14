# The SOPS age recipient is post-quantum, and the key is rotated by re-wrapping every file

Status: Accepted (2026-12-04). **Amended 2026-12-14: the rewrite runs without step 1** — D5's
rotation was dropped by decision, and the legacy identity turned out to live in a session transcript
rather than in the key file (see the amendment at the end, which supersedes the last two bullets of
Consequences). Amends nothing; records why the repo's single age recipient moved
from an X25519 key to a hybrid ML-KEM one, how the move was made, and the two facts that make
the next one cheap. Touches `CLAUDE.md` (`## Secrets`), `README.md` (`## Configuration`),
`docs/hypervisor.md` (the backup encrypt command) and `docs/agents/commands.md`.

## The problem

Every `*.sops.yaml` in this repo — 43 files at the time of the decision — was encrypted to one
age recipient, `age1q038…`, an X25519 key generated 2026-07-09. [age's own guidance][pq-warning],
revised after the [2026 cryptanalysis timeline update][crqc], is that X25519 recipients are no
longer fit for files whose job is to stay confidential for years: a ciphertext recorded today is
retroactively decryptable by whoever holds a cryptographically-relevant quantum computer tomorrow,
and the credible window for that has moved from "ten years" to [2029][crqc]. age v1.4 warns on
every legacy use and will block it; the replacement is the `age1pq1…` recipient type (HPKE with a
hybrid ML-KEM-768 KEM), available since age v1.3.0 and in sops since it vendored that release.

This is a **store-now-decrypt-later** exposure, and that framing decides what the fix can be.
Git history holds every past ciphertext, GitHub keeps unreachable commits readable by SHA, and
any clone is a copy. Re-encrypting today protects **today's** secrets from a future adversary;
it does not unrecord what was already published. The only thing that retires the old ciphertexts
is destroying the old private key — then they are a puzzle whose prize is a password that has
been rotated many times over. The history rewrite is therefore defence in depth, scheduled
**after** key destruction, not the fix.

## Decisions

**D1 — One recipient, post-quantum.** `.sops.yaml` names exactly one `age1pq1…` recipient. Not
two during peacetime: a second recipient is a second way for the file to become decryptable, and
the point of the move is to have one. The transition carried both for the minutes it took to
re-wrap (see D3), then the legacy identity was removed.

**D2 — `sops updatekeys`, not re-encrypt-from-plaintext.** `updatekeys` re-wraps each file's
data key to the new recipient and leaves the ciphertext alone. Measured on all 43 files: the
decrypted output is byte-identical to `HEAD`, every encrypted comment block survives, the MAC is
intact, and the legacy key alone is refused on every file once the default key file is moved
aside. Re-encrypting from plaintext would have produced the same guarantees with a larger diff
and a window in which plaintext sat on disk. One thing `updatekeys` does NOT preserve is the
repo's indentation — sops writes 4-space YAML, the repo's oxfmt writes 2 — so the re-wrap is
followed by `oxfmt --write` over the touched files, with the decrypted output `cmp`-identical
before and after (the ADR-0007 byte-identity claim, re-measured here). CI's `oxfmt --check .`
is what caught the first push; `bash scripts/validate.sh` does not run the formatter.

**D3 — Transition order, so no reconcile ever fails.** The `sops-age` Secret carries both
identities first; then `.sops.yaml` changes and `updatekeys -y` runs over the repo; then the
Secret drops the legacy identity. Flux's kustomize-controller reads the Secret at decrypt time
(no rollout), so a controller that can read the new files exists before the first new file lands.
The workstation key file follows the same shape — two identities until the repo and cluster have
both moved, then one.

**D4 — The `sops-age` Secret stays hand-made.** It is the trust root for every Kustomization
(54 of them at the time of writing: both ResourceSets render `decryption` unconditionally), and
the root sync at `clusters/home` has no `decryption` of its own. Putting the Secret under Flux
either commits the plaintext key to Git or makes the controller's own key depend on the
controller having already decrypted it. Neither is acceptable, so the Secret is created by hand
and the procedure lives in `docs/agents/commands.md` — a recorded step, not a remembered one.
The private key itself is chezmoi-managed (`encrypted_private_keys.txt.age`, itself a PQ file
since the chezmoi identity moved to PQ the same day).

**D5 — Rotating the secrets inside is a separate task.** This ADR rotates the *wrapper*. The
passwords in the files are unchanged, so anyone who recorded the old ciphertexts and gets a
quantum computer still reads them. Each secret's own rotation is its own runbook entry
(Role-Password Mirror for the cnpg ones, `sops edit` + reloader for the rest); the key
destruction is what makes the old copies worthless, and the two together close the window.

## What was measured (2026-12-04)

1. **Tooling.** Workstation: age v1.4.0 (`age-keygen` default is PQ), sops 3.13.3 (binary
   carries `AGE-SECRET-KEY-PQ` and the ML-KEM stanza type; a PQ round-trip encrypts and decrypts).
   Cluster: kustomize-controller v1.9.6, binary carries the same strings — upstream shipped PQ
   support in v1.9.0 (PR #1601), so no Flux upgrade was needed.
2. **`updatekeys` is faithful.** 43/43 files: PQ-only decrypt succeeds, plaintext equals `HEAD`,
   one recipient stanza + MAC each, 21/21 comment lines preserved in the comment-heaviest file.
3. **The one honest test of "the old key is gone".** `SOPS_AGE_KEY_FILE` is a *first* identity
   source, not the only one: sops falls back to the default `~/.config/sops/age/keys.txt`, and
   `--config` does not change that. With the two-identity transition file in place at the default
   path, every "legacy still decrypts" result was that fallback. The test that counts is the one
   with the default file moved aside: 0/43 decryptable by the legacy key alone.
4. **CI is unaffected.** `scripts/validate.sh` runs sops as a stub (`scripts/tests/sops-stub.py`);
   no check in the pass decrypts, so the Validate workflow needs no age identity before or after.
5. **A PQ public key is 1959 characters and contains digits.** `grep -o 'age1[a-z0-9]*'` on a
   key file that once held only a legacy key returned a usable recipient; on a PQ key it returns
   a truncated, useless string. `docs/hypervisor.md` had exactly that command; it now reads the
   `# public key:` line instead.

## Consequences

- `age` and `sops` versions are now load-bearing: anything that re-wraps or re-encrypts needs
  age ≥ 1.3 / sops ≥ 3.13.1, and kustomize-controller ≥ 1.9.0 on the cluster side. Renovate
  already manages both pins; a downgrade below those versions would silently re-introduce a
  legacy recipient on the next `sops edit` that changes keys.
- The legacy identity's destruction is a separate, dated step in `docs/agents/commands.md`. Until
  it happens, the old ciphertexts in Git history are still readable with the key that exists in
  the chezmoi source and the `keys.txt.legacy-x25519.bak` made during the transition.
- History rewrite (git-filter-repo, force-push every ref, coordinate other clones) is deferred
  to after that destruction and is tracked as #468: GitHub keeps unreachable commits by SHA and
  in forks, so the rewrite shrinks exposure but is not the control.

## Amendment (2026-12-14) — the rewrite runs without step 1, and the legacy key is a text file

D1–D4 stand: every file is re-wrapped to one PQ recipient, `sops updatekeys` did it without touching
a plaintext, and the cluster Secret is still hand-made. What this amendment records is that the order
in Consequences — destroy the identity, *then* rewrite — was not executed as written, one of its
premises turned out to be false, and what #468 therefore is and is not.

**D5's rotation was dropped by decision.** On 2026-12-14 the operator chose to skip rotating the
passwords inside the files and to proceed to the rewrite. The consequence is the one D5 named: the
store-now-decrypt-later exposure is now an **accepted** exposure, not a closed one. Anyone who holds
a pre-2026-12-04 ciphertext and can decrypt it reads today's passwords.

**The legacy identity is not destroyed; it is in a transcript.** Measured 2026-12-14: `keys.txt` is
PQ-only, `keys.txt.legacy-x25519.bak` is gone, the chezmoi source decrypts to one identity, and the
cluster Secret is PQ-only. Every place the plan checked is clean. A fourth was never on the list: a
pi session transcript from the transition
(`~/.pi/agent/sessions/--root-wt-home-ops-sops-pq--/2026-12-04T01-45-56-927Z_….jsonl`, mode 0644)
holds `AGE-SECRET-KEY-1…` verbatim in a tool result, and that string decrypted `c75a828^`'s webhook
ciphertext on 2026-12-14. That session ran on provider `magpie / group/default`, so the key was in a
model request — off the machine — and cannot be shown to be destroyed anywhere. The check that finds
this class of copy is a grep for the identity prefix under `$HOME`, not a review of the paths the
runbook names; it also shows the *current* PQ identity in four transcripts, which is a property of
reading a key file into an agent and not of this rotation.

**The rewrite runs anyway, as exposure reduction only.** Measured on a clone of `66342be` with
git-filter-repo 2.47.0 — `--invert-paths --path-regex '.*\.sops\.ya?ml$'`, the plaintext
`webhook-secret.yaml` deleted by path, and `--replace-text` over the 41 full-history scan findings:

- sops objects reachable in history: 243 → 47, and those 47 are exactly the blobs at the tip;
- betterleaks over all history: 41 findings → 22, every survivor a placeholder (`__DB_PASSWD__`,
  `env.X`, `ghp_xxxx…`, `abc123`) or a skill-doc example;
- the re-added tip is byte-identical to the pre-rewrite tip except one line of prose where a retired
  credential was spelled out;
- `.git` 49 MB → 13 MB, and `--prune-empty never` keeps the commits that only ever touched a sops
  file, which the default silently drops (19 of them here).

It retires no secrecy: whoever holds the identity still decrypts anything they already hold. What it
removes is the tree's publication of 196 superseded wrappings, and it leaves `refs/pull/*` — read-only
— holding every open PR's commits until those PRs close and GitHub garbage-collects. The procedure,
with the measurements that make each step non-optional, is `docs/agents/commands.md` › "Retiring the
pre-2026-12-04 ciphertexts".

**What the next rotation inherits.** The lesson is not "check more paths": it is that a key file read
into an agent becomes a transcript, a transcript goes to a model provider, and `rm` in
`~/.config/sops` touches neither. Whether that makes the legacy identity *leaked* — and D5's rotation
mandatory rather than optional — stays an explicit open question on #468, not answered here.

[pq-warning]: https://age-encryption.org/pq-warning
[crqc]: https://words.filippo.io/crqc-timeline/
