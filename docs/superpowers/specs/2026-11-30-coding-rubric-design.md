# Coding 过程与结果评分设计

用户要求硬判分60%、过程40%，四项1–5分Rubric及失败归因。沿用此前自主实施授权，在现有工作区新增分析层，不改官方判分器、执行器或已有数据版本。

## 评分口径

官方resolved是主要结果，只从固定SWE-bench官方报告读取。报告缺失、未完成或证据矛盾分别标not_evaluated/invalid，不把基础设施失败当作已判未解决。原始官方字段保留，主观软分不改写resolved。完整测试名单与数据中的FAIL_TO_PASS、PASS_TO_PASS核对，测试通过语义继续由固定官方实现决定。

四个软维度默认各10%：planning、tool_use、debugging、context_management。补齐1–5全部锚点；只评可观察行为，不读取/导出模型私有推理字段。评分=60×resolved+Σ10×(分数−1)/4，满分100。1分映射0、5分映射10。只有有效硬结果、四维均有证据评分、reviewed审核及轨迹完整性确认时生成综合分；任何缺失/N/A不补零、不重分权重，综合分为null并报覆盖率。

无显式计划不自动低分、非零退出码不自动工具错误、无调试机会不默认满分、重复命令不自动等于死循环。规则评价有效探索、错误恢复和约束遵守，而非仅按命令次数奖励短轨迹。

## 归因与证据

保留用户六种归因，扩展上下文遗漏、预算耗尽、基础设施异常和未知，采用一个主因与多个次因。六类原因与四项能力不是一一对应；依赖/基础设施可为外部原因。每条结论要求事件ID或run/官方报告JSON指针、证据说明及因果理由。自动分析只输出事实与待核信号，不自动贴因果标签。

review文件包含运行/事件/官方结果/规则哈希身份、reviewer类型与ID、审核时间、轨迹完整性结论、逐维评分及证据、归因。人类或agent审核必须如实标明；示例保持draft/pending，不能伪造人工复核。

## 实现与交付

- config/coding-rubric-v1.json与docs/coding-rubric.md：版本化规则及流程。
- harness/trace_evidence.py：真实事件结构关联、完整性、最新累计用量、非零退出/重复动作等事实；不导出thought/reasoning字段。
- harness/hard_grade.py：验证官方报告关联及测试清单、预测补丁与固定版本，区分未评测/无效。
- harness/coding_rubric.py：严格审核输入、证据引用与60/40计算。
- harness/score_run.py：读取已有run，输出新的evidence.json、review-template.json、score.json、report.md、manifest.json；不修改run或数据。可用--review读取审核文件，重新核验身份后计算。

综合分仅适用于官方SWE-bench流程；原创专项保持独立判分。沿用历史单条联调作解析与待审核样例，不将其作为正式模型基准或自动主观评分。VERSION记录Rubric版本、公式、配置与实现哈希和局限。
