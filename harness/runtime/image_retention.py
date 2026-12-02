"""按预算控制 Docker 驻留量；保留完整且已校验的本地 OCI 归档。"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import time

from harness.common.paths import ROOT
from harness.runtime.prepare_images import Budget, save, now, wall_deadline


def load_policy(path):
    path = Path(path).resolve()
    raw = path.read_bytes()
    policy = json.loads(raw)
    fields = {'version', 'reserve_bytes', 'workspace_bytes', 'operation_timeout_seconds', 'store'}
    if policy.get('version') == 'bounded-image-storage-v2':
        fields |= {'admission_timeout_seconds', 'reclaim_archived_build_cache'}
    if set(policy) != fields:
        raise ValueError('镜像存储策略字段不符合预期')
    if policy['version'] not in ('bounded-image-storage-v1', 'bounded-image-storage-v2'):
        raise ValueError('不支持此镜像存储策略')
    for name in ('reserve_bytes', 'workspace_bytes', 'operation_timeout_seconds'):
        if type(policy[name]) is not int or policy[name] <= 0:
            raise ValueError('存储预算必须为正整数')
    if policy['version'] == 'bounded-image-storage-v2':
        if type(policy['reclaim_archived_build_cache']) is not bool:
            raise ValueError('缓存回收必须为明确的布尔值')
        if type(policy['admission_timeout_seconds']) is not int or policy['admission_timeout_seconds'] <= 0:
            raise ValueError('准入预算必须为正整数')
    store = (ROOT / policy['store']).resolve()
    if store != ROOT / '.cache/harness-images':
        raise ValueError('存储必须使用项目内容寻址镜像缓存')
    return policy, {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()}


@contextmanager
def storage_lock(policy_path):
    """将本项目中的准备、执行和移除操作串行化。"""
    if policy_path is None:
        yield
        return
    policy, _ = load_policy(policy_path)
    store = ROOT / policy['store']
    store.mkdir(parents=True, exist_ok=True)
    with (store / 'residency.lock').open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('另一个镜像存储操作持有项目租约') from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def docker(args, timeout=30, missing_ok=False):
    result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        if missing_ok and 'No such image' in result.stderr:
            return None
        raise RuntimeError('Docker 存储操作失败：' + args[0])
    return result.stdout


def inspect(reference):
    output = docker(['image', 'inspect', reference], missing_ok=True)
    return json.loads(output)[0] if output is not None else None


def container_images():
    ids = docker(['ps', '-aq']).split()
    return {row['Image'] for row in json.loads(docker(['container', 'inspect', *ids]))} if ids else set()


def installed_layers(target_layers):
    ids = sorted(set(docker(['image', 'ls', '-q', '--no-trunc']).split()))
    images = json.loads(docker(['image', 'inspect', *ids])) if ids else []
    shared = set()
    for row in images:
        for actual, expected in zip(row.get('RootFS', {}).get('Layers', []), target_layers):
            if actual != expected:
                break
            shared.add(expected)
    return shared


class ImageOwnershipError(ValueError):
    """保留无法确定归属或当前身份标识的镜像。"""


def normalized(reference):
    return reference.removeprefix('docker.io/')


def recorded_agent_reference(record, images):
    """验证历史镜像记录绑定的配方标签，同时兼容旧 v1 记录。"""
    legacy = 'coding-agent-eval/gold30-' + record['instance_id'].replace('__', '-') + ':v1'
    recipe = images.get('build_recipe')
    if not isinstance(recipe, dict) or recipe.get('version') != 'agent-image-recipe-v2':
        if images.get('agent_image_tag', legacy) != legacy:
            raise ValueError('历史 Agent 镜像标签缺少可验证的配方')
        return legacy
    from harness.runtime.prepare_images import task_image_recipe
    cfg = {'instance_id': record['instance_id'], 'official_image': record['pinned_ref'],
           'platform': recipe.get('platform'), 'agent_binary_sha256': recipe.get('binary_sha256'),
           'agent_image_tag': images.get('agent_image_tag'), 'agent_build_recipe': recipe}
    task_image_recipe(cfg)
    return cfg['agent_image_tag']


def eviction_references(record, image, expected_id, protected_ids, containers):
    if image.get('Id') != expected_id or not re.fullmatch(r'sha256:[a-f0-9]{64}', expected_id):
        raise ImageOwnershipError('镜像身份标识已变化')
    if expected_id in protected_ids or expected_id in containers:
        raise ImageOwnershipError('镜像受容器或活动用例保护')
    official = normalized(record['tag_ref']).rsplit(':', 1)[0]
    agent = 'coding-agent-eval/gold30-' + record['instance_id'].replace('__', '-')
    tags = {official + ':latest', official + ':harness-' + record['amd64_manifest']['digest'][7:23],
            record.get('agent_image_tag', agent + ':v1')}
    references = list(dict.fromkeys((image.get('RepoTags') or []) + (image.get('RepoDigests') or [])))
    if not references:
        raise ImageOwnershipError('镜像没有归属本项目的引用')
    for reference in references:
        name = normalized(reference)
        if '@' in name:
            repo, identity = name.split('@', 1)
            allowed = repo in {official, agent} and identity == expected_id
        else:
            allowed = name in tags
        if not allowed:
            raise ImageOwnershipError('镜像具有外部引用；保留完整镜像')
    return references


def archive_image(*args, **kwargs):
    from harness.runtime.image_store import archive_image as implementation
    return implementation(*args, **kwargs)


def verify_archive(*args, **kwargs):
    from harness.runtime.image_store import verify_archive as implementation
    return implementation(*args, **kwargs)


def remove_archived_image(record, expected, reference, store, output, protected_ids, timeout):
    """不强制删除；在 rm 之前立即重新校验每个当前别名。"""
    archive = verify_archive(reference, store, timeout=timeout)
    if archive['identity']['Id'] != expected['Id']:
        raise ValueError('归档与当前镜像的身份标识不一致')
    current = inspect(reference)
    if current is None:
        return {'reference': reference, 'status': 'already_absent'}
    from harness.runtime.image_store import _identity
    if _identity(current) != archive['identity']:
        raise ValueError('当前镜像的完整身份标识与已校验归档不一致')
    references = eviction_references(record, current, expected['Id'], protected_ids, container_images())
    result = {'reference': reference, 'image_id': expected['Id'], 'references': references,
              'archive_record': archive['record_path'], 'started_at': now(), 'removed': []}
    audit = output / ('evict-' + hashlib.sha256(reference.encode()).hexdigest()[:16] + '.json')
    save(audit, result)
    for ref in references:
        image = inspect(ref)
        if image is None:
            continue
        if _identity(image) != archive['identity']:
            raise RuntimeError('镜像身份标识在移除期间发生变化')
        eviction_references(record, image, expected['Id'], protected_ids, container_images())
        docker(['image', 'rm', '--no-prune', ref], timeout=timeout)
        result['removed'].append(ref)
        save(audit, result)
    if inspect(expected['Id']) is not None:
        raise RuntimeError('已归档镜像仍被引用；保留以供调查')
    result.update(status='evicted', finished_at=now())
    save(audit, result)
    return result


def evict_case(record, images_path, policy, output, protected_ids):
    images = json.loads(images_path.read_text())
    if images['pinned_ref'] != record['pinned_ref']:
        raise ValueError('历史镜像记录的锁定版本不一致')
    store, timeout = ROOT / policy['store'], policy['operation_timeout_seconds']
    agent_ref = recorded_agent_reference(record, images)
    record = dict(record, agent_image_tag=agent_ref)
    planned = []
    # 两个完整镜像都必须先归档，才能移除其中任意一个。
    for kind, ref in [('agent', agent_ref), ('official', record['pinned_ref'])]:
        current = inspect(ref)
        if current is None:
            continue
        eviction_references(record, current, images[kind]['Id'], protected_ids, container_images())
        if shutil.disk_usage(store).free < policy['reserve_bytes']:
            raise RuntimeError('可用余量不足以安全归档下一个空闲镜像')
        archive_options = {}
        if kind == 'official':
            archive_options['root_manifest_bytes'] = record['amd64_manifest']['raw_json'].encode()
        archive_image(ref, store, output, timeout=timeout, min_free_bytes=policy['reserve_bytes'], **archive_options)
        planned.append((ref, current))
    try:
        return [remove_archived_image(record, image, ref, store, output, protected_ids, timeout)
                for ref, image in planned]
    except ImageOwnershipError as error:
        raise RuntimeError('归属在移除期间发生变化；请检查部分移除审计') from error


def ensure_capacity(record, records, states, output, policy, *, apt_mirror=None, agent_config=None):
    budget = Budget(policy.get('admission_timeout_seconds', policy['operation_timeout_seconds']))
    with wall_deadline(budget):
        return _ensure_capacity(record, records, states, output, policy, apt_mirror=apt_mirror, agent_config=agent_config)


def ensure_execution_space(output, policy):
    minimum = policy['reserve_bytes'] + (policy['workspace_bytes'] + 1) // 2
    if shutil.disk_usage(output).free < minimum:
        raise RuntimeError('镜像准备后实际磁盘空间不足；不得开始执行')


def _first_build_budget(measurement):
    """将 BuildKit 物化空间与 Docker 镜像导入空间分开计入预算。"""
    from harness.runtime.image_budget import estimate_first_build_bytes
    from harness.runtime.prepare_images import digest
    binary = ROOT / '.cache/agent-binary-context/usr/local/bin/openhands-agent-server'
    source = json.loads((ROOT / 'config/swebench-agent-binary.json').read_text())
    if (binary.is_symlink() or binary.stat().st_size != source['bytes']
            or digest(binary, Budget(30)) != 'sha256:' + source['binary_sha256']):
        raise ValueError('首次构建的二进制文件与锁定来源不一致')
    return estimate_first_build_bytes(measurement, source['bytes'])


def _ensure_capacity(record, records, states, output, policy, *, apt_mirror=None, agent_config=None):
    """根据主机实际物理空间判断准入；绝不将逻辑镜像大小视为可用空间。"""
    from harness.runtime.image_budget import estimate_required_bytes, estimate_archived_image_bytes
    from harness.runtime.image_store import record_path
    store = ROOT / policy['store']
    case = Path(output) / 'cases' / record['instance_id']
    audit_dir = case / 'storage'
    audit_dir.mkdir(parents=True, exist_ok=True)
    audit = {'started_at': now(), 'instance_id': record['instance_id'], 'evictions': [], 'skipped': []}
    report = audit_dir / ('admission-' + str(time.time_ns()) + '.json')
    protected = set()
    agent_ref = (agent_config['agent_image_tag'] if agent_config is not None else
                 'coding-agent-eval/gold30-' + record['instance_id'].replace('__', '-') + ':v1')
    for ref in (record['pinned_ref'], agent_ref):
        image = inspect(ref)
        if image:
            protected.add(image['Id'])

    def measure():
        from harness.runtime.prepare_images import agent_recipe, recipe_matches
        official = inspect(record['pinned_ref'])
        agent = inspect(agent_ref)
        recipe = (agent_config['agent_build_recipe'] if agent_config is not None else
                  agent_recipe(record, apt_mirror, Budget(policy['operation_timeout_seconds'])))
        if agent is not None and not recipe_matches(agent, recipe):
            raise ValueError('已安装 Agent 的构建配方不一致；拒绝隐式替换')
        cold_agent = agent is None and record_path(agent_ref, store).is_file()
        first_build = agent is None and not cold_agent
        measurement = None
        if official is None or first_build:
            measurement = estimate_required_bytes(record, [store / 'blobs/sha256', *ROOT.glob('.cache/oci*/blobs/sha256')],
                installed_layers(record['image_config']['rootfs_diff_ids']),
                policy['reserve_bytes'], policy['workspace_bytes'])
        if official is not None:
            need = {'required_free_bytes': policy['reserve_bytes'] + policy['workspace_bytes'],
                    'official_already_installed': True}
        else:
            need = dict(measurement)
        if first_build:
            extra = _first_build_budget(measurement)
            need['agent_first_build'] = extra
            need['required_free_bytes'] += extra['required_extra_bytes']
        if cold_agent:
            archive = verify_archive(agent_ref, store, timeout=policy['operation_timeout_seconds'])
            layers = archive['identity']['RootFS']['Layers']
            base = record['image_config']['rootfs_diff_ids']
            if layers[:len(base)] != base:
                raise ValueError('已归档 Agent 并非在锁定的官方环境上扩展构建')
            # 官方镜像准备先于 Agent 恢复，因此其已校验前缀
            # 届时已经安装。保守计入归档中全部压缩内容，
            # 不假定 containerd 仍保留其 blob。
            extra = estimate_archived_image_bytes(archive, store, installed_layers(layers) | set(base))
            need['agent_restore'] = extra
            need['required_free_bytes'] += extra['import_bytes']
        free = shutil.disk_usage(output).free
        audit.update(estimate=need, free_bytes=free)
        save(report, audit)
        return free >= need['required_free_bytes']

    if not measure():
        no_progress = 0
        for candidate in records:
            key = candidate['instance_id']
            state = states[key]
            if key == record['instance_id'] or state.get('stage') not in ('completed', 'agent_failed'):
                continue
            if state.get('reused_historical_run'):
                run_dir = Path(state['run_dir']).resolve()
                images_path = run_dir.parent.parent / 'cases' / key / 'images.json'
            else:
                images_path = Path(output) / 'cases' / key / 'images.json'
            if not images_path.is_relative_to(ROOT / 'outputs') or not images_path.is_file():
                continue
            before = shutil.disk_usage(output).free
            try:
                actions = evict_case(candidate, images_path, policy, audit_dir, protected)
            except ImageOwnershipError as error:
                # 只有归属或身份标识导致的拒绝可以跳过。任一镜像
                # 无法成功归档或校验时，都不会执行任何移除。
                audit['skipped'].append({'instance_id': key, 'reason': str(error)})
                save(report, audit)
                continue
            if policy.get('reclaim_archived_build_cache'):
                from harness.runtime.build_cache_reclaim import reclaim_owned_build_cache
                cache_result = reclaim_owned_build_cache(candidate, images_path, store, audit_dir,
                    timeout=min(180, policy['operation_timeout_seconds']))
                audit.setdefault('cache_reclamation', []).append({
                    'instance_id': key, 'status': cache_result['status'],
                    'audit_path': cache_result['audit_path'], 'removed_ids': cache_result['removed_ids']})
                if cache_result['removed_ids']:
                    actions.append({'status': 'build_cache_reclaimed',
                                    'removed_ids': cache_result['removed_ids'],
                                    'audit_path': cache_result['audit_path']})
            audit['evictions'].append({'instance_id': key, 'actions': actions})
            if not actions:
                # Docker 驻留状态没有改变。此时重新计算每个目标层哈希
                # 并等待回收，只会为旧种子重复工作。
                audit['free_bytes'] = shutil.disk_usage(output).free
                save(report, audit)
                if audit['free_bytes'] >= audit['estimate']['required_free_bytes']:
                    break
                continue
            for _ in range(3):
                if shutil.disk_usage(output).free > before + 64 * 2**20:
                    break
                time.sleep(1)
            if measure():
                break
            if actions:
                no_progress = no_progress + 1 if audit['free_bytes'] <= before + 64 * 2**20 else 0
                if no_progress >= 2:
                    break
    if audit['free_bytes'] < audit['estimate']['required_free_bytes']:
        audit.update(status='blocked_by_storage', finished_at=now())
        save(report, audit)
        raise RuntimeError('安全移除已归档镜像后，实际磁盘空间仍不足')
    audit.update(status='admitted', finished_at=now())
    save(report, audit)
    return audit
