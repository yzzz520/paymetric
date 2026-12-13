# 支付术语表

本表用于统一跨境收单语境下的用词。取数时如果问句里的词与这里的定义不一致，以本表为准。

## 授权（Authorization）

持卡人下单后，收单方向发卡行发起的**冻结额度**请求。授权成功只代表这笔金额被临时冻结，
资金尚未划转。授权结果会带一个授权码，是后续请款的凭据。

对应本仓数据：`dwd_payment_attempt.status = 'SUCCESS'` 表示**授权及后续步骤都成功**；
仅授权成功但未请款的交易不单独落表。

## 请款（Capture）

商户发货后，收单方用授权码向发卡行发起**实际扣款**。授权与请款可以同时（auto-capture），
也可以分离（先授权、发货后请款）。跨境场景下请款失败会表现为「授权成功但资金未到账」，
对账时需要与渠道结算文件比对。

## 清算（Clearing / Settlement）

卡组织在收单行与发卡行之间完成资金划拨，并按周期生成结算文件。清算是**资金侧**动作，
与授权（**额度侧**）是两条链路。对账差异绝大多数产生在这一步：金额、币种、汇率、手续费
四项中任一项与内部账本不一致，都会进 `dwd_recon_diff`。

## 拒付（Chargeback）

持卡人向发卡行提出争议，发卡行强制把资金从商户划回。拒付与退款的区别是：
退款是商户主动发起，拒付是持卡人发起且通常伴随罚金。拒付只发生在卡组织渠道
（`channel = 'card'`），这是 `chargeback_rate` 指标分母只算卡渠道的原因。

## 退款（Refund）

商户主动发起的原路退回。退款可以全额或部分，可以多次。退款率的分母是**成功支付笔数**
而不是全部尝试——未成功的交易不可能产生退款。

## 3DS（3-D Secure）

卡组织提供的持卡人身份验证协议（Visa Secure / Mastercard ID Check 等）。
3DS 挑战（challenge）会把交易跳转到发卡行页面做验证，因此：

- 耗时显著高于非 3DS 交易（P95 会被拉开）；
- 挑战未完成会表现为 `fail_reason = '3DS_FAILED'`；
- 挑战未完成**不属于授权拒绝**，所以 `auth_pass_rate` 把 `3DS_FAILED` 计入"通过"，
  而 `pay_success_rate` 把它计入失败。两个指标分母相同、口径不同，看板上必须分开看。

## 收单行（Acquirer）

为商户提供卡受理能力的银行/机构，本仓语境下就是我们自己。收单行承担商户准入、风险监控、
资金清算与对账责任。

## 卡组织（Card Scheme）

Visa / Mastercard / Amex / UnionPay 等清算网络。本仓 `card_scheme` 取值：
`VISA`、`MASTERCARD`、`AMEX`、`UNIONPAY`，本地钱包固定 `WALLET`，银行转账固定 `BANK`。
不同卡组织的授权通过率基线不同（AMEX 略低，UNIONPAY 在部分市场明显偏低）。

## 本地钱包（Local Wallet）

各国本地的电子钱包（如巴西 Pix、印度 UPI、东南亚各类钱包）。特点是：
不走卡组织、成本率更低（本仓 `dim_channel.cost_rate` 中 `local_wallet` 约 1.9%，
`card` 约 2.9%）、结算更快，但**成功率对本地监管与通道稳定性更敏感**。

## FX 汇率（fx_rate）

本仓所有金额字段都保留两个：`amount`（本地币种）与 `amount_usd`（美元）。
`fx_rate` 定义为 **1 USD 兑多少本地币种**，因此 `amount_usd = amount / fx_rate`。
汇率按日随机游走，日粒度快照落在 `dim_fx_rate`。任何跨币种汇总必须走 `amount_usd`，
直接加总 `amount` 是把日元和美元相加。

## 金额段（amount_bucket）

按 `amount_usd` 分五段：`<10`、`10-50`、`50-200`、`200-1000`、`>=1000`。
分段在 DWD 层用 `CASE WHEN` 生成，指标里直接按 `amount_bucket` 分组即可。
金额段是发现"小额高频失败"的关键维度——渠道对小额交易的限流往往与风控策略相关。

## 迟到事件（late event）

`ingest_time - event_time > 120 分钟` 的支付事件。本仓**不丢弃**迟到事件，
而是在 DWD 打 `is_late = 1` 标记。原因：迟到数据是真实发生的业务，丢掉会让历史看板
自己改数；打标则可以在需要时排除或单独分析。

## 国家与币种对照

本仓覆盖八个收单市场。维度 `country` 存两位代码，展示名与币种如下（`dim_country` 同源）：

| 代码 | 国家/地区 | 币种 | 区域 | 风险等级 | 基准成功率 |
|---|---|---|---|---|---|
| US | 美国（United States） | USD | NA | low | 92% |
| DE | 德国（Germany） | EUR | EU | low | 90% |
| JP | 日本（Japan） | JPY | APAC | low | 93% |
| SG | 新加坡（Singapore） | SGD | APAC | low | 91% |
| BR | 巴西（Brazil） | BRL | LATAM | medium | 78% |
| IN | 印度（India） | INR | APAC | high | 74% |
| ID | 印尼（Indonesia） | IDR | APAC | medium | 76% |
| MX | 墨西哥（Mexico） | MXN | LATAM | medium | 80% |

问句里出现国家中文名、英文名或代码时，都应映射到 `country` 列上的两位代码。
`risk_level` 是风控给出的市场风险分档，与成功率负相关但不是因果。
