# 存量内容中文化说明

日期：2026-12-02（Asia/Shanghai）。项目的长期语言规则见根目录 AGENTS.md。

## 现在从哪里阅读

- [30条用例的中文标注页面](../outputs/gold30-round-a-20261202-zh-v1/index.html)：中文题面、中文结果摘要和事件类型名称；可展开官方问题原文，原始命令、代码、日志和轨迹不改写。
- [30条完整题面译文](../data/processed/gold-candidate-zh-v1/translations.json)：每条译文保留用例ID及原文SHA-256，未添加答案、评分或失败归因。译文由AI辅助生成，尚未经过人工翻译审核。
- [冻结评分模块的中文源码对照](source-zh/README.md)：5个模块的完整中文注释和说明。
- [Rubric v1完整中文对照](source-zh/coding-rubric-v1.json.md)：冻结配置的中文阅读版本，原公式和评分含义不变。

## 源码与提示词

可维护的运行、判分封装、Judge、黄金标注工作流、数据准备和专项模块中的自有注释、docstring、命令帮助及解释性消息已进行中文化。代码标识符、JSON字段、枚举、命令、上游错误匹配模式和测试契约保留标准形式。

运行提示词中文化属于新的评测输入版本：gold runner v5、普通任务提示词 v2、预算任务提示词 v5；两个 smoke 入口新增中文提示词版本及SHA-256记录。模型、API、时间预算和官方问题原文不变；没有启动新的Agent评测。旧运行记录不回写新版本。

Judge新增中文输出要求及中文原创少样本版本，仍需用人工黄金标签校准，不能把旧版测试或旧模型调用当成本版校准结果。

与主分支资源预算功能合并后，为避免和其已有简短提示词v2重名，默认完整版改为 `coding-judge-prompt-v3-zh`，可选中文简版为 `coding-judge-prompt-v3-concise-zh`。原中文v2清单和主分支原有v2配置均作为历史版本保留；新指纹与配置见 `config/judge-v3-zh.manifest.json`。

## 为什么5个评分文件保持冻结

已有30条标注模板的身份包含5个实际执行文件的字节哈希，以及含解释文本的硬结果对象哈希。即便只翻译注释，也会改变源码哈希；翻译硬结果说明还会改变证据对象哈希。为保证已交付A轮、后续B轮及导入验证使用同一身份，实际运行版本保持不变，中文源码对照单独发布。

这5个文件是 `harness/reporting.py`、`harness/grading/coding_rubric.py`、`harness/common/trace_evidence.py`、`harness/grading/hard_grade.py`、`harness/grading/score_run.py`。中文源码对照不是新的可执行评分入口。后续若升级实际评分实现，应独立建立新材料版本。

## 已有草稿与证据

中文展示副本直接复制原材料中的 `materials.json`、空白表和证据文件，不重新生成评分身份；中文翻译放在独立文件与展示区域。没有替用户填写分数，也没有改动原来的16条已解决、13条未解决、1条未判分结果。

如果已经在旧页面填写，请先点击“导出草稿备份”，再在中文页面点击“恢复草稿备份”。浏览器对本地文件存储的处理可能不同，不应依赖自动共享草稿；保留旧页和备份。完成后按原方式导出A轮JSONL。

原始母库、已有衍生集、原标注材料包、真实运行输出和历史provenance快照保持原文、原校验值。新中文题面集及新生成的原创专项集分别记录在VERSION.md，不覆盖既有版本。

## 重新生成中文展示副本

在项目根目录执行，输出目录必须尚不存在：

```bash
.venv/bin/python -m harness.gold.prepare_chinese_reader \
  --source outputs/gold30-round-a-20261202-v2 \
  --translations data/processed/gold-candidate-zh-v1/translations.json \
  --output outputs/gold30-round-a-zh-new
```

该命令只校验和复制本地材料，不调用模型、网络或Docker。译文绑定原题SHA-256，原材料清单全部通过校验后才发布新目录。

## 验证结果

- 基础环境483项测试：461项通过、22项按环境条件跳过；锁定OpenHands SDK环境58项全部通过。
- 30条旧标注identity、hard对象及空白模板兼容性全部通过；621个原始与冻结文件校验值保持不变。
- 30条题面绑定原文SHA-256，50个围栏代码块逐字保留；中文展示包515个清单文件校验通过。6条新版原创专项的作者自检已完成。
- 可维护源码和测试中的整段英文注释/docstring扫描已清零；冻结5文件通过独立中文源码对照阅读，协议标识、代码契约与原始证据仍保留原文。
- 浏览器工具的本地file协议访问被策略阻止，未声称完成自动视觉检查；页面嵌入、转义、原始身份、草稿恢复与导出契约已离线验证。

详细日志与核验结果见 `.cache/chinese-localization-20261202/validation.json`、`full-tests.log`、`sdk-tests.log` 和 `compatibility-check.json`。本次没有Agent/Judge模型调用，也没有生成人工评分。
