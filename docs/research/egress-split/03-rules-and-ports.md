---
title: mihomo 规则表达能力、qbt peer 端口分布、lancache 回源出口依赖
date: 2026-11-06
scope: /root/clone/mihomo（HEAD be1fa85）+ /root/clone/mihomo-config（e406753）+ /root/clone/mihomo-headless-worker（0b1984e）+ 活集群（qbittorrent-private / lancache），home-ops 6b3ce91
sample: mihomo 源码读 + 本机编译 `mihomo -t` 与临时 Go 程序（/tmp，未改任何仓库）验证；端口数据来自 qbt pod 内 /proc/net/tcp{,6}
status: 研究（只读），除本文件外无改动
---

# 结论（先看这里）

**A. mihomo 的规则能力足够表达「源网段 × 端口 × 域名」的组合，且 `AND` 里可以直接引用 rule-provider。**

1. `SRC-IP-CIDR` / `SRC-IP-SUFFIX` / `SRC-GEOIP` / `SRC-IP-ASN` / `SRC-PORT` / `DST-PORT` / `IN-PORT` / `IN-TYPE` / `AND` / `OR` / `NOT` / `RULE-SET` 全部存在（`rules/parser.go:43-90`）。**`AND`/`OR`/`NOT` 的子规则可以写 `RULE-SET,<provider>`**，也可以带 `no-resolve` / `src` 参数（`rules/logic/logic.go:77-84` + `rules/common/base.go:47-76`），
   限制只有三条：①子规则不能自带 target（target 由外层 AND 决定）；②`NOT` / `SUB-RULE` 必须恰好 1 条子规则，`AND`/`OR` 不限条数（**包括 0 条**——`AND,()` 合法且恒真、`OR,()` 合法且恒假）；③逻辑规则里不能放 `MATCH`/`SUB-RULE`。缺 rule-provider 会在 config 解析期被拒绝（`config/config.go:1147-1150`，实测报 `rule set [nosuch] not found`）。
2. `DST-PORT` 存在，且**能**扮演 nikki `proxy_dport` 的角色。等价写法是「负向」的两条逻辑规则（TCP/UDP 各一条），见 §2.2(a)。
   分隔符只能是 `/` 或 `-`（`common/utils/ranges.go:17-27`）；写成 `DST-PORT,80,443,PROXY` 会被解析成 payload=`80`、target=`443`（静默错，实测见 §1.1）。
3. 这些规则对 **tun 入站全部生效**，且 `SrcIP` 是**真实客户端地址**（sing-tun 从 IP 头取源地址，mihomo 侧 `WithSrcAddr(metadata.Source)`），与 tproxy/redirect 下「连接对端地址」的语义一致（§3）。
   额外发现：除「进核心再 DIRECT」的做法外，tun 还有 `exclude-dst-port-range`，实现为 `ip rule … dport … goto nop`——把端口**挡在核心之外**，这才是 nikki 白名单的结构等价物（§2.2(b)）。
4. 生成器（`mihomo-headless-worker/src/config.ts` + `mihomo-config` 0.3.0）**能**表达第 2 条的规则，但要用裸字符串：`dstPort()` 已在用（`at('port', dstPort('22', sshExitGroupName))`，`src/config.ts:405`），`and`/`or`/`not` 也已从库里导出（只是 `AND,${target}` 这种前缀拼接，没有组合器）。
   规则顺序现在由槽位阶梯决定（`src/rules.ts:12-25`：`home.exempt → home.rescue → home.suffix → port → custom → …`），**`port` 槽就是端口白名单规则的天然落点**，且它排在 `home.suffix`（tailscale/家庭域名）之后 —— 高位端口上的家庭规则不会被误伤，这点比 nikki 的原版更精细。
   `rulesets` 只支持 `behavior: 'domain' | 'ipcidr'`，**不支持 classical**，所以「端口清单」目前放不进规则集；要把端口白名单做成规则集需改 `src/data.ts` 的 `Ruleset` 类型 + `renderRuleset` + `src/config.ts` 的 provider 分支（三处 + 快照），见 §4.2。
   另有一个静默陷阱：`tun()` 用的 `tunSchema` 是 `z.object`，**未知字段会被 strip**，想下发 `exclude-dst-port-range` 必须先给 `mihomo-config/src/tun.ts` 加字段，否则它根本到不了 mihomo。

**B. qbt 的出站连接 87.5-97% 落在 ≥1024 高位端口（ESTABLISHED 端点 87.5-94%，含 SYN_SENT 的全状态端点 95-97%），白名单端口几乎只有 tracker/集群内服务；没有任何一条 peer 连接落在 {80,443,8080,8443}。**

三个采样窗口（每个窗口 4-6 次快照 × 15-20s，去重后按 endpoint 计数）：

| 窗口 | ESTABLISHED 唯一出站端点 | 其中落在 {80,443,8080,8443} | ≥1024 | <1024 且不在集合内 |
|---|---|---|---|---|
| A（6×15s） | 67 | 4（6.0%） | 63（94.0%） | 0 |
| B（4×20s） | 73 | 6（8.2%） | 67（91.8%） | 0 |
| C（4×20s） | 80 | 10（12.5%） | 70（87.5%） | 0 |

| 窗口 | 全状态（含 SYN_SENT/LAST_ACK）唯一端点 | 集合内 | ≥1024 |
|---|---|---|---|
| B | 357 | 10（2.8%） | 347（97.2%） |
| C | 375 | 12（3.2%） | 363（96.8%） |

- 落在白名单端口上的那几条**不是 peer**：443 是 Cloudflare 段的 tracker announce（`104.16.241.46`、`104.17.179.183`、`104.19.53.204`、`104.19.61.78`、`104.16.244.191` + 少数独立 IP），80/8080 是**集群内**服务（`javdb-rss` pod `10.244.1.91:8080` / ClusterIP `10.108.122.67:80`），8080 还有 qbt 自己的 WebUI 探活。
- 也就是说：**端口白名单这套分类对 qbt 而言，把「全部 peer 流量」判成直连**（这是想要的效果）；反过来的「洞」是——除它自己以外的任何东西只要走高位端口，白名单也永远抓不进代理（§5.3 给出这个洞的量级）。

**C. lancache 的 fetch-on-miss 出口就是 80/443 上的 `lancache.steamcontent.com`，仓库里已有的 `lancacheZones` 可以原样当直连规则集。**

- 镜像内 nginx 一手配置：HTTP 回源 `proxy_pass http://$host$request_uri`（⇒ **80**），HTTPS 走 stream SNI `proxy_pass $ssl_preread_server_name:443`（⇒ **443**），另有 302 重定向的 `proxy_pass $saved_upstream_location`（仍是 http/https）。80/443 都在 nikki 的 `proxy_tcp_dport` 里 ⇒ **一旦 lancache 的出口被纳入透明代理，它的回源会被判「要代理」**。
- 它回源用的名字就是 zone 名 `lancache.steamcontent.com`：公有 DNS 真实解析到 Valve CDN（本机 `getaddrinfo` → `162.254.195.4/.5`；集群内 :5353 public view → CNAME 链 + `103.28.54.137/.146`，**不返回 .67**）。
- 因此仓库里已存在的规则集 `lancacheZones`（`+.lancache.steamcontent.com`，behavior=domain，target=DIRECT，`custom` 槽）**就是**那条直连规则集，而且在 router 档案的 rules 里排第 4 条（快照 `RULE-SET,lancache zone,DIRECT`），无需新建、无需脚本生成新清单（`scripts/lancache-zones.py` 与 `lancacheZones` 是同一份清单的两个副本）。

---

# 1. 规则语法：一手证据

## 1.1 解析表（用本机编译的 fork 二进制与临时 Go 程序实测）

`/tmp/mihomo-test` = `cd /root/clone/mihomo && go build -o /tmp/mihomo-test .`；匹配语义用 `/tmp/mhverify`（`replace github.com/metacubex/mihomo => /root/clone/mihomo`）直接调 `rules.ParseRule` + `Rule.Match`。原始输出：

```
SRC-IP-CIDR,192.168.9.0/24,DIRECT                => OK SrcIPCIDR payload="192.168.9.0/24"
SRC-IP-CIDR,…,DIRECT,no-resolve                  => OK SrcIPCIDR（src 类恒为 no-resolve，见下）
SRC-IP-SUFFIX,192.168.9.0/16,DIRECT              => OK SrcIPSuffix
SRC-PORT,1024-65535,DIRECT                       => OK SrcPort
DST-PORT,80,DIRECT                               => OK DstPort
DST-PORT,21/22/80/110/143/194/443/465/853/993/995/8080/8443,PROXY => OK DstPort（13 段全收）
DST-PORT,80,443,PROXY                            => OK payload="80"  ← 逗号被吃成 target，静默错
IN-PORT,7891,DIRECT                              => OK InPort
IN-TYPE,TUN,hath                                 => OK InType payload="TUN"
NETWORK,UDP,DIRECT                               => OK Network payload="udp"
```

匹配语义（同一程序的 Match 输出）：

```
SRC-IP-CIDR,192.168.9.0/24  vs src 192.168.9.12   -> true
                            vs src 192.168.10.12  -> false
DST-PORT,80                 vs dst 80 / 8080      -> true / false
DST-PORT,<13 段白名单>      vs 443 / 51413 / 53    -> true / false / false
```

**`SRC-IP-SUFFIX` 是「尾部字节匹配」，不是前缀匹配——这是本轮最容易踩的坑：**

```
SRC-IP-SUFFIX,192.168.9.0/16  vs 192.168.9.12  -> false   ← 直觉会以为 true
SRC-IP-SUFFIX,192.168.9.0/16  vs 10.20.9.0     -> true    ← 任何 x.y.9.0
SRC-IP-SUFFIX,192.168.9.0/16  vs 172.31.9.77   -> false
```

实现是 `rules/common/ipsuffix.go:26-60`：取 prefix 的地址字节，只比较**最后 `bits/8` 个字节**。要做「某个网段」请用 `SRC-IP-CIDR`；`SRC-IP-SUFFIX` 只适合 IPv6 后缀或你确实想按尾部匹配。`SRC-IP-SUFFIX` 的 payload 仍必须过 `netip.ParsePrefix`（`rules/common/ipsuffix.go:65-69`），所以不能写 `9.0/16`。

`src` 类规则恒为 `no-resolve`：`rules/common/base.go:27-35`（`if isSrc { noResolve = true }`），且 `rules/parser.go:43,48` 对 `SRC-IP-CIDR`/`SRC-IP-SUFFIX` 直接硬编码 `WithIPCIDRNoResolve(true)`。写成 `…,no-resolve` 不报错、也不改变行为。

## 1.2 `AND` 里能不能引用 RULE-SET / rule-provider —— 能，且带参数

证据链（三层）：

1. **解析期**：逻辑规则的子规则由 `payloadToRule` 用 `ParseRulePayload(subPayload, false)` 拆（`rules/logic/logic.go:77-84`）。`needTarget=false` 分支（`rules/common/base.go:66-73`）把 `item[2:]` 当 params ⇒ 子规则**不能用 target，但能带 `no-resolve` / `src`**。子规则本身仍由全局 `ParseRule` 解析，`RULE-SET` 走 `rules/provider/rule_set.go:67-…`（`NewRuleSet` 只存名字）。
2. **provider 查找是匹配期的**：`RuleSet.Match → rs.getProvider()` 读的是注入的 tunnel 接口 `rules/provider/provider.go:20-24`（`var tunnel P.Tunnel; func SetTunnel`；由 `config/config.go:1046-1048` `RP.SetTunnel(T.Tunnel)` 注入），**不是解析期快照**。
3. **校验期**：`config/config.go:1147-1150` 遍历 `parsed.ProviderNames()`，而 `Logic.ProviderNames()` 会递归子规则（`rules/logic/logic.go:252-256`）⇒ AND 里写错的 provider 名字会被拒。

实测（`mihomo -t`，真二进制）：

```
bad: rules[0] [AND,((RULE-SET,nosuch),(DST-PORT,80/443)),DIRECT] error: rule set [nosuch] not found
good（含 SRC-IP-CIDR/SRC-IP-SUFFIX/DST-PORT/AND+NOT/RULE-SET+src/RULE-SET+no-resolve/IN-TYPE）：test is successful
```

实测（Match，注册了 domain 与 ipcidr 两个 inline provider）：

```
AND,((RULE-SET,lancache),(DST-PORT,80-443))  host=lancache.steamcontent.com:443  -> true
                                             host=…:8080                        -> false
                                             host=other.com:443                 -> false
                                             host=''（无 SNI/嗅探）:443           -> false   ← 域名规则依赖 Host
AND,((RULE-SET,steamip,no-resolve),(DST-PORT,443))  dstIP=103.28.54.137        -> true
AND,((NOT,((RULE-SET,lancache))),(DST-PORT,443))    other.com:443              -> true
                                                    lancache.steamcontent.com  -> false
AND,((OR,((DST-PORT,80),(DST-PORT,443))),(NETWORK,TCP))  tcp:443               -> true    （嵌套逻辑）
AND,((SRC-IP-CIDR,192.168.9.0/24),(NETWORK,TCP),(DST-PORT,443)) src=192.168.9.12 -> true（3 条件）
```

参数确实生效（用 `ResolveIP` 计数器证明，而不是「没报错」）：

```
IP-CIDR,…,DIRECT                      ResolveIP calls=1
IP-CIDR,…,no-resolve                  ResolveIP calls=0
AND,((IP-CIDR,…,),(DST-PORT,443))     ResolveIP calls=1
AND,((IP-CIDR,…,no-resolve),…)        ResolveIP calls=0   ← 子规则的 no-resolve 被吃到
AND,((IP-CIDR,…,src),…)               ResolveIP calls=0   ← 子规则的 src 也被吃到
NOT,((IP-CIDR,…,no-resolve))          ResolveIP calls=0
```

**限制清单**（`rules/logic/logic.go:29-48,77-84`，全部实测）：

| 写法 | 结果 |
|---|---|
| `AND,((A),(B),(C)),T`（任意条数） | OK |
| `AND,((A)),T`（1 条） | OK（`AND`/`OR` 没有条数下限） |
| `AND,(),T` | **OK 且恒真**（`rules` 为空 ⇒ Match 循环不执行返回 true）。实测 `Match(any)=true` |
| `OR,(),T` | OK 且恒假（实测 `Match(any)=false`） |
| `NOT,((A),(B)),T` | 报错 `not rule must contain one rule` |
| `AND,((MATCH,X)),T` | 报错 `unsupported rule type [MATCH] on logic rule` |
| `AND,((SUB-RULE,…)),T` | 同上（`SUB-RULE` 也在拒绝列表；`subRules` 也没被传进逻辑子规则） |
| 子规则自带 target | 不可能：`needTarget=false`，第三个字段会被当成 params |

补充一个语义陷阱：`RULE-SET,…,<target>,src` 走 `metadata.SwapSrcDst()`，而它**连端口一起交换**（`constant/metadata.go:371-376`：`SrcPort, DstPort = DstPort, SrcPort`）。实测：classical provider 里写 `DST-PORT,80/443`，用 `RULE-SET,ports,DIRECT,src` 引用时，命中条件变成**源端口** 443（`SrcPort=443` → true，`DstPort=443` → false）。classical provider 里的 `SRC-IP-CIDR` 仍然按源地址匹配（不 swap 时读 `metadata.SrcIP`）。

顺带确认：**classical 规则集可以装端口规则**。`behavior: classical` + payload `["DST-PORT,80/443"]`，`RULE-SET,ports,DIRECT` 实测 `dst=443 → true`、`dst=51413 → false`。所以「端口清单」放规则集在**核心侧**是可行的，堵点在生成器（§4.2）。

---

# 2. `DST-PORT` 与 nikki 的 `proxy_dport` 白名单

## 2.1 nikki 现在到底做了什么（一手 UCI）

`/root/clone/OpenWrt-nikki/nikki-config:178-184`：

```
option tcp_mode 'tun'
option proxy_tcp_dport '21 22 80 110 143 194 443 465 853 993 995 8080 8443'
option proxy_udp_dport '123 443 8443'
option udp_mode 'tun'
```

模板展开成 nft（`hijack.ut`，行号引用见 `docs/research/dscp-egress/01-router-and-core.md` 的 §1.4 与 §1.6）：

```
meta nfproto … th dport != @proxy_dport return
```

即：**目的端口不在白名单 ⇒ 直接 `return`（不进 tun/tproxy，也就没有后续任何分流）**；白名单内的才继续判 DSCP / fwmark / 跳 tun。白名单在 DSCP 之前、私网之后。

## 2.2 mihomo 侧的两种等价手段

**（a）核心内等价（规则层，包仍进核心）**——用「非白名单端口 ⇒ DIRECT」的负向规则：

```yaml
rules:
  - IN-NAME,hath,hath出口                     # 入站专属规则，由 inboundRules 拼在最前
  - RULE-SET,headscale域名,headscale出口       # home.exempt 槽
  - DST-PORT,22,SSH出口                        # port 槽：既有的 SSH 接管，22 本来就在白名单里
  - AND,((NOT,((DST-PORT,21/22/80/110/143/194/443/465/853/993/995/8080/8443))),(NETWORK,TCP)),DIRECT   # ← 新增，port 槽
  - AND,((NOT,((DST-PORT,123/443/8443))),(NETWORK,UDP)),DIRECT                                        # ← 新增，port 槽
  - RULE-SET,lancache zone,DIRECT              # custom 槽，既有
  …                                            # 其余规则原样（custom → … → MATCH）
  - MATCH,节点选择
```

（roaming 档案里 `home.suffix` 槽的 `example.com → tailscale` / 家庭网段 IP-CIDR 排在 `port` 槽**之前**，所以高位端口上的家庭服务不受影响；按照 §4.1 的槽位表，实际渲染顺序就是这个形状。headless-worker 里的写法是 `at('port', and('((NOT,((DST-PORT,…))),(NETWORK,TCP)),DIRECT'))`。）

校验结果：这份规则表（含上面两条）用 `mihomo -t` 实测 `test is successful`；逐条 `Match` 也对着测过（`dst=443 → NOT 不命中`，`dst=51413 → NOT 命中 → DIRECT`）。

要点 / 差异：

- **语义差异**：nikki 是「不进核心」，mihomo 规则是「进核心但立刻 DIRECT」。副作用有三：(i) 仍会建 tun 连接、跑一遍规则（开销可忽略）；(ii) 该端口上的一切**域名类**规则失效（白名单外的端口永远直连）——所以在 headless-worker 里**必须落在 `port` 槽**（即 `home.*` 之后、`custom` 之前），否则会把 `+.example.com → tailscale`、headscale、lancache 这些在 80/443 以外的例外吃掉；(iii) 与 sniffer 无冲突，但 sniffer 的探包对最终 DIRECT 的流量也没意义了。
- **不要用 `IN-PORT`**：它是**监听端口**（`rules/common/port.go:22-30` 读 `metadata.InPort`），不是 nikki 的 `redir_port`。
- **不要用逗号**：`DST-PORT,80,443,PROXY` 静默错（§1.1）。13 段白名单用 `/` 串起来正好在一行内，且 `common/utils/ranges.go:28-32` 的 28 段上限也够用（白名单 13 + UDP 3）。
- **DNS 不用管**：53 不在白名单里，但 nikki 在 nft nat 层把 53 劫持到 `:1053`（见 `01-router-and-core.md` 的 §2），mihomo 侧 tun 的 `dns-hijack`/内置 DNS 同理，压根不走 rules。

**（b）核心之外等价（策略路由层，最接近 nikki）**——`tun.exclude-dst-port-range`：

`listener/config/tun.go:43-46` 有 `exclude-src-port(-range)` / **`exclude-dst-port(-range)`**；实现是 sing-tun 生成 `ip rule`（`sing-tun@v0.4.22/tun_linux.go:619-641`）：

```
ip rule add dport <range> goto <ruleStart+10>     # 跳过 tun 的路由规则
```

即这些目的端口**在路由查找阶段就绕过 tun**，等价于 nft 层的 `dport != @proxy_dport return`。这里是「排除表」，所以要把白名单**取反**写：nikki 那 13 个端口 ⇒ 13 段排除区间（`1-20,23-79,81-109,111-142,144-193,195-442,444-464,466-852,854-992,994,996-8079,8081-8442,8444-65535`）。

```yaml
tun:
  exclude-dst-port-range:
    - 1-20
    - 23-79
    …
```

三个必须先验证的前提（见 §7）：① 路由器内核/iproute2 是否支持 fib rule 的 dport 选择器；② 该 `ip rule` 是否对**转发**（LAN→WAN）流量同样生效（源自我对 fib 规则路径的阅读，未实测）；③ nikki 的 UCI 与订阅里的 `tun:` 段如何合并（订阅里目前只有 `endpoint-independent-nat`，`enable/stack/auto-route` 都由 nikki 出，说明 tun 段是**两边合并**的，谁覆盖谁未验证）。
生成器侧还有一个硬堵点：`tun()` 的 zod schema 会 strip 未知字段（§4.4）。

---

# 3. tun 入站下 `SRC-IP` 的语义（与 tproxy / redirect 对比）

**结论：tun 模式下 `SrcIP` 是真实的客户端内网地址，没有被改写过；三种模式的源地址语义一致，差的是「目的地址怎么拿回来」。**

- **tun**：sing-tun 从 IP 头取源地址后交给 handler —— `sing-tun@v0.4.22/stack_system.go:348-351`（`Source: M.SocksaddrFromNetIP(session.Source)`）、`stack_gvisor_tcp.go:110-111`、`stack_gvisor_udp.go:40-42`（gvisor netstack 的 `id.RemoteAddress`）。mihomo 侧 `listener/sing_tun/server.go:306` 打 `Type: C.TUN`，`listener/sing/sing.go:139-146` 用 `inbound.WithSrcAddr(metadata.Source)` 写入 `SrcIP/SrcPort`（`adapter/inbound/addition.go:47-55`）。局域网转发流量在进 tun 之前**没有 SNAT**（SNAT 只发生在 mihomo 自己 dial 出站的新 socket 上），所以 `SRC-IP-CIDR,192.168.9.0/24` 命中的就是 `.9.x` 的真实设备。
- **tproxy**：`listener/tproxy/tproxy.go:37-43` —— `target = conn.LocalAddr()`（tproxy 保留原目的），源地址取 `conn.RemoteAddr()`（`adapter/inbound/socket.go:11-18`），即原始客户端地址，同样无改写。
- **redirect**：目的靠 `SO_ORIGINAL_DST` 从 conntrack 取回（`listener/redir/tcp_linux.go:21-43`），源地址仍是连接对端（REDIRECT 只改目的），`NewSocket` 同样写 `SrcIP`。
- **注意「有哪些包能看到」**：`SRC-IP-*` 只对**进了 mihomo 的包**有意义。nikki 的 nft 在端口白名单/私网/DSCP/fwmark 处提前 `return` 的流量，规则写得再对也命中不了；同理，若包是从别的隧道/exit node 转进来的，源地址会是那一跳的地址。
- **域名规则依赖 Host**：`RuleHost()` = `SniffHost` 或 `Host`（`constant/metadata.go:270-276`），域名规则集不做「IP 反查域名」。所以 `AND,((RULE-SET,<domain set>),…)` 对没有 SNI/Host 的连接永远不命中——本仓库 router 档案的 sniffer 只在 `80,8080-8880`（HTTP）与 `443,8443`（TLS/QUIC）上嗅探（`mihomo-headless-worker/src/data.ts:122-124`），port 80/443 恰好覆盖，但高位端口上的 TLS（例如某些游戏 CDN）没有 Host。

---

# 4. 生成器能不能表达这些（改动面）

## 4.1 现状（可用的零件）

- `mihomo-config` 0.3.0 已导出：`dstPort`（`src/rules/types.ts:121-127`）、`srcIpCidr`/`srcIpSuffix`/`srcPort`/`inType`/`inPort`/`ruleSet`/`subRule`/`match`，以及 `and`/`or`/`not`（`types.ts:233-243`）。
- 但 `and(target)` 的实现是 `` return `AND,${target}` ``——参数是「target 之前的所有东西」，等价于裸字符串：

  ```ts
  and('((NOT,((DST-PORT,21/22/80/…/8443))),(NETWORK,TCP)),DIRECT')
  ```

  能用，但没有组合器/类型约束（`rules: z.string().array()`，`mihomo-config/src/config.ts:51` 完全不校验规则字符串）。
- `headless-worker` 已经在用 `dstPort`，并且**顺序由一个槽位阶梯统一裁决**（`src/rules.ts:12-25`）：

  ```
  home.exempt → home.rescue → home.suffix → port → custom → ads → special
  → proxy-first → proxy-ip → direct → fallback
  ```

  `src/config.ts:405` 是 `at('port', dstPort('22', sshExitGroupName))`；阶梯在 `src/config.ts:389`（`const ladder: SlotRule[]`），最终 `const rules = [...inboundRules, ...compose(ladder)]`（`src/config.ts:484`），`compose()` 只按槽位稳定排序（`src/rules.ts:45-50`）。
- **加端口白名单 = 在 `ladder` 里加两条 `at('port', and(...))`**，顺序自动落在 `DST-PORT,22` 之后、`custom`（lancache/航司/NS）之前，而且**在 `home.suffix`（example.com→tailscale、家庭网段 IP-CIDR）之后** —— 高位端口上的家庭规则不会被白名单误杀，这点比 nikki 原版（白名单在一切之前）更精细，属于有意偏差（见 §2.2 的语义差异说明）。
- 有个构建期闸门要注意：`assertNoShadowedRules(rules, rulesets)`（`src/config.ts:485`，实现 `src/rules.ts:200-…`）会拿「后一条的匹配项是否被前面覆盖」做检查，而 **`AND`/`IN-NAME`/远端 `geosite_` 一律视为 opaque**（`src/rules.ts:57-70` 的注释说明），所以新加的 AND 规则既不会被判死、也不会误伤别人。改动后要重生成 `src/__snapshots__/golden.test.ts.snap`（golden 测试）并跑 `vitest`。

## 4.2 若坚持用「规则集」装端口清单（现状做不到）

`src/data.ts:128-141` 的 `Ruleset.behavior` 只有 `'domain' | 'ipcidr'`（`:136`，另有必填的 `slot`，`:135`）；`src/config.ts:710-717` 按 behavior 二选一（`httpDomainYaml` / `httpIpcidrYaml`），`src/data.ts:352-354` 的 `renderRuleset` 只输出 `payload:` 的域名单/IP 单。要加 `classical`：

1. `src/data.ts:136` 类型扩成 `'domain' | 'ipcidr' | 'classical'`；
2. `src/data.ts:352` `renderRuleset` 对 classical 输出规则行（mihomo classical provider 的 payload 行不带 target，实测 `["DST-PORT,80/443"]` 可行）；
3. `src/config.ts:710-717` 加 classical 分支（`httpClassicalYaml`）；
4. `/r/:uuid` 端点无需改（`renderRuleset` 是统一出口）；
5. `src/data.ts` 目录里加一条（带 `slot` 与 `profiles`）+ 重生成快照 + `vitest`。
   改动面：3 个函数/类型 + 一份数据 + 快照，属于「中等」，但没有一行涉及 mihomo 核心能力。

## 4.3 `AND` + 逻辑规则：不需要库改动

因为规则是裸字符串数组，`AND`/`NOT` 组合可以直接写在 `ladder` 里；若想要一点可读性，`mihomo-config` 的 `and()`/`not()` 已可用（顺带说：`not()` 同理是 `` `NOT,${target}` ``，参数含 target 和整个 `((…))` 块）。**不需要给 `mihomo-config` 加组合器**，除非有第二处调用点。

## 4.4 `exclude-dst-port-range` 的静默陷阱

`mihomo-config/src/tun.ts:5-29` 的 `tunSchema` 是 `z.object({...})`，**未列出的键会被静默 strip**，`tun()` 返回的是 `tunSchema.parse(options)`。所以 `tun({ 'exclude-dst-port-range': [...] })` 在 TypeScript 里连类型检查都过不了；即便强转也不会出现在 YAML 里。要用 §2.2(b) 必须先给 `tun.ts` 加 `"exclude-dst-port"` / `"exclude-dst-port-range"`（+ bump 版本、重建 dist，`headless-worker/package.json` 是 `mihomo-config: ^0.3.0`，`node_modules` 里是 pnpm 装的 0.3.0 实体，不是本地软链——`mihomo-headless-worker/node_modules/mihomo-config -> .pnpm/mihomo-config@0.3.0/…`）。这跟 data.ts 里记的「字段被旧版 mihomo 静默忽略」是同一类坑：**静默丢弃比报错危险**，验证方式只能是看路由器上 mihomo 的实际生效配置/`ip rule`。

---

# 5. peer 端口实测（B）

## 5.1 方法（可复现）

```bash
kubectl exec -i -n qbittorrent-private deploy/qbittorrent -- python3 - < /tmp/ports6.py
# ports6.py 读 /proc/net/tcp{,6}，按 uid==1000 过滤，解码 little-endian 地址/端口
```

- pod `qbittorrent-6f75879dd6-xn7ss`（`hostNetwork: true`，节点 `home-cp-2`，pod IP 192.168.9.12）⇒ `/proc/net/tcp` 里是**节点 netns 的全部 socket**，所以必须过滤。
- 过滤依据：`/proc/151`（`qbittorrent-nox`）的 `Uid: 1000`，`/etc/passwd` 里 `abc:x:1000:1500`，而容器内只有它是 abc —— 交叉验证：该 uid 下只有 `LISTEN 47361`（`/config/qBittorrent/qBittorrent.conf:53 Session\Port=47361`）与 `8082`（WebUI，`apps/qbittorrent-private/helmrelease.yaml:55`），UDP 绑 `47361` 与 `6771`（LSD 自建 UDP，参见 `docs/research/dscp-egress/02-qbittorrent-marking.md` 的例外段）。**没有任何第三方进程落在 uid 1000 上。**
- 注：`/proc/151/fd` 不可读（容器缺 `CAP_SYS_PTRACE`，`kernel.yama.ptrace_scope=2`），所以走 uid 而不是 inode 归属。
- 方向判定：本地端口 ∈ {47361, 8082} 的 ESTABLISHED = 对端连进来的（inbound peer），其余 = 自己发起的（出站）。inbound 每次快照约 44-46 条（`47361`）+ 2（`8082` 探活），这些是公网 peer 直连 cp-2 的 natmap 端口，**不经过路由器出站路径**，与端口分类无关。
- 局限：qbt 的 UDP socket 都是**未 connect** 的（`rem_address` 全 0），`/proc/net/udp` 看不到 uTP/DHT 的对端端口 ⇒ 本报告只覆盖 TCP。

## 5.2 数据（2026-11-06，三个窗口）

窗口 C 明细（最细的一轮，4 次快照 × 20s，去重 endpoint）：

```
### ESTABLISHED: unique outbound endpoints=80
   32768-65535      52  65.0%
   1024-32767       18  22.5%
   in {80,443,8080,8443} 10  12.5%     ← 8×443（CF tracker）+ 1×8080（javdb-rss pod）+ 1×80
   other <1024       0   0.0%
   top high ports: 51413×15, 51414×10, 16881×4, 51415×4, 45000×2, 23332×2, …
   v6 share: 37/80
### ANY-STATE（含 SYN_SENT/LAST_ACK/…）: unique outbound endpoints=375
   32768-65535     291  77.6%
   1024-32767       72  19.2%
   in set           12   3.2%
   other <1024       0   0.0%
   top high ports: 51413×100, 16881×14, 63219×12, 51414×12, 51415×10, …
```

窗口 B、A 见开头结论表。三窗口一致的形状：**`51413`（qbt 默认端口，对端也是 qbt）与 1024-65535 占绝对多数**；集合内命中的 443 目的 IP 每次都是 Cloudflare 段（`104.16-104.19.x`）+ 少数独立 IP（`195.170.172.142`、`193.42.63.33`、`51.195.18.111`、`198.98.48.123`、`221.180.216.41`），80/8080 是集群内 `javdb-rss`（qbt 的 RSS 源，ClusterIP `10.108.122.67:80` / pod `10.244.1.91:8080`）。

## 5.3 这套分类剩下的洞有多大

- **对 qbt 本身**：白名单端口只装走了它的 **announce**（443，占端点 3-12%）和集群内 RSS 拉取；**peer 流量 100% 落在白名单之外** ⇒ 白名单方案下 qbt 的 peer 流量天然直连（期望效果），但也意味着「端口白名单」对 qbt 的 P2P **不构成任何限制**——它挡不住 P2P，它只能保证 P2P 不被代理。
- **反过来（真正的洞）**：白名单把「端口」当代理资格，于是**任何走 ≥1024 端口的应用都永久直连**。qbt 的数据说明这个集合在实际家用流量里是**绝对主力**（88-97% 的端点）。所以「端口白名单」不是「给出口分流」，而是「给 TLS/HTTP 那点流量分流」；任何想整体走代理的 app 只要用高位端口就分流不到。
- **一个反直觉的副作用**：qbt 的 tracker announce 走 443 ⇒ 在端口白名单下会被**送进代理**。tracker 看到的源 IP（代理出口）与 peer 看到的源 IP（家宽，经 natmap 的 52741）不一致，对 tracker/私有站点的判分是负面的。要么接受，要么为 qbt 单列 `SRC-IP-CIDR,192.168.9.12,DIRECT`（如果 qbt 流量确实经过路由器 tun —— 目前它不经过，见下）。
- **当前前提**：qbt 与 lancache 都在 `home-cp-2`（no-proxy 节点，`proxy=false:NoSchedule`），出站直接从节点走，**根本不经过路由器 mihomo**（`kubectl get pods` 与节点污点可查）。所以 B 的分布描述的是「如果哪天它进了透明代理会遇到什么」，不是当下的现状。

---

# 6. lancache 的出口依赖（C）

## 6.1 fetch-on-miss 的端口（镜像内一手配置）

在 pod 里直接读 nginx 配置（`/etc/nginx/…`，`lancachenet/monolithic:latest`）：

```
/etc/nginx/sites-available/upstream.conf.d/10_resolver.conf:1
    resolver dns-resolver.dns.svc.cluster.local:5353 ipv6=off;
/etc/nginx/sites-available/upstream.conf.d/30_primary_proxy.conf
    location / { proxy_pass http://$host$request_uri; … error_page 301 302 307 = @upstream_redirect; }
/etc/nginx/sites-available/upstream.conf.d/40_redirect_proxy.conf
    location @upstream_redirect { set $saved_upstream_location '$upstream_http_location'; proxy_pass $saved_upstream_location; }
/etc/nginx/stream-available/10_sni.conf:2-7   （stream-enabled 里是符号链接 ⇒ 生效）
    listen 443 reuseport; ssl_preread on; proxy_pass $ssl_preread_server_name:443;
```

⇒ 回源只有 **80（HTTP）与 443（SNI 透传）**，另有 302 后跟着 CDN 的 Location（同为 http/https）。3128 是本地缓存代理、8080 是 metrics，都不出网。

**80/443 都在 nikki 的 `proxy_tcp_dport` 里** ⇒ 若 lancache 的回源被纳入透明代理，它会走代理。而代理回源是**不允许**的（缓存要真实 CDN IP，且 k8s 侧 `UPSTREAM_DNS` 特意指向不带 lancache 模板的 `:5353` public view，`apps/lancache/configmap.yaml` 的注释）。

## 6.2 它回源用什么名字（物理上可解析到什么）

集群内直接问 DNS（一手，2026-11-06）：

```
lancache.steamcontent.com via 10.98.63.65:5353（＝ nginx resolver 的 public view）
  -> CNAME: origin-tier2.steampipe.steamcontent.com / steampipe-origin-tier2.steamcontent.com /
            cache-origin.steampipe.steamcontent.com.akadns.net / dist-hkg1.discovery.steamserver.net
     A: 103.28.54.137, 103.28.54.146          ← 真 CDN，不是 .67
foo.lancache.steamcontent.com via 同一 view -> （NODATA）
lancache.steamcontent.com via 10.104.241.96:53（＝ LAN view .68）
  -> 192.168.9.67                             ← 缓存自己（这就是绝不能给 nginx 用 :53 的原因，环）
```

外部对照：本机 `getaddrinfo('lancache.steamcontent.com')` → `162.254.195.4/.5`。即 **zone 名本身在公网就有真记录**，回源就是「同一个名字，解析到 Valve CDN」。

补充事实：`/data/logs/access.log` 里 6 天来**只有 `lancache-heartbeat`**（0 条真实下载，`grep -vc lancache-heartbeat` = 0），所以「真实回源长什么样」没有流量侧的直接证据，本节结论全部来自镜像配置 + DNS（这也就是为什么第 7 节要把它列进「需实测」）。

## 6.3 现有 zone/域名清单能不能直接生成直连规则集 —— 能，且已经有了

- 规则集本体：`mihomo-headless-worker/src/data.ts:175-186` `lancacheZones`（`slot: 'custom'`、`behavior: 'domain'`、`target: 'DIRECT'`、`payload: ['+.lancache.steamcontent.com']`、`profiles: ['router']`）。
- 它被 `src/config.ts:389-401` 的通用阶梯循环（`at(rs.slot, ruleSet(...))`）渲染成 `RULE-SET,lancache zone,DIRECT`（落在 `custom` 槽），并注册 `/r/d214eaa9-…` provider（`src/config.ts:710-717`）。生成物实测（`src/__snapshots__/golden.test.ts.snap:3238-3242`，HEAD `0b1984e`）：

  ```yaml
  rules:
    - IN-NAME,hath,hath出口
    - RULE-SET,headscale域名,headscale出口      # home.exempt 槽
    - DST-PORT,22,SSH出口                        # port 槽
    - RULE-SET,lancache zone,DIRECT              # custom 槽 —— 已经有，位置也很靠前
    …
  ```

  注：家庭域名/排障通道的豁免现在由 `home.suffix` 槽在 `config.ts:366-375` 单独拼（`at('home.suffix', domainSuffix('example.com', 'tailscale'))` + `at('home.suffix', ipCidr(homeSubnetCidr, 'tailscale', 'no-resolve'))`），且仅 roaming 档案有（router 档为空数组），不在上表里展开。
- 清单源头是 `scripts/lancache-zones.py`（`ENABLED_SERVICES = {steam}`，从 uklans/cache-domains `steam.txt` 归一化，唯一一行就是 `lancache.steamcontent.com`），与 Corefile 的 zone 行做 drift check；`lancacheZones` 是同一份清单的第二个副本（注释里互相点名）。
- 所以**不需要生成新清单**：`+.lancache.steamcontent.com` 既匹配子域也匹配 apex（`data.ts:168-174` 的注释把“为什么必须带 `+.`”记下来了），正好覆盖回源名；且 domain 规则依赖 Host/SNI —— port 80 在 sniffer `HTTP.ports`（`80, 8080-8880`，`data.ts:122`）、port 443 在 `TLS.ports`（`443, 8443`，`data.ts:124`），两条路径都能拿到 Host/SNI。
- 唯一空档：如果嗅探失败（例如 CDN 回源是纯 IP、或 HTTP 无 Host），domain 规则集不命中，会落到 `MATCH,节点选择` 走代理。要堵这个空档需要 IP-CIDR 规则集（Valve CDN 段 / ASN），仓库里**没有**现成清单；`+.lancache.steamcontent.com` 之外也没有更宽的 zone（`foo.…` 在 public view 是 NODATA，说明上游只有一个精确名，不需要 wildcard 之外的补充）。

## 6.4 结论（C）

1. lancache 回源端口 = 80/443 ⇒ **属于「会被代理」的那批**。
2. 直连规则集已经存在且已在 router 档案生效（`RULE-SET,lancache zone,DIRECT`），无需新建；`scripts/lancache-zones.py` 与 `data.ts:lancacheZones` 已是「生成器 + 副本」，也不用再写脚本。
3. 真正的前提不是规则，而是**拓扑**：lancache（与 qbt）在 `home-cp-2` 这个 no-proxy 节点，出站不经过 mihomo。这条结论一旦因为「节点调度变化 / 节点级透明代理 / 把缓存搬到被代理的节点」而失效，80/443 会让它立刻被代理，此时唯一护栏就是上面那条 domain 规则集（能挡住 `lancache.steamcontent.com`，挡不住嗅探失败的回源）。
4. 附带风险（不在本轮范围但值得记一笔）：`rule-providers.lancache zone` 里 `proxy: 节点选择`（快照 `golden.test.ts.snap:3298-3304`）⇒ 规则集**自身**的 `/r/` 拉取走代理。在白名单方案下它是 443，属于白名单内，暂时自洽；但如果哪天把规则集 URL 换成非白名单端口，就会自锁。

---

# 7. 已验证 / 不确定 / 需实测

## 已验证（一手，可复现）

1. `SRC-IP-CIDR`/`SRC-IP-SUFFIX`/`SRC-PORT`/`DST-PORT`/`IN-PORT`/`IN-TYPE`/`AND`/`OR`/`NOT`/`RULE-SET` 的解析（`/tmp/mihomo-test -t` + `rules.ParseRule`，`rules/parser.go:43-90`）。
2. `AND`/`OR`/`NOT` 内引用 rule-provider：解析 OK、匹配 OK、缺 provider 被 config 拒绝（`AND,((RULE-SET,nosuch),…)` → `rule set [nosuch] not found`）。
3. 子规则 `no-resolve` / `src` 生效（`ResolveIP` 计数器：1 vs 0）。
4. 逻辑规则的条数限制：`NOT` 恰好 1 条；`AND,()` 恒真、`OR,()` 恒假；`MATCH`/`SUB-RULE` 被拒。
5. `DST-PORT` 只能 `/` / `-` 分隔；逗号静默错；`SRC-IP-SUFFIX` 是尾部字节匹配（`192.168.9.0/16` 命中 `10.20.9.0` 而不命中 `192.168.9.12`）。
6. `RULE-SET,…,src` 会连端口一起 swap（classical provider 里的 `DST-PORT` 变成源端口匹配）。
7. 一份完整的「nikki 端口白名单等价规则表」能通过 `mihomo -t`。
8. tun / tproxy / redirect 的源地址来源（sing-tun `stack_system.go:348-351`、`stack_gvisor_tcp.go:110-111`；`tproxy.go:37-43`；`redir/tcp_linux.go:21-43`；`adapter/inbound/socket.go:11-18`）。
9. tun 有 `exclude-dst-port(-range)`，实现为 `ip rule … dport … goto`（`listener/config/tun.go:43-46`、`sing-tun/tun_linux.go:619-641`）。
10. qbt 出站端口分布（§5.2，三窗口）+ uid 归属链条（`/proc/151` uid 1000 = `abc`，47361/8082/6771 全部对得上）。
11. lancache 回源端口 80/443 与 resolver 指向（镜像内 nginx 配置，`stream-enabled/10_sni.conf` 是生效链接）。
12. lancache zone 的解析：`:5353` 给真 CDN IP，`:53` 给 `.67`，子域在 public view 是 NODATA。
13. 仓库里已有 `RULE-SET,lancache zone,DIRECT`（`custom` 槽，router 档案 rules 第 4 条，快照 `golden.test.ts.snap:3241` @ HEAD `0b1984e`）。

## 不确定（有证据但没闭环）

1. **白名单端口上那 5-9 个非 Cloudflare 的 443 端点到底是不是 peer**（`193.42.63.33`、`51.195.18.111`、`198.98.48.123`、`221.180.216.41`、`195.170.172.142`）。443 上是 tracker 还是 peer，`/proc/net/tcp` 分辨不出来。
2. **UDP 侧的端口分布完全没测到**：qbt 的 UDP socket 都是 unconnected（`rem_address` 全 0），uTP/DHT 的对端端口需要抓包才能统计。BT 的 UDP 流量占比不小，结论「88-97% 在 ≥1024」只对 TCP 成立。
3. **`ip rule … dport … goto` 对转发流量是否生效**（§2.2b 的 ②）。读 fib 规则路径是「转发也走 rule 查找」，但没在路由器上 `ip rule`+实测。
4. **nikki 的 UCI tun 段与订阅 `tun:` 段的合并优先级**（订阅里只有 `endpoint-independent-nat`，`enable/stack/auto-route` 都由 nikki 出）。如果 nikki 的 tun 段整体覆盖，`exclude-dst-port-range` 从订阅下发不生效。
5. **Router 内核/iproute2 是否支持 fib rule 的 dport 选择器**（`FRA_DPORT_RANGE`）。
6. **lancache 真实回源的 Host 与 SNI**：日志里 6 天 0 条真实请求，本报告的回源名是从 zone + public DNS 推的，不是从流量观测的。302 重定向的目标域名完全未知（`$saved_upstream_location` 可能指向另一个 CDN 域）。
7. **`lancacheZones` 只覆盖 `+.lancache.steamcontent.com`**：如果 Valve 的 302 跳到别的主机名（非该 zone），domain 规则集挡不住，需要 IP-CIDR 兜底，仓库里没有这份清单。
8. **`mihomo-config` 的 `tun()` 会静默 strip 未知字段**这一点我只做了源码阅读（`src/tun.ts:5-29` zod 默认行为 + `tun() = tunSchema.parse`），没有跑一次断言。

## 需实测（按优先级）

1. **路由器上确认端口白名单的等价物选哪条路**：先 `ip rule show` / `ip rule show | grep -c dport`，确认内核支持 dport 规则；再临时加一条
   `ip rule add dport 51413 goto <nop>` 并从 LAN 侧发起 51413 连接，看它是否绕过 tun（`ip -s rule` 计数 + `nft`/conntrack）。这一步决定 §2.2 走 (a) 还是 (b)。
2. **把 (a) 方案（核心内负向规则）先落一份到 router 档案**，用 `mihomo -t` 通过后观察 24h：
   `flux`/面板里看 `hath出口`、`SSH出口` 是否仍正常，Nintendo/Steam 下载是否受影响（这两类是高位端口 + 域名规则的组合，正是等价写法会改变行为的地方）。
3. **确认 443 上的非 CF 端点性质**：在路由器/节点上 `nft`/`tcpdump` 抓 `tcp dport 443`，或用 qbt WebUI API `/api/v2/torrents/peers`（需凭据）对比 peer 列表；也可以临时给 qbt 加一条 `ip rule` 把它 443 流量打日志。
4. **UDP 端口分布**：在 cp-2 上 `tcpdump -ni any 'udp and not port 53' -c 20000` 统计（hostNetwork pod 的 DHT/uTP），否则「白名单的洞」只算了一半。
5. **lancache 真实回源抓一次**：找一台 Steam 客户端真正下载一个游戏（或 `curl -H 'Host: lancache.steamcontent.com' http://192.168.9.67/…` 造一次 miss），同时在 cp-2 抓 `tcp port 80 or 443`，确认 (i) 目的端口只有 80/443，(ii) SNI/Host 就是 `lancache.steamcontent.com`，(iii) 302 的目标域。
6. **确认 nikki 的 tun 段合并方式**：`uci show nikki | grep tun`、`nginx`/`/etc/init.d/nikki` 里 mihomo 的启动参数，以及路由器上 `cat` 实际生效的 config（不要看订阅原件）。
7. **验证 `tun()` strip 行为**：给 `mihomo-config` 加个一分钟的 vitest 断言，或在 `headless-worker` 里临时 `tun({'exclude-dst-port-range': ['1-20']} as any)` 打印结果——预期字段消失。

---

## 附：复现命令

```bash
# A. 规则语法/匹配（不改仓库）
cd /root/clone/mihomo && go build -o /tmp/mihomo-test .        # 只写 /tmp
/tmp/mihomo-test -d /tmp/mtcfg -f /tmp/mtcfg/good.yaml -t      # 好/坏配置对比
# 数据结构级验证：/tmp/mhverify（go.mod 里 replace 到 /root/clone/mihomo）
cd /tmp/mhverify && go run .                                    # §1.1-1.2 的表

# B. peer 端口
kubectl exec -i -n qbittorrent-private deploy/qbittorrent -- python3 - < /tmp/ports6.py
kubectl exec -n qbittorrent-private deploy/qbittorrent -- \
  sh -c 'grep "^abc" /etc/passwd; stat -c %u /proc/151; grep -n "Session.Port" /config/qBittorrent/qBittorrent.conf'

# C. lancache
kubectl exec -n lancache deploy/lancache -- \
  sh -c 'cat /etc/nginx/sites-available/upstream.conf.d/{10_resolver,30_primary_proxy,40_redirect_proxy}.conf
         ls -l /etc/nginx/stream-enabled/; cat /etc/nginx/stream-available/10_sni.conf'
kubectl exec -n lancache deploy/lancache -- sh -c 'grep -vc lancache-heartbeat /data/logs/access.log'  # → 0
# DNS 对照（:5353 public view vs :53 LAN view）
kubectl get svc -n dns          # dns 10.104.241.96 / dns-resolver 10.98.63.65
```
