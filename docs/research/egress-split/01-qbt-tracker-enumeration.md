---
title: qBittorrent 运行态里的 tracker announce endpoint 枚举 —— 给 mihomo 直连规则集取材
date: 2026-11-06
scope: apps/qbittorrent-private（ns qbittorrent-private、deploy/qbittorrent、容器 app、hostNetwork、配置 hostPath /var/qbittorrent-private）；qBittorrent WebUI API v2.15.1；resume data 存储（SQLite vs BT_backup）
sample: /root/clone/qBittorrent 工作树 HEAD = release-5.3.0beta1-51-g8182ae071（5.2 行号另用 tag release-5.2.0 取）；线上 v5.2.0（`app/version` → `v5.2.0`，`app/webapiVersion` → `2.15.1`），探测时刻 2026-11-06
status: 研究（只读 + kubectl exec），未改动任何配置、未触发任何 announce
---

# 结论（先看这里）

**0. 一句话：一次 `GET /api/v2/sync/maindata` 就够。** 返回体里的 `.trackers` 是一个
`{tracker_url: [infohash, ...]}` 字典，覆盖**所有**种子**所有** tier 的 announce URL。线上实测：
**1861 条 URL / 62 个 host / 这个字典本身只有 633 KB**。不需要按 hash 逐条调 API，也不需要读磁盘。

**1. `torrents/info` 的 `tracker` 字段是 libtorrent 的「当前正在用的那一个」，必然漏。**
`TorrentImpl::currentTracker()` 先返回 `m_nativeStatus.current_tracker`，为空才退化成
`m_trackerEntryStatuses.constFirst().url`（`release-5.2.0:src/base/bittorrent/torrentimpl.cpp:486-497`），
序列化进 `tracker` 字段（`release-5.2.0:src/webui/api/serialize/serialize_torrent.cpp:154`）。
实测：`tracker` 只有 **1478** 个 distinct 值，而实际 URL 集合是 **1861** —— 少 20.6%；
根因是有 **1577 / 6928 个种子挂了 >1 个 tracker**（最多 20 个）。**不能拿它当枚举源**（可以作为
「这个种子现在到底在用谁」的辅助信号）。

**2. 拿全的四种取法，成本差一个量级，`sync/maindata` 最省：**

| 方式 | 一次拿全? | 实测返回体 | 实测耗时 | 备注 |
|---|---|---|---|---|
| `GET /api/v2/sync/maindata` | **是** | 16,137,391 B（`.trackers` 占 633 KB） | 2.75 s | 首选；`trackers` 是 url→hashes 字典 |
| `GET /api/v2/torrents/info?includeTrackers=true` | **是** | 51,875,515 B | 10.2 s | 每种子多出 `trackers[]`（url+tier+**状态**） |
| `GET /api/v2/torrents/info`（裸） | 否（只有 1 个） | 14,944,123 B | 3.2 s | 只有 `tracker` + `trackers_count` |
| `GET /api/v2/torrents/trackers?hash=…` × N | 是 | ~6.1 KB/次 | ~10.4 ms/次 | 6928 次 ≈ 72 s / ≈ 42 MB，**纯浪费** |

**3. 磁盘那条路在本实例上是错的：真身是 SQLite，不是 `.fastresume`。**
`qBittorrent.conf` 有 `Session\ResumeDataStorageType=SQLite`（线上 `/config/qBittorrent/qBittorrent.conf:58`），
所以 live resume data 在 `/config/qBittorrent/torrents.db`（1.11 GB + 1.01 GB WAL，6928 行）。
`BT_backup/` 确实存在（5290 个 `.fastresume` + 5290 个 `.torrent`，863 MB），但**是迁移前的历史快照**：
全部 mtime 停在 2025-08（5289 个；另有 1 个 2025-02），随机抽 200 个 hash 只有 **77** 个还在会话里（**61.5% 已失效**）。
它内部的 bencode 结构倒是标准的（`trackers` = tier 的列表的列表），下面 §3 有解码实证 ——
但**不要**用它枚举。

**4. 从 URL 到规则要处理的特例（用实测数据回答）：**

- **IP 字面量 announce：当前 0 条。** 1861 条 URL 全部是域名（含 `tracker.ipv6tracker.org` 这种
  名字里有 ipv6 但仍是域名的）。所以 ipcidr 规则集**可以合法地是空集**，但生成器必须留这条分支
  （`http://1.2.3.4:2710/announce` 这类只在老式/自建 tracker 上出现）。
- **非常规端口：20/1861 条 URL 带显式端口**（80×7、6969×6、2710×2、1337×2、443、11450、451）。
  全是「公共 tracker 附加列表」那批。mihomo 的 `DOMAIN`/`DOMAIN-SUFFIX` 不匹配端口，
  **端口对规则集无影响**（只影响你想不想用它做 DST-PORT 细化）。
- **`udp://` tracker：7 条**（opentrackr / demonii / stealth.si / exodus / torrent.eu.org /
  skyts / explodie），端口 80/451/1337/6969。**这 7 个 host 的 UDP 流量能否被 DOMAIN 规则命中，
  取决于 mihomo 是否看得见这次 DNS**（UDP 载荷里没有域名可嗅探）→ 见「需实测」第 1 条。
  保守做法：对 `udp://` 的 host 额外吐一份 ipcidr（解析时刻取），或干脆不代理这几个公共 tracker。
- **passkey 只能丢：URL 里 42 个不同 passkey（`?passkey=` / `?secure=` / `/8d079574…` 路径式都有），
  1861 条 URL → 62 个 host**（1805/1861 条 URL 只被 1 个种子使用，passkey 基本是按种子一发的）。
  规则只能到 host。passkey 轮换不影响规则集，**换域名才会**。
- **同一个 host 既做站又做 tracker：25/62 个 host 是这种形态**（5 个 `www.*` + 20 个 apex 域名，
  其余 37 个是 `tracker.`/`t.`/`pt.`/`tra1.` 这类专用子域）。实证 3 个：`https://www.htpt.cc/`、
  `https://www.uhddolby.com/`、`https://zmpt.cc/` 都 302 → `https://<同一 host>/login.php`
  （`server: cloudflare`）。含义：**这条规则会同时放行 bt 站点的网页访问**，写规则时要知道这一点，
  不要指望用 `+.example.com` 这种粗粒度再收窄。
- **Cloudflare 托管：39/62 个 host（其所有 A 记录都在 AS13335），占 89.4% 的 tracker entry
  （8339/9323）**。剩下 23 个里 13 个是「公共 tracker 附加列表」那批（其中 11 个域名解析到**同一个**
  Google Cloud IP `34.66.57.33`，见 §4.6）。CF 托管的必然只能走域名（IP 是 anycast 且会漂）。

**5. 「新增且未覆盖的 tracker」的审计信号只能从 API 取，日志这条路是死的。**
`FileLogger\Enabled=false`（线上 `qBittorrent.conf:6`），最新日志文件停在 2026-07-14，
容器 stdout 里 grep `tracker` = **0** 行 —— 所以「announce 失败日志」不存在。
可用信号是两个 API 视图 + 本地快照差集：`sync/maindata` 的 `trackers` / `trackers_removed`
（增量槽位，见 §5.4）、以及 `includeTrackers` 里 entry 级 `status`（1 NotContacted / 2 Working /
4 NotWorking / 5 TrackerError，`src/base/bittorrent/trackerentrystatus.h:36-42`）。

**6. 认证：cronjob 想取数，只有两条路。** 线上 `WebUI\LocalHostAuth=false`（`conf:125`）⇒
**从 127.0.0.1 发起的请求完全免认证**（实测 `curl http://127.0.0.1:8082/api/v2/app/version` → 200，
无 cookie）。所以要么在 qbt 的 netns 里取（`kubectl exec`），要么配一个 WebUI API key
（5.2 支持 `Authorization: Bearer`，`release-5.2.0:src/webui/webapplication.cpp:656`，但线上
**没设** `WebUI/APIKey`）。集群里另一个 pod 用自己的 pod IP 访问会 401（`WebUI\AuthSubnetWhitelist`
只放了 `192.168.9.1/32`、`.209`、`.210`、`.212`，`conf:114-115`；这条 401 未实测，见「需实测」第 2 条）。

**7. 顺带纠一个数：线上现在不是 ~10.6k 个种子，是 6928 个。** `apps/qbittorrent-private/helmrelease.yaml`
的注释（「loading ~10.6k torrents」）是历史值。所有「10.6k 规模」的外推见 §2.3。

---

# 逐条证据

## §1 `tracker` 字段到底是什么

### 1.1 源码（5.2.0 行号）

```cpp
// release-5.2.0:src/base/bittorrent/torrentimpl.cpp:486
QString TorrentImpl::currentTracker() const
{
    if (!m_nativeStatus.current_tracker.empty())
        return QString::fromStdString(m_nativeStatus.current_tracker);   // libtorrent 当前用的那个

    if (!m_trackerEntryStatuses.isEmpty())
        return m_trackerEntryStatuses.constFirst().url;                  // 退化成第一条

    return {};
}
```

`current_tracker` 由 libtorrent 维护（最近一次成功 announce 的 URL；多 tier 时是当前 tier 里那个），
所以它**既不是「第一个 tier」，也不保证是稳的** —— 随 announce 轮转而变。序列化位置：
`release-5.2.0:src/webui/api/serialize/serialize_torrent.cpp:154`
`{KEY_TORRENT_TRACKER, torrent.currentTracker()}`，旁边 `:155` 还有
`{KEY_TORRENT_TRACKERS_COUNT, torrent.trackers().size()}` —— **后者才是条目总数**，
实测它和 `includeTrackers` 数组长度逐种子相等（总和 9323 = 9323）。

### 1.2 实测：这个字段漏了多少

```bash
kubectl -n qbittorrent-private exec deploy/qbittorrent -c app -- sh -c '
  curl -s http://127.0.0.1:8082/api/v2/torrents/info -o /tmp/ti.json
  curl -s "http://127.0.0.1:8082/api/v2/torrents/info?includeTrackers=true" -o /tmp/tit.json
  jq -r ".[].tracker" /tmp/ti.json | sort -u | wc -l            # 1478
  jq -r ".[].trackers[]?.url" /tmp/tit.json | sort -u | wc -l   # 1861
'
```

| 观测 | 值 |
|---|---|
| 种子数（`jq length /tmp/ti.json`） | **6928** |
| `tracker` 字段 distinct 值 | **1478** |
| 实际 tracker URL distinct（`trackers[].url`） | **1861** |
| tracker 条目总数（`sum(trackers_count)` = `sum(len(trackers))`） | **9323** |
| 有 >1 个 tracker 的种子 | **1577**（1 个:5351、2 个:1014、3 个:548、20 个:15） |
| `tracker` 值里**不在** `trackers[]` 里的 | **0**（子集关系成立，只是不完整） |
| `tracker` 为空的种子 | 0 |

所以：`tracker` 可以当「当前活跃 tracker」的可信信号（1478 个值全部落在全量集合内，无脏值），
但**枚举必须用 `includeTrackers` / `sync/maindata`**。

## §2 一次请求拿全 10.6k（实测 6928）个种子的 announce URL

### 2.1 `includeTrackers=true`：官方给的开关

`release-5.2.0:src/webui/api/torrentscontroller.cpp:593` 文档注释
`includeTrackers (bool): include trackers in list output`；`:610` 解析；
`:631-632` `serializedTorrent.insert(KEY_PROP_TRACKERS, getTrackers(torrent))`。
`getTrackers()`（同文件 `:296-334`）给每个 tracker 条目：`url`、`tier`、`isUpdating`、`status`、
`msg`、`num_peers/seeds/leeches/downloaded`、`next_announce`、`min_announce`，外加
`endpoints[]`（每个**本地源地址**一条，见 §2.4）。

```bash
$ curl -s "http://127.0.0.1:8082/api/v2/torrents/info?includeTrackers=true" -o /tmp/tit.json
$ wc -c < /tmp/tit.json ; jq length /tmp/tit.json
51875515
6928          # real 10.166s
$ jq -r ".[].trackers[]?.url" /tmp/tit.json | sort -u | wc -l
1861
$ jq '[.[].trackers[]?] | length' /tmp/tit.json
9323
```

分页也支持（`limit`/`offset`），`?includeTrackers=true&limit=100&offset=6900` → 28 条（6928-6900），
1000 条一块 = 7.5 MB / 3.68 s。**但分块反而更慢**（每次都要重新序列化全部种子），只在内存吃紧时用。

### 2.2 `sync/maindata` 的 `trackers` 字典：这是最省的一手

`src/webui/api/synccontroller.cpp`（HEAD 行号 `:124`、`:785-793`，5.2.0 对应 `:119`、`:605-610`）
把 `m_knownTrackers`（`{url: {torrentID...}}`）整块塞进返回体：

```bash
$ time curl -s "http://127.0.0.1:8082/api/v2/sync/maindata" -o /tmp/md.json
real 0m 2.75s
$ wc -c < /tmp/md.json            → 16137391
$ jq '.trackers | length' /tmp/md.json   → 1861
$ jq -c '.trackers' /tmp/md.json | wc -c → 633281        # 只有 633 KB，占全响应 4%
$ jq -c '.torrents' /tmp/md.json | wc -c → 15497607      # 96% 是那份用不上的种子表
# 与 includeTrackers 的 url 集合逐条 diff
$ diff -q <(jq -r '.trackers|keys[]' /tmp/md.json|sort) <(sort /tmp/urls.txt) && echo IDENTICAL
IDENTICAL: sync/maindata trackers == torrents/info?includeTrackers distinct urls
```

**两份视图完全等价**，`sync/maindata` 便宜 3.2 倍且顺带给了「每个 URL 被几个种子用」
（`jq '[.trackers[]|length]'`）。

⚠️ **`rid` 增量在本实例上不可用（实测）**：第二次带 `rid=1` 请求仍然返回 **15,957,070 B**，
即整份快照。代码上 `m_maindataLastSentID == acceptedID` 时会走增量分支
（`synccontroller.cpp:521-537`），而增量 buf 里塞的是「announce 统计变过的种子」
（`:712-717` 走 `addAnnounceStats`），6928 个种子一直在 announce ⇒ 增量 ≈ 全量。
**别指望增量省带宽**（`trackers` 那 633 KB 还是要全拿，它本来就是全量字典）。

### 2.3 10.6k 规模外推

每种子平均：裸 `info` 2157 B、带 trackers 7487 B。按 10600 个种子线性外推：

| 端点 | 6928（实测） | 10600（外推） |
|---|---|---|
| `torrents/info` | 14.9 MB | ~22.9 MB |
| `torrents/info?includeTrackers=true` | 51.9 MB / 10.2 s | ~79.4 MB / ~16 s |
| `sync/maindata` 整体 | 16.1 MB / 2.75 s | ~24 MB |
| `sync/maindata` 的 `.trackers` | 633 KB | ~1 MB（URL 数与种子数不是线性：passkey 按种子发，host 数几乎不涨） |

### 2.4 逐 hash 调 `/torrents/trackers?hash=` 的实测成本（不推荐）

```bash
$ time curl -s "http://127.0.0.1:8082/api/v2/torrents/trackers?hash=841821d7…" -o /tmp/trk.json
real 0m0.010s ; wc -c < /tmp/trk.json → 4437
$ jq -c '[.[]|{url,tier,status}]' /tmp/trk.json
[{"url":"** [DHT] **","tier":-1,"status":0},
 {"url":"** [PeX] **","tier":-1,"status":0},
 {"url":"** [LSD] **","tier":-1,"status":0},
 {"url":"https://tracker.agsvpt.cn/announce.php?passkey=…","tier":0,"status":2}]
# 50 次顺序调用：519 ms（10.4 ms/次），共 307,179 B（6.1 KB/次）
```

- 6928 次 × 10.4 ms ≈ **72 s**、≈ **42 MB**（对比一次 `sync/maindata` 2.75 s / 16 MB）。
- 这个端点**多返回三条伪条目** `** [DHT] **` / `** [PeX] **` / `** [LSD] **`（`tier = -1`），
  `torrentsAction` 把 sticky 条目拼在真实 tracker 前面（`release-5.2.0:src/webui/api/torrentscontroller.cpp:823-848`，
  `getStickyTrackers()`）。**枚举时必须过滤 `tier == -1` 或 `url` 以 `** ` 开头的条目** ——
  实测 `includeTrackers` / `sync/maindata` 两条路里这类伪条目是 0 条（`grep -c '^\*\*' urls.txt` → 0），
  只有这个逐 hash 端点会带。
- 它没有 `includeTrackers` 之外的增量信息（`endpoints[]` 两边都给了）。

## §3 磁盘上的 resume data：`BT_backup` 还是 SQLite？

### 3.1 `BT_backup` 存在，但是历史残照（这是本任务最容易踩的坑）

```bash
$ kubectl -n qbittorrent-private exec deploy/qbittorrent -c app -- sh -c '
    ls /config/qBittorrent/BT_backup/*.fastresume | wc -l
    ls /config/qBittorrent/BT_backup/*.torrent    | wc -l
    du -sh /config/qBittorrent/BT_backup
    ls -la --time-style=+%Y-%m /config/qBittorrent/BT_backup/*.fastresume | awk "{print \$6}" | sort | uniq -c'
5290
5290
863M
      1 2025-02
   5289 2025-08          # ← 全部停在 2025-08；目录 mtime 也是 2025-08-24
```

**抽 200 个 `.fastresume` 的 hash 去问会话，只有 77 个还在：**

```bash
$ ls …/BT_backup/*.fastresume | sed 's#.*/##; s#\.fastresume##' | shuf -n 200 | tr '\n' '|' > /tmp/s
$ curl -s "http://127.0.0.1:8082/api/v2/torrents/info?hashes=$(cat /tmp/s)" | jq length
77                     # 38.5% 命中 ⇒ 61.5% 的文件对应的是已经不存在的种子
$ curl -s ".../torrents/info?hashes=002bd2ce5516dccc0933be8ead7eada3f8e3d6fa" | jq length
0                      # 抽样那只就是死的
```

结论：`BT_backup` 是「从 bencode 存储切到 SQLite 那年留下的快照」。拿它枚举会**既漏又脏**。

### 3.2 真身在 `torrents.db`（SQLite），schema 与 bencode 都在

`Session\ResumeDataStorageType=SQLite`（`conf:58`）→ `sessionimpl.cpp:1464-1483` 走
`DBResumeDataStorage`，库路径 `specialFolderLocation(Data)/torrents.db`。

```bash
$ ls -l /config/qBittorrent/torrents.db*
-rw-r--r-- 1 abc abc 1167470592 … torrents.db
-rw-r--r-- 1 abc abc    8192000 … torrents.db-shm        (8 MB)
-rw-r--r-- 1 abc abc 1011888512 … torrents.db-wal        (1.01 GB!)
```

只读打开（**只读、不加锁语义，未改动任何东西**）：

```python
con = sqlite3.connect("file:/config/qBittorrent/torrents.db?mode=ro", uri=True, timeout=3)
# mode=ro 可用（WAL 存在也能读）；immutable=1 也读到同样的 6928 行，但会忽略 WAL，不一致风险更高
```

```
CREATE TABLE `torrents` (`id` INTEGER PRIMARY KEY, `torrent_id` BLOB NOT NULL UNIQUE, …,
  `libtorrent_resume_data` BLOB NOT NULL, `metadata` BLOB, …)
rows: 6928          ← 与 API 的 6928 一致
avg(length(libtorrent_resume_data)) = 8257 B, sum = 57,205,471 B
```

- `torrent_id` 取出来是 **40 位 hex 字符串**（就是 `.fastresume` 的文件名 / API 的 `hash`）。
- `libtorrent_resume_data` 就是 libtorrent 的 **resume data bencode**（`lt::write_resume_data`，
  `src/base/bittorrent/dbresumedatastorage.cpp:432`），与 `.fastresume` 文件内容同构。
- `metadata` 列是 `.torrent` 本体（最大 161 KB 那几条其实就是 `pieces` 太大）。

### 3.3 bencode 里的 tracker 结构（实测解码）

抽样一只 `.fastresume`（`002bd2ce….fastresume`，3485 B）解出来的顶层键：
`active_time, added_time, allocation, …, info-hash, …, qBt-category, qBt-name, qBt-savePath,
qBt-tags, qBt-contentLayout, …, save_path, trackers, url-list`。

**`trackers` 是「tier 的列表的列表」，元素是 URL 字符串**：

```
b'trackers' -> [[b'https://tracker01.ilovelemonhd.me/announce.php?passkey=***REMOVED***']]
```

`torrents.db` 里同一字段（取最大的两条 blob）：

```
trackers: [[b'https://www.htpt.cc/announce.php?passkey=fc47eda7…']]
trackers: [[b'https://tracker.0ff.cc/announce.php?passkey=4112b5a3…']]
```

（`tiers` 这个键**不在** resume data 里 —— 那是 `.torrent` 文件的 `announce-list`；
resume data 用一个嵌套两层 list 的 `trackers` 表达 tier 归属，外层下标 = tier 序号。）

### 3.4 DB / bencode 与 API 是同一份数据（三重校验）

抽 3 只有多 tracker 的种子，比对「DB blob 里的 URL 集合」与「API `trackers[].url` 集合」：

```
hash: cb9471a5…  tiered in DB: [1, 1, 1]   API n=3  DB n=3  identical: True
hash: af3bccb7…  tiered in DB: [1, 1]      API n=2  DB n=2  identical: True
hash: 55feeb05…  tiered in DB: [1, 1]      API n=2  DB n=2  identical: True
```

⇒ **API 就是权威视图**，读盘只是在「不想跑 HTTP」时的等价替代，而且代价是 2.1 GB 的库 + WAL
一致性风险（写入线程一直在 checkpointing）。**cronjob 走 API，别走盘。**

## §4 从 URL 到规则：特例逐项实测

### 4.1 IP 字面量 announce：当前 0 条

1861 条 URL 按 host 拆分：**62 个 host，全部是域名**（正则 `^\d{1,3}(\.\d{1,3}){3}$` 与含 `:` 的
IPv6 字面量命中数 = **0**）。`tracker.ipv6tracker.org` 只是名字里有 ipv6。

⇒ ipcidr 规则集当前**可以合法为空**；但生成器必须保留这条分支（否则像
`http://1.2.3.4:2710/announce` 这种会静默漏掉）。这类 URL 在 bencode 里长得一样，
`getTrackers()` 里 `url` 也是原样字符串，没有归一化 —— 判据只能是字符串层。

### 4.2 非常规端口：20/1861

```
http://0d.kebhana.mx:443/announce          udp://exodus.desync.com:6969/announce
http://finbytes.org:80/announce.php        udp://explodie.org:6969/announce
http://open.trackerlist.xyz:80/announce    udp://open.demonii.com:1337/announce
http://retracker.spark-rostov.ru:80/…      udp://open.stealth.si:80/announce
http://seeders-paradise.org:80/…           udp://tracker.opentrackr.org:1337/announce
http://t.jaekr.sh:6969/announce            udp://tracker.skyts.net:6969/announce
http://tracker.bz:80/announce              udp://tracker.torrent.eu.org:451/announce
http://tracker.ipv6tracker.org:80/…        （以及 tracker.lintk.me:2710、
http://tracker.vanitycore.co:6969/…         tracker.xiaoduola.xyz:6969、tracker810.xyz:11450、
http://www.genesis-sp.org:2710/…           www.genesis-sp.org:2710 —— 共 20 条）
```

这 20 条正好是 `qBittorrent.conf:20` 的 `Session\AdditionalTrackers`（13 条 http + 7 条 udp，
`Session\AddTrackersEnabled=true`，`conf:19`）—— 每个恰好挂在 **15 个**种子上
（`jq '.trackers["http://0d.kebhana.mx:443/announce"]|length'` → 15），说明是「加新种子时顺带塞进去」的那批。

### 4.3 `udp://` tracker：7 条，且是「只能靠 IP 才能命中」的一类

7 个 host 全是公共 tracker（见 §4.2 右列）。对 mihomo 的约束：`DOMAIN`/`DOMAIN-SUFFIX` 匹配的是
`metadata.RuleHost()`，而 UDP announce 的载荷里没有域名可供嗅探 —— 命不中域名的话，规则集里就必须有
ipcidr。**这一条本文没法在集群里证伪**，见「需实测」第 1 条。

### 4.4 passkey：只能丢，规则到 host

- 42 个不同 passkey；1861 条 URL → 62 个 host。
- **1805/1861 条 URL 只被 1 个种子使用**（passkey 按种子发）；剩下 56 条是多播的：
  20 条公共附加 tracker 各 15 个种子，其余是「站点级 passkey」—— 被 3–516 个种子共用
  （`tracker.qingwapt.com`/`.org` 各 516 个、`tra1.m-team.cc` 是例外：620 条 URL 每种子一个 passkey）。
- 有 4 个 passkey 跨多个 host（同一个 PT 站的多个域名）：

| passkey 前缀 | host |
|---|---|
| `429ced01…` | `tracker.qingwa.pro`、`tracker.qingwapt.com`、`tracker.qingwapt.org` |
| `d9b37a71…` | `chdbits.xyz`、`tracker.ptchdbits.co`、`tracker.rainbowisland.co` |
| `09a54d9f…` | `tracker.hdkyl.in`、`www.hdkylin.top` |
| `4946081e…` | `tracker.azusa.wiki`、`zimiao.icu` |

passkey 形式三种都有：`?passkey=`（多数）、`?secure=`（dmhy）、直接落在路径里
（`https://tracker.totheglory.im/8d079574…`）。**没有一个能靠规则表达，取 host 是唯一选择；
同理 host 之间没有通配关系，必须逐个列。**

### 4.5 「同一个 host 既做站又做 tracker」有多常见

按 host 的第一个 label 分类（62 个）：

| 形态 | 个数 | 说明 |
|---|---:|---|
| `www.*` | 5 | `www.htpt.cc`、`www.uhddolby.com`、`www.hdkylin.top`、`www.gamegamept.com`、`www.genesis-sp.org` |
| apex/其他（就是站域名） | 20 | `zmpt.cc`、`ourbits.club`、`chdbits.xyz`、`sunnytk.top`、`zimiao.icu`、`si-qi.xyz`、`playlet.cc`、`1ptba.com`、`discfan.net`、`clearjav.net`、`anime-no-index.com`、`daydream.dmhy.best`、`on.springsunday.net`、`retracker.spark-rostov.ru` … |
| 专用子域（`tracker.`/`t.`/`pt.`/`tra1.`/`tracker810` /`open.`） | 37 | 剩下都是 |

⇒ **25/62（40%）的 announce host 同时是站点 vhost**。实证（GET `/` 看它给什么）：

```
$ curl -s -D - -o /dev/null https://www.htpt.cc/      → 302  location: https://www.htpt.cc/login.php   server: cloudflare
$ curl -s -D - -o /dev/null https://www.uhddolby.com/ → 302  location: https://www.uhddolby.com/login.php server: cloudflare
$ curl -s -D - -o /dev/null https://zmpt.cc/          → 302  location: https://zmpt.cc/login.php         server: cloudflare
```

（这三个 host 的 announce URL 就是同一个 host。规则放行 tracker 等于同时放行站点网页 —— 写策略时要记住。）

### 4.6 Cloudflare 托管比例

用 DNS 判定（不用 ASN 库：`dig +short TXT <rev-ip>.origin.asn.cymru.com`，Team Cymru 的 DNS 接口）：

| 口径 | 值 |
|---|---|
| host 总数 | 62 |
| **所有 A 记录都在 AS13335** | **39**（62.9%） |
| 有 ≥1 个 Working tracker 条目的 host | 57（CF 38 个） |
| **tracker 条目落在 CF host 上** | **8339 / 9323 = 89.4%** |

非 CF 的 23 个里，11 个域名解析到**同一个** Google Cloud IP：`34.66.57.33`（AS396982），
`finbytes.org`/`t.jaekr.sh` 解析到 `34.8.38.57`、`34.8.196.142` —— 这 13 个就是 §4.2 的 http 公共 tracker 附加列表，
域名各自不同、IP 是同一批（典型「停放/聚合」形态）。它们的 entry 级状态居然是 `Working`（见 §5.4），
但又只挂在 15 个种子上，**是否真 tracker 未验证**（不重发 announce 的约束下没去探测）。

> 判定口径的局限：`dig +short A` 只拿到最终 A。CF 代理的 zone 本来就不吐 CNAME（A 直接是 anycast），
> 所以「CNAME 是否指向 `*.cdn.cloudflare.net`」这条路对 CF 代理站点**永远拿不到**；
> AS13335 + `server: cloudflare` 响应头才是可靠判据（后者需要发一次 GET，见上表注）。

## §5 产物：cronjob 伪代码 + 审计信号

### 5.1 取数（只读，只发 GET）

```bash
# 前提：在 qbt 的 netns 里执行（LocalHostAuth=false ⇒ 127.0.0.1 免认证），
#       或者有 API key（Authorization: Bearer $QBT_API_KEY）
QB=http://127.0.0.1:8082
curl -sf "$QB/api/v2/sync/maindata"                     -o maindata.json   # .trackers = {url: [hash…]}
curl -sf "$QB/api/v2/torrents/info?includeTrackers=true" -o tracked.json   # 含 entry 级 status
# 兜底（只用 tracked.json 也能得回同一份信息）：
#   URL 集合：    jq -r '.[].trackers[]?.url' tracked.json | sort -u
#   URL→种子：    jq -r '.[] as $t | $t.trackers[]? | "\($t.hash)	\(.url)"' tracked.json
#                  | awk -F'	' '{c[$2]++} END {for (u in c) print c[u], u}'
```

### 5.2 归一 + 去重

```bash
# URL → host（去 scheme、去 userinfo、去端口、IPv6 去方括号、小写）
jq -r '.trackers | keys[]' maindata.json \
 | sed -E 's#^[a-zA-Z0-9+.-]+://##' \
 | sed -E 's#^[^@/]*@##' \
 | sed -E 's#^\[([0-9a-fA-F:]+)\].*#\1#' \
 | sed -E 's#^([^/:]+).*#\1#' \
 | tr 'A-Z' 'a-z' | sort -u > hosts.all            # 线上实测 62 行
```

分类：`hosts.all` 与 `^([0-9]{1,3}\.){3}[0-9]{1,3}$|:` 取交集 → ipcidr 集；其余 → domain 集。
按 scheme 再分一次（`udp://` 的 host → 另存，见 §4.3）。

### 5.3 输出 mihomo 两份 rule-set

```yaml
# domains.yaml  —— behavior: domain，+.host 覆盖该 host 与所有子域
payload:
  - '+.tra1.m-team.cc'
  - '+.t.hdhome.org'
  …
```

```yaml
# trackers-ipcidr.yaml —— behavior: ipcidr（当前 0 条，模板留位）
payload:
  - '203.0.113.7/32'
```

mihomo 侧确认过语法：`behavior: domain` 的 payload 支持裸域、`*.a.com`、`.a.com`、`+.a.com`
（`/root/clone/mihomo/component/trie/domain.go:110-125`，函数注释里第 4、5 条就是这两种写法；
`rules/provider/domain_strategy.go:41-52` 直接把 payload 行插进同一棵 trie）。
挂载后一条 `RULE-SET,<provider>,DIRECT` 即可（放到代理规则之前）。

### 5.4 「新增且未覆盖的 tracker」从哪取（审计信号）

| 信号 | 取自 | 语义 | 今天可用性 |
|---|---|---|---|
| **URL 集合新增/消失** | `sync/maindata` 的 `.trackers`，与上一次快照做差集；增量槽位是 `trackers`（新增/变更）/`trackers_removed`（`synccontroller.cpp:785-793`） | 新种子带来的新 host | ✅ 可用；增量槽位实测退化成全量（§2.2），按「全量 diff」实现 |
| **tracker 挂掉** | `torrents/info?includeTrackers=true` 的 `trackers[].status`：1 NotContacted / 2 Working / 4 NotWorking / 5 TrackerError（`src/base/bittorrent/trackerentrystatus.h:36-42`） | 规则集里留着死 host / 该删 | ✅ 可用 |
| **endpoint 级失败原因** | 同上，`trackers[].endpoints[].{name,status,msg}` | ⚠️ **`name` 是本地源地址**（`192.168.9.12:47361`、`[fe80::…%cilium_vxlan]:47361`、`[::1]:47361`），一个 tracker 条目下有 ~15 条（每个本地地址一条）。必须聚合（任一 endpoint = 2 即视为可达），否则会看到 118339/136545 条 `status=6 Unreachable` 的假失败 | ✅ 可用但需聚合 |
| **announce 失败日志** | — | ❌ **不存在**：`FileLogger\Enabled=false`（`conf:6`），最新日志文件 `2026-07-14T11:47`，容器 stdout 里 grep `tracker` = 0 行（`kubectl logs --tail=200000 | grep -ic tracker` → 0） | ❌ |

线上 entry 级状态分布（9323 条）：`1 NotContacted=220`、`2 Working=8718`、`4 NotWorking=356`、
`5 TrackerError=29`。**57/62 个 host 至少有一条 Working**，5 个没有：
`explodie.org`、`finbytes.org`、`t.jaekr.sh`、`tracker.qingwa.pro`、`tracker.skyts.net`
（其中 4 个正是公共附加列表那批；`tracker.qingwa.pro` 是唯一一个「PT 站但这条 URL 没成功过」的）。

审计实现的建议：cronjob 每次跑完把 `hosts.all` + entry 级状态落一份快照（ConfigMap 或 PVC 上的
`state.json`），下一轮 diff 出三类：`new host`（规则集未覆盖 → 告警/自动加）、`host 消失`、
`host 由 Working 变全失败 N 轮`（候选删除）。

### 5.5 认证与权限（决定 cronjob 长什么样）

线上 WebUI：`Address=*`（`conf:112`）、`Port=8082`（`conf:128`）、`LocalHostAuth=false`（`conf:125`）、
`AuthSubnetWhitelistEnabled=true` + 白名单 `192.168.9.209/32, 192.168.9.212/32, 192.168.9.210/32,
192.168.9.1/32`（`conf:114-115`）、`CSRFProtection=false`（`conf:117`）、`HostHeaderValidation=false`
（`conf:124`）、用户名 `zhao`（`conf:136`）、口令只有 PBKDF2（`conf:127`，不可逆）。

⇒ 三条可行路径，按侵入性排序：

1. **`kubectl exec` 到 qbt 的 netns 里 curl**（本文实测的那条）。零配置，但 cronjob 需要
   `pods/exec` 权限，且把 curl/jq 塞进业务容器（这个镜像恰好都自带：`/usr/bin/curl`、
   `/usr/bin/jq`、`/usr/bin/python3`）。
2. **在 qbt 的 Deployment 里加一个 sidecar**（`hostNetwork` 同 netns ⇒ 127.0.0.1 免认证）。
   最干净，但是配置改动（本文只读，不做）。
3. **配 WebUI API key**：5.2 已支持 `Authorization: Bearer <key>`
   （`release-5.2.0:src/webui/webapplication.cpp:656-670`；偏好键 `WebUI/APIKey`，
   `preferences.cpp:907-917`），线上**未设置**。设好之后任何 in-cluster 的 cronjob 都能拿
   `http://qbittorrent.qbittorrent-private.svc:8082`（Service 实测：ClusterIP `10.103.117.115:8082`）。
   key 该进 SOPS。

（注意 `WebUI\AuthSubnetWhitelist` 里放着 `192.168.9.1/32` —— 即**路由器**也免认证。
这条对「cronjob 放哪」没帮助，但属于同一份信任边界的现状，顺手记一笔。）

---

# 附录 A：62 个 announce host 全表（按 tracker 条目数排序）

`entries` = 「有多少个 (种子 × tracker 条目) 指向该 host」，即 `sum(len(trackers[url]))`。

| # | host | tracker URLs | entries (torrent×tracker) | scheme | ASN | CF | at least one Working |
|---:|---|---:|---:|---|---|---|---|
| 1 | `tra1.m-team.cc` | 620 | 620 | https | 13335 | yes | yes |
| 2 | `tracker.qingwapt.com` | 1 | 516 | https | 13335 | yes | yes |
| 3 | `tracker.qingwapt.org` | 1 | 516 | https | 13335 | yes | yes |
| 4 | `zmpt.cc` | 1 | 469 | https | 13335 | yes | yes |
| 5 | `tracker.agsvpt.cn` | 1 | 443 | https | 13335 | yes | yes |
| 6 | `www.hdkylin.top` | 1 | 411 | https | 13335 | yes | yes |
| 7 | `tracker.hdkyl.in` | 1 | 409 | https | 13335 | yes | yes |
| 8 | `tracker.cinefiles.info` | 375 | 375 | https | 16276 | no | yes |
| 9 | `t.audiences.me` | 367 | 367 | https | 13335 | yes | yes |
| 10 | `pt.btschool.club` | 1 | 366 | https | 13335 | yes | yes |
| 11 | `t.ubits.club` | 1 | 349 | https | 13335 | yes | yes |
| 12 | `tracker.qingwa.pro` | 1 | 324 | https | 13335 | yes | **no** |
| 13 | `tracker.pterclub.net` | 1 | 282 | https | 13335 | yes | yes |
| 14 | `tracker.carpt.net` | 1 | 262 | https | 13335 | yes | yes |
| 15 | `on.springsunday.net` | 1 | 258 | https | 29066,41608,53667 | no | yes |
| 16 | `t.hdhome.org` | 256 | 256 | https | 13335 | yes | yes |
| 17 | `sunnytk.top` | 1 | 238 | https | 13335 | yes | yes |
| 18 | `tracker.hhanclub.net` | 1 | 230 | https | 13335 | yes | yes |
| 19 | `chdbits.xyz` | 1 | 224 | https | 13335 | yes | yes |
| 20 | `ourbits.club` | 1 | 224 | https | 13335 | yes | yes |
| 21 | `tracker.ptchdbits.co` | 1 | 224 | https | 13335 | yes | yes |
| 22 | `tracker.rainbowisland.co` | 1 | 224 | https | 13335 | yes | yes |
| 23 | `pt.soulvoice.club` | 1 | 217 | https | 13335 | yes | yes |
| 24 | `tracker.totheglory.im` | 1 | 187 | https | 13335 | yes | yes |
| 25 | `www.uhddolby.com` | 171 | 171 | https | 13335 | yes | yes |
| 26 | `tracker.0ff.cc` | 1 | 121 | https | 13335 | yes | yes |
| 27 | `tracker.keepfrds.com` | 1 | 113 | https | 13335 | yes | yes |
| 28 | `a.x-anime.cc` | 2 | 106 | https | 13335 | yes | yes |
| 29 | `www.htpt.cc` | 1 | 106 | https | 13335 | yes | yes |
| 30 | `1ptba.com` | 1 | 105 | https | 13335 | yes | yes |
| 31 | `anime-no-index.com` | 1 | 75 | https | 13335 | yes | yes |
| 32 | `tracker.piggo.me` | 1 | 60 | https | 13335 | yes | yes |
| 33 | `tracker.azusa.wiki` | 1 | 51 | https | 13335 | yes | yes |
| 34 | `zimiao.icu` | 1 | 51 | https | 53667 | no | yes |
| 35 | `discfan.net` | 1 | 21 | https | 13335 | yes | yes |
| 36 | `tracker.open.cd` | 1 | 16 | https | 13335 | yes | yes |
| 37 | `0d.kebhana.mx` | 1 | 15 | http | 396982 | no | yes |
| 38 | `daydream.dmhy.best` | 15 | 15 | http,https | 13335 | yes | yes |
| 39 | `exodus.desync.com` | 1 | 15 | udp | 30217 | no | yes |
| 40 | `explodie.org` | 1 | 15 | udp | 32872 | no | **no** |
| 41 | `finbytes.org` | 1 | 15 | http | 396982 | no | **no** |
| 42 | `open.demonii.com` | 1 | 15 | udp | 61138 | no | yes |
| 43 | `open.stealth.si` | 1 | 15 | udp | 56655 | no | yes |
| 44 | `open.trackerlist.xyz` | 1 | 15 | http | 396982 | no | yes |
| 45 | `retracker.spark-rostov.ru` | 1 | 15 | http | 396982 | no | yes |
| 46 | `seeders-paradise.org` | 1 | 15 | http | 396982 | no | yes |
| 47 | `t.jaekr.sh` | 1 | 15 | http | 396982 | no | **no** |
| 48 | `tracker.bz` | 1 | 15 | http | 396982 | no | yes |
| 49 | `tracker.ipv6tracker.org` | 1 | 15 | http | 396982 | no | yes |
| 50 | `tracker.lintk.me` | 1 | 15 | http | 396982 | no | yes |
| 51 | `tracker.opentrackr.org` | 1 | 15 | udp | 50673 | no | yes |
| 52 | `tracker.skyts.net` | 1 | 15 | udp | 4134 | no | **no** |
| 53 | `tracker.torrent.eu.org` | 1 | 15 | udp | 197422 | no | yes |
| 54 | `tracker.vanitycore.co` | 1 | 15 | http | 396982 | no | yes |
| 55 | `tracker.xiaoduola.xyz` | 1 | 15 | http | 396982 | no | yes |
| 56 | `tracker810.xyz` | 1 | 15 | http | 396982 | no | yes |
| 57 | `www.genesis-sp.org` | 1 | 15 | http | 396982 | no | yes |
| 58 | `si-qi.xyz` | 1 | 8 | https | 13335 | yes | yes |
| 59 | `tracker.tey.cc` | 1 | 6 | https | 13335 | yes | yes |
| 60 | `playlet.cc` | 1 | 3 | https | 13335 | yes | yes |
| 61 | `www.gamegamept.com` | 1 | 3 | https | 13335 | yes | yes |
| 62 | `clearjav.net` | 1 | 1 | https | 13335 | yes | yes |

# 附录 B：可直接用的 domain payload（57 个有 Working 条目的 host）

```yaml
payload:
  - '+.0d.kebhana.mx'
  - '+.1ptba.com'
  - '+.a.x-anime.cc'
  - '+.anime-no-index.com'
  - '+.chdbits.xyz'
  - '+.clearjav.net'
  - '+.daydream.dmhy.best'
  - '+.discfan.net'
  - '+.exodus.desync.com'
  - '+.on.springsunday.net'
  - '+.open.demonii.com'
  - '+.open.stealth.si'
  - '+.open.trackerlist.xyz'
  - '+.ourbits.club'
  - '+.playlet.cc'
  - '+.pt.btschool.club'
  - '+.pt.soulvoice.club'
  - '+.retracker.spark-rostov.ru'
  - '+.seeders-paradise.org'
  - '+.si-qi.xyz'
  - '+.sunnytk.top'
  - '+.t.audiences.me'
  - '+.t.hdhome.org'
  - '+.t.ubits.club'
  - '+.tra1.m-team.cc'
  - '+.tracker.0ff.cc'
  - '+.tracker.agsvpt.cn'
  - '+.tracker.azusa.wiki'
  - '+.tracker.bz'
  - '+.tracker.carpt.net'
  - '+.tracker.cinefiles.info'
  - '+.tracker.hdkyl.in'
  - '+.tracker.hhanclub.net'
  - '+.tracker.ipv6tracker.org'
  - '+.tracker.keepfrds.com'
  - '+.tracker.lintk.me'
  - '+.tracker.open.cd'
  - '+.tracker.opentrackr.org'
  - '+.tracker.piggo.me'
  - '+.tracker.ptchdbits.co'
  - '+.tracker.pterclub.net'
  - '+.tracker.qingwapt.com'
  - '+.tracker.qingwapt.org'
  - '+.tracker.rainbowisland.co'
  - '+.tracker.tey.cc'
  - '+.tracker.torrent.eu.org'
  - '+.tracker.totheglory.im'
  - '+.tracker.vanitycore.co'
  - '+.tracker.xiaoduola.xyz'
  - '+.tracker810.xyz'
  - '+.www.gamegamept.com'
  - '+.www.genesis-sp.org'
  - '+.www.hdkylin.top'
  - '+.www.htpt.cc'
  - '+.www.uhddolby.com'
  - '+.zimiao.icu'
  - '+.zmpt.cc'
```

# 附录 C：非 Cloudflare host 及其当前解析地址（只在你要做 ipcidr 兜底时需要）

| host | entries | IPv4 | IPv6 | ASN |
|---|---:|---|---|---|
| `tracker.cinefiles.info` | 375 | 51.195.18.111 | - | 16276 |
| `on.springsunday.net` | 258 | 195.170.172.142, 198.98.48.123, 209.141.58.83, 193.42.63.33 | - | 29066,41608,53667 |
| `zimiao.icu` | 51 | 104.244.76.2 | - | 53667 |
| `0d.kebhana.mx` | 15 | 34.66.57.33 | - | 396982 |
| `exodus.desync.com` | 15 | 208.83.20.20 | - | 30217 |
| `explodie.org` | 15 | 23.157.120.14 | - | 32872 |
| `finbytes.org` | 15 | 34.8.38.57, 34.8.196.142 | - | 396982 |
| `open.demonii.com` | 15 | 185.121.168.96 | - | 61138 |
| `open.stealth.si` | 15 | 151.242.104.187 | - | 56655 |
| `open.trackerlist.xyz` | 15 | 34.66.57.33 | - | 396982 |
| `retracker.spark-rostov.ru` | 15 | 34.66.57.33 | - | 396982 |
| `seeders-paradise.org` | 15 | 34.66.57.33 | - | 396982 |
| `t.jaekr.sh` | 15 | 34.8.38.57, 34.8.196.142 | - | 396982 |
| `tracker.bz` | 15 | 34.66.57.33 | - | 396982 |
| `tracker.ipv6tracker.org` | 15 | 34.66.57.33 | - | 396982 |
| `tracker.lintk.me` | 15 | 34.66.57.33 | - | 396982 |
| `tracker.opentrackr.org` | 15 | 93.158.213.92 | - | 50673 |
| `tracker.skyts.net` | 15 | 222.216.138.251 | - | 4134 |
| `tracker.torrent.eu.org` | 15 | 89.234.156.205 | - | 197422 |
| `tracker.vanitycore.co` | 15 | 34.66.57.33 | - | 396982 |
| `tracker.xiaoduola.xyz` | 15 | 34.66.57.33 | - | 396982 |
| `tracker810.xyz` | 15 | 34.66.57.33 | - | 396982 |
| `www.genesis-sp.org` | 15 | 34.66.57.33 | - | 396982 |

---

# 已验证 / 不确定 / 需实测

## 已验证（源码 + 线上实测双证据）

- `torrents/info` 的 `tracker` = `currentTracker()`（当前用的那个，空则退化成第一条），
  `release-5.2.0:torrentimpl.cpp:486-497` + `serialize_torrent.cpp:154`；实测 1478 distinct vs 1861 实际。
- 一次 `GET /api/v2/sync/maindata` 拿到全部 1861 条 URL（`.trackers` 633 KB / 全响应 16.1 MB / 2.75 s），
  与 `includeTrackers` 的 URL 集合**逐条相同**（diff 无差异）。
- `torrents/info?includeTrackers=true`：51.9 MB / 10.2 s / 9323 条目，逐种子条目数 = `trackers_count`。
- 逐 hash `/torrents/trackers`：10.4 ms + 6.1 KB/次，且多带 3 条 `** [DHT]/[PeX]/[LSD] **` 伪条目（tier −1）。
- 线上种子数 = **6928**（不是 helmrelease 注释里的 ~10.6k）；无 0-tracker 的种子。
- `BT_backup` 存在（5290×2 文件、863 MB）但 mtime 全在 2025-08；抽 200 个 hash **只有 77 个**还在会话里 ⇒ 已失效。
- live resume data 是 SQLite：`conf:58` + `torrents.db` 6928 行 + `libtorrent_resume_data` BLOB（avg 8257 B）。
- resume data 的 `trackers` 结构 = tier 的列表的列表（`.fastresume` 与 `torrents.db` 两处解码一致），
  且与 API 的 `trackers[].url` 集合在 3/3 抽样上完全相同。
- URL 形态：https 1831 / http 23 / udp 7；显式端口 20 条；**IP 字面量 0 条**；62 个 host、42 个 passkey。
- 25/62 host 是「站点本身就是 announce host」（5 个 `www.*` + 20 个 apex），3 个实证 `GET /` → `/login.php`。
- Cloudflare：39/62 host（全 IP AS13335），占 89.4% 的 tracker 条目。
- 日志不是审计源：`FileLogger\Enabled=false`，最新日志 2026-07-14，stdout 0 条 tracker 行。
- 127.0.0.1 免认证可用（`LocalHostAuth=false`，实测 200 无 cookie）；`WebUI/APIKey` 未设置。
- mihomo `behavior: domain` 的 payload 支持 `+.host`、`.host`、`*.host`（`component/trie/domain.go:110-125`）。

## 不确定

- **CF 判定口径**：39/62 是用「所有 A 记录 ∈ AS13335」得出的（Team Cymru DNS 接口）；CF 代理的 zone
  不吐 CNAME，所以「CNAME→cloudflare.net」这条路对它们天然拿不到。少数站点可能在 CF 后面又回源到别处，
  这层看不到。
- **`34.66.57.33` / `34.8.x` 那 11+2（=13 条 http 附加项）「公共 tracker」到底是不是真 tracker**：entry 级状态是 `Working`，
  但它们只挂在 15 个种子上、域名各自不同而 IP 完全同一批。不重发 announce 的前提下没去探测。
- **`rid` 增量为什么退化成全量**：代码分支（`synccontroller.cpp:521-537`）是「lastSentID 匹配就发增量」，
  而增量 buf 装的是 announce 统计变过的种子（`:712-717`）。实测两次 `rid=1` 都返回 ~16 MB，
  推测是「6928 个种子一直在 announce ⇒ 增量 ≈ 全量」。没有做并发/单客户端条件的隔离验证。
- **`sync/maindata` 在 10.6k 规模下的耗时**：只有 6928 的实测（2.75 s）+ 线性外推（~24 MB）。
- **`tracker.qingwa.pro`、`tracker.skyts.net` 等「无 Working 条目」的 host**：是真死、还是这一轮刚好在
  退避/被限速，单次快照分不清（需要连续 N 轮观察）。

## 需实测（要做/要更长观察才有答案）

1. **`udp://` tracker 的 7 个 host，mihomo 的 DOMAIN 规则命中得了吗？** UDP announce 载荷里没有域名，
   只有当 mihomo 自己做过这次 DNS 解析、把 IP→host 记住时才可能命中（`metadata.RuleHost()`）。
   qbt 用的是 pod 的 resolver（cilium → 上游），**这条链路 mihomo 未必看得见**。
   实验：给 opentrackr 单独放一条 DOMAIN 规则 + 一条 ipcidr 规则，掐掉 ipcidr 看 UDP announce 是否还能过。
2. **集群内另一个 pod 直接访问 `qbittorrent.qbittorrent-private.svc:8082` 会不会 401**（预期会：
   源 IP 是 pod IP，不在 `conf:114` 的白名单里）。要用它就必须先设 API key。
3. **抓一次「新增 tracker」的真实变更速率**：连续 7 天每天快照 `hosts.all`，才能定 refresh 周期
   （现在只有单点快照，没有变化率证据）。
4. **纯 IP-literal announce 的漏网风险**：当前数据里 0 条，但这台机器的配置里有
   `Session\AddTrackersEnabled=true` + 20 条附加 tracker（含 `tracker.lintk.me:2710` 这类老式端点），
   如果哪天加入一个「域名已死、只剩裸 IP」的 tracker，只有生成器的 IP 分支能兜住。属结构性风险，无法用现有数据证伪。
5. **`WebUI\TrustedReverseProxiesList=192.168.9.0/24`（`conf:134`）+ `ReverseProxySupportEnabled=true`** 对
   免认证判定的影响：如果 cronjob 从该网段以 `X-Forwarded-For: 127.0.0.1` 访问，理论上能骗过 LocalHostAuth 判定 ——
   **这是安全口子，别用，但它存在，值得单独确认一次**。
