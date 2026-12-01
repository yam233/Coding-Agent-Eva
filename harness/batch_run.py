"""Run the fixed gold30 experiment serially with resumable, per-case records.

This command really calls the configured Agent and official grader. It never
reruns an existing run.json, guesses a hard result, or invokes an LLM Judge.
"""
import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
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


def cleanup_images(record, cfg, case):
    """Only exact task-specific refs and newly recorded build cache IDs are removed."""
    alias = record['tag_ref'].rsplit(':', 1)[0] + ':harness-' + record['amd64_manifest']['digest'][7:23]
    refs = [cfg['agent_image_tag'], alias, record['pinned_ref'], record['tag_ref']]
    if 'tag_manifest' in record:
        refs.append(record['tag_ref'].rsplit(':', 1)[0] + '@' + record['tag_manifest']['digest'])
    outcomes = []
    for ref in dict.fromkeys(refs):
        outcomes.append({'reference': ref, 'exit_code': command(['docker', 'image', 'rm', ref], case / 'cleanup.log', 120)})
    image_path = case / 'images.json'
    images = json.loads(image_path.read_text()) if image_path.exists() else {}
    for cache_id in images.get('created_cache_ids', []):
        outcomes.append({'cache_id': cache_id, 'exit_code': command(
            ['docker', 'buildx', 'prune', '--force', '--filter', 'id=' + cache_id], case / 'cleanup.log', 120)})
    dump(case / 'cleanup.json', {'finished_at': now(), 'outcomes': outcomes})


def build(registry_path, output, model='flash', limit=None, cleanup=True, agent_environment=None):
    registry_path, output = Path(registry_path).resolve(), Path(output).resolve()
    if output.is_relative_to(ROOT / 'data'):
        raise ValueError('Experiment output must be outside datasets')
    agent_env, environment_binding = load_agent_environment(agent_environment)
    records = load_registry(registry_path)
    output.mkdir(parents=True, exist_ok=True)
    experiment_path = output / 'experiment.json'
    baseline = {'version': 'coding-gold30-execution-v1', 'registry_path': str(registry_path),
                'registry_sha256': digest(registry_path), 'candidate_manifest_sha256': digest(OUTPUT / 'manifest.json'),
                'model_alias': model, 'temperature': 0, 'num_instances': 30,
                'source_files_sha256': {str(ROOT / p): digest(ROOT / p) for p in (
                    'harness/batch_run.py', 'harness/runtime/run_gold_task.py', 'harness/grading/grade_swebench.py',
                    'docker/swebench-agent/Dockerfile', 'config/openhands.json')},
                'official_grading_unchanged': True, 'judge_called': False}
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

    def publish():
        mapping = {key: str(output / 'runs' / key) if has_recorded_run(output / 'runs' / key) else None for key in states}
        dump(output / 'run-map.json', mapping)
        dump(output / 'progress.json', {'updated_at': now(), 'states': states,
             'recorded_runs': sum(x is not None for x in mapping.values()), 'planned': 30})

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
            if config_path.exists() and json.loads(config_path.read_text()) != cfg:
                raise ValueError('Existing task configuration differs from this experiment')
            dump(config_path, cfg)
            if shutil.disk_usage(output).free < 12 * 2**30:
                raise RuntimeError('Less than 12 GiB free disk; refusing another image/task')
            stage('preparing_image'); prepare_image(record, cfg, case)
            if not has_recorded_run(run_dir):
                if run_dir.exists():
                    raise ValueError('Incomplete unrecorded run directory; investigate before any retry')
                verify_agent_environment(environment_binding)
                stage('agent_running')
                options = {} if agent_env is None else {'env': agent_env}
                state['agent_exit_code'] = command([str(ROOT / '.venv-openhands/bin/python'), '-m', 'harness.runtime.run_gold_task',
                    '--config', str(config_path), '--output', str(run_dir), '--model', model], case / 'agent.log', 2400,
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
            if run['status'] == 'patch_exported' and not (run_dir / 'grading').exists():
                stage('official_grading')
                state['grader_exit_code'] = command([str(ROOT / '.venv-swebench/bin/python'), '-m',
                    'harness.grading.grade_swebench', str(run_dir)], case / 'grader.log', 2400)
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
            stage('completed')
            if cleanup:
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
    parser.add_argument('--keep-images', action='store_true')
    parser.add_argument('--agent-environment', type=Path,
                        help='Pinned Docker-only JSON environment profile for the Agent subprocess')
    args=parser.parse_args()
    result=build(args.registry,args.output,args.model,args.limit,not args.keep_images,args.agent_environment)
    print(json.dumps({'recorded_runs':result['recorded_runs'],'planned':30},ensure_ascii=False))


if __name__ == '__main__':main()
