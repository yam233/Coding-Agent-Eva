# SWE-bench Lite 分层候选评测集

本版本是**自动初标候选集**，用于检查场景覆盖、审核标签和准备后续版本回归。
没有逐条人工确认，没有批量执行 Agent，也没有验证全部环境能否启动。

## 从哪里开始看

- [覆盖报告](../data/processed/layered-candidate-v1/coverage-report.md)：集合大小、标签分布、仓库覆盖、缺口和冒烟清单。
- [逐条复核队列](../data/processed/layered-candidate-v1/review-queue.jsonl)：300条原始问题及候选标签，可按 `suites` 优先筛查冒烟/回归。
- [场景矩阵](../data/processed/layered-candidate-v1/scenario-matrix.json)：实际出现的维度组合、数量及 instance_id。
- [总清单](../data/processed/layered-candidate-v1/manifest.json)：来源和文件哈希。

新目录 `data/processed/layered-candidate-v1/` 下包含：

| 子目录 | 用途 | 数量 |
| --- | --- | --- |
| all | 保留300条原始记录并追加标签 | 300 |
| smoke | P0且估计简单/中等的冒烟候选 | 15 |
| regression | 覆盖优先的版本回归候选，包含全部冒烟 | 75 |
| specialty-traceback | 问题描述有明确Python traceback的文本信号专项 | 按实际筛取，见报告 |
| specialty-empty-input | 问题描述含空值/空输入关键词的文本信号专项 | 按实际筛取，见报告 |

每个目录含 `evaluation.jsonl`、`agent-inputs.jsonl`、`instance_ids.txt`、`manifest.json`。
专项集允许重叠；不能相加为独立样本总数。旧 `data/processed/smoke-v1/` 原样保留。

## 初标规则 v1

机器可执行规则位于 `harness/dataset_labels.py`，版本名 `swe-bench-lite-label-rules-v1`。
每个 `evaluation_labels` 包含 `review_status=pending`、`review_reasons`、客观指标和以下标签。
标签使用 `value`、`rule`、`evidence`、`confidence`、`status`；置信等级是规则作者的定性说明，不是经校准的概率。
证据包含原字段、原文匹配/位置或实际指标。`auto_candidate` 仍未人工审核，`unconfirmed` 表示证据不足。

### 任务类型

只匹配问题第一行的明确关键词：故障/错误→bug修复，新增支持/允许/实现→功能新增，refactor等→重构，明确新增/生成测试→测试生成。
完整正则以脚本为准；多类别冲突或没有命中时记“待确认”，不默认bug。
补丁包含测试不等于任务是测试生成；完整语义仍需审核，包括误用术语、否定、引用代码和混合需求。

### 依赖复杂度

识别问题中独立 import/from 行及 `>>>`、`In [n]:` 前缀，使用脚本中固定的已知第三方模块表，排除被测仓库自身。
1–2个模块→“少量第三方依赖”低置信候选；至少2个模块且出现互操作/不兼容/集成等关键词→“多依赖联动”低置信候选。
其他情况为“待确认”。规则仅识别每条 import 行的第一个根模块，不穷尽所有语法、别名或仓库安装依赖。
显式 import 只提供线索，不能证明问题确实涉及跨包调用链，也不能证明依赖总数很少。
**没有识别到 import 不能推断“仅标准库”；本版本不自动赋这个标签。**

### 难度估计

只分析参考修复补丁 `patch`，不把 `test_patch` 混入修复规模。

| 指标 | 0分 | 1分 | 2分 |
| --- | --- | --- | --- |
| 新增+删除代码行数，不含diff头 | ≤5 | 6–15 | >15 |
| 修复hunk数 | 1 | 2 | ≥3 |
| FAIL_TO_PASS测试项数 | ≤1 | 2–5 | >5 |

总分≤1为简单，2–3为中等，≥4为困难；是项目初始阈值，**并非官方评级或Agent实测难度**。
测试列表长度可能含参数化用例，因此该项封顶2分；PASS_TO_PASS仅记录，不用于难度计分。
300条参考修复补丁都只改1个文件，文件数记录但不参与难度。依赖尚不确定，因此不计入这个版本的分数，也不按未知即简单处理。
难度高低不能由补丁长度证明，应在运行后补充耗时、成功率及定位/调试轨迹校准。

### 输入、异常与能力

代码围栏、doctest提示符、Python traceback任一出现，标“含复现线索”；否则“描述型待确认”。两者都不等于已确认清晰或模糊。
异常标签从问题全文识别空值、报错、性能、兼容性、安全关键词，仅代表文本信号。
任务理解与定位、代码修改正确性、测试验证作为issue解决任务的预期能力；明确traceback增加调试纠错候选，多个修复hunk增加修改规划候选。
能力标签不评价Agent已经表现出的能力，不推断多文件修改、安全合规、效率或上下文管理能力。

### 优先级

当前以版本回归为目的：明确安全关键词→P2；bug修复/功能新增候选且含复现线索→P0；其他→P1。
这是暂定排序策略，P1也包含尚未分类的任务；不是统计出来的用户业务频率，不等于简单/中等/困难。
P0未要求依赖已确认，不能据此宣称它们依赖简单或环境一定可运行。

## 场景矩阵与抽样

主矩阵记录任务×估计难度×依赖×输入线索×优先级。仓库和异常信号作为覆盖补充维度。
场景矩阵只输出实际占用格子；报告显式列出零计数类型及未验证领域，避免把笛卡尔积当成真实覆盖。

固定种子 `20261129`，不依赖Python进程随机哈希或输入记录顺序：

1. 冒烟池仅P0且估计简单/中等；选15条，不足即失败，不静默放宽条件。
2. 每次选择新增覆盖分最高的记录：新仓库16、任务类型8、难度4、优先级2、依赖1、输入线索1、每种异常信号1。
3. 同分时优先已选较少的仓库，再优先已选较少的仓库×难度组合；仍同分时选 `SHA256("20261129:" + instance_id)` 字典序最小的记录。
4. 回归先纳入15条冒烟（顺序相同），再用同一规则从全部候选中补足75条。
5. 专项保留所有满足对应文本信号的实例及原顺序，不随机抽样。

这是**覆盖优先的确定性抽样**，不是等概率随机样本或按母库比例分层抽样。
较小仓库得到相对更高权重；聚合成功率只描述这个集合，不能直接外推母库300条。
因本地参考解与issue语义有筛选偏差，本版本也不能代表所有Coding Agent能力。

## 复现、保护和版本链

使用现有 `.venv`，无需安装新依赖；首次构建命令：

```bash
HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 .venv/bin/python -m harness.datasets.prepare_layered
```

默认目录已经生成后，再执行会明确拒绝覆盖。若只做重建核验，请使用新的输出目录和只包含母库版本说明的独立VERSION副本：

```bash
HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 .venv/bin/python -m harness.datasets.prepare_layered \
  --output /tmp/swe-bench-candidates-rebuild \
  --version-file /tmp/swe-bench-candidates-rebuild-VERSION.md
```

先创建上面的VERSION副本；其中不能已包含本候选版本。时间、输出路径相关manifest可能变化；标签、数据文件、ID顺序与矩阵内容应一致。
修改规则后必须定义新版本和路径，保留旧版，不用同一v1名称承载不同含义。

脚本在临时目录构建完整产物，构建开始与发布前检查母库文件校验和，不写入 `data/raw/`。
输出目录和自定义版本文件均不得指向 `data/raw/` 或旧 `data/processed/smoke-v1/`。
全量初标直接基于固定母库；各子集直接基于全量初标。每层manifest同时记录母库完整HF SHA和直接上游，根 `VERSION.md` 追加对应条目。
回归集还记录冒烟集作为抽样前置版本的版本名、路径、manifest哈希和必选ID。
manifest记录生成时间（Asia/Shanghai）、条数、抽样算法与种子、规则版本及生成脚本SHA-256、产物SHA-256。
参考补丁、判分测试和标签只留在宿主机评测文件；Agent输入仍只有 `instance_id`、`repo`、`base_commit`、`problem_statement`。

现有运行脚本仍使用旧单条任务配置；此次不自动修改模型、镜像或执行任务。为新候选准备运行时，需要按各自repo/base_commit配置对应环境。

## 人工审核后如何推进

优先复核15条冒烟及75条回归的任务类型、依赖、复现线索与优先级；对照issue、参考补丁和固定代码版本。
复制复核队列到新的加工目录，填写reviewer、reviewed_at、corrected_labels、evidence；实际验证环境后再改变runtime_verified。
不要把候选规则结果直接标为人工确认；导出修订集合时保留直接上游和变化依据，并追加VERSION。
后续运行数据可以校准难度、清理无效用例，但不能用同一批调参样本成绩冒充未见测试泛化能力。

## 本地验证

```bash
HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 .venv/bin/python -m unittest discover -s tests -v
```

测试验证母库/产物保真、标签未知状态、diff计数、输入隔离、集合包含、12仓库回归覆盖、确定性重建和拒绝覆盖。
这些是数据处理程序检查，不表示用例已经人工审核或Agent已经通过用例。
