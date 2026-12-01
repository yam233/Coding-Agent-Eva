# P0/P1 验证记录

日期：2026-12-02（Asia/Shanghai）。实现位于独立分支 `codex/eval-budget-p0-p1`，基于 `1863083`。使用方法见[运行预算与 Judge 对照](resource-budget.md)，策略记录见 [VERSION](../VERSION.md)。本次没有修改数据集，也没有生成新的人工黄金标签。

## 自动化验证

最终集成代码 `ac3bfe2` 的完整测试结果如下。两组测试有重叠，不能相加为独立用例总数。

| 环境 | 命令范围 | 结果 |
| --- | --- | --- |
| `.venv` | `unittest discover -s tests -v` | 441 项：404 通过，37 项因缺少 SDK 依赖跳过；退出码 0 |
| `.venv-openhands` | `test_model_relay test_run_gold_task test_terminal_policy test_usage test_cost_report` | 92 项全部通过，无跳过；覆盖上组全部跳过的模块；退出码 0 |

```bash
OPENHANDS_SUPPRESS_BANNER=1 LITELLM_LOCAL_MODEL_COST_MAP=True \
  .venv/bin/python -m unittest discover -s tests -v
OPENHANDS_SUPPRESS_BANNER=1 LITELLM_LOCAL_MODEL_COST_MAP=True PYTHONPATH=tests \
  .venv-openhands/bin/python -m unittest -v \
  test_model_relay test_run_gold_task test_terminal_policy test_usage test_cost_report
```

固定 SDK 环境有已有的字段弃用、LiteLLM 事件循环弃用和测试模型价格表缺失提示；未出现资源泄漏警告。没有因价格缺失而将实际费用填为零。

随后在 `aef2075` 只修正成本报告的归档副本处理，并补充使用真实官方判分器的回归测试。执行下列覆盖测试，27 项全部通过、无跳过、退出码 0。同一执行的原件与相同副本合并计费，采用已提供原目录的可验证判分；单独提供迁移副本不授予官方通过数，实际证据差异仍报错。正式判分器及历史数据未变。

```bash
PYTHONPATH=tests .venv/bin/python -m unittest -v test_cost_report test_hard_grade
```

全分支复审所列问题均已关闭，最后一次限定范围复审确认 `aef2075` 的归档修复可合并，未发现新增问题。后续提交仅补充文档和完成计划状态。

测试覆盖镜像复用身份、预算预留与并发准入、重试与未知回执、终端输出和脱敏、容器清理、Judge 缓存及校准边界、付费后失败的费用记录，以及中断运行的已知费用下界。完整分支复审后的修复还覆盖：

- Judge 在发请求前拒绝缓存路径与输入、输出及校准来源重叠。
- 试用逐条验证实际返回模型与校准一致，漂移保留费用并停止后续付费准入。
- 独立 Judge 报告复验源 `run.json`，旧无绑定结果明确标为未验证。
- 负数批次上限在执行前报错，零上限不选取任务。

## 无模型 Docker 验证

使用本机已有固定 Agent Server 镜像，只读挂载本次确切扩展源码。镜像 ID 为 `sha256:3ffa5921f2491d1172431e9df2aa6345855bd1f4c51d4ee687bd9588d89b262e`。这验证了固定二进制与运行时扩展的结合，未验证新发布镜像的完整构建过程。

| 场景 | 实际结果 |
| --- | --- |
| 存储限额内的长输出 | 40,632 字节源输出完整归档，包含中段标记 |
| 超过存储限额 | 观测 540,562 字节，保存 524,288 字节，明确记录省略 16,274 字节 |
| 发往模型的终端内容 | 4,095 UTF-8 字节，满足 4,096 字节上限，保留首尾 |
| 网络边界 | 无默认外网路由，直接访问外网和宿主机数字 IP 代理被拒绝 |
| 活跃命令中断 | 标记证据不完整，验证该探针自有容器及网络均已移除 |

探针不调用付费模型，不拉取或重建镜像，不执行全局 Docker 清理。原始 PTY、原生 SDK 事件及实际外发消息分别留证。

## 真实历史轨迹的离线准备

从原有输出只读选取 `scikit-learn__scikit-learn-15535` 与 `django__django-14155`，对 v1/v2 共四个单元离线准备。结果为零付费请求、零有效数值配对、`calibrated=false`。

短轨迹的 v1/v2 请求体分别为 65,669 / 43,817 字节；这只证明该轨迹的请求体缩小约 33%，不能推出评分质量、延迟或账单下降。长轨迹在两个条件下均因输入尺寸进入复核。历史绝对路径绑定造成的跨目录官方验证限制保持原样，没有重写历史产物或放宽官方验证。

## 证据与实施选择

本机证据保存在本工作树的 `outputs/resource-budget-validation-20261202/`，该目录按项目规则不纳入 Git：`logs/` 为测试日志，`docker-probe/` 为探针证据，`archive-prepared/` 为离线对照，`reviews/` 为实现和复审记录。

集成测试日志 SHA-256：

- 基础环境：`4417e914fd08a4bfac9bb72ac01eddbff03d0ba241c47798047612bc80828adf`
- 固定 SDK：`bd0d9eb9ba4333b89a219d407826a03dafed5dc79a65571b4ad5d99fe3f4fdd5`
- 最后归档修复的覆盖测试：`559665880cb1ef08acd8c9dfe67841969984cfb5f486b4f83481bf8d138ecb52`

实施过程作出以下选择，完整记录随复审证据保留：

1. 按已批准的 P0/P1 方案连续执行，保留独立分支；没有再次要求方案确认，也没有合并或推送共享分支。若需要立即投入原工作区运行，还需先集成此分支。
2. 镜像任务同时增加启动前的实际镜像 ID 复验，避免验证标签后发生替换；代价是外部同时修改镜像时可能安全停跑。
3. 校准后的试用默认也限每次操作 3 个付费请求；扩大范围需新策略版本和匹配校准，不能直接切到全量。
4. 最终复审继续修复真实官方归档副本的成本去重问题，限定在报告层；代价是增加一次有针对性的修复与复审，不迁移历史记录。

未运行全量付费评测、真实人工校准或发布镜像重建。Judge v1 保持默认；v2 的真实质量、延迟、费用与服务商缓存命中率仍待有界实测。P2 显式 GC、跨工作树全局 Docker 协调和历史路径迁移不在本次实现范围。
