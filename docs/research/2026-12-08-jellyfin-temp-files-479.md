# jellyfin 临时文件写出（#479）实测记录 — 2026-12-08

只读测量，全部在 `pg-1` 主库上完成。索引候选与 `work_mem` 候选都装在 `BEGIN … ROLLBACK`
事务里，测完即弃，线上没有留下任何 DDL 或参数改动（`temp_files=95` 计数里含本次探针）。

## 环境

| 项 | 值 |
|---|---|
| 服务器 | PostgreSQL 18.6 (Debian 18.6-1.pgdg12+2) |
| `work_mem` | 8 MB（`temp_buffers` 8 MB） |
| `shared_buffers` | 256 MB |
| `random_page_cost` / `effective_io_concurrency` | 1.1 / 16（iSCSI） |
| `BaseItems` | 13,246 行 / 32 MB（14 MB 堆 + 索引），平均行宽 720 B |
| `pg_stat_statements` 窗口 | 自 2026-12-05 16:44 +08 |
| jellyfin 镜像 | `ghcr.io/jpvenson/jellyfin.pgsql:10.11.11-1`（submodule = upstream v10.11.11） |

## 1. 临时文件到底出自哪个算子

issue 的判断是「内层 `ORDER BY "SortName" LIMIT/OFFSET` 与「外层九列 sort」两个排序都落盘」。
实际拿 Q1（`WHERE "ParentId" = $1`，7 天里 20 个临时文件 / 291 MB）真实 SQL 跑
`EXPLAIN (ANALYZE, BUFFERS)`，用生产参数（`jav` 目录，577 个子项）：

```
Sort (actual time=76.708..82.146 rows=7682)
  Sort Key: b."SortName", b."Id", b1."ItemId", b1."ProviderId",
            b2."Id", b2."ItemId", u."ItemId", u."UserId", u."CustomDataKey"
  Sort Method: external merge  Disk: 14200kB
```

- **只有一个落盘排序**，就是外层那 9 列排序；`Disk: 14200kB` 与日志里的
  `size 14540800` 逐字节吻合（日志按 `work_mem` 增量上报）。
- **内层排序根本不落盘**：同一计划里它的输入是 577 行、`quicksort Memory: 1177kB`。
  issue 里「对 13k 行按 SortName 排序就是 ~16MB」的推理对**过滤前**的全表成立，对这条
  查询不成立——`WHERE "ParentId" = $1` 之后只有 577 行。
- 落盘的原因是外层排序键**包含 4 张集合表的行**（providers/metadata/UserData/images 笛卡尔
  展开成 7,682 行），并且每行都带着 `BaseItems` 的 60 个输出列。

## 2. 加索引无效（候选改法 #1 被实测否定）

磁盘排序的输入是「过滤后 577 行 × 4 表 join 展开后的宽行」，`SortName` 索引能消除的是
**排序输入的产生方式**，消除不了**排序输入本身**：

| 候选 DDL（事务内） | 外层 sort | 耗时 |
|---|---|---|
| 基线（无新索引） | external merge **14200 kB** | 84.7 ms |
| `("ParentId","SortName")` | external merge **14200 kB** | 91.3 ms |
| `("SortName")` | external merge **14200 kB** | 84.9 ms |

三种情况计划都是 `Bitmap Index Scan on IX_BaseItems_ParentId` + HashAggregate + 9 列 Sort；
加索引既没改计划也没减字节。issue 里「让内层排序走索引」的前提（内层在落盘）不成立。

顺带说明：`("IsVirtualItem","MediaType","SortName")` 这类索引对 Q2/Q3（`LIMIT 100`）
同样不产生差异——它们已经走 `top-N heapsort Memory: 348kB`，不落盘。

## 3. 增大 `work_mem` 有效（问题里说「不划算」需要修正）

| `work_mem` | 外层 sort | 耗时 |
|---|---|---|
| 8 MB（现值） | external merge **14200 kB** | 84.7 ms |
| 16 MB | quicksort Memory **14424 kB** | 79.1 ms |
| 24 MB | quicksort Memory **14424 kB** | 68.2 ms |

也就是说这个库**只要 16 MB** 就能收进内存：`BaseItems` 只有 13,246 行，最大父级 577 行，
最坏语料（`jav` 目录）的排序输入 14.2 MB。issue 里「要覆盖 16MB 那一档得给每个排序节点
~16MB，而 primary 峰值已 804Mi/1Gi」的顾虑仍然成立，但代价的量级是 `work_mem=16MB`：
memory limit 1Gi、`max_connections` 下并发排序节点才是真正的乘数，不是 16MB 本身。
16 MB 的收益是**把这条查询的临时文件降到 0**，而不是 issue 设想的「只能再砍 10%」。

## 4. 候选改法 #2 有效，且是唯一把落盘真正消除掉的形状

先分页取 Id、再回查 4 张集合表（等价于 EF 里把 `ApplyNavigations` 换成 `AsSplitQuery`，
或先 `Select(e => e.Id)` 再 `Where(ids.Contains)`）：

```
Sort (actual time=25.161..25.623 rows=7682)
  Sort Method: quicksort  Memory: 887kB
Execution Time: 26.808 ms
```

- 排序输入从 14.2 MB 降到 887 kB，`work_mem=8MB` 下**完全不落盘**。
- 耗时 84.7 ms → 26.8 ms。
- 形状要点：`WITH page AS (SELECT DISTINCT "Id","SortName" FROM "BaseItems" WHERE …)`，
  然后 `JOIN "BaseItems" b ON b."Id" = page."Id"`，最后按 `page."SortName"` 排序。
  排序键只剩 2 列，宽度从 60 列降到 2 列。

## 5. 与 issue 数据对账

`VictoriaLogs`（7 天窗口，`namespace:"database" "temporary file"`）：

| query_id | 指纹 | 文件数 | 总字节 | 单文件均值 |
|---|---|---|---|---|
| 6593132638032230513 | `WHERE "ParentId" = $1`（无分页） | 20 | 291 MB | 14.5 MB |
| 7236876314491740712 | `IsFolder/IsVirtualItem/MediaType` + LIMIT | 34 | 212 MB | 6.2 MB |
| -5443159612513213305 | `Type = ANY(...)` + MediaType IN + LIMIT | 32 | 189 MB | 5.9 MB |
| 0 | 非 jellyfin 语句（2 个文件） | 2 | 2.6 MB | 1.3 MB |

合计 88 行 / 694 MB / 7 天 ≈ **99 MB/天**，其中 jellyfin 的三条指纹占 **692 MB（99.7%）**。
这与 issue 的「283 MB/天 pss 加日志侧 350 MB/天」量级一致但**绝对值偏低**——issue 的窗口
横跨 11-30 的节点重启，本次窗口只有 3 天且 `work_mem` 一直是 8 MB。

按单文件均值 × 频率看，**贡献顺序与 issue 相反**：issue 把 `ParentId`（无分页）那条当噪声
（6 temp 块/次），实测它才是最大的单文件来源（14.2 MB/个），因为它**不经过 LIMIT**，
每次都要把该目录全部子项排序。Q2/Q3 有 `LIMIT 100`，只在外层对整页做 top-N。

## 6. 结论与建议改法

1. **索引不管用**（要写进 issue 的结论）：过滤后行数太小，落盘由 4 表 join 的宽度和次数
   决定，不由排序键是否有索引决定。`SortName` 索引只在 `ORDER BY` 覆盖过滤前全表时有效，
   而这条查询不是。
2. **`work_mem=16MB` 能归零**，代价是一次性把每个排序节点的上限抬到 16 MB；`BaseItems`
   只有 13k 行，实际最坏输入 14.2 MB，没有继续上涨的空间。这是**配置侧**能做的极限。
3. **应用侧唯一有效改法是把外层宽排序拆掉**（候选 #2）：分页取 Id → 再回查集合表。
   这条需要改 `Jellyfin.Server.Implementations/Item/BaseItemRepository.QueryBuilding.cs`
   的 `PrepareItemQuery`/`ApplyNavigations`（把 `AsSingleQuery` 换成按页 split），
   是上游 jellyfin/jellyfin 的改动，与 Pgsql fork 无关。
4. **`ParentId` 那条无分页查询**（Q1）是最大的单文件来源，它对应的是「进入一个目录时列出
   全部子项」的场景（`jav` 目录 577 项 → 14.2 MB）。任何索引都救不了它，只有 16MB
   `work_mem` 或应用侧窄排序能救。

### 验收口径修正

issue 的验收第 1 条（7 天 ≤280 MB / ≤31 行）在 `work_mem=8MB` 下**不可能达成**，因为
仅 Q1 一条就要 291 MB / 20 行。要达到验收，必须先落地 `work_mem=16MB` 或应用侧改动；
只加索引的路径不存在。
