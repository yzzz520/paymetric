"""Record the Iceberg MERGE idempotency result in the docs (run once, idempotent)."""

from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]

SECTION = """## 9. Iceberg MERGE 幂等实验（本轮新增的实测）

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

"""


def patch_realtime() -> None:
    p = ROOT / "docs" / "realtime-e2e.md"
    t = p.read_text(encoding="utf-8")

    # 4.3 three-tier table -> final version
    old_43_start = t.index("### 4.3 三档结论（不要混）")
    old_43_end = t.index("## 5. 验证三：")
    new_43 = """### 4.3 三档结论（最终版）

| 结论 | 状态 | 依据 |
|---|---|---|
| Kafka offset 随 checkpoint 提交，重启续跑不重复消费（至少一次） | ✅ **已实测** | §4.1，同 checkpoint 重放 3 次写入 0 行 |
| Parquet 追加写 sink 的写入幂等 | ❌ **已实测不成立** | §4.2，换 checkpoint 后 2,999 → 5,998 行 |
| Iceberg `MERGE ON attempt_id` 的写入幂等 | ✅ **已实测成立** | §9，换 checkpoint 后 2,999 → 2,999 行，`inserted=0` |

真正的幂等来自**可合并的 sink**。本仓两条路径都有实测：
Parquet（`stream_ingest.py`）会翻倍，Iceberg MERGE（`stream_payment_to_iceberg.py`）不会。
所以措辞是「至少一次 + offset 续跑不重复」+「Iceberg MERGE 提供写入幂等」，
**不对 Parquet 声称幂等**。

"""
    t = t[:old_43_start] + new_43 + t[old_43_end:]

    # environment limits: images are now available
    t = t.replace(
        "| `spark:3.5.3` 镜像 | **拉不到（连接超时）** | 无法用容器跑 Spark，只能用本地客户端 |\n"
        "| `iceberg-rest` 镜像 | **拉不到** | Iceberg REST catalog 不可用 |\n"
        "| `doris` 镜像 | **拉不到** | Doris 加速层无法验证 |\n"
        "| `postgres:16-alpine` / `minio/mc` | **拉不到** | 无 PG 元仓、无对象存储 |",
        "| `apache/spark:3.5.3` | **已到位（985 MB）** | 容器 Spark 3.5.3（Scala 2.12）可用，见 §9 |\n"
        "| `iceberg-spark-runtime-3.5_2.12:1.5.2` | **Maven 可达** | Iceberg 已实测（§9） |\n"
        "| `tabulario/iceberg-rest:1.6.0` / `postgres:16-alpine` / `pgvector` | **已到位** | REST 拓扑可启动，但**未跑**（Hadoop catalog 已够验证） |\n"
        "| `minio/minio` | 已到位（本地 tag 补位） | 对象存储可用 |\n"
        "| `minio/mc` | **仍拉不到（2 次 20s 超时）** | compose 的 `minio-init` 会失败，见 §8 |\n"
        "| `doris` 镜像 | **仍不可用** | Doris 加速层未验证 |",
    )
    # §6 conclusion paragraph
    t = t.replace(
        "- **Iceberg 未验证。** 按指示试过 Hadoop catalog 路线的前提（`iceberg-spark-runtime`\n"
        "  + 本地文件系统），但本机没有 Spark 容器，且 `iceberg-spark-runtime-3.5_2.12` 与\n"
        "  本地 Spark **4.3.0** 的 Scala 二进制版本不匹配（3.5 线为 `_2.12`，4.3 为 `_2.13`），\n"
        "  强行加载会 `NoClassDefFoundError`。**不做无意义的硬试，这里直接记为未验证。**",
        "- **Iceberg 已验证**（`spark:3.5.3` 镜像到位后）：Hadoop catalog + `iceberg-spark-runtime-3.5_2.12:1.5.2`，\n"
        "  详见 §9。之前「未验证」的原因是镜像与 Scala 版本对不上，现在两个阻塞都消失了。",
    )
    t = t.replace(
        "- 落湖格式是 **Parquet**，不是 Iceberg；因此**没有** Iceberg 的\n"
        "  schema 演进、隐藏分区、快照时间旅行、`MERGE INTO`。",
        "- 主链路（§3/§4）落的是 **Parquet**；Iceberg 是**另一条**路径（§9），\n"
        "  提供 `MERGE INTO` 与快照。schema 演进、隐藏分区、时间旅行未验证。",
    )

    # §8 compose difference: update status rows + minio-init note
    t = t.replace(
        "| 状态 | `config` 校验通过、代码就绪 | **端到端真跑通**（去重/水位/幂等/倾斜均实测） |",
        "| 状态 | `config` 校验通过；镜像现已齐（除 `minio/mc`），**未整栈 `up`** | **端到端真跑通**（去重/水位/幂等/倾斜均实测）；Iceberg MERGE 另行实测（§9） |",
    )
    t = t.replace(
        "| 湖格式 | Iceberg（Hadoop/REST catalog） | **Parquet**（分区目录） |",
        "| 湖格式 | Iceberg（REST catalog）+ Parquet | Parquet（主链路）+ Iceberg Hadoop catalog（§9） |",
    )

    t = t.rstrip() + "\n\n" + SECTION
    p.write_text(t, encoding="utf-8")
    print("patched docs/realtime-e2e.md")


def patch_benchmark() -> None:
    p = ROOT / "docs" / "benchmark.md"
    t = p.read_text(encoding="utf-8")
    t = t.replace(
        "| **sink 写入幂等**（同批数据重复写入不产生重复行） | ❌ **已实测不成立** | 换全新 checkpoint 重放：ROWS **2,999 → 5,998**，DISTINCT 仍 2,999 |\n"
        "| Iceberg `MERGE ON attempt_id` 级幂等 | ⚪ 未验证 | 无 Spark 镜像；`iceberg-spark-runtime-3.5` 为 `_2.12`，本地 Spark 4.3 为 `_2.13` |",
        "| **Parquet 追加写 sink 的写入幂等** | ❌ **已实测不成立** | 换全新 checkpoint 重放：ROWS **2,999 → 5,998**，DISTINCT 仍 2,999 |\n"
        "| **Iceberg `MERGE ON attempt_id` 的写入幂等** | ✅ **已实测成立** | 换全新 checkpoint 重放：ROWS **2,999 → 2,999**，`inserted=0`，`snapshots` 1→2（§10.4） |",
    )
    t = t.replace(
        "**所以本仓的措辞是「至少一次 + offset 续跑不重复」，不写「幂等写入」。**\n"
        "真正的幂等要 Iceberg MERGE / 去重表 / 事务型 sink，三者本环境都未验证。",
        "**所以本仓的措辞是「至少一次 + offset 续跑不重复；写入幂等由 Iceberg MERGE 提供（已实测）；"
        "Parquet sink 不具备该性质」。** 去重表与事务型 sink 未验证。",
    )

    # insert 10.4 before 11
    new_104 = """### 10.4 Iceberg MERGE 幂等（spark:3.5.3 镜像到位后补测）

容器 Spark 3.5.3（Scala 2.12）+ `iceberg-spark-runtime-3.5_2.12:1.5.2` + Hadoop catalog
（`warehouse=/data/warehouse`，表 `local.db.payment_event`），同一批 3,000 行：

| 运行 | checkpoint | 输入 | staged | **inserted** | table_rows | distinct | data_files | snapshots |
|---|---|---|---|---|---|---|---|---|
| A | 新建 | 3,000 | 2,999 | **2,999** | **2,999** | 2,999 | 3 | 1 |
| B | 新建（全量重放） | 3,000 | 2,999 | **0** | **2,999** | 2,999 | 3 | 2 |

对照 Parquet（§10.2）：2,999 → **5,998**。Iceberg 这条是 **2,999 → 2,999**。
`inserted=0` 且 `snapshots` +1 = 一次零新增的提交，这正是 MERGE 生效的证据。

（`skipped_no_key=1`：生成器注入的 1 行缺 `attempt_id`，脏行不参与 MERGE，故 3,000→2,999。）

途中修掉两个与集群无关的代码 bug：跨 catalog 的 MERGE 不能用临时视图（改同 catalog 暂存表
`local.db.payment_stage`）；`PAYMENT_SCHEMA` 把两个 id 声明成非空会让脏行触发
`NullPointerException`（改为 nullable + `is_dirty` 标记）。

"""
    t = t.replace("## 11. 未实测项（诚实清单）", new_104 + "## 11. 未实测项（诚实清单）", 1)
    # honest list: Iceberg is now verified
    t = t.replace(
        "| Iceberg 落湖 / 时间旅行 / MERGE | **未验证** | 无 Spark 镜像；本地 Spark 4.3 与 `iceberg-spark-runtime-3.5_2.12` 二进制不兼容（`_2.12` vs `_2.13`） |",
        "| Iceberg 落湖 + MERGE 幂等 | ✅ **已验证** | 容器 Spark 3.5.3 + iceberg 1.5.2 + Hadoop catalog（§10.4） |\n"
        "| Iceberg 时间旅行 / schema 演进 / 隐藏分区 | **未验证** | 只验证了写入与 MERGE |\n"
        "| Iceberg REST catalog + MinIO/S3A 拓扑 | **未验证** | 镜像已到位，但整栈未 `up`；`minio/mc` 仍拉不到 |",
    )
    p.write_text(t, encoding="utf-8")
    print("patched docs/benchmark.md")


def patch_readme() -> None:
    p = ROOT / "README.md"
    t = p.read_text(encoding="utf-8")
    t = t.replace(
        "；倾斜最慢 task **10.63 → 5.40 ms**（§10） |",
        "；倾斜最慢 task **10.63 → 5.40 ms** |"
        "**Iceberg MERGE 幂等实测成立**（换 checkpoint 2,999 → 2,999，`inserted=0`；Parquet 同样操作 2,999 → 5,998）（§10） |",
    )
    p.write_text(t, encoding="utf-8")
    print("patched README.md")


if __name__ == "__main__":
    patch_realtime()
    patch_benchmark()
    patch_readme()
    print("done")
