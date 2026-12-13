# 巴西市场（BR）收单特征

## 市场概况

巴西是拉美最大收单市场，卡文化成熟但**分期（parcelamento）**盛行：
约 60% 的信用卡交易是 3–12 期分期，单笔授权金额是订单全额，但持卡人按月还款。
这导致两个后果：

1. 客单价看起来比实际支付意愿高（分期摊薄了心理成本）；
2. 拒付（chargeback）发生率高于全球均值，因为持卡人常以"未授权分期"为由发起争议。

## 卡组织构成

| 卡组织 | 份额 | 备注 |
|---|---|---|
| VISA | 45% | 受理最广 |
| MASTERCARD | 40% | 与 Visa 接近 |
| ELO | 10% | 本地卡组织，不在本仓 `card_scheme` 枚举内（归入 `UNIONPAY` 之外的本地网络） |
| AMEX | 5% | 高端客群，通过率略低 |

本仓 `card_scheme` 只保留 VISA / MASTERCARD / AMEX / UNIONPAY 四种，
ELO 等本地网络在数据集里不单独建模，建模时按 `channel = 'card'` 处理。

## 本地钱包：Pix

Pix 是巴西央行主导的即时支付系统，2020 年上线后迅速普及。特征：

- 结算接近实时（`settlement_lag_days` 本仓记 1 天）；
- 成本率显著低于卡（本仓 `local_wallet` 1.9% vs `card` 2.9%）；
- 无拒付概念（不可撤销），因此 `chargeback_rate` 的分母只算卡渠道是对的；
- 失败原因集中在**账户余额不足**与**密钥（chave）无效**，而不是风控拒绝。

## 常见失败码

| fail_reason | 巴西占比 | 含义 |
|---|---|---|
| `INSUFFICIENT_FUNDS` | 高 | 分期首期扣款失败最常见 |
| `DO_NOT_HONOR` | 中 | 发卡行策略拒绝，常与分期期数过多有关 |
| `AUTH_DECLINED` | 中 | 通用拒绝，需联系发卡行 |
| `RISK_REJECT` | 中高 | 本地风控对跨境商户默认偏严 |
| `3DS_FAILED` | 低 | 巴西 3DS 覆盖率低于欧洲 |

## 成功率基线

本仓数据里巴西的基准成功率约 **78%**（`COUNTRIES` 中 `base_success = 0.780`），
显著低于美国（92%）、日本（93%）。因此看板上"巴西低于大盘"是**结构性**的，
不能直接当成异常；要判断异常必须看**同一国家的历史基线**（环比）。

## 典型故障模式

1. **卡渠道成功率单日跌 15–20 点**：多为收单行侧 BIN 段被风控拦，
   表现是 `AUTH_DECLINED` 与 `DO_NOT_HONOR` 同时上涨，`3DS_FAILED` 不变。
2. **本地钱包成功率跌**：多为 Pix 通道维护窗口，通常 2 小时内恢复。
3. **金额段 `<10` 成功率明显低于其他段**：小额交易更容易触发反欺诈规则，
   属于已知特征，不是故障。

## 定位建议

遇到"巴西成功率跌了"：

```sql
SELECT country, channel, card_scheme, COUNT(*) AS n,
       AVG(CASE WHEN status = 'SUCCESS' THEN 1.0 ELSE 0 END) AS rate
FROM v_sem_payment
WHERE country = 'BR' AND event_date = '<当天>'
GROUP BY country, channel, card_scheme;
```

先按 `channel` 拆（区分卡 vs Pix），再按 `card_scheme` 拆（是否单一卡组织），
最后按 `amount_bucket` 拆（是否小额集中）。三步能覆盖 80% 的定位场景。
