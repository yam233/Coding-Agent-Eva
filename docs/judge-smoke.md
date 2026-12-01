# Judge v1联调记录

> 本文保留历史实验与旧模块名称。当前入口见 [结构迁移说明](harness-layout-migration.md)；旧实验基线不可用新布局直接续写。

日期：2026-11-30（Asia/Shanghai）。用途：检查真实HTTP接口、输入投影、响应验证与评分产物；不是黄金校准或模型能力基线评测。本轮未重新执行Agent或官方测试，硬结果来自既有可追溯的官方报告。

## 来源与真实调用

- 历史实例：`sympy__sympy-20590`；run：`20261129T004338-ae6853d2`；原始目录：`outputs/swebench/20261129T004338-ae6853d2`，共94条事件。该实例不属于本批30条黄金候选。
- 请求/实际返回模型均为`deepseek-v4-pro`；OpenCode Go，温度0，输出预算8192 tokens。仅真实请求1次，没有自动重试。
- 服务端记录用量：prompt_tokens=64858、completion_tokens=6939、total_tokens=71797；不是费用金额或可跨模型比较的成本。
- 初次接口产物：`outputs/judge/live-v1-20261130-ae6853d2`。模型返回标准JSON；早期保守完整性校验将输出保存目录误判为缺失，结果保留为needs_review，没有发布软分。该目录是开发期间的历史尝试，源码后来修正，不把它作为最终基线产物。

## 校验修正与离线复验

查阅固定OpenHands SDK 1.64.1的`openhands/tools/terminal/definition.py`确认：原生`TerminalObservation.content`保留正文，`to_llm_content`属性才执行展示截断，`full_output_save_dir`仅是目录配置。已按该事实修正投影检查，并补齐“无保存目录但缺正文”仍须复核的回归。

真实回答使用了事件UUID的8位前缀。新解析器仅对唯一匹配的8位十六进制前缀展开，保留原回答，并记录13个唯一映射；没有调整任何理由或分数。歧义、未知、过短引用仍拒绝。

最终验证产物：`outputs/judge/validated-replay-v1-20261130-ae6853d2`。它明确是**replay、机器候选、calibrated=false**；复用了第一次真实调用的原始回答，没有再次调用模型，不能冒称最终实现又进行了一次live调用。

| 项目 | 离线复验结果 |
| --- | --- |
| 官方硬结果 | resolved=true，复用原官方报告 |
| 规划 / 工具 / 调试 / 上下文 | 4 / 4 / 4 / 5，未经黄金校准的机器候选 |
| 辅助综合分 | 92.5；不替代官方resolved结论 |
| 失败归因 | not_applicable（官方已解决） |
| 身份与状态 | reviewer.kind=agent；scored_candidate；mode=replay |

原始回答保存在response.json，证据展开映射在review.json，完整原生轨迹在events.jsonl。最终产物13项文件和23项来源哈希已由独立审查核验；源码/输入变化后须新建结果，不能把旧哈希结果静默迁移。

## 黄金批次就绪与验证

对实际30条候选run-map执行批量就绪检查，产物在`outputs/judge/gold30-readiness-20261130`：requested=30、attempted=0、pending=30，其余为0；没有请求模型、没有新Agent轨迹。未标注候选被校准器拒绝，未产生实际一致率或Alpha。

全项目198项测试通过；独立审查另运行16项针对性检查。已修复配置读取期间的来源绑定、明确中断任务不能跳过归因、伪改needs_review状态不能进入校准、缺终端正文、判分超时后保留此前批量成果等边界。原始母库、历史衍生集和冻结Rubric配置/实现/说明的哈希保持一致。

所有outputs目录为本地产物，不纳入Git；本记录只记录事实，不将临时合成测试夹具当作真实人工标签。下一步仍须补齐30条真实运行，并按已选单人两轮流程产出正式gold。
