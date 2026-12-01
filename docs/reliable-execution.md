# 固定30条的有界执行与恢复

## 镜像保留规则

最终生命周期要求见[镜像与运行环境策略](image-lifecycle-policy.md)：批内、批后和跨批次均保留镜像，回收应独立于评测运行。下面描述当前实现；显式逐例清理入口尚待按最终策略退出运行路径。

批量API与CLI默认保留官方任务镜像、Agent派生镜像及构建缓存；运行容器仍按原规则清理和核验。`--keep-images`保持兼容，只有显式`--cleanup-images`才删除任务镜像和已记录的本任务构建缓存。新实验以`image_retention`绑定选择，同一实验不能静默切换。磁盘低于12 GiB时停批检查，默认不靠删除缓存继续。

此前默认逐例清理导致了不必要的再次下载：历史`django__django-14155/cleanup.json`记录2026-11-30 20:19删除官方及Agent镜像；v4重新准备时只能复用本地6个已校验层（660,225,332字节），还缺435,751,539字节的一层。缺失层下载异常缓慢，122秒仅写入3 MiB，已主动停批，未启动该条Agent。修改保留规则不能恢复已经删除的镜像；后续只补齐缺失内容，保持历史失败记录。

v4的`scikit-learn__scikit-learn-15535`已完成：Agent124.181秒、19次模型请求、无重试；官方FAIL_TO_PASS 8/8、PASS_TO_PASS 52/52通过。当前3/30条有效官方结果，后续阶段因镜像下载慢保持停止。

## 当前策略：5分钟执行上限（v3）

用户于2026-12-01确认：单条Agent实际执行最多300秒，超时停止整个批次并定位；镜像准备和官方判分分别计时。新策略文件为 `config/execution-gold30-v3.json`，原v2策略与已完成记录保留。

### v3实际停止与v4后续实验

v3的15535 Agent派生镜像已一次构建成功，用时126.452秒。实际Agent启动于22:49:03，约10.024秒后因TLS握手EOF失败停批；两条不同正文的模型请求各3次传输尝试，全部未收到上游HTTP响应。日志中的502是本机转发器对连接失败的映射，不是OpenCode返回的HTTP502。容器确认清理，未生成预测或官方判分；当前有效官方结果仍为2/30。

用户确认没有手动切换网络。事后的无鉴权curl和同版本httpx检查恢复HTTP可达；Clash日志只确认同一代理规则，没有具体TLS故障原因。“绕过HTTP代理”也仍经过系统TUN，因此不能称为真正直连，更不能宣称已定位到某个代理节点或服务端故障。原始失败保存在v3目录及 `tls-incident.json`，不覆盖或重试该目录。

后续v4使用同一300秒策略和既定30条任务：每个任务复用一个HTTP客户端连接池；同一路由做一次最多8秒、不带鉴权的HEAD检查，失败则在创建Agent容器前停机；关闭SDK默认的额外自动标题模型调用，保留任务、模型参数、工具、会话和清理语义。HTTP可达检查不是模型评测或稳定性保证；这些改动减少不必要的握手，不能证明外部网络故障已经修复。v4目录为 `outputs/gold30-20261201-execution-v4/`，仍只读复用2条历史有效结果。

v4离线套件325项通过，基础环境跳过22项依赖SDK/httpx的测试；已在锁定SDK环境覆盖relay20项及runner22项（含2项实际SDK创建请求测试），全部通过。独立审查通过，连接复用和鉴权隔离由真实本地HTTP服务验证，无外部模型调用。

新实验目录 `outputs/gold30-20261201-execution-v3/` 只读复用两个有效官方结果：历史 `django__django-14855` 和v2的 `sympy__sympy-19007`；二者保留原始预算，不能作为统一5分钟策略的成绩。余下28条仍是原候选清单，不重新筛选任务。首条新执行为 `scikit-learn__scikit-learn-15535`。

v2在15535准备Agent镜像时停止，尚未调用模型。原Ubuntu archive源经当前代理返回502；同一源改HTTPS仍连接失败。四个suite的 `https://mirrors.aliyun.com/ubuntu/` 索引下载均完整成功。v3只在Agent派生镜像中显式选择该镜像源，保持Ubuntu发行版、suite、组件和原始签名校验，官方判分基础镜像不变。APT超时、快速失败和本任务进程组取消均独立于Agent300秒预算。

四份索引已在固定官方15535镜像中，用原始Ubuntu archive keyring执行`gpgv`验证，全部退出0；诊断容器已确认移除。签名指纹为 `F6ECB3762474EDA9D21B7022871920D1991BC93C`。证据：`.cache/reliable-execution-setup/apt-diagnostic.json`。

Agent到时先阻断模型转发并取消在途请求，再强制移除本任务容器（命令10秒、核验5秒上限），不再等待远端状态或SDK无界清理，不导出预测。执行耗时与停止清理耗时分别记录；新任务提示说明实际预算与定向测试要求，保留原始issue并记录提示版本/哈希。用固定15535镜像执行的无模型容器探针已验证：1秒到期，约1.195秒返回，容器确认移除，未生成预测。证据：`.cache/reliable-execution-setup/deadline-real-probe/result.json`。

任何超时、连接重试耗尽、镜像下载或清理异常仍立即停批，不清除失败状态，不自动重跑。新attempt与所有历史失败并存，实际进度以 `progress.json` 为准。

v3最终离线套件318项通过（基础环境缺少httpx而跳过15项；这15项已在OpenHands环境全部通过）。镜像准备的24项定向测试包含真实子进程SIGTERM及heartbeat存在时的二次ALRM/INT/TERM，确认错误保留、构建组回收；独立审查无剩余阻塞发现。该测试结果不表示30条模型评测完成。

```bash
caffeinate -i .venv/bin/python -m harness.batch_run \
  --registry outputs/gold30-20261201-execution-v4/registry.json \
  --output outputs/gold30-20261201-execution-v4 \
  --execution-policy config/execution-gold30-v3.json \
  --seed-run-map outputs/gold30-20261201-execution-v4/seed-run-map.json \
  --agent-environment outputs/gold30-20261201-execution-v4/agent-environment.json \
  --limit 1
```

以下保留v2的实现与验证记录，其中600秒Agent预算只适用于历史试跑。

## v2记录

2026-12-01（Asia/Shanghai）新增执行策略 `config/execution-gold30-v2.json`。任务清单、OpenCode 模型、temperature=0、60次迭代和4096输出token上限不变。请求、任务和判分的试跑预算与旧批次分开记录，不视为相同条件的版本成绩。

## 实现

- `runtime/model_relay.py`：每次运行的本机转发器，仅转发同一非流式 chat-completions 请求字节至原 OpenCode 接口。SDK重试仍为0；转发器最多3次总尝试，所有尝试及退避合计115秒，SDK外层120秒。只对暂时传输错误和429/502/503/504重试，不重放工具动作。实际密钥只用于宿主请求，容器使用临时转发凭据。
- `model-requests.jsonl`：请求哈希/字节数、尝试次数、耗时、真实HTTP状态及底层异常类型链；不保存正文、密钥和原始错误响应。`upstream_status=null`表示没有收到HTTP响应。HTTP200响应头后正文中断仍是传输失败，转发器不会把它算成功。
- `runtime/prepare_images.py`：复用核验后的固定镜像、已有OCI归档和缓存层；每个下载块最多2次尝试，下载/导入/构建共享600秒总时限，每5秒记录阶段及字节进度。Docker客户端超时不证明daemon已取消，必须停批调查。
- `runtime/run_gold_task.py`：Agent上限600秒、无新事件300秒；保存实时运行身份和容器ID；SIGTERM进入收尾。容器健康检查与仓库预检各60秒。新增源码、配置和预算均进入运行快照。
- `runtime/failure_evidence.py`：确认服务端停止且工具无待完成状态时，最多30秒保存只读Git差异、状态和受限未跟踪文本，脱敏并记哈希。停止状态不明只记录元信息。诊断文件不是预测补丁，不支持自动会话恢复。
- `batch_run.py`：每实验互斥锁；显式只读复用有效历史官方结果；已有完整补丁可以从判分阶段继续；已有失败attempt或无法核验的中断状态立即停批，不自动重跑整条。官方判分600秒、镜像清理60秒预算；异常均保留证据并标为`needs_investigation`。

## 操作

本次独立目录为 `outputs/gold30-20261201-execution-v2/`，只读复用历史14855官方结果；其余新attempt保存于新目录。先19007、再15535，之后回到候选清单顺序。旧4次运行及旧实验不改写。

```bash
caffeinate -i .venv/bin/python -m harness.batch_run \
  --registry outputs/gold30-20261201-execution-v2/registry.json \
  --output outputs/gold30-20261201-execution-v2 \
  --execution-policy config/execution-gold30-v2.json \
  --seed-run-map outputs/gold30-20261201-execution-v2/seed-run-map.json \
  --agent-environment outputs/gold30-20261201-execution-v2/agent-environment.json \
  --limit 1 --keep-images
```

`--limit`按该实验固定执行顺序计数。首条成功后可扩大到2，再继续剩余；`needs_investigation`不会因再次执行命令而自动清除。任何反复连接错误、无进展或超时，先停止并读诊断，再修复；不得通过删除状态或失败目录绕过停机。若修改已绑定源码或策略，建立新实验版本，保留失败attempt和最终选择依据。

## 验证

离线完整套件298项，其中缺少httpx的基础环境明确跳过14项转发测试；14项已在锁定的OpenHands环境单独全部通过。覆盖HTTP503恢复、401不重试、连接失败、HTTP200正文中断、请求总时限、参数不变、秘密脱敏、OCI校验与中断状态禁止重复执行。独立审查发现的错误200响应、恢复重启、清理时限和收尾问题均已修复。

真实运行进度以新目录的 `progress.json`、逐例 `state.json`、`model-requests.jsonl` 和官方 `grading/` 为准。健康检查不是模型评测；该实现说明不表示30条已完成。
