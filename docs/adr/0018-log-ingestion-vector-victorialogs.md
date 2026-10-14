# Logs are one ingestion path (Vector) into a single-replica VictoriaLogs

Status: Accepted (2026-10-13); amended (2026-10-14) when the OpenWrt phase turned out to carry a second source — the
router's proxy stack, whose row and query contract are below. It records the third observability leg (CONTEXT.md
**Logs**) together with the **contract the deferred phases execute** — the Kubernetes path lands now, the OpenWrt and
Talos sources ride later — so that those phases are *executed* rather than redesigned.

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
  line is worth waking someone for.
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
| **next: OpenWrt proxy stack** | the `nikki` package's core log and app log (`/var/log/nikki/{app,core}.log`) | `log.mirror_to_syslog` (default off) runs two supervised `tail -F` followers that hand lines to the router's syslog under tags `nikki-core` / `nikki-app`; the router's remote syslog forwarder carries them in on the row above's channel — same intake, same field model | the router's syslog needed no code; this source needed a package change and a release through the feed, and it was found missing only after a proxy/DNS incident had nothing left to read back |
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
  recorded, not fixed here; watching the pipeline for silence is separate work.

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
