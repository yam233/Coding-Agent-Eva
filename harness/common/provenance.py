"""Resolve exact historical source bytes without rewriting frozen manifests.

The archive is evidence, never an import location. Its index is pinned here;
only the recorded old path and SHA-256 pair can select a historical snapshot.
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
        raise ValueError('Source must be a canonical relative path inside harness')
    return name


def _hash(value):
    if not isinstance(value, str) or re.fullmatch('[0-9a-f]{64}', value) is None:
        raise ValueError('Expected a lowercase SHA-256 source hash')
    return value


def _path(root, name):
    """Check every component before following a source or archive path."""
    path = root
    for part in name.split('/'):
        path = path / part
        if path.is_symlink():
            raise ValueError('Symlinks are not permitted in source provenance')
    if not path.resolve().is_relative_to(root):
        raise ValueError('Source provenance escapes the repository root')
    return path


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate archive index key')
        result[key] = value
    return result


def _archive_entries(root):
    index = _path(root, ARCHIVE + '/index.json')
    raw = index.read_bytes()
    if _digest(raw) != ARCHIVE_INDEX_SHA256:
        raise ValueError('Historical source archive index checksum mismatch')
    value = json.loads(raw, object_pairs_hook=_unique)
    if (not isinstance(value, dict) or set(value) != {'version', 'entries'}
            or value['version'] != 'harness-source-archive-v1'
            or not isinstance(value['entries'], list)):
        raise ValueError('Invalid historical source archive index')
    entries = {}
    for entry in value['entries']:
        if not isinstance(entry, dict) or set(entry) != {'path', 'sha256', 'snapshot'}:
            raise ValueError('Invalid historical source archive entry')
        name, expected = _source_name(entry['path']), _hash(entry['sha256'])
        if entry['snapshot'] != expected + '.txt' or (name, expected) in entries:
            raise ValueError('Invalid or duplicate historical source archive entry')
        entries[name, expected] = entry['snapshot']
    return entries


def resolve_source(name, expected, root=ROOT) -> Path:
    """Return a matching current source or a strictly registered exact snapshot.

    A changed current implementation is permitted only when the requested old
    bytes are present in the pinned archive. Unknown path/hash pairs, modified
    snapshots, path traversal and symlinks are rejected rather than substituted.
    """
    name, expected = _source_name(name), _hash(expected)
    root = Path(root)
    if root.is_symlink():
        raise ValueError('Repository root must not be a symlink')
    root = root.resolve(strict=True)
    current = _path(root, name)
    if current.is_file() and _digest(current.read_bytes()) == expected:
        return current
    entries = _archive_entries(root)
    snapshot = entries.get((name, expected))
    if snapshot is None:
        raise ValueError(f'Unknown historical source path/hash pair: {name}')
    archived = _path(root, ARCHIVE + '/' + snapshot)
    if not archived.is_file() or _digest(archived.read_bytes()) != expected:
        raise ValueError(f'Historical source snapshot checksum mismatch: {name}')
    return archived
