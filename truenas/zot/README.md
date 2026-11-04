# truenas/zot — the registry's declaration

`compose.yaml`, `config.json` and `credentials.sops.yaml` are the whole definition of the zot
registry behind `harbor.example.com:8443`. `mise run tn-apply` applies them through the TrueNAS
middleware API; `mise run tn-audit` says whether the appliance still agrees (exit 1 = drift, and
it names the field). Edit here — an appliance-side edit is drift, not a fix, and it disappears at
the next cutover.

## Three things `config.json` cannot say for itself

JSON admits no comments, and these are the three settings that will be misread without one:

- **`gcTimeWindow` is UTC**, not the container's `Asia/Shanghai` (`TZ` in `compose.yaml` is a
  red herring here — zot calls `now.UTC()`). `18:00-22:00` is **02:00–06:00 local**. Change the
  window only by converting: `local − 8h`.
- **`retention.dryRun: true` reclaims nothing, on purpose.** With it set, a GC pass deletes
  nothing at all — not untagged manifests, not orphaned blobs, not stale uploads. It only logs
  what it *would* delete (`docker logs zot | grep -i retention`). Flip it to `false` once that
  list looks right; until then the store only grows (#175's known consequence).
- **`retention.delay` is blob age, not "last pulled".** `336h` means untagged manifests younger
  than 14 days are never considered; zot keeps no last-pull clock for this rule.

## Upstream retries are tuned for a flaky path, not a dead one

`maxRetries: 2` with `maxRetryDelay: 60s` (zot's defaults are 3 and 5m). The NAS reaches the
registries through a proxied WAN that wobbles — on 2026-11-04 an upstream auth call answered
`EOF` once, and the DEFAULT backoff held the client for ~7 minutes before failing, past
containerd's own timeout, so the node saw a hang rather than an error. Failing in a minute or two
is the better trade for a pull-through cache: kubelet retries on its own, and a fast failure names
the upstream while a hang names nothing. Note the error text when this happens — zot reports an
unreachable auth endpoint as `unauthorized access. check credentials`, which is misleading.

`dedupe: true` is zot's default and is stated anyway: retention and deduplication interact (one
repository's delete can remove content another repository links to), so the choice is visible
next to the retention policy that depends on it.

## The version pin — tag AND digest, on purpose

The image line is `repo:v2.1.23@sha256:9d3de…`. The tag names the release; the **digest** is what
makes the line resolvable without a pull. That is not pedantry: the appliance's docker daemon has
no proxy (`docker pull ghcr.io/...` answers `EOF`), so a tag-only pin turns its own re-create into
an outage — it cost 8 minutes of downtime on 2026-11-04, at the first cutover attempt. A digest
already on the box resolves locally; a bare tag does not (verified both ways).

The tag in `compose.yaml` is the only place the zot version is written. The config schema
that `tn-api.py` checks `config.json` against is looked up *by that tag*
(`scripts/schemas/zot-schema-<tag>.json`, parsed out of
that line), so a bump is two files — the tag and the re-vendored
schema — and forgetting the second is a named error, not a silent check against the old release.
zot's loader treats an unknown key as fatal at boot, which is why the check exists at all.
