# 有界镜像存储实施计划

> **执行说明：** 使用 superpowers:subagent-driven-development（推荐）或 superpowers:executing-plans 逐项实施本计划，通过复选框（`- [x]`）跟踪进度。

**目标：** 保留可离线恢复的镜像，同时限制 Docker 驻留空间，再处理剩余黄金候选用例。
**架构：** 以内容寻址的 OCI 归档共享现有 blob；存储控制器逐条准入，只释放已归档且空闲的项目镜像。批量执行绑定新策略，在新实验中接续历史进度。
**技术栈：** Python 标准库、Docker CLI、现有 unittest 测试集。
**设计依据：** docs/superpowers/specs/2026-12-02-bounded-image-storage-design.md

## 全局约束
- Agent 上限 300 秒；不修改模型、提示词和判分器；不反复重试直到通过。
- 保留原始数据集、原始输出、已校验的压缩 blob 和无关 Docker 资源。
- 精确核验镜像身份及 RootFS，约束子进程生命周期；不输出密钥。
- 当前含未提交修改的工作区已获授权使用；不做整体回退、提交、推送或工作区迁移。

## 审查重点
- 归档缺失、损坏或截断时禁止释放镜像（任务 1/3）。
- 共享标签、镜像 ID、停止或运行中的容器均须阻止不安全释放（任务 3）。
- gzip ISIZE 在 4 GiB 处回绕：计算真实层大小，不以文件尾字段代替（任务 2）。
- 删除后磁盘空间可能不立即下降：重新测量宿主实际可用空间（任务 3）。
- 重启或源码变化时保留此前终态结果，并冻结新配置（任务 3/4）。

### 任务 1：OCI 归档与恢复
文件：harness/runtime/image_store.py；tests/test_image_store.py。
接口：archive_image(reference, store, output, timeout=300)、restore_image(reference, store, output, timeout=300)、verify_archive(reference, store, timeout=300) 返回审计记录；归档路径以镜像引用哈希为键，blob 共享已校验的官方缓存。记录并核验镜像 inspect 身份。
- [x] 测试归档路径穿越、损坏、流不完整及恢复身份不匹配时拒绝继续，先确认测试失败。
- [x] 将 docker save 流写入去重 OCI 内容存储，原子写入记录；核验完整 manifest 引用图，以流式 docker load 恢复，避免大型临时 tar。
- [x] 测试通过，并进行一次真实、非破坏性的归档与回读检查。

### 任务 2：精确容量估算
文件：harness/runtime/image_budget.py；tests/test_image_budget.py。
接口：estimate_required_bytes(record, blob_directories, installed_diff_ids, reserve_bytes, workspace_bytes) 返回可审计的精确解压层大小、缺失的压缩/解压字节数和保守空间需求，不修改 Docker 状态。
- [x] 测试 gzip 大小回绕、重复/共享层、损坏/缺失数据和空间预留处理，先确认测试失败。
- [x] 流式校验和解压，按层身份去重，安全缓存已验证的测量结果。
- [x] 定向测试通过。

### 任务 3：安全保留与批量集成
文件：harness/runtime/image_retention.py；harness/runtime/prepare_images.py；harness/batch_run.py；tests/test_image_retention.py；tests/test_prepare_images.py；tests/test_run_gold_batch.py；config/image-storage-v1.json。
- [x] 先验证测试失败：归档未核验前禁止释放；保护活动及外部引用；策略变化时拒绝接续原实验。
- [x] 增加项目锁、按记录精确释放镜像和显式限定范围的缓存处理；操作后复查可用空间，保留审计轨迹。
- [x] 任何重新构建前先恢复冷存储中的 Agent 镜像；存储耗时单独记录，不计入 Agent 上限。显式绑定存储策略。
- [x] 定向测试及完整 .venv 测试通过，必要时补充 SDK 环境测试。

### 任务 4：验证、冻结与运行
文件：docs/image-lifecycle-policy.md；docs/reliable-execution.md；VERSION.md；outputs/gold30-20261202-execution-v7（已忽略）。
- [x] 启用镜像释放前，完成独立审查和真实归档、释放、离线恢复验证。
- [ ] 冻结源码和策略，将此前 13 条结果纳入 E8（保留 E7），串行执行剩余用例并监测实质性变化。
- [ ] 保留全部证据，持续基础设施故障时停止并诊断，汇总实际完成、已判分和超时条数。

## 实施约定
- 用户已批准执行，实施时不重复请求计划批准。
- 并行实施仅限独立新模块；主 Agent 负责集成和 Docker 状态修改。

本文件于 2026-12-02 将原英文说明翻译为中文，保留原计划的参数和勾选状态；实际最新执行结果以运行记录为准。
