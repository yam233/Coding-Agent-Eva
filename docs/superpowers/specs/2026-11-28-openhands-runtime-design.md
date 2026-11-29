# OpenHands Docker 运行底座

## 目标与范围

为后续 SWE-bench Lite 自动化评测准备 OpenHands 运行底座，验证 Docker 沙箱、模型调用和最小 Agent 任务。当前阶段不运行 300 条正式评测，也不生成衍生数据集。

## 部署方式

- 已选择：OpenHands Agent SDK + Docker Workspace，适合由本项目 Harness 编排、采集轨迹及结果。
- 已比较：Agent Canvas Docker Web 界面，适合手工交互调试；本次不部署该界面。
- OpenHands SDK 固定为 `1.64.1`；Agent Server 使用匹配版本 `ghcr.io/openhands/agent-server:1.64.1-python`，并锁定镜像摘要 `sha256:1f8b6ea3e45da7433d6de7bc7f1e9b885a4888837b02a63a13d9fddec89b1772`。
- 当前机器为 macOS ARM64，Docker 正常运行；上述镜像包含 ARM64 架构。SDK 要求 Python >=3.12，采用独立运行环境，不变更现有数据下载环境。
- 初始并发为 1；Docker 当前分配约 8 GB 内存，已有其他服务运行。

## 模型与密钥

- 服务商：OpenCode。
- 默认模型：`deepseek-v4.1-flash`；另提供 `deepseek-v4-pro` 配置，切换必须显式进行，不在失败时自动替换模型。
- 已确认使用 OpenCode Go，Base URL 固定为 `https://opencode.ai/inference/go/openai/v1`，采用 OpenAI-compatible Chat Completions 接口。
- 密钥保存在项目本地、被 Git 忽略且仅当前用户可读的配置中，或从用户指定的环境变量/文件读取。不将密钥写入文档、镜像、版本记录及日志。

## 交付与验证

- 可复现的依赖与镜像版本、启动和停止命令、模型配置样例及本地密钥配置。
- Docker 沙箱健康检查，以及在沙箱内执行命令、读写临时文件的验证。
- 密钥就绪后执行一次短 Agent 任务，确认模型可用及工具调用链路正常，保留非敏感的验证结果。
- 固定软件版本、镜像摘要、模型名、Base URL 和验证日期；远端模型服务的内部权重及路由不由本项目控制。
- `data/raw/` 保持只读，Agent 验证任务使用独立临时工作区，不向 Agent 暴露原始母库中的参考补丁和测试答案。

## 用户确认

用户已批准直接搭建、选择 Go 套餐，并在 `.secrets/opencode_api_key` 本地填入密钥。

## 官方参考

- https://github.com/OpenHands/software-agent-sdk/releases/tag/v1.64.1
- https://github.com/OpenHands/benchmarks/tree/main/benchmarks/swebench
- https://opencode.ai/docs/console/models/
- https://opencode.ai/docs/console/go/
