"""Source-bound machine review of an existing run; official grading remains separate."""
import argparse
from contextlib import ExitStack
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from time import monotonic
from zoneinfo import ZoneInfo

from harness.grading.coding_rubric import load_rubric, score_review
from harness.grading.hard_grade import _dataset_row, load_hard_grade
from harness.grading.judge.judge_client import JudgeInputLimit, load_config, request_completion, visible_response
from harness.grading.judge.judge_version import JudgeVersion
from harness.grading.judge.judge_replay import replay_binding
from harness.grading.judge import attempts, cache, judge_prompt, policy
from harness.runtime.run_gold_task import agent_condition
from harness.runtime.usage import fingerprint, normalize_usage, strict_json
from harness.common.paths import ROOT
from harness.reporting import render_judge_report as _report
from harness.grading.score_run import build as analyze_run, digest, dump, object_digest
from harness.common.swebench_artifacts import agent_input

CONFIG_PATH = ROOT / 'config/judge-v1.json'
CODE_FILES = ('harness/reporting.py', 'harness/grading/judge/judge_run.py', 'harness/grading/judge/judge_prompt.py', 'harness/grading/judge/judge_client.py',
              'harness/grading/judge/judge_replay.py', 'harness/grading/judge/attempts.py', 'harness/grading/judge/cache.py', 'harness/grading/judge/policy.py', 'harness/runtime/usage.py',
              'harness/runtime/terminal_policy.py', 'harness/grading/grade_swebench.py', 'harness/common/swebench_artifacts.py')


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


prompt_digest = judge_prompt.prompt_digest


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
        result = subprocess.run([str(python), '-m', 'harness.grading.grade_swebench', str(run_dir)],
                                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=metadata.get('config', {}).get('evaluation_timeout_seconds', 1800) + 600)
    except subprocess.TimeoutExpired:
        raise RuntimeError('Official grading timed out; inspect run grading artifacts') from None
    if result.returncode != 0:
        raise RuntimeError('Official grading did not complete; inspect run grading artifacts')



def _execute(run_dir, output, config_path, *, execute, response_path=None, grade_if_missing=False,
             admission=None, purpose='candidate', calibration=None, cache_dir=None, fresh_candidate=False, _result_location=None, _batch_cache=None, _response_sha256=None):
    run_dir = Path(run_dir).resolve()
    output = _target(output, run_dir)
    config_path = Path(config_path).resolve()
    config_sha = digest(config_path)
    config = load_config(config_path)
    version = JudgeVersion(config)
    if digest(config_path) != config_sha:
        raise ValueError('Judge config changed while loading')
    metadata, task, sources = _task(run_dir)
    mode = 'replay' if response_path is not None else 'live' if execute else 'prepare'
    condition = policy.condition(config_path)
    if mode == 'live':
        if admission is None:
            admission = policy.Admission([(run_dir, config_path)], purpose=purpose, calibration=calibration)
        elif type(admission) is not policy.Admission or calibration is not None or purpose != 'candidate':
            raise ValueError('Specify one shared Judge admission or an operation purpose')
        admission.check(run_dir, config_path)
        purpose = admission.purpose
        if fresh_candidate and purpose != 'candidate':
            raise ValueError('Only selected candidate trials can request a fresh result')
        cache_dir = cache.directory(cache_dir, (run_dir, output, ROOT / 'data', config_path, *admission.source_bundles))
    elif fresh_candidate or admission is not None or calibration is not None or purpose != 'candidate':
        raise ValueError('Paid operation options require live mode')
    if grade_if_missing:
        _grade(run_dir, metadata)
    sources[str(config_path)] = config_sha
    for path in [policy.POLICY_PATH, *version.source_paths, *(ROOT / p for p in CODE_FILES)]:
        sources[str(path)] = digest(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.judge-', dir=output.parent))
    failure, request, response, review = None, None, None, None
    stage = 'prepare'
    key, wire_hash, origin, attempt_id = None, None, None, None
    stack = ExitStack()
    attempt = None
    transport_started = None
    transport_elapsed = None
    legacy_bare = False
    replay_kind = None

    def parse_review(content):
        return version.parse(content, identity=evidence['identity'], hard=evidence['sources']['hard'],
                             trace=evidence['trace'], rubric=rubric, sources=evidence['sources'],
                             model_id=config['model_id'], reviewed_at=now(),
                             request=request, events=events, terminal=terminal)

    def check_evidence():
        _check(sources)
        # An official report can appear after preparation. Files absent from the
        # original hash inventory require an explicit re-read of the verdict.
        if load_hard_grade(run_dir, metadata) != evidence['sources']['hard']:
            raise ValueError('Official hard evidence changed during Judge analysis')

    def check_target():
        check_evidence()
        # The actual request is fixed once serialized. Re-read dynamic terminal
        # dependencies (including absent files), condition and body identity
        # against the source-bound task/evidence after any pilot verification.
        terminal_now, hashes_now = judge_prompt.terminal_evidence(run_dir, metadata, events, {})
        current = cache.request_fingerprints(request, config, policy.condition(config_path), task, evidence, hashes_now)
        if terminal_now != terminal or current != (key, wire_hash):
            raise ValueError('Judge target request changed before transport')

    def before_send():
        nonlocal attempt, attempt_id, stage, transport_started
        admission.consume(run_dir, config_path, key, check_target=check_target)
        attempt = attempts.begin(cache_dir, identity=evidence['identity'], source=run_dir,
                                 result=_result_location or output, condition=condition, purpose=purpose,
                                 agent_condition_sha256=fingerprint(agent_condition(metadata)),
                                 judge_version=version.version, prompt_version=version.prompt_version, cache_key=key, wire_sha256=wire_hash)
        attempt_id = attempt[1]['attempt_id']
        stage = 'model_request'
        transport_started = monotonic()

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
        events_bytes = (run_dir / 'events.jsonl').read_bytes()
        if hashlib.sha256(events_bytes).hexdigest() != evidence['trace']['sha256']:
            raise ValueError('Source changed before Judge projection')
        rubric = load_rubric()
        dump(staging / 'task.json', task)
        dump(staging / 'evidence.json', evidence)
        (staging / 'events.jsonl').write_bytes(events_bytes)
        try:
            stage = 'trace_integrity'
            if not evidence['trace']['integrity']['structurally_valid']:
                raise ValueError('Structurally invalid trace requires review')
            events = [json.loads(line) for line in events_bytes.decode('utf-8').splitlines()]
            stage = 'terminal_evidence'
            terminal, sidecars = judge_prompt.terminal_evidence(run_dir, metadata, events, sources)
            stage = 'prepare'
            request = version.build(task['problem_statement'], events, evidence['identity'],
                evidence['sources']['hard'], rubric, run_evidence=evidence['sources']['run'],
                terminal=terminal)
            dump(staging / 'request.json', request)
            key, wire_hash = cache.request_fingerprints(request, config, condition, task, evidence, sidecars)
            if execute:
                stage = 'response_import' if mode == 'replay' else 'cache_lookup'
                entry_path = None
                if response_path is not None:
                    response_path = Path(response_path).resolve()
                    with response_path.open('rb') as handle:
                        response_bytes = handle.read(config['max_response_bytes'] + 1)
                    if len(response_bytes) > config['max_response_bytes']:
                        raise ValueError('Imported Judge response exceeds the configured byte limit')
                    sources[str(response_path)] = hashlib.sha256(response_bytes).hexdigest()
                    if _response_sha256 is not None and sources[str(response_path)] != _response_sha256:
                        raise ValueError('Replay response changed after comparison preparation')
                    binding = replay_binding(response_path, staging, {
                        'max_response_bytes': config['max_response_bytes'], 'identity': evidence['identity'],
                        'source_run_dir': str(run_dir), 'judge_config_sha256': config_sha,
                        'model_id': config['model_id'], 'prompt_version': version.prompt_version, 'prompt_sha256': version.prompt_digest(),
                        'input_sha256': request['input_sha256'], 'cache_key': key, 'wire_sha256': wire_hash, 'condition': condition})
                    if binding['sha256'] != sources[str(response_path)]:
                        raise ValueError('Replay source changed')
                    replay_kind = binding['kind']
                    imported = strict_json(response_bytes)
                    if isinstance(imported, dict) and 'content' in imported:
                        incoming = imported
                    elif (not version.concise and isinstance(imported, dict)
                          and set(imported) == {'trace_assessment', 'dimensions', 'attribution'}):
                        # Bare v1 has no designated visible-text field. Validate every nested
                        # field before the review becomes eligible for public response storage.
                        content = json.dumps(imported, ensure_ascii=False)
                        review = parse_review(content)
                        incoming = {'content': content, 'model': config['model_id']}
                        legacy_bare = True
                    else:
                        raise ValueError('Expected a public Judge response envelope or strict bare v1 review')
                else:
                    entry_path = stack.enter_context(cache.locked(cache_dir, key))
                    admission.check(run_dir, config_path, key)
                    check_evidence()
                    entry = None if fresh_candidate else cache.read(entry_path, key)
                    if entry is not None:
                        mode, origin, incoming = 'cache_reused', entry['origin'], entry['response']
                    else:
                        stage = 'before_transport'
                        try:
                            incoming = request_completion(request['messages'], config, before_send=before_send)
                        except (ValueError, RuntimeError, TypeError, KeyError, OSError) as exc:
                            if attempt is not None:
                                receipt = getattr(exc, 'receipt', {})
                                attempts.settle(attempt, receipt.get('usage_normalized', normalize_usage(None)))
                            raise
                        finally:
                            if transport_started is not None:
                                transport_elapsed = monotonic() - transport_started
                        if attempt_id is None:
                            raise RuntimeError('Missing paid transport admission')
                stage = 'response_validation'
                response = visible_response(incoming)
                if mode == 'live':
                    attempts.settle(attempt, response['usage_normalized'])
                    origin = {'mode': 'live', 'purpose': purpose, 'cache_key': key, 'attempt_id': attempt_id,
                              'source_run_dir': str(run_dir), 'result_dir': str(_result_location or output),
                              'input_sha256': request['input_sha256'], 'timestamp': now(), 'response_sha256': object_digest(response),
                              'parser_sha256': sources[str(ROOT / 'harness/grading/judge/judge_prompt.py')]}
                dump(staging / 'response.json', response)
                if admission and not admission.accepts_returned_model(config_path, response['model']):
                    stage = 'pilot_model_drift'
                    raise ValueError('Pilot response differs from the calibrated model')
                if response['finish_reason'] != 'stop' and not legacy_bare:
                    raise ValueError('Incomplete Judge response')
                if not legacy_bare:
                    review = parse_review(response['content'])
                if request['projection']['needs_review'] and review['trace_assessment']['complete_for_scoring']:
                    review = None
                    raise ValueError('Known projection gaps cannot be declared complete')
                score = score_review(evidence['sources']['hard'], evidence['trace'], review, rubric,
                                     evidence['identity'], evidence['sources'])
                dump(staging / 'review.json', review)
        except (ValueError, RuntimeError, TypeError, KeyError, OSError) as exc:
            # Never serialize arbitrary exception text: providers may echo credentials/body.
            failure = {'stage': stage, 'type': type(exc).__name__, 'scores_imputed': False}
            if isinstance(exc, JudgeInputLimit):
                failure.update(exc.details)
                if request is not None:
                    # Canonical messages fit; the additional wire envelope crossed the limit.
                    projection = request['projection']
                    failure.update(projection_issues=projection['issues'],
                                   observation_omissions=projection.get('observation_omissions', []))
            if type(getattr(exc, 'status_code', None)) is int:
                failure['status_code'] = exc.status_code
            failed_receipt = getattr(exc, 'receipt', None)
            if attempt_id and failed_receipt:
                response = visible_response(failed_receipt)
                if response['model'] is not None and not admission.accepts_returned_model(config_path, response['model']):
                    failure['stage'] = 'pilot_model_drift'
                dump(staging / 'response.json', response)
            dump(staging / 'failure.json', failure)
        status = 'request_prepared' if not execute else 'scored_candidate'
        if failure or (request and request['projection']['needs_review']) or (review and (review['trace_assessment']['complete_for_scoring'] is not True
                                 or any(d['status'] == 'insufficient_evidence' for d in review['dimensions'].values()))):
            status = 'needs_review'
        receipt = {'version': 'judge-execution-receipt-v1', 'mode': mode,
                   'purpose': purpose if admission else mode, 'transport_attempted': attempt_id is not None,
                   'attempt_id': attempt_id, 'cache_key': key, 'origin': origin}
        dump(staging / 'receipt.json', receipt)
        dump(staging / 'score.json', score)
        manifest = {'judge_version': version.version, 'stage': 'judge_result' if execute else 'judge_request',
                    'status': status, 'mode': mode, 'purpose': receipt['purpose'], 'cache_key': key,
                    'policy_sha256': condition['policy_sha256'], 'condition': condition, 'wire_sha256': wire_hash,
                    'phase_elapsed_seconds': {'transport': transport_elapsed}, 'replay_kind': replay_kind,
                    'created_at': now(), 'timezone': 'Asia/Shanghai',
                    'identity': evidence['identity'], 'source_run_dir': str(run_dir),
                    'judge_config_path': str(config_path), 'judge_config_sha256': sources[str(config_path)],
                    'prompt_version': version.prompt_version, 'prompt_sha256': version.prompt_digest(),
                    'input_sha256': request['input_sha256'] if request else None,
                    'model_id': config['model_id'], 'returned_model': response.get('model') if response else None,
                    'example_instance_ids': request.get('example_instance_ids', []) if request else [],
                    'source_files_sha256': sources, 'calibrated': False, 'gold_exported': False,
                    'full_replacement_approved': False}
        (staging / 'report.md').write_text(_report(manifest, score, failure), encoding='utf-8')
        manifest['files_sha256'] = {p.relative_to(staging).as_posix(): digest(p)
                                    for p in sorted(staging.rglob('*')) if p.is_file()}
        dump(staging / 'manifest.json', manifest)
        check_evidence()
        if output.exists():
            raise FileExistsError('Output appeared during Judge analysis')
        staging.rename(output)
        if _batch_cache is not None:
            _batch_cache.bind_child(output, manifest, check_target if key is not None else check_evidence)
        if status == 'scored_candidate' and mode == 'live':
            if _batch_cache is None:
                cache.publish(entry_path, key, response, origin)
            else:
                _batch_cache.defer(stack, entry_path, key, response, origin)
        return manifest
    finally:
        stack.close()
        if staging.exists():
            shutil.rmtree(staging)


def prepare(run_dir, output, config_path=CONFIG_PATH):
    return _execute(run_dir, output, config_path, execute=False)


def run(run_dir, output, config_path=CONFIG_PATH, response_path=None, grade_if_missing=False, *,
        admission=None, purpose='candidate', calibration=None, cache_dir=None, fresh_candidate=False, _result_location=None, _batch_cache=None, _response_sha256=None):
    return _execute(run_dir, output, config_path, execute=True, response_path=response_path,
                    grade_if_missing=grade_if_missing, admission=admission, purpose=purpose,
                    calibration=calibration, cache_dir=cache_dir, fresh_candidate=fresh_candidate, _result_location=_result_location,
                    _batch_cache=_batch_cache, _response_sha256=_response_sha256)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('prepare', 'run'))
    parser.add_argument('run_dir', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--config', default=CONFIG_PATH, type=Path)
    parser.add_argument('--response', type=Path, help='Offline replay only; never establishes model calibration')
    parser.add_argument('--grade-if-missing', action='store_true')
    policy.cli_arguments(parser)
    args = parser.parse_args()
    if args.command == 'prepare' and (args.response or args.grade_if_missing or args.fresh_candidate or args.calibration or args.purpose != 'candidate'):
        parser.error('prepare cannot grade or import a model response')
    result = (prepare(args.run_dir, args.output, args.config) if args.command == 'prepare' else
              run(args.run_dir, args.output, args.config, args.response, args.grade_if_missing,
                  purpose=args.purpose, calibration=args.calibration, cache_dir=args.cache_dir, fresh_candidate=args.fresh_candidate))
    print(json.dumps({k: result[k] for k in ('status', 'mode', 'model_id', 'calibrated')}, ensure_ascii=False))
    return 1 if result['status'] == 'needs_review' else 0


if __name__ == '__main__':
    raise SystemExit(main())
