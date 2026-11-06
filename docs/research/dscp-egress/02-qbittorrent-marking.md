# 02 — qBittorrent 出口 DSCP 标记：不改代码能做到吗

研究对象：`apps/qbittorrent-private`（linuxserver/qbittorrent `5.2.0-libtorrentv1`，`hostNetwork: true`，
`PUID=1000`），目标是让路由器按 **DSCP=4** 跳过 mihomo 透明代理，从而把 pod 从「按整机 MAC 放行」
解耦出来。本地源码：`/root/clone/qBittorrent`（HEAD = `release-5.3.0beta1-51-g8182ae071`，
`git describe` 输出，5.2 的对应行号单列）与上游 libtorrent tag。

---

## 结论

**能不改代码做到，但只靠 qBittorrent 自带的设置做不到。**

1. **qBittorrent 5.2 确实暴露了 libtorrent 的 `peer_dscp`**（GUI 高级设置 / WebUI API `peer_tos` /
   `qbittorrent.conf` 的 `Session\PeerToS`），默认值 `0x01`。所以「设置这一层」不缺接口。
2. **但这个设置的值是 TOS 字节，不是 DSCP**：libtorrent 把它当 TOS 写入 socket（`value & 0xfc`），即
   `TOS = DSCP << 2`。要 DSCP=4 必须写 **16（0x10）**，写 4 得到的是 DSCP=1（LE）。
3. **`peer_dscp` 的标记面有决定性缺口**：HTTP(S) tracker announce 用的是 `http_connection`
   自己的 socket，libtorrent 从不给它设 TOS —— PT 的 announce 恰好全在这一类。本仓库镜像跑的是
   libtorrent **1.2.20**，出向 TCP peer 的 SYN 也不带标记（TOS 只在连接完成回调里补）；
   libtorrent 2.0.11–2.0.15 更糟，出向 TCP 整条连接都标不上（`set_option` 发生在 `socket.open()` 之前，
   报错被吞掉）。
4. 因此真正的解决方案是**在节点上按 socket 归属打标**：pod 是 `hostNetwork`，它的 netns 就是节点的
   netns，所以节点 `output` 链里 `meta skuid 1000`（或更精确的 `socket cgroupv2 level N`）
   再加上 `ip dscp set 4`，一次性覆盖该进程**所有** socket：TCP/UDP、出向 SYN、入向回复、DHT、
   HTTP(S) announce。Talos 上规则不持久，用一个 privileged + hostNetwork 的 DaemonSet 反复 apply 即可
   （本集群多个 namespace 已 `enforce: privileged`，PSA 不挡）。
5. eBPF 可行（内核够），但只覆盖 `connect()` 方向的 TCP，入向 accepted socket 的回复和 UDP
   都要另配 hook，复杂度与失败面都高于一条 nft 规则 —— 不作为主路线。

推荐组合（互不冲突，值一致）：

```conf
# /var/qbittorrent-private/qBittorrent/qBittorrent.conf
[BitTorrent]
Session\PeerToS=16          # TOS 0x10 == DSCP 4, ECN 0（16 = 4 << 2）
```

```
# 节点 nft（示意，由 DaemonSet 下发；详见 Q3）
table inet qbt-dscp {
  chain out {
    type filter hook output priority -160; policy accept;
    meta skuid 1000 ip dscp set 4     # IPv4；有 IPv6 出口时再加一行 ip6 dscp set 4
  }
}
```

前者只对 libtorrent 自己的 socket 生效，后者兜住全部；两者叠加等价、幂等。

---

## Q1 — `peer_dscp` / `peer_tos` 到底作用于哪些 socket

### 1.1 名字与取值语义

- 上游 `include/libtorrent/settings_pack.hpp`：`peer_dscp` 的注释写「determines the DSCP field … of every
  packet sent to peers (including web seeds)」，紧接着 `peer_tos = peer_dscp` 作为向后兼容别名
  （[v2.0.11 `settings_pack.hpp#L1311-L1321`](https://github.com/arvidn/libtorrent/blob/v2.0.11/include/libtorrent/settings_pack.hpp#L1311-L1321)；
  RC_1_2 同样，`lt12_settings.hpp:1150-1160`）。
- 但实现是 TOS 字节语义，见 `include/libtorrent/aux_/set_traffic_class.hpp`：
  `s.set_option(dscp_traffic_type((v & 0xff) >> 2))` 只在定义了 `IP_DSCP_TRAFFIC_TYPE` 的平台（macOS/BSD）
  生效；Linux 走
  `traffic_class(v & 0xfc)`（IPv6，`IPV6_TCLASS`）或 `type_of_service(v & 0xfc)`（IPv4，`IP_TOS`）
  （[v2.0.11 `set_traffic_class.hpp#L43-L57`](https://github.com/arvidn/libtorrent/blob/v2.0.11/include/libtorrent/aux_/set_traffic_class.hpp#L43-L57)，
  `socket.hpp#L174-L192` 里 `type_of_service` 的 `level=IPPROTO_IP / name=IP_TOS`）。
- 上游 issue 用实测确认了这一点：「want DSCP 63 → must set 252 / 0x3c」
  （[arvidn/libtorrent#8129](https://github.com/arvidn/libtorrent/issues/8129)，仍未修；同一 issue 说文档不准）。
  ⇒ **qBittorrent 高级设置里那个 0–255 的「DSCP」框，其实是 TOS 字节**。

### 1.2 全部打标点（v2.0.11 全仓只有 4 处调用）

`grep -rn "set_traffic_class" src include`（v2.0.11 解包于 `/tmp/lt2/libtorrent-2.0.11`）结果：

| 位置 | 作用对象 |
| --- | --- |
| `src/session_impl.cpp:6392-6434`（`update_peer_dscp()`） | **监听 TCP socket**（`l->sock`）+ **监听 UDP socket**（`l->udp_sock->sock`） |
| `src/peer_connection.cpp:341-361`（`start()` 内 `if (!m_outgoing)`） | 入向 peer 连接（accept 后、数据前） |
| `src/peer_connection.cpp:384-400`（`start()` 内，`m_socket.open()` 之前） | 出向连接（见 1.4 的版本坑） |
| `src/settings_pack.cpp:287` | 仅默认值/回调注册 |

因为 **uTP、DHT、UDP tracker announce 全部复用「监听 UDP socket」**：

- uTP 发包含 `src/session_impl.cpp:2496-2518`（`send_udp_packet` → `listen_socket_t::udp_sock->sock`）；
- DHT 发包经 `session_impl.cpp:5882-5890` 把 `send_udp_packet_listen` 绑进 `dht_tracker`，最终
  `include/libtorrent/aux_/session_impl.hpp:1213-1227` → 同一个 `send_udp_packet`；
- UDP tracker announce 经 `tracker_manager` 的 `m_send_fun`，而这个 functor 就是
  `session_impl.cpp:532` 绑定的 `send_udp_packet_listen`（`tracker_manager::send()` 直调
  `src/tracker_manager.cpp:412-419`）。

⇒ **DHT / uTP / UDP tracker 都被覆盖**（"peer 专用" 的说法不成立，UDP 侧比文档还宽）。

例外（各自 `open()` 新 socket，与 `peer_dscp` 无关）：**LSD**（`src/lsd.cpp:116-135`，自建 UDP:6771
发 239.192.152.143 组播）、**UPnP/NAT-PMP**（`src/upnp.cpp:179-189`）、**HTTP(S) tracker**（下条）。
前两者只到链路本地/网关，对本用途无影响。

### 1.3 明确**不在**覆盖范围内的

- **HTTP / HTTPS tracker announce**：`http_tracker_connection::start()` 里
  `m_tracker_connection = std::make_shared<http_connection>(...)`
  （[`http_tracker_connection.cpp#L227`](https://github.com/arvidn/libtorrent/blob/v2.0.11/src/http_tracker_connection.cpp#L227)），
  而 `http_connection` 在
  [`http_connection.cpp#L325`](https://github.com/arvidn/libtorrent/blob/v2.0.11/src/http_connection.cpp#L325)
  用 `instantiate_connection(...)` **新建自己的 socket**；全仓没有任何地方对这条 socket 调
  `set_traffic_class`。PT 的 announce 基本是 HTTPS，**这条路径 100% 无标记**。
  （`tracker_req().outgoing_socket` 只用来 `bind_socket()` 选源地址/校验证书，不共享 socket。）
- 转发/无关流量：`meta skuid`、`set_traffic_class` 都只对本地 socket 有意义。

### 1.4 版本差异（决定本仓库镜像的行为）

| libtorrent | 出向 TCP peer | 依据 |
| --- | --- | --- |
| **1.2.19 / 1.2.20（本镜像）** | TOS 在 `peer_connection::on_connection_complete()` 里才补（`v1.2.20 src/peer_connection.cpp:6188-6199`）→ **SYN/握手不带标记**，之后的数据包带 | 上游 tag 源码 |
| 2.0.11–2.0.15 | 调用在 `peer_connection::start()` 里、`m_socket.open()`（`v2.0.11 src/peer_connection.cpp:423`）**之前** → `set_option` 在未 open 的 Asio socket 上失败（`bad_descriptor`），**整条出向 TCP 连接无标记** | ChangeLog 2.0.11 收录 PR #7696「apply DSCP/TOS to sockets before initiating the TCP connection」；[PR #8652](https://github.com/arvidn/libtorrent/pull/8652) 复述了该失败 |
| 2.1.1 起 | 修好：先 `open()` 再设 TOS 再 `async_connect()` | ChangeLog 2.1.1「fix peer DSCP marking on outgoing TCP connections」；[PR #8652](https://github.com/arvidn/libtorrent/pull/8652)（2026-07-26 merged） |

本仓库镜像的实际运行时：tag `libtorrentv1` 的 Dockerfile 从 `userdocs/qbittorrent-nox-static` 取
「tag 含 `v1.2`」的预编译二进制
（`linuxserver/docker-qbittorrent@libtorrentv1/Dockerfile:29-36`），`release-5.2.0_v1.2.20` 存在
⇒ qbittorrent-nox 5.2.0 + **libtorrent 1.2.20**。

相关长期 issue 仍 open：[#6812 "TOS isn't being applied"](https://github.com/arvidn/libtorrent/issues/6812)。

---

## Q2 — qBittorrent 5.2 是否暴露这个设置

**是。** 四个面都有（行号对 HEAD 与 `release-5.2.0` tag 分别给出）：

| 面 | HEAD | `release-5.2.0` |
| --- | --- | --- |
| 存储键 + 默认值 `0x01` | `src/base/bittorrent/sessionimpl.cpp:536`（`m_peerDSCP(BITTORRENT_SESSION_KEY(u"PeerToS"_s), 0x01)`） | `sessionimpl.cpp:488` |
| 传给 libtorrent | `sessionimpl.cpp:2192`（`settingsPack.set_int(lt::settings_pack::peer_dscp, peerDSCP())`） | `sessionimpl.cpp:2075` |
| 访问器 | `sessionimpl.cpp:5117-5128` | 同 |
| WebUI API `peer_tos`（读/写） | `src/webui/api/appcontroller.cpp:500` / `1208-1209` | `appcontroller.cpp:475` / `1142` |
| GUI 高级设置（0–255 spinbox，附 libtorrent 文档链接） | `src/gui/advancedsettings.cpp:771-775` | `advancedsettings.cpp:726-730` |
| WebUI Preferences 表单 | `src/webui/www/private/views/preferences.html:1724 / 2932 / 3467` | `preferences.html:1597 / 2725 / 3227` |

- `BITTORRENT_SESSION_KEY(name)` = `"Session/" name`（`sessionimpl.cpp:481`），落在 `[BitTorrent]` 节，
  Qt 写成 INI 后即 **`Session\PeerToS`**。
- 该设置自 **v4.3.4** 就有：`Changelog:1080`「FEATURE: Expose ToS setting from libtorrent (Chocobo1)」
  （PR [#14493](https://github.com/qbittorrent/qBittorrent/pull/14493)，需求 issue
  [#14420](https://github.com/qbittorrent/qBittorrent/issues/14420)）。
- 5.1 起改用新键名（PR [#23669](https://github.com/qbittorrent/qBittorrent/pull/23669)「Migrate away from
  old libtorrent setting」，`grep -S peer_dscp` 命中 `351b06555`），`peer_tos` 作为 API 字段名保留。

**有没有别的官方手段间接达成？** 没有可替代的：

- 「网络接口 / 绑定地址」只影响源地址与路由，不改 TOS；
- 「代理」相关设置（`Session\Proxy\*`）在这里用不上（透明代理在路由器，不在 qbt）；
- announce 端口/IP 之类与标记无关。

所以「完全不动 qBittorrent」也能靠节点侧规则达成（见 Q3）；但**只动 qBittorrent 的设置不行**，
因为 1.3 的 HTTPS announce 和 1.4 的出向 SYN 是源码层面的洞，不是配置问题 —— 也就是说
「只靠 app 自己打标」这条路**直接死掉**。

---

## Q3 — 在主机 netns 里按进程打标

前提成立：pod `hostNetwork: true`（`apps/qbittorrent-private/helmrelease.yaml:30`），即
pod 的 netns **就是**节点 netns；容器内进程未走 userns 重映射（全仓 `hostUsers` 只出现在
`infrastructure/agent-sandbox/sandbox.yaml` 的 CRD schema 里，没有任何 workload 设 `hostUsers: false`），
所以 `PUID=1000`（`helmrelease.yaml:53`）就是宿主机 uid 1000。

### 3.1 `meta skuid` — 从 Linux 3.13 起

- uapi 存在性：`NFT_META_SKUID` 在 v3.12 的 `include/uapi/linux/netfilter/nf_tables.h` 里**没有**，
  v3.13 里有 ⇒ 随 nftables 首次合并进入 **Linux 3.13**（nftables 0.9.8 的 `src/meta.c:646` 已有 `skuid`）。
- 语义与限制（`net/netfilter/nft_meta.c`，v6.18）：
  `nft_meta_get_eval_skugid()` 取 `skb_to_full_sk(pkt->skb)`，要求 `sk_fullsock(sk)`、
  `sk->sk_socket->file` 存在，然后取 **`sock->file->f_cred->fsuid`**
  （[`nft_meta.c#L133-L159`](https://github.com/torvalds/linux/blob/v6.18/net/netfilter/nft_meta.c#L133-L159)）。
  `skb->sk == NULL`（转发流量、无 socket 的包）时 `goto err` ⇒ 规则不匹配，只在本地生成流量上有效。
  这正好是我们要的：只打标记「本机 uid 1000 进程发出的包」。
- 用于 `output` 完全正当（`nft_meta_get_init` 对 `SKUID/SKGID` 无 hook 限制，`nft_meta.c:488-490`）。
- nft(8) 文档：`meta { … skuid | skgid … }`，含义「UID associated with originating socket」
  （[nft(8) METER/META 表](https://man.archlinux.org/man/nft.8.en.txt)，行 2000 / 2090 附近）。

### 3.2 `socket cgroupv2` — 从 Linux 5.13 起（需要 nft 1.0.x）

- uapi：`NFT_SOCKET_CGROUPV2` 在 v5.12 无、v5.13 有 ⇒ **Linux 5.13** 引入，且需要
  `CONFIG_SOCK_CGROUP_DATA`（`net/netfilter/nft_socket.c:41-56, 146-153`）。
- 评估路径：`nft_socket_eval()` 优先用 `skb->sk`（本地生成流量有值）→ `sock_cgroup_ptr(&sk->sk_cgrp_data)`
  → `cgroup_ancestor(level)` → 比较 cgroup id。`level` 由用户空间给了相对层级，内核用
  `nft_socket_cgroup_subtree_level()`（`current->nsproxy` 的 cgroup 根层级）换算。
- 用户空间：nftables 0.9.8 的 `src/socket.c` **没有** cgroupv2；1.0.6 有（`nft_socket.c:35-37`），
  nft(8) 记法 `socket cgroupv2 level NUM`。**具体从 1.0.0 还是 1.0.1 开始，未取到一手 release note**
  （见文末「不确定」）。
- 价值：能精确到「这个 pod 的 cgroup」，而不是「节点上 uid 1000 的所有进程」。本集群目前只有
  `apps/qbittorrent-private`、`apps/hath` 两个 hostNetwork pod（其余 app 是非 hostNetwork，其包不进
  节点 OUTPUT 链，不会被 `meta skuid` 误伤），所以 `skuid` 眼下够用；将来若再出现 uid 1000 的
  hostNetwork pod，就换 `socket cgroupv2`。

### 3.3 `ip dscp set 4` 在 output/postrouting 可行，且校验和自动更新

- nft(8)：`ip { … | dscp | … }` 是可写字段，payload statement 明说「alters packet content … to set ip DSCP」
  并给出例子 `ip forward ip dscp set 42`（nft.8 行 2721/2734、3687-3697）。
- 实现不是「改字段」这么简单：`nft_payload_set_eval()` 在写 payload 前，若
  `priv->csum_type == NFT_PAYLOAD_CSUM_INET` 就重算校验和
  （[`nft_payload.c#L900-L924`](https://github.com/torvalds/linux/blob/v6.18/net/netfilter/nft_payload.c#L900-L924)）。
  nft 用户空间对任何带 `checksum_key` 的协议头都会自动带上 csum 信息：
  `netlink_linearize.c:1012-1030` 用 `desc->templates[desc->checksum_key].offset` 填
  `NFTNL_EXPR_PAYLOAD_CSUM_OFFSET`，`checksum_type` 来自 `src/proto.c:754-755`
  （ip 的 `checksum_key = IPHDR_CHECKSUM`、`checksum_type = NFT_PAYLOAD_CSUM_INET`）。
  ⇒ 只写 `ip dscp set 4` 即可，IPv4 头部校验和自动修正，不需要额外 `csum` 表达式。
- 放在 `output`（比 `postrouting` 更早、早于任何 NAT）最省事；`postrouting` 同样可以（payload 写不限制
  hook），但要排在 SNAT 之前/之后都无妨 —— 见 Q5，NAT 不碰 TOS。

### 3.4 Talos 的内核版本与内核配置

| Talos | Linux | 一手来源 |
| --- | --- | --- |
| v1.11.3 | **6.12.52** | release notes `Linux: 6.12.52` |
| v1.12.0 | **6.18.1** | release notes `Linux: 6.18.1` |
| **v1.14.5（本仓库当前，`terraform/variables.tf:9`）** | **6.18.58** | release notes `Linux: 6.18.58` |

内核配置（`siderolabs/pkgs@release-1.14` 的 `kernel/build/config-amd64`）里与本方案相关的项都开着：

```
line 120: CONFIG_BPF_SYSCALL=y
line 226: CONFIG_CGROUP_BPF=y
line 229: CONFIG_SOCK_CGROUP_DATA=y     # socket cgroupv2 的前提
line 1480: CONFIG_NF_TABLES=y
line 1502: CONFIG_NFT_SOCKET=y          # socket 表达式（不是核心内建）
line 1585: CONFIG_NETFILTER_XT_MATCH_OWNER=y
```

⇒ 3.1 / 3.2 / Q4 所需的全部内核能力在 Talos 1.11 及以后都满足（连 6.12 都远超 5.13）。

### 3.5 持久化：Talos 没有 systemd / 没有 nftables 落盘 ⇒ 用 DaemonSet

Talos 是 immutable + squashfs，无 SSH shell、无 host 服务管理；`nftables` 包在 pkgs 里是
`--without-cli` 构建的（`release-1.12/nftables/pkg.yaml:25`、`release-1.14` 同），所以**别指望节点
rootfs 自带 `nft` 命令**（Talos 1.12 release notes 提到 rootfs 提供 `nft`，与 pkgs 配置不符，
列为「需要实测」）。可行且与仓库风格一致的做法：

```yaml
# 草图：infrastructure/qbt-egress-dscp/  (DaemonSet, Flux 管理)
# nodeSelector: 只跑在可能调度 qbt 的节点上（或全部）
spec:
  hostNetwork: true          # 与 qbt pod 共享同一个 netns → nft 改的就是节点 netfilter
  hostPID: false
  containers:
    - name: nft
      image: <内部镜像源>/alpine/nftables:1.x   # 自带 nft 二进制，别依赖 rootfs
      securityContext: { privileged: true }     # 或 capabilities: { add: [NET_ADMIN] }
      command: ["/bin/sh","-c"]
      args:
        - |
          while true; do
            nft -f /etc/qbt-dscp.nft || echo "apply failed"
            sleep 60          # 幂等重放：Talos/CNI 重启后自动补回
          done
```

- 规则表独立命名（`table inet qbt-dscp`），不碰 Cilium 的 `cilium` 表；Cilium 的清理只处理自己的表，
  但重放循环把「谁清了我的表」这类事故变成一分钟内自愈。
- `priority -160`（比 `mangle` 的 -150 更早）保证在任何策略路由/fwmark 判定之前就打上标（本节点没有
  TPROXY，仅作防御）。也可以直接 `priority 0`，效果一样。
- PSA：本仓库已有多个 namespace `pod-security.kubernetes.io/enforce: privileged`
  （`clusters/home/app-registry.yaml:115-117` 等），privileged DaemonSet 不违规。

### 3.6 副作用与注意点

- `meta skuid 1000` 会覆盖该 uid 在**节点 netns**里的**全部** socket：qbt 的 TCP/UDP、WebUI 响应、
  DNS 查询（如果 qbt 自己解析）都会被标 DSCP 4。对本用途无害（路由器只对 DSCP=4 跳过代理），
  但要知道「被标记 ≠ 只标 PT」。
- 只影响 hostNetwork pod 与节点进程；普通 pod（veth→cilium）不经过 host OUTPUT 链，
  因此不会被误标（这也是本集群 uid 1000 遍地都是却仍安全的原因）。
- 规则对**已建立**的连接同样生效（nft 是逐包匹配），不像 socket 选项只在建立时设置一次。

---

## Q4 — eBPF 路线

### 4.1 `BPF_CGROUP_SETSOCKOPT`：Linux **5.3**

- uapi 证据：`include/uapi/linux/bpf.h` 中 `BPF_CGROUP_GETSOCKOPT/BPF_CGROUP_SETSOCKOPT` 在 v5.2 **不存在**，
  v5.3 起存在。
- 实现证据：`kernel/bpf/cgroup.c:977`（v5.3）定义 `__cgroup_bpf_run_filter_setsockopt()`；
  挂载点在 `net/socket.c:2062`（v5.3）`__sys_setsockopt()` 里 `BPF_CGROUP_RUN_PROG_SETSOCKOPT(...)`，
  宏定义见 `include/linux/bpf-cgroup.h:297-303`。
- 语义限制（关键）：它只能在**应用本来就要调用 `setsockopt()`** 时改写参数，**不能凭空根据进程
  自己加一个 IP_TOS**。libtorrent 确实会调 `setsockopt(IP_TOS)`，所以这个 hook 只在
  「想统一改写它设的值」时有用；对 1.3 的 HTTPS announce（从不调 setsockopt）毫无帮助。

### 4.2 更实用的是 `cgroup/connect4` + `bpf_setsockopt(IP_TOS)`

- `SEC("cgroup/connect4")` 里可用的 `bpf_setsockopt`：`_bpf_setsockopt()` 对 `SOL_IP` 白名单只有
  `IP_TOS` 一项，走 `do_ip_setsockopt()`（`net/core/filter.c:5516-5540`，v6.18；`sol_ip_sockopt`）。
  `bpf_sk_setsockopt`（限制版，供 cgroup/setsockopt 用）也复用同一 `_bpf_setsockopt`
  （`net/core/filter.c:5635-5650`）。
- 覆盖范围：**只覆盖调用 `connect()` 的 TCP 客户端 socket**。
  - 不覆盖 **accepted（入向 peer）连接的回复** —— qbt 的入向 peer 数据回程会以 DSCP 0 出去，
    被路由器代理，等于入向 peer 全废；
  - 不覆盖 **UDP**（DHT/uTP/UDP tracker 走监听 socket，没有 `connect()` 可挂；
    `BPF_CGROUP_UDP4_SENDMSG` 是另一个 hook，`bpf_setsockopt` 只能在 sendmsg 时逐 sk 设置，
    工程上比 nft 复杂得多）。
- 判定：**eBPF 不如 nft 稳**。差别不在「内核够不够」（Talos 6.12/6.18 远远够），而在覆盖面：
  nft 的 `output` 链对**每一个包**都跑，不关心 socket 生命周期；BPF cgroup 程序按 hook 分片，
  TCP/UDP/出向/入向要分别写。除非已经有 Cilium 侧的定制 datapath 需求，否则不建议。

---

## Q5 — TOS 打上之后会被 conntrack / SNAT 抹掉吗

**不会。** 三条独立证据：

1. **conntrack 不存 TOS**：`struct nf_conn`（`include/net/netfilter/nf_conntrack.h`，v6.18）里与元数据
   相关的字段只有 `mark`、`secmark` 和 `nf_ct_ext`，**没有 tos/dscp 字段** —— 连接跟踪根本不记录它，
   也就谈不上覆盖或"恢复"成一个旧值。
2. **NAT 只改地址/端口**：`net/netfilter/nf_nat_proto.c` 全文 **0 次** 出现 `tos`；
   `nf_nat_manip_pkt()`（`nf_nat_proto.c:376-400`）→ `nf_nat_ipv4_manip_pkt()`，只按 conntrack 反推的
   tuple 改 saddr/daddr 与 L4 端口并重算校验和。`nf_nat_core.c` 里同样 0 次 `tos`。
3. **整条栈里唯一会写 TOS 字节的通用代码是 ECN，而它只动最低 2 位**：
   `include/net/inet_ecn.h:18` `INET_ECN_MASK = 3`，`IP_ECN_set_ce()`（同文件 77-107）是
   `iph->tos = (iph->tos & ~INET_ECN_MASK) | ...`。DSCP 是 TOS 的高 6 位，不受影响。
   （`ip dscp set` 自身也只写 6 位并保留 ECN 位，`src/proto.c:773` 的 `HDR_BITFIELD("dscp", &dscp_type, 8, 6)`。）

补充：socket 上的 TOS 是怎么进到包头的 —— `net/ipv4/ip_output.c:1459`
`iph->tos = (cork->tos != -1) ? cork->tos : READ_ONCE(inet->tos)`（`__ip_make_skb`），
`:548`（`__ip_queue_xmit` 传 `inet_sk(sk)->tos`）；`IP_TOS` 的 setsockopt 落点在同文件 `:1649`。

**真正的风险不在内核，而在路由器**：mihomo 的 TPROXY 是「用户在用户态重新发起连接」，
被代理的流量的 TOS 由 mihomo 自己的 socket 决定（通常是 0）。所以 DSCP=4 的"直连"流量必须
真的走 routed/NAT 转发（TOS 原样保留），而一旦被判进代理就再也不会"带标出去"。
这也是为什么规则必须**在节点发包时**就打上（`output` 链），而不是指望路由器侧补救。

---

## 已验证 / 不确定 / 需要实测

### 已验证（一手源码或官方 release notes）

- libtorrent 的 `peer_dscp` = TOS 字节（`& 0xfc`），`peer_tos` 是别名：源码 + issue #8129。
- 标记点只有 4 处：监听 TCP、监听 UDP、入向 peer、出向 peer；uTP/DHT/UDP-tracker 因共享监听
  UDP socket 而**被**覆盖；HTTP(S) tracker/LSD/UPnP 各自建 socket，**不被**覆盖
  （`http_connection.cpp:325`、`lsd.cpp:116`、`upnp.cpp:179`）。
- 本镜像 = qbt 5.2.0 + **libtorrent 1.2.20**（linuxserver `libtorrentv1` 分支 Dockerfile +
  `release-5.2.0_v1.2.20`）；1.2.20 的出向 TOS 在 `on_connection_complete()` 才设置 ⇒ SYN 无标记。
- 2.0.11–2.0.15 出向 TCP 完全标不上（`start()` 里 set_option 早于 `open()`，PR #8652 复述）；
  2.1.1 修复。上游 ChangeLog 条目均已核对。
- qBittorrent 5.2 的暴露路径四处齐全（conf 键 `Session\PeerToS`、API `peer_tos`、GUI、WebUI 表单），
  默认 `0x01`，自 v4.3.4 起。
- `meta skuid`：Linux 3.13 起（uapi 对比 v3.12/v3.13），取 `f_cred->fsuid`，无 socket 时不匹配。
- `socket cgroupv2`：Linux 5.13 起（uapi 对比 v5.12/v5.13），需 `CONFIG_SOCK_CGROUP_DATA`。
- `ip dscp set` 是 payload statement，自动带 IPv4 头校验和更新（proto.c → netlink_linearize.c →
  nft_payload.c 三处串起来）。
- Talos 内核：1.11.3 = 6.12.52、1.12.0 = 6.18.1、1.14.5 = 6.18.58；内核配置相关项全为 `=y`。
- `BPF_CGROUP_SETSOCKOPT` = Linux 5.3（uapi + `net/socket.c:2062`）；`bpf_setsockopt` 的 `SOL_IP`
  只允许 `IP_TOS`。
- conntrack 无 TOS 字段、NAT 不碰 TOS、ECN 仅 2 位 ⇒ TOS 逐跳保留到路由器。

### 不确定

1. **nftables 用户空间 `socket cgroupv2` 的首个版本**：0.9.8 无、1.0.6 有；具体 1.0.0 还是 1.0.1
   （git.netfilter.org 被反爬挡住，未取到 release note）。
2. **Talos rootfs 是否带 `nft` CLI**：pkgs 里 `nftables` 是 `--without-cli`，但 Talos 1.12 release notes
   声称已提供 `nft` 以支持 shell 出去调 nft 的 CNI。二者矛盾，未在真机上核对。
3. **mihomo/nikki 侧是否能按 DSCP 匹配并 DIRECT**（本文件只研究"打标"侧）。这是整个方案的必要另一半，
   未验证 nikki 的规则语法/内核模块是否支持 `dscp`。
4. qbt 高级设置里那个框的 UI 文案是「DSCP」，而语义是 TOS 字节 —— 5.3 版是否已修正文案未追。

### 需要实测（在真机上，一次性 10 分钟）

```bash
# 1) 确认镜像里的 libtorrent 版本（预期 1.2.20）
kubectl -n qbittorrent-private exec deploy/qbittorrent-main -- /app/qbittorrent-nox --version

# 2) 写入 PeerToS=16 并重启后，看节点出口包是否带 DSCP 4
#    （只看 peer 端口流量：DSCP 应为 4；HTTPS announce 预期仍是 0 —— 这正是要 nft 的原因）
talosctl -n <node> pcap -i eth0 -f /tmp/x.pcap   # 或节点上 tcpdump -ni any 'ip[1] & 0xfc == 16'

# 3) 下发 nft 规则后，确认 uid 1000 的所有流量都带 DSCP 4（含 8082 WebUI、443 announce）
kubectl -n <ns> exec ds/qbt-egress-dscp -- nft list ruleset
kubectl -n <ns> exec ds/qbt-egress-dscp -- nft --version

# 4) 反向验证 skuid 匹配面：确认 app 进程的宿主机 uid 真是 1000
kubectl -n qbittorrent-private exec deploy/qbittorrent-main -- \
  sh -c 'for p in $(pgrep qbittorrent-nox); do awk "/^Uid:/{print \$2}" /proc/$p/status; done'   # 期望 1000

# 5) 路由器侧：确认 DSCP=4 命中「直连」规则，且非 4 的 qbt 流量确实被代理
```

**下一步依赖**：若第 (2) 步证明 announce 与出向 SYN 确实无标记（预期如此），则 `PeerToS` 只能算
「猜到会被误判的安全网」，节点 nft 规则是唯一可靠手段；那就要在 `infrastructure/` 新建组件
（privileged hostNetwork DaemonSet）并按 ADR 流程记录，而不是塞进 `apps/<ns>/`。
