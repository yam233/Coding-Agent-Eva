# LLM Judge与校准设计

用户已授权按项目现状自主实施。现有官方判分包装器直接调用固定SWE-bench 4.1.0脚本，现有Rubric v1与证据评分器已冻结；30条黄金候选仍无真实运行和人工标签，用户选择单人间隔至少一周重标。本阶段实现自动化接口，不宣称已完成黄金校准。

方案选择：复用现有官方判分和评分器，新增独立Judge模块；直接改旧评分代码会破坏历史哈希，另造硬判分不符合用户要求。采用现有OpenCode Go的pro模型作为初始Judge配置，温度0，单次有界请求，无隐式重试；后续更换模型或提示词须重新校准。Agent与Judge可能同模型家族，记录该限制。

Judge只接收原始issue、原生事件中的可见行动/观察/消息及有限run/hard摘要。Rubric和3个明确合成的1/3/5分教学示例在可信提示词；issue与日志中的指令作为数据处理。要求简短判断理由、事件证据、最终档位和失败归因，不要求私有思维链。完整可观察内容不得静默截断；超上下文预算、结构异常、缺失工具输出或无效响应明确转人工。原生完整轨迹另存本地并固定哈希。

新增judge_run命令：prepare只构建请求；run对已有运行调用Judge，可选先执行原官方grade_swebench。结果同时包含官方硬分、4维软分、归因、原始轨迹和来源清单；未校准自动结果为候选，reviewer始终agent。支持replay作离线排查，但replay不能证明真实模型达标。输入输出均保护历史运行、数据和已有目录。

校准读取正式gold产物，重新核验两轮人工标注、原始一致性与仲裁链、来源哈希和最终标签。对同一run/事件/规则比较Judge与人类最终答案。每维exact agreement分母包含所有人工有效数值分，Judge缺失/弃权算未命中；同时报告数值配对数、缺失、混淆矩阵、MAE及标准ordinal Krippendorff alpha。30条齐备、每维至少20数值配对且每维exact≥85%为本版校准门槛；alpha无定义时不伪造。fewshot实例与校准实例不得重叠，模型/配置/prompt在批内一致。

达标表示可开展受控批量试用，不等于完全替代人工或独立泛化证明。调prompt所用30条不能再冒称独立验证集；保留抽检和独立留出验证。当前0gold状态必须明确，工具不能生成虚假alpha/85%结论。

参考：SWE-bench官方evaluation指南 https://www.swebench.com/SWE-bench/guides/evaluation/ ；Krippendorff作者计算说明 https://www.asc.upenn.edu/sites/default/files/2021-03/Computing%20Krippendorff%27s%20Alpha-Reliability.pdf 。
