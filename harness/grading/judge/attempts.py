"""Durable, answer-free accounting evidence for admitted Judge POSTs.

The attempts/ subdirectory is independent of reusable responses. Retain it
when disposing of cache entries. An unsettled admission has unknown spend.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from harness.runtime.usage import fingerprint, normalize_usage, strict_json, validate_normalized_usage

VERSION = 'judge-attempt-v1'


def _sync_dir(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, value):
    data = dict(value, checksum=fingerprint(value))
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(data, handle, ensure_ascii=False, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
            temp.replace(path)
            _sync_dir(path.parent)
        finally:
            temp.unlink(missing_ok=True)


def begin(cache_dir, *, identity, source, result, condition, agent_condition_sha256, judge_version, prompt_version,
          purpose, cache_key, wire_sha256):
    folder = cache_dir / 'attempts'
    folder.mkdir(exist_ok=True)
    _sync_dir(cache_dir)
    ident = uuid4().hex
    path = folder / (ident + '.json')
    record = {'version': VERSION, 'attempt_id': ident, 'state': 'admitted', 'purpose': purpose,
              'timestamp': datetime.now(timezone.utc).isoformat(), 'run_id': identity['run_id'],
              'instance_id': identity['instance_id'], 'source_run_dir': str(source), 'result_dir': str(result),
              'identity_sha256': fingerprint(identity), 'condition': condition,
              'agent_condition_sha256': agent_condition_sha256, 'judge_version': judge_version,
              'prompt_version': prompt_version, 'cache_key': cache_key, 'wire_sha256': wire_sha256,
              'usage_normalized': normalize_usage(None)}
    _write(path, record)
    return path, record


def settle(attempt, normalized):
    path, record = attempt
    validate_normalized_usage(normalized)
    _write(path, dict(record, state='settled', usage_normalized=normalized))


def read(path):
    record = strict_json(path.read_bytes())
    if not isinstance(record, dict) or record.pop('checksum', None) != fingerprint(record):
        raise ValueError('Judge attempt journal checksum mismatch')
    ident = record.get('attempt_id')
    if (record.get('version') != VERSION or not isinstance(ident, str)
            or not re.fullmatch('[0-9a-f]{32}', ident) or path.name != ident + '.json'
            or record.get('state') not in ('admitted', 'settled')
            or record.get('purpose') not in ('candidate', 'pilot', 'diagnostic')):
        raise ValueError('Invalid Judge attempt journal identity or state')
    for field in ('identity_sha256', 'agent_condition_sha256', 'cache_key', 'wire_sha256'):
        if not isinstance(record.get(field), str) or not re.fullmatch('[0-9a-f]{64}', record[field]):
            raise ValueError('Invalid Judge attempt journal fingerprint')
    for field in ('timestamp', 'run_id', 'instance_id', 'source_run_dir', 'result_dir', 'judge_version', 'prompt_version'):
        if not isinstance(record.get(field), str) or not record[field]:
            raise ValueError('Invalid Judge attempt journal metadata')
    condition = record.get('condition')
    if (not isinstance(condition, dict) or not all(isinstance(v, str) and v for v in condition.values())
            or not {'policy_sha256', 'judge_config_sha256', 'prompt_sha256', 'model_id'} <= condition.keys()):
        raise ValueError('Invalid Judge attempt condition')
    normalized = record.get('usage_normalized')
    validate_normalized_usage(normalized)
    unknown = normalize_usage(None)
    if (set(normalized) != set(unknown) or normalized['billed_tokens'].keys() != unknown['billed_tokens'].keys()
            or normalized['billing_source'] not in (None, 'go', 'go-plus', 'free', 'balance', 'byok')
            or (record['state'] == 'admitted' and normalized != unknown)):
        raise ValueError('Invalid Judge attempt accounting')
    return record
