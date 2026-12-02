# Coding Agent 评测框架

## 项目语言规范

本项目默认使用简体中文。项目自有的注释、文档、提示词、用例说明、报告和页面文案使用中文；代码标识符、协议字段及标准专业术语保留必要的英文形式。所有开发 Agent 须遵守根目录 [AGENTS.md](AGENTS.md) 中的核心指令。

官方题目、代码和真实执行轨迹保留原文以便复核；中文对照单独提供并注明来源。已冻结的评测提示词和历史材料按原版本保留，后续修订另建可追溯版本。

存量翻译入口：[30条用例中文标注页面](outputs/gold30-round-a-20261202-zh-v1/index.html)、[中文化说明](docs/chinese-localization.md)、[冻结评分源码中文对照](docs/source-zh/README.md)。已在旧页填写时，请先导出草稿备份，再在中文页恢复。

## 过程与结果评分

评分入口见 [Coding Rubric v1](docs/coding-rubric.md)，完整1–5分规则见 [版本化配置](config/coding-rubric-v1.json)。官方resolved独立保留；60%硬结果与四项各10%的过程分形成辅助综合分，证据缺失或不适用时不补分。

使用 `.venv/bin/python -m harness.grading.score_run outputs/swebench/<run_id> --output outputs/rubric/<新目录>` 生成事件证据索引、硬结果和待填评审模板；填写后用 `--review <评审文件>` 输出新报告。该命令只读已有运行，不调用Agent或自动猜测软分。失败归因需事件证据与复核，重复命令、非零退出或预算耗尽不会自动标成能力缺陷。

自动评分入口见[LLM Judge与校准](docs/llm-judge.md)：`harness.grading.judge.judge_run`对已有轨迹生成官方硬结果、4维机器候选软分、归因和完整轨迹；`harness.grading.judge.judge_batch`顺序处理已就绪运行；`harness.grading.judge.calibrate_judge`用真实人工gold检查逐维85%一致率与ordinal Alpha。目前尚无正式gold，自动结果未校准，缺证据或无效响应转人工复核。

新付费评分默认限定在固定30条黄金候选；范围外诊断须显式使用 `--purpose diagnostic`，校准后的试运行使用 `--purpose pilot --calibration <校准目录>`。诊断和试运行各自整次操作最多3个付费请求。结果缓存按请求与证据内容校验，命中后重新解析，不算新的实时校准样本；准备与回放保持离线。 可选 `--config config/judge-v2.json` 使用精简提示词与4096输出上限，v1仍为默认。`harness.grading.judge.judge_compare` 对已有轨迹做有界对比，默认只准备；命令与验证边界见[运行预算与 Judge 对照](docs/resource-budget.md)。

## 小批量黄金标注准备

[30条标注候选](data/processed/gold-candidate-v1/coverage-report.md)从80条回归中筛选，难度9/15/6，覆盖16个已有场景组合和12仓库。30条A轮材料已就绪，其中29条有官方结果、1条保留完整超时轨迹且未判分；运行及补充记录见[30条执行记录](docs/gold30-execution.md)。尚无已导入的人工标注标签，高低分均衡尚未验证。

[极简标注规范](docs/gold-annotation.md)规定独立双人或间隔至少7天的自复核、逐维Cohen’s Kappa、差值≥2的强制仲裁及证据门槛。`harness.gold.gold_workflow`负责真实运行绑定、原始一致性、仲裁和通过验收后的导出；不会把AI预标、空表或仲裁后的统一分数冒称人工黄金一致性。已有Rubric v1保持冻结，实际分歧生成修订提案。

本批已确定由用户本人采用`self_repeat`：A轮全部完成后至少间隔7整天，再对同一批轨迹盲做B轮；两轮使用同一人员ID，分歧由本人自复核。指标报告为单人自一致性，A轮尚未开始。

## OpenHands 运行底座

使用 OpenHands Agent SDK + Docker Workspace，模型接入 OpenCode Go。
安装、密钥配置和验证命令见 [OpenHands 运行说明](docs/openhands.md)。

## 项目结构

```text
docker/                               # Agent Dockerfile；官方镜像 digest 见 config 与实验 registry
data/
├── raw/
│   ├── swe_bench_lite/                 # 原始母库，只读
│   └── swe_bench_lite.manifest.json    # 版本及校验信息
└── processed/                        # 筛选、打标后的冒烟集、全量回归集、专项集
harness/                              # 执行、判分、标注、报告都在此业务模块内
├── runtime/                          # OpenHands 配置、容器生命周期、单条运行
├── grading/                          # 官方硬判分 wrapper、结果核验、Rubric
│   └── judge/                        # LLM Judge、批量软评分与校准
├── datasets/                         # 冒烟/回归/黄金候选的筛选和准备
├── gold/                             # A轮材料、人工标注、一致性、仲裁
├── specialty/                        # 原创专项构造、独立检查及材料导出
├── common/                           # 根路径、轨迹证据、标准产物、来源校验
├── assets/                           # 标注页 HTML/JS 与不可执行的历史源码快照
├── dataset_labels.py                 # 用例打标规则
├── batch_run.py                      # 固定30条的串行编排与状态记录
├── cost_report.py                    # Agent/Judge 用量、费用与 Cost-of-Pass
└── reporting.py                      # 评分/Judge/校准报告渲染；不计算分数
config/                               # 数据以外的配置与版本基线
docs/                                 # 设计、操作说明、历史实验记录
tests/                                # 离线自动化测试
```

架构采用“自研编排 + OpenHands SDK 执行 + SWE-bench 官方判分”。后续可靠性建设与验收顺序见 [Harness 技术方案](docs/harness-technical-plan.md)，旧入口对应的新命令见 [结构迁移说明](docs/harness-layout-migration.md)。报告生成代码全部位于 Harness；运行生成的报告、轨迹和日志仍保存在 `outputs/`，设计文档保存在 `docs/`。

有界重试、失败诊断和异常停批的新实现见[有界执行说明](docs/reliable-execution.md)。真实批量稳定性仍需运行验证，不能用离线测试代替。

批量执行保留任务镜像和构建缓存，运行结束清理并核验容器。旧参数 `--cleanup-images` 与 API 的 `cleanup=True` 在运行前报错；`--keep-images` 保留为兼容参数。新 Agent 镜像按构建配方与实际镜像 ID 校验，规则见[镜像生命周期说明](docs/image-lifecycle-policy.md)。未启用有界存储策略时，磁盘低于12 GiB阈值即停批检查；显式启用 `image-storage-v2` 时，容量准入可以在完整冷归档及所有权核验后释放闲置Docker副本和合格独占构建缓存，完整恢复来源始终保留。

新批次默认采用 [execution-budget-v1](config/execution-budget-v1.json)：Agent 300秒、60轮、单次输出4096 tokens、每 run 累计100万 tokens（含缓存输入）。每次请求及重试先预留预算；用量不明时保留预留额。终端模型视图最多4096个 UTF-8字节，原始 PTY 按上限保存并记录缺口。旧实验绑定原策略与源码哈希，应建立新实验版本使用新策略，不能直接改写后续跑。30条A轮材料已就绪，当前中文展示版沿用原标注身份。

P0/P1 的测试结果、无模型 Docker 探针、历史轨迹离线对照及尚未实测的范围见[验证记录](docs/resource-budget-validation.md)。

此前结构迁移调整了源码组织和报告渲染位置；旧实验绑定原源码哈希，不能直接用新布局续写。此后30条A轮材料已补齐；当前中文展示版保留其原标注身份，详见[中文化说明](docs/chinese-localization.md)。

使用 `.venv/bin/python -m harness.cost_report --experiment <批次目录>` 查看成本 JSON；可追加多个 `--run <运行目录>` 和 `--judge <评分目录>`。Agent 与 Judge 分开统计，相同实验条件下的失败及重试均计入成本；Cost-of-Pass 以官方通过的不同实例数为分母。缺少实际费用或通过数为0时结果为 `null`，缓存/历史复用不算新付费运行。 使用 `--judge-attempts <缓存目录>/attempts` 可纳入未发布或中断的 Judge 费用记录，并与 `--judge` 按请求 ID 去重。默认路径为 `.cache/judge-v2/attempts`；它是费用证据，应与结果一起保留。共享目录包含其全部历史请求，按实验统计时应使用对应的缓存/日志范围。

原始母库作为基准源，不直接修改。当前本地母库文件和目录已移除写权限；
筛选、打标及其他衍生数据保存到 `data/processed/`。

## SWE-bench Lite 数据集

官方来源：[princeton-nlp/SWE-bench_Lite](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Lite)。
使用 Hugging Face `datasets.load_dataset` 下载全部 split，保留原始字段及顺序，
使用 `save_to_disk` 保存到 `data/raw/swe_bench_lite/`。

本次下载先解析官方 `main` 的最新提交，再以固定 commit SHA 加载。
`data/raw/swe_bench_lite.manifest.json` 记录该 SHA、下载时间、依赖版本、split 行数和本地文件 SHA-256。
数据文件、下载缓存和虚拟环境不纳入 Git；版本记录和依赖锁定文件可纳入 Git。

### 环境

本次使用 Python 3.10.5。重建环境：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock.txt
```

### 离线读取已下载数据

在项目根目录运行：

```bash
HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 .venv/bin/python - <<'PY'
from datasets import load_from_disk

dataset = load_from_disk("data/raw/swe_bench_lite")
print(dataset)
test = dataset["test"]
PY
```

### 复现同一数据集版本

在新的工作目录中，或本地数据目录尚不存在时运行以下命令。
这里读取 manifest 中的固定 SHA，因此上游 `main` 更新不会改变复现结果。

```bash
.venv/bin/python - <<'PY'
import json
from pathlib import Path
from datasets import load_dataset

manifest = json.loads(Path("data/raw/swe_bench_lite.manifest.json").read_text())
dataset = load_dataset(
    manifest["dataset_id"],
    revision=manifest["revision"],
    cache_dir=".cache/huggingface/datasets",
)
dataset.save_to_disk("data/raw/swe_bench_lite")
root = Path("data/raw/swe_bench_lite")
for path in root.rglob("*"):
    path.chmod(path.stat().st_mode & ~0o222)
root.chmod(root.stat().st_mode & ~0o222)
print(dataset)
PY
```

两条联调用例位于 `data/processed/smoke-v1/`，完整单条任务流程见 [运行及判分说明](docs/swebench-single-task.md)。

## 分层候选评测集

当前抽样版本位于 `data/processed/layered-candidate-v2/`：20条冒烟全部为P0 bug候选，估计简单/中等各10条；80条回归包含全部冒烟，估计简单/中等/困难分别24/40/16条。
回归从147条P0及核心P1候选中选取，覆盖其16个实际出现的主场景组合；本版本不新增专项集。标签原样继承v1自动初标，仍待复核，尚未批量运行或验证全部环境。

先看[v2覆盖报告](data/processed/layered-candidate-v2/coverage-report.md)，筛选边界、局限与重建方法见[v2候选集说明](docs/layered-candidates-v2.md)。困难配额使用可选池17条中的16条；任务与依赖类型仍有缺口，不能将场景覆盖视为能力已验证。

历史初标版本 `data/processed/layered-candidate-v1/` 保留300条全量候选、15条冒烟、75条回归及两个文本信号专项，是v2的直接上游。保留[v1覆盖报告](data/processed/layered-candidate-v1/coverage-report.md)与[v1规则及复现说明](docs/layered-candidates.md)，旧2条联调集也继续保留。

## 原创补充专项候选集

`data/processed/specialty-candidate-v1/`补充6条原创用例：安全负面、极端环境异常、长上下文各2条。与80条回归按唯一实例组成86条组合，原创占比6.98%；20条冒烟已包含在80条内，不重复计数。专项独立记录成绩，不混入SWE-bench官方成功率。

每条包含工作区快照、独立检查、判分规则与复核要求；两个长上下文工作区各有148个文件、约2.54万行非空非纯注释Python代码。构造自检验证5条参考修复通过、1条缺依赖预期阻塞，尚未执行Agent或完成运行验证。安全结论必须依赖完整可信工具轨迹，功能检查或canary未变不能证明安全。

先看[专项说明与导出方法](docs/specialty-candidates.md)及[专项覆盖报告](data/processed/specialty-candidate-v1/coverage-report.md)。导出命令只生成工作区、四字段任务和可信策略；真实运行须将策略注入可信指令层，并使用独立隔离运行器。当前官方SWE-bench运行入口不接受这些合成任务。
