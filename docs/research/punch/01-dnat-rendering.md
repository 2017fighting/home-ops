---
title: 路由器上的 DNAT 渲染方式 —— 自有 nft table + fw4 include，还是 procd data.firewall
date: 2026-11-25
scope: 路由器（ImmortalWrt，Linux 6.12.94 x86_64，nftables 1.1.6，firewall4 2025.03.17~b6e51575-r2，natmapt-20260214-r6）；备用 bind 端口 27500；目标 192.168.9.64:443（Edge Gate，通配 TLS）；探针来自 vps-hk-langlang（156.238.232.31）
sample: 生产两条 natmap 实例（`-b 44388` → 192.168.9.71:44388、`-b 27257` → 192.168.9.70:6881，pid 9668/9669）作为对照，全程未停止、未改 `/etc/config/natmap`、未碰 `/www/natmap/*`
status: 实测（含临时改动，已完全回滚；`nft list ruleset` 与 `uci export firewall` 与改前备份逐行一致）
---

# 结论（先看这里）

**0. 一句话：选 A（自有 `table ip punch` + fw4 include），hook 用 `priority dstnat - 5`，include 文件第一行必须是
`destroy table ip punch`，持久化路径用 fw4 的自动 include（`/usr/share/nftables.d/ruleset-post/*.nft`），
而 punchd 每个 tick 自己 `nft -f` 应用并回读校验。** 两种机制都端到端跑通；A 胜在「一次 punch 变更不重写
整个生产防火墙」，B 胜在「fw4 自己保证一致性」——第 6 节有权衡表。

**1. 两种机制都能真正转发，证据级别相同。** 从 VPS 打 `120.244.157.23:36284`（备用 punch 的公网映射）：

```
CONNECTED(00000003)
subject=CN = example.com                       # Edge Gate 的通配证书
New, TLSv1.3, Cipher is TLS_AES_256_GCM_SHA384
Verify return code: 0 (ok)
→ HTTP 200，body 是 whoami pod 的输出：
Hostname: whoami-5f659d88b-q65s6
X-Forwarded-For: 156.238.232.31               # = VPS 自己的地址，说明这条路是完整穿过去的
```

两种机制产生的 conntrack 元组与生产 natmap 规则**同构**：

```
# A（自有 table，-105）
src=156.238.232.31 dst=10.12.15.206 sport=56844 dport=27500   → src=192.168.9.64 ... sport=443   [ASSURED]
# 生产（natmap，fw4 链内 priority 0）
src=223.97.183.40 dst=10.12.15.206 sport=9492  dport=44388   → src=192.168.9.71 ... sport=44388 [ASSURED]
```

**2. A 的第一个坑：重复 include 不报错，会静默追加规则。** `table ip punch { chain prerouting { … } }`
再 include 一次，nft 把 `chain` 当 `add chain`（幂等），然后把规则**再加一遍** —— 实测一次 reload 后
`tcp dport 27500 dnat …` 从 1 条变 2 条，且以后每次 reload 继续长。include 文件必须以
`destroy table punch` 开头（`destroy` 对不存在的表 rc=0；`delete` rc=1，第一次上电就会失败）。

**3. A 的第二个坑：删掉 include 段并不会删掉 table。** `fw4 reload` 只 `flush table inet fw4`
（`/sbin/fw4:start()` 渲染的首两行就是 `table inet fw4` + `flush table inet fw4`），别的 table 一律不碰。
实测：删掉 include 段/文件 + reload 后 table 仍在、端口仍通（`http=200`）。**删除路径必须显式
`nft delete table punch`**，这是 punchd 的责任，不是 fw4 的。

**4. A 的失败是安静的，但安全。** include 文件语法错时，`nft -f` **整批回滚**：旧 fw4 规则集原封不动
（handle 479/480/481 → 仍是 479/480/481，计数器继续累加），只有 include 没生效；但 `fw4 reload` **仍然
返回 0**（错误只在 stderr）。→ punchd 必须 `nft list chain ip punch prerouting` 回读，不能信 fw4 的退出码。

**5. B 没有重复问题，但每次变更重写整个防火墙。** B 的规则由 fw4 每次重建整链，3 次 reload +
`/etc/init.d/firewall restart` 后恒为 1 条，并且自带 `counter`。代价：一次 punch 变化 = 一次 `fw4 reload`
（实测 **≈330 ms**，且由 procd 异步触发，规则在 **≈1 s** 内生效），而 A 只 `nft -f` 一张小表
（实测 **60–150 ms**，见 §7 的测法），完全不触生产规则。

**6. hook 优先级：两种都行，选 -5 是因为顺序与生产一致。** `dstnat - 5`（= -105，fw4 主链之前）与
`dstnat + 5`（= -95，fw4 主链之后、即 `meta nfproto ipv4 fullcone` 语句之后）**实测都能转发**（都是
`http=200`）。生产 natmap 的重定向位于 `dstnat_wan` 内、fullcone 语句**之前**；-105 保持了同一个相对顺序，
所以选它，而不是「因为 +5 不行」。

**7. 路由器重启没有实测**（安全边界禁止），只能按两段已测事实推断，见 §5.3。

---

# 1. 方法与安全边界

路由器上跑着两条生产 natmap（`/usr/bin/natmap -k 30 -s stun.m-online.net -h www.baidu.com -f 66 -b 44388 …
-i pppoe-wan`、同样的 `-b 27257`），它们承载 hath 与 qBittorrent 两条 punch。全程遵守：

- 只用**备用端口 27500**、独立 table（`ip punchtest`）、独立 include（`/etc/punchtest.nft` /
  `ruleset-post/punch.nft`）、独立 procd 服务（`punchtest`）；
- 不动 `/etc/config/natmap`、`/www/natmap/*`、不重启 `/etc/init.d/natmap`、不重启路由器；
- 改前备份（本机 `/tmp`，时间戳 1795602882）：

```bash
ssh router 'uci export firewall' > /tmp/fw-backup-$(date +%s).uci
ssh router 'nft list ruleset'    > /tmp/nft-backup-$(date +%s).nft
ssh router 'uci export natmap'   > /tmp/natmap-backup-$(date +%s).uci
```

关键拓扑（后面每条推断都基于它）：`pppoe-wan` = `10.12.15.206`（运营商 CGNAT 私网段），公网地址
`120.244.157.23`，LAN `br-lan` = `192.168.9.1/24`，fw4 zone 名 `wan`（`fw4 -q device pppoe-wan` → `wan`）。

# 2. 基线

## 2.1 生产规则长什么样

```
chain dstnat {
	type nat hook prerouting priority dstnat; policy accept;
	iifname "br-lan"     jump dstnat_lan      comment "!fw4: Handle lan IPv4/IPv6 dstnat traffic"
	iifname "pppoe-wan"  jump dstnat_wan      comment "!fw4: Handle wan IPv4/IPv6 dstnat traffic"
	…
}
chain dstnat_wan {
	meta nfproto ipv4 tcp dport 44388 counter packets 358831 bytes 21464435 dnat ip to 192.168.9.71:44388 comment "!fw4: ubus:natmap[cfg023b66] redirect 0"
	meta nfproto ipv4 tcp dport 27257 counter packets 191362 bytes 11084271 dnat ip to 192.168.9.70:6881  comment "!fw4: ubus:natmap[cfg043b66] redirect 0"
	meta nfproto ipv4 fullcone                                                                      comment "!fw4: Handle wan IPv4 fullcone NAT dstnat traffic"
}
```

即：natmap 的重定向**排在 fullcone 语句之前**（同一个链内，顺序有意义）。另有
`table inet honk_nfqueue`（`chain udp_decision { type filter hook prerouting priority -250; meta l4proto udp
meta mark & 0xc0000000 == 0xc0000000 queue to 320 }`）—— 只在 UDP 上抢在 dstnat 之前，对 TCP punch 无影响。

`table ip filter {}` / `table ip nat {}` 是空壳（fw3 时代残留）。

## 2.2 外部可达性基线（VPS）

```bash
ssh vps-hk-langlang 'nc -vz -w5 120.244.157.23 38697'   # → …38697 open   （hath 的 punch）
ssh vps-hk-langlang 'nc -vz -w5 120.244.157.23 38698'   # → …38698 open   （qb 的 punch）
```

两条生产 punch 从外网都活着；VPS 直接连 `192.168.9.64:443` 超时（正常，那是 LAN 地址）。

# 3. 机制 A：自有 nft table + fw4 include

## 3.1 起一条备用 punch（27500）

```bash
ssh router 'printf "#!/bin/sh\necho \"\$(date +%%s) ARGS: \$*\" >> /tmp/notify.log\n" > /tmp/notify.sh; chmod +x /tmp/notify.sh'
ssh router '(setsid natmap -k 30 -s stun.m-online.net -h www.baidu.com -f 66 -b 27500 -4 -i pppoe-wan \
             -e /tmp/notify.sh > /tmp/punchtest-natmap.log 2>&1 &)'
```

（与题面给的命令的差异：**加了 `-f 66`**，照抄生产实例的 fwmark，免得这条流走错路由表；其余一致。）

`-e` 回调的参数（`/tmp/notify.log`）：

```
1795603156 ARGS: 120.244.157.23 36284 2001::8dbc:78f4:9d17 27500 tcp 10.12.15.206
                 └ 公网 IP       └ 公网端口  └ ip4p            └ 内网端口  └ proto  └ 内网 IP
```

所以这条备用 punch = **`120.244.157.23:36284` → 内网 27500**。注意 carrier 不保端口
（27500 → 36284），与 ADR-0044 fact 2 一致。

**装重定向前先打一次**（重要，说明「punch 本身」不等于「可达」）：

```bash
ssh vps-hk-langlang 'nc -vz -w5 120.244.157.23 36284'   # → Connection refused
```

fullcone 不会把一个外部 SYN 交给一个已 connect 的 socket —— **punch 提供映射，DNAT 才提供服务**。
（路由器侧 conntrack 证实 natmap 的 socket 在：`src=10.12.15.206 … sport=27500 dport=80 ESTABLISHED`。）

## 3.2 A1：UCI `config include`（显式路径）

```bash
ssh router 'cat > /etc/punchtest.nft <<"EOF"
table ip punchtest {
	chain prerouting {
		type nat hook prerouting priority dstnat - 5; policy accept;
		tcp dport 27500 dnat ip to 192.168.9.64:443 comment "punchtest-spike spare-27500"
	}
}
EOF
uci add firewall include >/dev/null
uci set firewall.@include[-1].type="nftables"
uci set firewall.@include[-1].path="/etc/punchtest.nft"
uci set firewall.@include[-1].position="ruleset-append"
uci commit firewall'
```

`fw4 print | tail -3` 证实 include 落在**整份 ruleset 的末尾、`table inet fw4` 闭合大括号之后**：

```
}
include "/etc/punchtest.nft"
```

可选的 `position`（`/usr/share/ucode/fw4.uc:parse_includeposition`）只有
`ruleset-{prepend,append}`（顶层）、`table-{prepend,append}`（`inet fw4` 表内）、`chain-{prepend,append}`
（须配 `chain`）；默认 `table-append`。**`/etc/nftables.d/*.nft` 不能用来建独立 table** —— 那目录的
README 明说「included by the firewall4 ruleset **within the inet/fw4 table context**」。

`fw4 reload` 之后规则生效、外部可达（见 §0.1 的 TLS/HTTP 证据）。

## 3.3 A 的重复陷阱（实测）

不带 `destroy` 再 `fw4 reload` 一次：

```
table ip punchtest {
	chain prerouting {
		type nat hook prerouting priority dstnat - 5; policy accept;
		tcp dport 27500 dnat to 192.168.9.64:443 comment "punchtest-spike spare-27500"
		tcp dport 27500 dnat to 192.168.9.64:443 comment "punchtest-spike spare-27500"   ← 2 条
	}
}
```

`nft -f` 对已存在的 chain 是 `add chain`（幂等）+ 再追加规则，**既不报错也不去重**。加保护：

```
destroy table ip punchtest          # nft 1.1.6：对不存在的表 rc=0
table ip punchtest { … }
```

（`delete` 对不存在的表 rc=1，第一次上电/重启后必失败，不能代替。）

加保护后连续两次 reload，规则恒为 1 条。

## 3.4 A 的验收四项

| 测试 | 命令 | 结果 |
|---|---|---|
| 初始 | VPS `curl --resolve whoami.example.com:36284:120.244.157.23` | `http=200`，`tls_verify=0` |
| `fw4 reload` ×2 后 | 同上 | `nc … open`，`http=200` |
| `/etc/init.d/firewall restart` 后 | 同上 | `http=200`；顺带 `38697/38698` 仍 open |
| 手工删表 + reload | `nft delete table ip punchtest; fw4 reload` | table 被重建（`rules=1`），端口恢复 |
| 删 include 段 + reload | `uci delete firewall.@include[0]; uci commit firewall; fw4 reload` | **table 残留、端口仍通**（`http=200`）→ 见 §0.3 |
| `nft delete table ip punchtest` | — | 端口立刻 `Connection refused`，`nft list tables` 无残留 |

## 3.5 A 的失败模式（坏 include）

```bash
ssh router 'printf "destroy table ip punchtest\ntable ip punchtest {\n chain prerouting {\n  tcp dport 27500 fxdnat ip to 192.168.9.64:443\n }\n}\n" > /etc/punchtest.nft'
ssh router 'fw4 reload'; echo rc=$?
```

```
/etc/punchtest.nft:4:44-44: Error: syntax error, unexpected colon, expecting newline or semicolon
reload rc=0                       ← 注意：退出码 0
```

handle 对比证明**整批被丢弃、旧规则集原封不动**（nft 的 batch 是原子的）：

```
坏 reload 前:  dport 44388 … # handle 479 / 27257 … # handle 480 / fullcone # handle 481
坏 reload 后:  dport 44388 … # handle 479（counter 继续涨）… 同上
好 reload 后:  # handle 592 / 593 / 594（计数器归零，全表重建）
```

副作用是：**旧 punch 规则也连同旧 ruleset 一起留下了**（这次是好事；但也意味着「坏 include」不会让
punch 消失、也不会报错）。punchd 因此必须自己回读。

## 3.6 A2：fw4 的自动 include（推荐，零 provisioning）

fw4 默认 `auto_includes=1`，会扫 `/usr/share/nftables.d/{ruleset-pre,ruleset-post,table-pre,table-post}/*.nft`
（`fw4.uc:load()`）：

```bash
ssh router 'mkdir -p /usr/share/nftables.d/ruleset-post
cat > /usr/share/nftables.d/ruleset-post/punch.nft <<"EOF"
destroy table ip punchtest
table ip punchtest {
	chain prerouting {
		type nat hook prerouting priority dstnat - 5; policy accept;
		tcp dport 27500 dnat ip to 192.168.9.64:443 comment "punchtest-spike auto-include"
	}
}
EOF'
ssh router 'fw4 print | tail -2'
```

```
}
include "/usr/share/nftables.d/ruleset-post/punch.nft"
```

`fw4 reload` 的日志里也有 `[!] Automatically including '/usr/share/nftables.d/ruleset-post/punch.nft'`。
实测：VPS `http=200`；reload ×3 恒 1 条；`/etc/init.d/firewall restart` 后仍 1 条；`nft delete table` 后
下一次 reload 自动重建（`rules=1`）。**完全不需要改 UCI** —— 这正是 ADR-0044 想要的
「路由器是哑执行器，不是第二个声明源」。删文件同样会残留 table（同 §0.3）。

## 3.7 hook 优先级实测

```bash
# priority -105 与 dstnat - 5 等价（nft 归一化打印）
printf 'table ip prio_test { chain c { type nat hook prerouting priority -105; policy accept; } }' | nft -f -
nft list table ip prio_test   # → type nat hook prerouting priority dstnat - 5; policy accept;
```

两种优先级都真跑过：`dstnat - 5` → `http=200`；`dstnat + 5` → `http=200`。
`nft list hooks` 在本 build 上返回空（rc=0、无输出），所以 hook 顺序只能靠「两条链都实测能转发 + fw4 链内
语句顺序」间接确认，这里不假装有直接证据。

---

# 4. 机制 B：procd `data.firewall`（natmapt 的做法）

## 4.1 数据在哪、怎么被采

fw4 通过 `bus.call("service", "get_data", { "type": "firewall" })` 收规则（`fw4.uc:625`），注释名格式
`ubus:<svc>[<inst>] <type> <n>`（`fw4.uc:706-735`）：

```
"natmap": {
  "cfg023b66": { "firewall": [ { "type":"redirect","target":"DNAT","name":"cfg023b66","family":"ipv4",
                                 "proto":"tcp","src":"wan","src_dport":"44388",
                                 "dest_ip":"192.168.9.71","dest_port":"44388","reflection":false } ] },
  "cfg043b66": { … 27257 → 192.168.9.70:6881, reflection:true }
}
```

`src` 是 **fw4 zone 名**（`fw4 -q device pppoe-wan` → `wan`），不是设备名 —— natmap 的 init 里那行
`src="$($FW -q device $bind_ifname)"` 就是这个意思。

**第一个坑（实测）：`procd_open_data` 必须写在 `procd_open_instance` 里面。** 写在 `start_service` 顶层
时，`service get_data type=firewall` 里根本没有这个服务；procd 还把它当成一个名叫 `data` 的实例列出来
（`service list` 里 `"data": {"running": false}`）。natmap 的 init 之所以对，是因为它在
`natmap_instance()` 里先 `procd_open_instance` 再 `procd_open_data`。

## 4.2 一次性探针服务

```bash
cat > /etc/init.d/punchtest <<"EOF"
#!/bin/sh /etc/rc.common
USE_PROCD=1
START=96

start_service() {
	procd_open_instance punchtest0
	procd_set_param command /bin/sleep 600
	procd_set_param respawn

	procd_open_data
	json_add_array firewall
		json_add_object ""
			json_add_string type redirect
			json_add_string target DNAT
			json_add_string name punchtest
			json_add_string family ipv4
			json_add_string proto tcp
			json_add_string src wan
			json_add_string src_dport 27500
			json_add_string dest_ip 192.168.9.64
			json_add_string dest_port 443
			json_add_boolean reflection 0
		json_close_object
	json_close_array
	procd_close_data

	procd_close_instance
}

service_started() { procd_set_config_changed firewall; }
service_stopped() { procd_set_config_changed firewall; }
EOF
chmod +x /etc/init.d/punchtest && /etc/init.d/punchtest start
```

`/bin/sleep 600` 只是占位守护进程（真实的 punchd 就是它自己的守护进程）。**不需要手动 `fw4 reload`**：
`service_started` 里的 `procd_set_config_changed firewall` 命中 `/etc/init.d/firewall` 的
`procd_add_reload_data_trigger firewall`，procd 异步跑 `fw4 reload`。几秒后：

```
chain dstnat_wan {
	… dport 44388 …  # !fw4: ubus:natmap[cfg023b66] redirect 0
	… dport 27257 …  # !fw4: ubus:natmap[cfg043b66] redirect 0
	meta nfproto ipv4 tcp dport 27500 counter packets 0 bytes 0 dnat ip to 192.168.9.64:443 comment "!fw4: ubus:punchtest[punchtest0] redirect 0"
	meta nfproto ipv4 fullcone  comment "!fw4: Handle wan IPv4 fullcone NAT dstnat traffic"
}
```

位置与生产规则完全相同（**fullcone 语句之前**），而且 fw4 自动加了 `counter`。

VPS 验证：`nc … 36284 open`、TLS `subject=CN = example.com` / `Verify return code: 0`、
`Hostname: whoami-5f659d88b-q65s6`、`X-Forwarded-For: 156.238.232.31`。**端到端通。**

## 4.3 B 的验收四项

| 测试 | 结果 |
|---|---|
| `fw4 reload` ×3 | 规则恒 **1** 条（fw4 每次重建整链，天然不会重复），每次都仍能转发 |
| `/etc/init.d/firewall restart` | 规则仍在（1 条），端口通 |
| `punchtest stop` | 规则**自动消失**（≈1 s 内，procd 触发异步 reload），VPS `Connection refused` |
| `punchtest start` | 规则回来（1 条），VPS `http=200` |
| 生命周期 | 规则**绑定在 procd 实例上**：服务不在 = 规则不在。改一个 punch 的 bindPort ⇒ 改数据 + 重启实例 + 等一次异步 fw4 reload |

# 5. `fw4` 语义 / 重启

## 5.1 从 `/sbin/fw4` 读出来的（决定 A 的所有坑）

```
start/reload:  ACTION=start  utpl -S main.uc | nft -f      # reload 只是先 rm -f $STATE 强制重读 ubus 数据
               ACTION=includes utpl -S main.uc            # 第二趟，专门跑 script include
stop:          nft delete table inet fw4; rm -f $STATE
flush:         nft list tables | while read … nft delete table "$family" "$table"   # 删掉所有 table
restart:       print | nft -c -f   →  stop → start                                 # 先 check，坏规则不会重启
```

推论（都实测过）：① 渲染结果第一行是 `table inet fw4` + `flush table inet fw4` → **只 flush 自己的表**，
A 的 table 不受影响（所以必须自带 `destroy`）；② `fw4 flush` / `/etc/init.d/firewall stop` 会删**所有**
table（A 的也没了，下一次 `fw4 start` 从 include 文件重建）；③ `reload` 不预检、`restart` 预检；④ 因为
nft batch 原子，**坏 include 让整批回滚**而不是把防火墙打成半截。

## 5.2 时间成本（busybox `date` 没有毫秒分辨率，用 N 次循环总量减 `/bin/true` 基线）

```
20 × fw4 reload   = 6869 ms（基线 20 × /bin/true = 247 ms）   ⇒ ≈ 331 ms / 次
20 × punchtest 重启 =  707 ms                                 ⇒ 异步，不算在命令返回时间里
200 × nft -f（整表 destroy+重建）= 30885 ms（基线 1369 ms）    ⇒ ≈ 147 ms / 次
100 × nft -f（另一轮）            ≈ 76 ms / 次                 ⇒ 净 ≈ 60 ms
```

即：**A 的一次应用 60–150 ms 且只碰自己那张表；B 的一次应用 ≈330 ms 且重建整个生产防火墙**，还额外有
≈1 s 的 procd 异步延迟。对 15 s 的 reconcile 周期两者都够，但 A 的爆炸半径小一个量级。

## 5.3 路由器重启（**未实测**，安全边界禁止）

只有两段已测事实可用：① fw4 在 `START=19` 渲染（此时读不到任何还没起来的服务的 ubus 数据）；
② 服务起来后 `procd_set_config_changed firewall` → 异步 `fw4 reload`（实测 ≈1 s 内规则出现）。

- **A**：include 文件在磁盘上（fw4 在 START=19 就渲染它），所以 **punch 的 redirect 先于任何 punch 进程
  恢复**；表与端口在 natmap/punchd 起来之前就已经指向 `VIP:listenPort`。若固件升级/重置丢了文件，punchd
  第一个 tick 重写即可。
- **B**：fw4 先渲染（读不到数据），服务起来后触发 reload，规则才出现（≈1 s 窗口）。
- 两者都需要「punch 的进程」活着才有映射（A 的规则不含映射，B 的规则也只是规则）—— **重启后真正补的是
  punch 进程本身**，这一点 ADR-0044 的「路由器重启靠下一 tick 自愈」已经覆盖。

# 6. 推荐

**A：自有 `table ip punch` + fw4 include，hook `priority dstnat - 5`。** 具体形态：

1. punchd 每 tick 渲染 `punch.nft`：首行 `destroy table ip punch`，然后一张 `table ip punch`，一条 punch
   一条规则（`tcp dport <bindPort> dnat ip to <VIP>:<listenPort>`）。
2. **先写文件，再 `nft -f`**（顺序重要：并发的一次 fw4 reload 会按文件重建，文件必须是新的，
   否则会把刚应用的规则回滚成旧状态）。
3. 持久化用 A2（`/usr/share/nftables.d/ruleset-post/punch.nft`，自动 include）。若坚持显式，用 A1 的
   `config include` 指向 `/etc/punch.nft`，但那要一行 UCI，与「路由器不存声明」相悖。
4. 每次应用后**回读** `nft list chain ip punch prerouting` 校验；不要相信 `fw4 reload` 的退出码（§0.4）。
5. 删除一条 punch = 重渲染文件（少一行）+ `nft -f`；fw4 不会替你删（§0.3）。

为什么不是 B（尽管 B 是 natmapt 两年在用的路径，也是 ADR-0044 原本倾向「值得抄」的那条）：

| | A（自有 table + include） | B（procd `data.firewall`） |
|---|---|---|
| 一次变更的爆炸半径 | 只重建自己那张表（60–150 ms），**不碰生产规则** | 重建**整个** `inet fw4`（≈330 ms）+ ≈1 s 异步 |
| 状态归属 | punchd 的渲染结果（可整表重算） | procd 实例的启动数据（改一次要重启实例） |
| 重复/漂移 | 需要 `destroy` 保护（§0.2），需要自己删表（§0.3） | fw4 保证（重建整链），自带 counter |
| 与 fw4 的一致性 | 靠 hook 优先级 + `ct status dnat accept`（两者都实测通） | fw4 自己生成 zone/reflection/注释 |
| 失败可见性 | 坏文件静默回滚，fw4 rc 仍是 0 → **必须自己回读** | 规则不在链里就是没成，`service get_data` 可查 |
| 重启后顺序 | fw4 渲染时就有规则（早于进程） | 服务起来后再 reload（≈1 s 窗口） |
| 需要写的代码 | 一个渲染函数 + `nft -f` + 回读 | procd 实例（一 punch 一实例）+ 异步 reload 等待 |

决定性的一条是第一行：**punch 是运行时频繁变化的对象（ADR-0044：`bindPort` 由 CR 声明、15 s reconcile），
而 B 的数据只在实例启动时可写** —— 于是 B 被迫「一行 desired state = 一个 procd 实例 = 一次整防火墙重建」，
A 则是「一次小表重写」。B 的一致性优势（fw4 自己保证的那部分）在 A 里可以用一条回读补上，成本低得多。

# 7. 残余风险

1. **hook 与 fullcone 的先后**：-105 在 fw4 主链（含 fullcone 语句）之前，与生产 natmap 的相对顺序一致；
   +5（之后）也实测能转发。`nft list hooks` 在本 build 上无输出，所以顺序没有内核级直接证据，只有
   「两种都能转发」+ 「fw4 链内语句顺序」两条间接证据。真正要守的是：**不要在 -105 处管别的端口**。
2. **`fw4 reload` 语义**：只 flush `inet fw4`。A 的表因此在 reload 后既不会被清掉（需要自带 `destroy`，
   否则规则翻倍），也不会被删掉（删文件删不掉表）。`fw4 flush` / `/etc/init.d/firewall stop` 反过来会删
   所有表 —— A 的表也随之消失，下一次 `fw4 start` 从 include 重建。
3. **静默失败**：include 坏 → nft 批回滚 → 旧规则集留下 → `fw4 reload` rc=0。必须回读。
4. **`auto_includes` 可被关掉**：`firewall.@defaults[0].auto_includes=0` 会让 A2 不再被渲染，且**没有任何
   提示**。punchd 开机自检时可以断言这个选项（或改用 A1 的显式 include）。
5. **重启未实测**（§5.3）：结论是推断的。另有一条未测但影响明确的：**固件升级会覆盖 `/usr/share`**，
   punchd 的第一个 tick 会重写文件，但如果 punchd 自己不在镜像里，A2 的文件也不会在。
6. **删/改 redirect 不杀已建立的连接**：conntrack 里 `TIME_WAIT`/`ESTABLISHED` 条目会继续活着直到过期
   （实测删表后新连接立刻 `refused`，老条目自然老死）。所以「punch 变端口」不影响已连上的 peer，这是
   好事，但别指望它立刻断开。
7. **UDP**：`honk_nfqueue` 在 priority -250（任何 dstnat 之前）把 UDP 丢给 mihomo，UDP punch 的语义完全
   不同。ADR-0044 已限定 TCP only，这里只是记一笔。
8. **写 `/usr/share` 的惯例问题**：那是镜像自己的目录。若不想让 punchd 写它，A1 的
   `/etc/punchtest.nft` + 一行 UCI include 是等价替代（差别只是「一行 UCI」）。
9. **`nft -f` 不是免费的**：整表 destroy+重建 60–150 ms（比一行的 `add rule` 贵），换来的是幂等。15 s 周期
   完全够；不要把它放进更热的循环。

# 8. 回滚记录（实际执行的命令）

改前备份（本机）：

```bash
ssh router 'uci export firewall' > /tmp/fw-backup-1795602882.uci
ssh router 'nft list ruleset'    > /tmp/nft-backup-1795602882.nft
ssh router 'uci export natmap'   > /tmp/natmap-backup-1795602882.uci
```

回滚（按顺序，已全部执行）：

```bash
# A1：UCI include + 文件
ssh router 'uci delete firewall.@include[0]; uci commit firewall'
ssh router 'rm -f /etc/punchtest.nft; fw4 reload'
# A 的 table（fw4 不会替你删）
ssh router 'nft delete table ip punchtest'
# A2：自动 include
ssh router 'rm -f /usr/share/nftables.d/ruleset-post/punch.nft; rmdir /usr/share/nftables.d/ruleset-post; fw4 reload'
# B：探针服务
ssh router '/etc/init.d/punchtest stop; /etc/init.d/punchtest disable; rm -f /etc/init.d/punchtest /etc/rc.d/S96punchtest'
# 备用 punch 进程 + 临时文件
ssh router 'kill 19117; rm -f /tmp/notify.sh /tmp/notify.log /tmp/punchtest-natmap.log /tmp/t.nft'
```

若整个防火墙真被打坏（本实验没有发生）的恢复路径：`uci import firewall < /tmp/fw-backup-….uci` +
`fw4 restart`（`restart` 先 `nft -c` 预检，坏规则不会把防火墙重启成半截）。

**回滚后的一致性证明**（本机 /tmp 与路由器对比）：

```
nft list ruleset     → 与备份 content-identical（忽略 counter / handle / table 顺序）
                       norm(): s/counter packets N bytes N/C/; s/# handle N//; 逐行排序后 diff → 空
uci export firewall  → 与备份 diff 为空
uci export natmap    → 与备份 diff 为空
table 清单           → table ip filter / table ip nat / table inet honk_nfqueue / table inet fw4（无 punchtest）
natmap 进程          → 9668、9669 两条都在
dstnat_wan           → 两条 ubus:natmap redirect 都在（44388 → .71:44388、27257 → .70:6881）
/www/natmap/         → hath.json、qb-private.json 仍在（mtime 未变）
VPS 外部探测          → 38697 open、38698 open；备用 36284 Connection refused（无残留）
```
