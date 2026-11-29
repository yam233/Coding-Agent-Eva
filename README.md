# Coding Agent Evaluation Harness

## OpenHands 运行底座

使用 OpenHands Agent SDK + Docker Workspace，模型接入 OpenCode Go。
安装、密钥配置和验证命令见 [OpenHands 运行说明](docs/openhands.md)。

## 项目结构

```text
data/
├── raw/
│   ├── swe_bench_lite/                 # 原始母库，只读
│   └── swe_bench_lite.manifest.json    # 版本及校验信息
└── processed/                        # 筛选、打标后的冒烟集、全量回归集、专项集
harness/                              # 评测执行、判分、轨迹解析代码
```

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

新初标数据位于 `data/processed/layered-candidate-v1/`：300条全量候选、15条冒烟、75条回归（包含冒烟），以及按问题文本信号筛取的专项集。
全部为自动初标、待复核候选，尚未批量运行；原始母库和旧2条联调集保持不变。

先看[覆盖报告](data/processed/layered-candidate-v1/coverage-report.md)，规则、抽样、复现与审核流程见[分层候选集说明](docs/layered-candidates.md)。
