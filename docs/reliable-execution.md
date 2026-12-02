# 固定30条的有界执行与恢复

## 2026-12-02 最终状态

30条候选均已执行：14条官方已解决、12条官方未解决、3条Agent超时、1条重复命令保护中止。最终选定运行映射和证据绑定见`outputs/gold30-20261202-final/`，详情见[最终执行汇总](gold30-execution.md)。中止没有被伪造为官方失败，两个历史不同预算结果未改写。

当前镜像容量策略为`config/image-storage-v2.json`：完整压缩恢复来源长期保留，闲置Docker副本可在验证冷备后按容量释放，详见[镜像生命周期](image-lifecycle-policy.md)。E11已完成最后两条，不能原样重新启动；第28条真实守卫中止保留在E10并纳入最终映射。

下方为各阶段历史记录；其中v6等中间进度及旧清理规则不作为当前状态。

## 2026-12-02：完成全量，超时单独记录并继续

用户最新要求全部执行，不再逐条确认。新实验目录为 `outputs/gold30-20261202-execution-v6/`，仍使用v4策略的Agent300秒、单次模型请求115秒/仅1次尝试；Agent模型、提示词、任务内容及官方判分不变。前四条有效官方结果和第五条已确认的超时尝试只读复用，不为了得到通过结果重复运行。

显式 `--continue-on-agent-timeout` 仅允许已结束、无提交、模型请求已取消、容器删除证据完整且再次按完整ID核验不存在的 `AgentWallClockTimeout` 进入 `agent_failed` 终态。此结果为 `hard_status=not_evaluated/resolved=null`，不会生成官方失败结论；`processed_count`、`agent_timeout_count` 与 `valid_official_results` 分开统计。默认仍停批；网络、认证、守卫及清理异常不由该选项跳过。开关与来源证据均绑定新实验，旧记录不改写。

为避免后续约32GiB重复OCI归档占满磁盘，新增显式 `--stream-image-import`：校验后的blob缓存直接打包流入Docker，保留流的SHA256/字节数和导入审计，保留Docker镜像及全部已校验blob；既有完整归档仍保留并可复用。此传输方式不改变镜像digest或构建配方，并绑定实验基线。

以下逐条确认、超时停整批等小节是历史阶段记录；当前是否完成以v6进度和逐例产物为准。处理完30条不等于30条都有有效官方结果，超时也不等于官方未解决。人工黄金标注仍需要区分证据是否完整。

## 逐条确认与轨迹审计修复（策略文件v4）

用户要求每条结束报告并等待确认。新命令 `--next-one` 只处理最多一个未完成用例：先跳过只读复用/已完成结果，再计数；准备失败或已有 `needs_investigation` 仍立即停止。不启动后台续跑。下一条只有在用户确认后再次显式调用。旧 `--limit` 仍是固定顺序的前缀长度，不能代替新条数限制。

`config/execution-gold30-v4.json` 沿用策略schema v2：Agent300秒，单次模型请求115秒且仅尝试1次，SDK retries=0；镜像准备/官方判分各自上限600秒。此文件不覆盖v3或历史实验。持续低速下载应在短诊断确认后停止，不必耗尽600秒。

新runner版本 `coding-gold-task-runner-v3` 与提示版本 `coding-gold-budget-prompt-v3`：

- 提示使用简短计划、真实修复前复现、定向回归测试、合并相关读取和编辑；原issue保持逐字不变，不暴露参考补丁或官方判分测试。
- 明确持久终端不能用顶层exit/exec关闭；exit=-1且仍运行时用空command续等；测试直接输出进度并保留退出状态；最终列出实际测试的失败/异常，未做基线对照不能称“原有问题”。这些是行为要求，不保证模型每次都遵守，真实轨迹仍需审查。
- 新 `execution_guard.py` 对重复发送仍未结束的同一terminal命令、连续两次相同失败后再次发送该命令，锁定事件ID和命令哈希。空命令/输入/控制键续等不算重启，成功重测或中间有修改不算同一失败循环。该规则只识别明确模式，不声称覆盖所有语义死循环。
- 守卫从异步事件观察，因此不保证动作开始前拦截；主线程最长约1秒检测后走既有强制停止路径，结束返回前也检查，避免误导出正常预测。Agent300秒的固定起点仍不随事件延长；停止清理另计。
- `run.json` 分别记录准备、Agent、补丁导出、执行后收尾与runner总时间；导出时间包含在收尾内，不可重复相加。官方判分仍由 `grading/invocation.json` 独立记录。
- SDK未创建辅助输出目录时标记 `not_needed`；目录探测/复制错误继续记录在omissions。事件流与官方输出不因辅助目录状态被伪造或改写。

本次代码须绑定新实验，不能续跑已绑定旧源码的v4目录。三个历史成功结果保留原预算与提示版本，只读复用，不视为统一300秒条件下的新成绩。数据集与人工标签均未改动。

2026-12-01短诊断：下一条 `django__django-14155` 仍缺约530MB镜像内容。当前代理到Docker CDN的Range响应正确（206），15秒读取458,753字节，约29.85KiB/s；应用层直连15秒无响应（未绕过系统TUN）。诊断总32.67秒、零重试后停止，未启动Agent，不能把镜像网络瓶颈算成Agent超时。证据：`.cache/reliable-execution-setup/registry-range-probe-20261201.json`。

恢复后使用新实验目录和v4策略，明确传 `--next-one --keep-images`；不沿用下面历史示例中的`--limit 1`作为逐条确认开关。

2026-12-02修复验证：基础完整套件345项（22项需SDK/httpx而跳过），锁定SDK环境runner26项、relay20项全部通过，覆盖上述22项。独立复核完成；未调用外部模型。新输入目录 `outputs/gold30-20261202-execution-v5/` 的 `readiness.json` 校验并绑定三个历史有效官方结果，剩余27条；`resume-command.txt` 明确只运行一个未完成用例。当前为镜像传输阻塞的准备状态，尚未创建新Agent或官方判分，不把准备文件视为新成绩。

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
# 2026-12-02 E9 下载异常与 E10 恢复

E9已处理22条（20条有效官方判分、2条Agent超时未判分），第23条`astropy__astropy-6938`在首次Agent镜像构建的APT下载阶段异常变慢。此前同配方完整49.8MB索引下载通常9–43秒；该次在约478秒由操作员主动SIGTERM停止。所属构建进程组确认消失，BuildKit历史为Canceled，未启动该条Agent，全部既有进度、官方镜像、压缩归档与缓存保留。

有界探测复现了传输差异：同一阿里云6,944,772字节索引，宿主HTTP/2约0.6–1.4秒，而强制HTTP/1.1时宿主和同一官方容器均约50–66KB/s；urllib同样慢。该现象不能归因于模型API或仅归因于Docker VM，也没有足够证据区分镜像/CDN与本地透明转发的具体根因。APT使用HTTP/1.1，15秒数据等待超时并非整个文件的总下载时限，因此持续慢传输不会立即报错。

经验证的恢复选择为[中科大Ubuntu镜像](https://mirrors.ustc.edu.cn/help/ubuntu.html)：同一容器HTTP/1.1完整索引0.368秒，APT helper约19.4MB/s；内容SHA256为`e785483591685cdbdea0abb9e69a55e0ada8204d1fa614e30ef096d6bbf47727`，与已签名元数据一致。jammy、jammy-updates、jammy-backports、jammy-security四份InRelease均由原镜像Ubuntu密钥环gpgv验证成功。APT实际安装时继续启用原有签名、有效期与内容校验。

证据保存在`outputs/gold30-20261202-execution-v9/network-diagnostic-20261202/`；E9停止状态另存`execution-status.json`。E10使用`config/execution-gold30-v5.json`及新Dockerfile配方哈希，引用22条历史终态，只继续剩余8条。未调整全局代理节点、模型、提示词、Agent300秒上限或官方判分；没有重跑有效任务或改写原始轨迹。旧v4政策和旧配方镜像保持可追溯。
