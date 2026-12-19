# This repository is the only source of truth: the private archive is retired

Status: Accepted (2026-12-19). It reads [ADR-0082](0082-the-cluster-domain-is-one-encrypted-value.md)
for the one value the history was filtered around and ADR-0054 for the recipient the filtered
files still unwrap with. It defines one term in `CONTEXT.md`: **Lineage**.

## The problem

Until 2026-12-19 there were two repositories and one cluster. `2017fighting/home-ops` was
private and held the unfiltered history; `2017fighting/home-ops-public` was a **rebuild** of it
that nothing applied — every commit's files *and messages* passed through `git filter-repo` so
that two things came out of the history, not just the tree: the cluster's domain (ADR-0082) and
the credentials an early planning document had quoted verbatim. Flux read the private one; the
public one was refreshed by a force-push after each session, and its README said so.

That shape had a standing cost. Every rebuild was a procedure with a rule file that must never
be committed, a `--verify` step that existed because the first attempt leaked 168 message
*bodies*, and a README that differed between the two trees and had to be swapped back and
forth. The public copy was always behind by whatever had merged since the last rebuild. And the
private repository kept the whole unfiltered history reachable — which is the thing the public
copy existed to not expose, and which stayed one visibility flip away from being exposed.

The public copy could not have become this repository by being renamed into place, either.
Its reason for being a **fresh** repository rather than a mirror was GitHub's `refs/pull/*`:
the forge keeps a full tree per pull request and serves it, a force-push rewrites only
`refs/heads/*`, and 526 of those trees existed when the rebuild was first chosen. An in-place
rewrite of the private repository would have left every one of them reachable until Support
ran a purge.

## The decision

**1. One repository, and it is public.** `2017fighting/home-ops` is the filtered history. The
cutover was a rename in the order GitHub requires: the private `home-ops` became
`home-ops-archive` (freeing the name), `home-ops-public` became `home-ops`, and the archive was
then marked `archived`. Flux's source — `ssh://git@ssh.github.com:443/2017fighting/home-ops`
with `secretRef: flux-system` — was **not changed**: the URL string resolved to the new
repository through the rename, and the deploy key moved with it (D3). The cluster reconciled
onto the public lineage's tip with every apply reporting `unchanged` — the tree at the tip was
byte-identical to what Flux had already applied; only the hashes differ.

**2. The archive is read-only and nothing reads it.** `home-ops-archive` stays private and
archived for the record: the issues and pull requests the private lineage numbered (#1–#853)
live there and are cited from the ADRs. It has no deploy key and no webhook. A local clone of
it must have its `origin` removed, because the remote string `…/home-ops.git` now resolves to
the *public* repository and a push from an unfiltered clone would be the one mistake this ADR
cannot undo — GitHub keeps a full tree per pull request in `refs/pull/*` and serves it, which
is why an in-place rewrite was never an option (D2). A bundle of every
ref was taken before the rename; the restore point is the private tip.

**3. The deploy key and the webhook are reused, not re-made.** GitHub allows one deploy key on
one repository, so the key moved rather than multiplied: removed from the repository that then
became the archive, added (read-only) to the renamed public one, in one sequence measured in
seconds — Flux's artifact was already in storage and its interval is 5m, so a missed poll
would have cost a `Ready=False`, not a drift. The webhook is the one thing that did **not**
survive the rename: it belonged to the repository that became the archive, and archives cannot
send hooks. It was recreated on the new `home-ops` with the same token and the same
`status.webhookPath` (the Receiver's path is the cluster's, not the forge's), per
`docs/agents/commands.md` › "The GitHub → Flux webhook token".

**4. Scrub references are lineage references.** A commit hash or `#PR` number written before
this date names the private lineage. The filtering rewrote every hash, so it does not resolve
here; a PR number names a pull request in `home-ops-archive` — with one trap: this repository
numbers its own issues and pull requests from 1 again, so `#2` and `#3` now exist on both sides.
A bare number is ambiguous for small N; new prose says `archive#N` or links the archive. The ADRs
keep their citations as written — they are accurate for what they describe, and rewriting 90
files to drop them would erase the record, not fix it. The README says this once, `CONTEXT.md`
(**Lineage**) carries the rule, and this ADR is where a reader lands.

**5. `scripts/public-copy.py` and its procedure are deleted.** The rebuild has no further
refresh to do, and the rule file it emitted was the plaintext of what the public history must
not contain — a tool whose only purpose was to hold that, in a now-public repository, is a
liability with no remaining job. `scripts/domain-scan.py` stays: it runs on every commit and is
what keeps the domain out of the tree from now on (ADR-0082 D5).

**6. Platform automerge replaces Renovate's own merge.** The private repository was on the
free plan, where "Allow auto-merge" and branch protection are refused for private repositories;
Renovate merged in its own run, and a green PR waited hours for the next one. A public
repository gets both: `allow_auto_merge` is on, `main` requires the `validate` check, and
`platformAutomerge` is `true` so GitHub merges when the check turns green. The magpie rule's
`ignoreTests` therefore no longer shortens anything — GitHub's auto-merge reads the required
checks, not Renovate's — and the rule's comment says so.

## Consequences

- **A merge to `main` was always a cutover; it now has no rehearsal copy.** Nothing is applied
  from anywhere else, and there is no second tree to compare against. The dry-run surfaces that
  remain are the ones the repository always had: `mise run render`, `scripts/validate.sh`, and
  the plan review inside the apply gate.
- **History before 2026-12-19 is immutable in practice.** A force-push to `main` would be a
  second rewrite, and the public repository now has the `refs/pull/*` problem the rebuild
  avoided: every PR opened since the rename keeps a tree. Branch protection blocks force-push
  and deletion; the archive's bundle is the restore point for the *private* lineage, and there
  is none for the public one beyond GitHub.
- **Issues do not carry over.** The private lineage's open issues at the cutover (#585,
  #394, #18) stay in the archive; new work is filed on `home-ops`. Renovate's Dependency
  Dashboard is recreated by the app on its first run against the renamed repository.
- **Privacy boundary is unchanged.** The domain stays a SOPS value and only that (ADR-0082).
  RFC 1918 addresses, `/root/` paths in prose, and the commit e-mail were never in the scrub
  and are not added to it now.
- **A citation that must resolve is rewritten at the point of use.** A reader following an
  old `#NNN` opens `https://github.com/2017fighting/home-ops-archive/pull/NNN`; a document
  that needs a live link to the archive says so inline rather than silently pointing at
  `home-ops`, where the number may name a different PR.

## Alternatives rejected

- **Keep rebuilding the public copy.** A procedure per session, a README that differs by tree,
  and an unfiltered history kept alive on a visibility flip. The rename retires all three.
- **Rewrite the private repository in place and flip it public.** `refs/pull/*` survive a
  force-push until GitHub Support purges them; 526 of them existed when the rebuild was chosen
  (D2), and 853 at the cutover. The fresh repository had none — which is why this
  repository's history is the filtered one and the archive keeps the original.
- **Delete the archive.** The issues and pull requests the ADRs cite are there; an ADR that
  cites a number with nowhere to land is a weaker record. Archived and keyless costs nothing.
- **Point Flux at a new URL.** Changing `spec.url` would have been a second cutover on top of
  the rename, with a window where the source could resolve to neither repository. The rename
  redirect is the cutover; the one thing it does not carry, the webhook, is a POST away.
- **Rewrite every ADR citation to archive permalinks.** Ninety files, a diff that touches
  every decision record, and no decision changed. The README and this ADR state the rule once.
- **Keep `scripts/public-copy.py` for "a future rebuild".** A future rewrite of a public
  history has a different problem (the PR refs it would have to purge), and this tool's
  inputs — the unfiltered history and the rule file — are exactly what should not sit in a
  public tree.
