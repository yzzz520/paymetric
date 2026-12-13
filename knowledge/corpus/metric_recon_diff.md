# 对账差异率（recon_diff_rate）口径与 T+1 流程

## 定义

`recon_diff_rate = 存在金额差异的支付笔数 / 参与对账的支付笔数`

- 分子：`SUM(has_recon_diff)`
- 分母：`COUNT(*)`
- 排除：`NOT (status = 'PENDING')`（挂起交易尚未进入结算文件）
- 粒度：channel / country / merchant_id

`has_recon_diff` 来自 `dwd_recon_diff`：只有当
`ABS(internal_amount - channel_amount) > 0.0001` 时才落行。小于 0.01 分的差是**舍入**，
不是差异，容差写在 SQL 里而不是靠人肉过滤。

## T+1 对账流程

```
T 日 23:59   渠道日终，生成结算文件（SFTP / API 拉取）
T+1 06:00    文件落地 → ods_recon（原始行，不改写）
T+1 06:30    dwd_recon_diff：与 dwd_payment_attempt 按 attempt_id 匹配、算差异
T+1 07:00    ads_recon_diff：按 (settle_date, channel) 汇总差异率与差异金额
T+1 09:00    差异率超阈值（当前 0.5%）触发工单，运营介入
```

关键：`settle_date` 与 `event_date` **不是同一天**。差异率按 `settle_date` 看才有意义；
按 `event_date` 看会把"还没结算"的交易算成 0 差异，虚低。

## 常见差异原因分类

| 类别 | 表现 | 典型占比 | 处理 |
|---|---|---|---|
| 汇率差 | 结算用渠道汇率，内部用 `dim_fx_rate` 日终价 | 40% | 差额入汇兑损益，不改交易 |
| 手续费扣减 | 渠道先扣费再结算，内部账本记全额 | 25% | 与成本率指标交叉核对 |
| 退款冲正时点 | 退款在渠道侧次日入账，内部当日冲减 | 15% | 按 settle_date 重算 |
| 拒付回退 | 拒付后渠道回退，内部未及时记账 | 10% | 走拒付流程补记 |
| 部分请款 | 多次请款合计与授权额不等 | 7% | 按 attempt 粒度拆分子单 |
| 渠道侧数据错误 | 金额明显异常（差 100 倍/符号反） | 3% | 提工单，人工调账 |

## 差异金额 vs 差异笔数

本指标是**笔数**口径（多少笔有问题）。另有一个 `diff_amount_usd`（金额口径）在
`ads_recon_diff` 里。两者不可互相替代：

- 笔数高、金额低 → 通常是手续费/汇率类系统性小差，可容忍；
- 笔数低、金额高 → 往往是单笔大额错误，必须当天处理。

## 版本历史

- v1 2026-10-02 首版，差异按 attempt 粒度去重后计数

## 常见误用

1. 用 `event_date` 而不是 `settle_date` 聚合（虚低）。
2. 把容差以内的舍入差算成差异（把 0.0001 阈值去掉，差异率会翻 3 倍）。
3. 分子用 `COUNT(*)` 而不是 `SUM(has_recon_diff)`——一笔交易可能有多条 recon 行。
