"""Checksummed raw successful responses, serialized across processes by request key."""
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile

from harness.common.paths import ROOT
from harness.grading.judge.judge_client import wire_body
from harness.grading.score_run import digest, object_digest
from harness.specialty.specialty_artifacts import verify_bundle
from harness.runtime.usage import strict_json, validate_normalized_usage

DEFAULT_DIR = ROOT / '.cache/judge-v2'


def directory(path, protected):
    """Resolve the effective cache once, before any operation writes artifacts."""
    folder = Path(path or DEFAULT_DIR).expanduser().resolve()
    for path in protected:
        source = Path(path).resolve()
        if folder.is_relative_to(source) or source.is_relative_to(folder):
            raise ValueError('Judge cache overlaps protected inputs or output')
    return folder


def request_fingerprints(request, config, condition, task, evidence, terminal_hashes):
    body = wire_body(request['messages'], config)
    wire_hash = hashlib.sha256(body).hexdigest()
    key = object_digest({'version': 'judge-request-cache-v1', 'body_sha256': wire_hash,
                          'condition': condition, 'request': request, 'task': task,
                          'evidence': evidence, 'terminal_files_sha256': terminal_hashes})
    return key, wire_hash


@contextmanager
def locked(folder, key):
    folder.mkdir(exist_ok=True, parents=True)
    with (folder / (key + '.lock')).open('ab') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield folder / (key + '.json')


def verify_origin(origin, response, key):
    if (not isinstance(origin, dict) or origin.get('mode') != 'live'
            or origin.get('purpose') not in ('candidate', 'diagnostic', 'pilot')
            or origin.get('cache_key') != key or origin.get('response_sha256') != object_digest(response)
            or not all(isinstance(origin.get(k), str) and origin[k] for k in
                       ('attempt_id', 'timestamp', 'source_run_dir', 'parser_sha256', 'result_dir', 'input_sha256'))):
        raise ValueError('Invalid Judge live origin receipt')


def read(path, key):
    if not path.exists():
        return None
    value = strict_json(path.read_bytes())
    if not isinstance(value, dict) or value.pop('checksum', None) != object_digest(value):
        raise ValueError('Corrupt Judge cache entry')
    if value.get('version') != 'judge-cache-v1' or value.get('cache_key') != key:
        raise ValueError('Different Judge cache condition')
    response = value['response']
    if (not isinstance(response, dict) or set(response) != {'model', 'content', 'finish_reason', 'usage', 'usage_normalized'}
            or response.get('finish_reason') != 'stop'
            or not all(isinstance(response[k], str) and response[k].strip() for k in ('model', 'content'))):
        raise ValueError('Invalid Judge cached response')
    validate_normalized_usage(response['usage_normalized'])
    verify_origin(value['origin'], response, key)
    return value


class BatchPublication:
    """Keep each successful key locked until its final batch result exists."""
    def __init__(self):
        self.locks = ExitStack()
        self.pending = []
        self.children = []
        self.originals = []

    def bind_child(self, folder, manifest, check_sources):
        self.children.append((folder, manifest, check_sources))

    def bind_original(self, folder, receipt):
        self.originals.append((folder, receipt))

    def validate(self):
        for folder, manifest, check_sources in self.children:
            if verify_bundle(folder) != manifest:
                raise ValueError('Staged Judge child manifest changed')
            check_sources()
        for folder, receipt in self.originals:
            if original_candidate(receipt) != folder:
                raise ValueError('Original Judge candidate source changed')

    def defer(self, stack, path, key, response, origin):
        self.locks.enter_context(stack.pop_all())
        self.pending.append((path, key, response, origin))

    def publish(self):
        for path, key, response, origin in self.pending:
            publish(path, key, response, origin)


def publish(path, key, response, origin):
    verify_origin(origin, response, key)
    folder = Path(origin['result_dir'])
    manifest = verify_bundle(folder)
    receipt = strict_json((folder / 'receipt.json').read_bytes())
    if (manifest.get('mode') != 'live' or manifest.get('status') != 'scored_candidate'
            or manifest.get('cache_key') != key or receipt.get('origin') != origin):
        raise ValueError('Cannot cache an unpublished or different Judge result')
    entry = {'version': 'judge-cache-v1', 'cache_key': key, 'origin': origin, 'response': response}
    entry['checksum'] = object_digest(entry)
    try:
        with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            try:
                json.dump(entry, handle, ensure_ascii=False, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
    except OSError as exc:
        # The verified public result is already committed. Report a failed
        # optional cache write without losing that success or replaying the POST.
        logging.getLogger(__name__).warning(
            'Judge result published at %s; cache entry %s could not be written (%s)',
            folder, key, type(exc).__name__)


def original_candidate(receipt):
    """A batch can keep using a verified, existing original trial in its calibration map."""
    origin = receipt.get('origin')
    if not origin or origin.get('purpose') != 'candidate':
        return None
    folder = Path(origin['result_dir'])
    try:
        manifest = verify_bundle(folder)
        original = json.loads((folder / 'receipt.json').read_bytes())
        if (manifest.get('mode') == 'live' and manifest.get('status') == 'scored_candidate'
                and manifest.get('purpose') == 'candidate' and manifest.get('cache_key') == origin['cache_key']
                and original.get('origin') == origin and original.get('transport_attempted') is True
                and original.get('attempt_id') == origin['attempt_id']
                and all(digest(p) == sha for p, sha in manifest['source_files_sha256'].items())):
            return str(folder)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None
