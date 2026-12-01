"""Create a new evidence/review artifact from an existing run; never execute an Agent."""

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from zoneinfo import ZoneInfo

from harness.openhands_config import ROOT
from harness.coding_rubric import RUBRIC_PATH, load_rubric, review_template, score_review
from harness.hard_grade import load_hard_grade
from harness.trace_evidence import load_trace

IMPLEMENTATION = ('harness/coding_rubric.py', 'harness/trace_evidence.py',
                  'harness/hard_grade.py', 'harness/score_run.py')


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def object_digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def dump(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def run_evidence(run):
    keys = ('run_id', 'instance_id', 'status', 'execution_status', 'termination_reason',
            'container_cleanup', 'event_counts', 'started_at', 'finished_at', 'model', 'sdk_version')
    result = {key: run[key] for key in keys if key in run}
    budgets = ('max_iterations', 'max_output_tokens', 'request_timeout_seconds',
               'agent_timeout_seconds', 'evaluation_timeout_seconds', 'platform')
    result['config'] = {key: run['config'][key] for key in budgets if key in run.get('config', {})}
    return result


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


def build(run_dir, output, review_path=None):
    run_dir, output = Path(run_dir).resolve(), Path(output).resolve()
    if output.exists():
        raise FileExistsError(f'Refusing existing output: {output}')
    if output.is_relative_to(run_dir) or output.is_relative_to((ROOT / 'data').resolve()):
        raise ValueError('Analysis output cannot be inside source run or datasets')
    run_path, events_path = run_dir / 'run.json', run_dir / 'events.jsonl'
    run_bytes = run_path.read_bytes()
    run = json.loads(run_bytes)
    if not isinstance(run, dict) or not all(isinstance(run.get(k), str) and run[k] for k in ('run_id', 'instance_id')):
        raise ValueError('Missing run or instance identity')
    source_hashes = {str(run_path): hashlib.sha256(run_bytes).hexdigest(), str(RUBRIC_PATH): digest(RUBRIC_PATH)}
    rubric = load_rubric()
    trace = load_trace(events_path, expected_counts=run.get('event_counts'))
    source_hashes[str(events_path)] = trace['sha256']
    hard = load_hard_grade(run_dir, run)
    for key, value in hard['source_files'].items():
        path = str(run_dir / key)
        if path in source_hashes and source_hashes[path] != value:
            raise ValueError('Source evidence changed while reading')
        source_hashes[path] = value
    source_hashes.update(hard['dataset_source_files'])
    implementation = {name: digest(ROOT / name) for name in IMPLEMENTATION}
    identity = {'run_id': run['run_id'], 'instance_id': run['instance_id'],
                'run_sha256': source_hashes[str(run_path)], 'events_sha256': trace['sha256'],
                'rubric_sha256': source_hashes[str(RUBRIC_PATH)], 'hard_evidence_sha256': object_digest(hard),
                'implementation_sha256': object_digest(implementation)}
    template = review_template(identity, rubric, hard['status'])
    review = template
    if review_path is not None:
        review_path = Path(review_path).resolve()
        content = review_path.read_bytes()
        source_hashes[str(review_path)] = hashlib.sha256(content).hexdigest()
        review = json.loads(content)
        if not isinstance(review, dict):
            raise ValueError('Review must be a JSON object')
    sources = {'run': run_evidence(run), 'hard': hard}
    score = score_review(hard, trace, review, rubric, identity, sources)
    evidence = {'identity': identity, 'trace': trace, 'sources': sources,
                'note': 'Observable facts only; private reasoning and raw tool-output text are not exported'}
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.rubric-analysis-', dir=output.parent))
    try:
        dump(staging / 'evidence.json', evidence)
        dump(staging / 'review-template.json', template)
        if review_path is not None:
            dump(staging / 'review.json', review)
        dump(staging / 'score.json', score)
        (staging / 'report.md').write_text(render_report(score, trace), encoding='utf-8')
        manifest = {'analysis_version': 'coding-rubric-analysis-v1', 'rubric_version': rubric['rubric_version'],
                    'created_at': datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(), 'timezone': 'Asia/Shanghai',
                    'source_run_dir': str(run_dir), 'identity': identity, 'source_files_sha256': source_hashes,
                    'implementation_sha256': implementation,
                    'files_sha256': {p.name: digest(p) for p in sorted(staging.iterdir()) if p.is_file()}}
        dump(staging / 'manifest.json', manifest)
        if (any(digest(path) != wanted for path, wanted in source_hashes.items())
                or any(digest(ROOT / path) != wanted for path, wanted in implementation.items())):
            raise ValueError('Input or implementation changed during analysis')
        if output.exists():
            raise FileExistsError('Output appeared during analysis')
        staging.rename(output)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return score


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run_dir', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--review', type=Path)
    args = parser.parse_args()
    result = build(args.run_dir, args.output, args.review)
    print(json.dumps({'output': str(args.output), 'hard_status': result['hard']['status'],
                      'review_status': result['review_status'], 'composite_score': result['composite_score']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
