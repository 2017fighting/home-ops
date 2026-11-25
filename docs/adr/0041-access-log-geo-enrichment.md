# Access logs are enriched at write time, in the aggregator

Status: Accepted (2026-11-24).

The Logs leg (ADR-0018) already carried the Envoy data plane's access records — ADR-0030 D8 kept them flowing as
pod logs — but as an unparsed JSON blob inside `msg`: a query could find a line, not answer "which service, which
country, which status". This record adds the fourth stream and the one decision that shapes everything downstream:
**the aggregator parses and enriches; the store and the dashboard only query.**

- **`source_stream=envoy-access`** is a FORK, not a move. A `route` transform after `normalize` copies every line
  whose pod is labeled `app=envoy` and whose message starts with `{` into a second transform; the original keeps
  flowing into the kubernetes stream untouched. Rationale: half the apps in the cluster log JSON too (the label
  guards the fork), nothing that reads pod logs today changes, and a bad transform can be deleted without touching
  the ingestion path. The cost is dual storage of the access lines — measured ~13k lines/day, noise against the
  store's 3M/day.
- **GeoIP/ASN at write time, because VictoriaLogs OSS has no query-time geoip** (that is Enterprise). Two
  `enrichment_tables`, both `type: geoip`: Vector's geoip table reads the database's own declared type and handles
  `GeoLite2-City` AND `GeoLite2-ASN` (the `DatabaseKind` list in `enrichment_tables/geoip.rs`), returning FLAT
  fields (`country_code`, `city_name`, `latitude`, `longitude`, `autonomous_system_number`) — the nested
  `city.country.iso_code` spelling is the mmdb-table's raw record and returns nothing on a geoip table.
- **Private ranges are classified, not looked up.** `network` = lan (`192.168.9.0/24`) / cluster (`10.244.0.0/16`,
  the pod CIDR — the Cloudflare connector's pod lands here too) / vpn (`100.64.0.0/10`, Tailscale) / internet
  (everything else, the only geolocated class). A LAN client is a LAN client wherever MaxMind thinks its ISP sits.
  The dashboard's `network` variable defaults to internet+lan+vpn — cluster-internal callbacks (grafana→authelia
  OIDC) stay queryable by switching the variable, per the operator's ask.
- **`service` is the first DNS label of `:authority`** — the App Registry's app name, so the dashboard's service
  filter reads like the app list. A bare-IP authority (scanners on the Edge VIP) becomes its own row instead of
  vanishing.
- **The databases live in an emptyDir, populated by a geoipupdate sidecar** (initContainer for the first pull —
  Vector REFUSES TO START when an enrichment table file is missing, so without the init the pod CrashLoops until the
  sidecar's first download completes). License key is SOPS
  (`infrastructure/vector/geoipupdate-account.sops.yaml`). The GeoLite2 EULA forbids committing the files
  themselves; each pod downloads its own copy. Refresh is geoipupdate's 24h loop; Vector picks the new file up via
  `--watch-config`, which since v0.50 watches enrichment table files (vectordotdev/vector#23442) — no restart, no
  signal.
- **The dashboard is hand-written, not vendored** (`infrastructure/monitoring/dashboards/envoy-access.json`):
  geomap + country table + status-code trend + service filter (the asked-for four), plus ASN/IP/path/UA tops, p95
  latency, and a raw-log panel that respects the same filters. No upstream dashboard exists for this schema (the
  closest, grafana.com #24774, is nginx+VLogs with different fields); the datasource is the chart-generated
  `VictoriaLogs` uid. Time bucketing is LogsQL `stats by (status, _time:$__interval_ms ms)`; the plugin (≥ v0.30,
  chart 0.99.0 ships v1.54.0-compatible) supports `statsRange` queryType and fieldValue template variables.
- **No backfill.** The 14 days of unparsed history stay as they are (queryable as raw JSON); the dashboard fills
  from deployment forward.

## Addendum 2026-11-25 — per-visitor drill-down and region

- **`geo_region` / `geo_region_code`** join the geo fields: MaxMind's most specific subdivision (`region_name` /
  `region_code` — the province for CN, the state for US). The City database already carried them; only the
  transform did not lift them. Named for the data source's neutral word, not "province". Same no-backfill rule: the
  records written before this have no region and group under an empty one.
- **A `client_ip` variable narrows every panel to one visitor**, and the Top-IP table's `client_ip` cell is a data
  link that sets it. LAN/VPN/cluster addresses are not offered in the variable — the question it answers is "who is
  this stranger", and the private ranges are already classified by name.
- **A `country` variable feeds only the region table.** The country table stays whole so it remains the place to
  read "where from"; drilling to the province is a second table, not a filter on the first.
- **A visitor profile table** (origin / ASN / first seen / last seen / request, service, path and 5xx counts) sits at
  the head of the Trends row; with no IP selected it shows the busiest one, which is the honest fallback — an "All"
  profile would merge every address into one meaningless row.

## Considered Options

- **Query-time enrichment** — impossible on OSS VictoriaLogs (the `geoip()` LogsQL function is Enterprise-only);
  a Grafana-side transformation would re-run per panel per refresh with no caching.
- **A second collector for access logs** (e.g. OTel) — a second ingestion path beside the one ADR-0018 exists to
  unify; the aggregator is the single place field models live.
- **Routing Envoy access logs to a dedicated sink/port** (EnvoyGateway `telemetry.accessLog`) — would bypass the
  agent→aggregator path and fork the delivery mechanism; stdout through the existing path is already flowing and
  needs zero new moving parts at the edge.
- **DB-IP Lite (no key)** — workable, but GeoLite2 is the path Vector's docs assume, updates weekly (DB-IP monthly),
  and the SOPS key follows the repo's existing pattern (PVE token, ghcr node credential).
