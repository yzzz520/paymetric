# 回溯重跑（Backfill）流程

## 什么时候需要回溯

1. 上游事件丢失或重复（Kafka 重放、网关补发）；
2. 维度数据修正（商户费率录错、渠道成本率调整）；
3. 口径变更（指标定义升版本，需要重算历史）；
4. 代码缺陷导致某天分区错误。

## 分区覆盖规则

本仓分层是**全量重建式**（每次 `build` 从 ODS 重算），生产上按 `event_date` 分区覆盖：

| 层 | 分区键 | 覆盖方式 |
|---|---|---|
| ODS | 无（append-only） | 只插入，不删除；重放由 `event_id` 幂等 |
| DWD | `event_date` | `INSERT OVERWRITE` 当天分区 |
| DIM | 无 | 全量重建（数据量小） |
| DWS | `event_date` | `INSERT OVERWRITE` 当天分区 |
| ADS | `settle_date` / `event_date` | `INSERT OVERWRITE` 对应分区 |

**不允许**按 `attempt_id` 做行级更新——DWD 的主键幂等已经保证重算收敛，
行级 UPDATE 会破坏"重跑结果可复现"这一性质。

## 幂等注意事项

1. **DWD 去重键是 `attempt_id`**，按 `ingest_time DESC` 取最新。重放旧事件时，
   如果新写入的 `ingest_time` 更早，**不会**覆盖已有行——这是期望行为（新数据优先）。
2. **DWS/ADS 用 `INSERT OR REPLACE`**：同一粒度重复计算是幂等的。
3. **DIM 的 SCD2 merge 是两步**（插新版本 → 关旧版本），两步都幂等；但如果只跑第一步
   就中断，会留下两条 `is_current = 1` 的记录。**重跑整个文件**即可修复。
4. 迟到事件（`is_late = 1`）在重算时必须一起重算，否则"补数据"会漏掉它们。

## 标准回溯步骤

```bash
# 1. 冻结写入（避免重算过程中新数据混入）
# 2. 备份当天分区（生产）
# 3. 从 ODS 重放
python -m paymetric.cli build --events 20000 --days 14
# 4. 校验：DWD 行数 = ODS 行数 - 重复 - 脏数据
# 5. 校验：DWS 计数与 DWD 对账（SUM(total_cnt) == COUNT(dwd)）
# 6. 校验：关键指标与重算前差异 < 预期（口径变更时例外）
# 7. 解除冻结
```

离线版本的对账 SQL：

```sql
-- 分层行数守恒
SELECT (SELECT COUNT(*) FROM dwd_payment_attempt)            AS dwd,
       (SELECT SUM(total_cnt) FROM dws_pay_succ_1h)          AS dws;
-- 两者必须相等
```

## 回溯后必须做的事

1. 记录 `etl_run_log`（本仓每次 build 自动写）；
2. 如果口径变了，同步升 `metrics/*.yaml` 的 `version` 与 `changelog`——
   否则下次有人问"为什么上周的报表和现在不一样"没法回答；
3. 通知下游：看板数字会变，变化原因与幅度。

## 常见坑

| 坑 | 后果 | 规避 |
|---|---|---|
| 只重算 DWS 没重算 DWD | 上层与明细不一致 | 自底向上重算 |
| 重算期间不冻结写入 | 数据交错，无法解释 | 先冻结 |
| DIM 只跑一半 | 两条 is_current | 重跑整个 SCD2 文件 |
| 用 event_date 覆盖 ADS 而 ADS 按 settle_date 分区 | 覆盖错分区 | 看清分区键 |
