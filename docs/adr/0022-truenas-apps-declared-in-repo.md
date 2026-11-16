# The registry's app definition is declared in the repo and applied through the TrueNAS API

Status: Superseded by [ADR-0026](0026-registry-retired-images-from-upstream.md) (2026-11-12) — there is no
registry app left to declare. Accepted 2026-11-04; it records a choice that was implicit for as
long as the registry existed, and was written the week that choice cost two outages. Spec #183,
tickets #177–#182.

> **This ADR is retained for the record but its subject is gone.** ADR-0026 retired the registry
> itself after finding that the claim this ADR rests on ("nodes cannot reach upstream registries")
> was never measured — the app, its declaration directory, the admission rewrite and the mirror
> vocabulary all went with it. What survives here is the shape, not the subject: the lesson that an
> appliance app living outside git has no version signal (ADR-0017's lesson, one layer out), and the
> middleware-API facts in "The decision" that `scripts/tn-api.py` embodied until #228 deleted it with the
> appliance app. Prompted by the same instinct as ADR-0017 — *the pin is the only version signal
we have, and nothing was watching it* — one layer further out, at the appliance.

## The problem

`harbor.example.com:8443` is the cluster's only image source: nodes cannot reach upstream registries
(DNS-poisoned even on the proxy nodes, and `cp-2` has no WAN at all), so a registry outage presents
as a cluster-wide DNS outage. Everything about that app nonetheless lived outside this repo:

- **its compose** — in the appliance's `app_configs`, installed through an "iX App" wizard as a
  *catalog* app;
- **its image** — `ghcr.io/project-zot/zot:latest`, while the catalog reported version `1.4.7` and
  the running image was in fact v2.1.23 (digest-verified). Nobody could answer "which zot are we
  running" from the repo, and a restart could silently change the answer;
- **its configuration** — a `config.json` in the app's own ix-volume, containing a GC toggle that
  was switched off *by hand* during an outage (#175) and never recorded anywhere;
- **its certificate** — a copy of the TrueNAS ACME material pushed into that volume by a cron job,
  followed by `docker restart`, because the config named a date-stamped file whose path a renewal
  forces you to re-derive;
- **its credentials** — a plaintext `credentials.json` with a Docker Hub PAT and a GitHub PAT.

Two failure modes came out of that arrangement, and both are the *arrangement's* fault rather than
zot's: a restart used to trigger a full-tree GC sweep that queued every cold pull behind it for
minutes (#175), so the only way to rotate a certificate was also the way to break image supply; and
the certificate path was one re-created certificate object away from pointing at a file that
nothing would ever update again.

## The decision

**The repo owns the app's definition; the TrueNAS middleware API is the only applier.**

- The declaration is three files beside each other in `truenas/zot/`: the compose, the zot
  configuration, and the SOPS-encrypted upstream credentials. Editing them is the only supported
  change; an appliance-side edit is drift.
- `mise run tn-apply` (`scripts/tn-api.py apply`) is the only applier. It is idempotent by content
  — it reads the live files back and compares bytes *and* modes before writing, compares the
  compose structurally before touching the app — and it refuses outright while the app is still a
  catalog install.
- `mise run tn-audit` answers "does the appliance still agree?", in the audit family's contract
  (ADR-0016): exit 0 clean, 1 drift with each finding naming its field, 2 could not look. It is
  read-only by construction, and its CLI contract is the one thing about this arrangement that
  `scripts/validate.sh` can assert offline.

## Alternatives rejected

1. **A cluster workload managed by Flux.** The obvious answer, and the circular one: the nodes need
   the registry to pull the images that would run it, so the bootstrap order breaks — and a
   registry that lives *in* the cluster it feeds converts one storage/network fault into a fault
   that also takes out the control plane's image source.
2. **Keep the catalog (`ix-app`) install.** Its parameters are a form, not a file: nothing is
   reviewable, nothing is in git, and the wizard's version bookkeeping had already diverged from
   the image it ran. The catalog is a fine way to *try* an app; it cannot be the record of one the
   cluster cannot boot without.
3. **The UI's "Convert to Custom App".** It renders the current app into a compose and re-creates
   it — via `docker compose down -v`, which destroys the running container and any docker-volume
   state. Chosen instead: delete + re-create, because this app's state lives on its own host
   dataset and therefore survives both.
4. **Keep the copy-the-certificate-and-restart script.** It is the status quo that produced #175's
   stall, and it maintains a second copy of a certificate that TrueNAS already owns.

## Consequences

- **Not self-healed by Flux.** A change made in the appliance UI is invisible until `tn-audit`
  runs, and the remedy is always "change the repo, then `tn-apply`" — never the UI. That is the
  price of putting the app where a declarative API exists at all.
- **`applied` means the process has it.** zot reloads only part of its configuration at runtime
  (storage GC/retention, auth, access control); `extensions.sync` and `http` are load-time only. So
  `apply` restarts the app when it actually wrote a file, and says so, rather than reporting success
  over a config the running process never read.
- **The image must already be on the box.** The appliance's docker daemon has no proxy
  (`docker pull ghcr.io/…` answers `EOF`), so the pin is `repo:v<tag>@sha256:<digest>`: docker
  resolves the digest against its local `RepoDigests` and never reaches for the network, while the
  tag stays for the one thing that reads it (the config-schema lookup). A tag-only pin turns the
  app's own re-create into an outage; that is not hypothetical (amendment below). Bumping the pin
  therefore needs the new image fetched *first* — through the registry it serves, or from a host
  with egress.
- **Certificate rotation is unattended.** `/etc/certificates` is bind-mounted read-only, TrueNAS'
  ACME renews in place (same certificate object, same name, same path), and zot re-reads the file
  (hot reload since v2.1.15). Two facts make that safe, and both were verified rather than assumed:
  a re-pointed **symlink does not trigger the reload** (the watch is bound to the resolved inode),
  which is why this is a bind mount of the real directory and never a link; and the reload's success
  is only logged at `debug`, so a rotation is verified by fingerprint, not by hoping for a log line.
- **GC runs, but not while anyone is awake to need it.** GC is enabled behind a UTC window
  (`gcTimeWindow` is evaluated with `now.UTC()`, not the container's clock — a fact that will be
  misread at least once more). A restart outside the window does not start a sweep, which is what
  makes restarting the registry cheap again.
- **Retention starts in dry-run.** Its first cycle only logs what it would delete; until the flag
  is flipped, unreferenced blobs are never pruned and the store only grows.
- **Secrets stay secrets.** Upstream credentials are SOPS in the repo, decrypted in-process by
  `sops -d` (a pipe, never a temp file) and written 0600. No value and no digest of one is printed.
- **No capacity cap.** `maxRepos`/`maxRepoBytes` are store-wide and enforced only on the HTTP push
  path that on-demand sync never takes, and `maxRepos` refuses *new repositories* — a cap that
  cannot fire here or fires at the worst moment. Growth is bounded by pool headroom alone, a
  sharper statement than this ADR first made: the first real retention night (2026-11-06)
  collected **zero** orphaned blobs across all 120 repositories and tags are never deleted
  (`keepTags` unset), so old image versions accumulate by design. The lever, the day disk ever
  matters, is a `keepTags` rule — deliberately not set, because a pull-through cache's whole value
  is that the tag you ask for is already there.
- **A new class of drift to audit.** Namespaces and volumes had an audit (ADR-0016); the appliance
  now has one too, and it is the same three-code contract, so `mise run tn-audit` can gate a manual
  step or a future job exactly as its siblings do.

## Amendment (2026-11-04, from the cutover)

- The first cutover attempt **failed on its own pin** and cost 8 minutes of registry downtime: the
  tag `v2.1.23` did not exist locally (only `:latest`, the same digest), docker tried to pull it,
  and the daemon has no proxy. The pin is `tag@digest` because of that, and the file says why —
  a future reader "tightening" it back to a bare tag would repeat the outage.
- An intermittent upstream `EOF` from Docker Hub's auth endpoint surfaced as
  `unauthorized access. check credentials` and, with zot's default backoff (3 retries, 5-minute
  ceiling), held a node's pull for ~6m40 — past containerd's own timeout, so the node saw a hang.
  Retries are now 2 with a 60-second ceiling: fail in a minute and name the upstream.
- Both are properties of *this* appliance's egress, not of the app, and both are now written where
  an operator will meet them (`truenas/zot/README.md`, `docs/registry.md`).