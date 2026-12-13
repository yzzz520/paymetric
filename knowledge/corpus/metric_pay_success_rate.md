# 支付成功率（pay_success_rate）口径说明

## 定义

`pay_success_rate = 成功支付尝试数 / 支付尝试总数`

- 分子：`SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END)`
- 分母：`COUNT(*)`（**包含** `FAILED` 与 `PENDING`）
- 取数对象：语义视图 `v_sem_payment`
- 粒度（grain）：country / region / risk_level / channel / channel_type / card_scheme /
  amount_bucket / merchant_id / industry

## 排除项

```
NOT (is_internal = 1)          -- 内部测试商户
NOT (merchant_id LIKE 'TEST%') -- 历史遗留的测试商户号段
```

排除原因：内部压测与联调流量成功率接近 100%，混进来会把大盘抬高 1-3 个百分点，
且这部分流量不对应任何真实收入。财务口径同样排除，因此这里是**双方对齐过**的口径。

## 为什么 PENDING 计入分母

`PENDING` 是"结果未定"，不是"成功"。它的最终归宿要么成功要么失败，把它从分母里剔掉
等于**在分子分母里同时删掉一批未来的失败**，会让成功率虚高。因此对客口径（本指标）
把 PENDING 计入分母。

如果要做"已出结果交易的成功率"（运营口径），应使用：

```
denominator: SUM(CASE WHEN status <> 'PENDING' THEN 1 ELSE 0 END)
```

这是一个**独立指标**，不能与本指标混用，见 `faq_metric_conflict.md`。

## 为什么不排除 3DS 挑战未完成

`3DS_FAILED` 的交易虽然"不是授权拒绝"，但对商户而言就是**收不到钱**。支付成功率是
转化率口径（对客承诺），不是授权质量口径。排除 3DS 会让成功率虚高约 1 个百分点，
且掩盖真实的转化损失。

想看"授权环节质量"应该用 `auth_pass_rate`，它的分子把 `3DS_FAILED` 与发卡行拒绝
（`AUTH_DECLINED`、`DO_NOT_HONOR`）都排除在外。

## 与财务口径的差异

| 项 | 本指标（对客/大盘） | 财务口径 |
|---|---|---|
| 分母 | 全部尝试（含 PENDING） | 已清算交易 |
| 排除 | 内部商户、TEST 商户 | 内部商户、退款、拒付 |
| 时间归属 | `event_date`（授权日） | 结算日（T+1/T+2） |

两边数字**不应该相等**。差异来源是"授权日 vs 结算日"与"是否含未清算交易"。
出现差异时不要直接改口径，先确认对方用的是哪一套，见 `faq_metric_conflict.md`。

## 版本历史（与 metrics/pay_success_rate.yaml 同步）

- v1 2026-09-15 首版，分子含 PENDING
- v2 2026-10-20 排除内部测试商户，与财务口径对齐
- v3 2026-11-28 明确 PENDING 计入分母（对客口径），分母不变但补文档

## 常见误用

1. **用 `ads_pay_success_rate` 当支付成功率**：ADS 是看板缓存，**没有**内部商户排除，
   数字会系统性偏高。取数请走 `v_sem_payment` + 本指标定义。
2. **按 `amount` 而不是 `amount_usd` 分组**：跨币种不可比。
3. **把 `PENDING` 当失败**：会同时压低分子并保留分母，成功率偏低约 1.5 个百分点。
