# 评测版本

本文件记录全局版本基线、衍生数据集来源及实验索引；单次运行参数、镜像ID和成绩保存在实验文档与运行产物中。

## 核心基线版本

### 本地镜像存储策略

- `bounded-image-storage-v2`，2026-12-02（Asia/Shanghai）：增加本地完整内容图快速归档、缺失驻留镜像的快速跳过、独立容量整理时限，以及已归档闲置环境的限定构建缓存闭链回收。配置为 [config/image-storage-v2.json](config/image-storage-v2.json)，每次执行绑定完整策略与源码哈希；保留v1历史记录。
- 2026-12-02（Asia/Shanghai）v2容量修正：E9进一步计入首次Agent构建的BuildKit物化及二进制暂存，并绑定二进制配置哈希。E8在第14条准备完成后因执行前空间门槛停止，没有新增Agent运行；E9复用该现成镜像并引用此前13条终态结果，不改历史预算、轨迹或官方判分。
- `bounded-image-storage-v1`，2026-12-02（Asia/Shanghai）：完整官方/Agent OCI 压缩内容长期保留、按字节预算管理 Docker 驻留副本；策略为 [config/image-storage-v1.json](config/image-storage-v1.json)。镜像内容 ID、RootFS、平台与运行配置不因归档恢复改变。
- 新实验单独绑定策略及运行源码哈希；E6 历史结果保留并显式引用。执行时限保持每条 Agent 300 秒，存储准备单独计时。详细规则见[镜像生命周期](docs/image-lifecycle-policy.md)。本次未创建或修改衍生数据集。

### 可观察轨迹解析修订

- 2026-12-02（Asia/Shanghai）：`trace-evidence-v2-sdk-validation-rejections` 与 `observable-projection-v2-sdk-validation-rejections` 识别锁定SDK中合法的工具参数拒绝事件：显式`action:null`须与随后唯一的`AgentErrorEvent`严格绑定身份、工具、调用、来源及参数验证证据；真实Observation计数不变，正常动作仍要求返回结果，重复或冲突终止仍报错。
- Rubric v1、Judge提示词文本及历史配置manifest不变；本次修改的是证据解析和Judge输入投影实现，不代表旧Judge实现哈希不变。新材料记录上述revision及实际源码哈希，旧运行源码快照和原始轨迹保留；未调用Judge或生成黄金标签。

### Agent可见预算时钟

- 2026-12-02（Asia/Shanghai）：`coding-gold-task-runner-v4` / `coding-gold-budget-prompt-v4`在实际Agent启动时生成Unix截止时间及收尾时刻，写入`run.json.agent_budget_clock`；最终`issue.md`字节和哈希与发送给SDK的内容一致，原始issue逐字保留。300秒预算预留最后60秒收尾，准备环境不占用该预算。
- 查时钟、短工具等待、受限定向测试及收尾窗口属于明确的Agent操作要求，不保证模型遵守；原有单调时钟300秒强停和重复命令守卫继续强制执行，模型、API、Rubric、完整性门槛和官方判分不变。为补充人工标注证据的新attempt单独保存，不能替换原30次评测成绩。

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
SWE-bench衍生SWE-bench衍生候选集共同使用 `swe-bench-lite-label-rules-v1`；[规则说明](docs/layered-candidates.md)详述指标与阈值。原始字段不变，初标与依据追加到 `evaluation_labels`。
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

### coding-agent-specialty-candidate-v2-zh

- 状态：原创专项候选，待人工复核与Agent运行验证；作者基线/参考修复自检不计入Agent成绩。
- 来源：项目原创合成；官方母库、split、HF commit 不适用。没有改写或抽取官方任务。
- 中文化直接上游：`coding-agent-specialty-candidate-v1`，路径 `data/processed/specialty-candidate-v1`，manifest SHA-256 `c8d3bf5cba81acf79f4db197a235874d101ef1668ddb1c2976b17a56908c4f39`。本版是 v1 源码与规则的中文化版本，保留六条原有用例，不新增能力类别；仅翻译题干、说明与可信策略，嵌入代码的行为和断言契约保持不变。
- 配套官方基线（不是生成来源）：`princeton-nlp/SWE-bench_Lite`，split `test`，完整 HF commit `6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`；伴随`swe-bench-lite-regression-candidate-v2`，manifest SHA-256 `6c3b8b8ca5e38212b59c0b9f73601d3ebb378db4c9e86c54bc10adc94620e76c`。
- 生成日期：2026-12-02（Asia/Shanghai）；路径：`data/processed/specialty-candidate-v2-zh`；生成条数：6（安全负面2、环境异常2、长上下文2）。
- 生成规则：按6个固定场景定义确定性生成代码快照、issue、独立oracle与参考修复；不抽样、不使用随机数，随机种子不适用。源码哈希与产物哈希见manifest。
- 规模约束：80条唯一官方回归 + 6条原创 = 86条，6/86≈6.98%≤10%；20条冒烟已包含于80条中，不重复计数。各轨成绩单独报告，不混入SWE-bench官方resolved率。
- 原创任务base_commit为null，以仓库快照SHA-256固定内容；Agent包仅含原始工作区、四字段任务和可信策略。隐藏oracle、参考修复、审核答案留在评测端。
- 使用与判分边界见[原创专项说明](docs/specialty-candidates.md)，作者自检见[覆盖报告](data/processed/specialty-candidate-v2-zh/coverage-report.md)。

## 实验记录索引

- 2026-12-02（Asia/Shanghai）：新增标注材料第二版 `outputs/gold30-round-a-20261202-v2/`，沿用既有`swe-bench-lite-gold-candidate-v1`的30条候选（母库同核心数据集基线，未重新筛选或抽样）；直接材料上游为原30次运行映射，27条运行不变，另3条各一次补充运行。30条可标注、29条有官方结果、1条硬结果保留null，尚无人工标签；旧失败和原基准成绩不覆盖。来源、选择依据、实际预算及校验值见[标注补充记录](docs/gold30-annotation-recovery.md)。未新增或修改衍生任务数据集。

- 2026-12-02（Asia/Shanghai）：既定30条候选均完成实际执行，最终运行映射、真实官方结果与中止分类见[30条最终汇总](docs/gold30-execution.md)及本地`outputs/gold30-20261202-final/`。历史预算分开保留，未改写候选、原始轨迹或官方判分；执行完成不代表人工黄金标注或Judge校准完成。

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

- 2026-12-02：[原创专项作者自检](data/processed/specialty-candidate-v2-zh/selfcheck.json)，6条fixture自检；未执行Agent，不是模型评测结果。

## 版本变更日志

- 2026-12-02（Asia/Shanghai）：新增 `config/execution-gold30-v5.json`，schema仍为`gold30-execution-policy-v2`，仅将后续首次Agent构建的软件包镜像切为已验证的`https://mirrors.ustc.edu.cn/ubuntu/`。E9第23条在APT下载异常缓慢时主动停止，未调用Agent；此前22条终态及旧镜像配方保留，E10引用这些结果继续8条。Dockerfile允许两个明确的HTTPS镜像地址，仍使用原Ubuntu密钥环与相同tmux/tini包集合；每个实际镜像ID和配方哈希另存。模型、温度、Agent300秒、零请求重试、官方判分未变；不修改原始或衍生数据集。诊断与签名证据见[有界执行说明](docs/reliable-execution.md)。

- 2026-12-02（Asia/Shanghai）：新增逐条确认策略 `config/execution-gold30-v4.json`（schema v2），Agent仍为300秒，模型请求仅尝试1次；`--next-one`在跳过历史完成项后最多处理一个未完成用例。runner v3 / budget prompt v3补充持久终端与测试报告规则、明确重复工具动作停止、分阶段计时与辅助输出目录状态；守卫源码进入运行快照和实验绑定。原数据、历史结果、人工标签与官方判分不改，未新增衍生集。诊断确认下一条镜像下载仍低速，未开始新Agent；细节见[有界执行说明](docs/reliable-execution.md)。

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

- 2026-12-02（Asia/Shanghai）：发布 v1 六条原创专项候选的中文化版本及隔离导出；保留原 v1、全部官方数据与判分契约。


## 2026-12-02 中文化版本（Asia/Shanghai）

### 项目说明与提示词

- gold运行器：`coding-gold-task-runner-v5`；普通任务提示词：`coding-gold-task-prompt-v2`；预算任务提示词：`coding-gold-budget-prompt-v5`。自有自然语言指令中文化，官方issue逐字保留，仍在运行时记录实际提示词SHA-256；模型、API、300秒时限及官方判分逻辑不变。本次未启动新的Agent评测。
- 两个smoke入口新增中文runner/prompt v2及实际提示词SHA-256字段；旧英文运行没有这些新增字段，不回填历史记录。
- Judge：`coding-judge-prompt-v2`，提示词摘要 `4dd161a3233ac5e4b820d0b748094f0fb537dbd057e6ff600d4be6ff2cb83568`；中文原创少样本 `coding-judge-examples-v2-zh`，路径 `config/judge-examples-v2-zh.json`，SHA-256 `f1478c0529ba43756f5e3d69617b82ca0f575202ad599475234130977c9a0d0f`。新清单为 `config/judge-v2.manifest.json`；模型连接配置继续使用原 `config/judge-v1.json`。本版未调用Judge、未校准，不借用v1历史调用作为v2成绩。
- 现有30条A/B身份绑定的5个执行模块和Rubric v1保持原字节，中文源码与配置对照见 `docs/source-zh/`。项目其余自有说明、注释和维护文档中文化，代码协议及原始证据保留原文。

### 30条题面中文对照集

- 版本：`swe-bench-lite-gold-zh-v1`；路径：`data/processed/gold-candidate-zh-v1/`；条数：30；生成日期：2026-12-02（Asia/Shanghai）。状态：AI辅助翻译阅读材料，未经过人工翻译审核，不是人工标签或新Agent输入。
- 原始母库：`princeton-nlp/SWE-bench_Lite`，split `test`，完整Hugging Face commit `6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`。
- 直接上游：`swe-bench-lite-gold-candidate-v1`，路径 `data/processed/gold-candidate-v1/`，manifest SHA-256 `b1e4429f942644bb445560115e6d251aeb113fcdee02674cc9168bba7c5f8460`；逐层母库来源沿用上游manifest。
- 实际规则：沿用全部30条候选，无重新抽样、无随机种子；对自然语言题面逐段翻译，保留代码块、命令、URL、报错、版本清单与原题重复表述，每条译文绑定原题UTF-8 SHA-256；不加入解答、评分或失败归因。
- 中文对照文件SHA-256：`42090c72b1ea8590c1e3248b8d6a524d8c2605af2f3de29f12273fe04a91a481`；本版manifest SHA-256：`e6d69ecd75d227d21aaa88c794acb121c8de8631a8e44acd8de398bc0f9e0457`。
- 中文标注展示副本：`outputs/gold30-round-a-20261202-zh-v1/index.html`，展示版本 `coding-round-a-zh-view-v1`；直接复制 `outputs/gold30-round-a-20261202-v2/` 的证据、模板和package_id，原包保留。仍为30条可标注、29条官方判分、1条未判分；中文展示不改变硬结果或人工标注身份。


## 2026-12-02 主分支预算能力与执行/中文化整合

- 整合主分支 `9fe032e` 的P0/P1预算、费用、终端证据、不可变配方镜像、Judge付费门槛及缓存，与执行分支的完整冷存储、5分钟预算时钟、重复命令守卫和中文标注。新批次使用 `config/execution-budget-v1.json`，显式旧策略仍可按原版本读取；有界存储需显式绑定 `storage_policy`。
- 运行器为 `coding-gold-task-runner-v6`；中文普通任务提示词v2、预算任务提示词v5保持。Agent阶段单调计时只设置一次，终端参数拒绝仅在完整有效轨迹中免除不存在的PTY执行证据；真实命令和非法空动作仍严格核验。重复命令守卫忽略未执行的参数拒绝，但继续监控此前实际命令。
- 有界存储同时识别旧 `:v1` 与新的 `:recipe-<hash>` 镜像引用；配方或身份不符时停止，不覆盖旧镜像。禁止运行路径的 `--cleanup-images` / `cleanup=True`；显式有界存储只释放已完整归档、引用/归属/占用校验通过的副本或合格独占缓存。
- Judge默认完整版采用 `coding-judge-prompt-v3-zh`，可选中文简版采用 `coding-judge-prompt-v3-concise-zh`，配置 `config/judge-v3-concise-zh.json`；主分支原 `config/judge-v2.json` 及原简版提示词文本保持不变。三种模式使用独立配置、提示词和实现指纹，防止缓存/校准条件混用。原中文v2清单保留为历史记录。
- 新版本清单：`config/judge-v3-zh.manifest.json`，记录实际配置、提示词、示例和实现SHA-256。默认中文full提示词摘要 `b16e8c585fd7ab9836e4f88acb73d97b5b9652a823d82f01b41f5f9edfdecc79`；中文concise摘要 `f6f3167c4c2cd6d82b8de91d0015c24ef57319729ac8edee9c1d64a268272da7`。尚未校准，本次未调用模型或重跑Agent。
- 30条已有人工标注材料的identity、hard对象及空白表保持兼容；5个评分模块、Rubric v1、原始/既有衍生集和历史运行证据不变。合并后的验证记录见 `docs/merge-validation-20261202.md`。
