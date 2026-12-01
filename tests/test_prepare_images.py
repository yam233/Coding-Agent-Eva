"""Pinned image preparation must stop promptly and reuse only verified bytes."""

import hashlib
from http.client import IncompleteRead
import importlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from urllib.error import HTTPError, URLError


def descriptor(content):
    return {'digest': 'sha256:' + hashlib.sha256(content).hexdigest(), 'size': len(content)}


def registry_fixture(root):
    key = 'sympy__sympy-19007'
    repo = 'swebench/sweb.eval.x86_64.sympy_1776_sympy-19007'
    config = b'{"architecture":"amd64","os":"linux","rootfs":{"diff_ids":[]}}'
    raw = json.dumps({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                      'config': descriptor(config), 'layers': []})
    manifest = dict(descriptor(raw.encode()), raw_json=raw)
    record = {'instance_id': key, 'repository': repo, 'status': 'resolved',
              'tag_ref': f'docker.io/{repo}:latest', 'amd64_manifest': manifest,
              'pinned_ref': f'docker.io/{repo}:latest@{manifest["digest"]}',
              'image_config': dict(descriptor(config), architecture='amd64', os='linux', rootfs_diff_ids=[])}
    path = root / 'registry.json'
    path.write_text(json.dumps({'instances': [record]}))
    return path, record


class Response:
    def __init__(self, data=b'', *, status=206, start=0, end=None, total=None, error=None):
        self.data, self.status_code, self.error = data, status, error
        self.headers = {'Content-Range': f'bytes {start}-{end if end is not None else len(data)-1}/{total if total is not None else len(data)}'}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError('https://registry-1.docker.io/blob', self.status_code, 'temporary', {}, None)

    def iter_content(self, size):
        if self.data:
            yield self.data
        if self.error:
            raise self.error


class Session:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.ranges = []

    def get(self, url, **kwargs):
        self.ranges.append(kwargs['headers']['Range'])
        return next(self.responses)


class PrepareImagesTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.runtime.prepare_images'))
        self.api = importlib.import_module('harness.runtime.prepare_images')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_unknown_instance_and_manifest_hash_mismatch_rejected(self):
        path, row = registry_fixture(self.root)
        with self.assertRaises(ValueError):
            self.api.load_record(path, 'sympy__missing')
        value = json.loads(path.read_text())
        value['instances'][0]['amd64_manifest']['raw_json'] += ' '
        path.write_text(json.dumps(value))
        with self.assertRaises(ValueError):
            self.api.load_record(path, row['instance_id'])

    def test_registry_pin_and_config_digest_must_agree(self):
        path, row = registry_fixture(self.root)
        value = json.loads(path.read_text())
        value['instances'][0]['image_config']['digest'] = 'sha256:' + 'f' * 64
        path.write_text(json.dumps(value))
        with self.assertRaises(ValueError):
            self.api.load_record(path, row['instance_id'])

    def test_official_descriptor_rootfs_and_agent_proxy_are_checked(self):
        _, row = registry_fixture(self.root)
        image = {'Id': row['amd64_manifest']['digest'], 'Architecture': 'amd64', 'Os': 'linux',
                 'Descriptor': {'digest': row['amd64_manifest']['digest']}, 'RootFS': {'Layers': []}}
        self.api.verify_official(row, image)
        with self.assertRaises(ValueError):
            self.api.verify_official(row, dict(image, RootFS={'Layers': ['unexpected']}))
        with self.assertRaises(ValueError):
            self.api.verify_official(row, dict(image, Descriptor={'digest': 'wrong'}))
        with self.assertRaises(ValueError):
            self.api.verify_agent(row, dict(image, Config={'Env': ['HTTPS_PROXY=http://secret']}))

    def test_cached_blob_reused_only_after_full_hash_check(self):
        good = self.root / 'old'
        good.mkdir()
        raw = b'original immutable cache'
        item = descriptor(raw)
        source = good / item['digest'][7:]
        source.write_bytes(raw)
        target = self.root / 'new' / source.name
        target.parent.mkdir()
        budget = self.api.Budget(5)
        self.assertEqual(self.api.reuse_blob(target, item, [good], budget), source)
        self.assertEqual(target.read_bytes(), raw)
        self.assertEqual(source.read_bytes(), raw)
        target.unlink()
        source.write_bytes(b'x' * len(raw))
        with self.assertRaises(ValueError):
            self.api.reuse_blob(target, item, [good], budget)
        self.assertFalse(target.exists())

    def test_corrupt_existing_destination_is_not_overwritten(self):
        raw = b'expected'
        target = self.root / 'blob'
        target.write_bytes(b'corrupt!')
        with self.assertRaises(ValueError):
            self.api.reuse_blob(target, descriptor(raw), [], self.api.Budget(5))
        self.assertEqual(target.read_bytes(), b'corrupt!')

    def test_partial_download_retries_from_actual_written_offset(self):
        raw = b'0123456789'
        session = Session([Response(raw[:4], end=9, total=10, error=URLError('connection reset')),
                           Response(raw[4:], start=4, end=9, total=10)])
        path = self.root / 'blob'
        errors = []
        self.api.download_blob(session, 'swebench/test', lambda: 'not-logged',
                               descriptor(raw), path, self.api.Budget(5), errors)
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(session.ranges, ['bytes=0-9', 'bytes=4-9'])
        self.assertEqual(len(errors), 1)
        self.assertNotIn('not-logged', json.dumps(errors))

    def test_one_chunk_has_at_most_two_total_attempts(self):
        session = Session([Response(status=503), Response(status=503), Response(b'never')])
        with self.assertRaises(HTTPError):
            self.api.download_blob(session, 'swebench/test', lambda: 'not-logged',
                                   descriptor(b'correct'), self.root / 'blob', self.api.Budget(5), [])
        self.assertEqual(len(session.ranges), 2)
        self.assertFalse((self.root / 'blob').exists())

    def test_truncated_http_body_retries_without_restarting_previous_bytes(self):
        raw = b'abcdefghij'
        session = Session([Response(raw[:3], end=9, total=10, error=IncompleteRead(b'', 7)),
                           Response(raw[3:], start=3, end=9, total=10)])
        path = self.root / 'blob'
        self.api.download_blob(session, 'swebench/test', lambda: 'not-logged',
                               descriptor(raw), path, self.api.Budget(5), [])
        self.assertEqual(session.ranges, ['bytes=0-9', 'bytes=3-9'])
        self.assertEqual(path.read_bytes(), raw)

    def test_download_with_wrong_digest_is_not_published(self):
        session = Session([Response(b'wrong')])
        with self.assertRaises(ValueError):
            self.api.download_blob(session, 'swebench/test', lambda: 'not-logged',
                                   descriptor(b'right'), self.root / 'blob', self.api.Budget(5), [])
        self.assertFalse((self.root / 'blob').exists())

    def test_external_command_obeys_remaining_total_budget(self):
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.api.run_command([sys.executable, '-c', 'import time; time.sleep(2)'],
                                 self.api.Budget(.15), self.root / 'command.log')
        self.assertLess(time.monotonic() - start, 1.0)

    def test_prepare_uses_cached_images_without_network_or_build(self):
        path, row = registry_fixture(self.root)
        official = {'Id': row['amd64_manifest']['digest'], 'Architecture': 'amd64', 'Os': 'linux',
                    'Descriptor': {'digest': row['amd64_manifest']['digest']}, 'RootFS': {'Layers': []}}
        agent = dict(official, Id='agent-id', Config={'Env': ['SAFE=1']})
        with patch.object(self.api, 'inspect_image', side_effect=[official, agent]), \
                patch.object(self.api, 'run_command', side_effect=AssertionError('must not build or download')), \
                redirect_stdout(io.StringIO()):
            result = self.api.prepare(path, row['instance_id'], self.root / 'case', timeout=5)
        self.assertEqual(result['status'], 'ready')
        saved = json.loads((self.root / 'case/images.json').read_text())
        self.assertEqual(saved['agent']['Id'], 'agent-id')
        self.assertNotIn('Config', saved['agent'])
        self.assertNotIn('SAFE', json.dumps(saved))

    def test_global_deadline_interrupts_a_stalled_operation_and_records_stop(self):
        path, row = registry_fixture(self.root)
        def stalled(*args):
            time.sleep(2)
        start = time.monotonic()
        with patch.object(self.api, 'inspect_image', side_effect=stalled), redirect_stdout(io.StringIO()):
            with self.assertRaises(TimeoutError):
                self.api.prepare(path, row['instance_id'], self.root / 'case', timeout=.1)
        self.assertLess(time.monotonic() - start, 1)
        report = json.loads(next((self.root / 'case').glob('image-preparation-*.json')).read_text())
        self.assertEqual(report['status'], 'needs_investigation')
        self.assertEqual(report['error_type'], 'PreparationTimeout')

    def test_ready_archive_requires_matching_registry_pin_and_content(self):
        path, row = registry_fixture(self.root)
        registry_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        archive = self.root / '.cache/existing.oci.tar'
        archive.parent.mkdir()
        archive.write_bytes(b'complete prior artifact')
        reports = self.root / 'outputs/old/recovery-day'
        reports.mkdir(parents=True)
        report = {'status': 'ready_for_import', 'instance_id': row['instance_id'],
                  'registry_sha256': registry_sha, 'pinned_ref': row['pinned_ref'],
                  'archive_path': str(archive), 'archive_bytes': archive.stat().st_size,
                  'archive_sha256': descriptor(archive.read_bytes())['digest']}
        (reports / ('oci-' + row['instance_id'] + '-download-v2.json')).write_text(json.dumps(report))
        with patch.object(self.api, 'ROOT', self.root):
            selected, metadata = self.api.ready_archive(row, registry_sha, self.api.Budget(5))
            self.assertEqual(selected, archive)
            self.assertEqual(metadata['archive_sha256'], report['archive_sha256'])
            self.assertEqual(self.api.ready_archive(row, 'different-registry', self.api.Budget(5)), (None, None))
            archive.write_bytes(b'corrupted old artifact')
            with self.assertRaises(ValueError):
                self.api.ready_archive(row, registry_sha, self.api.Budget(5))

    def test_import_timeout_preserves_audit_for_daemon_investigation(self):
        path, row = registry_fixture(self.root)
        archive = self.root / 'old.oci.tar'
        archive.write_bytes(b'prior')
        with patch.object(self.api, 'inspect_image', return_value=None), \
                patch.object(self.api, 'ready_archive', return_value=(archive, {'sha256': 'verified'})), \
                patch.object(self.api, 'run_command', side_effect=subprocess.TimeoutExpired('docker load', .1)), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.api.prepare(path, row['instance_id'], self.root / 'case', timeout=5)
        report = json.loads(next((self.root / 'case').glob('image-preparation-*.json')).read_text())
        self.assertEqual(report['status'], 'needs_investigation')
        self.assertEqual(report['stage'], 'import_archive')
        self.assertIn('daemon', report['note'])
        self.assertEqual(archive.read_bytes(), b'prior')

    def test_build_timeout_keeps_prior_cache_inventory_for_scoped_cleanup(self):
        path, row = registry_fixture(self.root)
        official = {'Id': row['amd64_manifest']['digest'], 'Architecture': 'amd64', 'Os': 'linux',
                    'Descriptor': {'digest': row['amd64_manifest']['digest']}, 'RootFS': {'Layers': []}}
        binary = self.root / '.cache/agent-binary-context/usr/local/bin/openhands-agent-server'
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b'fixture binary')
        (self.root / 'config').mkdir()
        (self.root / 'config/swebench-agent-binary.json').write_text(json.dumps({
            'binary_sha256': hashlib.sha256(binary.read_bytes()).hexdigest()}))
        def command(args, *unused, **kwargs):
            if args[1:3] == ['buildx', 'du']:
                return subprocess.CompletedProcess(args, 0, '{"ID":"preexisting","Reclaimable":true}\n', '')
            raise subprocess.TimeoutExpired('docker build', .1)
        with patch.object(self.api, 'ROOT', self.root), \
                patch.object(self.api, 'inspect_image', side_effect=[official, None]), \
                patch.object(self.api, 'run_command', side_effect=command), redirect_stdout(io.StringIO()):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.api.prepare(path, row['instance_id'], self.root / 'case', timeout=5)
        report = json.loads(next((self.root / 'case').glob('image-preparation-*.json')).read_text())
        self.assertEqual(report['build_cache_before_ids'], ['preexisting'])
        self.assertEqual(report['created_cache_ids'], [])


if __name__ == '__main__':
    unittest.main()
