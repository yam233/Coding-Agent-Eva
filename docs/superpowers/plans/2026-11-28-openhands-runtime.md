# OpenHands 运行环境实施计划

> **执行说明：** 使用 superpowers:executing-plans 在本次会话中逐项实施。用户已同意直接实施。

**目标：** 在 Docker 中运行固定版本的 OpenHands，接入 OpenCode Go，提供可重复执行的冒烟命令。
**架构：** 在 `.venv-openhands` 中运行 Python 3.12 SDK 客户端，使用临时 DockerWorkspace Agent 服务、本地密钥文件、JSON 配置和验证输出。
**技术栈：** OpenHands SDK/tools/workspace 1.64.1、Docker、uv、Python 3.12。
**设计依据：** `docs/superpowers/specs/2026-11-28-openhands-runtime-design.md`

## 全局约束

- SDK 固定为 `1.64.1`；镜像固定为 `sha256:1f8b6ea3e45da7433d6de7bc7f1e9b885a4888837b02a63a13d9fddec89b1772`。
- OpenCode Go 接口基础地址为 `https://opencode.ai/inference/go/openai/v1`；默认模型为 `openai/deepseek-v4.1-flash`，显式选择才能切换到 Pro。
- 本机使用 ARM64，每次冒烟运行单独创建容器；不将数据集或 Docker socket 挂载到 Agent 沙箱。
- 密钥不进入 Git 或报告。本阶段不修改数据集，不执行全量评测。

## 审查重点

- 密钥缺失或为空时，必须在启动付费 Agent 任务前报错。
- 模型选择无效时不能静默回退。
- 发往提供方的请求必须携带真实客户端标识和稳定的会话请求头。
- Agent 任务失败不能报告为成功；必须清理沙箱。
- 保持数据集校验值和现有 Docker 服务不变。

## 任务 1：配置与环境

文件：`config/openhands.json`、`requirements-openhands.in`、`requirements-openhands.lock.txt`、`.secrets/opencode_api_key`、`tests/test_openhands_config.py`、`harness/openhands_config.py`。

- [x] 实施前使用 unittest 测试密钥缺失、空密钥和不支持的模型。
- [x] 实现配置与密钥加载；错误信息中不得出现密钥值。
- [x] 安装独立 Python 3.12 环境，锁定全部解析后的依赖，拉取固定镜像。
- [x] 验证测试、依赖一致性和镜像架构。

## 任务 2：Docker 与 Agent 冒烟入口

文件：`harness/openhands_smoke.py`、`docs/openhands.md`、`README.md`、`config/openhands.runtime.json`。
接口：`python -m harness.openhands_smoke --check docker|agent --model flash|pro` 读取任务 1 的配置，将 JSON 证据写入 `outputs/openhands/`。

- [x] 实现仅使用 Docker 的命令/文件读写验证，以及受预算约束的 Agent 任务；只有实际产出文件且状态为完成时才判为成功。
- [x] 添加 user-agent 和稳定的 x-opencode-session 请求头；使用随机生成的沙箱会话认证信息。
- [x] 验证 Docker 冒烟、容器清理和单元测试。
- [x] 提供本地密钥后运行 Agent 冒烟；未提供时明确记录为待执行。
- [x] 记录镜像身份、SDK 版本、平台、安装日期和验证结果；说明安装、密钥填写和模型切换方法。
- [x] 完成最终独立代码审查，解决实质性问题。

## 执行备注

- 按桌面工作流要求复用当前工作区；当时尚无初始提交，保留此前所有未跟踪项目文件，不自动创建提交。
- 本阶段属于环境准备；配置和文档直接验证。测试覆盖密钥处理与运行器失败行为，不针对静态文件内容编写测试。

本文件于 2026-12-02 将原英文说明翻译为中文，保留原计划的版本、路径、勾选状态和历史事实。
