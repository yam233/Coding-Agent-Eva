# Coding Rubric Implementation Plan

> 按独立文件边界并行实现，使用测试先行及最终独立审查；用户已授权自主实施。

**Goal:** 实现60/40辅助综合评分、四维完整Rubric、证据化多标签失败归因。
**Architecture:** 规则配置、事件事实索引、官方硬结果校验、审核验证和命令行独立分层；全部只读已有运行。
**Tech Stack:** Python标准库、JSON、unittest。
**Spec:** docs/superpowers/specs/2026-11-30-coding-rubric-design.md

## Global Constraints

不改raw/衍生数据/运行记录/官方判分；不自动以启发式打软分；缺证据与不适用不补零；官方resolved独立；只导出可观察动作，排除私有推理字段；无付费模型运行。

## Review Focus

错配运行/旧审核哈希；测试未跑却给硬0；事件丢失/工具配对错误却给满分；累计用量重复相加；环境错误误判Agent能力；任意主因和“超时=死循环”；输出覆盖历史数据。

## Tasks

- [x] 配置/文档：四维五档、权重公式、N/A、归因与审核协议。
- [x] 事件解析测试先行：真实字段关联、缺失重复检测、观测信号、累计统计。
- [x] 硬结果校验测试先行：官方来源、补丁身份、测试列表、未知/无效区别。
- [x] 审核与算分测试先行：引用、身份、状态、边界分值、缺失/N/A、归因。
- [x] CLI与真实历史run演示：新目录、来源哈希、无主观分造假、无历史修改。
- [x] 独立审查、全套测试、VERSION与README、完整性校验。

## Progress

2026-11-30（Asia/Shanghai）完成。默认四项等权10%，1–5线性映射0–10；这是实现选择，用户尚未指定其他软维度权重。已有未提交v2和专项工作全部保留。

- 全套验证：`HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 .venv/bin/python -m unittest discover -s tests`，102项通过；`git diff --check`通过。
- 独立审查发现并经RED/GREEN修复两项：未解决任务不能用not_applicable跳过归因；判分命令必须绑定当前run/实例/预测补丁/数据集/split，拒绝同实例不同运行混用。
- 生成两份outputs/rubric/待审示例：成功运行保留官方resolved=true、硬分60，28组动作配对；预算耗尽运行未判分、硬分null，42组配对。两者所有软分待审、综合分null，没有自动生成主观结论。
- 实际产物8项文件、14项源文件、8项实现哈希匹配；Rubric配置、说明与VERSION一致。无私有推理字段导出。
- 历史11份清单、82项产物、37项源码哈希通过；raw7文件未变，40个历史跟踪文件与HEAD一致。
- 尚未运行真实Agent、给历史轨迹人工打分或开展多评审者校准。评分规则与工具已完成，业务评审结论仍需证据化复核。
