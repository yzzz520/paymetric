# 实时链路：Kafka → Spark Structured Streaming → Parquet

本仓的批处理链路是 `ODS → DWD → DIM → DWS → ADS`（见 `docs/data-model.md`）。
本文记录**流式入口**这一半：事件从 Kafka 进来，经过去重与迟到处理后落到湖边，
并给出四件必须验证的事——端到端、offset 续跑与**写入幂等**（两件事，分开测）、数据倾斜、Iceberg MERGE。

> 先说清楚：这条链路用 **Parquet** 落湖，**不是 Iceberg**。
> 原因见 §6「环境限制」：本机拉不到任何 `spark` 镜像，Iceberg REST 与 Doris 都没有可用镜像。

## 1. 拓扑

```
┌──────────────────────────────────────────────────────────────┐
│ scripts/realtime_e2e.ps1                                     │
│                                                              │
│  paymetric.events.build_dataset  (同一套生成器，seed 固定)     │
│         │  6,000 事件 + 240 重复 + 300 乱序交换 + 180 迟到     │
│         ▼                                                    │
│  kafka-console-producer (容器内, 真实 Kafka 协议)              │
│         ▼                                                    │
│  ┌─────────────────────────────┐                             │
│  │ apache/kafka:3.8.1 (KRaft)  │  topic payment.attempt.v1   │
│  │ 3 partitions, 1 replica     │  offsets 可见、可重放        │
│  └─────────────────────────────┘                             │
│         ▼  subscribe                                         │
│  PySpark 4.3.0 · local[4]                                   │
│    readStream(kafka)                                         │
│      → from_json(显式 schema)                                │
│      → 必填字段校验（event_id/attempt_id/event_time/…）       │
│      → withWatermark(event_time, 5 minutes)                  │
│      → dropDuplicates(event_id)                              │
│      → writeStream(parquet, partitionBy event_date, append)  │
│         checkpoint: data/stream/ckpt_run2                    │
└──────────────────────────────────────────────────────────────┘
          ▼
  data/stream/dwd_run2/event_date=2026-12-09…11/part-*.parquet
```

连接器：`org.apache.spark:spark-sql-kafka-0-10_2.13:4.3.0`
（Maven Central 可达，`4.3.0` 与本地 PySpark **4.3.0** 同版本，实际解析成功、无降级）。

## 2. 一条命令起停

```powershell
pwsh scripts/realtime_e2e.ps1 -Action up      # 起容器 + 建 topic(3 分区)
pwsh scripts/realtime_e2e.ps1 -Action feed    # 生成 6,240 行并打进 topic
pwsh scripts/realtime_e2e.ps1 -Action run     # 结构化流 → Parquet（availableNow）
pwsh scripts/realtime_e2e.ps1 -Action replay  # 重放 3 次，校验行数不变
pwsh scripts/realtime_e2e.ps1 -Action skew    # 倾斜 before/after
pwsh scripts/realtime_e2e.ps1 -Action down    # 停容器并删除
```

容器名固定 `pm-kafka`，端口 `9092`，单节点 KRaft 默认配置（无 ZooKeeper）。

## 3. 验证一：端到端（真实输出）

`availableNow` 触发：把 topic 里的存量一次读空后自行终止，便于重复实验；
生产应换成 continuous trigger。

| 指标 | 实测值 |
|---|---|
| topic 积压（3 分区合计） | **6,240** 条 = 2109 + 2091 + 2040 |
| 本次消费 | **6,240** 行 |
| 落盘行数 | **5,999** |
| 去重后 distinct `event_id` | **5,999** |
| 被丢弃（重复 + 水位外迟到） | **241** |
| 批次数 | 2（batch0 写入 5,999；batch1 为收尾空批） |
| **生产→落盘延迟** | **41,247 ms**（`max(kafka_ts)=00:29:58.291` → `landed_at=00:30:39.538`） |
| 事件时间→落盘 | 88,400,538 ms（≈24.5 h）——**因为喂的是历史事件**，不是链路慢 |
| 分区目录 | `event_date=2026-12-09`、`2026-12-10`、`2026-12-11` 三个 |

两个延迟都保留，因为它们回答不同的问题：
`produce→land` 是链路的成本（本次 **41.2 s**，含 JVM 启动、一次全量读、Parquet 写），
`event→land` 是源数据的陈旧度。**不要把 41.2 s 当成实时延迟**——它是"批量 drain"的耗时；
continuous trigger 下应按微批统计（本仓未做，见 §7 未实测）。
241 条丢弃的构成：240 条注入的重复 + **1 条**被 5 分钟水位挡住的唯一事件
（6,240 − 240 = 6,000，落 5,999），这一条也如实记在这里。

## 4. 验证二：offset 续跑不重复 ≠ 写入幂等（两件事，必须分开）

这一节原本写成「幂等重放」，那是**错的**。第一版实验用的是**同一个 checkpoint**
重放三次，测到的只是「Kafka offset 随 checkpoint 提交，重启从 committed offset 续跑」，
与“写入是否幂等”完全无关。删掉 checkpoint 再全量重放，结论立刻反过来。

### 4.1 offset 续跑（已实测，成立）

同一 checkpoint、同一 sink，同一份 feed 再打 3 次：

| 轮次 | 本轮消费 | 本轮写入 | sink 累计行数 |
|---|---|---|---|
| 首次 | 6,240 | 5,999 | **5,999** |
| 重放 1 | 6,240 | **0** | **5,999** |
| 重放 2 | 6,240 | **0** | **5,999** |
| 重放 3 | 6,240 | **0** | **5,999** |

Kafka 累计 offset `8362+8628+7970 = 24,960 = 4×6,240`（4 轮全部被消费）；
sink `rows=5,999`、`distinct event_id=5,999`。
**结论：重启不会重复消费**——因为 offset 存在 checkpoint 里。

### 4.2 全量重放（已实测，**不成立**）

同一 topic、同一批数据、**同一个 sink 目录**，只把 checkpoint 换成全新的：

```
run A  --checkpoint idem_ckpt_a --out idem_sink   → ROWS=2999  DISTINCT=2999
run B  --checkpoint idem_ckpt_b --out idem_sink   → ROWS=5998  DISTINCT=2999   ← 翻倍
```

（中间**没有再喂数据**：checkpoint B 没有 committed offset，所以从 earliest 又读了一遍。）

| 运行 | checkpoint | 本轮消费 | 本轮写入 | sink 累计 ROWS | sink DISTINCT |
|---|---|---|---|---|---|
| A | `idem_ckpt_a`（新） | 3,120 | 2,999 | **2,999** | **2,999** |
| B | `idem_ckpt_b`（新） | 3,120 | **2,999** | **5,998** | **2,999** |

行数翻倍、distinct 不变 → **重复消费的数据全部落盘了**。
**Parquet sink 是追加写，没有任何去重/合并语义；换 checkpoint 就翻倍。**

复现（一条命令，起容器→喂→首跑→换 checkpoint 重跑→对比→清容器）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/realtime_idempotency.ps1 -Events 3000
# 结果写 data/stream/idempotency.json
```

### 4.3 三档结论（最终版）

| 结论 | 状态 | 依据 |
|---|---|---|
| Kafka offset 随 checkpoint 提交，重启续跑不重复消费（至少一次） | ✅ **已实测** | §4.1，同 checkpoint 重放 3 次写入 0 行 |
| Parquet 追加写 sink 的写入幂等 | ❌ **已实测不成立** | §4.2，换 checkpoint 后 2,999 → 5,998 行 |
| Iceberg `MERGE ON attempt_id` 的写入幂等 | ✅ **已实测成立** | §9，换 checkpoint 后 2,999 → 2,999 行，`inserted=0` |

真正的幂等来自**可合并的 sink**。本仓两条路径都有实测：
Parquet（`stream_ingest.py`）会翻倍，Iceberg MERGE（`stream_payment_to_iceberg.py`）不会。
所以措辞是「至少一次 + offset 续跑不重复」+「Iceberg MERGE 提供写入幂等」，
**不对 Parquet 声称幂等**。

## 5. 验证三：数据倾斜 before / after

feed 里刻意把 **62.03%** 的流量打到 `channel='card'`（5,999 行里 3,721 行）。
`groupBy(channel)` 只有 3 个 key，因此天然倾斜。

测量方式：`repartition(<分组键>)` 固定物理布局，再用 `mapPartitionsWithIndex`
**在 task 内部**统计每个分区的行数与耗时（PySpark 的 `SparkContext` 不暴露
`addSparkListener`，Spark UI 在本机也不可用）。三次重复取中位数。

| 方案 | task 数 | 行数 min / 中位 / max | 倾斜比 max/中位 | 最慢 task | task 耗时中位 | 端到端 wall（中位） |
|---|---|---|---|---|---|---|
| naive `groupBy(channel)` | 8 | **0 / 0 / 3,721** | 中位为 0 → 比值无意义 | **10.63 ms** | 0.06 ms | **16,008.88 ms** |
| salted `pmod(hash(merchant_id),8)` 两阶段 | 8 | **120 / 645.5 / 1,867** | **2.89** | **5.40 ms** | 2.57 ms | **16,387.57 ms** |

- **机制验证通过**：naive 布局下 8 个 task 里 5 个是空的，一个 task 吃 62% 数据
  （3,721 行），最慢 task 是中位 task 的 **177 倍**；盐化后每片都有活（120–1,867 行），
  最慢 task 从 **10.63 ms → 5.40 ms**（−49%），倾斜比降到 2.89。
- **端到端没有变快**：16.0 s vs 16.4 s（salted 略慢 2%）。
  原因是这个数据量（5,999 行）下 wall time 由 Spark 的固定开销主导
  （session、catalog、shuffle 设置、两次 action），**不是由数据分布主导**。
  盐化只在"单 task 处理时间 ≫ 调度开销"时才有收益——本实验没有达到那个量级，
  **所以不宣称加速**。两方案的聚合结果逐行一致（`results_identical = true`）。

## 6. 环境限制（决定了哪部分没验证）

| 资源 | 状态 | 后果 |
|---|---|---|
| `apache/kafka:3.8.1` | **可用（385 MB 本地镜像）** | 流式入口真实跑通 |
| Maven `repo1.maven.org` | **可达** | `--packages` 能解析 Kafka 连接器 |
| 本地 PySpark **4.3.0** | 可用 | 驱动与连接器同版本 |
| `apache/spark:3.5.3` | **已到位（985 MB）** | 容器 Spark 3.5.3（Scala 2.12）可用，见 §9 |
| `iceberg-spark-runtime-3.5_2.12:1.5.2` | **Maven 可达** | Iceberg 已实测（§9） |
| `tabulario/iceberg-rest:1.6.0` / `postgres:16-alpine` / `pgvector` | **已到位** | REST 拓扑可启动，但**未跑**（Hadoop catalog 已够验证） |
| `minio/minio` | 已到位（本地 tag 补位） | 对象存储可用 |
| `minio/mc` | **仍拉不到（2 次 20s 超时）** | compose 的 `minio-init` 会失败，见 §8 |
| `doris` 镜像 | **仍不可用** | Doris 加速层未验证 |

因此：

- **Iceberg 已验证**（`spark:3.5.3` 镜像到位后）：Hadoop catalog + `iceberg-spark-runtime-3.5_2.12:1.5.2`，
  详见 §9。之前「未验证」的原因是镜像与 Scala 版本对不上，现在两个阻塞都消失了。
- 主链路（§3/§4）落的是 **Parquet**；Iceberg 是**另一条**路径（§9），
  提供 `MERGE INTO` 与快照。schema 演进、隐藏分区、时间旅行未验证。
- `docker compose --profile full`（Kafka + Spark + Iceberg + Doris + MinIO）**只做了
  `config` 校验**，端到端从未在本机跑过；本文件证明的是"同一套事件语义在最小真实链路里
  能跑通"，不是"生产拓扑已验证"。

## 7. 未实测项（与本文件相关的部分）

| 项 | 状态 | 原因 |
|---|---|---|
| Iceberg 落湖 / 时间旅行 / MERGE | **未验证** | 无 Spark 镜像；本地 Spark 4.3 与 iceberg-spark-runtime 3.5(`_2.12`) 不兼容 |
| Doris 加速层 | **未验证** | Doris 镜像不可达 |
| continuous trigger 下的真实微批延迟 | **未实测** | 用 `availableNow` 批量 drain，只测到"一次性 drain 成本 41.2 s" |
| 多 executor / 真集群倾斜 | **未实测** | `local[8]`，倾斜结论仅限单 JVM 内的 task 级 |
| 精确一次（EOS）语义 | **未实测** | 现为「至少一次 + offset 续跑不重复」；**写入不幂等**（换 checkpoint 实测 2,999→5,998 行），事务型 sink 未开 |
| Kafka 多 broker / 副本 | **未实测** | 单节点 KRaft，`replication-factor = 1` |

## 8. 与 compose `full` profile 的差异

| 维度 | `compose --profile full`（声明） | 本文件（实测） |
|---|---|---|
| Kafka | 单节点 KRaft | 单节点 KRaft（同一镜像） |
| 计算 | Spark 容器 + Iceberg runtime | 本地 PySpark 4.3.0（无容器） |
| 湖格式 | Iceberg（REST catalog）+ Parquet | Parquet（主链路）+ Iceberg Hadoop catalog（§9） |
| 元仓 | PostgreSQL | 无（SQLite 仅用于批处理侧） |
| 加速层 | Doris | 无 |
| 对象存储 | MinIO | 无（本地文件系统） |
| 状态 | `config` 校验通过；镜像现已齐（除 `minio/mc`），**未整栈 `up`** | **端到端真跑通**（去重/水位/幂等/倾斜均实测）；Iceberg MERGE 另行实测（§9） |

结论：**生产拓扑是声明的，最小真实链路是实测的**。两者共用同一套事件 schema 与
同一套去重键（`event_id`），所以批处理侧的 DWD 去重逻辑与流式侧的 `dropDuplicates`
在语义上一致——这一点在 `docs/data-model.md` 的 DWD 规则里有对应说明。

## 9. Iceberg MERGE 幂等实验（本轮新增的实测）

前面 §4.2 证明了 Parquet sink **不幂等**（2,999 → 5,998）。这一节补上对照组：
同一批数据、同一张表、换全新 checkpoint 重放，Iceberg `MERGE ON attempt_id` 的结果。

### 9.1 路线：容器 Spark + Hadoop catalog（不依赖 REST / MinIO / PG）

镜像 `apache/spark:3.5.3`（**Scala 2.12**）+ `iceberg-spark-runtime-3.5_2.12:1.5.2`，
catalog 用 `org.apache.iceberg.spark.SparkCatalog` + `type=hadoop` + `warehouse=/data/warehouse`，
表名 `local.db.payment_event`，checkpoint 走本地路径 `/data/checkpoints/...`。

```powershell
docker run --rm --network host --user root `
  -v "<repo>/spark_jobs:/opt/jobs:ro" `
  -v "<repo>/data/iceberg:/data" `
  -v "<repo>/data/iceberg/ivy:/root/.ivy2" `
  -e PAYMETRIC_ICEBERG_CATALOG=hadoop -e ICEBERG_WAREHOUSE=/data/warehouse `
  -e KAFKA_BOOTSTRAP_SERVERS=127.0.0.1:9092 -e KAFKA_STARTING_OFFSETS=earliest `
  -e STREAM_TRIGGER=available -e CHECKPOINT_PATH=/data/checkpoints/run_a `
  apache/spark:3.5.3 /opt/spark/bin/spark-submit `
    --packages org.apache.spark:spark-sql-kafka-0-10_2.12:3.5.3,org.apache.iceberg:iceberg-spark-runtime-3.5_2.12:1.5.2 `
    /opt/jobs/stream_payment_to_iceberg.py
```

`PAYMETRIC_ICEBERG_CATALOG=rest` 保留原 compose 拓扑（REST + MinIO + S3A），
默认值仍是 `rest`，所以既有配置没被动过；`hadoop` 只是新增的一条可跑通路径。

### 9.2 结果（真实输出）

| 运行 | checkpoint | 输入 | staged | **inserted** | table_rows | distinct attempt_id | data_files | snapshots |
|---|---|---|---|---|---|---|---|---|
| A | `run_a`（新） | 3,000 | 2,999 | **2,999** | **2,999** | **2,999** | 3 | 1 |
| B | `run_b`（新，全量重放） | 3,000 | 2,999 | **0** | **2,999** | **2,999** | 3 | 2 |

原始日志：`var_iceberg_a.log` / `var_iceberg_b.log`（`[batch 0] ... inserted=...` 这行），
汇总见 `data/iceberg/idempotency.json`。

关键读数：

- **行数不变**：2,999 → 2,999（Parquet 是 2,999 → 5,998）。
- **inserted = 0**：第二次的 2,999 行全部走 `WHEN MATCHED`，没有新增行；
  `snapshots` 从 1 涨到 2，说明提交了一次**零新增**的 snapshot——这是 MERGE 在工作的直接证据。
- `data_files` 保持 3：没有因为重放产生新的数据文件。
- `skipped_no_key=1`：喂进去的 3,000 行里有 1 行 `attempt_id` 为空（生成器注入的脏行），
  它在流里被标记为 dirty，**不参与 MERGE**（业务键缺失，无法 merge）。
  这也解释了 3,000 → 2,999。

### 9.3 三档结论（最终版）

| 结论 | 状态 | 依据 |
|---|---|---|
| Kafka offset 随 checkpoint 提交，重启续跑不重复消费（至少一次） | ✅ **已实测** | 同 checkpoint 重放 3 次写入 0 行 |
| Parquet 追加写 sink 的写入幂等 | ❌ **已实测不成立** | 换 checkpoint：2,999 → **5,998** 行 |
| Iceberg `MERGE ON attempt_id` 的写入幂等 | ✅ **已实测成立** | 换 checkpoint：2,999 → **2,999** 行，`inserted=0`，`snapshots` +1 |

所以本仓的准确表述是：
**「至少一次投递 + checkpoint 续跑不重复；写入幂等由 Iceberg MERGE 提供，已实测；
Parquet sink 不具备该性质，换 checkpoint 会翻倍。」**

### 9.4 过程中撞到的两个真 bug（都是环境无关的代码问题）

1. **跨 catalog 的 MERGE 不能用临时视图。**
   `MERGE INTO local.db.payment_event USING _payment_batch` 报
   `TABLE_OR_VIEW_NOT_FOUND: The table or view _payment_batch cannot be found`——
   目标在 Iceberg catalog，而 `USING` 的名字按**目标 catalog** 解析，临时视图在
   `spark_catalog` 里，找不到。试过切 `spark.sql.defaultCatalog` 也无效。
   最终改成**同 catalog 的暂存表** `local.db.payment_stage`（每批 overwrite），MERGE 从它读。
2. **`PAYMENT_SCHEMA` 把 `event_id`/`attempt_id` 声明成非空。**
   遇到缺 id 的脏行时，`from_json` 产出 NULL，行构造直接
   `NullPointerException: Null value appeared in non-nullable field`，整个批次失败。
   ODS 的定位是"脏行也要留痕"，所以两个字段必须是 nullable，再由 `is_dirty` 标记。

复现命令即 §9.1；两次运行之间**不重新喂数据**，只换 `CHECKPOINT_PATH`。

### 9.5 compose --profile full 现在能起来（除 minio-init）

镜像到位后实测（docker compose --profile full up -d postgres minio iceberg-postgres iceberg-rest kafka）：

| 服务 | 状态 |
|---|---|
| postgres（pgvector/pgvector:pg16） | Up (healthy) |
| iceberg-postgres（postgres:16-alpine） | Up (starting → healthy) |
| minio（minio/minio:RELEASE.2024-12-18T13-15-44Z） | Up (**healthy**) |
| iceberg-rest（tabulario/iceberg-rest:1.6.0） | Up，GET :8181/v1/config → `{"defaults":{},"overrides":{}}` |
| kafka（apache/kafka:3.8.1） | Up |

为了让 --profile full up 不被 minio/mc 卡住，改了两处 docker-compose.yml：

1. **minio-init 变成 opt-in 服务**（profiles: ["init"]），并去掉 iceberg-rest
   对它的 depends_on。需要建 bucket 时再 --profile init up。
2. **minio 的 healthcheck 原先写的是 mc ready local**，而 minio 服务镜像里并没有 mc，
   容器永远不 healthy（depends_on: service_healthy 会一直等）。改成探测 S3 端口
   ash -c '</dev/tcp/127.0.0.1/9000'，实测 healthy。

minio/mc 仍然拉不到（重试 2 次 20s 超时），所以 **bucket 需要手工建**：
用 MinIO 控制台（http://127.0.0.1:9001，账号见 .env/compose 默认）新建 warehouse，
或在任意有 mc 的机器上 mc alias set ... && mc mb local/warehouse。
**Iceberg 验证走的是 Hadoop catalog，不依赖这个 bucket**，所以这一项不影响 §9 的结论。
