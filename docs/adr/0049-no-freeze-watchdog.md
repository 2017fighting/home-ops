# No freeze watchdog: the #175 shape is noticed by its symptoms, not detected

Status: Accepted (2026-11-30). Relates to **ADR-0011** (the PVE token the watchdog shared with
terraform), **ADR-0038** (the host rebuild whose token inventory it leaves). Retires the PVE
freeze-shape watchdog — `infrastructure/pve-freeze-watchdog/`, `vmrule-pve-freeze.yaml`, the
`KubeJobFailed` null route for its namespace, the `validate:test-watchdog` stage and the
`mise run pve-freeze-watchdog` task — built after #175 (#276) and live from 2026-11-17 to
2026-11-30. Nothing replaces it. `CONTEXT.md`'s **Guest Freeze** entry keeps the failure mode
and the recovery; it now says the shape is unwatched.

## The problem

#175 was a control-plane guest frozen for 9 h 08 m with every alert green: the metrics that
could see it died with the guest, and the one surface where it was unmistakable — QEMU reading
the disk at exactly its `mbps_rd` cap with writes and network at zero — had nobody watching.
The watchdog closed that gap the direct way: a CronJob every 3rd minute read the hypervisor's
RRD per VM, judged the shape, and pushed `pve_guest_*` and `pve_host_*` gauges into VMSingle;
six VMRules turned them into `PVEGuestFreezeSuspected` (critical) and five context alerts.

Thirteen days later the operator asked for it to go. The reason was the one the component's own
design notes had anticipated and failed to prevent: it kept surfacing in the firing list.

## The facts that decide the shape

1. **It never saw a freeze.** In its 13 days `PVEGuestFreezeSuspected` fired zero times and
   `PVEFreezeWatchdogSilent` zero times. The one thing it existed for did not recur — #275's
   block-layer and memory changes (2026-11-17) addressed the preconditions, and the host has been
   quiet since.
2. **What did fire was its own plumbing.** `KubeJobFailed` fired three times in its last seven
   days (`pve-freeze-watchdog-29926134` on 11-25, `-29934117` and `-29934120` on 11-30): the
   first a broken read, the last two a VMSingle failover during a cp-0 reboot. Each is the Job
   failing *by design* on a broken read or push (exit 2), which is the correct signal — but it
   arrives as a red row in Grafana and a `KubeJobFailed` alert, and the operator has to know the
   design to read it as "nothing".
3. **The mail was already silenced.** The alertmanager route `alertname="KubeJobFailed"` +
   `namespace="pve-freeze-watchdog"` → `null` (commit `5c79291`, 2026-11-22) had stopped every
   notification from it. The remaining noise is *visibility*, not paging — and that visibility
   was the thing the operator did not want.
4. **The silence was itself a cost.** Because a failed Job was the design, the operator could
   not tell from the firing list whether the watchdog was working. The one time it mattered,
   they would have had to trust a component whose every visible signal was a false alarm.
5. **The preconditions are managed, not just watched.** The committed-memory ledger in
   `docs/hypervisor.md`, the `iothread=1`/`cache=none`/`mbps_rd` block layer, `vm.swappiness=1`
   and the TrueNAS memory reduction are what stop a Guest Freeze. The watchdog was a detector
   for a fire the ledger is meant to prevent — a second line, not the first.
6. **A replacement is not small.** Scraping the PVE API with vmagent (no Job, no `KubeJobFailed`)
   needs a new scrape config, a credential path into the vmagent, and a rewrite of the shape
   rule against a different sampling cadence. Keeping the CronJob and lengthening `for:` leaves
   the false-alarm surface and only delays it. Neither was worth building for a detector whose
   target has not recurred.

## The decision

**D1 — The watchdog is retired, whole.** CronJob, namespace, SOPS credential, script, VMRule,
the alertmanager route that silenced it, the `validate:test-watchdog` stage, the `watchdog-test`
alias and the local `mise run pve-freeze-watchdog` task all go in one change; a half-removal
would leave either an orphan rule evaluating a series nobody pushes or an orphan CronJob with
nothing reading it. The namespace guardrail's cases keep the `pve-freeze-watchdog-622g6c624d`
name as their example (in `scripts/tests/test_render_root.py` since #477, when the guardrail
moved into the build-root renderer): that ConfigMap *was* the 2026-11-17 incident that motivated
the guardrail, and the example is history, not a reference.

**D2 — A Guest Freeze is noticed by its symptoms.** A Node goes `NotReady` with its pods
`Terminating`/`Unknown` and nothing in the cluster explains why; the confirming signals
(read pinned at the cap, net 0, all but one vCPU at zero) are read from the host with
`pvesh`/`qm` as `docs/hypervisor.md`'s runbook already says, and recovery is the same
`qm stop` + `start` (~40 s to Ready). The cost of this decision is the detection latency:
#175 took 9 h to notice by eye, and that is the number this ADR accepts again.

**D3 — The PVE token loses its second consumer.** `root@pam!home-ops` is terraform's alone
again; the dual-home rotation rule in the operator checklist (a dedicated `Sys.Audit` token for
the pod) is moot and removed. ADR-0038's token inventory is updated to match.

**D4 — No alert is left watching the hypervisor.** `PVEHost{MemAvailableLow,SwapOutSustained,
SwapOutBurst,IOWaitHigh}` go with the pusher that fed them. Host health is the `pve-api`
RRD query in `docs/hypervisor.md`, run by hand when there is a reason.

## Consequences

- A future Guest Freeze is found when someone notices a Node is `NotReady`, not when a rule
  fires. If the preconditions ever re-form (a VM's memory re-sized without the ledger, the swap
  device re-enabled, the block layer reverted), the first sign will be the outage itself.
- The `pve_guest_*` / `pve_host_*` series stop at 2026-11-30; dashboards or queries that name
  them return empty, not an error.
- `KubeJobFailed` is now unmodified: every Job on the cluster pages on failure, which is the
  default and needs no scoping.
- Rebuilding the watchdog means restoring a deleted directory from Git history *and* its
  SOPS credential, re-adding the route and the stage — an hour's work, so this is reversible,
  just not cheaply.

## Alternatives rejected

- **Keep it, silence the visibility.** Leave the component and drop `KubeJobFailed` for the
  namespace from the rule instead of from the mail. The alert would still exist in `ALERTS`
  for anyone querying; what the operator asked to be rid of is the row, not the email.
- **Keep it, lengthen `for:`.** `for: 1h` on `KubeJobFailed` would absorb the 30-second
  VMSingle failover but not a multi-minute DNS blip, and it leaves the component whose every
  visible signal is a false alarm.
- **Replace the CronJob with a vmagent scrape.** The right shape if the detector is wanted —
  no Job, no `KubeJobFailed`, a `vmalert` `absent()` for staleness — and a new component to
  build, document and test for a condition that has not recurred since its preconditions were
  fixed. Recorded as the path back if D2's latency ever hurts.
- **Keep only the host gauges** (`PVEHost*`) and drop the freeze shape. They were context for
  a freeze, not a monitoring goal of their own; without the shape they are four warning alerts
  nobody asked for.
