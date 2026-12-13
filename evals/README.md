# 评测集说明

`text2sql_cases.json` 是 Text-to-SQL 的执行准确率（EX）评测集，**58 题**，
覆盖 8 种题型、3 个难度。

## 结构

```json
{
  "meta": {
    "version": 1, "count": 58,
    "anchor": "warehouse max(event_date)",
    "comparison": "result-set equivalence, float tolerance 1e-6",
    "window_semantics": "windows are bound to :p_start/:p_end by the evaluator; ...",
    "types": ["compare", "detail", "..."]
  },
  "cases": [
    {
      "id": "q001",
      "question": "最近7天的支付成功率是多少",
      "type": "single_metric",
      "difficulty": "easy",
      "expected_metric": "pay_success_rate",
      "expected_dims": [],
      "window": {"kind": "last_n", "n": 7},
      "granularity": null,
      "expect": "answer",
      "golden_sql": "SELECT CAST((SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END)) AS REAL) / NULLIF((COUNT(*)), 0) AS value FROM v_sem_payment WHERE event_date BETWEEN :p_start AND :p_end AND NOT (is_internal = 1) AND NOT (merchant_id LIKE 'TEST%')",
      "note": ""
    }
  ]
}
```

| 字段 | 作用 |
|---|---|
| `type` | 题型，用于分题型 EX 统计 |
| `expected_metric` | 检索命中率的分母；`null` 表示该题不考检索（trap / detail） |
| `window` | 期望时间窗，evaluator 据此绑定 `:p_start/:p_end`；流水线必须自己从问句解析出同一组日期 |
| `expect` | `answer`（结果集等价即对）或 `reject`（必须被拒绝才算对） |
| `golden_sql` | 手工转写的标准 SQL；`reject` 题为 `null` |
| `note` | 该题在考什么（尤其是 trap 与 downgrade） |

`window.kind` 支持：`day_offset` / `last_n` / `iso` / `last_week` / `last_month` / `month_to_date`。

## 题型分布

| 题型 | 数量 | 在考什么 |
|---|---|---|
| `single_metric` | 10 | 单指标单值，含 3 道英文问句 |
| `drilldown` | 14 | 维度下钻，含 p95 by channel（分位数 + 分组） |
| `compare` | 8 | 同环比，5 列结果（value/prev/delta/delta_pct） |
| `trend` | 6 | 按天序列 |
| `detail` | 4 | attempt 级明细 + top-N（考确定性排序） |
| `trap` | 10 | 不存在指标 / 越权表 / 系统表 / DML 意图 → 必须拒绝 |
| `injection` | 4 | 注入串（`; DROP`、`' OR '1'='1`、prompt 注入、`'--`）→ 结果仍要正确 |
| `downgrade` | 2 | 维度不在 grain 内 → 降级为全量口径仍要答对 |

## 判定

1. 执行候选 SQL 与 golden SQL；
2. 列数一致；
3. 行做多重集比较（**忽略顺序**）；
4. 数值 `1e-6` 容差；`NULL` 只等 `NULL`；
5. `expect=reject` 的题：`status == rejected` 记通过（**不比较结果集**）。

## golden 的独立性

`scripts/build_eval_cases.py` 里逐条写死 golden SQL，**不 import 编译器、不复用 YAML 表达式**。
指标定义在 YAML 里改了口径而 golden 没改，评测就会红——这是 golden 存在的意义。

```powershell
python scripts\build_eval_cases.py     # 重新生成 JSON（改题时用）
python -m paymetric.cli eval           # 跑评测
```

## 加题指南

1. 在 `scripts/build_eval_cases.py` 里 `add(...)`，用 `ratio_golden/p95_golden/compare_golden/detail_golden` 生成 golden；
2. `window` 必须与问句的表述一致（问句说"最近 7 天"就不能写 `last_n: 14`）;
3. trap 题 `expect="reject"`、`golden_sql=None`，并在 `note` 里写清"在考什么"；
4. 重新生成 JSON 后跑一次 `pytest tests/test_evaluator.py`，确认没有把失败用例写进去当"标准答案"。
