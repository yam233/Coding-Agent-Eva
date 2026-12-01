"""Run the fixed gold30 experiment serially with resumable, per-case records.

This command really calls the configured Agent and official grader. It never
reruns an existing run.json, guesses a hard result, or invokes an LLM Judge.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import signal
import time
from zoneinfo import ZoneInfo

from harness.grading.hard_grade import load_hard_grade
from harness.common.paths import ROOT
from harness.datasets.prepare_gold import OUTPUT, read_candidates


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_agent_environment(path):
    """Bind a Docker-only profile without changing the coordinator environment."""
    if path is None:
        return None, None
    path = Path(path).resolve()
    raw = path.read_bytes()

    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('Duplicate Agent environment setting')
            value[key] = item
        return value

    profile = json.loads(raw, object_pairs_hook=unique)
    allowed = {'DOCKER_CONFIG', 'DOCKER_HOST', 'DOCKER_CONTEXT'}
    if not isinstance(profile, dict) or set(profile) - allowed:
        raise ValueError('Agent environment supports only Docker configuration settings')
    if any(value is not None and (not isinstance(value, str) or not value.strip() or '\x00' in value)
           for value in profile.values()):
        raise ValueError('Agent environment values must be nonempty strings or null for removal')
    if profile.get('DOCKER_HOST') and profile.get('DOCKER_CONTEXT'):
        raise ValueError('Agent environment cannot select both Docker host and context')
    env = dict(os.environ)
    for key, value in profile.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    # Docker context takes precedence over DOCKER_HOST; do not inherit a context
    # when this profile deliberately pins a daemon endpoint.
    if profile.get('DOCKER_HOST'):
        env.pop('DOCKER_CONTEXT', None)
    directory = Path(env.get('DOCKER_CONFIG') or str(Path(env.get('HOME', str(Path.home()))) / '.docker'))
    directory = (directory if directory.is_absolute() else ROOT / directory).resolve()
    if 'DOCKER_CONFIG' in env:
        env['DOCKER_CONFIG'] = str(directory)
    config = directory / 'config.json'
    if config.exists() and not config.is_file():
        raise ValueError('Docker configuration must be a file')
    binding = {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest(),
               'docker_config': {'path': str(config), 'sha256': digest(config) if config.is_file() else None}}
    return env, binding


def verify_agent_environment(binding):
    if binding is None:
        return
    for source in (binding, binding['docker_config']):
        path = Path(source['path'])
        if path.exists() and not path.is_file():
            raise RuntimeError('Agent environment source is no longer a file')
        actual = digest(path) if path.is_file() else None
        if actual != source['sha256']:
            raise RuntimeError('Agent environment source changed during execution')


def dump(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temp.replace(path)


def load_registry(path):
    value = json.loads(Path(path).read_text())
    rows, _ = read_candidates()
    if value.get('candidate_manifest_sha256') != digest(OUTPUT / 'manifest.json'):
        raise ValueError('Registry belongs to a different candidate snapshot')
    records = value.get('instances', [])
    if (len(records) != 30 or {r.get('instance_id') for r in records} != {r['instance_id'] for r in rows}):
        raise ValueError('Registry must cover exactly the 30 selected instances')
    for record in records:
        manifest = record.get('amd64_manifest', {})
        raw = manifest.get('raw_json', manifest.get('raw'))
        wanted = manifest.get('digest')
        if (record.get('status') != 'resolved' or not isinstance(raw, str)
                or wanted != 'sha256:' + hashlib.sha256(raw.encode()).hexdigest()
                or not record.get('pinned_ref', '').endswith('@' + wanted)):
            raise ValueError('Registry AMD64 manifest is not integrity-pinned')
    index = {r['instance_id']: r for r in records}
    return [index[row['instance_id']] for row in rows]


def task_config(record):
    provenance = json.loads((ROOT / 'config/swebench-agent-binary.json').read_text())
    return {'derived_dataset': 'data/processed/gold-candidate-v1', 'instance_id': record['instance_id'],
            'platform': 'linux/amd64', 'official_image': record['pinned_ref'],
            'agent_image_tag': 'coding-agent-eval/gold30-' + record['instance_id'].replace('__', '-') + ':v1',
            'agent_binary_sha256': provenance['binary_sha256'], 'temperature': 0,
            'max_iterations': 60, 'max_output_tokens': 4096, 'request_timeout_seconds': 120,
            'agent_timeout_seconds': 1200, 'evaluation_timeout_seconds': 1800, 'swebench_version': '4.1.0'}


def load_execution_policy(path):
    path = Path(path).resolve()
    raw = path.read_bytes()
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('Unexpected execution policy schema')
    five_minutes = value.get('version') == 'gold30-execution-policy-v2'
    limits = {'model_request_max_attempts': 3, 'model_request_budget_seconds': 115,
              'agent_timeout_seconds': 300 if five_minutes else 600, 'idle_timeout_seconds': 300,
              'image_prepare_timeout_seconds': 600, 'evaluation_timeout_seconds': 600}
    fields = {*limits, 'version', 'proxy_url', 'first_instances'}
    if five_minutes:
        fields.add('apt_mirror')
    if (set(value) != fields
            or value.get('version') not in ('gold30-execution-policy-v1', 'gold30-execution-policy-v2')):
        raise ValueError('Unexpected execution policy schema')
    if five_minutes and value['apt_mirror'] != 'https://mirrors.aliyun.com/ubuntu/':
        raise ValueError('Execution policy requires the verified Ubuntu mirror')
    for key, cap in limits.items():
        if type(value[key]) is not int or not 0 < value[key] <= cap:
            raise ValueError('Execution policy budget outside bounded range: ' + key)
    if value['idle_timeout_seconds'] > value['agent_timeout_seconds']:
        raise ValueError('Idle deadline cannot exceed the Agent deadline')
    proxy = value['proxy_url']
    if proxy is not None and (not isinstance(proxy, str) or not re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}', proxy)):
        raise ValueError('Proxy must be an explicit localhost HTTP endpoint or null')
    if not isinstance(value['first_instances'], list) or any(not isinstance(x, str) for x in value['first_instances']):
        raise ValueError('First instances must be a list of instance IDs')
    return value, {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()}


def apply_execution_policy(cfg, policy):
    return dict(cfg, model_transport='host-relay-v1', model_proxy_url=policy['proxy_url'],
                request_max_attempts=policy['model_request_max_attempts'],
                request_total_timeout_seconds=policy['model_request_budget_seconds'],
                agent_timeout_seconds=policy['agent_timeout_seconds'],
                idle_timeout_seconds=policy['idle_timeout_seconds'],
                evaluation_timeout_seconds=policy['evaluation_timeout_seconds'])


def order_records(records, first):
    lookup = {r['instance_id']: r for r in records}
    if len(first) != len(set(first)) or any(key not in lookup for key in first):
        raise ValueError('Priority order must name distinct selected instances')
    return [lookup[key] for key in first] + [r for r in records if r['instance_id'] not in first]


def load_seed_runs(path, records):
    """Reuse explicit, valid historical results without rerunning or copying them."""
    if path is None:
        return {}, {}
    path = Path(path).resolve()
    mapping = json.loads(path.read_text())
    if not isinstance(mapping, dict) or set(mapping) != {r['instance_id'] for r in records}:
        raise ValueError('Seed map must contain exactly the selected 30 instances')
    sources, selected = {str(path): digest(path)}, {}
    for key, name in mapping.items():
        if name is None:
            continue
        if not isinstance(name, str) or not name:
            raise ValueError('Seed run must be a directory path or null')
        folder = Path(name).resolve()
        metadata = folder / 'run.json'
        run = json.loads(metadata.read_text())
        if (run.get('instance_id') != key or run.get('status') != 'patch_exported'
                or run.get('container_cleanup') != 'passed'):
            raise ValueError('Seed run is not a finalized matching execution')
        hard = load_hard_grade(folder, run)
        if hard['status'] not in ('resolved', 'unresolved'):
            raise ValueError('Seed run has no valid official grade')
        for name in ('run.json', 'events.jsonl', 'task.json', 'patch.diff', 'predictions.jsonl'):
            sources[str(folder / name)] = digest(folder / name)
        sources.update({str(folder / name): wanted for name, wanted in hard['source_files'].items()})
        sources.update(hard['dataset_source_files'])
        selected[key] = {'stage': 'completed', 'run_dir': str(folder), 'run_id': run['run_id'],
                         'hard_status': hard['status'], 'resolved': hard['resolved'],
                         'reused_historical_run': True, 'execution_config': run['config']}
    verify_sources(sources)
    return selected, sources


def verify_sources(sources):
    if any(not Path(path).is_file() or digest(path) != expected for path, expected in sources.items()):
        raise ValueError('Bound execution source changed')


@contextmanager
def execution_lock(output):
    output = Path(output).resolve()
    if output.is_relative_to(ROOT / 'data'):
        raise ValueError('Experiment output must be outside datasets')
    output.mkdir(parents=True, exist_ok=True)
    with (output / '.execution.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another coordinator owns this experiment') from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def has_recorded_run(folder):
    return (Path(folder) / 'run.json').is_file()


def new_cache_ids(before, after):
    return sorted(r['ID'] for r in after if r['ID'] not in before and r.get('Reclaimable') is True)


def cache_records():
    text = subprocess.check_output(['docker', 'buildx', 'du', '--format', 'json'], text=True, timeout=60)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def inspect_image(ref):
    p = subprocess.run(['docker', 'image', 'inspect', ref], capture_output=True, text=True, timeout=60)
    return json.loads(p.stdout)[0] if p.returncode == 0 else None


def verify_grader_cleanup(run):
    """Require absence of the exact container named by pinned SWE-bench 4.1.0."""
    name = f"sweb.eval.{run['instance_id'].lower()}.{run['run_id']}"
    result = subprocess.run(['docker', 'ps', '--all', '--format', '{{.Names}}'],
                            capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError('Unable to verify official grader container cleanup')
    if name in result.stdout.splitlines():
        raise RuntimeError('Official grader container still exists')
    return name


def command(args, log, timeout, env=None):
    Path(log).parent.mkdir(parents=True, exist_ok=True)
    with Path(log).open('a') as out:
        out.write(json.dumps({'started_at': now(), 'command': args}) + '\n'); out.flush()
        try:
            options = {} if env is None else {'env': env}
            result = subprocess.run(args, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, timeout=timeout, **options)
            return result.returncode
        except subprocess.TimeoutExpired:
            out.write('\nOuter command timeout; inspect owned process/container before retry.\n')
            return 124


def bounded_command(args, log, timeout, env=None):
    """End the owned subprocess group on timeout; never silently restart it."""
    Path(log).parent.mkdir(parents=True, exist_ok=True)
    with Path(log).open('a') as out:
        out.write(json.dumps({'started_at': now(), 'command': args, 'timeout_seconds': timeout}) + '\n')
        out.flush()
        process = subprocess.Popen(args, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                                   env=env, start_new_session=True)
        try:
            return process.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=45)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            out.write('\nOwned process group stopped; investigate daemon-side resources before another attempt.\n')
            return 124


def prepare_image(record, cfg, case):
    image_record = case / 'images.json'
    old = json.loads(image_record.read_text()) if image_record.exists() else {}
    if inspect_image(cfg['official_image']) is None:
        code = command(['docker', 'pull', '--platform', 'linux/amd64', cfg['official_image']], case / 'pull.log', 1800)
        if code:
            raise RuntimeError('Official image pull failed')
    official = inspect_image(cfg['official_image'])
    if official is None or official['Architecture'] != 'amd64':
        raise ValueError('Expected pinned AMD64 official image')
    agent = inspect_image(cfg['agent_image_tag'])
    if agent is None:
        before = {r['ID'] for r in cache_records()}
        code = command(['docker', 'build', '--platform', 'linux/amd64', '--build-context',
                        'agent=.cache/agent-binary-context', '--build-arg', 'TASK_IMAGE=' + cfg['official_image'],
                        '--metadata-file', str(case / 'build-metadata.json'), '-t', cfg['agent_image_tag'],
                        'docker/swebench-agent'], case / 'build.log', 1800)
        after = cache_records()
        old['created_cache_ids'] = sorted(set(old.get('created_cache_ids', [])) | set(new_cache_ids(before, after)))
        dump(image_record, old)
        if code:
            raise RuntimeError('Agent image build failed')
        agent = inspect_image(cfg['agent_image_tag'])
    if agent is None or agent['RootFS']['Layers'][:len(official['RootFS']['Layers'])] != official['RootFS']['Layers']:
        raise ValueError('Derived Agent image does not extend the pinned official image')
    old.update(official=official, agent=agent, pinned_ref=record['pinned_ref'])
    dump(image_record, old)


def cleanup_images(record, cfg, case, deadline_seconds=None):
    """Only exact task-specific refs and newly recorded build cache IDs are removed."""
    alias = record['tag_ref'].rsplit(':', 1)[0] + ':harness-' + record['amd64_manifest']['digest'][7:23]
    refs = [cfg['agent_image_tag'], alias, record['pinned_ref'], record['tag_ref']]
    if 'tag_manifest' in record:
        refs.append(record['tag_ref'].rsplit(':', 1)[0] + '@' + record['tag_manifest']['digest'])
    outcomes = []
    deadline = time.monotonic() + deadline_seconds if deadline_seconds else None
    def remove(args):
        if deadline is None:
            return command(args, case / 'cleanup.log', 120)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            dump(case / 'cleanup.json', {'finished_at': now(), 'outcomes': outcomes, 'status': 'deadline_exhausted'})
            raise TimeoutError('Image cleanup deadline exhausted')
        code = bounded_command(args, case / 'cleanup.log', min(15, remaining))
        if code == 124:
            dump(case / 'cleanup.json', {'finished_at': now(), 'outcomes': outcomes, 'status': 'command_timeout'})
            raise TimeoutError('Image cleanup command timed out')
        return code
    for ref in dict.fromkeys(refs):
        code = remove(['docker', 'image', 'rm', ref])
        outcomes.append({'reference': ref, 'exit_code': code})
        if deadline is not None and code:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Image cleanup verification deadline exhausted')
            check = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', ref],
                                   capture_output=True, text=True, timeout=min(5, remaining))
            if check.returncode == 0 or 'No such image' not in check.stderr:
                dump(case / 'cleanup.json', {'finished_at': now(), 'outcomes': outcomes, 'status': 'unverified'})
                raise RuntimeError('Task image cleanup could not be confirmed')
    image_path = case / 'images.json'
    images = json.loads(image_path.read_text()) if image_path.exists() else {}
    for cache_id in images.get('created_cache_ids', []):
        code = remove(['docker', 'buildx', 'prune', '--force', '--filter', 'id=' + cache_id])
        outcomes.append({'cache_id': cache_id, 'exit_code': code})
        if deadline is not None and code:
            dump(case / 'cleanup.json', {'finished_at': now(), 'outcomes': outcomes, 'status': 'unverified'})
            raise RuntimeError('Task build cache cleanup failed')
    dump(case / 'cleanup.json', {'finished_at': now(), 'outcomes': outcomes})


def build(registry_path, output, model='flash', limit=None, cleanup=False, agent_environment=None,
          execution_policy=None, seed_run_map=None):
    if seed_run_map is not None and execution_policy is None:
        raise ValueError('Historical reuse requires an explicit execution policy')
    if execution_policy is None:
        return _build(registry_path, output, model, limit, cleanup, agent_environment)
    with execution_lock(output):
        return _build(registry_path, output, model, limit, cleanup, agent_environment,
                      execution_policy, seed_run_map)


def _build(registry_path, output, model='flash', limit=None, cleanup=False, agent_environment=None,
           execution_policy=None, seed_run_map=None):
    registry_path, output = Path(registry_path).resolve(), Path(output).resolve()
    if output.is_relative_to(ROOT / 'data'):
        raise ValueError('Experiment output must be outside datasets')
    agent_env, environment_binding = load_agent_environment(agent_environment)
    records = load_registry(registry_path)
    policy, policy_binding = load_execution_policy(execution_policy) if execution_policy else (None, None)
    reused, reuse_sources = load_seed_runs(seed_run_map, records)
    if policy:
        records = order_records(records, policy['first_instances'])
    invoke = bounded_command if policy else command
    output.mkdir(parents=True, exist_ok=True)
    experiment_path = output / 'experiment.json'
    baseline = {'version': 'coding-gold30-execution-v1', 'registry_path': str(registry_path),
                'registry_sha256': digest(registry_path), 'candidate_manifest_sha256': digest(OUTPUT / 'manifest.json'),
                'model_alias': model, 'temperature': 0, 'num_instances': 30,
                'image_retention': 'cleanup_after_task' if cleanup else 'keep',
                'source_files_sha256': {str(ROOT / p): digest(ROOT / p) for p in (
                    'harness/batch_run.py', 'harness/runtime/run_gold_task.py', 'harness/grading/grade_swebench.py',
                    'docker/swebench-agent/Dockerfile', 'config/openhands.json')},
                'official_grading_unchanged': True, 'judge_called': False}
    if policy:
        baseline.update(version='coding-gold30-execution-v2', execution_policy=policy_binding,
                        policy=policy, historical_reuse_sources=reuse_sources,
                        execution_order=[r['instance_id'] for r in records],
                        historical_budgets_may_differ=bool(reused))
        for name in ('model_relay.py', 'failure_evidence.py', 'prepare_images.py', 'openhands_config.py',
                     'openhands_runtime.py'):
            source = ROOT / 'harness/runtime' / name
            baseline['source_files_sha256'][str(source)] = digest(source)
        for name in ('harness/common/paths.py', 'harness/common/swebench_artifacts.py',
                     'harness/common/trace_evidence.py', 'harness/datasets/prepare_gold.py'):
            baseline['source_files_sha256'][str(ROOT / name)] = digest(ROOT / name)
    if environment_binding is not None:
        baseline['agent_environment'] = environment_binding
    if experiment_path.exists():
        existing = json.loads(experiment_path.read_text())
        if (any(existing.get(k) != v for k, v in baseline.items())
                or existing.get('agent_environment') != environment_binding):
            raise ValueError('Experiment baseline changed; use a new experiment directory')
    else:
        dump(experiment_path, dict(baseline, created_at=now(), timezone='Asia/Shanghai'))
    states = {}
    for record in records:
        state_path = output / 'cases' / record['instance_id'] / 'state.json'
        states[record['instance_id']] = json.loads(state_path.read_text()) if state_path.exists() else {'stage': 'pending'}
        if record['instance_id'] in reused:
            expected = reused[record['instance_id']]
            if state_path.exists() and states[record['instance_id']] != expected:
                raise ValueError('Historical selection differs from recorded case state')
            states[record['instance_id']] = expected
            if not state_path.exists():
                dump(state_path, expected)

    def publish():
        verify_sources(reuse_sources)
        mapping = {key: (state['run_dir'] if state.get('reused_historical_run') else
                        str(output / 'runs' / key) if has_recorded_run(output / 'runs' / key) else None)
                   for key, state in states.items()}
        dump(output / 'run-map.json', mapping)
        dump(output / 'progress.json', {'updated_at': now(), 'states': states,
             'recorded_runs': sum(x is not None for x in mapping.values()), 'planned': 30,
             'valid_official_results': sum(s.get('hard_status') in ('resolved', 'unresolved') for s in states.values())})

    publish()
    if policy:
        for key, state in states.items():
            if state.get('stage') in ('pending', 'completed', 'needs_investigation'):
                continue
            run_path = output / 'runs' / key / 'run.json'
            previous = json.loads(run_path.read_text()) if run_path.is_file() else {}
            safe_patch = (state.get('stage') in ('agent_running', 'patch_ready')
                          and previous.get('instance_id') == key
                          and previous.get('status') == 'patch_exported'
                          and previous.get('container_cleanup') == 'passed')
            if not safe_patch:
                state.update(stage='needs_investigation', error_type='InterruptedStageUnverified', updated_at=now())
                dump(output / 'cases' / key / 'state.json', state)
        publish()
    # A blocked case may still own a live process/container, including one outside
    # this invocation's --limit. Only explicit investigation may clear its state.
    if any(state.get('stage') == 'needs_investigation' for state in states.values()):
        return json.loads((output / 'progress.json').read_text())
    for record in records[:limit]:
        key = record['instance_id']; case = output / 'cases' / key
        case.mkdir(parents=True, exist_ok=True)
        state = states[key]
        run_dir = output / 'runs' / key
        if state.get('stage') == 'completed':
            continue

        def stage(value):
            state.update(stage=value, updated_at=now())
            dump(case / 'state.json', state); publish()
            print(json.dumps({'instance_id': key, **state}, ensure_ascii=False), flush=True)

        try:
            cfg = task_config(record); config_path = case / 'task-config.json'
            if policy:
                verify_sources(baseline['source_files_sha256'])
                verify_sources({policy_binding['path']: policy_binding['sha256']})
                cfg = apply_execution_policy(cfg, policy)
                if run_dir.exists():
                    if not has_recorded_run(run_dir):
                        raise RuntimeError('Unfinalized previous attempt; no automatic whole-task retry')
                    previous = json.loads((run_dir / 'run.json').read_text())
                    if previous.get('status') != 'patch_exported' or previous.get('container_cleanup') != 'passed':
                        raise RuntimeError('Failed previous attempt; diagnose before creating another experiment')
            if config_path.exists() and json.loads(config_path.read_text()) != cfg:
                raise ValueError('Existing task configuration differs from this experiment')
            dump(config_path, cfg)
            if shutil.disk_usage(output).free < 12 * 2**30:
                raise RuntimeError('Less than 12 GiB free disk; refusing another image/task')
            stage('preparing_image')
            if policy:
                args = [str(ROOT / '.venv/bin/python'), '-m', 'harness.runtime.prepare_images',
                        '--registry', str(registry_path), '--instance-id', key, '--output', str(case),
                        '--timeout', str(policy['image_prepare_timeout_seconds'])]
                if policy['proxy_url']:
                    args += ['--proxy-url', policy['proxy_url']]
                if policy.get('apt_mirror'):
                    args += ['--apt-mirror', policy['apt_mirror']]
                code = invoke(args, case / 'image-prepare.log', policy['image_prepare_timeout_seconds'] + 15)
                if code:
                    raise RuntimeError('Bounded image preparation failed; inspect image-prepare.log')
            else:
                prepare_image(record, cfg, case)
            if not has_recorded_run(run_dir):
                if run_dir.exists():
                    raise ValueError('Incomplete unrecorded run directory; investigate before any retry')
                verify_agent_environment(environment_binding)
                stage('agent_running')
                options = {} if agent_env is None else {'env': agent_env}
                state['agent_exit_code'] = invoke([str(ROOT / '.venv-openhands/bin/python'), '-m', 'harness.runtime.run_gold_task',
                    '--config', str(config_path), '--output', str(run_dir), '--model', model], case / 'agent.log',
                    cfg['agent_timeout_seconds'] + 150 if policy else 2400,
                    **options)
                verify_agent_environment(environment_binding)
            if state.get('agent_exit_code') == 124:
                state['error_type'] = 'AgentOuterTimeout'
                stage('needs_investigation')
                break
            if not has_recorded_run(run_dir):
                raise RuntimeError('Agent command did not finalize run metadata')
            run = json.loads((run_dir / 'run.json').read_text())
            if run.get('instance_id') != key:
                raise ValueError('Run identity mismatch')
            state.update(run_id=run['run_id'], agent_status=run['status'],
                         event_count=sum(run.get('event_counts', {}).values()), partial_patch=run.get('partial_patch',False))
            if run.get('container_id') and run.get('container_cleanup') != 'passed':
                state['error_type'] = 'AgentContainerCleanupUnverified'
                stage('needs_investigation')
                break
            if run.get('termination_reason') in {
                    'LLMServiceUnavailableError', 'LLMAuthenticationError', 'LLMRateLimitError'}:
                state['error_type'] = run['termination_reason']
                stage('needs_investigation')
                break
            if policy and run['status'] != 'patch_exported':
                state['error_type'] = run.get('termination_reason') or 'AgentDidNotExportPatch'
                stage('needs_investigation')
                break
            if run['status'] == 'patch_exported' and not (run_dir / 'grading').exists():
                stage('official_grading')
                state['grader_exit_code'] = invoke([str(ROOT / '.venv-swebench/bin/python'), '-m',
                    'harness.grading.grade_swebench', str(run_dir)], case / 'grader.log',
                    cfg['evaluation_timeout_seconds'] + 60 if policy else 2400)
            if state.get('grader_exit_code') == 124:
                state['error_type'] = 'OfficialGraderOuterTimeout'
                stage('needs_investigation')
                break  # A child/container may still be running; do not start another task.
            if run['status'] == 'patch_exported':
                state['grader_container_cleanup'] = 'unverified'
                state['grader_container_name'] = verify_grader_cleanup(run)
                state['grader_container_cleanup'] = 'passed'
            hard = load_hard_grade(run_dir, run)
            dump(case / 'hard-result.json', hard)
            state.update(hard_status=hard['status'], resolved=hard['resolved'])
            if policy and hard['status'] not in ('resolved', 'unresolved'):
                state['error_type'] = 'InvalidOfficialGrade'
                stage('needs_investigation')
                break
            stage('cleaning' if policy and cleanup else 'completed')
            if cleanup:
                if policy:
                    cleanup_images(record, cfg, case, deadline_seconds=60)
                    stage('completed')
                else:
                    cleanup_images(record, cfg, case)
        except Exception as exc:
            state.update(error_type=type(exc).__name__)
            stage('needs_investigation')
            # Preserve earlier paid runs and stop a systemic source/resource fault.
            break
    publish()
    return json.loads((output / 'progress.json').read_text())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--model', choices=('flash','pro'), default='flash')
    parser.add_argument('--limit', type=int)
    retention = parser.add_mutually_exclusive_group()
    retention.add_argument('--cleanup-images', dest='cleanup_images', action='store_true',
                           help='Explicitly remove task images and owned build cache after completion')
    retention.add_argument('--keep-images', dest='cleanup_images', action='store_false',
                           help='Keep task images and build cache (the default)')
    parser.set_defaults(cleanup_images=False)
    parser.add_argument('--agent-environment', type=Path,
                        help='Pinned Docker-only JSON environment profile for the Agent subprocess')
    parser.add_argument('--execution-policy', type=Path, help='Explicit bounded execution/retry policy')
    parser.add_argument('--seed-run-map', type=Path, help='Explicit 30-case map reusing only valid official results')
    args=parser.parse_args()
    result=build(args.registry,args.output,args.model,args.limit,args.cleanup_images,args.agent_environment,
                 args.execution_policy,args.seed_run_map)
    print(json.dumps({'recorded_runs':result['recorded_runs'],'planned':30},ensure_ascii=False))
    return 1 if any(s.get('stage') == 'needs_investigation' for s in result['states'].values()) else 0


if __name__ == '__main__':
    raise SystemExit(main())
