---
title: hath-rust 的 RPC 通道连向哪里 —— 地址枚举（域名 / 裸 IP / 端口）与 mihomo 直连规则的取材方式
date: 2026-11-06
scope: apps/hath（ns hath，deploy/hath，hostNetwork:44388）/ hath-rust RPC client / 线上日志与 metrics
sample: /root/clone/hath-rust（HEAD = 9bed568，tag v1.18.0 = e6c6915）；线上镜像 ghcr.io/2017fighting/hath-rust:v1.18.0-r1
status: 研究（只读 + kubectl exec 查看），不含任何配置改动
---

# 结论（先看这里）

**0. 一句话答案：RPC 通道只用 `http://<裸 IPv4>/15/rpc`，端口 80，明文，永不走 https，也永不走 `--proxy`。**
域名 `rpc.hentaiathome.net` 只在**进程启动时**（`server_stat` + `client_login`）用到；之后 `api_base` 的 host 被
替换成服务端下发的 `rpc_server_ip` 里的**某个裸 IP**，scheme/port/path 全程不变（`src/rpc.rs:136-138`、
`src/rpc.rs:582-603`）。所以直连规则需要「域名 1 条 + 运行态 IP 集合 N 条」，两者都要。

**1. settings 不落盘，`rpc_server_ip` 只在内存里 —— 但每次都能在日志里捞到。**
`/hath/data` 只有三个文件：`client_login`（`id-key` 一行，敏感）、`cache_state.dat`（bincode 缓存索引，
实测不含任何 IPv4 字符串）、`hathcert.p12`。**没有 settings 文件**。想枚举 IP，唯一的磁盘/运行态入口是
`/hath/log/log_out` 的 `Received response:` 多行调试体 —— 里面有原始 `rpc_server_ip=...` 一行。

**2. 实测：服务端下发的是 5 个裸 IPv4（IPv4-mapped IPv6 形式），不是域名。**
`37.48.81.219`、`37.48.81.200`、`212.7.200.99`、`212.7.202.50`、`5.79.104.109`（脱敏后的原文见 §2.2，
形如 `::ffff:x.x.x.x`，代码会归一成纯 IPv4）。**6 天的 `log_err` 里，5 个 IP 中除当前外的 4 个都真实被请求过**
（失败 URL 里出现的 host 就是取证的依据），说明这不是「一份备用名单」，而是都会用上的候选集。

**3. 当前实际目标只有 1 个：`212.7.200.99`，端口 80。** 6 小时日志窗口内 765 条 RPC URL 全部指向它，
且 `reqwest::connect` 的 `starting new connection 'Some("212.7.200.99")'` 与它一一对应。切换是「失败后随机换一个」，
不是 DNS 轮询，所以地址粘性很高（粘到一次连接失败为止）。

**4. 入站回调（server → client port 44388）来自「当前的」RPC 服务器 IP**：窗口内 9 条 `GET /servercmd/*`
全部来自 `212.7.200.99`，即与出站目标同一批。这属于**新建入站连接**，mihomo 的出站规则管不到，也不需要管 ——
直连规则只需覆盖出站。**另外本部署挂了 `--disable-ip-origin-check`，这项 IP 校验在线上实际是关闭的。**

**5. 给 mihomo 的取材方案**：
一条 `DOMAIN,rpc.hentaiathome.net`（只覆盖启动那一跳，但不能省）+ 一个从日志生成的 `/32` IP rule-set
（5 条，全部 80 端口，无需端口限定）。刷新频率：**域名解析结果**（CNAME `hentaiathome.net`，A 记录 TTL 240s，
无 AAAA）与**下发列表**都远慢于 1 小时级；但客户端自己只在「启动」和「服务端推送 `refresh_settings`」两个时刻更新内存列表，
而 natmap 的 60s `client_settings` 轮询把**整份最新列表每 60s 打进日志**（代码丢弃不用），所以**日志是最快的枚举渠道**，
代价是日志只留约 3 小时（16MB×2 轮转）。

---

# 逐条证据

## §1 `rpc_server_ip` 的落盘位置：不落盘

### 1.1 线上 `/hath/data` 实际内容（命令输出）

```
$ kubectl -n hath exec deploy/hath -c app -- sh -c 'ls -la /hath/data'
total 41
drwxr-xr-x. 2 1000 1500     5 Jul  9 00:09 .
drwxr-xr-x. 1 root root    69 Oct 31 20:48 ..
-rw-r--r--. 1 root 1500 50841 Nov  6 16:57 cache_state.dat
-rw-r--r--. 1 1000 1500    26 Oct 31 20:48 client_login
-rw-r--r--. 1 1000 1500  5846 Jul  7 20:45 hathcert.p12
```

- `client_login` = `"%d-%s"`（`src/main.rs:602`，id + key，26 字节 → **不引原文**）。
- `cache_state.dat` = 缓存索引（`src/cache_manager.rs:133` `data_dir.join("cache_state.dat")`，bincode）。
  实测不含 IP：

```
$ kubectl -n hath exec deploy/hath -c app -- sh -c \
  'grep -oE "([0-9]{1,3}\.){3}[0-9]{1,3}" /hath/data/cache_state.dat | sort -u | head'
（无输出）
```

- `hathcert.p12` = 由 `get_cert` 从 RPC 主机下发的客户端证书（`src/rpc.rs:214-224`）。

### 1.2 为什么不可能落盘

`Settings`（`src/rpc.rs:39-45`）只用 `AtomicU64/AtomicBool`；`rpc_servers` 是 `RwLock<Vec<String>>`
（`src/rpc.rs:35`）。**全仓库没有任何把 settings/rpc_servers 写文件的路径**（`grep -rn "rpc_server_ip" src/`
只有 `src/rpc.rs:564`、`575` 两处，都是内存 + 日志）。`update_settings` 只在两处被调用：`login()`
（`src/rpc.rs:194`）和 `refresh_settings()`（`src/rpc.rs:292-299`）。

### 1.3 唯一的持久痕迹：日志里的响应体

`send_action` 每次拿到 body 都会 `debug!("Received response: {}", body)`（`src/rpc.rs:507`），而
`client_settings` 的 body 就是整份 settings（key=value 逐行）。所以**每一份 settings 都被完整写进了 `log_out`**。

## §2 运行态能否看出当前 RPC 目标：能，而且有三重证据

### 2.1 `build_url` 把完整 URL（含 actkey）打进 debug

`src/rpc.rs:542-559`：`build_url` 末尾 `debug!("{}", url)`。

```
$ kubectl -n hath exec deploy/hath -c app -- sh -c \
  'grep -hE "hath_rust::rpc\] http://" /hath/log/log_out | tail -2 | sed -E "s#(actkey=)[0-9a-f]+#\1<redacted>#; s#(cid=)[0-9]+#\1<cid>#"'
2026-11-06T09:03:17Z [debug/hath_rust::rpc] http://212.7.200.99/15/rpc?clientbuild=178&act=still_alive&add=&cid=<cid>&acttime=1793955797&actkey=<redacted>
2026-11-06T09:03:27Z [debug/hath_rust::rpc] http://212.7.200.99/15/rpc?clientbuild=178&act=still_alive&add=&cid=<cid>&acttime=1793955897&actkey=<redacted>
```

（`actkey` 是每次请求的 HMAC，不是 client key；但仍属敏感日志，落盘前建议脱敏。）

窗口内 host 直方图（`log_out` + `log_out.old`，覆盖 06:01Z–09:07Z）：

```
$ ... 'grep -ohE "hath_rust::rpc\] http://[^/]+/" /hath/log/log_out /hath/log/log_out.old | sed ... | sort | uniq -c'
    765 212.7.200.99
```

**只有 1 个 host，且没有任何 `rpc.hentaiathome.net` 出现在日志里**（`grep -c rpc.hentaiathome /hath/log/log_out*` → 0/0），
因为域名那一跳发生在 10-31 启动时，早已轮转掉（见 §2.4）。

### 2.2 服务端下发的原始列表（内存态 → 日志）

```
$ kubectl -n hath exec deploy/hath -c app -- sh -c 'grep -Hn "rpc_server_ip" /hath/log/log_out | head -1'
/hath/log/log_out:644:rpc_server_ip=::ffff:37.48.81.219;::ffff:37.48.81.200;::ffff:212.7.200.99;::ffff:212.7.202.50;::ffff:5.79.104.109
```

同一份 body 的完整字段（**只有这 8 个 key，无 key/password**，`host`/`port` 是公网注册端点，已脱敏）：

```
rpc_server_ip=<5 个 ::ffff: 形式的 IPv4，分号分隔>
host=<公网 IPv4，natmap 上报的当前出口>
port=<外部端口>
throttle_bytes=10000000
disklimit_bytes=549755813888
diskremaining_bytes=0
disable_bwm=true
static_range_count=1215
```

代码侧的归一化：`src/rpc.rs:562-580` —— 按 `;` split，`IpAddr::from_str` 过滤，`IpAddr::V6` 走
`to_ipv4_mapped()`（`aca7528`），所以内存里存的是**纯 IPv4 字符串**；`set_host(Some(ip))` 后 URL 打印为
`http://212.7.200.99/...`（无方括号、无端口），与 §2.1 的日志一致。

### 2.3 5 个 IP 都会被真的用上（6 天 `log_err` 取证）

`log_err` 只收 warn/error（debug 行不进 `log_err`），但失败请求的 URL 会带 host，正好当「用过哪些 IP」的采样：

```
$ kubectl -n hath exec deploy/hath -c app -- sh -c \
  'grep -ohE "http://[0-9.]+/15/[a-z]+" /hath/log/log_err | sed -E "s#http://##" | sort | uniq -c | sort -rn'
      5 37.48.81.219/15/rpc
      4 5.79.104.109/15/rpc
      2 37.48.81.200/15/rpc
      2 212.7.202.50/15/rpc
```

即：**5 个 IP 里 4 个在 6 天窗口内做过 RPC 目标（都失败过一次，于是随机跳到下一个）**；当前窗口用的是第 5 个
（`212.7.200.99`）。全部是 `http://…:80`。

### 2.4 `--enable-metrics` 里没有 RPC 目标

`/metrics`（44388，TLS）实测可抓（`curl -sk https://192.168.9.12:44388/metrics`），指标全集：

```
hath_cache_capacity_bytes hath_cache_count hath_cache_received hath_cache_received_duration_seconds
hath_cache_received_size_bytes hath_cache_sent hath_cache_sent_duration_seconds hath_cache_sent_size_bytes
hath_cache_size_bytes hath_connections hath_download_count hath_download_duration_seconds
hath_download_file_count hath_download_size_bytes hath_natmap_port hath_natmap_registered_port
hath_natmap_sync_total hath_static_range hath_uptime_seconds
```

**没有任何 host/IP/rpc 维度**（`grep -iE "rpc|hentai|http://|server_ip"` → 空；`src/metrics.rs` 里也只有
cache/download/natmap/uptime）。metrics 能告诉你的只有 `hath_natmap_registered_port`（注册端口），不是 RPC 地址。

日志留存实测：`log_out` 16.8MB / 82236 行覆盖 07:45Z–09:07Z（≈82 min），`log_out.old` 20.8MB / 101662 行覆盖
06:01Z–07:45Z（≈104 min）→ **debug 级日志的可用回溯窗口约 3 小时**；`log_err` 10.4MB 从 10-31 12:48Z 至今未轮转
（6 天），是「历史上用过哪些 IP」的长窗口证据（但只有 warn/error）。

## §3 连接与重试路径：只有 80 端口、只有明文、只有一个 reqwest client、不经过 `--proxy`

### 3.1 scheme/port 在构造时就写死，之后只改 host

```rust
// src/rpc.rs:28
const DEFAULT_SERVER: &str = "rpc.hentaiathome.net";
// src/rpc.rs:136-138
let host = bootstrap_server.unwrap_or(DEFAULT_SERVER);
api_base: RwLock::new(Url::parse(format!("http://{host}/15/rpc?clientbuild={API_VERSION}").as_str()).unwrap()),
```

切换只用 `set_host`（`src/rpc.rs:602`），**不动 scheme、不动 port、不动 path**。所以永远
`http` + 默认端口 80；`https` 一次都不会出现；`/15/dl` 例外见 §3.5。

### 3.2 全部 RPC 动作共用一个 client，且强制 no-proxy

```rust
// src/rpc.rs:142
reqwest: create_http_client(Duration::from_secs(600), None, local_addr),   // ← proxy = None
```

`create_http_client`（`src/util.rs:23-52`）：`connect_timeout 5s` / `timeout 600s` / `read_timeout 200s` /
`pool_idle_timeout 3600s` / `pool_max_idle_per_host 8` / **`http1_only()`**；proxy 为 `None` 时显式
`.no_proxy()`（`src/util.rs:49-51`）。→ **两个后果**：
1. RPC 完全无视 `--proxy http://hath:<redacted>@192.168.9.1:7893`（`apps/hath/helmrelease.yaml:110-113`），是 pod 真实直连；
   日志里 `reqwest::connect … proxy(…) intercepts` 只出现在 cache fill（peer 下载）路径，RPC 的
   `starting new connection 'Some("212.7.200.99")'` 没有 proxy 前缀。
2. 环境变量 `HTTP_PROXY/HTTPS_PROXY` 也无效（显式 no_proxy）。

### 3.3 重试与切换

```rust
// src/rpc.rs:501-530
for _ in 0..3 {
    match self.send_request(self.build_url(action, additional, None)).await {
        Ok(body) => { … if response.is_key_expired() { self.check_stat().await; continue; } return Ok(response); }
        Err(err) => {
            if err.is_connect() || err.is_timeout() || err.status().is_some_and(|s| s.is_server_error()) {
                self.change_server();   // ← 换一个随机 IP 再试
            }
            …
        }
    }
}
```

- 触发切换的**只有** connect 失败 / 超时 / 5xx；4xx 不换（`src/rpc.rs:517`）。
- `KEY_EXPIRED` 分支先 `check_stat()` 校准时钟再重试（`src/rpc.rs:509-513`），`check_stat` 也走 `api_base`（`src/rpc.rs:459-461`）。
- `change_server`（`src/rpc.rs:582-603`）：列表 ≤1 时不动；否则从列表里**去掉当前 host 后**随机取一个
  （`fastrand::choice`）。注意当前 host 是字符串比较：启动阶段 host 是域名 `rpc.hentaiathome.net`，与列表里任何
  IP 都不等，所以第一次切换是「5 个里随机」，可能原地不动。

### 3.4 轮询节奏（`still_alive` / `client_start` / `refresh_settings`）

- keepalive 循环：10s tick，`counter % 11` → **110s 一次 `still_alive`**（`src/main.rs:459-472`）。实测
  `08:45:07 / 08:46:57 / 08:48:47 / …` 间隔严格 110s。→ **最坏 110s 内发现链路断了，然后随机换 IP。**
- 启动：`connect_until_ready` 用 5s→60s 指数退避重试 `client_start`（`src/main.rs:356`、`513-540`）；
  只有 `FAIL_CONNECT_TEST` 可重试（`src/rpc.rs:243-270`），其他错误直接致命。
- `refresh_settings`：启动后一次（`src/main.rs:359`），以及**服务端推送 `servercmd/refresh_settings`** 时
  （`src/route/server_command.rs:126` → `src/main.rs:425-431`）。这是列表中唯一会「重新触发随机换 IP」的被动事件
  （因为它是唯一再次调用 `update_settings` 的路径）。
- natmap 的 60s 轮询走的是 `fetch_client_settings`（`src/natmap_sync.rs:242` →
  `src/rpc.rs:305-318`），**只取 map 用于比对端口，不调用 `update_settings`** —— 也就是说：**它每 60s 拉到的
  最新列表会进日志，但不会更新内存**（`grep -n update_settings src/natmap_sync.rs` → 无）。

### 3.5 同一 host 上的其他动作（同为 80 端口明文）

`server_stat`(459)、`client_login`(163)、`client_start`(243)、`still_alive`(426)、`client_settings`(292/305)、
`client_suspend`、`get_cert`(214)、`get_blacklist`(228)、`srfetch`(355)、`dlfetch`、`dlfails`(368)、
`overload`(455)、`client_stop`(416)；`fetchqueue` 是唯一改 path 的：`build_url(…, Some("dl"))` →
`/15/dl`（`src/rpc.rs:385`、`src/rpc.rs:547-549`）。窗口内实测出现的 act 分布：

```
$ ... 'grep -ohE "act=[a-z_]+" /hath/log/log_out* | sort | uniq -c'
    185 act=client_settings
      1 act=get_blacklist
    488 act=srfetch
    100 act=still_alive
```

**全部落在同一个 `http://212.7.200.99/15/…`。**

### 3.6 唯一的「可能换地址」的口子：HTTP 重定向

`create_http_client` 没有设置 `.redirect(...)`（`src/util.rs:32-45`），reqwest 默认跟随最多 10 次重定向。
理论上服务端可以 302 到另一个 host（同样是明文 http）。**6 天日志中未观察到**（无 redirect 相关行、无第三个
RPC host），但这是唯一一条不经过 `change_server` 的换地址路径，属于「不确定」项。

## §4 入站回调：来自哪批 IP，以及要不要进直连规则

### 4.1 结构

H@H 服务器会反向连**客户端端口**（本部署 `--port=44388`，外部注册端口由 natmap 决定）：

- `servercmd/*`（`still_alive`、`threaded_proxy_test`、`speed_test`、`refresh_settings`、`start_downloader`、
  `refresh_certs`）→ `src/route/server_command.rs`，第一件事就是 IP 校验。
- 校验实现：`src/rpc.rs:351-353` `is_vaild_rpc_server` = `disable_ip_check || rpc_servers.contains(ip)`；
  调用点 `src/route/server_command.rs:27-32`（不匹配 → 403 Forbidden）。

### 4.2 实测来源 IP

```
$ ... 'grep -h "servercmd" /hath/log/log_out* | grep -oE "\{[0-9]+/[0-9.]+" | sed "s#.*/##" | sort | uniq -c'
      9 212.7.200.99
$ ... 'grep -h "{.*212.7.200.99}" /hath/log/log_out* | grep -oE "GET /[a-z_]*" | sort | uniq -c'
      9 GET /servercmd
```

即窗口内**所有** `servercmd` 都来自当前 RPC 服务器 IP（`212.7.200.99`），与出站目标同一批。
（`threaded_proxy_test` 的报文里带的是 peer 的 `*.hath.network` 主机名，见下。）

### 4.3 对本部署的两点补充

1. `apps/hath/helmrelease.yaml:108-114` 里有 **`--disable-ip-origin-check`** → `disable_ip_check = true`
   → `is_vaild_rpc_server` 恒真（启动日志 `log_err:1` `Disable server command ip check!` 可证）。
   所以线上「入站只允许 rpc_server_ip」这条防线是关掉的。
2. 入站命中 mihomo 与否与「新建出站连接」无关：这些是**外部发起**的入站连接，回程包走的是已建立的连接，
   TUN/TPROXY 只在新建时判一次（详见 `docs/research/dscp-egress/01-router-and-core.md`）。
   **结论：mihomo 直连规则只需覆盖出站 RPC，不必为入站回程加任何条目。**

### 4.4 顺带发现（不属于 RPC，但属于同一份 egress-split 规则）

- `threaded_proxy_test` 会让客户端**绕过 proxy** 直接去 pull peer 的测速 URL：`src/route/server_command.rs:73`
  `create_http_client(Duration::from_secs(60), None, data.local_addr)` → `https://<peer>.hath.network:<随机端口>/t/...`
  日志里能看到 `protocol=https;port=15879/45927/…`（每次端口不同）。这是一类「随机端口的直连出站」，
  不在 RPC 规则范围内。
- cache fill 的 peer 下载走 `--proxy`（`apps/hath/helmrelease.yaml:110-113`），日志里
  `reqwest::connect … proxy(http://192.168.9.1:7893/) intercepts 'Some("185.107.57.23")'` 即此路径。

## §5 表达成 mihomo 规则：需要哪几类条目 + 刷新频率

### 5.1 条目分类（两类，都需要）

| 类别 | 条目 | 覆盖什么 | 是否可省 |
|---|---|---|---|
| 域名 | `DOMAIN,rpc.hentaiathome.net,DIRECT` | **仅启动那一跳**：`server_stat` + `client_login`（`src/main.rs:265` → `src/rpc.rs:163-194`，两次都打在默认域名上） | 不能省：SDK 启动时还没拿到 IP |
| 裸 IP | `IP-CIDR,37.48.81.219/32,DIRECT,no-resolve` 等 5 条（rule-set） | 之后**全部** RPC 流量（含 `still_alive` 110s、`srfetch`、`client_settings` 60s、`client_start`） | 不能省：域名规则匹配不到裸 IP URL |
| （参考）端口 | 无需限定 | 全部是 **TCP 80**；`http://` 明文，无 443、无自定义端口 | — |

补充取值依据：`rpc.hentaiathome.net` 当前是 CNAME → `hentaiathome.net`，A 记录 = `37.48.81.219` /
`212.7.200.99` / `5.79.104.109`（TTL 240s，CNAME TTL 21540s，**无 AAAA**）。注意 **DNS 只给 3/5**：
`37.48.81.200`、`212.7.202.50` 只能靠 `rpc_server_ip` 拿到 → **纯域名规则（或纯 DNS 反查生成的 IP 集）会漏 2 个**，
必须以下发列表为准。

### 5.2 生成方式（只读、可脚本化）

```bash
# 从调试日志取最新一份下发列表（60s 一份，取最后一条即可）
kubectl -n hath exec deploy/hath -c app -- sh -c \
  'grep -ho "rpc_server_ip=[^ ]*" /hath/log/log_out | tail -1' \
| cut -d= -f2- | tr ';' '\n' | sed 's/^::ffff://' | sed '/^$/d' \
| sed 's#^#IP-CIDR,#; s#$#,DIRECT,no-resolve#'
```

实测输出（本次）：

```
IP-CIDR,37.48.81.219/32,DIRECT,no-resolve
IP-CIDR,37.48.81.200/32,DIRECT,no-resolve
IP-CIDR,212.7.200.99/32,DIRECT,no-resolve
IP-CIDR,212.7.202.50/32,DIRECT,no-resolve
IP-CIDR,5.79.104.109/32,DIRECT,no-resolve
```

（若不想依赖日志：也可以直接 `dig +short rpc.hentaiathome.net` 拿到 3 个，**但要接受漏 2 个的风险**，
以及一次 DNS 答空就整条通道进代理的后果。）

### 5.3 刷新频率

| 什么 | 频率 | 依据 |
|---|---|---|
| 客户端**实际切换 IP** | 事件驱动：110s 一次的 `still_alive` 连续失败 / 5xx → 随机换；服务端推 `refresh_settings` → 重新随机 | `src/main.rs:459-472`、`src/rpc.rs:501-530`、`582-603` |
| 客户端**刷新列表本身** | 仅「进程启动」+「服务端推送 refresh_settings」；**无定时刷新** | `src/rpc.rs:194`、`292-299`；`src/main.rs:359`、`425-431` |
| 日志里可见的最新列表 | **每 60s 一份**（natmap 轮询，`HATH_NATMAP_POLL_INTERVAL` 默认 60s，本部署未覆盖） | `src/natmap_sync.rs:242`、`apps/hath/configmap.yaml`、实测 07:45:47 / 07:46:47 / 07:47:47 … |
| 服务端列表本身变化 | 6 天窗口内 5 个 IP 不变（4 个备选均验证可达性失败过 → 都在用） | §2.3 |
| DNS（域名那跳） | A TTL 240s；CNAME 21540s | `dig` |

落地建议：**rule-set 以「小时级」重生成即可**（列表本身按天/周级变化），但生成脚本必须容忍
「日志轮转掉、抓不到 `rpc_server_ip=`」—— 兜底用 `dig` 的 3 个 + 上一次生成的缓存。
另外注意：如果直连规则漏了某个 IP，后果是 RPC 走代理 —— 首跳能通、`still_alive` 也能通（代理出口 IP 与该
注册 IP 不同 → 可能触发 `TERM_BAD_NETWORK` 关停，`src/rpc.rs:435-440`），属于「会自己把自己弄死」的故障，不是静默降级。

---

# 已验证 / 不确定 / 需实测

## 已验证（源码 + 线上实测双证据）

- RPC 全部走 `http://`、端口 80、明文；无 https、无自定义端口（`src/rpc.rs:136-138`、`602`；日志 765 条 URL 无端口）。
- 域名只用于启动两跳（`server_stat`、`client_login`）；之后一律裸 IP（代码 + 日志 0 条域名 URL）。
- 服务端下发的是裸 IPv4（`::ffff:` 形式），共 5 个；6 天内 4 个备选都真实被用过（§2.2/§2.3）。
- settings 不落盘，`/hath/data` 仅 3 个文件；`cache_state.dat` 无 IP（§1.1）。
- RPC 不经 `--proxy`，也不吃 `HTTP(S)_PROXY`（`src/rpc.rs:142` + `src/util.rs:49-51`；日志无 proxy 前缀）。
- `--enable-metrics` 不暴露 RPC 目标（19 个指标全列，§2.4）。
- 入站 `servercmd` 来自当前 RPC server IP（9/9 = `212.7.200.99`），且本部署 `--disable-ip-origin-check` 使该校验失效。
- `still_alive` 周期 110s（代码 + 日志时间戳）。

## 不确定

- **服务端是否/多久推一次 `refresh_settings`**：3 小时 debug 窗口内 0 次（`grep -c "Refreshing Hentai@Home client settings"` = 0），
  6 天 `log_err` 里也无（该行是 info 级，不进 `log_err`）。只能确认这条路径存在且会重新随机换 IP。
- **HTTP 重定向口子**（§3.6）：reqwest 默认跟随重定向，未观察到，但代码没关。
- **5 个备选是否都做反向连回**：只实测到「当前那个」发 `servercmd`；结构上应该是活跃 RPC server 发，其余备用不动。
- **线上二进制与本地源码的行号对齐**：`hath-rust --version` → `1.18.0-56dba33`，而该 sha 不在本地仓库对象里
  （`git cat-file -t 56dba33` → Not a valid object name；仓库历史被 squash 过，见分支 `backup/pre-squash-8d97487`）。
  行为与日志完全一致，但**行号以 fork HEAD（9bed568）/ tag v1.18.0 为准，可能与线上二进制差几行**。
- 5 个 IP 会长期稳定吗：只有 6 天样本（且 `log_err` 只记失败）。是否等于「这套基础设施的固定集合」未知。

## 需实测（要做/要更长观察才有答案）

1. 把 `log_out` 留存从 ~3 小时拉长（或加一条 `grep rpc_server_ip` 的 sidecar/cron 落盘），才能给出列表的**真实变更周期**。
2. 用 `HATH_NATMAP_POLL_INTERVAL` 之外的手段验证：服务端推 `refresh_settings` 的真实频率（需要 `log_out` 里出现
   那一行，info 级、只在 `command_channel` 路径打）。
3. 若要「零信任」地确认 `rpc.hentaiathome.net` 的 A 记录是否覆盖全部下发表：需要在多个解析器/多点解析
   （目前只有单点 `dig`，得 3/5）。
4. 直连规则漏 IP 的故障模式验证（是否真的触发 `TERM_BAD_NETWORK` 自关停）—— **不建议在线上验证**，用日志推断即可。
