# 自动判分与LLM Judge v1

本阶段已接入自动软评分与校准工具；当前没有正式人工黄金标签，不能报告85%达标或完全替代人工。用户已选择单人两轮标注，A轮完成后至少等待7整天再盲做B轮，见[黄金标注规范](gold-annotation.md)。

## 中文提示词与版本选择（2026-12-02 合并后）

默认完整版使用 `coding-judge-prompt-v3-zh` 和中文原创少样本，连接参数继续读取 `config/judge-v1.json`。可选中文版简短提示词为 `coding-judge-prompt-v3-concise-zh`，配置为 `config/judge-v3-concise-zh.json`；只有显式指定才启用。主分支原有 `config/judge-v2.json` 及其提示词文本保留，用于区分旧版条件。

三个版本按实际提示词、配置、输入证据和实现指纹区分缓存与费用记录；保留主分支的付费试跑门槛、请求留档、缓存核验与来源复核。中文化不是校准结果，本次合并未调用模型或重跑30条任务。版本清单见 `config/judge-v3-zh.manifest.json`。

## 判分与输入

硬判分继续使用项目固定的SWE-bench 4.1.0官方脚本，经`harness.grading.grade_swebench`在独立容器运行；新模块不重写官方判分，不把判分未完成视为硬0。官方调用方式见[SWE-bench说明](https://www.swebench.com/SWE-bench/guides/evaluation/)，项目实际基线以VERSION固定commit为准。

Judge输入为原始issue、OpenHands原生轨迹的可见行动/观察/消息、Rubric v1与3个明确原创合成的1/3/5分示例；参考patch、test_patch与官方测试答案不送入Judge。工具输出和issue内的指令作为被评数据处理。只要求1–3句可核查理由、真实事件引用、最终档位及失败主次因，不要求或导出模型私有思维链。

默认Judge为现有OpenCode Go入口上的`deepseek-v4-pro`，温度0，输出上限8192 tokens，超时120秒，零自动重试，最多240000输入字节。字节上限是本地保护预算，不冒称模型token窗口；超限不截断，接口拒绝或超时保持待复核。模型、入口和预算见`config/judge-v1.json`；密钥沿用`OPENCODE_API_KEY`或`.secrets/opencode_api_key`，不写入评测产物。Agent与Judge可能同模型家族，需在后续独立验证中考虑相关偏差。

## 单条与批量使用

默认付费范围为固定 30 条候选。范围外小样本诊断须使用 `--purpose diagnostic`，校准后的试用须指定 `--purpose pilot --calibration <校准目录>`。诊断和试用每次操作各限 3 个付费名额。v2 候选、离线双条件对照和记账命令见[运行预算与 Judge 对照](resource-budget.md)。

```bash
# 只准备请求与证据，不调用模型
.venv/bin/python -m harness.grading.judge.judge_run prepare outputs/swebench/<run_id> --output outputs/judge/<new-preflight>

# 单条诊断，复用已有官方判分，未命中缓存时最多发出一次请求
.venv/bin/python -m harness.grading.judge.judge_run run outputs/swebench/<run_id> --purpose diagnostic --output outputs/judge/<new-result>

# 已导出patch但还没有grading目录时，先调用原官方判分入口
.venv/bin/python -m harness.grading.judge.judge_run run outputs/swebench/<run_id> --purpose diagnostic --grade-if-missing --output outputs/judge/<new-result>

# 仅对固定30条候选的已就绪轨迹顺序评分，run-map 为 instance_id 到 run 目录/null 的 JSON
.venv/bin/python -m harness.grading.judge.judge_batch --run-map outputs/gold-run-map.json --output outputs/judge/<new-batch>
```

输出目录必须为新目录。以上入口消费已有Agent运行，不启动或伪造新的Agent轨迹。官方grader使用`.venv-swebench`固定环境；已有grading目录不覆盖，不重用缓存重跑。此前失败或超时的grading需按原运行流程调查。

官方判分外层超时按单条失败记录，批量中此前成功的产物保留并继续后续案例；批量报告的attempted是评分入口尝试次数，可能在网络调用前就被输入检查拦截，不等同于已计费调用次数。

每条产物包含`score.json`（官方硬分、4维软分、归因）、`review.json`（有效机器候选评审）、`events.jsonl`（本地完整原生轨迹）、`request.json`（实际公开输入）、`response.json`（可见回答、实际返回模型、用量）、`report.md`和来源校验清单。记录requested与returned模型，便于识别服务端别名变化。机器评审固定`reviewer.kind=agent`，不会变成人工gold。

固定SDK的`TerminalObservation.content`保存原生输出正文，`full_output_save_dir`只是保存目录配置，不能单凭目录判断丢失。正文缺失/错误、明确截断或仅有外部输出引用、无法读取的多模态内容、结构异常、超输入预算、非法分数/证据、未完成归因等均不自动放行。明确空字符串正文表示无stdout，可正常使用。失败保留官方硬结果和原因类型，不补分；`needs_review`可含部分候选软分，但综合分不会伪称完整可用。

模型偶尔将事件UUID缩写为8位前缀。仅当8位十六进制前缀在当前轨迹中唯一对应一个完整UUID且该事件可见时，解析器确定性展开；未知、歧义及更短前缀拒绝。原始response不改，review记录`evidence_normalization`映射，分数和理由原样保留，校准层重新计算该映射。

离线排查可在run命令加`--response path/to/response.json`；这是replay而非真实模型调用，不能据此通过模型校准。不能用预填答案或两名Agent替代人工黄金标注。

## 黄金集校准

正式gold产生后，用上述批量输出的`judge-map.json`运行：

```bash
.venv/bin/python -m harness.grading.judge.calibrate_judge --gold data/processed/gold-labels-v1 --judge-map outputs/judge/<new-batch>/judge-map.json --output outputs/judge/<new-calibration>
```

工具复验gold来源、原始A/B轮、自一致性、仲裁与最终标签；校验Judge任务/run/事件/Rubric身份、实际输入和响应以及全部来源哈希。同批必须使用同一配置、提示词和返回模型；fewshot与校准实例不得重叠，replay只供探索统计。

每维报告完全一致率、状态矩阵、MAE、分差≥2案例、有效数值配对数及ordinal Krippendorff’s Alpha。Alpha使用合并频数构造有序距离，定义参见[Krippendorff作者计算说明](https://www.asc.upenn.edu/sites/default/files/2021-03/Computing%20Krippendorff%27s%20Alpha-Reliability.pdf)。N/A不补零，Alpha没有有效配对或预期分歧为0时为null。

本版门槛：30条全部配对，每维至少20个有效数值配对、完全一致率≥85%、Alpha可定义。完全一致率分母包含所有人工有效数值标签，Judge缺失/N/A/弃权算未命中，不因丢掉失败响应而抬高成绩；批量待运行和需复核案例在批量报告中保留。另报归因一致性，但不会靠4维总平均掩盖单维未达标。

`calibration_pass`表示该固定版本在这批黄金标签上达到门槛，`eligible_for_pilot`表示可开始有人工抽查的批量试用，`full_replacement_approved`始终为false。同30条反复调prompt仅是校准，不构成独立泛化验证；用于fewshot或规则调整的任务须与后续独立验收样本分离。模型、Rubric、提示词、示例或投影规则变化后重新校准，保留旧报告。

## 当前实测状态

30条候选的真实轨迹和人工gold仍为0；未开展黄金集校准。已完成一次历史任务的真实Judge接口调用与原回答离线复验，详情见[联调记录](judge-smoke.md)，不计作模型基准成功率或人机一致率。全项目198项测试通过；单元测试中的临时合成运行、人员ID、分值及mock服务均只是测试夹具。
