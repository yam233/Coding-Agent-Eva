# Layered Candidates Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** 输出可追溯、可复现的300条初标及15/75条候选子集。
**Architecture:** 纯函数负责指标、规则标签和确定性覆盖抽样；构建脚本验证母库并输出数据、报告和版本记录。
**Tech Stack:** 现有 Python / datasets，标准库 unittest，无新增依赖。
**Spec:** docs/superpowers/specs/2026-11-29-layered-candidates-design.md

## Global Constraints

data/raw 只读；保留原始字段、旧 smoke-v1 和现有 VERSION 内容；只做候选，不运行评测。
母库 princeton-nlp/SWE-bench_Lite / test / 6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2。
使用当前工作目录（项目现有文件均未提交，不迁移或替用户提交整个仓库）。

## Review Focus

- diff 内容以 ++ / -- 开头时仍正确计数。
- 无依赖证据不能变成仅标准库；缺少任务线索不能默认 bug。
- 抽样不受输入顺序影响；不足数量与重复ID必须报错。
- 原始字段及Agent四字段隔离；生成失败不发布半套产物。
- 父版本、来源哈希、文件哈希和 VERSION 条数一致，已有版本不可覆盖。

### Task 1: 标签和抽样
**Files:** harness/dataset_labels.py, tests/test_dataset_labels.py
**Interfaces:** annotate(row) -> dict; select_candidates(rows, count, seed, required_ids=()) -> list[dict]
- [x] 添加原始字段保真、diff计数、未知依赖、任务冲突、重复ID、覆盖抽样与排序稳定测试。
- [x] 执行 unittest，确认新功能缺失导致失败。
- [x] 实现指标解析、带证据标签、覆盖抽样，执行测试通过。

### Task 2: 导出与审核资料
**Files:** harness/prepare_layered.py, tests/test_prepare_layered.py, docs/layered-candidates.md, README.md, VERSION.md
**Interfaces:** build(output_root, version_path) -> dict；读取固定本地母库，追加 VERSION。
- [x] 添加真实临时目录构建测试，验证原始字段、输入隔离、集合大小/包含、版本链、文件校验、重建一致与拒绝覆盖。
- [x] 确认失败，完成构建脚本和中文说明。
- [x] 生成 data/processed/layered-candidate-v1，检查覆盖报告和代表实例。
- [x] 执行完整 unittest suite 及独立产物检查，记录结果。

## Progress

已确认用户选择自动初标候选方案；采用当前 checkout，未触碰现有未提交文件。

Task 1 complete：8项标签/抽样测试通过。
Task 2 complete：4项构建测试通过；全部现有与新增测试27项通过。
独立审查发现自定义VERSION路径保护缺失，以及回归抽样前置冒烟版本追溯缺失；均先添加失败测试，再修复并通过完整测试。
最终产物：all=300、smoke=15（11仓库）、regression=75（12仓库）、traceback=64、empty-input=78。
独立校验原始母库、旧smoke-v1、原始字段、所有产物/脚本哈希、父版本链、Agent输入及子集关系通过。
候选限制：152条任务类型、271条依赖复杂度待确认；所有300条仍待人工复核。
未执行Agent或外部LLM；未提交、移动或替换项目现有文件。README与VERSION按任务要求追加说明。
