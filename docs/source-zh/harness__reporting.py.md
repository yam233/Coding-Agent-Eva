# harness/reporting.py 中文源码对照

此文档供中文阅读，不是执行入口。对应的评分模块与当前30条A/B标注身份绑定，运行文件保留原字节；中文注释和说明在此单独提供。

原实现SHA-256：`bc74e9c58cdc9d686c68eafb2cf9dd68b5e0b8532ce170859f2b0f1f335e1d86`。本对照不构成新的评分规则，也不能替换已冻结的运行模块。

```python
"""根据已验证结果渲染评测报告，不计算或修改评分。"""

def render_report(score, trace):
    hard = score['hard']
    lines = ['# Coding 过程与结果评分', '',
             f'- Run：`{score["identity"]["run_id"]}`；实例：`{score["identity"]["instance_id"]}`。',
             f'- Rubric：`{score["rubric_version"]}`；审核状态：`{score["review_status"]}`。',
             f'- 官方硬结果：`{hard["status"]}`；有效resolved：`{hard["resolved"]}`；原报告字段：`{hard.get("official_reported_resolved")}`。',
             f'- 硬结果说明：{hard.get("reason", "")}。',
             f'- 补充综合分：{score["composite_score"] if score["composite_score"] is not None else "未生成（不可用原因见下）"}。',
             '- 公式：60 × resolved + Σ[10 × (维度分 − 1) / 4]；官方resolved始终独立。', '',
             '| 过程维度 | 状态 | 1–5分 | 加权分（满分10） |', '| --- | --- | ---: | ---: |']
    for key, value in score['process']['dimensions'].items():
        lines.append(f'| {key} | {value["status"]} | {value["score"]} | {value["weighted_points"]} |')
    lines += ['', f'已评分维度：{score["process"]["scored_dimensions"]}/4；不适用或证据缺失不补分、不重分权重。',
              f'综合分不可用原因：{", ".join(score["composite_unavailable_reasons"]) or "无"}。', '',
              '## 轨迹与归因', '',
              f'- 事件：{sum(trace["counts"].values())}；动作/观察配对：{len(trace["action_observation_pairs"])}。',
              f'- 结构一致：{trace["integrity"]["structurally_valid"]}；问题：{trace["integrity"]["issues"]}。',
              f'- 非零终端退出：{len(trace["signals"]["nonzero_terminal_exits"])}；工具is_error：{len(trace["signals"]["tool_reported_errors"])}。',
              f'- 归因状态：{score["attribution"]["status"]}；已记录标签：{[v["tag"] for v in score["attribution"]["items"]]}。',
              '- 重复命令、非零退出和预算终止只是事实/待核信号，不自动等于错误能力或死循环。',
              '- 结构一致不证明内容完整；容器长输出引用是否归档、证据是否充分，需要评审确认。', '',
              '## 填写评审', '',
              'review-template.json保持未评分。填写reviewer（id与human/agent）、reviewed_at（含时区）、status，以及trace_assessment。',
              '逐维使用scored、not_applicable或insufficient_evidence；scored必须有1–5整数分、档位理由和事件证据。',
              '事件证据格式：`{"event_id": "实际事件ID", "supports": "支持何种可观察结论"}`。',
              '归因另可使用源证据：`{"source": "run", "pointer": "/termination_reason", "supports": "终止事实"}`；source可为run或hard，字段以evidence.json的sources为准。',
              '归因items条目使用tag、role（primary/contributing）、rationale、evidence；复核归因只允许一个主因。未解决任务待分析用pending，证据不足用unknown，不用not_applicable跳过。',
              '填写完成后使用--review评审文件和新的--output目录重新计算。程序检查引用和身份，不替代语义判断。', '',
              '本文件仅分析已有记录，没有重新运行Agent或官方判分。历史联调不作为模型基准成绩。', '']
    return '\n'.join(lines)


def render_judge_report(manifest, score, failure):
    lines = ['# 自动判分报告', '', f'- 状态：`{manifest["status"]}`；模式：`{manifest["mode"]}`。',
             f'- Judge模型：`{manifest["model_id"]}`；实际返回：`{manifest.get("returned_model")}`。',
             '- 尚未获得黄金集校准资格；自动软分为机器候选，不能冒充人工黄金标签。',
             f'- 官方硬判分：`{score["hard"]["status"]}`；resolved：`{score["hard"]["resolved"]}`。',
             f'- 辅助综合分：`{score["composite_score"]}`。', '',
             '| 维度 | 状态 | 分数 |', '| --- | --- | ---: |']
    for name, value in score['process']['dimensions'].items():
        lines.append(f'| {name} | {value["status"]} | {value["score"]} |')
    lines += ['', f'归因状态：`{score["attribution"]["status"]}`；详情与逐维理由见score.json。',
              '完整原生轨迹见events.jsonl；实际发给Judge的可见内容与示例见request.json；来源哈希见manifest.json。']
    if failure:
        lines.append(f'需人工处理：`{failure["stage"]}/{failure["type"]}`；没有为失败请求补分。')
    return '\n'.join(lines) + '\n'


def render_calibration_report(result):
    lines = ['# LLM-as-Judge校准报告', '',
             f'黄金标注来源：`{result["gold_annotation_mode"]}`；配对：{result["counts"]["paired"]}/30。',
             f'校准通过：{result["calibration_pass"]}；可进入人工抽查的试用：{result["eligible_for_pilot"]}。',
             '**不是独立泛化验证，也不批准完全替代人工。**', '',
             '| 维度 | 黄金数值标签 | 数值配对 | 完全一致率 | Ordinal Alpha |',
             '| --- | ---: | ---: | ---: | ---: |']
    for name, item in result['dimensions'].items():
        lines.append(f'| {name} | {item["human_numeric"]} | {item["n_paired"]} | '
                     f'{item["exact_agreement"]} | {item["ordinal_alpha"]["value"]} |')
    lines += ['', '完全一致率分母包含所有可数值评分的黄金标签；Judge弃权和缺失计未命中。',
              'Alpha只使用有效数值配对，未定义时保留null；不适用不补零。',
              '阻止通过的原因：' + (', '.join(result['unavailable_reasons']) or '无'),
              '同一批30条上的反复提示词优化只能报告校准；另留未参与调参的人工标注样本验证泛化。',
              '哈希校验验证本地记录的一致性，不独立证明人员身份、盲标或服务端模型执行真实性。', '']
    return '\n'.join(lines)

```
