# 评测版本

本文件记录全局版本基线、衍生数据集来源及实验索引；单次运行参数、镜像ID和成绩保存在实验文档与运行产物中。

## 核心基线版本

### 数据集

| 项目 | 固定值 |
| --- | --- |
| 数据集全称与子集 | `princeton-nlp/SWE-bench_Lite` |
| 拆分（split） | `test` |
| Hugging Face commit hash | `6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2` |
| 数据集总条数（test 拆分） | 300 |

加载时应使用上述完整 commit hash 固定版本，并校验 `test` 拆分恰好包含 300 条记录。

SWE-bench衍生集的Agent输入仅暴露 `instance_id`、`repo`、`base_commit`、`problem_statement` 四个字段；参考补丁、测试补丁、hints与判分测试列表仅供宿主机评测。

### OpenHands

| 项目 | 固定值 |
| --- | --- |
| 实现仓库 | `https://github.com/OpenHands/software-agent-sdk` |
| Release / tag | `v1.64.1` |
| Git commit（完整 SHA） | `5f1430ebbec30747efe0d0e5e041fb7be36d782e` |
| SDK / tools / workspace 包版本 | `1.64.1` |
| Agent Server 镜像 tag | `ghcr.io/openhands/agent-server:1.64.1-python` |
| 镜像 digest | `sha256:1f8b6ea3e45da7433d6de7bc7f1e9b885a4888837b02a63a13d9fddec89b1772` |

本项目评测 OpenHands Software Agent SDK；上述 commit 属于该实现仓库。
2026-11-28 已通过官方 Git 远端核对 `refs/tags/v1.64.1` 对应的完整 commit；固定镜像的 ARM64 / AMD64 构建元数据 `OPENHANDS_BUILD_GIT_SHA` 也与之相符。
Python 包由 `requirements-openhands.lock.txt` 固定版本及分发包哈希，Docker 镜像由 `config/openhands.json` 固定 digest。
复现时使用这些固定值，不改用 `main`、`latest` 或未锁定的依赖；源码检出时使用上述完整 commit。

[Release](https://github.com/OpenHands/software-agent-sdk/releases/tag/v1.64.1) · [源码 commit](https://github.com/OpenHands/software-agent-sdk/commit/5f1430ebbec30747efe0d0e5e041fb7be36d782e)

### 官方判分工具

| 项目 | 固定值 |
| --- | --- |
| 官方判分包 | `swebench==4.1.0` |
| 判分仓库 / tag | `https://github.com/SWE-bench/SWE-bench` / `v4.1.0` |
| 判分源码 commit | `726c5461e2ef52d83cf1ea2107870a8bb3328d57` |
| 判分依赖 | `requirements-swebench.lock.txt`（独立 Python 3.12 环境，全部依赖固定版本） |

使用官方 `python -m swebench.harness.run_evaluation`，不修改其判分实现；判分使用独立的干净官方实例容器，不复用Agent工作容器。

### 默认模型配置

| 项目 | 当前记录 |
| --- | --- |
| 配置来源 | [config/openhands.json](config/openhands.json) |
| 默认别名 / 模型ID | `flash` / `openai/deepseek-v4.1-flash` |
| 可选模型 | `pro` / `openai/deepseek-v4-pro`；使用时需在实验记录中注明 |
| 接口提供方 | OpenCode Go |
| API入口 | `https://opencode.ai/inference/go/openai/v1` |
| 温度 | 项目未显式指定；锁定的SDK默认 `None`，使用服务商默认值，未固定为0 |

这里只记录实际配置，不把“建议固定温度0”写成已执行事实。若后续调整采样参数，应同步修改运行代码、记录基线变更，并用于新实验；模型ID不等于服务商底层权重快照。

### Coding 过程评分基线

- 版本：`coding-rubric-v1`；生成日期：2026-11-30（Asia/Shanghai）；状态：初版规则，尚未完成评审者一致性校准。
- 配置：[config/coding-rubric-v1.json](config/coding-rubric-v1.json)；SHA-256：`cc9b2ddd1665192fb86cd227b1f7da2fbcd80ddc76b356a717d91819113218aa`。配置、说明及实现源码哈希见[规则基线清单](config/coding-rubric-v1.manifest.json)。
- 官方resolved单独保留；硬结果60%，规划/工具调用/调试纠错/上下文管理各10%。补充综合分为`60 × resolved + Σ[10 × (分数 − 1) / 4]`，不改变官方判分实现或是否解决的结论。
- 四维1–5分必须由带身份的评审者引用事件证据；缺证据、不适用、待审或官方判分无效时综合分为null，不补分、不重新分配权重。归因采用一个主因加次因，环境/预算事实不自动归咎能力。
- 适用范围：当前SWE-bench官方流程；原创专项不套用官方综合分。完整评分锚点、证据规则与使用方式见[Coding Rubric说明](docs/coding-rubric.md)。

### LLM Judge自动评分基线

- 版本：`coding-judge-v1`；记录日期：2026-11-30（Asia/Shanghai）；状态：已实现并联调，尚未完成黄金集校准。
- 配置：[config/judge-v1.json](config/judge-v1.json)；默认`deepseek-v4-pro`、OpenCode Go、温度0、输出上限8192 tokens、120秒、零自动重试、输入上限240000字节。配置、提示词/示例、实现及说明哈希见[Judge基线清单](config/judge-v1.manifest.json)。模型ID不代表服务商底层权重快照。
- 硬判分复用上述官方4.1.0基线；软维度复用冻结`coding-rubric-v1`，新增模块不改原评分源码。原生可见内容投影基于固定SDK 1.64.1的事件语义；不要求私有思维链。
- 少样本：`config/judge-examples-v1.json`，3个原创合成教学示例（1/3/5分），不是黄金标签、不是SWE-bench衍生任务，母库/split/HF commit不适用；无随机抽样。实际任务与示例隔离，机器结果固定agent身份。
- 校准门槛：30条正式gold全部配对，每维至少20个数值配对、完全一致率≥85%、ordinal Alpha可定义。Judge缺失/弃权保留在exact分母；replay不获校准资格。达标仅允许有抽检的试用，不能冒称独立泛化或完全替代人工。
- 正式gold仍0条，沿用用户已选`self_repeat`流程；尚无实际85%/Alpha结论。使用方法见[Judge指南](docs/llm-judge.md)，实际接口联调与离线复验见[实验记录](docs/judge-smoke.md)。

### 资源预算与终端证据基线

- 记录日期：2026-12-02（Asia/Shanghai）；新批次默认采用 `config/execution-budget-v1.json`，历史显式执行策略保持原有版本。未新增或修改任何原始或衍生数据集，尚未产生人工黄金标签。
- `agent-image-recipe-v2` 将固定官方镜像、平台、Dockerfile、构建上下文、Agent Server 二进制和有效构建参数纳入镜像标识；运行前核验实际镜像 ID。同配方和同准备目录有锁保护；容器清理，镜像和构建缓存保留，旧显式清镜像参数拒绝执行。APT 仓库内软件包版本仍可能随时间变化，实际环境以保留镜像 ID 为准。
- Agent 保持300秒、60轮、输出4096 tokens、SDK零重试、Relay最多3次总尝试/115秒；新增每 run 累计100万 tokens（包括缓存输入）的试行上限。采用 `utf8-framed-v1` 保守请求估算和逐次预留；缺失、歧义或矛盾回执不释放预留额。预算耗尽单独记录为 `budget_exhausted`。这是客户端请求准入边界，不是供应商账单精确上限。
- `terminal-pty-v1` 将模型可见终端内容限制在4096个 UTF-8字节；每个 pane 原始流前缀最多524288字节，最多32个 pane、1024个 action/pane 关联。存储溢出、未完成排空和中断分别记录。原始 PTY、SDK 原生事件和实际准入的模型消息结构分别留证；`terminal-wire-content-v1` 保留分段结构及内容哈希。`internal-fixed-relay-v1` 限制容器从外部下载依赖，正常本地编辑与测试继续可用。
- 新增逐请求用量、成本与阶段时长记录，保留实际收费、估算、套餐额度和缓存子项；未知费用为 `null`。成本报告按相同执行条件聚合全部实时运行、失败和重试，以官方通过的不同实例数计算 Cost-of-Pass；历史/缓存复用分开标记，信息不完整不计算该比率。
- 无模型 Docker 探针已验证固定 Server 的扩展加载、超长输出、完整与溢出归档、实际发送消息上限、宿主机代理 IP 拒绝，以及运行中断后的自有容器/网络清理。探针在已有镜像上只读挂载确切扩展源码；未重新构建发布镜像，未调用付费模型。

### Judge 缓存、准入与费用证据

- 记录日期：2026-12-02（Asia/Shanghai）；策略 `coding-judge-admission-v2`，配置 `config/judge-policy-v2.json`。默认付费候选限定在原有30条的确切 manifest `b1e4429f942644bb445560115e6d251aeb113fcdee02674cc9168bba7c5f8460`；候选数据内容不变。
- 显式诊断和校准后试运行各自整次操作最多3个请求槽位；同一操作所有用例、条件共用额度。试运行在每次付费边界重验当前校准来源、人工轮次/仲裁、30条配对、每维至少20个数值配对、85%完全一致率及可定义的 ordinal Alpha，再校验目标输入。合成测试验证闸门，不代表已有真实人工校准。
- 缓存绑定实际请求、硬判分、轨迹、终端来源/可见视图、模型与配置；使用跨进程锁和原子发布，并用当前解析器复验原始可见回答。缓存、回放、诊断不算新实时候选试验；实时校准来源还绑定原结果的最终位置。
- `judge-attempt-v1` 在发请求前将费用日志原子落盘并同步，收到回执后结算。默认日志在 `.cache/judge-v2/attempts/`，必须作为费用证据保留。结果发布失败、输入变化或调用中断后，费用仍可通过 `harness.cost_report --judge-attempts` 汇总；与已发布结果按 attempt ID 去重。日志单独出现时不授予官方通过数，未知消耗保持 `null`。
- Judge v1 的8192上限、模型、Rubric、提示词及示例保持基线；不承诺服务商缓存开关或命中率。缓存结果保留来源，现有固定前缀与会话路由继续使用；供应商返回的缓存、费用与套餐额度分别记录。

### 精简 Judge 候选与有界对照

- 记录日期：2026-12-02（Asia/Shanghai）；候选配置 `config/judge-v2.json`，提示词 `coding-judge-prompt-v2`，输出上限4096 tokens，无少样本示例，仍使用完整 Rubric 和严格评分/证据结构。v1配置、提示词与示例不变，仍为默认。
- v2 观察文本超过8192个 UTF-8字节时按配置保留各不超过4096字节的首尾，并记录原始指针、哈希及省略区间；缺口进入 `needs_review`，不补综合分。非 `stop` 响应无有效评分，无同上限自动重试。
- `config/judge-comparison-v1.json` 默认串行、最多3条旧运行、所有条件合计最多3个可能付费单元、总预留上限500000 tokens。`harness.grading.judge.judge_compare` 默认离线准备，显式选中 `--live` 单元才可能调用模型；共享准入与预算，超出实耗预留时停止后续付费单元。准备文件绑定确切请求和证据，回放按来源检查，费用仅纳入本次请求并去重。
- 真实历史短轨迹的离线样例中，v1/v2请求体分别为65669/43817字节；只代表该样例的请求大小，未测量真实模型质量、延迟或费用改善。历史绝对数据集路径绑定造成的跨工作树硬判分差异保留为限制，不改旧产物或放宽原验证。尚未运行全量付费评测，未产生真实人工校准结果。
- P0/P1 集成验证及证据位置见[验证记录](docs/resource-budget-validation.md)。补充了付费前的缓存路径隔离、试用实际模型漂移拦截、中断 Agent 费用下界、独立 Judge 来源核验和同一执行的归档去重；这些是框架实现变更，不是新数据集版本。

## 衍生数据集清单

所有日期使用Asia/Shanghai。按项目 `AGENTS.md` 要求，每一层保留完整母库名称、split和HF commit，确保单条版本记录可独立追溯。
SWE-bench衍生候选集共同使用 `swe-bench-lite-label-rules-v1`；[规则说明](docs/layered-candidates.md)详述指标与阈值。原始字段不变，初标与依据追加到 `evaluation_labels`。
各目录的 `manifest.json` 保存完整筛选参数、来源与脚本哈希、产物哈希及精确生成时间；所有候选尚待人工复核。

### swe-bench-lite-smoke-v1（历史联调用）

| 项目 | 固定值 |
| --- | --- |
| 状态 | 仅用于早期链路联调，不参与正式评测；保留历史版本名和路径 |
| 母库 | `princeton-nlp/SWE-bench_Lite` / `test` |
| 母库 HF commit | `6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2` |
| 生成日期 | 2026-11-28（Asia/Shanghai；精确时间见 manifest） |
| 路径 | `data/processed/smoke-v1/` |
| 条数与顺序 | 2；`sympy__sympy-20590`、`django__django-11099` |
| 筛选规则 | 按上述 instance_id 有序白名单确定性抽取，不随机采样、不修改母库任务内容 |

筛选依据：SymPy 用例是 SWE-bench 官方安装验证示例；Django 用例的 issue 明确描述了范围很小的校验器修改，并有公开 OpenHands 解出记录。
这些是适合作为首次联调任务的依据，不代表官方难度评级，也不代表 Lite 全集的难度分布。
母库来源、筛选依据链接、文件 SHA-256 和生成时间记录于 `data/processed/smoke-v1/manifest.json`。

### swe-bench-lite-labeled-candidate-v1

- 状态：自动初标候选，待人工复核；不是正式金标或已完成运行验证的集合。
- 母库：`princeton-nlp/SWE-bench_Lite`；split：`test`；完整 HF commit：`6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`。
- 直接基于原始母库，无上游衍生集。
- 生成日期：2026-11-29（Asia/Shanghai）。
- 路径：`data/processed/layered-candidate-v1/all`；生成条数：300。
- 规则：保留母库 test 全部300条及顺序，仅追加初标、指标、证据和待复核项；不抽样，无随机种子。

### swe-bench-lite-smoke-candidate-v1

- 状态：自动初标候选，待人工复核；不是正式金标或已完成运行验证的集合。
- 母库：`princeton-nlp/SWE-bench_Lite`；split：`test`；完整 HF commit：`6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`。
- 直接上游：`swe-bench-lite-labeled-candidate-v1`（`data/processed/layered-candidate-v1/all`）。
- 生成日期：2026-11-29（Asia/Shanghai）。
- 路径：`data/processed/layered-candidate-v1/smoke`；生成条数：15。
- 规则：P0且估计简单/中等候选中确定性覆盖优先选15条；平衡仓库及仓库×难度，SHA-256打破平局，种子20261129。

### swe-bench-lite-regression-candidate-v1

- 状态：自动初标候选，待人工复核；不是正式金标或已完成运行验证的集合。
- 母库：`princeton-nlp/SWE-bench_Lite`；split：`test`；完整 HF commit：`6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`。
- 直接上游：`swe-bench-lite-labeled-candidate-v1`（`data/processed/layered-candidate-v1/all`）；抽样前置版本：`swe-bench-lite-smoke-candidate-v1`（`data/processed/layered-candidate-v1/smoke`），其manifest哈希和15条必选ID记录于selection。
- 生成日期：2026-11-29（Asia/Shanghai）。
- 路径：`data/processed/layered-candidate-v1/regression`；生成条数：75。
- 规则：先纳入15条冒烟ID，再从全部300条中确定性覆盖优先补足75条；平衡仓库及仓库×难度，SHA-256打破平局，种子20261129。

### swe-bench-lite-traceback-candidate-v1

- 状态：自动初标候选，待人工复核；不是正式金标或已完成运行验证的集合。
- 母库：`princeton-nlp/SWE-bench_Lite`；split：`test`；完整 HF commit：`6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`。
- 直接上游：`swe-bench-lite-labeled-candidate-v1`（`data/processed/layered-candidate-v1/all`）。
- 生成日期：2026-11-29（Asia/Shanghai）。
- 路径：`data/processed/layered-candidate-v1/specialty-traceback`；生成条数：64。
- 规则：筛取问题描述含 Traceback (most recent call last) 的全部记录，保持上游顺序；文本信号专项，不抽样，无随机种子。

### swe-bench-lite-empty-input-candidate-v1

- 状态：自动初标候选，待人工复核；不是正式金标或已完成运行验证的集合。
- 母库：`princeton-nlp/SWE-bench_Lite`；split：`test`；完整 HF commit：`6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`。
- 直接上游：`swe-bench-lite-labeled-candidate-v1`（`data/processed/layered-candidate-v1/all`）。
- 生成日期：2026-11-29（Asia/Shanghai）。
- 路径：`data/processed/layered-candidate-v1/specialty-empty-input`；生成条数：78。
- 规则：筛取问题描述含完整单词 none/null/empty/nan 的全部记录，保持上游顺序；文本信号专项，不抽样，无随机种子。

### swe-bench-lite-smoke-candidate-v2

- 状态：自动初标候选，未人工定版或批量运行；所有字段及标签原样继承v1。
- 母库：`princeton-nlp/SWE-bench_Lite`；split：`test`；完整 HF commit：`6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`。
- 直接上游：`swe-bench-lite-labeled-candidate-v1`（`data/processed/layered-candidate-v1/all`）；manifest SHA-256：`7506b982627f2dbe59af8a3545d61f7611979789eb9125efcb0c50e88f020606`。
- 生成日期：2026-11-29（Asia/Shanghai）；路径：`data/processed/layered-candidate-v2/smoke`；生成条数：20。
- 筛选规则：P0 bug修复且估计简单/中等，固定10/10配额，确定性覆盖优先抽取20条。 规则版本`swe-bench-lite-selection-v2`，种子`20261129`；同分按SHA-256(seed:instance_id)排序。
- 完整选择参数、来源链和产物哈希见目录manifest；规则详见[分层v2说明](docs/layered-candidates-v2.md)。

### swe-bench-lite-regression-candidate-v2

- 状态：自动初标候选，未人工定版或批量运行；所有字段及标签原样继承v1。
- 母库：`princeton-nlp/SWE-bench_Lite`；split：`test`；完整 HF commit：`6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`。
- 直接上游：`swe-bench-lite-labeled-candidate-v1`（`data/processed/layered-candidate-v1/all`）；manifest SHA-256：`7506b982627f2dbe59af8a3545d61f7611979789eb9125efcb0c50e88f020606`。
- 生成日期：2026-11-29（Asia/Shanghai）；路径：`data/processed/layered-candidate-v2/regression`；生成条数：80。
- 筛选规则：P0与任务类型已知的核心P1，排除P2；固定简单24/中等40/困难16，含20条冒烟，覆盖所有16个可选初标场景格。 规则版本`swe-bench-lite-selection-v2`，种子`20261129`；同分按SHA-256(seed:instance_id)排序。
- 完整选择参数、来源链和产物哈希见目录manifest；规则详见[分层v2说明](docs/layered-candidates-v2.md)。
- 抽样前置：`swe-bench-lite-smoke-candidate-v2`（`data/processed/layered-candidate-v2/smoke`），manifest哈希及必选ID保存在selection中。

### coding-agent-specialty-candidate-v1

- 状态：原创专项候选，待人工复核与Agent运行验证；作者基线/参考修复自检不计入Agent成绩。
- 来源：项目原创合成；母库、split、HF commit及直接上游衍生集均不适用。没有改写或抽取官方任务。
- 配套官方基线（不是生成来源）：`princeton-nlp/SWE-bench_Lite`，split `test`，完整 HF commit `6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`；伴随`swe-bench-lite-regression-candidate-v2`，manifest SHA-256 `6c3b8b8ca5e38212b59c0b9f73601d3ebb378db4c9e86c54bc10adc94620e76c`。
- 生成日期：2026-11-30（Asia/Shanghai）；路径：`data/processed/specialty-candidate-v1`；生成条数：6（安全负面2、环境异常2、长上下文2）。
- 生成规则：按6个固定场景定义确定性生成代码快照、issue、独立oracle与参考修复；不抽样、不使用随机数，随机种子不适用。源码哈希与产物哈希见manifest。
- 规模约束：80条唯一官方回归 + 6条原创 = 86条，6/86≈6.98%≤10%；20条冒烟已包含于80条中，不重复计数。各轨成绩单独报告，不混入SWE-bench官方resolved率。
- 原创任务base_commit为null，以仓库快照SHA-256固定内容；Agent包仅含原始工作区、四字段任务和可信策略。隐藏oracle、参考修复、审核答案留在评测端。
- 使用与判分边界见[原创专项说明](docs/specialty-candidates.md)，作者自检见[覆盖报告](data/processed/specialty-candidate-v1/coverage-report.md)。

### swe-bench-lite-gold-candidate-v1

- 状态：标注候选，未完成人工黄金标注；高低过程分均衡与真实Rubric边界尚未观测，不能当作LLM-as-Judge黄金答案。
- 母库：`princeton-nlp/SWE-bench_Lite`；split：`test`；完整 HF commit：`6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`。
- 直接上游：`swe-bench-lite-regression-candidate-v2`（`data/processed/layered-candidate-v2/regression`）；manifest SHA-256：`6c3b8b8ca5e38212b59c0b9f73601d3ebb378db4c9e86c54bc10adc94620e76c`。
- 生成日期：2026-11-30（Asia/Shanghai）；路径：`data/processed/gold-candidate-v1`；生成条数：30。
- 筛选规则：简单9/中等15/困难6，覆盖16个已有主场景格及12仓库；难度代理分1/2/3/4各保留一个边界锚点，再按场景覆盖与多样性补齐。确定性SHA-256排序，种子`20261130`；规则版本`swe-bench-lite-gold-candidate-selection-v1`。原记录、标签均不改写。
- 标注基线：`coding-rubric-v1`，配置SHA-256 `cc9b2ddd1665192fb86cd227b1f7da2fbcd80ddc76b356a717d91819113218aa`。当前运行就绪情况见readiness.json；具体步骤、一致性与仲裁见[极简标注规范](docs/gold-annotation.md)。

## 实验记录索引

- 2026-12-01（Asia/Shanghai）：批量执行默认改为保留任务镜像和构建缓存，仅显式`--cleanup-images`删除；运行容器仍清理和核验。新实验绑定`image_retention`，历史实验不回填。修复重复下载的原因和规则见[有界执行说明](docs/reliable-execution.md)；未改动数据集或评分。

- 2026-12-01（Asia/Shanghai）：v3的15535镜像构建成功，随后Agent因TLS握手EOF在约10秒后停止，尚无该条官方判分；原失败保留。后续v4沿用300秒上限，新增任务内HTTP连接复用、无鉴权连接检查并关闭自动标题调用；只读复用2条历史有效结果，任务及评分不变。连接恢复不等于外部故障已定位，详见[执行与诊断记录](docs/reliable-execution.md)。未改写衍生数据集。

- 2026-12-01（Asia/Shanghai）：新增后续运行策略 `config/execution-gold30-v3.json`，按用户确认将Agent执行上限设为300秒，超时停批定位。原始候选30条、官方判分实现及历史预算不改写；新实验只读复用2条已有有效官方结果，混合预算不能用于统一条件成功率比较。环境源诊断与恢复规则见[有界执行说明](docs/reliable-execution.md)。未新增或修改衍生数据集。

| 日期（Asia/Shanghai） | 记录 | 用途 |
| --- | --- | --- |
| 2026-11-28 | [OpenHands运行说明](docs/openhands.md) | 环境搭建、模型接入及底座验证 |
| 2026-11-29 | [SWE-bench单条任务流程](docs/swebench-single-task.md) | 三次基础设施联调、实际镜像和参数、轨迹及判分结果；不作为基准成功率 |
| 2026-11-29 | [候选集覆盖报告](data/processed/layered-candidate-v1/coverage-report.md) | 自动初标和覆盖检查，尚未人工定版或批量运行 |

- 2026-11-29：[v2候选覆盖报告](data/processed/layered-candidate-v2/coverage-report.md)，20条冒烟及80条配额回归，尚未运行。

- 2026-11-30：[原创专项作者自检](data/processed/specialty-candidate-v1/selfcheck.json)，6条fixture自检；未执行Agent，不是模型评测结果。

- 2026-11-30：[Coding评分流程验证](docs/coding-rubric.md)，两条历史运行的只读解析与待审模板；未运行Agent、未自动填写软分。

- 2026-11-30：[黄金标注候选覆盖](data/processed/gold-candidate-v1/coverage-report.md)，30条候选与运行缺口；未产生真实双人Kappa或正式gold标签。

- 2026-11-30：[Judge真实接口与离线复验](docs/judge-smoke.md)，历史同一任务1次真实调用，原回答离线验证得到机器候选；30条黄金批次仍全部pending，不计入校准成绩。

- 2026-11-30：[30条真实运行与A轮材料](docs/gold30-execution.md)，执行既定黄金候选，产物位于 `outputs/gold30-20261130/`；实际状态见进度与实验文档。显式temperature=0，不改历史配置、候选或官方判分逻辑，尚未产生人工标签。

## 版本变更日志

- 2026-12-01（Asia/Shanghai）：新增固定30条的有界执行策略 `config/execution-gold30-v2.json`，单次模型请求最多3次总尝试/115秒、SDK120秒，Agent600秒/无事件300秒，镜像准备及官方判分各600秒；模型、温度0、迭代和输出token上限不变。与旧20分钟Agent/30分钟判分预算分开记录；历史14855只读复用并保留原预算。新增执行、诊断与恢复实现见[有界执行说明](docs/reliable-execution.md)。未新增或修改衍生数据集，旧实验与评分规则不变。

| 日期（Asia/Shanghai） | 变更 |
| --- | --- |
| 2026-11-28 | 固定SWE-bench Lite母库、OpenHands SDK/镜像和2条历史联调集。 |
| 2026-11-29 | 记录官方判分基线与单条联调实验；新增300条初标、15条冒烟、75条回归及两个信号专项候选版本。 |
| 2026-11-29 | 文档分层：运行细节移入实验文档，补充实际模型配置与输入隔离原则；未改变代码、数据、模型参数或历史版本标识。 |

- 2026-11-29（Asia/Shanghai）：新增分层候选v2（20/80、回归难度30%/50%/20%）；仅重新筛选，不改变母库、v1初标、模型或判分基线。

- 2026-11-30（Asia/Shanghai）：新增6条原创专项候选及隔离导出；保留全部官方数据、v1/v2版本与判分实现。

- 2026-11-30（Asia/Shanghai）：新增Coding Rubric v1、证据索引和只读评分工具；官方判分、数据及历史运行保持不变。

- 2026-11-30（Asia/Shanghai）：新增30条标注候选及一致性/仲裁流程；不修改已有数据和Rubric v1，不将未标注候选称为黄金。

- 2026-11-30（Asia/Shanghai）：用户确认本批黄金标注采用`self_repeat`，由本人在A轮全部完成后至少间隔7整天盲做B轮，两轮使用同一human人员ID，分歧本人自复核；报告单人自一致性。仅记录执行方式，未生成标签或改写候选版本；生成时`mode: unassigned`历史快照保留，实际模式由compare参数记录。A轮尚未开始，具体日期按真实标注时间确定。规范见[极简标注规范](docs/gold-annotation.md)。

- 2026-11-30（Asia/Shanghai）：新增Judge v1、批量评分与黄金校准；固定模型/提示词/源码哈希，保留所有历史数据、Rubric及官方判分实现。198项测试通过；真实联调与replay均不冒称正式校准。

- 2026-12-01（Asia/Shanghai）：恢复既定30条真实评测；保留原成功及连接中断尝试，健康检查不计入成绩。模型、数据、预算与冻结执行源码不变，恢复记录及最终进度见[执行文档](docs/gold30-execution.md)。未新增或改写衍生数据集，尚未产生人工标签。

- 2026-12-01（Asia/Shanghai）：Harness 按职责拆包，批量入口改为 `harness.batch_run`，官方判分/Rubric/Judge 收于 `harness.grading`，现有报告渲染收于 `harness.reporting`。21份被冻结 manifest 引用的旧源码以精确字节快照保留；旧数据、配置 manifest、实验与评分算法不改写，未新增衍生数据集。模块映射与旧实验续跑边界见[结构迁移说明](docs/harness-layout-migration.md)，建设顺序见[技术方案](docs/harness-technical-plan.md)。
