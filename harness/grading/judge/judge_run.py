"""对已有运行进行绑定来源的机器评审，官方判分保持独立。"""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from zoneinfo import ZoneInfo

from harness.grading.coding_rubric import load_rubric, score_review
from harness.grading.hard_grade import _dataset_row
from harness.grading.judge.judge_client import load_config, request_completion
from harness.grading.judge import judge_prompt
from harness.common.paths import ROOT
from harness.reporting import render_judge_report as _report
from harness.grading.score_run import build as analyze_run, digest, dump, object_digest
from harness.common.swebench_artifacts import agent_input

CONFIG_PATH = ROOT / 'config/judge-v1.json'
CODE_FILES = ('harness/reporting.py', 'harness/grading/judge/judge_run.py', 'harness/grading/judge/judge_prompt.py', 'harness/grading/judge/judge_client.py',
              'harness/grading/grade_swebench.py', 'harness/common/swebench_artifacts.py')


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


def prompt_digest():
    return object_digest({'prompt_version': judge_prompt.PROMPT_VERSION,
                          'prompt': judge_prompt.PROMPT_TEXT,
                          'examples_sha256': digest(judge_prompt.EXAMPLES_PATH)})


def _target(output, run_dir):
    output = Path(output).resolve()
    if output.exists():
        raise FileExistsError(f'拒绝使用已有输出：{output}')
    if output.is_relative_to(run_dir) or output.is_relative_to(ROOT / 'data'):
        raise ValueError('Judge 输出不能位于源运行目录或数据集内')
    return output


def _check(sources):
    if any(not Path(p).is_file() or digest(p) != wanted for p, wanted in sources.items()):
        raise ValueError('Judge 分析期间来源发生变化')


def _task(run_dir):
    raw = (run_dir / 'run.json').read_bytes()
    metadata = json.loads(raw)
    sources = {'dataset_source_files': {}}
    row = _dataset_row(metadata, sources)
    task = agent_input(row)
    if metadata.get('base_commit') != task['base_commit']:
        raise ValueError('运行 base_commit 与数据集不一致')
    if 'repo' in metadata and metadata['repo'] != task['repo']:
        raise ValueError('运行仓库与数据集不一致')
    hashes = sources['dataset_source_files']
    hashes[str(run_dir / 'run.json')] = hashlib.sha256(raw).hexdigest()
    return metadata, task, hashes


def _grade(run_dir, metadata):
    if (run_dir / 'grading').exists():
        return  # 禁止覆盖官方结果或缓存。
    if metadata.get('status') != 'patch_exported':
        return  # 失败或未完成的执行不能判为硬分零分。
    python = ROOT / '.venv-swebench/bin/python'
    if not python.is_file():
        raise ValueError('缺少固定版本的官方 SWE-bench Python 环境')
    try:
        result = subprocess.run([str(python), '-m', 'harness.grading.grade_swebench', str(run_dir)],
                                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=metadata.get('config', {}).get('evaluation_timeout_seconds', 1800) + 600)
    except subprocess.TimeoutExpired:
        raise RuntimeError('官方判分超时，请检查运行的判分产物') from None
    if result.returncode != 0:
        raise RuntimeError('官方判分未完成，请检查运行的判分产物')



def _execute(run_dir, output, config_path, *, execute, response_path=None, grade_if_missing=False):
    run_dir = Path(run_dir).resolve()
    output = _target(output, run_dir)
    config_path = Path(config_path).resolve()
    config_sha = digest(config_path)
    config = load_config(config_path)
    if digest(config_path) != config_sha:
        raise ValueError('加载期间 Judge 配置发生变化')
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
                raise ValueError('Judge 分析前来源发生变化')
            sources[path] = expected
        for name, expected in analysis_manifest['implementation_sha256'].items():
            sources[str(ROOT / name)] = expected
        evidence = json.loads((staging / 'analysis/evidence.json').read_text())
        score = json.loads((staging / 'analysis/score.json').read_text())
        if not evidence['trace']['integrity']['structurally_valid']:
            raise ValueError('轨迹结构无效；判分前须修复或归档证据')
        events_bytes = (run_dir / 'events.jsonl').read_bytes()
        if hashlib.sha256(events_bytes).hexdigest() != evidence['trace']['sha256']:
            raise ValueError('Judge 投影前来源发生变化')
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
                # 除可见答案和用量外，丢弃其余服务商字段。
                response = {k: response.get(k) for k in ('content', 'model', 'usage')}
                dump(staging / 'response.json', response)
                review = judge_prompt.parse_response(response['content'], identity=evidence['identity'],
                    hard=evidence['sources']['hard'], trace=evidence['trace'], rubric=rubric,
                    sources=evidence['sources'], model_id=config['model_id'], reviewed_at=now(),
                    projection=request['projection'])
                if request['projection']['needs_review'] and review['trace_assessment']['complete_for_scoring']:
                    review = None
                    raise ValueError('存在已知投影缺口时不能声明完整')
                score = score_review(evidence['sources']['hard'], evidence['trace'], review, rubric,
                                     evidence['identity'], evidence['sources'])
                dump(staging / 'review.json', review)
        except (ValueError, RuntimeError, TypeError, KeyError, OSError) as exc:
            # 禁止序列化任意异常文本：服务商可能回显凭据或正文。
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
            raise FileExistsError('Judge 分析期间出现了同名输出')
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
    parser.add_argument('--response', type=Path, help='仅用于离线回放，不能据此认定模型完成校准')
    parser.add_argument('--grade-if-missing', action='store_true')
    args = parser.parse_args()
    if args.command == 'prepare' and (args.response or args.grade_if_missing):
        parser.error('prepare 不能判分或导入模型响应')
    result = (prepare(args.run_dir, args.output, args.config) if args.command == 'prepare' else
              run(args.run_dir, args.output, args.config, args.response, args.grade_if_missing))
    print(json.dumps({k: result[k] for k in ('status', 'mode', 'model_id', 'calibrated')}, ensure_ascii=False))
    return 1 if result['status'] == 'needs_review' else 0


if __name__ == '__main__':
    raise SystemExit(main())
