# 03 — hath-rust 出站打标 & 平台侧 DSCP 可行性（只读研究）

对象：`/root/clone/hath-rust`（fork，`ghcr.io/2017fighting/hath-rust`，v1.18.0 基线，`9bed568`）与
`/root/clone/home-ops`（Talos + Cilium 1.19.10）。目标：把「整机 MAC bypass」换成「按进程打 DSCP=4，路由器只对 DSCP=4 跳过代理」，从而 hath pod 可以调度到任意节点。

---

## 0. 结论（每条后面是证据编号）

**1. 出站 socket 共 6 条用途 / 7 个 reqwest client，全部收敛到一个构造函数 `src/util.rs:23 create_http_client`（reqwest 0.13.5 + rustls），没有任何一处能拿到裸 socket / fd。**
入站 server（`src/server/`）只 bind 监听，不主动连 peer。见 §1。
→ 想「在应用里打标」，改动点唯一（`create_http_client`），但**能力缺口在 reqwest/hyper-util，不在 hath-rust**。

**2. 应用内打标是最贵的一条路：必须 vendored 补 `hyper-util` + `reqwest` 两个 crate。**
reqwest 0.13.5 的 `ClientBuilder` 没有 tos/tclass/mark 接口（只有 `local_address`/`interface`/`tcp_user_timeout`/`dns_resolver`/`connector_layer`）；hyper-util 0.1.21 的 `HttpConnector` 有 `set_mark`(SO_MARK)/`set_interface`/`set_reuse_address`/`set_tcp_user_timeout`，**唯独没有 TOS**。底下的 `tokio::net::TcpSocket` 早就有 `set_tos_v4`/`set_tclass_v6`（Linux 可用），所以补丁点是明确的、但**补在两个上游 crate 里**，≈50 行 + `[patch.crates-io]` + 每次升级 rebase。见 §2.1。
`connector_layer` 不是后门：其 Response 类型是私有 `reqwest::connect::Conn`，且 TLS 握手在 connector 内部已完成 —— 连接后才设 TOS 会漏掉 SYN/ClientHello，而路由器的旁路判定恰恰看首个包。

**3. 推荐方案是 nftables 打标，应用 0 行改动**（两种形态，见 §2.2）：
- **B（改动最小，推荐先做）**：保留 `hostNetwork: true`，在**宿主 netns** 用一条 `meta skuid`/`socket cgroupv2` 匹配的 `ip dscp set 4` 规则；镜像需要一个固定的非 root uid。
- **A（更干净，但要改 inbound 路径）**：`hostNetwork: false`，在 **pod netns** 里全量打标（该 netns 只有本 pod 的 socket，规则天然精确），inbound 44388 改走 Service/NodePort/LB VIP。

**4. Talos 没有任何 egress / 打标能力，规则也不持久 —— 但你的表不会被 Talos 清掉。**
机器配置里的防火墙文档只有 ingress 三种：`NetworkRuleConfig`、`NetworkDefaultActionConfig`、`NetworkLinkIngressConfig`；egress 过滤（#13236）与声明式 nftables（#12383）都还是 open feature request。Talos 自己的 nftables 控制器只重建 `inet talos` 这一张表（`constants.DefaultNfTablesTableName = "talos"`），所以**独立表不会被 reconcile 掉**；但 nftables 只在内存里，**节点重启 / Talos 升级（=重启）后消失**，必须由特权 DaemonSet 在启动时补。见 §3。

**5. DSCP 能活着到路由器（对本方案成立），但有两处必须知道的「清零点」。**
- 单节点出公网：Cilium 只对 **remote endpoint** 做隧道封装，去路由器（WORLD）走 native + masquerade，不出隧道 → 无封装问题。
- masquerade **不碰 TOS**：cilium `bpf/lib/nat.h` 的 SNAT 只重写 `saddr/sport`（v1.19.10 的 `:945-947`，`IPV4_SADDR_OFF`）；内核 `nf_nat_core.c` 全文没有 `tos`。
- **跨节点 pod↔pod 的 VXLAN 会把 DSCP 清零**：cilium 组 tunnel key 时 `struct bpf_tunnel_key key = {}` 从不设 `key.tos`，内核 `vxlan_core.c` 取 `info->key.tos` 后过 `ip_tunnel_ecn_encap()` —— 该函数只搬 ECN 位。
- **代理是终点**：mihomo 是用户态代理，被代理的连接由 mihomo **新建 socket**（TOS=0），DSCP 不会穿过代理。所以「DSCP=4 → 跳过代理」的判定必须发生在路由器 PREROUTING/TPROXY 之前；打标只对「直连路径」有意义。
见 §4（含 4 段端到端 tcpdump 实测方法）。

**6. `l2-policy` 挡不住「换机器」，它根本不是那个约束。**
`infrastructure/cilium/l2-policy.yaml` 是 `CiliumL2AnnouncementPolicy`，作用只是把 **LB IP 的 ARP/NDP 宣告**限制在 `proxy=true` 的 cp-0/cp-1；hath 现在用 hostNetwork 根本不经过 LB，所以它既不阻止调度，也不阻止换节点。真正的 per-node 约束在**集群外**：路由器对 cp-2 的直连/MAC 策略。而且 home-ops 内部对「cp-2 从 LAN 是否可入站」有两种互相矛盾的说法（见 §5.3），落地前必须在路由器上复核。见 §5。

---

## 1. 出站 socket 路径清单（证据）

所有 reqwest client 都源自同一个构造函数：

```
src/util.rs:23   pub fn create_http_client(timeout, proxy: Option<Proxy>, local_addr: Option<IpAddr>) -> reqwest::Client
src/util.rs:32-45   ClientBuilder：user_agent / tls_backend_preconfigured / tcp_keepalive* / connect_timeout(5s)
                     / read_timeout(timeout/3) / timeout / pool_idle_timeout(3600s) / pool_max_idle_per_host(8)
                     / http1_title_case_headers / http1_only / .local_address(local_addr)
src/util.rs:47-51   proxy → builder.proxy(proxy)  否则 builder.no_proxy()
```

| # | 用途 | 代码位置 | 构造函数调用 | 代理 | local_addr |
|---|------|----------|--------------|------|------------|
| 1 | **RPC 控制面**（login / settings / fetch_queue / sr_fetch…） | 字段 `src/rpc.rs:37`，建 client `src/rpc.rs:142`，请求发送 `src/rpc.rs:530`，目标 `http://rpc.hentaiathome.net/15/rpc`（`src/rpc.rs:28`、`:138`，**明文 http**） | `create_http_client(600s, None, local_addr)` | **恒为 None ⇒ 永远直连**，`--proxy` 对 RPC 无效 | `args.host`（`src/main.rs:264` 传入） |
| 2 | 应用级共享 client（缓存填充 / peer 文件下载） | `src/main.rs:313` `AppState.reqwest`；使用 `src/route/cache.rs:200` | `create_http_client(30s, proxy.clone(), args.host)` | 有 | 有 |
| 3 | 缓存填充失败回退 | `src/route/cache.rs:229` | `create_http_client(30s, None, data.local_addr)` | 无（`err.is_connect()` 或第 2 次重试时切直连，`src/route/cache.rs:227-231`） | 有 |
| 4 | Gallery 下载（H@H peer 取图） | client 构造 `src/gallery_downloader.rs:108`（代理）/`:110`（直连）/`:159`（第 3 次回退直连）；实际请求 `src/gallery_downloader.rs:318-330`；`use_proxy = retry != 0 && proxy.is_some()`（`:106`） | 同上 | 首轮直连、重试走代理、最后回退 | 有（`:35`、`:44`） |
| 5 | Speedtest 自测客户端（打自己的 `/t/...` 端口） | `src/route/server_command.rs:73` | `create_http_client(60s, None, data.local_addr)`，注释明写 `// No proxy http client` | 无 | 有 |
| 6a | natmap 轮询（路由器 LAN API） | `src/natmap_sync.rs:163` `http`，用于 `http://192.168.9.1/natmap/<instance>.json`（`src/natmap_sync.rs:301`） | `create_http_client(10s, None, local_addr)` | 无（局域网） | 有 |
| 6b | e-hentai **web settings POST** | `src/natmap_sync.rs:164` `http_proxy`，目标 `https://e-hentai.org/hentaiathome.php`（`src/natmap_sync.rs:31`、`:337` 手写表单） | `create_http_client(10s, proxy, local_addr)` | 有（fork r1 的 natmap 硬化） | 有 |
| 7 | **入站** TCP 44388 | `src/server/mod.rs:127` → `bind()` `:243-255`（`TcpSocket::new_v4/v6` + `set_reuseaddr/set_keepalive/set_nodelay` + `bind`/`listen(512)`，**无 local_addr 绑定语义之外的选项**） | — | — | 监听地址 = `args.host` 或 `0.0.0.0`（`src/main.rs:324`） |
| 8 | **入站** HTTP/3 (QUIC/UDP) | `src/server/mod.rs:156` `quinn::Endpoint::server(quic_config, addr)`（`:153-156`，端口同 TCP，需 UDP 放通） | — | — | 同上 |

补充事实：

- `--host`（`src/main.rs:90`）一个参数兼任两职：监听地址 + 出站 `local_address`；不设 → 监听 `0.0.0.0`、出站不 bind。
- 没有 `TcpStream::connect` / `UdpSocket` / 裸 `quinn::Endpoint::client` 之类的直连 peer 代码：`grep -rn "UdpSocket\|Endpoint::client\|TcpStream::connect" src/` 无命中。
- 结论：**「所有出站」= 上面 1/2/3/4/5/6 全部经 `create_http_client`**，因此任何应用内改造都只需改这一个函数 + 6 处调用点；但改造所需的 API 在依赖里不存在（见 §2.1）。

---

## 2. 最小 patch：怎么给这些 socket 打 DSCP

### 2.1 应用内打标的真实成本（结论：不划算）

**(a) reqwest 0.13.5 没有 socket option 接口。** 查本地 crate 源（与 `Cargo.lock` 对齐：`reqwest 0.13.5`、`hyper-util 0.1.21`、`hyper 1.12.0`、`tokio 1.54.0`）：

```
~/.cargo/registry/src/*/reqwest-0.13.5/src/async_impl/client.rs
  :1710 local_address()      :1762 interface()         :1807 tcp_user_timeout()
  :2327 dns_resolver()       :2475 connector_layer()   :1462 read_timeout()
  grep "tos|tclass" → 无命中（没有 IP_TOS / IPV6_TCLASS / SO_MARK 入口）
```

**(b) hyper-util 0.1.21 的 `HttpConnector` 有除了 TOS 之外的一切。** `src/client/legacy/connect/http.rs`：

```
:294 set_nodelay   :300 set_send_buffer_size   :306 set_recv_buffer_size
:316 set_local_address   :346 set_connect_timeout   :371 set_reuse_address
:413 set_interface (→ SO_BINDTODEVICE，见 :880-886)
:433-447 set_mark (SO_MARK，"requires CAP_NET_ADMIN")
:451 set_tcp_user_timeout
:944  let socket = TcpSocket::from_std_stream(socket.into());   ← 补丁点：这里之后、connect 之前
grep "tos|tclass" → 无命中（0.1.21 没有任何 TOS 支持）
```

**(c) 底层能力已就绪**：

```
~/.cargo/registry/src/*/tokio-1.54.0/src/net/tcp/socket.rs
  :684 pub fn set_tos_v4(&self, tos: u32)      (IP_TOS)
  :591 pub fn set_tclass_v6(&self, tclass: u32) (IPV6_TCLASS)
```

**(d) `connector_layer` 不是后门**：`reqwest-0.13.5/src/async_impl/client.rs:2475` 的约束是
`L::Service: Service<Unnameable, Response = Conn>`，而 `Conn` 定义在私有模块（`src/connect.rs:1346`，`lib.rs` 不 `pub use`）—— 外部 layer 无法命名它、也无法从中取出 `TcpStream`；即使能，TLS 握手已在 connector 内完成（`ConnectorService::call` 返回的是完成握手的 `Conn`），此刻设 TOS 会漏掉 SYN + ClientHello。

**改动面估计（应用内方案）**

| 位置 | 内容 | 量 |
|------|------|----|
| vendored `hyper-util` | `Config` 加 `tos: Option<u8>` + `set_tos()`；在 `http.rs:944` 后按 family 调 `set_tos_v4`/`set_tclass_v6` | ~20 行 |
| vendored `reqwest` | `ClientBuilder::dscp(u8)` → 在 `src/async_impl/client.rs:928` 旁（`connector_builder.set_tcp_user_timeout(...)` 的位置）追加 `set_tos(...)` | ~12 行 |
| `Cargo.toml` | `[patch.crates-io] hyper-util/reqwest = { path = "vendor/…" }` | 2 行 |
| `hath-rust` | `create_http_client` 加 `dscp` 参数（`src/util.rs:23`）+ 6 处调用点（`rpc.rs:142`、`main.rs:313`、`gallery_downloader.rs:108/110/159`、`natmap_sync.rs:163/164`、`route/cache.rs:229`、`route/server_command.rs:73`）+ `--dscp` 参数（`main.rs:79-92` 的 Args） | ~15-20 行 |
| `Dockerfile*` | vendor 目录进构建上下文（现在是 `--mount=type=bind,target=.`，需要把 vendor 放进仓库） | 1 行 |
| **维护** | 每次 reqwest/hyper-util 升级都要 rebase 两个 private patch | 持续成本 |

结论：**动 vendored 依赖 = 是**（两个 crate），并且要维护。同一目标下的替代实现：

- **eBPF `sock_ops` + `bpf_setsockopt`**：内核允许在该钩子里设 TOS/TCLASS（`net/core/filter.c:5821` `case IP_TOS:`、`:5847` `case IPV6_TCLASS:`，都在 `sol_ip_sockopt()`/`sol_ipv6_sockopt()` 里，仅校验 `*optlen == sizeof(int)` 后走 `do_ip_setsockopt`）。按 pod cgroup attach ⇒ 应用 0 行、hostNetwork 也适用；但需要 bpfman/自建 DaemonSet，运维面比 nft 大。
- **LD_PRELOAD shim**：拦 `socket()` 后对 `SOCK_STREAM`/`AF_INET*` 立刻 `setsockopt(IP_TOS=0x10)`（~40 行 C + Dockerfile 1 行 `LD_PRELOAD`）。不改 Rust、不动 vendored crate，但属于隐式魔法，排查困难。

### 2.2 推荐：nftables 打标（应用 0 行）

`nft` 的 payload 支持 `ip dscp` / `ip6 dscp` 读写，且 `ip dscp set N` **只改高 6 bit，保留 ECN**（man page：`ip {version|hdrlength|dscp|ecn|...}` 与 `dscp` 说明在 netfilter manpage 第 5797/5843 段，示例 `ip forward ip dscp set 42` 在 8565 段；`ip6 dscp` 在 6141/6179 段）。所以**别用 `ip tos set 0x10`**（会把 ECN 清零）。

**方案 B（推荐先做）：保留 hostNetwork，在宿主 netns 按 uid 打标**

```bash
# 在节点上（由特权 DaemonSet 做，hostNetwork: true + privileged + NET_ADMIN）
nft add table inet hath-dscp
nft 'add chain inet hath-dscp out { type filter hook output priority mangle; }'
nft add rule inet hath-dscp out meta skuid <hath-uid> ip  dscp set 4
nft add rule inet hath-dscp out meta skuid <hath-uid> ip6 dscp set 4
```

- 前提：hath 进程要有**专属 uid**（当前镜像没有 `USER`，`Dockerfile`/`Dockerfile.tiny` 均以 root 跑；加 `USER 10000` 即可）。**这是本方案唯一的应用侧改动（1 行）**。
- 若不想动 uid：用 `socket cgroupv2 level N "<path>"` 匹配 pod cgroup（man page 4788-4796、4892-4896 示例），但 pod cgroup 路径含 pod UID（重建即变），需要 DS watch pod 反复改规则 —— 不如 uid 干净。
- 优点：**inbound 44388 的 hostNetwork 路径一个字都不用改**。缺点：规则与节点上其它 host 进程共享 `output` 链，必须精确匹配（uid/cgroup），否则会连 kubelet/etcd 一起打标。

**方案 A：`hostNetwork: false`，在 pod netns 里全量打标**

```yaml
# 在 hath 的 HelmRelease values 里
defaultPodOptions:
  hostNetwork: false
controllers:
  main:
    initContainers:          # 同 pod ⇒ 共享 netns，且先于 app 完成
      dscp-mark:
        image: { repository: nicolaka/netshoot, tag: <pin> }
        securityContext: { capabilities: { add: ["NET_ADMIN"] } }
        command: [sh, -c, 'nft add table inet dscp; nft "add chain inet dscp out { type filter hook output priority mangle; }"; nft add rule inet dscp out ip dscp set 4; nft add rule inet dscp out ip6 dscp set 4']
```

- 可行性：**可行**。同一 pod 的所有容器共享同一个 network namespace，init 容器写入的 nft 表在 `app` 容器里继续生效，且覆盖该 netns 的**全部出站**（hath 的 socket 全在此 netns，无旁路）。
- nftables 规则只在该 netns 存活期间存在；pod 重建即自动重建（init 容器再跑一次）—— 语义上比宿主 netns 更可控。
- 代价：inbound 不再是 hostNetwork。需要 `Service`（NodePort/LB VIP）+ 路由器侧 DNAT 目标改到该 VIP；注意 Cilium LB 的源地址保留（`externalTrafficPolicy`）与 hath 侧 `--disable-ip-origin-check`（`apps/hath/helmrelease.yaml:103`）的配合。
- PSA/Kyverno：`hath` 命名空间已是 `privileged`（`clusters/home/app-registry.yaml:113-117`），且 `infrastructure/kyverno-policies/` 只有 `registry-proxy-cache`，**没有**拦截特权容器的策略 ⇒ NET_ADMIN 不会被策略挡。

**两条路的共同前提（设计必答题）**：打标只能影响「直连」路径。若 hath 仍带 `--proxy http://…@192.168.9.1:7893`（`apps/hath/helmrelease.yaml:104-105`），那部分流量是去**路由器本机端口**的普通连接（不涉及旁路判定），而 mihomo 出站是新 socket（TOS=0）—— DSCP 到不了上游。所以「按 DSCP 旁路」只对 RPC（本来就直连，`src/rpc.rs:142`）、peer/gallery 的直连分支、以及 speedtest 自测生效；想彻底靠 DSCP 走直连，就得评估去掉 `--proxy`（注意 helmrelease 注释记录过 settings POST 直连曾在传输层失败，`apps/hath/helmrelease.yaml:84-87` —— 这件事必须先测）。

---

## 3. Talos 侧：自定义 nftables 规则怎么长期存在

### 3.1 Talos 机器配置里没有 egress / 打标入口（一手）

- Talos 的 host firewall **只有 ingress**：三种 config document ——
  - `NetworkRuleConfig`（`ingress` + `portSelector`）：https://github.com/siderolabs/talos/blob/main/pkg/machinery/config/types/network/rule_config.go:64（`Ingress IngressConfig`）；参考页 https://github.com/siderolabs/docs/blob/main/public/talos/v1.15/reference/configuration/network/networkruleconfig.md
  - `NetworkDefaultActionConfig`（只有 `ingress: accept|block`）：…/networkdefaultactionconfig.md
  - `NetworkLinkIngressConfig`（按接口 + 目的地址过滤**入向**）：…/networklinkingressconfig.md
- 指南原文（Ingress Firewall）："Talos Linux Ingress Firewall is a simple and effective way to limit network access to the services running on the host" —— 无 egress 语义：https://github.com/siderolabs/docs/blob/main/public/talos/v1.15/networking/ingress-firewall.mdx
- 社区请求仍 open：
  - #13236 "Support for Egress filtering in machine.network.networkRules"（open, 2026-04-28）https://github.com/siderolabs/talos/issues/13236 —— 明确说 hostNetwork pod 绕开 CNI、需要节点级 egress
  - #12383 "Declarative NFTables config documents"（open, 2025-12-10）https://github.com/siderolabs/talos/issues/12383 —— 其正文正好描述了本方案的处境："Relying on workarounds that break on reboot, upgrade, or network changes"

### 3.2 Talos 自己的 nftables 控制器不会清你的表（一手源码）

`internal/app/machined/pkg/controllers/network/nftables_chain.go`（https://github.com/siderolabs/talos/blob/main/internal/app/machined/pkg/controllers/network/nftables_chain.go）：

- `:70-71` 表名取 `constants.DefaultNfTablesTableName`，其值为 `"talos"`（`pkg/machinery/constants/constants.go:1482-1483`）
- `:127-138` 只删「本表里的链」（`if chain.Table.Name != ctrl.TableName { // not our chain`）
- `:143-198` 在自己的表里重建链 + 规则；`:201-202` 的 `conn.Flush()` 是**提交 netlink 事务**，不是 flush 规则集
- ⇒ 我们建 `table inet hath-dscp` / `inet dscp` 与 Talos 完全隔离，reconcile 不会碰它

### 3.3 但规则不持久（重启/升级必丢）

- Talos rootfs 不可变（docs "Immutable file system"：https://github.com/siderolabs/docs/blob/main/public/talos/v1.15/overview/what-is-talos.mdx:33；架构说明 `EPHEMERAL` 分区挂在 `/var`：…/learn-more/architecture.mdx:35），Talos 没有任何 nftables 恢复服务（没有 `/etc/nftables.conf`、没有 systemd、没有 iptables-restore 单元）。
- nftables 规则集是纯 kernel 内存状态 ⇒ **节点重启、Talos 升级（升级即重启）、kubelet 重装都不会保留**。
- 结论：**用特权 DaemonSet（`hostNetwork: true` + `privileged` + `NET_ADMIN`）在启动时幂等补规则**。它的自愈能力 = DS 的生命周期，比 Talos 的机器配置弱一档，但这是当前唯一可行形态（除非等 #13236/#12383）。
- 需要接受的风险窗口：Talos 升级 / DS 重启期间 hath 仍在跑但失去标记 ⇒ 它的直连流量被路由器当普通流量代理 ⇒ tracker 看到的 IP 变了（hath 侧会表现为 registered IP / connect_check 异常，而不是静默错误）。建议 DS 与 hath 用同一 nodeSelector，并让告警盯 `nft` 计数掉零。
- 另一个坑：若将来开启 Talos ingress firewall 或 Cilium Host Firewall，注意官方提示 "another tool that provides node level network filtering (e.g. Cilium Host Firewall) may take precedence in the nftables chain"（同一份 ingress-firewall.mdx）。当前 home-ops 未启用任何 `NetworkRuleConfig`（`grep -rn NetworkRuleConfig --include=*.yaml .` 无命中）。

### 3.4 若改成 `hostNetwork: false`，在 pod netns 里加规则是否可行

**可行，且覆盖该 pod 的全部出站流量**：pod 的所有容器共享一个 network namespace；netns 内 `type filter hook output priority mangle`（或 `postrouting`）看得到本 netns 内进程产生的每个包，写入的 DSCP 随包出 veth。实现最省事的是**同 pod 的 init 容器**（`NET_ADMIN`，netshoot 之类带 nft 的镜像）：它先于 app 容器运行，规则写入后 app 起来即生效；pod 重建时自动重跑，天然幂等。规则随 netns 销毁而消失，无需清理。

---

## 4. 打标后 DSCP 能否活着到路由器

路径（当前）：hath socket → Cilium `from-container` → SNAT（node IP）→ node `ens18` → Proxmox `vmbr0`（virtio）→ 交换机 → 路由器 `192.168.9.1` 的 PREROUTING。

### 4.1 出节点：不经过隧道（一手源码）

`bpf/bpf_lxc.c`（v1.19.10）：`:1448 info = lookup_ip4_remote_endpoint(ip4->daddr, cluster_id)`，只有 `info && info->flag_has_tunnel_ep` 才走 `:1325-1336 encap_and_redirect_lxc(...)`；目标 `192.168.9.1` 不是 cluster endpoint（identity = WORLD）⇒ 落回 native/重定向路径，**没有任何封装**。
（对照：跨节点 pod→pod 才会进 VXLAN，见 4.3。）

### 4.2 SNAT/masquerade 不动 TOS（一手源码）

- Cilium BPF SNAT（`bpf/lib/nat.h`，v1.19.10）：`__snat_v4_nat()` 只调 `snat_v4_rewrite_headers(..., tuple->saddr, state->to_saddr, IPV4_SADDR_OFF, tuple->sport, to_sport, ...)`（`:945-947`），即只写 saddr(offset 12) 与端口 + 校验和；IPv6 分支同理（`lib/nat6.h`）。`grep -n "tos" bpf/lib/nat.h` → 无命中。
- 内核 NAT 同样不看 TOS：`net/netfilter/nf_nat_core.c` 全文 `tos` 命中数为 **0**；`net/netfilter/nft_nat.c` 只用 `ip_hdr(skb)->saddr/daddr`（`:75/78/84/87`）算出 `nf_nat_setup_info` 的目标地址（`:125`）。`iptables -t nat MASQUERADE` 走同一套 nf_nat。
- home-ops 的实际形态：Cilium chart 1.19.10，`routingMode: ""` ⇒ `tunnel`（chart values `install/kubernetes/cilium/values.yaml:3067`），`bpf.masquerade: ~` ⇒ 默认 `false`（同文件 `:701-703`）⇒ 走 **iptables-nft MASQUERADE**。两条路都保留 TOS。
- Cilium 侧没有任何 DSCP 相关开关（对该 values.yaml `grep -n "tos\|dscp\|ecn"` 无命中）—— 既不会帮你打标，也不会清你的标。

### 4.3 跨节点 VXLAN 会清零 DSCP（一手源码 + 内核）

- Cilium 组 tunnel key 时把 TOS 留成 0：`bpf/lib/overloadable_skb.h:194-213 ctx_set_encap_info4()` 里 `struct bpf_tunnel_key key = {};`，只设 `tunnel_id/local_ipv4/remote_ipv4`；`ctx_set_encap_info()`（`:173-190`）只额外设 `tunnel_ttl`。`ctx_set_encap_info6()`（`:218-230`）同样。**`key.tos` 恒为 0。**
- 内核 VXLAN 用它：`drivers/net/vxlan/vxlan_core.c:2505 tos = info->key.tos;` → `:2587 tos = ip_tunnel_ecn_encap(tos, ip_hdr(skb), skb);` → `include/net/inet_ecn.h:46-51 INET_ECN_encapsulate(outer, inner)` 的实现是 `outer &= ~INET_ECN_MASK; outer |= (inner & INET_ECN_MASK)` —— **只搬 ECN 两位，DSCP 全清**。
- 影响面：仅 **跨节点的 pod↔pod 流量**（含经 LB VIP 落到另一节点 pod 的入向）。本方案的关键流量（pod→路由器）不经隧道 ⇒ 不受影响。
- 若哪天真要跨节点保留 DSCP：改成 `routingMode: native`（无封装），或给隧道路径打外层标（需要自己写 eBPF/cilium patch，非配置项）。

### 4.4 L2 路径上的清零风险

- Proxmox `vmbr0` 是 Linux bridge、node 的 `ens18` 是 virtio vnet：**纯 L2 转发，不改 IP 头**（无 QoS 配置时）。这一层风险可忽略，但要实测（见 4.6）。
- 物理交换机：未启用 QoS/DiffServ 的交换机同样不碰 TOS；**启用 QoS 且端口 "untrusted" 的交换机会把 DSCP 重写/清零** —— 这是厂商普遍的 trust-boundary 行为，其规范化依据见 RFC 2474 §7：
  > "The presumption is that DS domains protect themselves by deploying re-marking boundary nodes … Validating the value of the DS field at DS boundaries is sensible in any case since an upstream node can easily set it to any arbitrary value."
  > "Nodes MAY rewrite the DS field as needed to provide a desired local or end-to-end service."
  （RFC 2474，https://www.rfc-editor.org/rfc/rfc2474.txt，第 436-456 行附近）
- 无线桥接（若有 AP/无线 mesh 在 pod→路由器之间）：802.11 侧 DSCP 只有在 WMM/UP 映射配置后才保留，默认行为不可依赖 —— 列为「需要实测」。
- 运营商重写：对**本设计不相关**（判定点在路由器内侧的 PREROUTING，包还没出 WAN）。但要知道 DSCP 一旦离开家宽就不可信（RFC 2474 §7 同段）。
- 代理跳变（重点）：mihomo 是用户态代理，被代理的连接是**它自己新建的 socket**，TOS=0 ⇒ DSCP 不穿透代理。所以路由器必须在 PREROUTING 用 `ip dscp 4` 做旁路判定（例如 `ip dscp 4 meta mark set 0x…` 然后让 TPROXY/mangle 规则跳过该 mark），判定之后才轮到 mihomo。

### 4.5 端到端实测方法（4 段对比，推荐顺序）

生成标记的最省事工具（不依赖 hath）：临时 debug pod（netshoot / `kubectl debug --profile=netadmin`）里用 iputils 的 `ping -Q` 设 TOS：

```bash
# DSCP 4 == TOS 0x10（4<<2）
ping -c3 -Q 0x10 192.168.9.1
```

然后按顺序抓 4 个点，比对 `tos 0x10` 是否还在：

1. **pod netns 内**（方案 A 才有意义）：`nsenter -t <hath pid> -n nft list ruleset`，`tcpdump -n -i eth0 -v 'icmp or tcp'`
2. **节点出口**（关键分界点）：`tcpdump -n -i ens18 -v 'host 192.168.9.1 and (icmp or tcp[tcpflags] & tcp-syn != 0)'`
   —— 若这里是 `tos 0x10`，说明 nft 打标 + Cilium SNAT 都保住了
3. **路由器内侧**：`tcpdump -n -i br-lan -v 'host 192.168.9.12 and (icmp or tcp[tcpflags] & tcp-syn != 0)'`
   —— 若节点是 `0x10` 而路由器是 `0x0` ⇒ **中间（交换机/无线桥/Proxmox）被清**，与 k8s/Cilium 无关
4. **路由器上的计数法**（比逐包看更稳）：
   ```bash
   nft add rule inet mangle prerouting ip dscp 4 counter
   nft -s list chain inet mangle prerouting   # 看 counter 是否随 hath 流量增长
   ```
   icmp 用 `ip dscp 4` 也能匹配（DSCP 与协议无关）；若 counter 不涨而 tcpdump 有包 ⇒ 规则 hook/priority 放错位置。

补充自检：hath 侧的真实判据是**它登录时 tracker 看到的 IP**。做完标记后，把 pod 移到 cp-0 观察 `client_login` 是否仍从家宽 IP 出去（等价于「路由器确实没代理它」），这比抓包更贴近目标。

---

## 5. 「任意节点调度」的现有约束（l2-policy 到底是什么）

### 5.1 定义：`CiliumL2AnnouncementPolicy`，只管 LB IP 的 L2 宣告

`infrastructure/cilium/l2-policy.yaml:8-19`：

```yaml
apiVersion: cilium.io/v2alpha1
kind: CiliumL2AnnouncementPolicy
metadata: { name: default }
spec:
  loadBalancerIPs: true
  nodeSelector:
    matchExpressions: [{ key: proxy, operator: In, values: ["true"] }]
```

其注释（`:2-7`）说明动机并记录了实测：`.12:32419` NodePort 不可达、`.10:32419` 返回 404（2026-07-10）。
**它不是 CiliumNetworkPolicy，不做任何流量过滤，也不影响调度**：它只是让 Cilium 只在 `proxy=true` 节点（cp-0/cp-1）上为 LoadBalancer IP 发 ARP/NDP，避免 LB VIP 落到 LAN 不可达的 cp-2。

### 5.2 「换台机器」会不会被它挡住：不会

- hath 现在是 `hostNetwork: true`（`apps/hath/helmrelease.yaml:56-57`），**完全不经过 LB**，所以 l2-policy 与 hath 的 inbound 无关。
- 反过来说，如果按方案 A 改成 `hostNetwork: false` + Service/VIP：l2-policy 恰好提供了需要的形状 —— VIP 由 cp-0/cp-1 宣告（与 pod 落在哪个节点无关），Cilium 再把流量转给真正跑 pod 的节点。**这时 l2-policy 从限制变成助力**。
- 真正卡住「换机器」的是**集群外**的东西：
  - `CONTEXT.md:16`：**no-proxy** — "MAC-filtered by the router for direct internet; runs hath / qbittorrent / qbittorrent-private / lancache"
  - `terraform/main.tf:147-153`：cp-2 是 no-proxy 节点（路由器对 192.168.9.12 做 MAC 过滤），并靠 kubelet `register-with-taints: proxy=false:NoSchedule` 把普通负载挡在外面
  - `apps/hath/helmrelease.yaml:19-21`：调度到 cp-2、需要 toleration、"cp-2 is LAN-unreachable for ingress (l2-policy), so inbound 44388 uses hostNetwork"
  ⇒ 也就是说：**hath 被钉在 cp-2 的原因 = 路由器按节点/MAC 决定谁直连**。DSCP 打标落地后这条理由消失，`nodeSelector`/toleration 可以摘掉；剩下的唯一问题是 inbound：hostNetwork 的 44388 必须跟着节点 IP 走（路由器 DNAT 目标要么固定节点、要么改成 LB VIP）。

### 5.3 home-ops 内部对「cp-2 能不能从 LAN 入站」有两种说法（落地前必须复核）

> 下表前两行引用的 `docs/superpowers/` 记录已于 2026-12-16 删除（ADR-0087）——引文原样保留，源文件见
> `git log --diff-filter=D -- docs/superpowers`。保留下来的理由正是本节要说的事：当时同一个仓库里确实存在
> 这两种互相矛盾的说法，而它们是这份复核存在的起因。

| 出处 | 说法 |
|------|------|
| `docs/superpowers/specs/2026-07-09-app-foundation-design.md:51` | "router MAC-filters cp-2 (192.168.9.12) for direct internet, **preserving LAN access** (etcd peer sync, TrueNAS)" |
| `docs/superpowers/specs/2026-07-11-wave4-media-pipeline-design.md:17` | "cp-2 … **cannot be reached inbound from the LAN**. hostNetwork web UIs and hostPorts on cp-2 are therefore unreachable from the router/LAN" |
| `infrastructure/cilium/l2-policy.yaml:4-5` | "NOT reachable from the LAN for ingress (verified 2026-07-10: nodeport on .12:32419 → unreachable …)" |
| `apps/hath/helmrelease.yaml:20` | "cp-2 is LAN-unreachable for ingress (l2-policy)" ← **归因错了**：l2-policy 不产生这个效果，是路由器策略 |

既然后者被实测支持、而 hath 的 WAN **入向** 44388 又确实工作，最可能的真相是：路由器只放通「WAN→DNAT→.12」而拦掉「LAN→.12 的直连/端口」，而不是简单的双向隔离。**这条差异决定了「换节点后 inbound 怎么落」的具体做法，必须在路由器上逐条复核（一手，不在仓库里）。**

---

## 6. 已验证 / 不确定 / 需要实测

### 已验证（可直接引用）

1. hath-rust 的 6 条出站用途（7 个 client）与 2 条入站路径、proxy 与 local_addr 的真实取值 —— 见 §1（源码行号）。
2. `RPCClient` **永远直连**（`src/rpc.rs:142` 传 `None`）；`--proxy` 只影响缓存/gallery/natmap-settings —— 这是「为什么 MAC bypass 是当前唯一解」的直接原因。
3. reqwest 0.13.5 / hyper-util 0.1.21 **没有 TOS 接口**；tokio `TcpSocket::set_tos_v4/set_tclass_v6` 有 —— 本地 crate 源码（版本与 `Cargo.lock` 一致）。
4. `connector_layer` 无法用于此目的（私有 `Conn` + 握手已完成）。
5. Talos 防火墙只有 ingress 三种 config document；egress/声明式 nftables 是 open issue #13236 / #12383。
6. Talos 的 nftables 控制器只重建 `inet talos` 表 ⇒ 独立表不被清（源码）。
7. Cilium SNAT 只改地址（`bpf/lib/nat.h:945-947`，v1.19.10）；内核 NAT 源码无 `tos`。
8. Cilium 隧道 `key.tos` 恒 0（`bpf/lib/overloadable_skb.h:194-213`）+ 内核 `INET_ECN_encapsulate` 只搬 ECN ⇒ 跨节点 VXLAN 清 DSCP。
9. Cilium 只对 remote endpoint 封装（`bpf/bpf_lxc.c:1448`、`:1325-1336`）⇒ 出公网不封装。
10. `l2-policy` = `CiliumL2AnnouncementPolicy`，仅限制 LB IP 的 L2 宣告，不影响调度/不做过滤。
11. hath 命名空间 PSA 为 `privileged`，Kyverno 无特权拦截策略 ⇒ NET_ADMIN/privileged sidecar 可行。

### 不确定（推理成立但未取证到一手）

1. **hath 镜像是否需要非 root uid 才能用 `meta skuid` 匹配**：这是方案 B 的前提，属设计选择而非事实；不选它就得走 `socket cgroupv2`（pod UID 不稳定）。
2. **NFS/PVC 在用 `USER 10000` 后的写权限**（`hath-cache`/data PVC 由 TrueNAS NFS 提供）：取决于 Export 的 squash 设置，未验证。
3. **e-hentai 直连是否真的不可用**（`apps/hath/helmrelease.yaml:84-87` 记录 settings POST 直连在传输层失败）：若直连被阻断，则打标后仍需对 `--proxy` 流量保留代理 —— 这会影响「打标是否覆盖全部出站」的策略。
4. **Cilium LB（方案 A 的 inbound）是否保留源 IP**：取决于 `externalTrafficPolicy` 与 Cilium 版本的 SNAT 行为；hath 侧已 `--disable-ip-origin-check`，但 flood control 仍按源地址计数（`src/main.rs:322` `flood_control = !(disable_flood_control || disable_ip_origin_check)`）。
5. **Proxmox `vmbr0` / 具体交换机型号是否保持 TOS**：L2 理论上不改，但没有本环境的实测证据。

### 需要实测（按优先级）

1. **DSCP 端到端存活**（§4.5 的 4 段 tcpdump + 路由器 counter）：先做纯 `ping -Q 0x10`，绕开 hath 与 Cilium 变量。
2. **路由器 PREROUTING 是否真能按 `ip dscp 4` 旁路**：确认旁路发生在 TPROXY/mangle-redirect 之前，且 DNS 劫持路径（mihomo 拦 `:53`，见 `docs/adr/0005-cluster-dns.md`）不会把 hath 的 DNS 也拖回代理。
3. **cp-2 的 LAN 可达性真相**（§5.3）：在路由器上直接查规则/防火墙，决定「换节点后 inbound 的落点」。
4. **`meta skuid` 规则的实际命中面**（方案 B 落地后）：`nft list ruleset` + counter，确认没有把 kubelet/etcd 一起打标。
5. **Talos 升级/节点重启后 DS 恢复规则的时延**：决定 hath 是否需要「标记未就绪则不启动」的门闩。
6. **hath 是否仍需要 `--proxy`**（去掉后 `client_login`、`dl_fetch`、natmap settings POST 是否都还通）。
