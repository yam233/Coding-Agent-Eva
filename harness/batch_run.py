"""串行运行固定的 gold30 实验，逐用例记录并支持恢复。

此命令会实际调用配置的 Agent 和官方判分器。不会重新运行已有 run.json 的任务，
不会猜测硬判分结果，也不会调用 LLM Judge。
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
from harness.runtime import prepare_images
from harness.runtime.terminal_policy import validate_terminal_policy
from harness.runtime.usage import validate_budget

DEFAULT_POLICY = ROOT / 'config/execution-budget-v1.json'


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_agent_environment(path):
    """绑定仅含 Docker 配置的环境文件，不改变协调进程环境。"""
    if path is None:
        return None, None
    path = Path(path).resolve()
    raw = path.read_bytes()

    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('Agent 环境配置项重复')
            value[key] = item
        return value

    profile = json.loads(raw, object_pairs_hook=unique)
    allowed = {'DOCKER_CONFIG', 'DOCKER_HOST', 'DOCKER_CONTEXT'}
    if not isinstance(profile, dict) or set(profile) - allowed:
        raise ValueError('Agent 环境仅支持 Docker 配置项')
    if any(value is not None and (not isinstance(value, str) or not value.strip() or '\x00' in value)
           for value in profile.values()):
        raise ValueError('Agent 环境值必须为非空字符串，或用 null 表示移除')
    if profile.get('DOCKER_HOST') and profile.get('DOCKER_CONTEXT'):
        raise ValueError('Agent 环境不能同时选择 Docker 主机和上下文')
    env = dict(os.environ)
    for key, value in profile.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    # Docker 上下文优先于 DOCKER_HOST；当此配置明确锁定
    # 守护进程端点时，不继承上下文。
    if profile.get('DOCKER_HOST'):
        env.pop('DOCKER_CONTEXT', None)
    directory = Path(env.get('DOCKER_CONFIG') or str(Path(env.get('HOME', str(Path.home()))) / '.docker'))
    directory = (directory if directory.is_absolute() else ROOT / directory).resolve()
    if 'DOCKER_CONFIG' in env:
        env['DOCKER_CONFIG'] = str(directory)
    config = directory / 'config.json'
    if config.exists() and not config.is_file():
        raise ValueError('Docker 配置必须是文件')
    binding = {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest(),
               'docker_config': {'path': str(config), 'sha256': digest(config) if config.is_file() else None}}
    return env, binding


def verify_agent_environment(binding):
    if binding is None:
        return
    for source in (binding, binding['docker_config']):
        path = Path(source['path'])
        if path.exists() and not path.is_file():
            raise RuntimeError('Agent 环境来源已不再是文件')
        actual = digest(path) if path.is_file() else None
        if actual != source['sha256']:
            raise RuntimeError('Agent 环境来源在执行期间发生变化')


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + '\n'


def dump(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json_text(value), encoding='utf-8')
    temp.replace(path)


def load_registry(path):
    value = json.loads(Path(path).read_text())
    rows, _ = read_candidates()
    if value.get('candidate_manifest_sha256') != digest(OUTPUT / 'manifest.json'):
        raise ValueError('镜像注册清单属于其他候选快照')
    records = value.get('instances', [])
    if (len(records) != 30 or {r.get('instance_id') for r in records} != {r['instance_id'] for r in rows}):
        raise ValueError('镜像注册清单必须恰好覆盖所选的 30 个实例')
    for record in records:
        manifest = record.get('amd64_manifest', {})
        raw = manifest.get('raw_json', manifest.get('raw'))
        wanted = manifest.get('digest')
        if (record.get('status') != 'resolved' or not isinstance(raw, str)
                or wanted != 'sha256:' + hashlib.sha256(raw.encode()).hexdigest()
                or not record.get('pinned_ref', '').endswith('@' + wanted)):
            raise ValueError('镜像注册清单中的 AMD64 manifest 未通过完整性锁定')
    index = {r['instance_id']: r for r in records}
    return [index[row['instance_id']] for row in rows]


def task_config(record, *, apt_mirror=None, image_proxy=None):
    recipe = prepare_images.agent_recipe(record, apt_mirror, prepare_images.Budget(60), proxy_url=image_proxy)
    return {'derived_dataset': 'data/processed/gold-candidate-v1', 'instance_id': record['instance_id'],
            'platform': recipe['platform'], 'official_image': record['pinned_ref'],
            'agent_image_tag': prepare_images.agent_image_tag(record, recipe), 'agent_build_recipe': recipe,
            'agent_binary_sha256': recipe['binary_sha256'], 'temperature': 0,
            'max_iterations': 60, 'max_output_tokens': 4096, 'request_timeout_seconds': 120,
            'agent_timeout_seconds': 1200, 'evaluation_timeout_seconds': 1800, 'swebench_version': '4.1.0'}


def load_execution_policy(path):
    path = Path(path).resolve()
    raw = path.read_bytes()
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('执行策略结构不符合预期')
    bounded = value.get('version') == 'execution-budget-v1'
    five_minutes = bounded or value.get('version') == 'gold30-execution-policy-v2'
    limits = {'model_request_max_attempts': 3, 'model_request_budget_seconds': 115,
              'agent_timeout_seconds': 300 if five_minutes else 600, 'idle_timeout_seconds': 300,
              'image_prepare_timeout_seconds': 600, 'evaluation_timeout_seconds': 600}
    fields = {*limits, 'version', 'proxy_url', 'first_instances'}
    if five_minutes:
        fields.add('apt_mirror')
    if bounded:
        fields.update(('resource_budget', 'terminal_policy'))
        validate_terminal_policy(value.get('terminal_policy'))
        validate_budget(value.get('resource_budget'))
    if (set(value) != fields
            or value.get('version') not in ('gold30-execution-policy-v1', 'gold30-execution-policy-v2', 'execution-budget-v1')):
        raise ValueError('执行策略结构不符合预期')
    if five_minutes:
        from harness.runtime.prepare_images import APT_MIRRORS
        if value['apt_mirror'] not in APT_MIRRORS:
            raise ValueError('执行策略需要已验证的 Ubuntu 镜像源')
    for key, cap in limits.items():
        if type(value[key]) is not int or not 0 < value[key] <= cap:
            raise ValueError('执行策略预算超出限定范围：' + key)
    if value['idle_timeout_seconds'] > value['agent_timeout_seconds']:
        raise ValueError('空闲截止时间不能晚于 Agent 截止时间')
    proxy = value['proxy_url']
    if proxy is not None and (not isinstance(proxy, str) or not re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}', proxy)):
        raise ValueError('代理必须为明确指定的 localhost HTTP 端点或 null')
    if not isinstance(value['first_instances'], list) or any(not isinstance(x, str) for x in value['first_instances']):
        raise ValueError('优先实例必须为实例 ID 列表')
    return value, {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()}


def apply_execution_policy(cfg, policy):
    if policy['version'] == 'execution-budget-v1':
        cfg = dict(cfg, execution_policy_version=policy['version'], resource_budget=policy['resource_budget'],
                   terminal_policy=policy['terminal_policy'])
    return dict(cfg, model_transport='host-relay-v1', model_proxy_url=policy['proxy_url'],
                request_max_attempts=policy['model_request_max_attempts'],
                request_total_timeout_seconds=policy['model_request_budget_seconds'],
                agent_timeout_seconds=policy['agent_timeout_seconds'],
                idle_timeout_seconds=policy['idle_timeout_seconds'],
                evaluation_timeout_seconds=policy['evaluation_timeout_seconds'])


def order_records(records, first):
    lookup = {r['instance_id']: r for r in records}
    if len(first) != len(set(first)) or any(key not in lookup for key in first):
        raise ValueError('优先顺序必须指定互不重复的已选实例')
    return [lookup[key] for key in first] + [r for r in records if r['instance_id'] not in first]


def verified_timeout_outcome(folder, run, agent_env=None):
    """已完成收尾并强制停止的 Agent 超时，不属于官方判定。"""
    folder = Path(folder).resolve()
    stopped = run.get('deadline_stop', {})
    container_id = run.get('container_id', '')
    if (run.get('status') != 'failed' or run.get('termination_reason') != 'AgentWallClockTimeout'
            or run.get('deadline_reason') != 'AgentWallClockTimeout'
            or run.get('partial_patch') is not False or run.get('container_cleanup') != 'passed'
            or not run.get('finished_at') or not run.get('run_id')
            or not isinstance(run.get('source_files_sha256'), dict) or not run['source_files_sha256']
            or not isinstance(run.get('config'), dict)
            or run['config'].get('instance_id') != run.get('instance_id')
            or not re.fullmatch('[0-9a-f]{64}', container_id)
            or stopped.get('reason') != 'AgentWallClockTimeout'
            or stopped.get('container_removed') is not True or stopped.get('verify_exit_code') != 0
            or stopped.get('model_calls_cancelled') is not True
            or any((folder / name).exists() for name in ('patch.diff', 'predictions.jsonl', 'grading'))
            or not all((folder / name).is_file() for name in ('run.json', 'task.json', 'events.jsonl'))):
        raise ValueError('Agent 超时缺少已完成的停止证据')
    if json.loads((folder / 'task.json').read_text()).get('instance_id') != run.get('instance_id'):
        raise ValueError('Agent 超时任务身份标识不匹配')
    # 重新检查精确完整 ID：旧元数据不能允许在前一任务仍拥有容器时
    # 启动另一个 Agent，即使该容器已停止。
    query = subprocess.run(['docker', 'ps', '--all', '--no-trunc', '--filter', 'id=' + container_id,
                            '--format', '{{.ID}}'], capture_output=True, text=True, timeout=5, env=agent_env)
    if query.returncode or query.stdout.strip():
        raise ValueError('Agent 超时后的容器移除未经验证')
    files = [path for path in folder.rglob('*') if path.is_file()]
    if any(path.is_symlink() for path in folder.rglob('*')):
        raise ValueError('超时证据不能包含符号链接')
    sources = {str(path): digest(path) for path in files}
    return {'stage': 'agent_failed', 'run_dir': str(folder), 'run_id': run['run_id'],
            'hard_status': 'not_evaluated', 'resolved': None,
            'error_type': 'AgentWallClockTimeout', 'container_cleanup': 'passed',
            'execution_config': run['config'], 'run_source_files': sources}, sources


def load_seed_runs(path, records, continue_on_agent_timeout=False, agent_env=None):
    """复用明确指定且有效的历史结果，不重新运行或复制。"""
    if path is None:
        return {}, {}
    path = Path(path).resolve()
    mapping = json.loads(path.read_text())
    if not isinstance(mapping, dict) or set(mapping) != {r['instance_id'] for r in records}:
        raise ValueError('种子映射必须恰好包含所选的 30 个实例')
    sources, selected = {str(path): digest(path)}, {}
    for key, name in mapping.items():
        if name is None:
            continue
        if not isinstance(name, str) or not name:
            raise ValueError('种子运行必须为目录路径或 null')
        folder = Path(name).resolve()
        metadata = folder / 'run.json'
        run = json.loads(metadata.read_text())
        if continue_on_agent_timeout and run.get('instance_id') == key and run.get('status') == 'failed':
            outcome, timeout_sources = verified_timeout_outcome(folder, run, agent_env)
            selected[key] = dict(outcome, reused_historical_run=True)
            sources.update(timeout_sources)
            continue
        if (run.get('instance_id') != key or run.get('status') != 'patch_exported'
                or run.get('container_cleanup') != 'passed'):
            raise ValueError('种子运行并非已完成且匹配的执行')
        hard = load_hard_grade(folder, run)
        if hard['status'] not in ('resolved', 'unresolved'):
            raise ValueError('种子运行没有有效的官方判分')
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
        raise ValueError('已绑定的执行来源发生变化')


@contextmanager
def execution_lock(output):
    output = Path(output).resolve()
    if output.is_relative_to(ROOT / 'data'):
        raise ValueError('实验输出必须位于数据集目录之外')
    output.mkdir(parents=True, exist_ok=True)
    with (output / '.execution.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('另一个协调进程正在占用本实验') from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def has_recorded_run(folder):
    return (Path(folder) / 'run.json').is_file()


def inspect_image(ref):
    return prepare_images.inspect_image(ref, prepare_images.Budget(60))


def verify_grader_cleanup(run):
    """要求锁定的 SWE-bench 4.1.0 所命名的确切容器已不存在。"""
    name = f"sweb.eval.{run['instance_id'].lower()}.{run['run_id']}"
    result = subprocess.run(['docker', 'ps', '--all', '--format', '{{.Names}}'],
                            capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError('无法验证官方判分器的容器清理结果')
    if name in result.stdout.splitlines():
        raise RuntimeError('官方判分器容器仍然存在')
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
            out.write('\n外层命令超时；重试前请检查所拥有的进程或容器。\n')
            return 124


def bounded_command(args, log, timeout, env=None):
    """超时时终止所拥有的子进程组；绝不静默重启。"""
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
            out.write('\n所拥有的进程组已停止；再次尝试前请调查守护进程侧资源。\n')
            return 124


def prepare_image(record, cfg, case):
    budget = prepare_images.Budget(1800)
    recipe = prepare_images.agent_recipe(record, None, budget)
    if prepare_images.task_image_recipe(cfg) != recipe:
        raise ValueError('任务配置与请求的 Agent 镜像配方不一致')
    with prepare_images.image_output_lock(case) as case:
        image_record = case / 'images.json'
        agent_tag = cfg['agent_image_tag']
        expected_id = (prepare_images.prepared_agent_id(json.loads(image_record.read_text()), cfg, recipe)
                       if image_record.exists() else None)
        official = inspect_image(cfg['official_image'])
        if official is None:
            code = command(['docker', 'pull', '--platform', cfg['platform'], cfg['official_image']], case / 'pull.log', 1800)
            if code:
                raise RuntimeError('官方镜像拉取失败')
            official = inspect_image(cfg['official_image'])
        base_layers = prepare_images.verify_official(record, official)
        with prepare_images.agent_build_lock(recipe):
            agent = inspect_image(agent_tag)
            if agent is None and expected_id is None:
                args = prepare_images.agent_build_command(recipe, agent_tag, case / 'build-metadata.json', budget)
                if command(args, case / 'build.log', 1800):
                    raise RuntimeError('Agent 镜像构建失败')
                agent = inspect_image(agent_tag)
            prepare_images.verify_recipe_agent(base_layers, agent, recipe, expected_id)
        if expected_id is None:
            dump(image_record, {'pinned_ref': record['pinned_ref'], 'official': prepare_images.image_summary(official),
                                'agent': prepare_images.image_summary(agent), 'agent_image_tag': agent_tag,
                                'build_recipe': recipe})

def cleanup_images(record, cfg, case, deadline_seconds=None):
    """仅移除精确的任务专属引用和新记录的构建缓存 ID。"""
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
            raise TimeoutError('镜像清理截止时间已到')
        code = bounded_command(args, case / 'cleanup.log', min(15, remaining))
        if code == 124:
            dump(case / 'cleanup.json', {'finished_at': now(), 'outcomes': outcomes, 'status': 'command_timeout'})
            raise TimeoutError('镜像清理命令超时')
        return code
    for ref in dict.fromkeys(refs):
        code = remove(['docker', 'image', 'rm', ref])
        outcomes.append({'reference': ref, 'exit_code': code})
        if deadline is not None and code:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('镜像清理验证截止时间已到')
            check = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', ref],
                                   capture_output=True, text=True, timeout=min(5, remaining))
            if check.returncode == 0 or 'No such image' not in check.stderr:
                dump(case / 'cleanup.json', {'finished_at': now(), 'outcomes': outcomes, 'status': 'unverified'})
                raise RuntimeError('无法确认任务镜像清理结果')
    image_path = case / 'images.json'
    images = json.loads(image_path.read_text()) if image_path.exists() else {}
    for cache_id in images.get('created_cache_ids', []):
        code = remove(['docker', 'buildx', 'prune', '--force', '--filter', 'id=' + cache_id])
        outcomes.append({'cache_id': cache_id, 'exit_code': code})
        if deadline is not None and code:
            dump(case / 'cleanup.json', {'finished_at': now(), 'outcomes': outcomes, 'status': 'unverified'})
            raise RuntimeError('任务构建缓存清理失败')
    dump(case / 'cleanup.json', {'finished_at': now(), 'outcomes': outcomes})


def new_cache_ids(before, after):
    return sorted(row['ID'] for row in after if row['ID'] not in before and row.get('Reclaimable') is True)


def validate_case_limits(limit, max_new_cases):
    for name, value in (('limit', limit), ('max_new_cases', max_new_cases)):
        if value is not None and (type(value) is not int or value < (0 if name == 'limit' else 1)):
            raise ValueError(name + (' 必须为非负整数或 None' if name == 'limit' else ' 必须为正整数或 None'))


def build(registry_path, output, model='flash', limit=None, cleanup=False, agent_environment=None,
          execution_policy=None, seed_run_map=None, max_new_cases=None, continue_on_agent_timeout=False,
          stream_image_import=False, storage_policy=None):
    validate_case_limits(limit, max_new_cases)
    if cleanup:
        raise ValueError('镜像清理与运行时镜像保留策略不兼容；存储回收须使用归档策略')
    if storage_policy is not None and execution_policy is None:
        raise ValueError('镜像存储策略要求有时限的执行，且不能使用破坏性清理模式')
    if type(continue_on_agent_timeout) is not bool or (continue_on_agent_timeout and execution_policy is None):
        raise ValueError('Agent 超时后继续运行需要明确的执行策略')
    if type(stream_image_import) is not bool or (stream_image_import and execution_policy is None):
        raise ValueError('流式镜像导入需要明确的执行策略')
    if seed_run_map is not None and execution_policy is None:
        raise ValueError('历史结果复用需要明确的执行策略')
    if execution_policy is None:
        execution_policy = DEFAULT_POLICY
    from harness.runtime.image_retention import storage_lock
    with execution_lock(output), storage_lock(storage_policy):
        return _build(registry_path, output, model, limit, cleanup, agent_environment,
                      execution_policy, seed_run_map, max_new_cases, continue_on_agent_timeout,
                      stream_image_import, storage_policy)


def _build(registry_path, output, model='flash', limit=None, cleanup=False, agent_environment=None,
           execution_policy=None, seed_run_map=None, max_new_cases=None, continue_on_agent_timeout=False,
           stream_image_import=False, storage_policy=None):
    validate_case_limits(limit, max_new_cases)
    if execution_policy is None and (continue_on_agent_timeout or stream_image_import or storage_policy is not None):
        raise ValueError('超时继续、流式导入和存储策略需要有界执行策略')
    registry_path, output = Path(registry_path).resolve(), Path(output).resolve()
    if output.is_relative_to(ROOT / 'data'):
        raise ValueError('实验输出必须位于数据集目录之外')
    agent_env, environment_binding = load_agent_environment(agent_environment)
    records = load_registry(registry_path)
    policy, policy_binding = load_execution_policy(execution_policy) if execution_policy else (None, None)
    storage, storage_binding = None, None
    if storage_policy is not None:
        from harness.runtime.image_retention import load_policy
        storage, storage_binding = load_policy(storage_policy)
    reused, reuse_sources = load_seed_runs(seed_run_map, records, continue_on_agent_timeout, agent_env)
    if policy:
        records = order_records(records, policy['first_instances'])
    invoke = bounded_command if policy else command
    output.mkdir(parents=True, exist_ok=True)
    experiment_path = output / 'experiment.json'
    baseline = {'version': 'coding-gold30-execution-v1', 'registry_path': str(registry_path),
                'registry_sha256': digest(registry_path), 'candidate_manifest_sha256': digest(OUTPUT / 'manifest.json'),
                'model_alias': model, 'temperature': 0, 'num_instances': 30,
                'image_retention': 'keep',
                'source_files_sha256': {str(ROOT / p): digest(ROOT / p) for p in (
                    'harness/batch_run.py', 'harness/runtime/run_gold_task.py', 'harness/grading/grade_swebench.py',
                    'docker/swebench-agent/Dockerfile', 'config/openhands.json',
                    'harness/runtime/prepare_images.py', 'config/swebench-agent-binary.json')},
                'official_grading_unchanged': True, 'judge_called': False}
    if continue_on_agent_timeout:
        baseline['continue_on_agent_timeout'] = True
    if stream_image_import:
        baseline['image_import_transport'] = 'oci-stream-v1'
    if storage:
        baseline.update(image_retention='verified-cold-store-v1', storage_policy=storage_binding, storage=storage)
        storage_sources = ['image_store.py', 'image_budget.py', 'image_retention.py']
        if storage.get('reclaim_archived_build_cache'):
            storage_sources += ['build_cache_retention.py', 'build_cache_reclaim.py']
        for name in storage_sources:
            source = ROOT / 'harness/runtime' / name
            baseline['source_files_sha256'][str(source)] = digest(source)
        source = ROOT / 'config/swebench-agent-binary.json'
        baseline['source_files_sha256'][str(source)] = digest(source)
    if policy:
        baseline.update(version='coding-gold30-execution-v2', execution_policy=policy_binding,
                        policy=policy, historical_reuse_sources=reuse_sources,
                        execution_order=[r['instance_id'] for r in records],
                        historical_budgets_may_differ=bool(reused))
        for name in ('model_relay.py', 'execution_guard.py', 'failure_evidence.py', 'prepare_images.py', 'openhands_config.py',
                     'openhands_runtime.py'):
            source = ROOT / 'harness/runtime' / name
            baseline['source_files_sha256'][str(source)] = digest(source)
        if 'resource_budget' in policy:
            files = [ROOT / 'harness/runtime' / name for name in
                     ('usage.py', 'terminal_policy.py', 'terminal_network.py', 'terminal_evidence.py')]
            files.extend(sorted((ROOT / 'docker/swebench-agent/hooks').glob('*.py')))
            for source in files:
                baseline['source_files_sha256'][str(source)] = digest(source)
        for name in ('harness/common/paths.py', 'harness/common/swebench_artifacts.py',
                     'harness/common/trace_evidence.py', 'harness/datasets/prepare_gold.py'):
            baseline['source_files_sha256'][str(ROOT / name)] = digest(ROOT / name)
    if environment_binding is not None:
        baseline['agent_environment'] = environment_binding
    if experiment_path.exists():
        existing = json.loads(experiment_path.read_text())
        if (any(existing.get(k) != v for k, v in baseline.items())
                or existing.get('agent_environment') != environment_binding
                or existing.get('continue_on_agent_timeout', False) != continue_on_agent_timeout
                or existing.get('storage_policy') != storage_binding
                or existing.get('image_import_transport') != baseline.get('image_import_transport')):
            raise ValueError('实验基线已变化；请使用新的实验目录')
    else:
        dump(experiment_path, dict(baseline, created_at=now(), timezone='Asia/Shanghai'))
    states = {}
    for record in records:
        state_path = output / 'cases' / record['instance_id'] / 'state.json'
        states[record['instance_id']] = json.loads(state_path.read_text()) if state_path.exists() else {'stage': 'pending'}
        if record['instance_id'] in reused:
            expected = reused[record['instance_id']]
            if state_path.exists() and states[record['instance_id']] != expected:
                raise ValueError('历史选择与记录的用例状态不一致')
            states[record['instance_id']] = expected
            if not state_path.exists():
                dump(state_path, expected)

    def publish():
        verify_sources(reuse_sources)
        for state in states.values():
            if state.get('stage') == 'agent_failed':
                verify_sources(state['run_source_files'])
        mapping = {key: (state['run_dir'] if state.get('reused_historical_run') else
                        str(output / 'runs' / key) if has_recorded_run(output / 'runs' / key) else None)
                   for key, state in states.items()}
        dump(output / 'run-map.json', mapping)
        dump(output / 'progress.json', {'updated_at': now(), 'states': states,
             'recorded_runs': sum(x is not None for x in mapping.values()), 'planned': 30,
             'processed_count': sum(s.get('stage') in ('completed', 'agent_failed') for s in states.values()),
             'agent_timeout_count': sum(s.get('stage') == 'agent_failed' for s in states.values()),
             'valid_official_results': sum(s.get('hard_status') in ('resolved', 'unresolved') for s in states.values())})

    publish()
    if policy:
        for key, state in states.items():
            if state.get('stage') == 'agent_failed':
                if not continue_on_agent_timeout:
                    raise ValueError('未启用 Agent 失败后继续运行')
                folder = Path(state['run_dir'])
                previous = json.loads((folder / 'run.json').read_text())
                if previous.get('instance_id') != key:
                    raise ValueError('Agent 超时身份标识不匹配')
                verified_timeout_outcome(folder, previous, agent_env)
                continue
            if state.get('stage') in ('pending', 'completed', 'needs_investigation'):
                continue
            run_path = output / 'runs' / key / 'run.json'
            previous = json.loads(run_path.read_text()) if run_path.is_file() else {}
            if (continue_on_agent_timeout and state.get('stage') == 'agent_running'
                    and previous.get('instance_id') == key
                    and previous.get('termination_reason') == 'AgentWallClockTimeout'):
                try:
                    outcome, _ = verified_timeout_outcome(run_path.parent, previous, agent_env)
                except (ValueError, OSError, subprocess.TimeoutExpired):
                    pass  # 停止证据未经验证时，保留下方的调查门槛。
                else:
                    state.update(outcome, updated_at=now())
                    dump(output / 'cases' / key / 'state.json', state)
                    continue
            safe_patch = (state.get('stage') in ('agent_running', 'patch_ready')
                          and previous.get('instance_id') == key
                          and previous.get('status') == 'patch_exported'
                          and previous.get('container_cleanup') == 'passed')
            if not safe_patch:
                state.update(stage='needs_investigation', error_type='InterruptedStageUnverified', updated_at=now())
                dump(output / 'cases' / key / 'state.json', state)
        publish()
    # 受阻用例可能仍拥有活动进程或容器，包括本次 --limit
    # 范围外的用例。只有明确调查后才可清除此状态。
    if any(state.get('stage') == 'needs_investigation' for state in states.values()):
        return json.loads((output / 'progress.json').read_text())
    started_cases = 0
    for record in records[:limit]:
        key = record['instance_id']; case = output / 'cases' / key
        state = states[key]
        run_dir = output / 'runs' / key
        if state.get('stage') in ('completed', 'agent_failed'):
            continue
        # 额度按调用计算，计入未完成用例，包括恢复准备
        # 或判分的用例。已完成的历史用例不消耗额度。
        if max_new_cases is not None and started_cases >= max_new_cases:
            break
        started_cases += 1
        case.mkdir(parents=True, exist_ok=True)

        stage_start = None

        def stage(value):
            nonlocal stage_start
            current = time.monotonic()
            if stage_start is not None:
                times = state.setdefault('phase_elapsed_seconds', {})
                previous = state['stage']
                times[previous] = round(times.get(previous, 0) + current - stage_start, 4)
            stage_start = current
            state.update(stage=value, updated_at=now())
            dump(case / 'state.json', state); publish()
            print(json.dumps({'instance_id': key, **state}, ensure_ascii=False), flush=True)

        try:
            config_path = case / 'task-config.json'
            image_proxy = (policy['proxy_url'] or prepare_images.DEFAULT_IMAGE_PROXY) if policy else None
            cfg = task_config(record, apt_mirror=policy.get('apt_mirror') if policy else None, image_proxy=image_proxy)
            if policy:
                verify_sources(baseline['source_files_sha256'])
                verify_sources({policy_binding['path']: policy_binding['sha256']})
                cfg = apply_execution_policy(cfg, policy)
                if run_dir.exists():
                    if not has_recorded_run(run_dir):
                        raise RuntimeError('上次尝试尚未完成收尾；不会自动重试整个任务')
                    previous = json.loads((run_dir / 'run.json').read_text())
                    if previous.get('status') != 'patch_exported' or previous.get('container_cleanup') != 'passed':
                        raise RuntimeError('上次尝试失败；创建其他实验前请先诊断')
            if config_path.exists() and json.loads(config_path.read_text()) != cfg:
                raise ValueError('已有任务配置与本实验不一致')
            dump(config_path, cfg)
            if storage:
                verify_sources({storage_binding['path']: storage_binding['sha256']})
                from harness.runtime.image_retention import ensure_capacity
                stage('checking_storage')
                ensure_capacity(record, records, states, output, storage, apt_mirror=policy.get('apt_mirror'), agent_config=cfg)
            elif shutil.disk_usage(output).free < 12 * 2**30:
                raise RuntimeError('可用磁盘空间少于 12 GiB；拒绝继续处理镜像或任务')
            stage('preparing_image')
            if policy:
                args = [str(ROOT / '.venv/bin/python'), '-m', 'harness.runtime.prepare_images',
                        '--registry', str(registry_path), '--instance-id', key, '--output', str(case),
                        '--timeout', str(policy['image_prepare_timeout_seconds']),
                        '--task-config', str(config_path), '--proxy-url', image_proxy]
                if policy.get('apt_mirror'):
                    args += ['--apt-mirror', policy['apt_mirror']]
                if stream_image_import:
                    args += ['--stream-import']
                if storage:
                    args += ['--image-store', str(ROOT / storage['store'])]
                code = invoke(args, case / 'image-prepare.log', policy['image_prepare_timeout_seconds'] + 15)
                if code:
                    raise RuntimeError('有时限的镜像准备失败；请检查 image-prepare.log')
            else:
                prepare_image(record, cfg, case)
            if storage:
                from harness.runtime.image_retention import ensure_execution_space
                ensure_execution_space(output, storage)
            if not has_recorded_run(run_dir):
                if run_dir.exists():
                    raise ValueError('存在未记录且不完整的运行目录；任何重试前均需调查')
                verify_agent_environment(environment_binding)
                stage('agent_running')
                options = {} if agent_env is None else {'env': agent_env}
                args = [str(ROOT / '.venv-openhands/bin/python'), '-m', 'harness.runtime.run_gold_task',
                        '--config', str(config_path), '--output', str(run_dir), '--model', model]
                if 'resource_budget' in cfg:
                    args += ['--config-sha256', hashlib.sha256(json_text(cfg).encode()).hexdigest()]
                state['agent_exit_code'] = invoke(args, case / 'agent.log',
                    cfg['agent_timeout_seconds'] + 150 if policy else 2400,
                    **options)
                verify_agent_environment(environment_binding)
            if state.get('agent_exit_code') == 124:
                state['error_type'] = 'AgentOuterTimeout'
                stage('needs_investigation')
                break
            if not has_recorded_run(run_dir):
                raise RuntimeError('Agent 命令未完成运行元数据记录')
            run = json.loads((run_dir / 'run.json').read_text())
            if run.get('instance_id') != key:
                raise ValueError('运行身份标识不匹配')
            state.update(run_id=run['run_id'], agent_status=run['status'],
                         termination_reason=run.get('termination_reason'),
                         event_count=sum(run.get('event_counts', {}).values()), partial_patch=run.get('partial_patch',False))
            if run.get('container_id') and run.get('container_cleanup') != 'passed':
                state['error_type'] = 'AgentContainerCleanupUnverified'
                stage('needs_investigation')
                break
            if run.get('termination_reason') in {
                    'budget_exhausted', 'LLMServiceUnavailableError', 'LLMAuthenticationError', 'LLMRateLimitError'}:
                state['error_type'] = run['termination_reason']
                stage('needs_investigation')
                break
            if policy and run['status'] != 'patch_exported':
                if continue_on_agent_timeout and run.get('termination_reason') == 'AgentWallClockTimeout':
                    outcome, _ = verified_timeout_outcome(run_dir, run, agent_env)
                    state.update(outcome)
                    stage('agent_failed')
                    continue
                state['error_type'] = run.get('termination_reason') or 'AgentDidNotExportPatch'
                stage('needs_investigation')
                break
            if run['status'] == 'patch_exported' and not (run_dir / 'grading').exists():
                if storage:
                    ensure_execution_space(output, storage)
                stage('official_grading')
                state['grader_exit_code'] = invoke([str(ROOT / '.venv-swebench/bin/python'), '-m',
                    'harness.grading.grade_swebench', str(run_dir)], case / 'grader.log',
                    cfg['evaluation_timeout_seconds'] + 60 if policy else 2400)
            if state.get('grader_exit_code') == 124:
                state['error_type'] = 'OfficialGraderOuterTimeout'
                stage('needs_investigation')
                break  # 子进程或容器可能仍在运行；不得启动其他任务。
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
            stage('completed')
        except Exception as exc:
            state.update(error_type=type(exc).__name__)
            stage('needs_investigation')
            # 保留先前已付费的运行，并在出现系统性来源或资源故障时停止。
            break
    publish()
    return json.loads((output / 'progress.json').read_text())


def main():
    def nonnegative_count(value):
        count = int(value)
        if count < 0:
            raise argparse.ArgumentTypeError('用例数必须为非负整数')
        return count

    def positive_count(value):
        count = int(value)
        if count <= 0:
            raise argparse.ArgumentTypeError('用例数必须为正整数')
        return count

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--model', choices=('flash','pro'), default='flash')
    parser.add_argument('--limit', type=nonnegative_count,
                        help='仅考虑固定执行顺序中指定长度的前缀')
    allowance = parser.add_mutually_exclusive_group()
    allowance.add_argument('--next-one', dest='max_new_cases', action='store_const', const=1,
                           help='最多处理一个未完成用例，然后返回等待用户确认')
    allowance.add_argument('--max-new-cases', type=positive_count,
                           help='本次调用最多处理的未完成用例数')
    retention = parser.add_mutually_exclusive_group()
    retention.add_argument('--cleanup-images', dest='cleanup_images', action='store_true',
                           help='已弃用且不允许使用；评测运行保留镜像和构建缓存。')
    retention.add_argument('--keep-images', dest='cleanup_images', action='store_false',
                           help='保留任务镜像和构建缓存（默认行为）')
    parser.set_defaults(cleanup_images=False)
    parser.add_argument('--agent-environment', type=Path,
                        help='为 Agent 子进程锁定的、仅含 Docker 配置的 JSON 环境文件')
    parser.add_argument('--execution-policy', type=Path, default=DEFAULT_POLICY,
                        help='有界执行及重试策略（默认 execution-budget-v1）')
    parser.add_argument('--seed-run-map', type=Path,
                        help='明确指定 30 条用例的官方结果映射（或在主动启用后使用已验证超时）')
    parser.add_argument('--continue-on-agent-timeout', action='store_true',
                        help='将已验证的 Agent 实际耗时超时记录为未判分结果并继续')
    parser.add_argument('--stream-image-import', action='store_true',
                        help='导入已校验的缓存 OCI blob，不创建第二份完整归档副本')
    parser.add_argument('--storage-policy', type=Path, help='使用已校验的本地镜像归档限制 Docker 驻留量')
    args=parser.parse_args()
    if args.cleanup_images:
        parser.error('--cleanup-images 与运行时镜像保留策略不兼容')
    result=build(args.registry,args.output,args.model,args.limit,args.cleanup_images,args.agent_environment,
                 args.execution_policy,args.seed_run_map,max_new_cases=args.max_new_cases,
                 continue_on_agent_timeout=args.continue_on_agent_timeout,
                 stream_image_import=args.stream_image_import, storage_policy=args.storage_policy)
    print(json.dumps({'recorded_runs':result['recorded_runs'],'planned':30},ensure_ascii=False))
    return 1 if any(s.get('stage') == 'needs_investigation' for s in result['states'].values()) else 0


if __name__ == '__main__':
    raise SystemExit(main())
