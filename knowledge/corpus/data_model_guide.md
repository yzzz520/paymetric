# 数据模型指南与选表原则

## 分层职责

| 层 | 表/视图 | 一行代表 | 什么时候用 |
|---|---|---|---|
| ODS | `ods_payment_event` 等 | 一条**原始消息**（含重复、含脏数据） | 只在排查"我们到底收到了什么"、重放、审计时用 |
| DWD | `dwd_payment_attempt` | 一次**支付尝试**（已去重、已校验） | 需要明细、需要任意维度组合、需要精确口径时用 |
| DWD | `dwd_refund` / `dwd_chargeback` / `dwd_recon_diff` | 一次退款/拒付/差异 | 售后、风险、资金类问题 |
| DIM | `dim_merchant` / `dim_channel` / `dim_country` / `dim_fx_rate` / `dim_date` | 一个维度成员的一个版本 | join 取属性；SCD2 表必须 as-of join |
| DWS | `dws_pay_succ_1h` / `dws_merchant_day` | 一个聚合格 | 大盘趋势、固定粒度看板，要快 |
| ADS | `ads_pay_success_rate` / `ads_channel_cost` / `ads_recon_diff` | 一个看板格 | 只给看板用，**不要**拿来做根因分析 |
| 语义视图 | `v_sem_payment` | 一次支付尝试 + 全部维度属性 + 辅助标记 | **指标取数的唯一入口** |

## 选表决策树

```
需要明细行（看到 attempt_id）？
├─ 是 → dwd_payment_attempt（或 v_sem_payment，若还需要维度属性）
└─ 否 → 需要按任意维度组合聚合？
        ├─ 是 → v_sem_payment（语义视图，口径唯一）
        └─ 否 → 粒度是否恰好等于 (日,小时,国家,渠道,卡种,金额段)？
                ├─ 是 → dws_pay_succ_1h（最快）
                └─ 否 → v_sem_payment
```

**默认答案永远是 `v_sem_payment`**。只有在明确追求性能且粒度完全匹配时才降到 DWS。

## 为什么不要用 ADS 做分析

`ads_pay_success_rate` 是为看板预聚合的，它：

1. **没有** `is_internal` 排除 → 内部测试流量会抬高成功率；
2. 只有 `(event_date, country, channel)` 三个维度 → 想按卡种拆就得回 DWD；
3. 没有分母信息以外的细节 → 无法算分位数、无法看 fail_reason 分布。

`ads_pay_success_rate` 与 `pay_success_rate` 指标**刻意不相等**，差异就是内部商户那部分流量。
这个差异是特性不是 bug：看板服务运营大盘（含测试），指标服务对外口径（排除测试）。

## SCD2 维表的正确 join 方式

```sql
-- 正确：as-of join
LEFT JOIN dim_channel ch
  ON ch.channel = d.event_date
 AND d.event_date >= ch.valid_from
 AND d.event_date <  ch.valid_to

-- 错误：拿当前版本 join 全部历史
LEFT JOIN dim_channel ch ON ch.channel = d.channel AND ch.is_current = 1
```

后者会让 2026-12-09 之前的成本率也被改成新费率，历史报表自己变。

## 金额字段怎么选

| 字段 | 含义 | 用途 |
|---|---|---|
| `amount` | 本地币种金额 | 单币种切片、与渠道结算文件核对 |
| `amount_usd` | `amount / fx_rate` | **所有跨币种汇总** |
| `cost_usd` | `amount_usd × 渠道费率` | 成本类指标 |
| `net_revenue_usd` | `amount_usd × 商户费率` | 收入类指标（ARPU） |

直接对 `amount` 求和 = 把日元和美元相加，是这类系统里最经典的错误。

## 时间字段怎么选

| 字段 | 含义 | 用途 |
|---|---|---|
| `event_time` | 业务发生时间（秒级） | 明细排序、耗时分析 |
| `event_date` | 业务日期 | 几乎所有指标的时间过滤 |
| `event_hour` | 业务小时（0-23） | 潮汐分析、1h 粒度聚合 |
| `ingest_time` | 入湖时间 | 迟到判断（`is_late`）、去重决胜 |
| `settle_date` | 结算日（仅对账表） | 对账类指标的时间过滤 |

指标一律用 `event_date`；对账一律用 `settle_date`；两者不要混。

## 索引与性能

本仓在 `dwd_payment_attempt` 上建了 `(event_date)` 与 `(country, channel, card_scheme)` 索引。
生成 SQL 时把**区分度高的过滤条件**写在前面（`event_date` 放最前）能让索引生效。

`v_sem_payment` 是视图，每次查询都现算 join。2 万行规模下毫秒级；
放到生产（亿级）应改为 Doris 物化视图或 Iceberg 宽表，而不是每次现算。
