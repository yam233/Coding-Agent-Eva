"""解析精确的历史源码字节，不重写冻结清单。

归档仅作为证据，不作为导入位置。归档索引在此固定；
只有已记录的旧路径与 SHA-256 组合才能选择历史快照。
"""

import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from harness.common.paths import ROOT

ARCHIVE_INDEX_SHA256 = 'b5ea0d07fc14ad4461c6ef8d8cb3e1703226ea9496aeee139eb71a3ed1c541e0'
ARCHIVE = 'harness/assets/provenance'


def _digest(content):
    return hashlib.sha256(content).hexdigest()


def _source_name(name):
    if (not isinstance(name, str) or not name.startswith('harness/')
            or '\\' in name or '\x00' in name
            or PurePosixPath(name).is_absolute()
            or any(part in ('', '.', '..') for part in name.split('/'))):
        raise ValueError('来源必须是 harness 内的规范相对路径')
    return name


def _hash(value):
    if not isinstance(value, str) or re.fullmatch('[0-9a-f]{64}', value) is None:
        raise ValueError('源文件哈希必须为小写 SHA-256')
    return value


def _path(root, name):
    """沿源文件或归档路径访问前，检查每个路径分量。"""
    path = root
    for part in name.split('/'):
        path = path / part
        if path.is_symlink():
            raise ValueError('来源溯源不允许使用符号链接')
    if not path.resolve().is_relative_to(root):
        raise ValueError('来源溯源路径超出仓库根目录')
    return path


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('归档索引键重复')
        result[key] = value
    return result


def _archive_entries(root):
    index = _path(root, ARCHIVE + '/index.json')
    raw = index.read_bytes()
    if _digest(raw) != ARCHIVE_INDEX_SHA256:
        raise ValueError('历史源码归档索引校验值不匹配')
    value = json.loads(raw, object_pairs_hook=_unique)
    if (not isinstance(value, dict) or set(value) != {'version', 'entries'}
            or value['version'] != 'harness-source-archive-v1'
            or not isinstance(value['entries'], list)):
        raise ValueError('历史源码归档索引无效')
    entries = {}
    for entry in value['entries']:
        if not isinstance(entry, dict) or set(entry) != {'path', 'sha256', 'snapshot'}:
            raise ValueError('历史源码归档条目无效')
        name, expected = _source_name(entry['path']), _hash(entry['sha256'])
        if entry['snapshot'] != expected + '.txt' or (name, expected) in entries:
            raise ValueError('历史源码归档条目无效或重复')
        entries[name, expected] = entry['snapshot']
    return entries


def resolve_source(name, expected, root=ROOT) -> Path:
    """返回匹配的当前源码，或已严格登记的精确快照。

    只有固定归档中存在所请求的旧字节时，才允许当前实现已变化。
    未知的路径与哈希组合、被修改的快照、路径穿越和符号链接一律拒绝，
    不使用替代内容。
    """
    name, expected = _source_name(name), _hash(expected)
    root = Path(root)
    if root.is_symlink():
        raise ValueError('仓库根目录不能是符号链接')
    root = root.resolve(strict=True)
    current = _path(root, name)
    if current.is_file() and _digest(current.read_bytes()) == expected:
        return current
    entries = _archive_entries(root)
    snapshot = entries.get((name, expected))
    if snapshot is None:
        raise ValueError(f'未知的历史源码路径与哈希组合：{name}')
    archived = _path(root, ARCHIVE + '/' + snapshot)
    if not archived.is_file() or _digest(archived.read_bytes()) != expected:
        raise ValueError(f'历史源码快照校验值不匹配：{name}')
    return archived
