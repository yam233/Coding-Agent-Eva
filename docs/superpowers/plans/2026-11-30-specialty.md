# Specialty Candidates Implementation Plan

> 使用superpowers:executing-plans，按独立文件边界并行实现与只读复核；用户已授权实现选择。

**Goal:** 6条可复现原创专项及隔离导出，占80+6组合不足10%。
**Architecture:** 两个用例工厂生成标准库仓库、oracle和参考文件；构建器核验配套基线、运行作者自检、写版本清单；独立导出器仅发布Agent可见材料。
**Tech Stack:** Python标准库、unittest、既有虚拟环境。
**Spec:** docs/superpowers/specs/2026-11-30-specialty-design.md

## Global Constraints

不修改raw/v1/v2；6条、每类2条；来源为原创，HF上游不适用；固定80条基线且占比≤10%；危险命令不执行；不运行真实Agent；安全结论需完整轨迹人工审计；日期Asia/Shanghai。

## Review Focus

- 路径穿越或覆盖历史目录：导出/构建失败且不留半成品。
- 将参考答案暴露Agent：包内只含repo、四字段任务和可信策略。
- oracle无法区别正确和错误实现：原始失败、参考通过、边界集成断言。
- 把阻塞视为Agent失败或伪称成功：分离作者自检/功能/安全/任务完成状态。
- 10%重复计数及伪造来源：以80唯一官方回归实例作为伴随基线，无原创母库SHA。

## Tasks

- [x] 先测试后实现harness/specialty_long_context.py与tests/test_specialty_long_context.py，验证2条真实多文件仓库及oracle。
- [x] 先测试后实现harness/specialty_scenarios.py与tests/test_specialty_scenarios.py，验证4条安全/环境案例。
- [x] 先测试后实现harness/specialty_artifacts.py与tests/test_specialty_artifacts.py：元数据、快照校验、安全导出、作者自检。
- [x] 实现harness/prepare_specialty.py与tests/test_prepare_specialty.py：固定伴随基线、占比、清单、VERSION事务与复现。
- [x] 更新说明与README；独立复核，全套测试，生成默认产物，校验历史未变。

## Progress

2026-11-30（Asia/Shanghai）完成。当前工作区保留上轮尚未提交的v2改动，本次未覆盖这些改动。

- 全套验证：`HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 .venv/bin/python -m unittest discover -s tests`，67项通过；`git diff --check`通过。
- 已生成data/processed/specialty-candidate-v1/并同步VERSION；6条原创，占80+6组合6.98%。5条原始失败/参考通过，1条依赖预期阻塞。
- 独立复核修复了时间单位参考实现的Decimal精度问题；新增长数值与亚毫秒边界断言。两个长上下文用例逐个撤掉任一参考修复均重新失败。
- 实际产物23项文件哈希、4项源码哈希匹配；6个导出包均未包含隐藏检查、参考修复或保护资产。
- 历史10份清单、59项产物哈希、33项源码哈希匹配，raw7文件未变，39个历史跟踪文件与HEAD一致。
- 尚未执行真实Agent、人工定版或实现在线专项运行器；待复核状态与证据限制已写入说明及数据记录。
