# hath halts when its punch goes away: a suspend instead of a stale registration

Status: Accepted (2026-11-26). Relates to **ADR-0044** (the punch, its `<name>-punch` ConfigMap and
its deadline) and to the qBittorrent sidecar decision that ADR-0044 records (a `down` punch applies
nothing and announces nothing).

## The problem

hath reads `punch.json` on every tick and, before this, a file that yielded no mapping was a warning
and a *skipped pass*: the port already registered with the tracker stayed, and the client kept
serving a hole the carrier no longer forwards. That is the right shape for qBittorrent — an announce
is cheap, self-correcting, and repeating it changes nothing — and the wrong shape for H@H. The
tracker keeps the client in rotation against a port that is dead, so the client accumulates failed
connections while never being "off"; the credits that pay for the cache come from being reachable,
not from being present.

Two further gaps surfaced while designing the reaction:

- **Startup wedged invisibly.** The content server binds 44388 *before* the pre-startup port sync
  (`Server::new` in `src/server/mod.rs`, called ahead of `sync_until_ready`), so every tcp probe
  passed while nothing was registered and the process retried forever. From Kubernetes the pod was
  Ready; from the tracker the client did not exist.
- **"Gone" had two meanings.** The fork still carried the retired `natmapt` HTTP endpoint as a
  fallback mapping source, so an absent file could resolve to whatever that endpoint last said. That
  is exactly the trap ADR-0044 names: a `down` punch must never resolve to the other hole's port.

## The facts that decide the shape

1. **A `down` punch deletes the ConfigMap, and a running pod keeps its mount.** The file disappears
   from under the client rather than the pod being stopped (ADR-0044). So the app has to be the one
   that reacts.
2. **The file is a presence signal, not a clock.** It only changes when the controller writes it, so
   "the file is old" says nothing; "the file is absent" is the only down nobody can fake. Kubelet
   propagation is the other half: the docs put the delay at the kubelet sync period plus the cache
   TTL, ~60–90 s, which no amount of application polling removes.
3. **`down` is churny, and a restart is not cheap.** A router reboot is 1–2 minutes of legitimate
   silence (the `PunchNoHeartbeat` rule says so in its own debounce rationale); a carrier
   reassignment heals in a tick or two; a router→cluster silence over the controller's 60 s deadline
   also deletes the ConfigMap while the mapping is fine. Against that, one hath restart costs a
   login, a connectivity test, a background rescan of a 544 GiB cache, and — if it exits repeatedly —
   Kubernetes' 5-minute CrashLoopBackOff.
4. **`client_suspend` is the proven primitive.** The port-change flow already runs
   suspend → settings POST → `client_start`; suspending is what the settings page requires before it
   accepts a new port, and it is what takes the client out of rotation.
5. **`still_alive` is not harmless while suspended.** The keepalive sends it every 110 s whenever
   `is_running` is set, and `is_running` survives a suspend; an answer of `FAIL_NOT_LOGGED_IN` or
   `TERM_BAD_NETWORK` shuts the process down. A halt would then contain a restart, on a timer nobody
   controls.

## The decision

**No mapping at runtime means the client is Halted, not stale and not restarted.** Send
`client_suspend` once, export the state, keep reading the file every tick, and re-register as soon as
a mapping is back — updating the settings page first if the Public Port changed. A rejected
`client_start` (typically `FAIL_CONNECT_TEST` while the DNAT has not caught up) keeps the halt and
backs off 15 s → 300 s, so a punch outage does not become one failed connectivity test per tick.

**No mapping at startup is bounded.** Three minutes, then the process exits. The `<name>-punch` mount
is required (`apps/hath/helmrelease.yaml`), so the restart is gated by the ConfigMap itself and the
exit is what makes "cannot register" readable. Tracker and network failures keep the old infinite
retry: a restart cannot fix them, and CrashLoopBackOff would only delay the retry that was already
happening.

**The punch file is the only mapping source.** The natmap HTTP fallback is deleted from the fork —
flags, code, and its tests. A deleted ConfigMap can then never resolve to another punch's port, and
"gone" has exactly one meaning.

**A document must describe *this* client to be a mapping.** `inner_port` has to be the port the
client serves on (a document naming another port announces a port nothing forwards to) and
`protocol` has to be TCP (the carrier maps the two protocols independently, so a UDP punch is a
second port no announce can express). Everything else — absent, unreadable, unparsable, empty `ip`,
`port: 0`, wrong protocol, wrong port — is no mapping, never a mapping with a defaulted field.

**The tick drops to 15 s**, the punch agent's own cadence, as the fork's default: the cheapest part
of the latency to remove is the one we own.

**One vocabulary.** The state is **Halted** — `hath_natmap_halted`, `hath_natmap_sync_total{outcome="halted"}`
and `HathHaltedByPunch`. "Suspended" names the RPC that implements it; "paused" was the first draft
of the metric and would have given one state two names.

**What this deliberately does not do: nothing to the pod.** No restart on absence, no probe change
(the process is genuinely alive and still listens), no new channel. `HathHaltedByPunch` (30 m) exists
for the half the punch alerts cannot see — *the punch came back and hath did not* — not to restate
`PunchNoHeartbeat`.

## Consequences

- End-to-end a Public Port change still takes roughly 2–3 minutes (punchd 15 s + controller ≤15 s +
  kubelet 60–90 s + a ≤15 s tick), and the halt inherits exactly that. The kubelet's share is not
  fixable from inside the pod, which is why nothing here chases seconds.
- The incident has two readable surfaces and they are different questions: `kubectl get punches -A`
  answers *why* (the carrier, the router agent, the deadline) and `hath_natmap_halted` answers
  *whether the app did anything about it*.
- **The gap this leaves is the controller being dead.** Without its deadline loop nothing deletes the
  ConfigMap, so the file keeps its last port and hath keeps believing it. `PunchControllerUnscraped`
  reports the controller, not the belief; nothing in the cluster can tell hath that its file is
  stale, because a static file has no clock. Recorded rather than papered over.
- Every number above is a constant in code or a rule, none configurable: this is a fork for one
  deployment, and a knob would only invite a value nobody chose.

## Considered and rejected

- **Exit the process when the punch disappears.** The cheapest implementation, and it gets the
  k8s-visible "refuse to start" for free (a required mount blocks a restart). Rejected because a
  two-minute router reboot would then cost a login, a connectivity test and a 544 GiB cache rescan,
  and because it moves an app-level fact into a component that can only say `CrashLoopBackOff`.
- **Do nothing, qBittorrent's shape: keep the last port, apply nothing.** Correct for qbt and wrong
  here — for H@H the stale registration *is* the failure. The difference is what the number means
  downstream: a BitTorrent announce is advice to peers, the settings page is the tracker's rotation
  table.
- **Keep the HTTP fallback "for compatibility".** It preserves two meanings of "gone", and the one
  it preserves is the trap ADR-0044 closed.
- **Have hath poll the controller's API.** Seconds instead of minutes, at the price of a bearer token
  inside the app and a second contract beside the ConfigMap — the file is the contract precisely so
  consumers need no credentials and no code that knows about `Punch` objects.
- **Watch the mount (inotify) instead of polling.** Removes at most our own tick and leaves the
  kubelet's minute: complexity bought with a fraction of a third of the latency.
- **Gate readiness on the halt.** The halt is an app state with a metric and an alert; making a
  Cilium L4 LoadBalancer drop its endpoint buys a different failure mode for no new information.
