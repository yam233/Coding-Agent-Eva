# Harness 结构重构实施计划

> 执行方式：在当前 checkout 完成可逆的结构重构，独立审查后交付；用户已给定骨架并授权调整。

**目标：** 保留 docker / data / harness 三个业务模块；按职责组织 Harness，交付后续运行可靠性与评测闭环技术方案。

**架构：** runtime 管 Agent 与容器；grading 管官方硬判分、Rubric 和 judge 子包；batch_run 编排，reporting 只渲染已有结果。数据准备、黄金工作流、专项和共享组件分别置于 Harness 子包。dataset_labels 保持根入口。

**约束：** 本次不运行付费评测、不改变模型/预算/评分算法、不修改 data、config 的冻结基线及 outputs 历史证据。新模块名统一更新文档和测试；历史实验不静默迁移。

## 任务

- [x] 基线：完整 unittest；记录冻结数据、配置、已有 outputs 字节哈希。
- [x] 保存 manifest 引用的旧源码精确字节为非执行快照；建立严格路径和哈希解析，拒绝未知/篡改快照。
- [x] 移动源码，调整 import、CLI、ROOT、资源路径和新产物的源码绑定；reporting 提取现有渲染函数，不新增计分规则。
- [x] 回归：完整 unittest、CLI --help、真实历史结果只读解析、候选集来源验证；确认旧实验基线拒绝续写且历史证据不变。
- [x] 更新 README、当前操作文档、迁移清单、VERSION 代码结构记录和技术方案；保留历史实验/旧计划中的历史命令。
- [x] 独立审查；修复实质问题，验证后交付。

## 重点审查

1. 移动后 ROOT 和静态资源定位正确，三个 Python 环境只加载所需依赖。
2. frozen manifest 的旧源码哈希通过精确快照验证，不能用新源码代替旧哈希。
3. 报告抽取后的结果文本相同，reporting 源码纳入新产物来源绑定。
4. 旧 experiment baseline 继续拒绝不同实现直接续写，评测失败不被重写为未解决。
5. 官方 SWE-bench 命令与参数、原始任务四字段、Rubric 与标注门槛不变。

## 当前验证记录

- 重构前：`.venv/bin/python -m unittest discover -s tests -q`，238 项通过。
- 重构后：同一完整命令，249 项通过（含 11 项历史来源校验测试）。首次发现校准测试遗漏一个多模块 import，改为新包路径后全量重跑通过。
- 16 个 argparse 命令在三套对应 Python 环境执行 `--help` 全通过；不调用 Docker 或模型。`prepare_smoke` 旧入口无 argparse，因此未用 `--help` 执行数据生成。
- 三个报告渲染函数的 AST 与迁移前相同（仅规范化两个函数名）。
- 21 个冻结源码引用通过原哈希验证；418 个 data/config/outputs 文件集合及字节哈希均未改变。
- 现有成功任务只读分析仍为 resolved；临时 A 轮检查包读取30条，1条有效官方判分、26条 pending、2条需复核，无人工分数或 Judge 预标。临时包已删除，不作为正式材料交付。
- 在禁止外部命令的校验中，新 batch 对旧 experiment 明确报基线变化，未启动 Agent 或官方 grader。
- 独立审查未发现阻塞问题；README 的运行状态已统一为暂停待修复。
- 实际文件名映射与兼容边界见 `docs/harness-layout-migration.md`；本次没有新评测调用；提交与推送状态以 Git 记录为准。
