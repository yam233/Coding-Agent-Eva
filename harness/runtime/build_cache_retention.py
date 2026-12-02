"""以纯函数保守判定推定归属于本项目的缓存链是否符合条件。

此模块不调用 Docker，不读取文件，也不执行删除。BuildKit 历史记录没有提供
不透明缓存 ID 到构建结果的映射。因此，符合条件只表示所给证据支持该推断，
不构成密码学意义上的归属证明。调用方必须收集完整清单、校验冷存储归档，
并在执行任何独立操作之前立即复查符合条件的精确 ID 和活动租约。
"""

from datetime import datetime, timezone
import re
from urllib.parse import parse_qs, urlsplit

_CACHE_ID = re.compile(r'[a-z0-9]{20,64}\Z')
_DIGEST = re.compile(r'sha256:[a-f0-9]{64}\Z')
_TIME = re.compile(
    r'(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})'
    r'(?:\.(\d{1,9}))? ?(Z|[+-]\d{2}:?\d{2})(?: [A-Za-z_/]+)?\Z')


def _timestamp(value):
    match = _TIME.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError('必须提供带时区的绝对时间戳')
    day, clock, fraction, offset = match.groups()
    offset = '+00:00' if offset == 'Z' else offset
    if len(offset) == 5:
        offset = offset[:3] + ':' + offset[3:]
    instant = datetime.fromisoformat(day + 'T' + clock + offset).astimezone(timezone.utc)
    delta = instant - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 10**9 + int((fraction or '').ljust(9, '0'))


def _material_uri(uri, repository, pin):
    if not isinstance(uri, str):
        return False
    parsed = urlsplit(uri)
    return (parsed.scheme == 'pkg' and not parsed.netloc and not parsed.fragment
            and parsed.path == 'docker/' + repository + '@latest'
            and parse_qs(parsed.query, keep_blank_values=True) == {
                'digest': [pin], 'platform': ['linux/amd64']})


def qualifying_cache_ids(recorded_ids, cache_records, build_evidence, history_entries,
                         protected_ids=()):
    """仅在所有保守检查通过后，按叶节点优先顺序返回精确 ID。

    ``cache_records`` 是完整的 ``docker buildx du --format json`` 清单。
    ``history_entries`` 包含覆盖目标时间窗口的全部已检查构建记录，
    包括正在运行和失败的构建。``build_evidence`` 包含：
    ``instance_id``、``pinned_ref``、``agent_image_id``、``archived_agent_id``、
    ``archive_verified``、``history_inventory_complete``、
    ``cache_inventory_complete``、``known_references``（缓存 ID 到所属实例 ID 的映射）、
    ``build_metadata``（构建元数据 JSON），以及 ``build_history``
    （目标的 ``docker buildx history inspect --format json`` 记录）。

    清单完整性和归档校验标记声明调用方已完成相应操作；此纯函数无法确立这些外部事实。
    候选集必须整体符合条件。记录集合之外的共享祖先会列出供保护，绝不作为删除对象返回。
    """
    result = {'qualified_ids': [], 'ownership': 'inferred', 'reason_codes': [],
              'evidence': {}, 'action': 'qualification_only'}

    def refuse(reason):
        result['reason_codes'] = [reason]
        return result

    if (not isinstance(recorded_ids, (list, tuple)) or not recorded_ids
            or any(not isinstance(key, str) or not _CACHE_ID.fullmatch(key) for key in recorded_ids)
            or len(set(recorded_ids)) != len(recorded_ids)):
        return refuse('invalid_recorded_ids')
    chosen = set(recorded_ids)
    if not isinstance(build_evidence, dict) or any(build_evidence.get(key) is not True for key in (
            'archive_verified', 'history_inventory_complete', 'cache_inventory_complete')):
        return refuse('incomplete_evidence')
    instance = build_evidence.get('instance_id')
    if not isinstance(instance, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+', instance):
        return refuse('build_identity_unbound')
    repository = 'swebench/sweb.eval.x86_64.' + instance.replace('__', '_1776_')
    expected_prefix = 'docker.io/' + repository + ':latest@'
    pinned_ref = build_evidence.get('pinned_ref', '')
    if (not isinstance(pinned_ref, str) or not pinned_ref.startswith(expected_prefix)
            or not _DIGEST.fullmatch(pinned_ref[len(expected_prefix):])):
        return refuse('official_material_unbound')
    pin = pinned_ref[len(expected_prefix):]
    metadata, history = build_evidence.get('build_metadata'), build_evidence.get('build_history')
    if not isinstance(metadata, dict) or not isinstance(history, dict):
        return refuse('incomplete_evidence')
    image_id = build_evidence.get('agent_image_id')
    descriptor = metadata.get('containerimage.descriptor')
    if (not isinstance(image_id, str) or not _DIGEST.fullmatch(image_id)
            or build_evidence.get('archived_agent_id') != image_id
            or metadata.get('containerimage.digest') != image_id
            or not isinstance(descriptor, dict) or descriptor.get('digest') != image_id):
        return refuse('image_identity_unbound')
    repository_tag = 'coding-agent-eval/gold30-' + instance.lower().replace('__', '-')
    tag = build_evidence.get('agent_image_tag', repository_tag + ':v1')
    if not isinstance(tag, str) or not re.fullmatch(re.escape(repository_tag) + r':(?:v1|recipe-[0-9a-f]{64})', tag):
        return refuse('build_identity_unbound')
    name = metadata.get('image.name', '')
    full_ref = metadata.get('buildx.build.ref')
    if (not isinstance(name, str) or name.removeprefix('docker.io/') != tag
            or not isinstance(full_ref, str) or not _CACHE_ID.fullmatch(full_ref.rsplit('/', 1)[-1])
            or history.get('Ref') != full_ref.rsplit('/', 1)[-1]
            or history.get('Context') != 'docker/swebench-agent'
            or history.get('Dockerfile') != 'docker/swebench-agent/Dockerfile'
            or history.get('Platform') != ['linux/amd64'] or history.get('Status') != 'completed'):
        return refuse('build_identity_unbound')
    build_ref = history['Ref']
    attachments = history.get('Attachments')
    if (not isinstance(attachments, list) or not any(isinstance(item, dict)
            and item.get('Digest') == image_id
            and item.get('Type') in {'application/vnd.oci.image.index.v1+json',
                                    'application/vnd.oci.image.manifest.v1+json'}
            for item in attachments)):
        return refuse('image_identity_unbound')
    materials = history.get('Materials')
    provenance = metadata.get('buildx.build.provenance')
    provenance_materials = provenance.get('materials') if isinstance(provenance, dict) else None
    if (not isinstance(materials, list) or len(materials) != 1
            or not isinstance(materials[0], dict)
            or not _material_uri(materials[0].get('URI'), repository, pin)
            or materials[0].get('Digests') != [pin]
            or not isinstance(provenance_materials, list) or len(provenance_materials) != 1
            or not isinstance(provenance_materials[0], dict)
            or not _material_uri(provenance_materials[0].get('uri'), repository, pin)
            or provenance_materials[0].get('digest') != {'sha256': pin[7:]}):
        return refuse('official_material_unbound')
    try:
        started, completed = _timestamp(history.get('StartedAt')), _timestamp(history.get('CompletedAt'))
        if completed <= started:
            raise ValueError('时间区间无效')
    except (ValueError, TypeError, OverflowError):
        return refuse('invalid_build_window')
    if not isinstance(history_entries, (list, tuple)):
        return refuse('incomplete_evidence')
    current_count, seen_refs = 0, set()
    for entry in history_entries:
        if not isinstance(entry, dict) or not isinstance(entry.get('Ref'), str):
            return refuse('invalid_history_inventory')
        ref = entry['Ref']
        if ref in seen_refs:
            return refuse('invalid_history_inventory')
        seen_refs.add(ref)
        if ref == build_ref:
            if entry != history:
                return refuse('current_history_changed')
            current_count += 1
            continue
        try:
            other_start = _timestamp(entry.get('StartedAt'))
            other_end = _timestamp(entry['CompletedAt']) if entry.get('CompletedAt') else None
            if other_end is not None and other_end < other_start:
                raise ValueError('时间区间无效')
        except (ValueError, TypeError, OverflowError):
            return refuse('invalid_history_inventory')
        if other_start <= completed and (other_end is None or other_end >= started):
            return refuse('overlapping_build')
    if current_count != 1:
        return refuse('current_history_missing')
    if not isinstance(cache_records, (list, tuple)):
        return refuse('incomplete_evidence')
    inventory = {}
    for item in cache_records:
        if (not isinstance(item, dict) or not isinstance(item.get('ID'), str)
                or not _CACHE_ID.fullmatch(item['ID']) or item['ID'] in inventory):
            return refuse('invalid_cache_inventory')
        parents = item.get('Parents')
        parents = [] if parents is None else parents
        if (not isinstance(parents, list) or any(not isinstance(key, str) or not _CACHE_ID.fullmatch(key)
                                               for key in parents) or len(set(parents)) != len(parents)):
            return refuse('invalid_cache_inventory')
        inventory[item['ID']] = item
    if not chosen <= inventory.keys():
        return refuse('recorded_cache_missing')
    if (not isinstance(protected_ids, (list, tuple, set, frozenset))
            or any(not isinstance(key, str) or not _CACHE_ID.fullmatch(key) for key in protected_ids)):
        return refuse('invalid_protection_inventory')
    if chosen.intersection(protected_ids):
        return refuse('protected_cache')
    owners = build_evidence.get('known_references')
    if not isinstance(owners, dict) or not chosen <= owners.keys():
        return refuse('missing_reference_inventory')
    for key in chosen:
        references = owners[key]
        if not isinstance(references, (list, tuple)) or not references:
            return refuse('missing_reference_inventory')
        if any(owner != instance for owner in references):
            return refuse('foreign_known_reference')
        item = inventory[key]
        if (item.get('Mutable') is not False or item.get('Reclaimable') is not True
                or type(item.get('UsageCount')) is not int or item['UsageCount'] != 1
                or item.get('Type') != 'regular'):
            return refuse('cache_not_exclusive_idle')
        try:
            created = _timestamp(item.get('CreatedAt'))
        except (ValueError, TypeError, OverflowError):
            return refuse('invalid_cache_time')
        if not started <= created <= completed:
            return refuse('cache_outside_build_window')
    children = {key: [] for key in chosen}
    for key, item in inventory.items():
        for parent in item.get('Parents') or []:
            if parent in chosen:
                if key not in chosen:
                    return refuse('external_child')
                children[parent].append(key)
    leaves = [key for key, values in children.items() if not values]
    if len(leaves) != 1:
        return refuse('not_one_closed_chain')
    ordered, external = [], set()
    current = leaves[0]
    while current in chosen:
        if current in ordered:
            return refuse('not_one_closed_chain')
        ordered.append(current)
        parents = inventory[current].get('Parents') or []
        if len(parents) > 1:
            return refuse('not_one_closed_chain')
        if not parents:
            break
        current = parents[0]
        if current not in chosen:
            if current not in inventory:
                return refuse('invalid_cache_inventory')
            external.add(current)
    if set(ordered) != chosen:
        return refuse('not_one_closed_chain')
    result['qualified_ids'] = ordered
    result['evidence'] = {'instance_id': instance, 'build_ref': build_ref,
        'agent_image_id': image_id, 'official_pin': pinned_ref,
        'started_at': history['StartedAt'], 'completed_at': history['CompletedAt'],
        'external_parent_ids': sorted(external), 'cache_count': len(ordered),
        'limits': '根据调用方提供的完整清单推断；BuildKit 没有提供 ID 到结果的映射。'}
    return result
