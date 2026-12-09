# Requests are measurements: one `poolDefaults` map, three overrides, and the limit trap

Status: Accepted (2026-12-09). Issue #618. It reads [ADR-0062](0062-an-app-off-app-template-and-a-public-webhook.md)
(the app this is about, and the file whose rule it reverses), and it defines the vocabulary the
whole change leans on: **Right-size pass** and **Survivable budget** in `CONTEXT.md`.

## The problem

`KubeCPUOvercommit` had been firing continuously since 2026-12-08 17:00 with the alarm's own
expression: `sum(requests) − (sum(allocatable) − max(allocatable))` = **1.96 cores** over. Three
nodes of 3.95 allocatable give a 7.90-core **Survivable budget** against 9.86 cores of requests.
Nothing had grown in seven days — the requests were simply not measurements.

`apps/agent-swarm` was the largest single block and the least measured. It was deployed at the
chart's defaults on purpose ("the roster is the chart's default"): 10 workers at 250m/512Mi, the
lead at 500m/1Gi, the API at 250m/512Mi — 3.26 cores and 7.03 GiB of requests for pods whose
harness process only exists while a task is running.

Measured 2026-12-09 (`Right-size pass`, 28 h of series — see the sample debt below):

| | request | 28 h p99 | ratio |
| --- | --- | --- | --- |
| worker CPU (each of 10) | 250m | 54–142m | 1.8–4.6× |
| lead CPU | 500m | 68m | 7.4× |
| API CPU | 250m | 123m | 2.0× |
| worker memory | 512Mi | 137–243Mi | 2.1–3.7× |
| lead memory | 1Gi | 262Mi | 3.9× |
| **API memory** | **512Mi** | **489Mi (max 523)** | **under** |

Two facts in that table decided the shape of the fix. The API was **under**-requested, so a pass
that only lowers is not a pass. And worker CPU **max** over the same window is 314m — above the old
250m request — so the app does burst past p99; requests are a scheduling share here, not a ceiling,
and that is why the limits below are untouched.

## The decision

1. **`poolDefaults.resources` carries one map for all ten worker pools**: `170m / 288Mi`, the
   maximum of each pool's own p99 × 1.15 (ux-principles 141.6m CPU, coder 243Mi memory) rounded to
   10m / 8Mi. Limits keep the chart's `4Gi`.
2. **Three pools override downward** — `forward-deployed-engineer`, `researcher`, `tester` at
   `70m / 176Mi` — the only pools measurably cheaper than the uniform value.
3. **`pools.lead.resources` exists because it must.** Rendered the chart: `poolDefaults` does not
   reach the lead, which carries a hard-coded `500m / 1Gi`. `80m / 304Mi` is that override.
4. **`api.resources` goes UP to `150m / 576Mi`** (p99 489Mi × 1.15 = 562Mi). A right-size pass
   that cannot move a number up is a cost cut wearing its clothes.
5. **`limits` are not touched anywhere.** They set the OOMKill/throttle line; requests set
   scheduling. Moving both at once is what makes a change unattributable, and the chart's 4Gi
   ceiling against a 319Mi observed peak is a separate, riskier decision nobody asked for.

**Every per-pool override restates `limits`**, and that is not style. Rendered the chart both
ways before committing: a `pools.<name>.resources` block containing only `requests` renders **no
limits at all** — the pool silently loses its 4Gi memory ceiling — while omitting `limits` from
`poolDefaults` inherits the chart's 4Gi fine. A three-line override that quietly removes an
OOMKill guard is the kind of thing a future reader would never suspect from the diff.

## The reversal, recorded because it looks like drift

`apps/agent-swarm/helmrelease.yaml` carried a rule: *"Restating eleven pools here would duplicate
the chart and drift on the first bump."* This change puts resources in that file anyway. What
changed is a measurement, not a preference: the pools turn out to differ by 2.6× (fde 54m/140Mi p99
against coder 107m/243Mi), and because `poolDefaults` is a single map that covers ten of them, the
complete expression is **one map plus three blocks** — not eleven. The drift risk the old rule
priced is real but was priced against the wrong shape; three blocks to keep in step with the chart
is a cost worth paying for 1.1 cores and 2.5 GiB.

## The sample debt (deliberate)

The swarm's first metric sample is 2026-12-08 18:00, so this pass ran on **28 h, not 7 days**. The
`Right-size pass` definition requires a 7-day window, which means these numbers are a labelled
estimate rather than a measurement, and the revisit is a checklist item in #618 for after
2026-12-15 18:00. The likely direction is UP: the 314m max above the old 250m request says a task
burst already exceeded what was reserved.

## Cluster-wide effect (and the alert that stays off)

Same pass, same window, proposed for the other over-requested workloads (`lanraragi` 200m → 20m,
`truenas-csi` node driver 100m → 10m, the envoy data plane 100m → 20m, plus cloudflared / lancache /
cfsolve / oh-my-mdc / openlist / neokikoeru). Measured before and after, by the alerts' own
expressions:

| | before | after (projected — re-read it once Flux applies) | Survivable budget | verdict |
| --- | --- | --- | --- | --- |
| CPU requests | 9.86 cores | **6.92 cores** | 7.90 | inside, +0.98 |
| memory requests | 28.47 GiB | **25.10 GiB** | 22.00 | **3.10 GiB over** |

So `KubeCPUOvercommit` clears with margin, and `KubeMemoryOvercommit` **stays disabled** — this
change frees 3.38 GiB of requests, moving the gap from 6.47 GiB to 3.10 GiB, nowhere near the bar it failed in ADR-0036's
arithmetic. Three workloads are knowingly left non-measured and are recorded as debt in #618
rather than "fixed": `lanraragi` memory (384Mi against a 752Mi working-set p99), `grafana` memory
(512Mi against 755Mi), and `lancache` memory (512Mi is a configured 500m shared-memory index, not a
ceiling — its p99 of 45Mi says "no traffic this week", not "it doesn't need the zone").

## Alternatives rejected

- **Right-size agent-swarm alone.** The gap closes to a 0.03-core margin: the alert disappears and
  returns on the next pod scheduled anywhere. An alarm cleared by rounding is worse than one
  honestly over.
- **Leave the chart defaults and disable `KubeCPUOvercommit`** the way `KubeMemoryOvercommit` was
  disabled. That would have been the same move on a different fact: memory had no room to give,
  CPU had 2.95 cores of it sitting in numbers nobody believed.
- **Eleven per-pool blocks.** Most faithful to the measurements and 0.4 cores better; eleven
  copies to keep in step with a chart whose defaults move on its own schedule.
- **Lower the 4Gi memory limits at the same time.** Turns a scheduling error into an OOMKill, on
  pods whose peak (319Mi) already sits above their p99 (243Mi).
- **Size memory from `container_memory_usage_bytes`.** It counts reclaimable page cache
  (lanraragi reads 1267Mi there, 752Mi on working set, 636Mi rss) and would have kept every request
  inflated by the same factor that made the pass necessary.
