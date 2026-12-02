"""仅回收推定归属于本项目、已归档且空闲的 BuildKit 缓存链。

调用方负责确认用例已结束且符合条件，并持有项目存储租约。本模块不修改镜像、
归档、数据集或运行结果。不使用全局 prune 作为后备方案。
部分完成或未经确认的修改会停止执行。
"""

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

from harness.common.paths import ROOT
from harness.runtime.build_cache_retention import qualifying_cache_ids, _timestamp
from harness.runtime.image_store import verify_archive, _deadline
from harness.runtime.prepare_images import Budget, now, save, _cancel_group, _cleanup_signals


class ProtectedCache(ValueError):
    """现有证据不足以允许进一步修改缓存。"""


def run_command(args, budget, *, capture=True):
    """限制整个 Docker 及插件进程组的执行时长，包括父进程定时信号触发时。"""
    budget.remaining()
    process = subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    error = None
    try:
        stdout, stderr = process.communicate(timeout=budget.remaining())
        budget.remaining()
        result = subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
        return result
    except BaseException as caught:
        error = caught
        raise
    finally:
        with _cleanup_signals(error):
            # CLI 结束后，插件或孙进程可能仍存活；始终检查
            # 并回收所拥有的进程组，绝不操作共享的 Docker 守护进程。
            cleanup = _cancel_group(process)
            process.stdout.close(); process.stderr.close()
            if error is not None:
                error.owned_process_cleanup = cleanup
            else:
                result.owned_process_cleanup = cleanup
                if cleanup.get('group_absent') is not True:
                    raise RuntimeError('Docker 命令进程组的清理未经验证')


def _safe_path(path):
    path = Path(path).absolute()
    if any(p.is_symlink() for p in [path, *path.parents]):
        raise ProtectedCache('symlink_path')
    return path


def _hash(path):
    return hashlib.sha256(_safe_path(path).read_bytes()).hexdigest()


def _prune_command(cache_id):
    if not re.fullmatch(r'[a-z0-9]{20,64}', cache_id):
        raise ProtectedCache('invalid_exact_cache_id')
    return ['docker', 'buildx', 'prune', '--force', '--filter', 'id='+cache_id,
            '--filter', 'immutable=""', '--filter', 'private=""', '--filter', 'type=regular']


def _query(args, budget, query_audit, *, missing=False):
    result = run_command(args, budget, capture=True)
    query_audit.append({'command': args, 'exit_code': result.returncode,
                        'stdout_sha256': hashlib.sha256(result.stdout.encode()).hexdigest(),
                        'stdout_bytes': len(result.stdout.encode()),
                        'owned_process_cleanup': getattr(result, 'owned_process_cleanup', None)})
    if result.returncode:
        if missing and 'No such image' in result.stderr:
            return None
        raise ProtectedCache('docker_query_failed')
    return result.stdout


def _lines(text):
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _images_absent(images, references, budget, query_audit):
    for reference in dict.fromkeys([*references, images['agent']['Id'], images['official']['Id']]):
        if _query(['docker', 'image', 'inspect', reference], budget, query_audit, missing=True) is not None:
            raise ProtectedCache('image_still_installed')


def _archives(record, images, store, budget):
    from harness.runtime.image_retention import recorded_agent_reference
    references = [recorded_agent_reference(record, images), record['pinned_ref']]
    archives, bindings, blob_stamps = {}, {}, {}
    for kind, reference in zip(('agent', 'official'), references):
        archived = verify_archive(reference, store, timeout=budget.remaining())
        expected = images[kind]
        for field in ('Id', 'Descriptor', 'Architecture', 'Os', 'RootFS'):
            if archived['identity'].get(field) != expected.get(field):
                raise ProtectedCache('archive_image_identity_mismatch')
        bindings[archived['record_path']] = _hash(archived['record_path'])
        archives[kind] = {'reference': reference, 'identity': archived['identity'],
                          'record_path': archived['record_path'], 'verified_at': now()}
        for blob in archived['blobs']:
            path = _safe_path(store/'blobs/sha256'/blob['digest'][7:])
            stat = path.stat()
            blob_stamps[str(path)] = (stat.st_dev, stat.st_ino, stat.st_size,
                                     stat.st_mtime_ns, stat.st_ctime_ns)
    return references, archives, bindings, blob_stamps


def _unchanged(bindings, blob_stamps):
    for path, expected in bindings.items():
        if _hash(path) != expected:
            raise ProtectedCache('bound_source_changed')
    for name, expected in blob_stamps.items():
        stat = _safe_path(name).stat()
        if (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) != expected:
            raise ProtectedCache('verified_cold_blob_changed')


def _collect(record, images, metadata, archives, remaining, budget):
    queries = []
    fields = ('ID', 'Parents', 'CreatedAt', 'Mutable', 'Reclaimable', 'UsageCount', 'Type', 'Shared', 'Size')
    raw = _lines(_query(['docker', 'buildx', 'du', '--format', 'json'], budget, queries))
    caches = [{key: row.get(key) for key in fields} for row in raw]
    listing = _lines(_query(['docker', 'buildx', 'history', 'ls', '--no-trunc', '--format', 'json'],
                           budget, queries))
    build_ref = metadata['buildx.build.ref'].rsplit('/', 1)[-1]
    inspected = json.loads(_query(['docker', 'buildx', 'history', 'inspect', build_ref,
                                  '--format', 'json'], budget, queries))
    history = {key: inspected[key] for key in ('Ref', 'Context', 'Dockerfile', 'Platform', 'Status',
               'StartedAt', 'CompletedAt', 'Materials', 'Attachments')}
    entries = []
    for row in listing:
        entry = {'Ref': row['ref'].rsplit('/', 1)[-1], 'StartedAt': row['created_at'],
                 'CompletedAt': row.get('completed_at'), 'Status': row['status'].lower()}
        if entry['Ref'] == build_ref:
            if (_timestamp(entry['StartedAt']) != _timestamp(history['StartedAt'])
                    or _timestamp(entry['CompletedAt']) != _timestamp(history['CompletedAt'])):
                raise ProtectedCache('history_changed_during_query')
            entry = history
        entries.append(entry)
    owners, sources = {}, {}
    for path in sorted((ROOT/'outputs').glob('*/cases/*/images.json')):
        budget.remaining(); path = _safe_path(path)
        doc = json.loads(path.read_text())
        for key in doc.get('created_cache_ids', []):
            owners.setdefault(key, set()).add(path.parent.name)
        sources[str(path)] = _hash(path)
    owners = {key: sorted(value) for key, value in owners.items()}
    protected = sorted(key for key, value in owners.items() if any(owner != record['instance_id'] for owner in value))
    safe_metadata = {key: metadata[key] for key in ('buildx.build.ref', 'containerimage.digest',
                                                  'containerimage.descriptor', 'image.name')}
    safe_metadata['buildx.build.provenance'] = {'materials': metadata['buildx.build.provenance']['materials']}
    evidence = {'instance_id': record['instance_id'], 'pinned_ref': record['pinned_ref'],
                'agent_image_id': images['agent']['Id'],
                'agent_image_tag': archives['agent']['reference'],
                'archived_agent_id': archives['agent']['identity']['Id'], 'archive_verified': True,
                'history_inventory_complete': True, 'cache_inventory_complete': True,
                'known_references': owners, 'build_metadata': safe_metadata, 'build_history': history}
    qualification = qualifying_cache_ids(remaining, caches, evidence, entries, protected)
    if qualification['qualified_ids']:
        selected = set(qualification['qualified_ids'])
        if any(row['Shared'] is not False for row in caches if row['ID'] in selected):
            qualification = dict(qualification, qualified_ids=[], reason_codes=['cache_still_shared'])
    return qualification, {'build_evidence': evidence, 'cache_records': caches,
        'history_entries': entries, 'known_reference_sources_sha256': sources,
        'protected_ids': protected, 'queries': queries,
        'history_scope': '来自未筛选、非 local 且启用 no-trunc 的 CLI 查询所返回的全部本地保留记录；无法观察已删除的历史记录。'}


def _validate_previous(previous, binding, recorded_ids):
    if previous.get('version') != 'owned-build-cache-reclaim-v1' or previous.get('binding') != binding:
        raise RuntimeError('先前缓存回收审计的绑定不一致')
    prefix = previous.get('pruned_ids', [])
    order = previous.get('qualified_order', [])
    steps = previous.get('steps', [])
    if (not isinstance(prefix, list) or len(prefix) != len(set(prefix))
            or (order and (set(order) != set(recorded_ids) or len(order) != len(recorded_ids)))
            or prefix != order[:len(prefix)] or [step.get('cache_id') for step in steps] != prefix):
        raise RuntimeError('已确认的缓存回收前缀无效')
    for step in steps:
        if (step.get('command') != _prune_command(step['cache_id'])
                or step.get('removed_verified') is not True or not step.get('verified_at')
                or not isinstance(step.get('after_cache_ids'), list)
                or step['cache_id'] in step['after_cache_ids']):
            raise RuntimeError('缓存回收步骤未经验证')
    if previous.get('pending_id') is not None:
        raise RuntimeError('先前的 prune 中断且结果未经验证；请先调查')
    return prefix, order, steps


def reclaim_owned_build_cache(record, images_path, store, output, timeout=180):
    """回收一个已结束用例中符合条件的缓存链；调用方需持有存储租约。

    ``protected`` 结果表示本次调用尚未开始删除。一旦开始修改，
    任何失败都会抛出 RuntimeError，并写入失败审计。
    后续调用只能跳过已有审计且确认删除的前缀。
    """
    budget = Budget(timeout)
    instance = record.get('instance_id', '')
    if not isinstance(instance, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+', instance):
        raise ValueError('回收实例无效')
    output = _safe_path(output)
    if not output.is_relative_to(ROOT/'outputs'):
        raise ValueError('缓存回收审计必须位于项目 outputs 目录')
    output.mkdir(parents=True, exist_ok=True)
    path = output/('cache-reclaim-'+instance+'.json')
    audit = {'version': 'owned-build-cache-reclaim-v1', 'instance_id': instance,
             'ownership': 'inferred', 'status': 'checking', 'started_at': now(),
             'pruned_ids': [], 'qualified_order': [], 'steps': [], 'attempts': [], 'pending_id': None,
             'removed_ids': [], 'audit_path': str(path),
             'filter_semantics': 'BuildKit 布尔筛选按字段是否存在生效：immutable="" 和 private="" 选择 Mutable/Shared 为 false 的记录；要求最新的 Reclaimable=True，且原生 prune 会排除正在使用的记录。',
             'filter_sources': ['https://docs.docker.com/reference/cli/docker/buildx/du/',
                                'https://github.com/moby/buildkit/blob/master/cache/manager.go'],
             'host_free_bytes_before': shutil.disk_usage(ROOT).free}
    previous = json.loads(path.read_text()) if path.exists() else None
    if previous is not None:
        # 重新校验失败不得抹去已有的已确认前缀。
        audit.update({key: previous.get(key, audit[key]) for key in
                      ('pruned_ids', 'qualified_order', 'steps', 'attempts', 'pending_id')})
    mutation_started = bool(audit['pruned_ids'] or audit['pending_id'])
    try:
        with _deadline(budget):
            images_path, store = _safe_path(images_path), _safe_path(store)
            if (not images_path.is_relative_to(ROOT/'outputs') or images_path.parent.name != instance
                    or store != ROOT/'.cache/harness-images'):
                raise ProtectedCache('unexpected_source_or_store_path')
            metadata_path = _safe_path(images_path.parent/'image-build-metadata.json')
            images, metadata = json.loads(images_path.read_text()), json.loads(metadata_path.read_text())
            if images.get('pinned_ref') != record.get('pinned_ref'):
                raise ProtectedCache('image_record_pin_mismatch')
            recorded = images['created_cache_ids']
            if not recorded:
                raise ProtectedCache('no_recorded_cache_ids')
            if previous is None:
                # 没有已确认的先前前缀时，缺失 ID 不能判定为符合条件。
                # 在计算冷存储归档哈希前拒绝；此检查不授予删除权限，
                # 也不能替代 prune 前对最新清单的检查。
                audit['preflight_queries'] = []
                available = _lines(_query(['docker', 'buildx', 'du', '--format', 'json'],
                                         budget, audit['preflight_queries']))
                if set(recorded) - {row['ID'] for row in available}:
                    raise ProtectedCache('recorded_cache_missing')
            references, archives, bindings, blob_stamps = _archives(record, images, store, budget)
            bindings.update({str(images_path): _hash(images_path), str(metadata_path): _hash(metadata_path),
                             str(Path(__file__).resolve()): _hash(Path(__file__).resolve())})
            binding = {'source_files_sha256': bindings, 'pinned_ref': record['pinned_ref'],
                       'agent_image_id': images['agent']['Id'],
                'agent_image_tag': archives['agent']['reference'], 'official_image_id': images['official']['Id'],
                       'recorded_ids': recorded}
            if previous is not None:
                prefix, order, steps = _validate_previous(previous, binding, recorded)
                audit.update(pruned_ids=list(prefix), qualified_order=list(order), steps=list(steps))
            audit['binding'] = binding
            attempt = {'started_at': now(), 'proofs': [], 'host_free_bytes_before': shutil.disk_usage(ROOT).free}
            audit['attempts'].append(attempt); save(path, audit)
            queries = []; _images_absent(images, references, budget, queries)
            current = _lines(_query(['docker', 'buildx', 'du', '--format', 'json'], budget, queries))
            current_ids = {row['ID'] for row in current}
            if set(audit['pruned_ids']) & current_ids:
                raise RuntimeError('先前移除的缓存 ID 再次出现')
            remaining = [key for key in recorded if key not in audit['pruned_ids']]
            if not remaining:
                audit['status'] = 'nothing_to_reclaim'
                return audit
            while remaining:
                budget.remaining(); _unchanged(bindings, blob_stamps)
                qualification, evidence = _collect(record, images, metadata, archives, remaining, budget)
                proof = output/('cache-proof-'+instance+'-'+str(len(audit['attempts']))+'-'+str(len(audit['steps']))+'.json')
                save(proof, {'qualification': qualification, 'evidence': evidence, 'recorded_at': now()})
                attempt['proofs'].append({'path': str(proof), 'sha256': _hash(proof)})
                audit['qualification'] = qualification; save(path, audit)
                order = qualification['qualified_ids']
                if not order:
                    raise ProtectedCache('qualification_refused:' + ','.join(qualification['reason_codes']))
                if not audit['qualified_order']:
                    audit['qualified_order'] = order
                elif order != audit['qualified_order'][len(audit['pruned_ids']):]:
                    raise RuntimeError('剩余缓存顺序与已确认前缀不一致')
                _unchanged(bindings, blob_stamps)
                _images_absent(images, references, budget, evidence['queries'])
                # 修改前立即重新执行 du：检查每个当前子节点
                # 及其状态，不能只依赖所选叶节点的旧标记。
                fresh = _lines(_query(['docker', 'buildx', 'du', '--format', 'json'], budget, evidence['queries']))
                check = qualifying_cache_ids(remaining, fresh, evidence['build_evidence'],
                                             evidence['history_entries'], evidence['protected_ids'])
                chosen = set(order)
                if (check['qualified_ids'] != order or any(row.get('Shared') is not False
                        for row in fresh if row['ID'] in chosen)):
                    raise ProtectedCache('cache_state_changed_before_prune')
                key = order[0]; command = _prune_command(key)
                audit.update(pending_id=key, status='pruning'); save(path, audit)
                mutation_started = True
                answer = run_command(command, budget, capture=True)
                if answer.returncode:
                    raise RuntimeError('精确限定范围的缓存 prune 失败')
                after = _lines(_query(['docker', 'buildx', 'du', '--format', 'json'], budget, evidence['queries']))
                if key in {row['ID'] for row in after}:
                    raise RuntimeError('prune 后该精确缓存 ID 仍然存在')
                audit['pruned_ids'].append(key)
                audit['removed_ids'].append(key)
                audit['steps'].append({'cache_id': key, 'command': command,
                    'removed_verified': True, 'verified_at': now(),
                    'after_cache_ids': sorted(row['ID'] for row in after),
                    'owned_process_cleanup': getattr(answer, 'owned_process_cleanup', None),
                    'host_free_bytes_after': shutil.disk_usage(ROOT).free})
                audit.update(pending_id=None, status='checking'); save(path, audit)
                remaining = [key for key in recorded if key not in audit['pruned_ids']]
            audit['status'] = 'reclaimed'
            return audit
    except BaseException as error:
        audit.update(status='failed' if mutation_started else 'protected', error_type=type(error).__name__)
        if hasattr(error, 'owned_process_cleanup'):
            audit['owned_process_cleanup'] = error.owned_process_cleanup
        if isinstance(error, ProtectedCache):
            audit['reason'] = str(error)
        if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)) or not isinstance(error, Exception):
            raise
        if mutation_started:
            raise RuntimeError('缓存回收在修改后停止；重试前请检查审计记录') from error
        return audit
    finally:
        audit.update(finished_at=now(), host_free_bytes_after=shutil.disk_usage(ROOT).free)
        save(path, audit)
