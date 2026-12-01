# SWE-bench 单条任务流程

> 本文保留历史实验与旧模块名称。当前入口见 [结构迁移说明](harness-layout-migration.md)；旧实验基线不可用新布局直接续写。

本项目首版联调集是 `data/processed/smoke-v1/` 的两条确定性白名单记录，先运行 `sympy__sympy-20590`，保留 `django__django-11099` 作为第二条。SymPy 是 [SWE-bench 官方安装示例](https://github.com/SWE-bench/SWE-bench)；这不是官方难度标签，也不用于推断全集分数。

## 本次固定运行环境

以下值属于本条任务与本机联调，不作为其他实例的通用镜像基线。全局工具和模型版本见 [VERSION.md](../VERSION.md)。

| 项目 | 固定值 |
| --- | --- |
| 首条任务 | `sympy__sympy-20590` |
| 仓库基线 commit | `cffd4e0f86fefd4802349a9f9b19ed70934ea354` |
| 官方实例镜像 | `docker.io/swebench/sweb.eval.x86_64.sympy_1776_sympy-20590` |
| 官方实例镜像 digest | `sha256:3a282752833ce34730ee0621e22033501c993f45742775ca57f04c9ff27178a0` |
| 平台 | `linux/amd64`；本机通过 Docker Desktop 兼容执行 |
| Agent Server AMD64 manifest | `sha256:a0b0038a7ecd4d3f0fb8b5e4dcacaf1c0a01e53db5a7393290db19c1466756cb`，属于上文固定的多平台镜像 |
| Agent Server 可执行文件 SHA-256 | `97abaae95836b496831aa216d39dd10ded0146c47071674fa2536e95417b7ecd`；来源链见 `config/swebench-agent-binary.json` |
| 最终运行实际Agent镜像ID | `sha256:21ccbf4d469c629e0a2656348d8dab7b86f803000e957984e4eef1fcb6764ace` |

配置与来源记录见 `config/swebench.runtime.json`、`config/swebench-agent-binary.json` 及下述运行目录。

## 本次实际结果（2026-11-29）

最终完整运行：`20261129T004338-ae6853d2`。OpenHands 1.64.1 + OpenCode Go `openai/deepseek-v4.1-flash` 正常结束，官方 `swebench==4.1.0` 报告 **resolved=true**：FAIL_TO_PASS 1/1、PASS_TO_PASS 21/21。

模型只修改了 `sympy/core/_print_helpers.py` 和 `sympy/core/tests/test_symbol.py`：为 `Printable` 增加空 `__slots__`，并补充 Symbol 不带 `__dict__` 的回归断言。原始 diff 共 **933 字节**，没有人工修改模型补丁，也没有使用参考代码补丁。

| 产物 | 路径 |
| --- | --- |
| 原生事件流 | [events.jsonl](../outputs/swebench/20261129T004338-ae6853d2/events.jsonl) |
| 实际事件字段示例 | [trajectory-example.json](../outputs/swebench/20261129T004338-ae6853d2/trajectory-example.json) |
| 轨迹统计 | [analysis.json](../outputs/swebench/20261129T004338-ae6853d2/analysis.json) |
| 模型原始补丁 | [patch.diff](../outputs/swebench/20261129T004338-ae6853d2/patch.diff) |
| 执行元数据 | [run.json](../outputs/swebench/20261129T004338-ae6853d2/run.json) |
| 官方实例报告 | [report.json](../outputs/swebench/20261129T004338-ae6853d2/grading/logs/run_evaluation/20261129T004338-ae6853d2/openhands-1.64.1-flash/sympy__sympy-20590/report.json) |
| 官方实际测试脚本 | [eval.sh](../outputs/swebench/20261129T004338-ae6853d2/grading/logs/run_evaluation/20261129T004338-ae6853d2/openhands-1.64.1-flash/sympy__sympy-20590/eval.sh) |
| 官方测试日志 | [test_output.txt](../outputs/swebench/20261129T004338-ae6853d2/grading/logs/run_evaluation/20261129T004338-ae6853d2/openhands-1.64.1-flash/sympy__sympy-20590/test_output.txt) |

本次保留了三次联调记录，不计算 pass@1 或基准成功率：

| run_id | 迭代上限 | Agent / 判分结果 | 说明 |
| --- | --- | --- | --- |
| `20261129T002859-3ef2fc29` | 30 | finished / resolved=true | SDK 相对运行目录落入仓库，补丁混入 85 个运行文件；原始补丁和报告保留 |
| `20261129T003509-081ab3ab` | 30 | MaxIterationsReached / 未判分 | 目录隔离已修正；预算耗尽，保留完整错误轨迹，未导出补丁 |
| `20261129T004338-ae6853d2` | 60 | finished / resolved=true | 最终干净运行，2 个文件、933 字节；执行及清理约 315.5 秒 |

当前配置采用 60 次迭代、20 分钟执行上限、每次响应最多 4096 个输出 token、请求重试 0 次。历史配置和关键执行源码快照保存在对应运行的 `repro/` 中。Django 用例已入选但本次没有执行。

## 复现命令

在项目根目录运行。数据已生成时不要重跑 `harness.prepare_smoke`；该命令会拒绝覆盖已有衍生集。

```bash
# 独立于 OpenHands 的官方判分环境
.venv-openhands/bin/python -m venv .venv-swebench
.venv-swebench/bin/python -m pip install -r requirements-swebench.lock.txt

# 官方实例镜像和 Agent Server 均固定 digest
docker pull --platform linux/amd64 docker.io/swebench/sweb.eval.x86_64.sympy_1776_sympy-20590:latest@sha256:3a282752833ce34730ee0621e22033501c993f45742775ca57f04c9ff27178a0
docker pull --platform linux/amd64 ghcr.io/openhands/agent-server@sha256:a0b0038a7ecd4d3f0fb8b5e4dcacaf1c0a01e53db5a7393290db19c1466756cb
docker build --platform linux/amd64 -t coding-agent-eval/openhands-sympy-20590:smoke-v1 docker/swebench-agent

# 读取本地密钥文件，执行模型；输出目录由命令打印
.venv-openhands/bin/python -m harness.run_swebench --model flash

# 将 RUN_DIR 替换为刚才的输出目录
.venv-swebench/bin/python -m harness.grade_swebench RUN_DIR
```

模型调用不保证逐 token 可重复；这里固定数据、代码、镜像及执行参数，并保留每次真实输出，使结果可审计、流程可重跑。不要把修改过的 predictions 放回旧目录重判：官方有按 run_id 缓存结果的行为，本项目要求新的判分目录。

本次首次下载遇到 Docker 拉取连接 EOF，使用按同一 digest 校验的 OCI 内容进行本地导入；OpenHands 则仅提取固定 AMD64 镜像中的服务文件，使用 Docker 的 `--build-context agent=.cache/agent-binary-context` 提供给相同 Dockerfile。`config/swebench-agent-binary.json` 记录原镜像 manifest、镜像层 digest 和二进制 SHA-256；Dockerfile 与运行前检查都会验证该文件哈希。正常网络下直接使用上面的完整镜像构建命令即可取得相同服务文件。[Docker 命名构建上下文说明](https://docs.docker.com/reference/cli/docker/buildx/build/#build-context)

## 数据与执行边界

`evaluation.jsonl` 保留两条原始完整记录，供宿主机官方判分使用。`agent-inputs.jsonl` 只包含 ID、仓库、基线 commit 和 issue。参考 patch、官方 test_patch、hints、FAIL_TO_PASS / PASS_TO_PASS 不进入模型提示词，也不挂载进 Agent 容器。

Agent 容器来自官方任务镜像，加入固定发布镜像中的 `/usr/local/bin/openhands-agent-server` 可执行文件。开始前检出指定基线、清理工作树、移除远端和其他 Git refs/reflogs，并检查 HEAD 与基线一致。模型在 `/testbed` 修改代码；结束后以 `git diff --binary <base_commit>` 导出原样补丁，包含新增文件，不人工替换成参考答案。

服务进程工作目录是 `/`，SDK 相对持久化目录解析为 `/workspace`；Agent 工具工作目录仍是 `/testbed`。创建会话后再次检查仓库干净，防止运行文件进入代码补丁。官方原始镜像 HEAD 是权限调整提交 `5efaed257c694e4452b4c8361aae1cd9cdefd6d1`；已逐路径核对 blob 内容与数据集 base_commit 一致，Agent 侧仍显式检出数据集指定的 commit。

官方判分使用另一只干净的原始实例容器。Agent 的“finished”、补丁成功导出、官方“resolved”是三个不同状态；只有官方报告决定是否修复成功。

## 结构化轨迹

`events.jsonl` 每行是 SDK 回调事件的原生 `event.model_dump(mode="json")`，保留 `kind`、`id`、`timestamp`、`source`、`parent_id` 及事件特有字段，仅对密钥脱敏。

| 事件 | 主要内容 | 分析用途 |
| --- | --- | --- |
| `SystemPromptEvent` / `MessageEvent` | 系统上下文、用户 issue、Agent 消息 | 记录实际输入和最终答复 |
| `ActionEvent` | `tool_name`、`tool_call_id`、`action`、`llm_response_id` | 命令、编辑动作及同一次模型响应的工具调用 |
| `ObservationEvent` | `tool_name`、`tool_call_id`、`action_id`、`observation` | 工具输出、退出码、错误；以 `action_id` 关联动作 |
| `ConversationStateUpdateEvent` | 状态更新 | 观察执行状态及可用统计信息；不等同于一个工具调用 |

原生事件可能包含 Agent 的解释、推理字段和工具输出；下游不应假定每行都是模型轮次，或以字符串匹配工具日志代替读取结构化字段。以事件 ID、action_id 和 tool_call_id 关联，另行计算动作次数、测试次数、错误恢复过程。

最终运行共有 **94 条事件**：35 条状态更新、1 条系统提示、2 条消息、28 条动作、28 条观察。动作中有 26 次 terminal、2 次 file_editor；所有 observation 都能通过 `action_id` 找到原动作，没有重复事件 ID 或缺失观察。`trajectory-example.json` 保存实际 ID 和字段示例，省略了观察文本以便阅读；`events.jsonl` 保留原生完整事件。

状态更新采用 `key` / `value`，其中 `stats.usage_to_metrics.default.accumulated_token_usage` 是累计统计。本次最终值为 prompt_tokens=432443、completion_tokens=7552、cache_read_tokens=404736、reasoning_tokens=3020；不要把每条状态更新的累计值再次相加，也不要把缓存/推理字段未经定义核对就重复加进总量。SDK 报告 accumulated_cost=0.0，不足以证明实际费用为零。本项目使用固定 LiteLLM 包内的 cost map，实际 Go 用量以服务商为准。

工具返回的 `full_output_save_dir` 指向容器内运行文件，容器清理后不再可用。本版保留原生事件中返回给 Agent 的内容，不额外归档容器内所有长输出文件。后续做完整审计存储时，应在清理前导出这些文件。事件时间戳本次来自 UTC 容器，`run.json` 的运行时间使用带偏移的 Asia/Shanghai 时间。

预算耗尽的样例在第二次运行中：`ConversationErrorEvent.code="MaxIterationsReached"`，`classification.kind="agent_action"`，随后执行状态为 `error`。它与 Docker/HTTP 故障、官方测试未修复是不同情况；本版对异常运行保留事件并清理容器，暂不导出部分补丁。

## 官方判分逻辑

固定的 [v4.1.0 run_evaluation.py](https://github.com/SWE-bench/SWE-bench/blob/v4.1.0/swebench/harness/run_evaluation.py) 读取标准预测字段：`instance_id`、`model_name_or_path`、`model_patch`。本项目包装器只做版本/数据/补丁校验、镜像别名和命令调用，不替换官方评分函数。

1. 在干净官方镜像中应用模型 diff。官方依次尝试 `git apply --verbose`、`git apply --verbose --reject` 和 `patch --batch --fuzz=5 -p1 -i`；应用失败会记录错误。
2. [测试脚本生成器](https://github.com/SWE-bench/SWE-bench/blob/v4.1.0/swebench/harness/test_spec/python.py) 将官方 test_patch 涉及的测试文件恢复到基线，再应用该测试补丁，按仓库/版本规定的命令运行测试。模型自己改动这些测试不能替代官方测试。
3. [日志解析和判分](https://github.com/SWE-bench/SWE-bench/blob/v4.1.0/swebench/harness/grading.py) 将日志解析为测试状态。对本条 SymPy 用例，FAIL_TO_PASS 的 1 个测试 `test_immutable` 必须通过，同时 PASS_TO_PASS 的 21 个原有测试必须保持通过，才能 `resolved: true`。缺失测试不能当作通过；此版本将 PASSED / XFAIL 视为通过。
4. `report.json` 保存 resolved 和逐测试 success/failure；`test_output.txt` 是测试证据，`eval.sh` 是实际执行脚本，`run_instance.log` 记录补丁应用和容器过程。CLI 退出码 0 本身不足以证明任务 resolved，包装器还检查实例报告和测试状态是否存在。

官方判分比较的是测试行为，不是 diff 与参考 patch 的相似度。首次联调只有一条任务，不构成通过率估计。

本次实际命令是 `PYTHONWARNINGS='ignore::UserWarning,ignore::SyntaxWarning' bin/test -C --verbose sympy/core/tests/test_basic.py`。日志中 **23 项测试通过**，而评分清单是 **1 项 FAIL_TO_PASS + 21 项 PASS_TO_PASS**；执行测试数量和评分目标数量并不必然相同。SymPy 专用解析器将 `ok`、`F`、`E` 转成对应测试状态，评分再按清单判断。

另外，Agent 自检多次使用 `... | tail`，这类命令的终端退出码可能来自 tail，不能单看 `exit_code=0` 就判定测试全部成功。本次扩大到 codegen 的自检确实遇到 setuptools 编译器查找相关 DeprecationWarning 异常；这些信息保留在轨迹中，与官方指定测试的通过结果分开记录。第一次混入运行文件的补丁仍被官方判为 resolved，也说明补丁范围、运行完整性和官方评分需要分别检查。

## 产物目录

```text
outputs/swebench/<run_id>/
├── issue.md                 # 实际任务提示词
├── preflight.json           # Git 基线及 Python 环境检查
├── events.jsonl             # SDK 原生事件流，密钥脱敏
├── patch.diff               # 模型工作树补丁
├── predictions.jsonl        # 官方预测输入格式
├── run.json                 # 配置、版本、image ID、状态、计数
└── grading/
    ├── invocation.json      # 官方命令、版本、代码哈希、结果
    ├── cli.log
    └── logs/run_evaluation/… # report.json / eval.sh / test_output.txt 等
```

`outputs/` 被 Git 忽略；如需跨机器归档，应保存完整运行目录，并保留固定镜像或其可拉取 digest。
