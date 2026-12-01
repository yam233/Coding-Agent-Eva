# OpenHands 运行底座

本项目使用 OpenHands Agent SDK + Docker Workspace，并通过 OpenCode Go 调用 DeepSeek。
SDK 客户端运行在独立的 `.venv-openhands/` 中；Agent Server 和工具执行在临时 Docker 容器内。
每次验证结束后关闭会话并删除容器，镜像保留供下次复用。

2026-11-28 已完成 Docker 文件读写及 Flash 模型的端到端验证，任务正常结束、产物正确、容器清理通过。
Pro 已配置，尚未执行真实 Agent 验证。安装及验证证据见 `config/openhands.runtime.json`。

## 固定配置

`config/openhands.json` 是运行配置的唯一来源：

| 项目 | 值 |
| --- | --- |
| SDK / tools / workspace | `1.64.1` |
| Release / tag | `v1.64.1` |
| 源码 commit | `5f1430ebbec30747efe0d0e5e041fb7be36d782e`（`OpenHands/software-agent-sdk`） |
| Python | `3.12.16` |
| Agent Server | `ghcr.io/openhands/agent-server:1.64.1-python`，同时固定完整 SHA-256 digest |
| 本机 Docker 平台 | `linux/arm64` |
| 模型服务 | OpenCode Go |
| Base URL | `https://opencode.ai/inference/go/openai/v1` |
| 默认模型 | `openai/deepseek-v4.1-flash` |
| 可选模型 | `openai/deepseek-v4-pro` |
| 验证任务步数上限 | 8 |
| 单次模型输出 token 上限 | 4096 |
| 单次请求超时 / 重试次数 | 120 秒 / 0 |

`openai/` 是 LiteLLM 的兼容接口路由前缀，请求发往 OpenCode Go。
请求带有本项目的 User-Agent 和每次会话固定的 `x-opencode-session`。
Flash 与 Pro 必须显式选择，不会自动切换。当前限制用于安装验证，正式评测需要单独固定参数。

## 密钥

API Key 保存在 `.secrets/opencode_api_key`，文件中只放密钥本身。
`.secrets/` 已被 Git 忽略；目录权限为 `700`，文件权限为 `600`。
也可以通过 `OPENCODE_API_KEY` 环境变量提供密钥，该变量优先于文件。
不要将密钥加入公开配置、文档或命令行参数。

## 安装或重建

以下命令在项目根目录运行，假定已按根目录 README 建立数据下载用的 `.venv`。
此次安装平台为 macOS Apple Silicon：

```bash
.venv/bin/python -m pip install uv==0.13.10
.venv/bin/uv python install cpython-3.12.16-macos-aarch64-none
.venv/bin/uv venv --python cpython-3.12.16-macos-aarch64-none .venv-openhands
.venv/bin/uv pip sync --python .venv-openhands/bin/python requirements-openhands.lock.txt
docker pull --platform linux/arm64 ghcr.io/openhands/agent-server:1.64.1-python@sha256:1f8b6ea3e45da7433d6de7bc7f1e9b885a4888837b02a63a13d9fddec89b1772
```

`requirements-openhands.in` 固定三项直接依赖；`requirements-openhands.lock.txt` 固定全部传递依赖和分发包哈希。
要迁移到 Linux/AMD64，需选择该平台的 Python 并更新 `config/openhands.json` 的 `platform`，然后重新验证。当前依赖锁是在 macOS ARM64 / Python 3.12 上生成的。

## 验证与使用

不调用模型、不消耗模型额度的 Docker 健康及文件读写验证：

```bash
.venv-openhands/bin/python -m harness.runtime.openhands_smoke --check docker
```

密钥就绪后，运行有界的 Agent 验证任务（会调用 OpenCode Go）：

```bash
.venv-openhands/bin/python -m harness.runtime.openhands_smoke --check agent
```

显式切换为 Pro：

```bash
.venv-openhands/bin/python -m harness.runtime.openhands_smoke --check agent --model pro
```

任务要求 Agent 使用工具创建 `/workspace/openhands-smoke.txt` 并读取校验。
Harness 独立检查任务正常结束及实际文件内容，去除首尾空白后必须为 `openhands-smoke-ok`；不单独判定 Agent 是否执行过自己的读取步骤。
每次命令创建一个临时沙箱，不挂载项目目录、原始数据集或宿主机 Docker socket。
服务仅绑定本机回环地址，使用随机的沙箱会话认证密钥。
进程正常退出（包括已捕获的运行错误）时自动清理容器。强制杀进程后，可先用 `docker ps` 确认遗留的 `agent-server-*` 容器，再用 `docker stop <容器名>` 停止对应容器。

每次验证输出 JSON 到 `outputs/openhands/`，记录软件版本、镜像摘要、模型、时间、会话 ID、事件数量和验证状态。
报告不保存密钥、原始模型配置、消息正文或异常正文。失败退出码为 1；密钥配置错误为 2。
`config/openhands.runtime.json` 记录本次安装及已完成的验证证据；它不是后续评测运行参数。

配置与结果判定测试：

```bash
.venv-openhands/bin/python -m unittest discover -s tests -v
.venv/bin/uv pip check --python .venv-openhands/bin/python
```

## 当前边界

这一步准备并验证运行底座。SWE-bench 各实例的仓库、依赖环境、推理与判分流程尚未接入。
远端模型服务的内部权重和路由无法由客户端固定，正式运行应记录模型 ID、服务商和时间。
后续生成衍生数据集时，依照 `AGENTS.md` 补充 `VERSION.md` 的母库版本、筛选规则和生成日期。

## 官方参考

- [OpenHands SDK 1.64.1](https://github.com/OpenHands/software-agent-sdk/releases/tag/v1.64.1)
- [OpenHands SWE-bench 评测](https://github.com/OpenHands/benchmarks/tree/main/benchmarks/swebench)
- [OpenCode Go 接口及客户端要求](https://opencode.ai/docs/console/go/)
