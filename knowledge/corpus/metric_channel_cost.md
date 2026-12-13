# 渠道成本率（channel_cost_rate）口径说明

## 定义

`channel_cost_rate = 渠道手续费合计 / 结算金额合计`

- 分子：`SUM(cost_usd)`
- 分母：`SUM(amount_usd)`
- 取数对象：`v_sem_payment`
- 粒度：channel / channel_type / country / merchant_id

`cost_usd` 在语义视图里已经算好：`amount_usd × dim_channel.cost_rate`（as-of 取当日生效费率）。
`amount_usd` 是 `amount / fx_rate`。

## 排除项

```
NOT (status = 'PENDING')   -- 未出结果不产生手续费
NOT (amount_usd <= 0)      -- 脏数据/退款冲正
```

PENDING 交易尚未清算，渠道不会计费；把它算进分母会**系统性压低**成本率
（每 1% 的 PENDING 让成本率偏低约 0.02 个百分点）。

## 费率构成

`dim_channel.cost_rate` 是**综合费率**，包含三部分：

| 组成 | 典型值（卡渠道） | 说明 |
|---|---|---|
| 交换费（interchange） | 1.5% – 2.0% | 发卡行收取，卡组织定价 |
| 卡组织费（scheme fee） | 0.1% – 0.2% | Visa/MC 网络费 |
| 收单行加点（markup） | 0.5% – 1.0% | 我们的毛利来源 |

本仓取值：`card` 2.9%、`local_wallet` 1.9%、`bank_transfer` 1.1%。
实际业务中费率按商户、卡种、交易额分层，本仓简化为渠道级单值 + SCD2 历史版本。

## 汇率换算

渠道手续费按**本地币种**结算，但成本率口径统一到 USD：

```
cost_usd = amount / fx_rate × cost_rate
```

如果直接用 `amount × cost_rate` 求和再除以 `SUM(amount)`，得到的是**本地币种加权**成本率——
在单币种切片里结果相同，跨币种汇总时就会错（日元金额会把权重彻底带偏）。
所以任何跨币种口径都必须走 `amount_usd`。

## 结算周期

`dim_channel.settlement_lag_days`：卡渠道 T+2、本地钱包 T+1、银行转账 T+3。
成本率的分子分母必须落在**同一结算周期**，否则分子（已计费）与分母（未结算）
会错配。看板按 `event_date` 聚合时，最近两天的成本率天然偏低，属于已知偏差。

## SCD2 与费率变更

`dim_channel` 是拉链表：`local_wallet` 在 2026-12-09 把费率从 1.9% 降到 1.75%，
维表里是两条版本（version 1 / version 2）。语义视图用 **as-of join**：

```sql
LEFT JOIN dim_channel ch
  ON ch.channel = d.channel
 AND d.event_date >= ch.valid_from
 AND d.event_date <  ch.valid_to
```

因此 12-08 及以前的历史成本率**不会**被新费率改写。若用 `is_current = 1` 直接 join，
全部历史都会被改成 1.75%，历史月报会自己变——这是最典型的静默错误。

## 版本历史

- v1 2026-09-22 首版按当前 dim_channel 费率计算
- v2 2026-11-30 改为 SCD2 as-of 取费率，历史月份不再被新签费率改写

## 常见误用

1. 用 `SUM(amount)` 做分母（跨币种错）。
2. 不排除 PENDING（成本率偏低）。
3. 用 `is_current` 取费率（历史被重写）。
4. 拿成本率与"通道毛利"混谈：毛利 = 商户费率 − 渠道成本率，是两个指标相减。
