# 2026-12-02 合并验证记录

本次将执行与中文化分支（b55ab6f）和主分支P0/P1资源预算（9fe032e）整合。保留两侧功能，未调用模型、未重跑Agent、未删除本地镜像或缓存。

## 合并内容与兼容修复

- 保留主分支的请求预算、费用记录、终端PTY来源、不可变配方镜像及Judge付费门槛/缓存。
- 保留本分支300秒预算时钟、重复命令守卫、完整OCI冷存储、限定缓存回收及中文标注。
- 修复SDK合法参数拒绝的action:null回调异常；严格配对的拒绝无需不存在的PTY，实际执行仍要求完整来源和模型可见视图证据。
- 有界存储与归属检查同时支持旧:v1及新的:recipe-<hash>引用；身份/配方不符不覆盖旧镜像。
- 默认full、中文concise及历史concise v2使用独立Judge版本指纹；旧v2文本保持不变，当前清单为config/judge-v3-zh.manifest.json。

## 最终验证

- 基础环境全套609项：572项通过、37项按环境条件跳过，用时154.309秒。
- 锁定OpenHands SDK环境122项全部通过，用时27.247秒。上游SDK/LiteLLM打印弃用及测试模型费用映射告警，不影响测试通过；不据此宣称真实计费已验证。
- 独立代码审查无剩余P1/P2阻塞项；5个冻结执行文件保持原字节。
- 30条旧A轮identity、hard对象和空白模板全部兼容；621个原始/冻结文件未改；中文展示包515个文件校验通过。
- 原有两侧测试全部保留对应行为覆盖；配方不符时覆盖旧标签的旧预期替换为主分支更严格的不可变标签约束。

验证命令：

```bash
.venv/bin/python -m unittest discover -s tests -q
.venv-openhands/bin/python -m unittest tests.test_run_gold_task tests.test_trace_evidence tests.test_judge_prompt tests.test_terminal_policy tests.test_model_relay tests.test_usage tests.test_execution_guard -q
git diff --check
```

本地完整日志在.cache/publish-20261202/merged-tests.log、merged-sdk-tests.log和annotation-compatibility.json。原始运行产物、密钥、镜像与缓存不随代码提交。
