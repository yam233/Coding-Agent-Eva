# Harness 结构迁移说明

日期：2026-12-01（Asia/Shanghai）。迁移前代码基线为 `92fec02`；业务逻辑、冻结数据、模型参数、官方判分和人工标注规则保持原样。

## 新入口

所有命令从项目根目录执行。下表是模块名迁移；`python -m` 的参数保持原样。未保留旧平铺模块的兼容入口，避免两套模块长期并存。

| 旧模块 | 新模块 |
| --- | --- |
| `harness.openhands_config` | `harness.runtime.openhands_config` |
| `harness.openhands_runtime` | `harness.runtime.openhands_runtime` |
| `harness.openhands_smoke` | `harness.runtime.openhands_smoke` |
| `harness.run_swebench` | `harness.runtime.run_swebench` |
| `harness.run_gold_task` | `harness.runtime.run_gold_task` |
| `harness.prepare_smoke` | `harness.datasets.prepare_smoke` |
| `harness.prepare_layered` | `harness.datasets.prepare_layered` |
| `harness.prepare_layered_v2` | `harness.datasets.prepare_layered_v2` |
| `harness.prepare_gold` | `harness.datasets.prepare_gold` |
| `harness.layered_selection` | `harness.datasets.layered_selection` |
| `harness.gold_selection` | `harness.datasets.gold_selection` |
| `harness.grade_swebench` | `harness.grading.grade_swebench` |
| `harness.hard_grade` | `harness.grading.hard_grade` |
| `harness.score_run` | `harness.grading.score_run` |
| `harness.coding_rubric` | `harness.grading.coding_rubric` |
| `harness.judge_prompt` | `harness.grading.judge.judge_prompt` |
| `harness.judge_client` | `harness.grading.judge.judge_client` |
| `harness.judge_run` | `harness.grading.judge.judge_run` |
| `harness.judge_batch` | `harness.grading.judge.judge_batch` |
| `harness.judge_metrics` | `harness.grading.judge.judge_metrics` |
| `harness.calibrate_judge` | `harness.grading.judge.calibrate_judge` |
| `harness.gold_workflow` | `harness.gold.gold_workflow` |
| `harness.gold_adjudication` | `harness.gold.gold_adjudication` |
| `harness.annotation_agreement` | `harness.gold.annotation_agreement` |
| `harness.prepare_round_a` | `harness.gold.prepare_round_a` |
| `harness.specialty_artifacts` | `harness.specialty.specialty_artifacts` |
| `harness.specialty_long_context` | `harness.specialty.specialty_long_context` |
| `harness.specialty_scenarios` | `harness.specialty.specialty_scenarios` |
| `harness.prepare_specialty` | `harness.specialty.prepare_specialty` |
| `harness.swebench_artifacts` | `harness.common.swebench_artifacts` |
| `harness.trace_evidence` | `harness.common.trace_evidence` |
| `harness.run_gold_batch` | `harness.batch_run` |

`harness.dataset_labels` 保持原名。标注页 HTML/JS 移至 `harness/assets/`。现有三类报告渲染函数移至 `harness/reporting.py`，调用方仍负责判分与产物来源绑定；该模块不提供独立 CLI。

## 历史来源与冻结数据

data/ 和 config/ 中的已有 manifest 原样保留。它们引用的21份旧源码保存在 `harness/assets/provenance/`，以原始 SHA-256 命名为 `.txt`，不作为 Python 模块执行。索引同时记录原路径、原哈希与快照路径。

`common.provenance.resolve_source` 先验证原路径字节；原文件移动或变更时，仅允许通过受校验的索引找到同一旧路径、同一哈希的精确快照，再次验证字节。不会用新代码冒充旧实现，也不会修改原 manifest 的校验值。新 A 轮材料记录实际读到的快照路径和新工具源码。

config 中的历史 implementation 哈希仍说明当时版本，不代表当前重构后的源码；新运行/分析按当前实际路径和字节另行绑定。候选数据集没有新增版本，也没有重新抽样。

## 已有实验与标注材料

`outputs/gold30-20261130/experiment.json` 绑定旧源码路径和哈希。新 `harness.batch_run` 会明确拒绝在该目录直接续写，保留此检查。目录移动不代表同一次实验的代码基线未变。

后续恢复需要建立新的实验目录，固定当前源码/配置；再运行的任务保存新的 attempt，不覆盖历史运行。最终以单独冻结的 run-map 明确选用哪些有效尝试，并记录重试原因及全部历史尝试，不能择优挑成绩。恢复方案尚待实现，不应直接重新跑完整30条。

`outputs/` 与 `.cache/` 内早期一次性恢复脚本仍是旧版本工具，不属于当前入口，不应未经迁移直接执行。已有材料中的实现来源绑定也不会被重写；目前没有人工A轮标签，正式A轮包需在最终选定轨迹后重新生成。

## 当前操作示例

```bash
# 只读分析已有运行，不调用模型或 Docker
.venv/bin/python -m harness.grading.score_run RUN_DIR --output NEW_ANALYSIS_DIR

# 只读生成 A 轮材料；RUN_MAP 必须冻结并覆盖所选30条
.venv/bin/python -m harness.gold.prepare_round_a --run-map RUN_MAP --output NEW_ROUND_A_DIR

# 查看批量执行参数，不启动评测
.venv/bin/python -m harness.batch_run --help
```

当前操作说明已更新为新模块；旧设计计划、实验过程和冻结数据内的命令保留历史原文，以此表查找当前入口。

## 后续技术方案

见 [Harness 技术方案](harness-technical-plan.md)。本次重构不代表模型连接/重试问题已修复，不代表30条轨迹、人工黄金标注或Judge校准已完成。

## 本次验证

完整离线测试249项通过，16个CLI参数入口在对应虚拟环境验证通过。三类报告渲染函数与迁移前语法树等价；21个历史来源引用校验通过；418个数据、配置及历史产物文件哈希保持不变。使用现有真实记录的只读分析与临时A轮材料生成通过，旧实验基线变更会在执行前被拒绝。没有启动模型、Docker评测或填写人工标签。
