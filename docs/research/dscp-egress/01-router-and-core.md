---
title: DSCP 出口分流 —— nikki 的 nft 规则、DNS 路径，以及裸 mihomo 的实现方式
date: 2026-12-01
scope: OpenWrt + nikki（透明代理） / mihomo 核心 / Linux fib rules
sample: 本机克隆 /root/clone/OpenWrt-nikki（含未跟踪的 nikki-config = 路由器 UCI 快照）、/root/clone/mihomo、/root/clone/mihomo-headless-worker
status: 研究（只读），不含改动
---

# 结论（先看这里）

**0. 你的实际形态是 TUN，不是 redirect。** `nikki-config:145` `option tcp_mode 'tun'`、`nikki-config:184`
`option udp_mode 'tun'`（`redir_port=7891` 在这个形态下不参与分流），并且只有白名单端口才进代理：
`nikki-config:178` `proxy_tcp_dport '21 22 80 110 143 194 443 465 853 993 995 8080 8443'`、
`nikki-config:179` `proxy_udp_dport '123 443 8443'`。所以「DSCP 绕过」实际只需要影响**这些端口上的 tcp/udp**。

**1. `bypass_dscp` 生成的是 4 条 `return`，落在 `inet nikki` 表的 4 张链里，全部用 `ip dscp` / `ip6 dscp`
精确匹配（nft 的 `dscp` 是完整 6 bit）。tproxy/tun 形态下真正生效的只有 mangle 的两张链
（prerouting + output）；redirect 形态额外在 nat 的两张链（dstnat + output）里各有一份 —— 因为
redirect 的动作发生在 nat 链，mangle 链的 `return` 只能阻止打 mark。DSCP 判定永远排在
`bypass_fwmark` 之前（`hijack.ut:521-525`、`553-557`、`587-591`、`614-618`），两者都是 `return`，
不是 `accept`。**

**2. DSCP=4 的流量不绕过 DNS 劫持。** 两条 nat 链里 DNS 劫持的 `jump` 都排在 DSCP 之前
（`hijack.ut:510` 在 `521` 前；`hijack.ut:576` 在 `587` 前），而 mangle 链里根本没有 DNS 逻辑。
所以被打标设备的 53 端口照样被 `redirect to :1053` 送进 mihomo DNS；redir-host 下解析路径是
**客户端 → (nat 重定向) → mihomo DNS :1053 → nameserver-policy 选出的上游**，dnsmasq 对来自
`lan_inbound_device` 的 53 查询完全不在路径上。你的 MAC 项恰好是 `dns=1`（`nikki-config:218`），所以换成 DSCP 后这
一点**没有变化**；反过来说，`bypass_dscp` 本身并没有「放行 DNS」的能力。

**3. 换裸核后，DSCP 绕过是「一行内核策略」，不是核心功能。** mihomo 核心没有任何 DSCP 维度的
分流/豁免开关（`DSCP` 规则类型只在 tproxy 的 **UDP** 入站被填充，见 §3.6）。可行且最干净的实现：
**tun + `auto-route: true` + `auto-redirect: false`，再加一条优先级小于 9000 的 `ip rule`**
（`ip rule add pref 8999 dscp 4 lookup main`，或旧内核用 `tos 0x10`）。tproxy 形态则必须把
`ip dscp 4 return` 写进**执行 tproxy 的同一条链**里 —— 因为 nftables 的 `return`/`accept` 都
不会阻止同一 hook 上后续的 base chain，所以「另开一张表抢先 return」是无效的。

**4. 结论：MAC → DSCP 这条路是可行的，但「随时换掉 nikki」还差一层胶水。** DSCP 的收益是
把「身份」从 MAC 变成包标签：nikki 原生支持，裸核只需要一条 `ip rule`（tun）或一条 nft 规则
（tproxy）。但换裸核后要自己补 nikki 现在替你做的整套基础配置（DNS 劫持、端口白名单、私网排除、
按 uid/cgroup 豁免、fw4 放行 tun、进程监管…逐项见 §3.7 的表和 §4 的落地清单）。另外：**mihomo 其实有 MAC 维度的
豁免**（`tun.exclude-mac-address`），但要求 `auto-route` + `auto-redirect` 都打开，等于把分流
交给核心 —— 这正是 nikki 刻意关掉的那套（`nikki.init:193/196`），所以「mihomo 没有 SRC_MAC 之类
的规则」这句话只在 nikki 的架构里成立。

---

# 1. `bypass_dscp` 到底生成了什么

## 1.1 集合与数据来源

- UCI 读取：`nikki/files/ucode/hijack.ut:118` `const bypass_dscp = uci_array(uci.get('nikki','proxy','bypass_dscp'))`
- nft 集合：`hijack.ut:246-255`
  ```
  set bypass_dscp { type dscp; flags interval; auto-merge; elements = { 4 } }
  ```
  `type dscp` 是 nftables 原生类型（0-63、可写 `CS1`/`AF11` 等符号），因此 `ip dscp @set` 匹配的是
  **完整 6 bit**，不存在 §3.4 里 `ip rule tos` 的位数问题。
- LuCI 入口：`luci-app-nikki/htdocs/luci-static/resources/view/nikki/proxy.js:189-190`
  （`Bypass DSCP`，`datatype = range(0,63)`）。
- 上游默认值就是 4：`nikki/files/nikki.conf:181` `list 'bypass_dscp' '4'`（`git blame` → `a5d23d1`，
  作者提交），也就是说这个开关在全新安装时就等于你现在设的值。

## 1.2 四条规则的位置（原文）

| # | 链 | 类型 / hook / priority | 模板行 | 出现条件 |
|---|---|---|---|---|
| 1 | `nat_output` | `type nat hook output priority filter`（0） | `hijack.ut:521-522` | **仅** `tcp_mode == redirect` |
| 2 | `mangle_output` | `type route hook output priority mangle`（-150） | `hijack.ut:553-554` | 所有模式（`router_proxy` 下恒有） |
| 3 | `dstnat` | `type nat hook prerouting priority dstnat + 1`（-99） | `hijack.ut:587-588` | **仅** `tcp_mode == redirect` |
| 4 | `mangle_prerouting_lan` | `type filter hook prerouting priority mangle`（-150） | `hijack.ut:614-615` | 所有模式（`lan_proxy` 下恒有） |

规则正文（`{}` 内是模板条件，你的 profile 没有 `fake-ip-range`，因为 enhanced-mode 是 redir-host，
所以该条件不成立）：

```
meta l4proto { tcp, udp } ip  dscp @bypass_dscp  counter return
meta l4proto { tcp, udp } ip6 dscp @bypass_dscp  counter return
```

链/优先级的定义位置：`hijack.ut:502-503`（nat_output）、`538-539`（mangle_output）、
`561-562`（mangle_prerouting_router，priority `mangle - 1` = -151，**没有** DSCP 规则）、
`573-574`（dstnat）、`604-605`（mangle_prerouting_lan）。

三条静态事实：

- **匹配的是报文自身的 DSCP**（`ip dscp` / `ip6 dscp`，v4/v6 各一条），不是 mark、不是 socket 属性。
- **是 `return`，不是 `accept`**（都带 `counter`，所以能在路由器上用 `nft list chain` 看命中数）。
- **只匹配 `meta l4proto { tcp, udp }`** —— ICMP 不在这条规则里；不过 nikki 的 mark 逻辑
  （`hijack.ut:619` / `558`）同样只管 tcp/udp，所以 ICMP 本来就不会进 tun。

## 1.3 三种模式下的生效路径（为什么 redirect 需要两份）

在 `inet nikki` 里每个报文经过的 base chain 顺序是：
`mangle_prerouting_router`(-151) → `mangle_prerouting_lan`(-150) → `dstnat`(-99)，
以及本机发包的 `mangle_output`(-150) → `nat_output`(0)。

- **tun / tproxy**：决定「进不进代理」的动作（`meta mark set ... accept` 或 `tproxy to :port`）就在
  `lan_tun` / `lan_tproxy` 里，而这两个链是 `mangle_prerouting_lan` 在 `hijack.ut:619` 用
  `meta l4proto vmap {...}` 跳进去的；DSCP 的 `return` 在 614-615 行，**在跳转之前**，所以整链被跳过
  → 不打标记 → 不进 tun，或者不做 tproxy。本机流量同理：`mangle_output` 553-554 在 558 行的
  `vmap` 跳转之前。
- **redirect**：真正的 `redirect to :7891` 发生在 nat 链（`lan_redirect`，由 `dstnat:592` 跳入；
  本机由 `nat_output:526` 跳入），而 mangle 链的 `return` 只影响 mark —— 所以模板在
  `dstnat:587-588` 和 `nat_output:521-522` 里又各放了一份 DSCP 判定。两份都必须有：mangle 那份管
  mark/tun/tproxy，nat 那份管 redirect。

因此：**「DSCP 在三种模式下都生效」成立，但生效点不同（redirect 4 处，tproxy/tun 2 处）。**
在你的 tun 形态里，实际只有 `mangle_prerouting_lan`（LAN 侧）和 `mangle_output`（路由器自身）
这两条链里的 DSCP 判定在起作用；nat 侧的两份因为 `{% if (tcp_mode == 'redirect') %}` 根本没生成。

## 1.4 与 `bypass_fwmark` 的顺序

四处都是 DSCP 在前、fwmark 在后，两者都是 `return`：

```
551-552  meta nfproto ... th dport != @proxy_dport ... return     # 端口白名单（先）
553-554  meta l4proto {tcp,udp} ip dscp @bypass_dscp ... return   # DSCP（先于 mark）
555-557  meta mark & <mask> == <mark> counter return              # fwmark
```

同一顺序在 `521-525`、`587-591`、`614-618` 重复。**在你这份配置里 `bypass_fwmark '66' '0x42'`
实际是同一个值**（十进制 66 = 十六进制 0x42），`hijack.ut:120-131` 不带 `/mask` 时默认
`mask = 0xFFFFFFFF`，于是生成两条等价规则（`meta mark & 0xFFFFFFFF == 66`），其中一条是多余的。

## 1.5 五个容易踩的边界

1. **端口白名单在 DSCP 之前**（`551-552` / `612-613`）：只有落在 `proxy_tcp_dport` /
   `proxy_udp_dport` 里的端口，DSCP 判定才有意义；其它端口本来就已经直连。
2. **私网在更前面**（`547-550` / `608-611`，`reserved_ip`/`reserved_ip6`）：打不打 DSCP 都不代理。
3. **`fake-ip-range` 目标被排除**（`521`/`553`/`587`/`614` 里的 `ip daddr != <fake_ip_range>`）：
   你这份 profile 没有该项（enhanced-mode=redir-host，`mihomo-headless-worker/src/config.ts:495`
   写死 `'enhanced-mode': 'redir-host'`），所以条件不成立。但这也意味着**一旦把 mihomo 切回 fake-ip，
   DSCP 绕过对 fake IP 目标会失效**（连接指向 198.18/16，本来也只有核心能处理）。
4. **DNS 端口不走这条路**：见 §2。
5. **`return` 只结束本链**：在 base chain 里它以 policy（accept）结束本链、继续走同一 hook 的后续链
   （nftables 官方语义见 §3.5）。分流决策恰好全部发生在同一张链内（`vmap` 跳转就在 DSCP 之后），
   所以 nikki 的设计是自洽的。

## 1.6 一份等价渲染（按模板 + 你的 UCI 推导，非路由器实际输出）

```
table inet nikki {
  set bypass_dscp { type dscp; flags interval; auto-merge; elements = { 4 } }
  # lan_proxy=1, tcp_mode=udp_mode=tun → 只有这两张链参与分流
  chain mangle_prerouting_lan {            # hook prerouting priority mangle (-150)
    ... fib daddr type {local,...} return; ct direction reply return
    ... ip daddr @reserved_ip return; ip6 daddr @reserved_ip6 return
    ... th dport != @proxy_dport return
    meta l4proto { tcp, udp } ip  dscp @bypass_dscp counter return
    meta l4proto { tcp, udp } ip6 dscp @bypass_dscp counter return
    meta mark & 0xffffffff == 66 counter return
    meta mark & 0xffffffff == 0x42 counter return
    iifname @lan_inbound_device meta l4proto vmap { tcp: jump lan_tun, udp: jump lan_tun }
  }
  chain mangle_output { ... }              # hook output priority mangle, router_proxy 侧同理
}
```

`utpl -S hijack.ut | nft -f -` 的执行点：`nikki/files/nikki.init:439`。

---

# 2. DSCP=4 会不会连 DNS 一起绕过？——不会

## 2.1 证据：DNS 劫持的 jump 一定在 DSCP 之前

- 本机（router_proxy）路径，`nat_output`：
  `hijack.ut:509-511` `jump router_dns_hijack` → 之后才是 `521-522` 的 DSCP。
- 局域网（lan_proxy）路径，`dstnat`：
  `hijack.ut:575-577` `iifname @lan_inbound_device jump lan_dns_hijack` → 之后才是 `587-588`
  （而 587-588 还只在 redirect 形态存在）。
- `lan_dns_hijack` 的规则正文：`hijack.ut:388-390`（MAC 维度）
  `... ether saddr { ... } th dport 53 counter redirect to :1053`，通配项见 `376`；
  `dns_port` 来自 profile 的 `dns.listen`（`hijack.ut:59-67`），你的 profile 是 `0.0.0.0:1053`
  （`mihomo-headless-worker/src/config.ts:495` 附近的 `listen: isRouter ? '0.0.0.0:1053' : ...`）。
- mangle 链里没有任何 53 端口逻辑，只有 `access_control.dns` 为真时在 `lan_tun`/`lan_tproxy`
  内部写一句 `th dport 53 counter return`（`hijack.ut:464-466`、`424-426`）—— 那是「既然 DNS 已经
  被 nat 劫持了，就别把它也送进 tun」，不是放行。

## 2.2 你的实际配置里，这个差异不存在

`nikki-config:216-220`：

```
config lan_access_control
    option enabled '1'
    option dns '1'      # ← DNS 仍然劫持到 mihomo
    option proxy '0'    # ← 只有代理被关掉
    list mac 'BC:24:11:09:00:0C'
```

所以今天这台 VM 的 DNS 就是 mihomo 在答；换成 DSCP 后**行为不变**（DSCP 根本没有 DNS 豁免能力）。
反例值得记住：如果哪天把该项改成 `dns '0'`（此时 `lan_dns_hijack` 会为它生成 `th dport 53 ... return`），
DNS 会回到 dnsmasq；此时再改用 DSCP 打标，DNS 会**悄悄重新被 mihomo 接管**——这是一个安静的语义变化。

## 2.3 redir-host 下的实际解析路径

1. 客户端把查询发到 `192.168.9.1:53`（或任意上游的 53）。
2. `dstnat`（priority -99）里 `lan_dns_hijack` 命中 `th dport 53` → `redirect to :1053`
   （注意：该规则不看 daddr，且 nat prerouting 在**本地投递之前**执行）。
3. 因此 **dnsmasq 收不到局域网的 53 查询**——报文在 prerouting 就被改写目的端口为 1053，路由
   查表后本地投递给 mihomo 的 DNS listener。
4. mihomo DNS（`0.0.0.0:1053`，redir-host）按 `nameserver-policy` 选上游：
   `geosite:cn → 223.5.5.5/223.6.6.6 DoH`；其余走 `https://1.1.1.1|8.8.8.8/dns-query#节点选择`
   （经代理，带 `ecs=120.244.157.22/24`）；`+.example.com → 192.168.9.68`（集群内 coredns）、
   `+.lan → 网关`。证据：`mihomo-headless-worker/src/config.ts:486-535`。
5. redir-host 返回**真实 IP**（不返回 fake IP），客户端随后连该 IP；因为 DSCP 生效，这条连接走直连。
6. 结果：**域名解析由 mihomo 完成（且可能经代理完成），连接本身直连**。ECS 已经设成家宽网段
   （`src/config.ts:499-509` 的 `ecs=...`），所以答案多数情况下对直连是可用的；但「按代理出口
   地理位置选出的 IP」被拿去直连，仍是这条路上最现实的故障来源（见 §5「需要实测」）。

---

# 3. 不用 nikki：裸 mihomo + 自己的 nft/路由

## 3.1 路线 A（推荐）：tun + `auto-route: true`、`auto-redirect: false` + 一条 `ip rule`

原理：让 mihomo 只负责「路由进 tun」（表 2022 / pref 9000），完全不碰 nft；DSCP 豁免由内核
fib rule 完成。

```yaml
tun:
  enable: true
  stack: system          # 或 mixed/gvisor
  device: mihomo
  auto-route: true
  auto-redirect: false   # 关键：不生成 nft，DSCP 只需要 ip rule
  auto-detect-interface: true
  route-exclude-address: [10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10]
```

```bash
# 优先级必须小于 mihomo 自动生成的规则起点（默认 9000，见 tun.go:69-71 / tun_linux.go:528）
ip    rule add pref 8999 dscp 4 lookup main      # 需要 kernel ≥ 6.12 + iproute2 ≥ 6.13
ip -6 rule add pref 8999 dscp 4 lookup main
# 老内核 / OpenWrt 24.10 的替代写法（语义见 §3.4，v4 只比 DSCP 的低 3 位）：
ip    rule add pref 8999 tos 0x10 lookup main
ip -6 rule add pref 8999 tos 0x10 lookup main
```

要点：

- `pref 8999 < 9000` 是唯一必须遵守的约束；mihomo 重启时只删自己区间内的规则
  （`sing-tun/tun_linux.go:987-989`），8999 这条不会被它清掉。
- **必须显式写 `route-exclude-address`**：`BuildAutoRouteRanges` 默认覆盖 `0.0.0.0/0`
  （`sing-tun/tun_rules.go:106-148`，Linux 下走 0/1…128/1 那一组），不会自动排除 RFC1918。
  不写这条，局域网互访会被抽进用户态栈（mihomo 会给出 DIRECT，但已绕了一层）。
- 转发路径的 TOS 来自 IP 头：`net/ipv4/ip_input.c:365-366` 把 `iph->tos` 传给
  `ip_route_input_noref`，`net/ipv4/route.c:2289` 放进 `flowi4_tos` 再做 fib 规则匹配。
  而 nft prerouting（-150）在路由查表之前执行，所以「路由器自己给包打 DSCP」也能影响这条 `ip rule`。
- 本机流量：`type route hook output` 链改写 TOS 会触发重路由
  （`net/ipv4/netfilter.c` `ip_route_me_harder()` 里 `fl4.flowi4_tos = RT_TOS(iph->tos)`）。
- **DNS 副作用**：没有 auto-redirect 就没有 nat 劫持，局域网 53 回到 dnsmasq（本地表 pref 0 优先于
  8999/9000），这正好是 `mihomo-headless-worker` 注释里预期的形态（mihomo DNS 作为 dnsmasq 上游，
  `src/config.ts:493` 附近）。换句话说：这条路线下 DSCP 不需要覆盖 DNS。

## 3.2 路线 B：tproxy + 自己的 nft

mihomo 只开 `tproxy-port`（`tproxy-port: 7892`），nft 与 ip rule 全自己写（即 nikki 的形态）。
DSCP 豁免**必须写进执行 tproxy 的同一条链**：

```
table inet proxy {
  chain prerouting {
    type filter hook prerouting priority mangle; policy accept;
    fib daddr type { local, broadcast, anycast, multicast } counter return
    ip  daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } counter return
    meta l4proto { tcp, udp } th dport 53 counter return        # DNS 交给 dnsmasq
    meta l4proto { tcp, udp } ip  dscp 4 counter return          # ← 豁免
    meta l4proto { tcp, udp } ip6 dscp 4 counter return
    meta l4proto tcp meta mark set meta mark & 0xff00 | 0x80 tproxy to :7892 counter accept
    meta l4proto udp meta mark set meta mark & 0xff00 | 0x80 tproxy to :7892 counter accept
  }
}
ip -4 rule add pref 1024 fwmark 0x80/0xff lookup 80
ip -4 route add local default dev lo table 80
```

不要用 mihomo 自带的 `iptables` 助手生成这套：`listener/tproxy/tproxy_iptables.go:54-73` 里
（`mihomo_prerouting`）既没有 DSCP 判定，也没有任何「按标签豁免」的挂点，只有
`-s 172.17.0.0/16`、`--dst-type LOCAL`、bypass CIDR、`-m socket` —— 想加 DSCP 只能改它的规则生成，
或在它 `-A PREROUTING -j mihomo_prerouting` 之前插一张表（**无效**，见 §3.5）。

## 3.3 路线 C：不用 nft/ip rule，直接用 mihomo 规则（备选）

`IP-CIDR,192.168.9.0/24,DIRECT` / `SRC-IP-CIDR,...` / `DST-PORT,...` 都能达到「不经过代理出口」的
效果，代价是**流量仍然穿过用户态栈**（tun/tproxy 里绕一圈再 DIRECT），并且与「跳过代理」在
MTU/时延/故障域上不等价。它不需要任何标签，适合作为过渡或兜底。

## 3.4 内核能力：`ip rule` 能按 TOS/DSCP 匹配吗？——能，但位数按版本不同

IPv4（`net/ipv4/fib_rules.c`，`fib4_rule_match`）：

- ≤ v5.17：`if (r->tos && (r->tos != fl4->flowi4_tos)) return 0;`（v5.10 第 187 行），
  `flowi4_tos` 已被 `RT_TOS()` 掩成 `0x1E`，其中包含 dsfield bit1（ECT），所以 ECT 置位的包
  也匹配不上。
- v5.18 起改为 `dscp_t`：`if (r->dscp && r->dscp != inet_dsfield_to_dscp(fl4->flowi4_tos)) return 0;`
  （v5.18/v6.6 第 189 行；此版本 `inet_dsfield_to_dscp(x) = x & 0xfc`，见
  `include/net/inet_dscp.h:40-51`）——ECN 不再参与，但**仍然只保留旧 TOS 掩码那几个 bit**：
  v6.12 的 `fib_dscp_masked_match()` 定义为 `dscp == inet_dsfield_to_dscp(RT_TOS(fl4->flowi4_tos))`
  （`include/net/ip_fib.h:439-442`），注释写明「When TOS selector is used we need to mask the upper
  three DSCP bits prior to matching to maintain legacy behavior」（`fib_rules.c:190-199`）。
  **实际效果：`tos` 选择器在 IPv4 上只比 DSCP 的低 3 位**，`0x10`（DSCP 4）会同时命中
  DSCP 4/12/20/28/36/44/52/60。
- v6.12 新增 `FRA_DSCP`（完整 6 bit 精确匹配）：
  commit `c951a29f6ba52b86223eb00bbcff43142d59a901`
  "net: fib_rules: Add DSCP selector attribute"（6.12 的 `include/uapi/linux/fib_rules.h:70` 已有）。
- v6.15 再加 `FRA_DSCP_MASK`：commit `ca4edd969a9483b1a1837056641019f62287063f`
  （`fib_rules.h:75`），于是有了 `dscp VALUE[/MASK]`。
- iproute2 侧：`ip rule add dscp` 来自 commit `75e760026c4d930058d9845fcd149019804393a5`
  "iprule: Add DSCP support"，**首次出现在 v6.13.0**（v6.12.0 的 `ip/iprule.c` 里没有 `dscp`）。
  `tos`/`dsfield` 是一直都有的老选择器（`man/man8/ip-rule.8.in:236-243`）。

IPv6（`net/ipv6/fib6_rules.c`）：**有对应能力，且早期反而是「精确」的那一方。**

- ≤ v5.17：`if (r->tclass && r->tclass != ip6_tclass(fl6->flowlabel)) return 0;`（v5.10 第 318 行起、
  v5.17 第 326 行）——按 8 bit traffic class **精确**比较，所以 **ECN 位非 0 就匹配不上**
  （要 4 条规则分别覆盖 ECN 才稳）。
- v5.18 起：commit `a410a0cf98854a698a519bfbeb604145da384c0e`
  "ipv6: Define dscp_t and stop taking ECN bits into account in fib6-rules" →
  `if (r->dscp && r->dscp != ip6_dscp(fl6->flowlabel)) return 0;`（v5.18/v6.6 第 327 行），
  完整 6 bit、忽略 ECN。
- v6.12 起与 IPv4 统一出 `dscp` 选择器（`fib6_rules.c` 的 `dscp_full` 分支），v6.15 加 mask。

**版本门槛一句话：** IPv4 的 `tos` 选择器精确度只到 3 bit（所有版本）；要 6 bit 精确匹配两个族，
需要 kernel ≥ 6.12 + iproute2 ≥ 6.13（`ip rule add dscp`），带掩码要 kernel ≥ 6.15。
OpenWrt 参照：24.10.0 = Linux **6.6.73**（`include/kernel-6.6`）+ iproute2 **6.11.0**
（`package/network/utils/iproute2/Makefile`）→ 只能用 `tos`，且 v4 只有 3 bit；OpenWrt main 已到
iproute2 7.3.0、kernel 6.18。

另外一条独立事实（对你「谁来打标」有影响）：fib 规则匹配的 TOS 是**报文头里的值**
（`net/ipv4/ip_input.c:365`），所以 nft prerouting 给包 `ip dscp set 4` 之后，同一 hook 序列里
更晚的 nft 链、以及随后做的路由查表看到的都是新值。

## 3.5 nftables 的 `return`/`accept` 不跨 base chain —— 别指望「抢先 return」

官方 wiki（Configuring chains）：*"If a packet is accepted and there is another chain, bearing the
same hook type and with a later priority, then the packet will subsequently traverse this other
chain. Hence, an accept verdict … isn't necessarily final."* / *"packets will traverse all of the
chains within the scope of a given hook until they are either dropped or no more base chains exist."*
来源：https://wiki.nftables.org/wiki-nftables/index.php/Configuring_chains

推论：
- 想豁免 mihomo `auto-redirect` 生成的 `inet mihomo` 表（表名见 `listener/sing_tun/server.go:438`，
  链 `prerouting` = nat/dstnat+1、`output` = nat/mangle，见
  `sing-tun/redirect_nftables.go:56-62,114-129`），你**必须把规则插进它的链里**（它每次启动重建，
  需要 post-start hook）——或者干脆不用 auto-redirect（§3.1）。
- 这也解释了 nikki 为什么把 DSCP 判定复制进每一张决策链（§1.3）：它没法靠优先级「抢」。

## 3.6 mihomo 核心自带的所有 bypass / mark 开关（清单 + 证据）

tun（`config/config.go:305-354`）：`auto-route`、`auto-redirect`、
`auto-redirect-input-mark`、`auto-redirect-output-mark`、`auto-redirect-iproute2-fallback-rule-index`、
`route-address`、`route-exclude-address`、`route-address-set`、`route-exclude-address-set`、
`include-interface`、`exclude-interface`、`include-uid(-range)`、`exclude-uid(-range)`、
`include-src-port`? → 实际是 `exclude-src-port(-range)`、`exclude-dst-port(-range)`、
`exclude-package`（Android）、**`include-mac-address` / `exclude-mac-address`**、
`iproute2-table-index` / `iproute2-rule-index`、`strict-route`、`loopback-address`、
`endpoint-independent-nat`。

- **MAC 豁免确实存在**：`config/config.go:344`、`listener/sing_tun/server.go:269-274,416`，
  落到 sing-tun 的 nft 规则里（`sing-tun/redirect_nftables_rules.go:419-472`，`ether saddr` 集合/比较，
  verdict = `return`）。官方文档明确限定「仅 Linux，且需要启用 `auto-route` 和 `auto-redirect`」
  （https://wiki.metacubex.one/config/inbound/tun/ ，`include-mac-address`/`exclude-mac-address` 段落）。
- **没有 DSCP 豁免**：`grep -i dscp` 在 mihomo 里只命中规则类型与 tproxy 的 cmsg 解析。
- 全局 mark：`routing-mark`（每 inbound，`listener/inbound/base.go:98,127`）、
  `dialer.DefaultRoutingMark`（`listener/tproxy/tproxy_iptables.go:88,104`）、
  `main.go:48,70` 的 `-ext-ctl-routing-mark`。
- 规则层的近亲：`DSCP`（`rules/common/dscp.go:21-23`，`constant/metadata.go:214`）、
  `PROCESS-NAME`/`PROCESS-PATH`、`SRC-IP-CIDR`、`DST-PORT`、`UID`、`IN-USER`/`IN-TYPE`。

**关键限制：`DSCP` 规则只在 tproxy 的 UDP 入站被填充。** 只有
`listener/tproxy/udp.go:85-86` 调用 `inbound.WithDSCP(...)`，而 cmsg 的 `IP_TOS`/`IPV6_TCLASS`
只在 `listener/tproxy/setsockopt_linux.go:46-55` 打开；TCP 没有等价的取值路径，tun 也没有实现。
官方文档同样写着「匹配 DSCP 标记（仅限 tproxy udp 入站）」
（https://wiki.metacubex.one/config/rules/ ，DSCP 段）。所以 `DSCP,4,DIRECT` **不能**承担你的需求。

## 3.7 nikki 现在替你做的、换裸核后要自己补的（代码位置）

| nikki 做的事 | 位置 | 裸核替代 |
|---|---|---|
| 关掉核心自带路由/重定向 | `nikki.init:193,196`（`auto-route/auto-redirect/auto-detect-interface=false`） | 反过来：要么全关自己写（路线 B），要么全开（§3.1 的 `auto-route`） |
| tproxy / tun 的 ip rule + 表 + 默认路由 | `nikki.init:414-429`（`pref 1024/1025`、表 `80/81`） | mihomo `auto-route`（pref 9000/表 2022）或自写 |
| nft 劫持（DNS/代理） | `hijack.ut`（全文） | mihomo `auto-redirect` 或自写（nikki 的模板就是最好的蓝本） |
| DNS 劫持到核心 | `hijack.ut:509-511,575-577` + `nikki.init:439` | `auto-redirect` 的 DNS 链，或干脆交给 dnsmasq |
| 放行 tun 设备（fw4） | `files/scripts/firewall_include.sh:17-19`（在 `inet fw4` 里 insert accept） | 自己写进 `/etc/nftables.d/` |
| 私网/端口白名单/按 uid-cgroup 豁免 | `hijack.ut:545-557,606-618`；ACL 见 `nikki-config:196-214` | `route-exclude-address`、mihomo 规则、`exclude-uid` |
| fake-ip IPv6 假路由 | `nikki.init:433-437`（dummy 设备 + `ip -6 route`） | redir-host 下不需要；fake-ip 要自己补 |
| 进程监管 / 订阅与 mixin 合成 | `nikki.init` 全文、`mixin.uc` | procd/systemd + `mihomo-headless-worker` 的 `/y/:token?profile=router` |

---

# 4. 所以「能不能随时换掉 nikki」？

**能，而且 DSCP 是这三条路（MAC / IP / DSCP）里唯一「换核心不用改分流意图」的一条。** 但它不是
一个开关，而是三条约束同时成立才行：

1. **打标方**必须在包上真的写 DSCP（见下）；
2. **豁免方**必须认得这个标：nikki 原生；裸核 tun 用 `ip rule`，裸核 tproxy 用同链 nft；
3. **不能有更早的劫持**：DNS 的 nat 劫持排在 DSCP 之前（§2），所以「DSCP 一定连 DNS 一起直连」
   这个预期是错的；要 DNS 也直连，必须自己动 DNS 那一层（DoH/非 53 端口，或别劫持 53）。

**今天就做得到的最小改动（保持 nikki）：** 把 `nikki.@lan_access_control[0]` 的 `mac` 换成
`ip`/`ip6`（`hijack.ut:378-387` 原生支持，模板会生成 `ip saddr {...}` 版本），或者用路由器侧一条
nft 规则把这个源打成 DSCP 4 并删掉那条 ACL 项 —— 两者都能去掉「按 MAC 整机跳过」这件事，
其中后者留下的只有「一个 IP → 一个 DSCP 标签」的映射，是换裸核前最好的中间态。

**换裸核还差的具体东西（按落地顺序）：**

1. 决定路线：**tun + auto-route（推荐，DSCP 只需一条 ip rule）** 还是 tproxy（DSCP 需写进 tproxy 链）。
2. `mihomo-headless-worker` 的 router 档案目前只下发 `tun.endpoint-independent-nat`
   （`src/config.ts:714`，注释写明 enable/stack 由路由器掌控），要补：`auto-route`、
   `route-exclude-address`（= 现在的 `reserved_ip` 清单）、`route-address`/`route-exclude-address-set`
   （需要时可热更新）、以及把 `proxy_tcp_dport`/`proxy_udp_dport` 白名单翻译成 `DST-PORT` 规则。
3. `mihomo-config` 这个生成库的 `TunOptions` **没有** `exclude-mac-address` 字段
   （`node_modules/mihomo-config/dist/*.d.ts` 只有 `route-exclude-address`/`exclude-interface` 等），
   如果还想保留 MAC 维度，要么补 schema，要么走 mixin 注入。
4. 路由器侧补齐 §3.7 的 fw4 放行与 DNS 归属（dnsmasq 老板子还是核心 1053）。
5. 打标方（**这是本方案唯一真正的新依赖**）：
   - 应用自己在 socket 上设 `IP_TOS`/`IPV6_TCLASS`（最准，但对 k8s 工作负载不现实）；
   - 在 **router** 侧用一条 nft 规则按源 IP 打标（`ip saddr <node> ip dscp set 4`，
     priority 取 `mangle - 5` 之类，早于 nikki 的 -150）——**最省事，且立刻可用**；
   - 在 Talos 节点侧打标：Talos 默认没有 `nft`/`iptables` 二进制，只能靠特权 DaemonSet 进 host
     netns，或者 Cilium 侧策略（目前没有现成的 DSCP 标记开关）。所以节点侧打标是「以后再说」那一档。

一句话：**DSCP 让「被代理与否」变成核心之外的一个标签决策，这就是脱离 nikki 的关键一步；
但真正的解锁点是「谁来打标」+「谁认标签」，核心本身只贡献了一个 `ip rule` 的位置。**

---

# 5. 已验证 / 不确定 / 需要实测

## 已验证（有 `file:line` 或一手来源）

- `bypass_dscp` 的 4 条规则、所在链、hook、priority、`return`、`ip dscp`/`ip6 dscp`、6 bit 精确：
  `hijack.ut:246-255,521-522,553-554,587-588,614-615`；链定义 `502-503,538-539,573-574,604-605`。
- 三种模式的生效点差异（redirect 4 处 / tproxy 与 tun 2 处）、DSCP 排在 fwmark 与端口白名单之后：
  同上 + `551-552,612-613,589-591,616-618`。
- 你的实际形态：`nikki-config:145,178-179,184`；MAC 项 `dns=1,proxy=0`：`nikki-config:216-220`；
  `bypass_fwmark` 两项等价：`nikki-config:182-183` + `hijack.ut:120-131`。
- DNS 劫持在 DSCP 之前：`hijack.ut:509-511` vs `521`；`575-577` vs `587`。
- nikki 强制关闭核心自带路由：`nikki.init:193,196`。
- 内核 fib 规则 TOS/DSCP 能力与版本门槛：`net/ipv4/fib_rules.c`（v5.10:187 / v6.6:189 / v6.12:190-199）、
  `include/net/ip_fib.h:439-442`、`net/ipv6/fib6_rules.c`（v5.17:326 / v6.6:327）、commit
  `a410a0cf98854a698a519bfbeb604145da384c0e`、`c951a29f6ba52b86223eb00bbcff43142d59a901`、
  `ca4edd969a9483b1a1837056641019f62287063f`；iproute2 commit `75e760026c4d930058d9845fcd149019804393a5`
  （v6.13.0 起）+ `man/man8/ip-rule.8.in:236-243`。
- 转发路径 TOS 取 IP 头 / OUTPUT 改写后重路由：`net/ipv4/ip_input.c:365-366`、`route.c:2289`、
  `net/ipv4/netfilter.c ip_route_me_harder()`。
- nftables `return`/`accept` 不跨同 hook 的 base chain：官方 wiki 链接见 §3.5。
- mihomo 有 `exclude-mac-address`（需 auto-route + auto-redirect）、无 DSCP 豁免、`DSCP` 规则仅
  tproxy UDP：`config/config.go:344`、`listener/sing_tun/server.go:269-274,416`、
  `sing-tun/redirect_nftables_rules.go:419-472`、`rules/common/dscp.go:21-23`、
  `listener/tproxy/udp.go:85-86`、`listener/tproxy/setsockopt_linux.go:46-55`、
  https://wiki.metacubex.one/config/inbound/tun/ 、https://wiki.metacubex.one/config/rules/ 。
- OpenWrt 24.10.0 = Linux 6.6.73 + iproute2 6.11.0；main = iproute2 7.3.0：
  `openwrt/openwrt@v24.10.0:include/kernel-6.6`、`package/network/utils/iproute2/Makefile`。

## 不确定

- **你的路由器内核/iproute2 版本**没在仓库里。若不是 24.10，`ip rule add dscp` 的可用性要按 §3.4 重判。
- **`auto-route` 之后 mihomo 会不会自动排除 `192.168.9.0/24`**：从 `tun_rules.go:106-148` 读是
  「不排除，除非你写 `route-exclude-address`」，但没有在真机上核对 `ip route show table 2022`。
- **dnsmasq 当前上游指向**（`127.0.0.1:1053`？还是公共 DNS？）不在本仓库，决定了路线 A 下局域网
  到底谁在解析。`mihomo-headless-worker` 的注释暗示 mihomo DNS 是给 dnsmasq 当上游的。
- **`+.example.com → 192.168.9.68`（集群内 coredns）与「这台设备本身就在集群里」的耦合**：一旦
  被绕过的就是集群节点，集群 DNS 的解析链会绕经 mihomo 再回到集群，故障域是否可接受没评估。
- **上游是否改写 DSCP**：只影响出网后端的可见性，不影响路由器内分流；但如果以后想在 ISP 侧或
  别的设备上复用这个标签，需要确认。
- **Talos 侧打标的可行手段**：本次没有核对 Talos 是否允许以扩展/特权 DaemonSet 的方式在 host
  netns 跑 nft（Cilium 侧没有现成开关）。

## 需要实测（按优先级）

1. 在路由器上确认渲染结果与命中计数：
   `nft list chain inet nikki mangle_prerouting_lan` / `mangle_output`，看 `ip dscp @bypass_dscp`
   的 counter 是否随打标流量增长（如果一直是 0，说明客户端/上游没打上标，或该包更早就 return 了）。
2. 打标是否真的保留到路由器入口：在路由器 `tcpdump -ni br-lan -v 'ip[1] & 0xfc == 0x10'`
   （DSCP 4 ⇒ TOS 字节 `0x10`），或 `nft monitor trace`。
3. 若走 `ip rule tos 0x10`：验证 3 bit 掩码的实际后果 —— 同时观察 `ip -s rule` 里该规则的包计数，
   并确认没有被 DSCP 12/20/28/36/44/52/60 的流量误命中（更稳的做法：升级到 kernel ≥6.12 +
   iproute2 ≥6.13 用 `dscp 4`）。
4. IPv6 路径：`ip -6 rule` 是否真的按 DSCP 命中（v5.18+ 是 6 bit 精确，之前版本还要求 ECN=0）。
5. 端到端：在被打标设备上访问一个只在「经代理」时才可达的域名（redir-host 返回的是真实 IP），
   确认直连是否可用、时延是否可接受；对比 `geosite:cn` 与 `geolocation-!cn` 两类答案的差异。
6. 换裸核演练（不动生产）：在路由器上临时起一份 mihomo（`auto-route:true`,`auto-redirect:false`）+
   `ip rule pref 8999 dscp 4`，验证：(a) LAN DNS 是否回到 dnsmasq；(b) `ip route show table 2022`
   里私网是否被抽走；(c) `nft list ruleset` 里是否真的没有 mihomo 的 nat 链。
