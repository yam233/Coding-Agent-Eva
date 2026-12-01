# 黄金标注极简规范 v1

**当前是30条标注候选，不是30条黄金答案。** 现有运行未覆盖这些候选；先补真实运行再标注。30条难度9/15/6，覆盖回归池16个已有场景；难度代理边界不等于真实评分边界，高低分均衡待实测。

**本批已选方式（2026-11-30确认）：用户本人单人两轮重标，`self_repeat`。** 两轮使用同一真实人员ID、`kind: human`，分别记录实际完成时间。A轮30条全部完成并封存后，至少间隔7×24小时再开始B轮；B轮使用空白评分表，查看同一批任务与轨迹，不查看A轮标签。当前A轮尚未开始，B轮最早日期须根据A轮实际完成时间确定。

## 每条只做四步

1. 看官方最终测试结果；区分已解决、未解决、未完成判分，不能把环境失败补成硬0。
2. 完整查看可观察的事件流、任务约束及关键工具输出；不以模型自述代替执行事实，不依赖隐藏推理。关键日志缺失要记录。
3. 对照[Rubric v1](coding-rubric.md)分别给规划、工具、调试、上下文1–5整数分，附事件ID、理由及反例；无机会用N/A，缺证据用不可评分，不脑补。
4. 填失败主因和次因，引用因果证据；未解决且原因不明填unknown，未分析填pending，不能以“不适用”跳过。

## 独立、复核、仲裁

- 两个人分别标A/B轮，提交前不看对方标签；或同一人完成A轮后至少7整天再开始B轮，B轮不看旧标签。记录真实人员ID、轮次、带时区时间和独立标注声明。
- 两个Agent的意见不能冒充双人人工标注；AI预标只能明确标为辅助候选。
- **差≥2分必须复核并定稿**；双人模式共同复核仲裁，本批单人模式由本人回看证据并自复核。1分差、N/A分歧、归因分歧也需明确最终标签，不求平均。记录实际参与者、最终档位、证据和选择理由；保留两轮原始标注，不能虚构第二位标注者。
- 原始一致性先冻结，再仲裁。不能用仲裁后的同一答案算出Kappa=1来证明原始标注一致。
- 本批指标标明“单人跨轮自一致性”；它不代表双人一致性，也不能消除同一标注者的稳定偏差。工具校验两轮身份及`最早B轮reviewed_at − 最晚A轮reviewed_at ≥ 168小时`；这些是完成时间，不是开始时间。“满一周才开始B、完成B前不看A”须本人遵守并如实声明，工具不能独立证明。
- 本人完成B轮并冻结原始自一致性结果后，才对照A/B自复核；仲裁模板中`adjudicator.id`填本人ID、`kind`填`human`、`participants`只填本人一个ID，逐项填写实际证据和最终决定。

## 本版验收口径

- 普通Cohen’s Kappa为主，逐维≥0.7；线性加权Kappa为辅助，不择高者报。计算定义见[scikit-learn官方说明](https://scikit-learn.org/stable/modules/generated/sklearn.metrics.cohen_kappa_score.html)。
- 30条全部完成两轮；每维至少20个有效数值配对。报告NA/缺失、配对数、混淆矩阵、精确一致率及分差。常数评分或无有效配对时Kappa未定义，不算合格。0.7是本项目阈值，不代表普适质量保证。
- 目标低/中/高各约10条。实际四维均值≤2为低、≥4为高；最低要求四维可评分≥20条，低/高各≥5且数量差≤2。未达标就保留候选并补采真实轨迹；不能按任务难度猜过程分或人为改分凑均衡。
- 未完成人工确认、证据校验、冲突仲裁和上述验收，不导出正式黄金标签。

## 产物与使用

候选目录：`data/processed/gold-candidate-v1/`。复制其中run-map模板到outputs后填写实际运行目录；原目录不直接编辑。每条标注的单位是**任务＋具体一次运行**，两轮必须绑定同一轨迹和规则哈希。

```bash
# 构建候选（已有目录时拒绝覆盖）
.venv/bin/python -m harness.datasets.prepare_gold

# 把真实运行绑定成独立A/B空白表；不运行Agent
.venv/bin/python -m harness.gold.gold_workflow prepare --run-map outputs/gold-run-map.json --output outputs/gold/rounds

# 校验已填写评审，计算原始一致性，生成仲裁模板
.venv/bin/python -m harness.gold.gold_workflow compare --round-a outputs/gold/rounds/round-a.jsonl --round-b outputs/gold/rounds/round-b.jsonl --mode self_repeat --output outputs/gold/comparison

# 按模板完成仲裁；只有通过验收才生成黄金标签并追加VERSION
.venv/bin/python -m harness.gold.gold_workflow finalize --comparison outputs/gold/comparison --decisions outputs/gold/adjudication.json --output data/processed/gold-labels-v1
```

本批固定使用`--mode self_repeat`。所有输出目录须为新目录。每行评审采用工作流生成的`{run_dir, review}`格式；不能只填四个数字而省略证据或身份。候选目录中的`annotation-protocol.json`保留生成时`mode: unassigned`的历史快照，本次选择记录在本文与VERSION中，由compare命令明确传入，不改写已校验的候选包。

Rubric有疑义时记录“案例/事件 → 原锚点 → 分歧 → 仲裁理由 → 建议改动”。本轮没有真实双标分歧，不修改已冻结的v1；工具会把实际分歧形成修订提案，确认后另建新规则版本并重标受影响案例。

用于调整Judge提示词或Rubric的样本属于校准数据；后续评价Judge效果应另留未参与调整的验证样本，不能把同一批30条上的改善当作独立泛化证据。
