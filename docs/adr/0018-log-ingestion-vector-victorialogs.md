# Logs are one ingestion path (Vector) into a single-replica VictoriaLogs

Status: Accepted (2026-10-13). **Amended 2026-10-14**, three times: first when the OpenWrt phase turned out to carry a
second source — the router's proxy stack, whose row and query contract are below — then when that source's first
measurement window settled the filtering and alerting questions this ADR had left open (the measured section at the
end carries the numbers and both decisions), and finally when the silence watch that measurement pointed at was built
(#107 — the mechanism, and the threshold it inherited from the numbers, close this record). **Amended once more,
2026-11-15**: the proxy stack those amendments were about left the router — the addendum at the end retires the nikki
source and records its honk successor. It records the third
observability leg (CONTEXT.md **Logs**) together with the **contract the deferred phases execute** — the Kubernetes
path lands now, the OpenWrt and Talos sources ride later — so that those phases are *executed* rather than redesigned.

This repo could answer *whether* something is up (**Status monitoring**) and *why* it is slow (**Metrics**), but not
*what was actually said at the time*. Pod logs lived only in `kubectl logs`, which is to say only while the pod that
printed them still existed — and the failures worth reading about (Flux reconcile errors, a CNPG operator refusing a
Backup, a HelmRelease rolling back) are exactly the ones that leave a log line on a container that then gets replaced.
Logs are the third leg, not a nicer `kubectl logs`: they are a *debugging asset with bounded retention*, deliberately
not a system of record.

The decision is one ingestion path and a deliberately non-HA store:

- **Vector Agent** (DaemonSet, every Node, **not** privileged) reads pod logs and ships to the aggregator over the
  vector protocol with a **1GiB disk buffer**.
- **Vector aggregator** (Stateless-Aggregator, **one replica**, pinned to the proxy Nodes) is the single place every
  source lands — Kubernetes today, the router's syslog and the Talos machines later — and the only component holding
  the LAN-facing **Log Intake** address: a Service VIP declared in the pool file (ADR-0010) plus the L4 Name
  `logs.example.com` (ADR-0005). The VIP is allocated *before* anything uses it, on purpose: the router-side change is
  out-of-band and manual, and it must not also have to bring up the receiving side in the same window.
- **VLSingle** stores 14 days on `truenas-iscsi-retain` (25Gi, one replica), declared as `vlsingle` values inside the
  existing `victoria-metrics-k8s-stack` HelmRelease — the same shape `vmsingle` already has.
- **Grafana is the only query surface**, and its datasource is *not* hand-written (see Consequences).

## Considered Options

- **`vlagent` instead of Vector** (the VM-native collector, already a values block in the same chart). Rejected on a
  fact rather than a preference: Talos sends logs **only** as `json_lines` over TCP/UDP, and VictoriaLogs has no such
  receiver — its non-HTTP receivers are syslog and journald. A Vector-class collector is therefore *required* for the
  Talos phase, so starting on `vlagent` would mean either two write paths into one store forever (splitting the
  cross-source field model the aggregator exists to unify) or migrating Kubernetes collection later.
- **Loki.** Rejected: a second chart, a second query language and a second retention model for a store that would
  still sit next to VictoriaMetrics; the VM operator is already installed and Grafana already ships the
  `victoriametrics-logs-datasource` plugin. The reference repo's Vector transforms are written for Loki's structured
  metadata and would have to be rewritten anyway.
- **Agent straight into the store, aggregator later.** Rejected on ordering: the Talos phase is a
  Terraform-gated machine-config change (`mise run tf-apply`) where logs *must* land, and debugging a
  first-ever collector in that window is the worst possible sequencing. Proving the path now costs one pod.
- **HA store** (VLCluster, or a second VLSingle replica). Rejected: `truenas-iscsi-retain` is RWO iSCSI, the cluster
  is three Nodes, and losing logs is not a data-loss incident (see Consequences).
- **A ClusterIP as the Talos/router destination** (Talos documents this working under Cilium). Rejected: it is an
  *allocated* address that nothing in git declares, and a re-created Service silently stops every off-cluster source —
  the failure class ADR-0010 exists to close.
- **A hostNetwork receiver on `127.0.0.1`** (the shape Talos's own Filebeat/Fluent-bit examples use). Rejected: it
  buys an address that can never drift, at the cost of hostNetwork and of a second set of collector processes that
  duplicates the agent's job.

## Consequences

- **Enabling `vlsingle` is not purely additive**, and this is the part a future reader would otherwise not expect:
  the chart appends the VictoriaLogs datasource to the *same* ConfigMap that already carries the VictoriaMetrics and
  Alertmanager datasources (which is why a hand-written `grafana.datasources` block would be actively harmful — it
  would replace the working entries), adds the upstream VictoriaLogs dashboard and the `victorialogs`/`vlhealth`
  VMRules, and — because a VM *and* a VL read endpoint now both exist — rewires vmalert's datasource through an
  internal VMAuth the chart renders for exactly that purpose. The health alerting that arrives this way is about the
  *store* (memory, ingestion errors); it is not log-content alerting, which stays out of scope until a specific log
  line is worth waking someone for — the measurement at the end answers that question with *no*, and with the silence
  watch the answer implies (#107).
- **Losing logs is an accepted outcome**, and the two bounds are deliberate: the agent's 1GiB disk buffer covers a
  store or aggregator restart, and the store itself is one replica whose PVC carries `reclaimPolicy: Retain` — so
  deleting the PVC does **not** clean up; the ZVOL outlives it on TrueNAS. Logs are not a **Recovery point** (ADR-0013)
  and are not backed up.
- **The agent is not privileged.** `kubernetes_logs` needs read access to the pod log directory and nothing else;
  Talos has no SELinux to work around, and a per-Node privileged DaemonSet is a thing a future reader must be able to
  justify. It cannot: the reason it looks like that in the reference repo is sources we do not use.
- **The store is reachable only in-cluster.** The LAN-facing surface is the aggregator's *write-only* intake port, not
  the store and not the query path — exposing a collector front door is a smaller decision than exposing the thing
  that holds every log line.
- **The address is a name in every consumer.** `logs.example.com` is declared on the Service with `coredns.io/hostname`
  so the router's config holds a name, not an IP; the VIP itself is written down only in the pool file's ownership
  table (ADR-0010), which is also why this ADR does not repeat the address.
- **Renovate carries the version signal**: the chart arrives as an `OCIRepository` tag in `infrastructure/sources/`
  like every other infra chart, so the pin is visible in the Dependency Dashboard rather than aging silently
  (the failure ADR-0017 records).

## The deferred phases, and the contract they execute

Recorded now because each row was decided now; the mechanism column is the part that must not be rediscovered.

| phase | source | mechanism | why then, not now |
|---|---|---|---|
| **next: OpenWrt** | router `logd` syslog | `log_ip` → `logs.example.com`, `log_port` `6001`, `log_proto` udp or tcp (the intake listens on both) | a router change is manual and out-of-band, which is why the receiving side was finished first; `scripts/wizard-openwrt-log-intake.sh` walks it — pre-check, apply, prove the line landed, and how to undo |
| **next: OpenWrt proxy stack** — *superseded 2026-11-15, see the end addendum: nikki is gone, the engine is honk* | the `nikki` package's core log and app log (`/var/log/nikki/{app,core}.log`) | `log.mirror_to_syslog` (default off) runs two supervised `tail -F` followers that hand lines to the router's syslog under tags `nikki-core` / `nikki-app`; the router's remote syslog forwarder carries them in on the row above's channel — same intake, same field model | the router's syslog needed no code; this source needed a package change and a release through the feed, and it was found missing only after a proxy/DNS incident had nothing left to read back |
| **later: Talos service logs** | `machined`, kubelet, etcd, containerd | `machine.logging.destinations` (`json_lines` over UDP) → Log Intake, port `6003` | applies via `apply-config`, but it is a Talos machine-config change and deserves its own window |
| **later: Talos kernel logs** | `kmsg` | `talos.logging.kernel` in `machine.install.extraKernelArgs` → Log Intake, port `6002` | Talos documents that kernel command-line changes take effect **only on an upgrade**, not on `apply-config` — so this rides the already-planned Talos/Kubernetes upgrade that CNPG's ImageVolume extension and `truenas-csi` are also waiting on, and costs nothing extra there |

The Talos rows also fix an expectation: both destinations carry `msg`, `talos-level`, `talos-service` and `talos-time`,
so the aggregator normalizes Talos streams onto the same `msg` / `node` / `source_stream` shape as the Kubernetes
streams. Cross-source querying is the reason the aggregator exists at all.

## The second OpenWrt source: the router's proxy stack

The OpenWrt row above is the router's *syslog*, which is not everything the machine has to say. The proxy stack
(`nikki`) writes its lifecycle log and the proxy core's own log to two files under `/var/log` — on tmpfs, with a
scheduled in-place clear at 1 MB that at the measured rate erases each about every two days. Those files were the one
source on the router the syslog could not carry, and the 2026-09-11 host-DNS incident is why that mattered: the
evidence that would have explained a 68-minute `ContainerCreating` was in exactly this file, and by the time anyone
looked it was gone.

So the package gained one opt-in switch — `log.mirror_to_syslog`, **default off**, in its own log view, and recorded
as an ADR in that repository. With it on, two supervised followers read the files by name (so the in-place clear does
not end them) and hand each new line to the router's syslog under a distinct tag, `nikki-core` and `nikki-app`; the
router's existing remote forwarder carries them here. The followers read files rather than sitting in the proxy's
stdout path, deliberately: an inline pipe would let a dead syslog writer kill a Go program with SIGPIPE, turning a log
shipper's failure into a proxy outage. The files stay the source of truth and the package's log view is unchanged.

Two things about it are recorded here so a future reader does not have to rediscover them:

- **The field model is unchanged, and level stays a query-time concern.** Mirrored lines land on the same `msg` /
  `node` / `host` / `source_stream` / `app` shape as every other source — `source_stream=openwrt`, `app` from the tag,
  `msg` the raw line — which is what lets one query span a pod and the router that fed it. The tag is the whole of the
  contract: `nikki-core` and `nikki-app` are the cluster-side `app` values, so renaming one is a change in two
  repositories at once. The followers deliberately do **not** map the core's own `level=` onto the syslog priority:
  every mirrored line goes out at one priority, and the level the core printed stays inside the message. Honest
  mapping would cost a `fork` per line on the router to produce a field the message already carries, and this ADR
  already says level is a query-time concern.
- **The record inherits the remote forwarder's fragility.** That forwarder is a separate instance in
  `/etc/init.d/log` (`logread -f -h <hostname> -r <log_ip> <port>`) which, unlike the `logd` instance beside it,
  carries **no `respawn`** — the OpenWrt "remote logging stops after reboot" class of silent death. A supervised
  follower does not help: it hands lines to a syslog ring whose remote subscriber may already be gone. This is
  recorded, not fixed here; watching the ingestion path for silence is separate work, and once the measurement at the
  end showed silence is the *only* condition from this source worth waking someone for, it became its own ticket
  (#107).

The query that proves the source landed — LogsQL, in Grafana or against the store's `/select/logsql/query`
(`source_stream:openwrt` is the same stream the router's own syslog lands in, so the two can be queried together):

```
source_stream:openwrt AND app:nikki-core
```

Both files at once, and the level filter that the absent severity mapping leaves to query time:

```
source_stream:openwrt AND app:in(nikki-core,nikki-app) | stats by (app) count() as n
source_stream:openwrt AND app:nikki-core | extract "level=<lvl> " | filter lvl:error
```

## The measurement: the volume, the loss, the churn, and the two questions they settle

The proxy source's row above deferred two questions — whether the router should filter or cap its own log volume, and
whether any of its lines is worth waking someone for — and deferred them *to a measurement* rather than to taste,
because both candidates were close enough that preference would have decided them. This is that measurement, and the
two answers.

**The window.** Mirroring was switched on at 2026-10-14T01:20Z. The proxy source's own numbers come from the 4.5
hours that followed; the router's syslog stream as a whole (the same intake, the same `source_stream`) is quoted over
the 22 hours 2026-10-13T08:00Z–2026-10-14T06:00Z, which is the window with a full day's traffic in it.

**Lines per day per `app`.** The router's stream carried 43,424 lines in those 22 hours — ~47,400/day (the two
`nikki` rows only exist for the last 4.5 of those hours, which is why their per-day column says "see below"):

| `app` | lines in the window | per day | what it is |
|---|---|---|---|
| `tailscaled` | 34,167 | ~37,300 | 78% of the stream |
| `frpc` | 7,458 | ~8,100 | the tunnel's own chatter |
| `dropbear` | 548 | ~600 | ssh sessions |
| `hook` | 477 | — | one burst: the 00:00-local `acme renew` |
| `nikki-app` | 309 | see below | the proxy package's lifecycle log |
| `crond` | 276 | ~300 | |
| `nikki-core` | 77 | see below | the proxy core's own log |
| probe/selftest tags | 98 | — | #102/#103's own verification lines, not traffic |

`tailscaled`'s ~37k/day is not traffic either: ~90% of it is `magicsock … removing route` for a single peer plus the
rate-limiter notices that follow each one.

The two proxy apps need their own denominator, because they only exist inside the 4.5-hour window and are
restart-driven rather than traffic-driven: six core starts and five app starts in it, three of them inside the
#102/#103 test session, and 65 of the core's 75 timestamped lines and 128 of the app's 144 unique ones fall within 90
seconds of a start — ~11 core lines and ~26 app lines per start that reach the store. Deduplicated by (own timestamp,
text) the app log is 144
unique lines, still inflated by the follower's `tail -F -n 30` replay, which re-sends the previous 30 lines on every
start (60 duplicate lines in the window: the price of making sure the startup block lands at all, since the follower
attaches after the app has already written it). Outside those start blocks the core produced **7** lines in the whole
window, every one the same shape — `[Provider] 自建香港 pull error: 530`, a subscription refresh failing against a
self-hosted origin and retrying on a growing backoff — and the app log 16, fourteen of them a single pre-start block
(a start attempt that never reached its `[App] Start.` line) and two of them test artifacts.

So the package's own steady cost is one scheduled restart a day, ~37 lines. That steady figure is not the one that
matters, though: this source's volume is **incident-driven**. #101 measured the same core log at ~2,500 lines/day over
two days, 3,397 of them failures dialing a single endpoint. A quiet day is ~40 lines; a bad one is thousands. Against
~47,400/day for the router stream and ~3.2M/day for the store as a whole, the proxy source is **under 0.1% of the
store's ingest even on the two days #101 counted**.

Its window is also the short one, which is worth stating plainly: a longer one would move these absolute figures
without moving the conclusion, because the decisions below turn on orders of magnitude, not on the second digit.

**Loss.** Three checks, each with ground truth rather than a sample:

- The router's own ring buffer was dumped and diffed against the store over the ~113 minutes the ring holds (4,009
  ring lines against 4,003 stored). The only ring-only lines are six, all in the first second after the log service
  was restarted, one of them `logread`'s own `Failed to send log data … via udp`. Steady-state loss over that window:
  **zero**.
- A 200-line burst pushed through the router's syslog in one go: 200/200 arrived.
- One line a minute for 45 minutes, logged on the router and counted in the store: 45/45 arrived.

So the loss this source actually has is not transport loss but a **restart edge** — the ~1 second in which the
forwarder is reconnecting, costing a handful of lines and invisible to anyone not diffing the ring. That edge is
exactly what a silence watch would see, which is why the alerting answer below points at one.

One design gap looks like loss and is not: the core follower uses `tail -F -n 0`, so the core's config-test block
(~5 lines, written before the follower attaches) is never mirrored. The startup story is carried by the *app* log
instead, which is why that follower uses `-n 30`; the split is deliberate.

**Ring churn.** `log_size` is 1024 KiB. Measured ingress is 55,039 bytes / 10 min — ~5.5 KB/min, ~355 lines / 10 min
— so the 1 MiB ring **wraps every ~3.2 hours**. The forwarder keeps up with the ring rather than falling behind it
(no loss across the window above; a 200-line burst arrived whole; and a line logged on the router is queryable in the
store 1.5–3 s later, measured over three markers), so a wrap only matters if it stalls — and that 3.2-hour interval
is the window in which a stalled forwarder is still fully recoverable. The ring's ingress (~51k lines/day) agrees with
the store's 47.4k/day to within the difference between a daytime sample and a 22-hour window.

**Retention.** The store keeps 14 days on a 25 GiB volume and is nowhere near either bound. It holds 4,125,563 rows
over the full 14 days in ~119 MB on disk (~29 bytes/row after compression) — but that history is not a rate: pod logs
only started flowing on 2026-10-13, and the thirteen days before it averaged 31k–122k rows/day against the last day's
~3.2M. The rate the bound is measured against is therefore the current one, and it projects to ~1.3 GB over 14 days —
about 5% of the volume. The router's whole stream is ~1.5% of those rows and the proxy source under 0.1%. Nothing
here threatens retention, and pod logs would reach the 14-day bound long before the router's.

### Decision: no router-side filter, and no volume cap

The numbers make this one-sided. Capping the proxy source would save ~40 lines on a quiet day and a few thousand on
an incident day, out of ~3.2M: nothing measurable in the store, and nothing at all at the ring, which is the only
place the router's volume has a real cost.

It would also destroy the thing the ingestion path exists for. #101's evidence was 3,397 failures dialing one endpoint
and 164 fallback-group events inside two days — for this source the *volume is the signal*, and a filter that keeps
the stream comfortable keeps it comfortable precisely during the incident it was built to record.

The number to watch instead is the ring's wrap interval, because that is the router-side budget that can actually run
out. At the measured 5.5 KB/min it is ~3.2 hours. **Tripwire:** if a source ever pushes it below ~1 hour — a
threshold chosen so a stalled forwarder still has an hour of slack before the ring eats the evidence, not a measured
boundary — cap *that* source (`tailscaled` is 78% of the stream and the obvious candidate), never the proxy logs.
Nothing else here justifies a cap.

### Decision: no log-content alert

The bar this ADR set is "a specific log line is worth waking someone for". Measured against it, the only recurring
error line in the window is `[Provider] 自建香港 pull error: 530` (17 occurrences, plus five of its startup sibling
`initial proxy provider … error: 530`), and it fails the bar for a reason worth writing down: the proxy keeps working
from its cached node list, so the line is not an outage — and because it repeats every few minutes for as long as the
origin is broken, a line-match alert on it would page continuously for a non-outage, which is the opposite of what
the bar asks for. If that condition is ever wanted, the right instrument is a staleness threshold ("no successful
provider refresh in N hours"), which is metric-shaped, not a line match. It is not built here.

What *is* worth waking someone for is the condition the measurement found nothing watching: **silence**. The
forwarder has no `respawn`, the restart edge above dropped six lines with nothing to show for it, and from the
cluster "the router is quiet" and "the router's log path is dead" are the same observation. That is not log-content
alerting, so it is filed as its own ticket (#107) rather than folded in here.

### The silence watch, and the mechanism it landed on

#107 was that paragraph's follow-up, and it is built: `VMRule/router-log-freshness` fires when
`source_stream:openwrt` has carried no line for 10 minutes. Three things about it belong in this record rather than
only in the rule's own header, because they are decisions about the ingestion path and not about one rule:

- **The threshold is measured, and it is the measurement's number.** Over the 18 hours ending 2026-10-14T07:23Z the
  stream carried 38,977 lines (~33/min) and the longest gap between two consecutive lines was **14 seconds** (median
  gap: under a second). Ten minutes is therefore ~43× the worst gap the healthy stream has ever shown, and it sits
  comfortably inside the ring's ~3.2-hour wrap — which is the property that matters, because a gap noticed while the
  ring still holds it is a gap whose evidence can still be read back.
- **The mechanism is vmalert's VictoriaLogs datasource, not a CronJob probe.** #107 offered both shapes. vmalert
  v1.147.0 — the version this chart pins — evaluates `type: vlogs` groups, whose `expr` is LogsQL and which fire when
  the query returns a row; and the internal VMAuth this ADR already had the chart render for the *store*
  (`/select/logsql/.*` → VLSingle, everything else → VMSingle) turns out to be, path for path, the routing
  VictoriaMetrics documents for one vmalert serving both datasources at once. The watch therefore costs one VMRule:
  no new component, image, script or metric — and, unlike a probe, nothing new to keep alive, which matters here
  precisely because the failure this watch exists to catch is a silent death of exactly that kind.
- **It covers the whole path by construction, which is the point of a freshness rule.** The expr reads the store, so
  the ring, the forwarder, the intake, the aggregator and the store are one signal, and the alert deliberately does
  not name which hop died. The forwarder's missing `respawn` is still not fixed — that is a router-side init change
  in another repository, so recovery stays manual (`/etc/init.d/log restart` on the router) and this ticket is only
  that the operator *learns* it fired. The alert was proven that way end to end: the forwarder was killed on the
  router, the last line in the store was 07:27:12Z, the alert went active at 07:38:00Z and was mailed at 07:38:54Z,
  and after `/etc/init.d/log restart` a line landed at 07:40:17Z and the alert cleared by itself at 07:41:54Z.

## Addendum (2026-11-13): the version signal claimed above did not exist until #232

The "Renovate carries the version signal" bullet was aspirational when it was written. The chart's
`ref.tag` in `infrastructure/sources/vector.yaml` was read by nothing: Renovate's `flux` manager — the
only stock parser of Flux manifests — defaults its patterns to `gotk-components.y(a)ml`, and
`renovate.json5` never listed these files, so Dependency Dashboard #18 carried **zero** chart
dependencies of any datasource. An `OCIRepository` pin outside that one file name is invisible, and
"declared like every other infra chart" therefore meant "silent like every other infra chart".

The claim became true on 2026-11-13, when #232 added the patterns: `0.59.0 → 0.61.0` now reports as a
pending update, riding the `0.x minor/patch` group. Nothing about the ingestion path changed — only the
thing that watches the pin.

## Addendum (2026-11-15): the proxy stack is honk now — the source arrives with no router-side log code

The router's proxy engine was replaced twice after this record settled: the `nikki` package left the machine
entirely (uninstalled, `/var/log/nikki` gone, last `nikki-core` row 2026-11-12T18:21Z), a bare mihomo ran under
its own procd service for about two days (`app:mihomo`, 2026-11-12T02:04Z → 11-14T03:32Z), and **honk** — the
eBPF engine the `honk-router-eval` repository evaluated and configured — has held the post since 2026-11-14T02:10Z.

The mechanism this record's second-source section describes — the package switch, the two supervised followers,
the file pair on tmpfs, the `nikki-core`/`nikki-app` tags — is retired wholesale, and nothing replaces it because
nothing is needed: honk's init hands procd `stdout`/`stderr`, and a procd service's stdout *is* the router's syslog.
The core's log rides the same `logd` ring and the same remote forwarder as every other router process, arrives as
`app:honk-core` on the unchanged field model, and the aggregator needed no edit. The one thing the follower design
was protecting against — a log shipper's failure killing the program — is procd's problem now, and procd respawns.

The bare-mihomo interlude earns its line in the volume story: at `log-level: warning` it still logged every failed
dial, and two days of refused BT dials through the port-whitelist rules produced **11.46M rows** (6.0M / 3.2M /
2.2M per day) — more than the rest of the store combined. That firehose was the incident the switch ended, not a
steady state to budget against; it is also why the ring-wrap number below moved.

honk itself, measured over 2026-11-14T06:00Z–11-15T06:00Z: **954 lines**. A quiet hour carries 29–52 — health
revive/dead `INFO`, DNS-forward `SERVFAIL` `WARN`, sole-leaf fallback `WARN` — three flap hours carried 119/188/133,
and eight hours carried nothing at all because everything stayed healthy. Same shape as the nikki era, one order up:
under 0.1% of store ingest, incident-driven, and the no-filter decision above applies to it unchanged.

The query contract is now `source_stream:openwrt AND app:honk-core`; while 14-day retention still holds the old tags,
`app:in(honk-core,nikki-core,nikki-app,mihomo)` spans the whole era. Level stays a query-time concern exactly as
before — procd hands logd every line at one priority, and the `RUST_LOG` token stays inside `msg`
(`| extract " <lvl> <mod>::"`). One caveat the tags never had: honk's in-message timestamps do not track UTC on
this box, so `_time` — the logd arrival time — is the authoritative clock for every query.

The silence watch needed nothing: the stream gained a source and lost none, so `router-log-freshness` covers the
new engine by construction, and the whole stream is quieter post-mihomo — the ring that wrapped every ~3.2h in the
October measurement now holds more than seventeen hours, so the tripwire concern loosened rather than tightened.

Recorded as a candidate, deliberately **not** as a table row: honk ships a native DNS-audit stream
(`syslog_dns_enabled` + `syslog_addr`, RFC 5424 over TCP with a JSON body, optional `@cee:` prefix) that would land
per-client DNS outcomes at the Log Intake under its own app name. It is the instrument the 2026-09-11 incident never
had; wiring it means VRL for the JSON body and a field-model decision, and every one of those fields costs a restart.
It is written down here so it resurfaces as a candidate, not as a surprise.

And one thread this closes elsewhere: the port-whitelist mirror ADR-0024 and ADR-0025 deferred until "nikki is
replaced by a bare mihomo core" exists now as honk routing — `/etc/honk/config.dae`, `l4proto(tcp) &&
!dport(...) -> direct` — and those records say so as of today.
