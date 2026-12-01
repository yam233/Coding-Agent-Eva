"""Source-bound machine review of an existing run; official grading remains separate."""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from zoneinfo import ZoneInfo

from harness.coding_rubric import load_rubric, score_review
from harness.hard_grade import _dataset_row
from harness.judge_client import load_config, request_completion
from harness import judge_prompt
from harness.openhands_config import ROOT
from harness.score_run import build as analyze_run, digest, dump, object_digest
from harness.swebench_artifacts import agent_input

CONFIG_PATH = ROOT / 'config/judge-v1.json'
CODE_FILES = ('harness/judge_run.py', 'harness/judge_prompt.py', 'harness/judge_client.py',
              'harness/grade_swebench.py', 'harness/swebench_artifacts.py')


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


def prompt_digest():
    return object_digest({'prompt_version': judge_prompt.PROMPT_VERSION,
                          'prompt': judge_prompt.PROMPT_TEXT,
                          'examples_sha256': digest(judge_prompt.EXAMPLES_PATH)})


def _target(output, run_dir):
    output = Path(output).resolve()
    if output.exists():
        raise FileExistsError(f'Refusing existing output: {output}')
    if output.is_relative_to(run_dir) or output.is_relative_to(ROOT / 'data'):
        raise ValueError('Judge output cannot be inside source run or datasets')
    return output


def _check(sources):
    if any(not Path(p).is_file() or digest(p) != wanted for p, wanted in sources.items()):
        raise ValueError('Source changed during Judge analysis')


def _task(run_dir):
    raw = (run_dir / 'run.json').read_bytes()
    metadata = json.loads(raw)
    sources = {'dataset_source_files': {}}
    row = _dataset_row(metadata, sources)
    task = agent_input(row)
    if metadata.get('base_commit') != task['base_commit']:
        raise ValueError('Run base_commit differs from dataset')
    if 'repo' in metadata and metadata['repo'] != task['repo']:
        raise ValueError('Run repository differs from dataset')
    hashes = sources['dataset_source_files']
    hashes[str(run_dir / 'run.json')] = hashlib.sha256(raw).hexdigest()
    return metadata, task, hashes


def _grade(run_dir, metadata):
    if (run_dir / 'grading').exists():
        return  # Official results/caches are never overwritten.
    if metadata.get('status') != 'patch_exported':
        return  # Failed/incomplete execution is not a hard zero.
    python = ROOT / '.venv-swebench/bin/python'
    if not python.is_file():
        raise ValueError('Pinned official SWE-bench Python environment is missing')
    try:
        result = subprocess.run([str(python), '-m', 'harness.grade_swebench', str(run_dir)],
                                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=metadata.get('config', {}).get('evaluation_timeout_seconds', 1800) + 600)
    except subprocess.TimeoutExpired:
        raise RuntimeError('Official grading timed out; inspect run grading artifacts') from None
    if result.returncode != 0:
        raise RuntimeError('Official grading did not complete; inspect run grading artifacts')


def _report(manifest, score, failure):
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


def _execute(run_dir, output, config_path, *, execute, response_path=None, grade_if_missing=False):
    run_dir = Path(run_dir).resolve()
    output = _target(output, run_dir)
    config_path = Path(config_path).resolve()
    config_sha = digest(config_path)
    config = load_config(config_path)
    if digest(config_path) != config_sha:
        raise ValueError('Judge config changed while loading')
    metadata, task, sources = _task(run_dir)
    if grade_if_missing:
        _grade(run_dir, metadata)
    sources[str(config_path)] = config_sha
    for path in [judge_prompt.EXAMPLES_PATH, *(ROOT / p for p in CODE_FILES)]:
        sources[str(path)] = digest(path)
    mode = 'replay' if response_path is not None else 'live' if execute else 'prepare'
    response_bytes = None
    if response_path is not None:
        response_path = Path(response_path).resolve()
        response_bytes = response_path.read_bytes()
        sources[str(response_path)] = hashlib.sha256(response_bytes).hexdigest()
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.judge-', dir=output.parent))
    failure, request, response, review = None, None, None, None
    stage = 'prepare'
    try:
        analyze_run(run_dir, staging / 'analysis')
        analysis_manifest = json.loads((staging / 'analysis/manifest.json').read_text())
        for path, expected in analysis_manifest['source_files_sha256'].items():
            if path in sources and sources[path] != expected:
                raise ValueError('Source changed before Judge analysis')
            sources[path] = expected
        for name, expected in analysis_manifest['implementation_sha256'].items():
            sources[str(ROOT / name)] = expected
        evidence = json.loads((staging / 'analysis/evidence.json').read_text())
        score = json.loads((staging / 'analysis/score.json').read_text())
        if not evidence['trace']['integrity']['structurally_valid']:
            raise ValueError('Trace is structurally invalid; repair/archive evidence before judging')
        events_bytes = (run_dir / 'events.jsonl').read_bytes()
        if hashlib.sha256(events_bytes).hexdigest() != evidence['trace']['sha256']:
            raise ValueError('Source changed before Judge projection')
        events = [json.loads(line) for line in events_bytes.decode('utf-8').splitlines()]
        rubric = load_rubric()
        dump(staging / 'task.json', task)
        dump(staging / 'evidence.json', evidence)
        (staging / 'events.jsonl').write_bytes(events_bytes)
        try:
            request = judge_prompt.build_request(task['problem_statement'], events, evidence['identity'],
                evidence['sources']['hard'], rubric, run_evidence=evidence['sources']['run'],
                max_input_bytes=config['max_input_bytes'])
            dump(staging / 'request.json', request)
            if execute:
                stage = 'response_import' if mode == 'replay' else 'model_request'
                if response_bytes is not None:
                    imported = json.loads(response_bytes)
                    response = imported if isinstance(imported, dict) and 'content' in imported else {
                        'content': json.dumps(imported, ensure_ascii=False),
                        'model': config['model_id'], 'usage': None}
                else:
                    response = request_completion(request['messages'], config)
                stage = 'response_validation'
                # Discard any provider fields other than visible answer and usage.
                response = {k: response.get(k) for k in ('content', 'model', 'usage')}
                dump(staging / 'response.json', response)
                review = judge_prompt.parse_response(response['content'], identity=evidence['identity'],
                    hard=evidence['sources']['hard'], trace=evidence['trace'], rubric=rubric,
                    sources=evidence['sources'], model_id=config['model_id'], reviewed_at=now(),
                    projection=request['projection'])
                if request['projection']['needs_review'] and review['trace_assessment']['complete_for_scoring']:
                    review = None
                    raise ValueError('Known projection gaps cannot be declared complete')
                score = score_review(evidence['sources']['hard'], evidence['trace'], review, rubric,
                                     evidence['identity'], evidence['sources'])
                dump(staging / 'review.json', review)
        except (ValueError, RuntimeError, TypeError, KeyError, OSError) as exc:
            # Never serialize arbitrary exception text: providers may echo credentials/body.
            failure = {'stage': stage, 'type': type(exc).__name__, 'scores_imputed': False}
            for field in ('status_code', 'reason'):
                value = getattr(exc, field, None)
                if field == 'status_code' and type(value) is int:
                    failure[field] = value
            dump(staging / 'failure.json', failure)
        status = 'request_prepared' if not execute else 'scored_candidate'
        if failure or (request and request['projection']['needs_review']) or (review and (review['trace_assessment']['complete_for_scoring'] is not True
                                 or any(d['status'] == 'insufficient_evidence' for d in review['dimensions'].values()))):
            status = 'needs_review'
        dump(staging / 'score.json', score)
        manifest = {'judge_version': 'coding-judge-v1', 'stage': 'judge_result' if execute else 'judge_request',
                    'status': status, 'mode': mode, 'created_at': now(), 'timezone': 'Asia/Shanghai',
                    'identity': evidence['identity'], 'source_run_dir': str(run_dir),
                    'judge_config_path': str(config_path), 'judge_config_sha256': sources[str(config_path)],
                    'prompt_version': judge_prompt.PROMPT_VERSION, 'prompt_sha256': prompt_digest(),
                    'input_sha256': request['input_sha256'] if request else None,
                    'model_id': config['model_id'], 'returned_model': response.get('model') if response else None,
                    'example_instance_ids': request.get('example_instance_ids', []) if request else [],
                    'source_files_sha256': sources, 'calibrated': False, 'gold_exported': False,
                    'full_replacement_approved': False}
        (staging / 'report.md').write_text(_report(manifest, score, failure), encoding='utf-8')
        manifest['files_sha256'] = {p.relative_to(staging).as_posix(): digest(p)
                                    for p in sorted(staging.rglob('*')) if p.is_file()}
        dump(staging / 'manifest.json', manifest)
        _check(sources)
        if output.exists():
            raise FileExistsError('Output appeared during Judge analysis')
        staging.rename(output)
        return manifest
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def prepare(run_dir, output, config_path=CONFIG_PATH):
    return _execute(run_dir, output, config_path, execute=False)


def run(run_dir, output, config_path=CONFIG_PATH, response_path=None, grade_if_missing=False):
    return _execute(run_dir, output, config_path, execute=True, response_path=response_path,
                    grade_if_missing=grade_if_missing)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('prepare', 'run'))
    parser.add_argument('run_dir', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--config', default=CONFIG_PATH, type=Path)
    parser.add_argument('--response', type=Path, help='Offline replay only; never establishes model calibration')
    parser.add_argument('--grade-if-missing', action='store_true')
    args = parser.parse_args()
    if args.command == 'prepare' and (args.response or args.grade_if_missing):
        parser.error('prepare cannot grade or import a model response')
    result = (prepare(args.run_dir, args.output, args.config) if args.command == 'prepare' else
              run(args.run_dir, args.output, args.config, args.response, args.grade_if_missing))
    print(json.dumps({k: result[k] for k in ('status', 'mode', 'model_id', 'calibrated')}, ensure_ascii=False))
    return 1 if result['status'] == 'needs_review' else 0


if __name__ == '__main__':
    raise SystemExit(main())
