# 运行预算与 Judge 对照

新 Agent 实验使用 `config/execution-budget-v1.json`。默认 Judge 仍使用 v1。v2 是可选候选，现有验证覆盖请求大小、证据、解析和记账。v2 在同一批真实请求上的评分质量、端到端延迟及实际费用仍待测量。

## 先运行一条

在项目根目录执行。下例使用已准备的固定 30 条 registry 和本机 Docker profile，`EXP` 指向新的实验目录。首次使用 `--limit 1`，只尝试排序后的首条。确认镜像、清理、用量及官方结果均可解释后，才在相同实验条件下扩大范围。遇到 `needs_investigation` 应先检查原产物。

```bash
BASE=outputs/gold30-20261201-execution-v4
EXP=outputs/resource-budget-smoke-01
.venv/bin/python -m harness.batch_run \
  --registry "$BASE/registry.json" --agent-environment "$BASE/agent-environment.json" \
  --execution-policy config/execution-budget-v1.json --model flash \
  --output "$EXP" --limit 1
.venv/bin/python -m harness.cost_report --experiment "$EXP"
```

Agent 单条限时 300 秒，最多 60 次迭代，每次输出最多 4096 tokens。SDK 重试为 0。relay 对同一模型请求至多尝试 3 次，共享 115 秒。累计 1,000,000 tokens 包含缓存输入。每次 HTTP 尝试前预留完整请求的 UTF-8 字节及消息封装估计，再加输出上限。有完整可信回执时结算实耗，用量未知保留预留量，超过预留时停止后续调用。服务端计费由实际回执或账单确认。

批量 Agent 的 `--limit` 接受非负整数。设为 0 会记录批次状态，本次选择的执行条数为零。

镜像准备与官方判分分别限时 600 秒。每条在干净的容器内运行，任务只经固定 relay 访问模型。外部依赖应放在镜像准备阶段。保留已校验镜像与构建缓存，仅清理核验后的本任务容器。历史运行另按原条件列示。有关准备清单与容量门槛，见[镜像生命周期](image-lifecycle-policy.md)。

## 判读终端证据

每个发往模型的终端结果上限为 4096 个 UTF-8 字节。每个 pane 最多保存 524288 字节，单条最多 32 个 pane、1024 个动作关联。原生 `events.jsonl`、`terminal-source.json` 及 pane 文件记录源轨迹和可保留的合并 PTY 输出。多个动作可共用一个 pane。溢出、未确认的截获边界、缺失关联和脱敏均应结合来源记录解释。

`terminal-views.jsonl` 按 tool call ID 与实际获准外发的内容摘要记录文本或有序文本块。此记录能证明本机接受了该次发送，服务端接收状态另看传输回执。Judge 使用这些可见内容及来源状态。原始归档中间段不能证明 Agent 看到过该段。

## 两种 Judge 条件

| 条件 | 输入与输出预算 | 证据处理 |
| --- | --- | --- |
| 默认 `config/judge-v1.json` | 3 个合成示例，8192 输出 tokens | 保留既有可见事件投影 |
| 自选 `config/judge-v2.json` | 无示例，4096 输出 tokens | 每项理由一句，证据足够时每维引用一个真实事件 |

两者均使用完整 Rubric、四维状态/整数分、证据引用与归因规则，沿用相同模型、温度 0、120 秒超时和零重试。输入上限 240000 字节，响应上限 1048576 字节。稳定前缀、会话 ID 及上游实报的缓存字段可用于观察服务端缓存表现。可见 JSON 的长度不能预测模型内部推理占用。含 `length` 在内的非 `stop` 响应保留可用的可见文本与用量，转入复核。

v2 对单个超过 8192 UTF-8 字节的原生观察文本块各取最多 4096 字节的首尾，保留完整 Unicode 码点。省略记录含版本、事件 ID、原始 JSON 指针、源长度、SHA-256 及半开字节区间。事件顺序、动作与观察关联保持可查。主动节选、已有截断、缺失或未知证据进入 `needs_review`，综合分留空。包含可验证部分的评审可保留。整条请求仍超限时记录原因、输入字节数与已有缺口。

## 先离线准备，再对照

下例沿用已有 run，输出路径每次须为新目录。只准备请求与回放均不调用模型或重跑 Agent。

```bash
CASE=scikit-learn__scikit-learn-15535
RUN=outputs/gold30-20261201-execution-v3/runs/$CASE
.venv/bin/python -m harness.grading.judge.judge_run prepare "$RUN" \
  --config config/judge-v2.json --output outputs/judge/smoke-prepared-v2
.venv/bin/python -m harness.grading.judge.judge_compare "$RUN" \
  --output outputs/judge/compare-prepared
```

`config/judge-comparison-v1.json` 固定串行执行，默认至多 3 条既有运行、两个条件合计最多 3 个可能付费的单元、总预留上限 500000 tokens。`--max-cases` 有效范围 1–3，`--max-total-tokens` 必须为正整数。每条只选一个唯一实例的 run。每个单元以 `实例ID/v1` 或 `实例ID/v2` 标识，默认只准备。只有 `--live` 显式选中的单元可在未命中缓存时发起一次付费请求。第二对完整实时请求会超出 3 个名额。已取得同条件回答时可对其中一项使用 `--replay`，其余单元继续离线。

```bash
# 单元与原始结果目录或其中的 response.json 一一对应
.venv/bin/python -m harness.grading.judge.judge_compare "$RUN" \
  --replay "$CASE/v1" outputs/judge/previous-v1-result \
  --output outputs/judge/compare-replayed

# 仅在已检查离线产物并决定支付本次诊断后执行
.venv/bin/python -m harness.grading.judge.judge_compare "$RUN" \
  --live "$CASE/v1" --live "$CASE/v2" --max-cases 1 --max-total-tokens 150000 \
  --cache-dir .cache/judge-v2 --output outputs/judge/compare-diagnostic
```

`plan.json` 保存条件、各项上限、准备清单及证据摘要、请求键、实际传输体哈希和各单元预留。正式发送前复核来源和总预算。每条已经发送的请求都占用其名额，包括超时与截断。实报 token 超出预留时停止其余实时单元。命中缓存时重新解析原始可见回答，无新付费尝试。

`comparison.json` 保留所有计划样本及单元、真实尝试、传输时间、状态、失败和得分差。仅两个条件都有有效数值的受绑定回答才计算逐维差值。原结果包的来源、条件和请求需要与本次准备一致。单独提供的无来源 JSON 标为 `parser_exercise`，仅验证解析。v1 仍支持旧格式裸评审，v2 评分要求显式 `stop`。诊断、回放与缓存命中均不能取得人工校准资格。

## 付费入口与记账

`judge_run run` 和 `judge_batch` 默认 `--purpose candidate`，仅限固定 30 条候选，每条至多一个条件。`--fresh-candidate` 可为选中候选重新发起独立试验。范围外单条可显式用 `--purpose diagnostic`。校准后的试用使用 `--purpose pilot --calibration <校准目录>`。诊断与试用每次操作各最多 3 个可能付费的单元。试用前会复验同条件 30 条人工配对、每维至少 20 个数值对、可定义的 ordinal Alpha 和每维至少 85% 完全一致率。当前没有已证实达到上述门槛的真实人工校准结果。

试用会逐条核对返回的实际模型标识，包括缓存命中。该标识可以是校准时已验证的服务端别名。发生漂移时保留可见回答和已知费用，将该条送复核，并关闭本次试用剩余的付费名额。

默认缓存路径为 `.cache/judge-v2`，缓存键绑定实际请求、任务、轨迹、硬判分、终端来源及 Judge 条件。其 `attempts/` 是**长期记账证据**。每次发起传输前落盘，未发布最终结果或进程中断也可能产生费用。维护可复用响应时应保留账本。可将 `--cache-dir` 指向独立实验目录以隔离统计范围。批次启动时会解析实际缓存路径，并检查它与最终输出、各输入运行及校准来源目录之间的包含关系。缓存与这些目录需要分开放置。

```bash
.venv/bin/python -m harness.cost_report --run "$RUN"
.venv/bin/python -m harness.cost_report --experiment "$EXP"
.venv/bin/python -m harness.cost_report \
  --judge outputs/judge/compare-diagnostic/results/"$CASE"/v1 \
  --judge outputs/judge/compare-diagnostic/results/"$CASE"/v2 \
  --judge-attempts .cache/judge-v2/attempts
```

以上参数可重复使用。`--judge-attempts` 可指定单个账本文件，传目录时会读取整个目录历史。对照报告只纳入本次操作的结果与对应尝试，同一 attempt ID 去重。Agent 与 Judge 按各自条件分别汇总，包含失败和重试。Cost-of-Pass 以同条件所有实际尝试的可核验费用除以不同的官方 resolved 实例数。零通过、费用不全时结果为 null。缓存命中仅作复用引用。配额、估算价、实报费用分别列示，输入缓存与推理 tokens 属于已有分类，不能再次加入总量。

未完成的 Agent 运行从 `usage-attempts.jsonl` 逐条复核预留和结算。已确认费用列在 `known_subtotals`，观测到的尝试与重试分别列在 `attempts_lower_bound` 和 `retry_attempts_lower_bound`。账本缺失、读取失败或尾部异常会记录在该运行的 `usage.journal` 中，完整计数、总费用和该组 Cost-of-Pass 保持未知。同一执行的归档副本经核对后只计费一次，副本证据冲突时报告会报错。

单独使用 `--judge` 时，报告按 Judge 清单中绑定的 SHA-256 校验源 `run.json`。旧结果缺少来源绑定时标为 `legacy_unverified`，按原记录身份单列，其 Agent 条件留空。
