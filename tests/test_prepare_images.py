"""锁定镜像的准备必须及时停止，并且只能复用已校验字节。"""

import hashlib
from http.client import IncompleteRead
import importlib
import importlib.util
import inspect
import io
import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from contextlib import nullcontext, redirect_stdout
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


def stream_prepare_fixture(root):
    path, row = registry_fixture(root)
    cache = root / '.cache/harness-images/blobs/sha256'
    cache.mkdir(parents=True)
    (cache / row['image_config']['digest'][7:]).write_bytes(
        b'{"architecture":"amd64","os":"linux","rootfs":{"diff_ids":[]}}')
    (root / 'config').mkdir()
    (root / 'config/swebench-agent-binary.json').write_text(json.dumps({'binary_sha256': 'a' * 64}))
    dockerfile = root / 'docker/swebench-agent/Dockerfile'
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text('# test recipe\n')
    return path, row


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

    def test_missing_cold_record_allows_first_build_without_docker_or_network(self):
        self.assertTrue(hasattr(self.api, 'restore_cached_agent'))
        with patch.object(self.api, 'inspect_image', side_effect=AssertionError('非预期的 Docker 调用')):
            self.assertIsNone(self.api.restore_cached_agent('agent:case', self.root, self.root,
                                                           {}, self.api.Budget(30)))

    def test_cold_restore_rejects_changed_recipe_before_agent_execution(self):
        self.assertTrue(hasattr(self.api, 'restore_cached_agent'))
        folder=self.root/'records';folder.mkdir()
        (folder/(hashlib.sha256(b'agent:case').hexdigest()+'.json')).write_text('{}')
        with patch('harness.runtime.image_store.restore_image', return_value={}), \
             patch.object(self.api,'inspect_image', return_value={'Config':{'Labels':{}}}):
            with self.assertRaisesRegex(ValueError, '配方'):
                self.api.restore_cached_agent('agent:case',self.root,self.root,
                                             {'sha256':'a','apt_mirror':''},self.api.Budget(30))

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
            self.api.verify_agent(row['image_config']['rootfs_diff_ids'], dict(image, Config={'Env': ['HTTPS_PROXY=http://secret']}))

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

    def test_stream_archive_delivers_tar_and_hash_without_storing_archive_or_child_output(self):
        self.assertIsNotNone(getattr(self.api, 'stream_archive', None))
        blob = self.root / 'blob'
        blob.write_bytes(b'verified layer bytes')
        received = self.root / 'received.json'
        program = ('import hashlib,io,json,pathlib,sys,tarfile; '
                   'sys.stdout.write("token-do-not-log"*10000); sys.stdout.flush(); '
                   'sys.stderr.write("token-do-not-log"*10000); sys.stderr.flush(); '
                   'data=sys.stdin.buffer.read(); '
                   'archive=tarfile.open(fileobj=io.BytesIO(data)); '
                   'value={"bytes":len(data),"sha256":"sha256:"+hashlib.sha256(data).hexdigest(),'
                   '"members":{m.name:archive.extractfile(m).read().decode() for m in archive}}; '
                   f'pathlib.Path({str(received)!r}).write_text(json.dumps(value))')
        audit, log = {}, self.root / 'import.log'
        self.api.stream_archive([(blob, 'blobs/sha256/fixture')],
                                [sys.executable, '-c', program], self.api.Budget(5), log, audit)
        value = json.loads(received.read_text())
        self.assertEqual(value['members'], {'blobs/sha256/fixture': 'verified layer bytes'})
        self.assertEqual(audit['stream_sha256'], value['sha256'])
        self.assertEqual(audit['stream_bytes'], value['bytes'])
        self.assertTrue(audit['stream_completed'])
        self.assertFalse(list(self.root.rglob('*.tar')))
        self.assertNotIn('token-do-not-log', log.read_text() + json.dumps(audit))
        self.assertEqual(blob.read_bytes(), b'verified layer bytes')

    def test_stream_archive_nonzero_reader_is_not_marked_complete(self):
        self.assertIsNotNone(getattr(self.api, 'stream_archive', None))
        blob = self.root / 'blob'
        blob.write_bytes(b'reusable bytes')
        audit = {}
        with self.assertRaises(RuntimeError):
            self.api.stream_archive([(blob, 'blob')],
                                    [sys.executable, '-c', 'import sys; sys.stdin.buffer.read(); sys.exit(7)'],
                                    self.api.Budget(5), self.root / 'import.log', audit)
        self.assertFalse(audit['stream_completed'])
        self.assertEqual(blob.read_bytes(), b'reusable bytes')

    def test_stream_archive_stalled_stdin_cancels_only_its_own_group(self):
        self.assertIsNotNone(getattr(self.api, 'stream_archive', None))
        blob = self.root / 'blob'
        blob.write_bytes(b'x' * (2 * 1024 * 1024))
        audit, log = {}, self.root / 'import.log'
        survivor = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                   start_new_session=True)
        try:
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                self.api.stream_archive([(blob, 'blob')],
                                        [sys.executable, '-c', 'import time; time.sleep(30)'],
                                        self.api.Budget(.15), log, audit)
            self.assertLess(time.monotonic() - started, 2)
            self.assertFalse(audit['stream_completed'])
            self.assertIsNone(survivor.poll())
            group = json.loads(log.read_text().splitlines()[0])['process_group']
            with self.assertRaises(ProcessLookupError):
                os.killpg(group, 0)
            self.assertEqual(blob.stat().st_size, 2 * 1024 * 1024)
        finally:
            survivor.terminate()
            survivor.wait(timeout=2)

    def test_stream_archive_closed_stdin_preserves_blob_and_reaps_reader(self):
        blob = self.root / 'blob'
        blob.write_bytes(b'x' * (2 * 1024 * 1024))
        audit, log = {}, self.root / 'import.log'
        with self.assertRaises(BrokenPipeError):
            self.api.stream_archive([(blob, 'blob')],
                                    [sys.executable, '-c', 'import os,time; os.close(0); time.sleep(30)'],
                                    self.api.Budget(5), log, audit)
        self.assertFalse(audit['stream_completed'])
        self.assertEqual(blob.stat().st_size, 2 * 1024 * 1024)
        group = json.loads(log.read_text().splitlines()[0])['process_group']
        with self.assertRaises(ProcessLookupError):
            os.killpg(group, 0)

    def test_stream_archive_alarm_cancels_stalled_write_without_resource_leaks(self):
        blob = self.root / 'blob'
        blob.write_bytes(b'x' * (2 * 1024 * 1024))
        budget, audit, log = self.api.Budget(.15), {}, self.root / 'import.log'
        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter('always', ResourceWarning)
            with self.assertRaises(TimeoutError), self.api.wall_deadline(budget):
                self.api.stream_archive([(blob, 'blob')],
                                        [sys.executable, '-c', 'import time; time.sleep(30)'], budget, log, audit)
        self.assertFalse([warning for warning in emitted if warning.category is ResourceWarning])
        self.assertFalse(audit['stream_completed'])
        group = json.loads(log.read_text().splitlines()[0])['process_group']
        with self.assertRaises(ProcessLookupError):
            os.killpg(group, 0)

    def test_stream_archive_sigterm_cancels_stalled_writer_group(self):
        blob, log = self.root / 'blob', self.root / 'sigterm-import.log'
        blob.write_bytes(b'x' * (2 * 1024 * 1024))
        code = ('import sys; from pathlib import Path\n'
                'from harness.runtime.prepare_images import Budget,wall_deadline,stream_archive\n'
                'budget=Budget(20)\n'
                'with wall_deadline(budget):\n'
                f' stream_archive([(Path({str(blob)!r}),"blob")],'
                '[sys.executable,"-c","import time; time.sleep(30)"],'
                f'budget,Path({str(log)!r}),{{}})\n')
        helper = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, start_new_session=True)
        group = None
        try:
            until = time.monotonic() + 3
            while time.monotonic() < until:
                if log.exists() and log.stat().st_size:
                    group = json.loads(log.read_text().splitlines()[0])['process_group']
                    break
                time.sleep(.02)
            self.assertIsNotNone(group, '辅助进程未启动流读取器')
            os.kill(helper.pid, signal.SIGTERM)
            helper.communicate(timeout=3)
            self.assertNotEqual(helper.returncode, 0)
            self.assertFalse(json.loads(log.read_text().splitlines()[-1])['stream_completed'])
            with self.assertRaises(ProcessLookupError):
                os.killpg(group, 0)
        finally:
            for owned_group in (group, helper.pid):
                if owned_group is not None:
                    try:
                        os.killpg(owned_group, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            helper.communicate(timeout=2)

    def test_build_layout_checks_all_cached_blobs_without_creating_tar(self):
        self.assertIsNotNone(getattr(self.api, 'build_layout', None))
        path, row = registry_fixture(self.root)
        manifest = json.loads(row['amd64_manifest']['raw_json'])
        cache = self.root / '.cache/harness-images/blobs/sha256'
        cache.mkdir(parents=True)
        config = cache / row['image_config']['digest'][7:]
        config.write_bytes(b'{"architecture":"amd64","os":"linux","rootfs":{"diff_ids":[]}}')
        output = self.root / 'case'
        output.mkdir()
        audit = {'blobs': [], 'network_errors': []}
        with patch.object(self.api, 'ROOT', self.root):
            members = self.api.build_layout(row, manifest, output, 'http://127.0.0.1:7890',
                                           self.api.Budget(5), audit)
        self.assertEqual([name for _, name in members], [
            'oci-layout', 'index.json', 'blobs/sha256/' + row['amd64_manifest']['digest'][7:],
            'blobs/sha256/' + row['image_config']['digest'][7:]])
        self.assertFalse(list(output.glob('*.tar')))
        self.assertEqual(audit['blobs'][0]['origin'], 'verified_cache')
        self.assertTrue(config.exists())
        config.write_bytes(b'corrupt')
        with patch.object(self.api, 'ROOT', self.root), self.assertRaises(ValueError):
            self.api.build_layout(row, manifest, output, 'http://127.0.0.1:7890', self.api.Budget(5), audit)
        self.assertEqual(config.read_bytes(), b'corrupt')

    def test_prepare_stream_import_preserves_existing_tar_and_checks_final_pin(self):
        self.assertIn('stream_import', inspect.signature(self.api.prepare).parameters)
        path, row = stream_prepare_fixture(self.root)
        official = {'Id': 'official-id', 'Architecture': 'amd64', 'Os': 'linux',
                    'Descriptor': {'digest': row['amd64_manifest']['digest']}, 'RootFS': {'Layers': []}}
        real_popen = subprocess.Popen
        observed = self.root / 'received.json'
        reader = ('import io,json,pathlib,sys,tarfile; data=sys.stdin.buffer.read(); '
                  'archive=tarfile.open(fileobj=io.BytesIO(data)); '
                  f'pathlib.Path({str(observed)!r}).write_text(json.dumps(archive.getnames()))')
        def local_reader(args, **kwargs):
            self.assertEqual(args, ['docker', 'load', '--platform', 'linux/amd64'])
            return real_popen([sys.executable, '-c', reader], **kwargs)
        with patch.object(self.api, 'ROOT', self.root):
            recipe = self.api.agent_recipe(row, None, self.api.Budget(5), proxy_url=self.api.DEFAULT_IMAGE_PROXY)
            agent = dict(official, Id='sha256:' + 'b' * 64, Config={'Env': [], 'Labels': {
                self.api.RECIPE_LABEL: recipe['sha256'], self.api.MIRROR_LABEL: ''}})
            for valid_pin in (True, False):
                with self.subTest(valid_pin=valid_pin):
                    output = self.root / str(valid_pin)
                    output.mkdir()
                    prior_archive = output / 'official.oci.tar'
                    prior_archive.write_bytes(b'keep this existing archive')
                    imported = official if valid_pin else dict(official, Descriptor={'digest': 'wrong'})
                    with patch.object(self.api, 'inspect_image', side_effect=[None, imported, agent]), \
                            patch.object(self.api.subprocess, 'Popen', side_effect=local_reader), \
                            redirect_stdout(io.StringIO()):
                        if valid_pin:
                            result = self.api.prepare(path, row['instance_id'], output, timeout=5, stream_import=True)
                            self.assertEqual(result['status'], 'ready')
                            self.assertTrue(result['stream_completed'])
                            self.assertEqual(result['import_mode'], 'stream')
                        else:
                            with self.assertRaises(ValueError):
                                self.api.prepare(path, row['instance_id'], output, timeout=5, stream_import=True)
                            result = json.loads(next(output.glob('image-preparation-*.json')).read_text())
                            self.assertEqual(result['status'], 'needs_investigation')
                            self.assertFalse((output / 'images.json').exists())
                    self.assertEqual(prior_archive.read_bytes(), b'keep this existing archive')
                    self.assertEqual(list(output.glob('*.tar')), [prior_archive])
                    self.assertEqual(json.loads(observed.read_text()), ['oci-layout', 'index.json',
                        'blobs/sha256/' + row['amd64_manifest']['digest'][7:],
                        'blobs/sha256/' + row['image_config']['digest'][7:]])

    def test_prepare_stream_failure_keeps_verified_blobs_and_failure_audit(self):
        self.assertIn('stream_import', inspect.signature(self.api.prepare).parameters)
        path, row = stream_prepare_fixture(self.root)
        real_popen = subprocess.Popen
        def failed_reader(args, **kwargs):
            return real_popen([sys.executable, '-c', 'import sys; sys.stdin.buffer.read(); sys.exit(7)'], **kwargs)
        output = self.root / 'case'
        with patch.object(self.api, 'ROOT', self.root), \
                patch.object(self.api, 'inspect_image', return_value=None), \
                patch.object(self.api.subprocess, 'Popen', side_effect=failed_reader), \
                redirect_stdout(io.StringIO()), self.assertRaises(RuntimeError):
            self.api.prepare(path, row['instance_id'], output, timeout=5, stream_import=True)
        report = json.loads(next(output.glob('image-preparation-*.json')).read_text())
        self.assertEqual(report['status'], 'needs_investigation')
        self.assertFalse(report['stream_completed'])
        self.assertFalse((output / 'images.json').exists())
        self.assertFalse(list(output.glob('*.tar')))
        cached = self.root / '.cache/harness-images/blobs/sha256' / row['image_config']['digest'][7:]
        self.assertEqual(descriptor(cached.read_bytes()), descriptor(
            b'{"architecture":"amd64","os":"linux","rootfs":{"diff_ids":[]}}'))

    def test_prepare_uses_cached_images_without_network_or_build(self):
        path, row = registry_fixture(self.root)
        official = {'Id': row['amd64_manifest']['digest'], 'Architecture': 'amd64', 'Os': 'linux',
                    'Descriptor': {'digest': row['amd64_manifest']['digest']}, 'RootFS': {'Layers': []}}
        recipe = self.api.agent_recipe(row, None, self.api.Budget(5), proxy_url='http://127.0.0.1:7890')
        agent_id = 'sha256:' + 'e' * 64
        agent = dict(official, Id=agent_id, Config={'Env': ['SAFE=1'], 'Labels': {
            self.api.RECIPE_LABEL: recipe['sha256'], self.api.MIRROR_LABEL: ''}})
        with patch.object(self.api, 'inspect_image', side_effect=[official, agent]), \
                patch.object(self.api, 'run_command', side_effect=AssertionError('不得构建或下载')), \
                redirect_stdout(io.StringIO()):
            result = self.api.prepare(path, row['instance_id'], self.root / 'case', timeout=5)
        self.assertEqual(result['status'], 'ready')
        saved = json.loads((self.root / 'case/images.json').read_text())
        self.assertEqual(saved['agent']['Id'], agent_id)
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
                self.api.prepare(path, row['instance_id'], self.root / 'case', timeout=5, stream_import=True)
        report = json.loads(next((self.root / 'case').glob('image-preparation-*.json')).read_text())
        self.assertEqual(report['status'], 'needs_investigation')
        self.assertEqual(report['stage'], 'import_archive')
        self.assertIn('守护进程', report['note'])
        self.assertEqual(archive.read_bytes(), b'prior')

    def test_build_timeout_keeps_prior_cache_inventory_for_investigation(self):
        path, row = registry_fixture(self.root)
        official = {'Id': row['amd64_manifest']['digest'], 'Architecture': 'amd64', 'Os': 'linux',
                    'Descriptor': {'digest': row['amd64_manifest']['digest']}, 'RootFS': {'Layers': []}}
        self.build_inputs()
        def command(args, *unused, **kwargs):
            if args[1:3] == ['buildx', 'du']:
                return subprocess.CompletedProcess(args, 0, '{"ID":"preexisting","Reclaimable":true}\n', '')
            raise subprocess.TimeoutExpired('docker build', .1)
        with patch.object(self.api, 'ROOT', self.root), \
                patch.object(self.api, 'inspect_image', side_effect=[official, None]), \
                patch.object(self.api, 'run_command', side_effect=command), \
                patch.object(self.api, 'run_build', side_effect=subprocess.TimeoutExpired('docker build', .1)), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.api.prepare(path, row['instance_id'], self.root / 'case', timeout=5)
        report = json.loads(next((self.root / 'case').glob('image-preparation-*.json')).read_text())
        self.assertEqual(report['build_cache_before_ids'], ['preexisting'])
        self.assertEqual(report['created_cache_ids'], [])

    def test_recipe_requires_matching_dockerfile_and_explicit_mirror_labels(self):
        path, row = registry_fixture(self.root)
        recipe = self.api.agent_recipe(row, None, self.api.Budget(5))
        mirror_recipe = self.api.agent_recipe(row, self.api.APT_MIRROR, self.api.Budget(5))
        ustc_recipe = self.api.agent_recipe(row, 'https://mirrors.ustc.edu.cn/ubuntu/', self.api.Budget(5))
        self.assertNotEqual(recipe['sha256'], mirror_recipe['sha256'])
        self.assertNotEqual(mirror_recipe['sha256'], ustc_recipe['sha256'])
        self.assertEqual(ustc_recipe['apt_mirror'], 'https://mirrors.ustc.edu.cn/ubuntu/')
        labels = {self.api.RECIPE_LABEL: recipe['sha256'], self.api.MIRROR_LABEL: ''}
        self.assertTrue(self.api.recipe_matches({'Config': {'Labels': labels}}, recipe))
        self.assertFalse(self.api.recipe_matches({'Config': {'Labels': labels}}, mirror_recipe))
        self.assertFalse(self.api.recipe_matches({'Config': {}}, recipe))
        with self.assertRaises(ValueError):
            self.api.agent_recipe(row, 'http://unapproved.example/ubuntu', self.api.Budget(5))

    def test_cli_accepts_approved_mirrors_and_rejects_unknown_mirrors(self):
        for mirror, expected_exit in [('https://mirrors.aliyun.com/ubuntu/', 1),
                                      ('https://mirrors.ustc.edu.cn/ubuntu/', 1),
                                      ('https://unapproved.example/ubuntu/', 2)]:
            with self.subTest(mirror=mirror):
                result = subprocess.run(
                    [sys.executable, '-m', 'harness.runtime.prepare_images',
                     '--registry', str(self.root / 'missing-registry.json'),
                     '--instance-id', 'sympy__sympy-19007', '--output', str(self.root / 'case'),
                     '--apt-mirror', mirror],
                    cwd=self.api.ROOT, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, expected_exit, result.stderr)
                if expected_exit == 1:
                    self.assertEqual(json.loads(result.stdout)['error_type'], 'FileNotFoundError')
                else:
                    self.assertIn('invalid choice', result.stderr)
                self.assertFalse((self.root / 'case').exists())

    def test_apt_network_detector_requires_real_fetch_error_context(self):
        self.assertIsNotNone(getattr(self.api, 'AptFailureDetector', None))
        detector = self.api.AptFailureDetector()
        ordinary = ['#6 0.1 RUN echo "502 Bad Gateway"', '#6 0.2 documentation: DNS TLS 503',
                    '#6 0.3 echo "Err:1 https://example.invalid jammy InRelease"', '#6 0.4 502 Bad Gateway']
        for line in ordinary:
            self.assertIsNone(detector.feed(line))
        cases = [('502 Bad Gateway [IP: 1.2.3.4 7890]', 'http_502'),
                 ('503 Service Unavailable', 'http_503'),
                 ("Temporary failure resolving 'archive.ubuntu.com'", 'dns'),
                 ('Certificate verification failed: The certificate is NOT trusted.', 'tls')]
        for detail, wanted in cases:
            detector = self.api.AptFailureDetector()
            self.assertIsNone(detector.feed('#6 0.1 Err:1 https://archive.ubuntu.com/ubuntu jammy InRelease'))
            self.assertEqual(detector.feed('#6 0.2   ' + detail), wanted)
        detector = self.api.AptFailureDetector()
        self.assertEqual(detector.feed('#8 1.2 W: Failed to fetch https://archive.ubuntu.com/ubuntu/dists/jammy/InRelease  Could not handshake: TLS connection terminated'), 'tls')

    def test_apt_error_cancels_only_owned_build_process_group_promptly(self):
        self.assertIsNotNone(getattr(self.api, 'run_build', None))
        log = self.root / 'build.log'
        child_pid_file = self.root / 'child.pid'
        program = ('import subprocess,sys,time,pathlib; '
                   'child=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"]); '
                   f'pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid)); '
                   'print("#6 0.1 Err:1 https://archive.ubuntu.com/ubuntu jammy InRelease",flush=True); '
                   'print("#6 0.2   502 Bad Gateway [IP: 1.2.3.4 7890]",flush=True); time.sleep(30)')
        start = time.monotonic()
        with self.assertRaises(self.api.AptFetchError):
            self.api.run_build([sys.executable, '-c', program], self.api.Budget(10), log)
        self.assertLess(time.monotonic() - start, 3)
        group = json.loads(log.read_text().splitlines()[0])['process_group']
        # 取消父进程后，所拥有的孙进程不能继续运行。
        for _ in range(20):
            try:
                os.killpg(group, 0)
            except ProcessLookupError:
                break
            time.sleep(.05)
        else:
            self.fail('APT 失败后所拥有的进程组仍然存在')
        self.assertTrue(child_pid_file.exists())

    def test_build_budget_timeout_cancels_owned_process_group(self):
        self.assertIsNotNone(getattr(self.api, 'run_build', None))
        log = self.root / 'timeout-build.log'
        with self.assertRaises(TimeoutError):
            self.api.run_build([sys.executable, '-c', 'import time; time.sleep(30)'], self.api.Budget(.15), log)
        group = json.loads(log.read_text().splitlines()[0])['process_group']
        with self.assertRaises(ProcessLookupError):
            os.killpg(group, 0)

    def test_build_keyboard_interrupt_also_cancels_owned_group(self):
        self.assertIsNotNone(getattr(self.api, 'run_build', None))
        log = self.root / 'interrupted-build.log'
        class InterruptedBudget(self.api.Budget):
            calls = 0
            def remaining(self):
                self.calls += 1
                if self.calls >= 2:
                    raise KeyboardInterrupt()
                return super().remaining()
        with self.assertRaises(KeyboardInterrupt):
            self.api.run_build([sys.executable, '-c', 'import time; time.sleep(30)'], InterruptedBudget(10), log)
        group = json.loads(log.read_text().splitlines()[0])['process_group']
        with self.assertRaises(ProcessLookupError):
            os.killpg(group, 0)

    def test_build_alarm_cancels_group_before_propagating_timeout(self):
        log = self.root / 'alarm-build.log'
        budget = self.api.Budget(.15)
        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter('always', ResourceWarning)
            with self.assertRaises(TimeoutError), self.api.wall_deadline(budget):
                self.api.run_build([sys.executable, '-c', 'import time; time.sleep(30)'], budget, log)
        self.assertFalse([warning for warning in emitted if warning.category is ResourceWarning])
        group = json.loads(log.read_text().splitlines()[0])['process_group']
        with self.assertRaises(ProcessLookupError):
            os.killpg(group, 0)

    def build_inputs(self):
        binary = self.root / '.cache/agent-binary-context/usr/local/bin/openhands-agent-server'
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b'fixture binary')
        binary.chmod(0o755)
        (self.root / 'config').mkdir()
        (self.root / 'config/swebench-agent-binary.json').write_text(json.dumps({
            'binary_sha256': hashlib.sha256(binary.read_bytes()).hexdigest()}))
        dockerfile = self.root / 'docker/swebench-agent/Dockerfile'
        dockerfile.parent.mkdir(parents=True)
        dockerfile.write_text('# current build recipe\n')
        return dockerfile

    def test_recipe_identity_changes_with_base_platform_mirror_proxy_and_context(self):
        _, row = registry_fixture(self.root)
        dockerfile = self.build_inputs()
        budget = self.api.Budget(5)
        with patch.object(self.api, 'ROOT', self.root):
            recipe = self.api.agent_recipe(row, None, budget)
            variants = [
                self.api.agent_recipe(dict(row, pinned_ref='example@sha256:' + 'a' * 64), None, budget),
                self.api.agent_recipe(row, None, budget, platform='linux/arm64'),
                self.api.agent_recipe(row, self.api.APT_MIRROR, budget),
                self.api.agent_recipe(row, None, budget, proxy_url='http://127.0.0.1:7999'),
            ]
            (dockerfile.parent / 'dependency.txt').write_text('new primary context input')
            variants.append(self.api.agent_recipe(row, None, budget))
            dockerfile.write_text('# changed Dockerfile\n')
            variants.append(self.api.agent_recipe(row, None, budget))
            provenance = self.root / 'config/swebench-agent-binary.json'
            provenance.write_text(json.dumps({'binary_sha256': 'b' * 64}))
            variants.append(self.api.agent_recipe(row, None, budget))
        recipes = [recipe, *variants]
        self.assertEqual(len({r['sha256'] for r in recipes}), len(recipes))
        self.assertEqual(len({self.api.agent_image_tag(row, r) for r in recipes}), len(recipes))

    def test_mismatched_task_config_is_rejected_before_docker(self):
        from harness.batch_run import task_config
        path, row = registry_fixture(self.root)
        config = self.root / 'task-config.json'
        config.write_text(json.dumps(task_config(row)))
        with patch.object(self.api, 'inspect_image') as inspect, redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, '配方'):
                self.api.prepare(path, row['instance_id'], self.root / 'case', timeout=5,
                                 apt_mirror=self.api.APT_MIRROR, task_config_path=config)
        inspect.assert_not_called()

    def test_changed_recipe_builds_under_a_new_tag_and_preserves_existing_image(self):
        path, row = registry_fixture(self.root)
        dockerfile = self.build_inputs()
        original_recipe_source = dockerfile.read_bytes()
        official = {'Id': row['amd64_manifest']['digest'], 'Architecture': 'amd64', 'Os': 'linux',
                    'Descriptor': {'digest': row['amd64_manifest']['digest']}, 'RootFS': {'Layers': []}}
        images, commands = {row['pinned_ref']: official}, []

        def build(args, *unused):
            self.assertEqual(args[:2], ['docker', 'build'])
            tag = args[args.index('-t') + 1]
            self.assertNotIn(tag, images, 'An immutable tag must never be overwritten')
            commands.append(args)
            args_values = dict(arg.split('=', 1) for arg in args if '=' in arg)
            images[tag] = dict(official, Id='sha256:' + str(len(commands)) * 64, Config={'Labels': {
                self.api.RECIPE_LABEL: args_values['HARNESS_RECIPE_SHA256'],
                self.api.MIRROR_LABEL: args_values['APT_MIRROR']}})
            return subprocess.CompletedProcess(args, 0)

        def read_only_command(args, *unused, **kwargs):
            self.assertEqual(args[:3], ['docker', 'buildx', 'du'])
            return subprocess.CompletedProcess(args, 0, '', '')

        with patch.object(self.api, 'ROOT', self.root), \
                patch.object(self.api, 'inspect_image', side_effect=lambda ref, _: images.get(ref)), \
                patch.object(self.api, 'run_command', side_effect=read_only_command), \
                patch.object(self.api, 'run_build', side_effect=build), redirect_stdout(io.StringIO()):
            first = self.api.prepare(path, row['instance_id'], self.root / 'first', timeout=5)
            reused = self.api.prepare(path, row['instance_id'], self.root / 'second', timeout=5)
            self.assertEqual(reused['agent_image_id'], first['agent_image_id'])
            dockerfile.write_text('# new build recipe\n')
            changed = self.api.prepare(path, row['instance_id'], self.root / 'third', timeout=5,
                                       apt_mirror=self.api.APT_MIRROR)
            dockerfile.write_bytes(original_recipe_source)
            reverted = self.api.prepare(path, row['instance_id'], self.root / 'fourth', timeout=5)
        self.assertEqual(len(commands), 2)
        self.assertEqual(reverted['agent_image_id'], first['agent_image_id'])
        self.assertIn('APT_MIRROR=' + self.api.APT_MIRROR, commands[1])
        self.assertIn('--progress=plain', commands[1])
        self.assertNotEqual(changed['agent_image_id'], first['agent_image_id'])
        self.assertEqual(len(images), 3)
        saved = json.loads((self.root / 'first/images.json').read_text())
        self.assertEqual(images[saved['agent_image_tag']]['Id'], first['agent_image_id'])

    def test_overlapping_different_recipes_cannot_publish_to_the_same_output(self):
        from harness import batch_run
        path, row = registry_fixture(self.root)
        official = {'Id': row['amd64_manifest']['digest'], 'Architecture': 'amd64', 'Os': 'linux',
                    'Descriptor': {'digest': row['amd64_manifest']['digest']}, 'RootFS': {'Layers': []}}
        owner_recipe = self.api.agent_recipe(row, None, self.api.Budget(5), proxy_url=self.api.DEFAULT_IMAGE_PROXY)
        other_recipe = self.api.agent_recipe(row, self.api.APT_MIRROR, self.api.Budget(5),
                                             proxy_url=self.api.DEFAULT_IMAGE_PROXY)
        legacy = batch_run.task_config(row)
        owner_id = 'sha256:' + 'a' * 64
        images = {row['pinned_ref']: official}
        for recipe, image_id in ((owner_recipe, owner_id), (other_recipe, 'sha256:' + 'b' * 64),
                                 (legacy['agent_build_recipe'], 'sha256:' + 'c' * 64)):
            images[self.api.agent_image_tag(row, recipe)] = dict(official, Id=image_id, Config={'Labels': {
                self.api.RECIPE_LABEL: recipe['sha256'], self.api.MIRROR_LABEL: recipe['apt_mirror']}})

        for mode in ('bounded', 'legacy'):
            with self.subTest(mode=mode):
                output = self.root / mode
                self.assertFalse(output.exists())
                overlaps = []

                def inspect(ref, *unused):
                    if ref == row['pinned_ref'] and not overlaps:
                        overlaps.append(ref)
                        images_path = output / 'images.json'
                        self.assertFalse(images_path.exists())
                        audit_path = output / 'image-preparation-001.json'
                        first_audit = audit_path.read_bytes()
                        # 在第一个准备进程占用此空输出目录时，进入第二次准备。
                        with self.assertRaisesRegex(RuntimeError, '占用此输出目录'):
                            if mode == 'bounded':
                                self.api.prepare(path, row['instance_id'], output, timeout=5,
                                                 apt_mirror=self.api.APT_MIRROR)
                            else:
                                batch_run.prepare_image(row, legacy, output)
                        self.assertFalse(images_path.exists())
                        self.assertEqual(audit_path.read_bytes(), first_audit)
                    return images[ref]

                with patch.object(self.api, 'wall_deadline', side_effect=lambda _: nullcontext()), \
                        patch.object(self.api, 'inspect_image', side_effect=inspect), \
                        patch.object(batch_run, 'inspect_image', side_effect=inspect), redirect_stdout(io.StringIO()):
                    result = self.api.prepare(path, row['instance_id'], output, timeout=5)
                self.assertEqual(overlaps, [row['pinned_ref']])
                self.assertEqual(result['agent_image_id'], owner_id)
                self.assertEqual(len(list(output.glob('image-preparation-*.json'))), 1)
                audit = json.loads((output / 'image-preparation-001.json').read_text())
                self.assertEqual(audit['agent_image_id'], owner_id)
                saved = json.loads((output / 'images.json').read_text())
                self.assertEqual(saved['agent']['Id'], owner_id)

    def test_existing_preparation_record_cannot_be_replaced_by_a_different_recipe(self):
        path, row = registry_fixture(self.root)
        recipe = self.api.agent_recipe(row, None, self.api.Budget(5), proxy_url='http://127.0.0.1:7890')
        case = self.root / 'case'
        case.mkdir()
        images = case / 'images.json'
        images.write_text(json.dumps({
            'pinned_ref': row['pinned_ref'], 'agent_image_tag': self.api.agent_image_tag(row, recipe),
            'build_recipe': recipe, 'agent': {'Id': 'sha256:' + 'b' * 64},
        }))
        recorded = images.read_bytes()
        with patch.object(self.api, 'inspect_image', side_effect=AssertionError('must not inspect')) as inspect, \
                redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, '准备记录'):
                self.api.prepare(path, row['instance_id'], case, timeout=5, apt_mirror=self.api.APT_MIRROR)
        inspect.assert_not_called()
        self.assertEqual(images.read_bytes(), recorded)

    def test_wrong_recipe_at_immutable_tag_fails_without_building_over_it(self):
        path, row = registry_fixture(self.root)
        official = {'Id': row['amd64_manifest']['digest'], 'Architecture': 'amd64', 'Os': 'linux',
                    'Descriptor': {'digest': row['amd64_manifest']['digest']}, 'RootFS': {'Layers': []}}
        agent = dict(official, Id='sha256:' + 'b' * 64, Config={'Labels': {self.api.RECIPE_LABEL: 'wrong'}})
        with patch.object(self.api, 'inspect_image', side_effect=[official, agent]), \
                patch.object(self.api, 'run_build') as build, redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, '配方'):
                self.api.prepare(path, row['instance_id'], self.root / 'case', timeout=5)
        build.assert_not_called()

    def test_sigterm_to_helper_cancels_its_separate_build_group(self):
        log = self.root / 'sigterm-build.log'
        code = ('import sys; from pathlib import Path; '
                'from harness.runtime.prepare_images import Budget,wall_deadline,run_build\n'
                'budget=Budget(20)\n'
                'with wall_deadline(budget):\n'
                f' run_build([sys.executable,"-c","import time; time.sleep(30)"],budget,Path({str(log)!r}))\n')
        helper = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, start_new_session=True)
        group = None
        try:
            until = time.monotonic() + 3
            while time.monotonic() < until:
                if log.exists() and log.stat().st_size:
                    group = json.loads(log.read_text().splitlines()[0])['process_group']
                    break
                time.sleep(.02)
            self.assertIsNotNone(group, '辅助进程未启动构建子进程')
            os.killpg(helper.pid, signal.SIGTERM)
            helper.communicate(timeout=3)
            self.assertNotEqual(helper.returncode, 0)
            with self.assertRaises(ProcessLookupError):
                os.killpg(group, 0)
        finally:
            for owned_group in (group, helper.pid):
                if owned_group is not None:
                    try:
                        os.killpg(owned_group, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            helper.communicate(timeout=2)

    def test_cleanup_defers_second_signal_with_a_live_heartbeat_thread(self):
        for second_signal in (signal.SIGALRM, signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=second_signal):
                log = self.root / f'second-{second_signal}.log'
                marker = self.root / f'second-{second_signal}.terminating'
                report = self.root / f'second-{second_signal}.json'
                child = ('import signal,time,pathlib\n'
                         f'signal.signal(signal.SIGTERM,lambda *unused:pathlib.Path({str(marker)!r}).touch())\n'
                         'print("Err:1 https://archive.ubuntu.com/ubuntu jammy InRelease",flush=True)\n'
                         'print("  502 Bad Gateway",flush=True)\n'
                         'time.sleep(30)\n')
                code = ('import sys,json,threading; from pathlib import Path\n'
                        'from harness.runtime.prepare_images import Budget,wall_deadline,run_build\n'
                        'stop=threading.Event()\n'
                        'threading.Thread(target=lambda:stop.wait(10),daemon=True).start()\n'
                        'budget=Budget(10)\n'
                        'try:\n'
                        ' with wall_deadline(budget):\n'
                        f'  run_build([sys.executable,"-c",{child!r}],budget,Path({str(log)!r}))\n'
                        'except BaseException as error:\n'
                        f' Path({str(report)!r}).write_text(json.dumps({{"error":type(error).__name__,"cleanup":getattr(error,"owned_process_cleanup",None)}}))\n'
                        'finally:\n'
                        ' stop.set()\n')
                helper = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, start_new_session=True)
                group = None
                try:
                    until = time.monotonic() + 3
                    while time.monotonic() < until and not marker.exists():
                        time.sleep(.01)
                    self.assertTrue(marker.exists(), '构建子进程未进入取消流程')
                    group = json.loads(log.read_text().splitlines()[0])['process_group']
                    os.kill(helper.pid, second_signal)
                    helper.communicate(timeout=3)
                    value = json.loads(report.read_text())
                    self.assertEqual(value['error'], 'AptFetchError')
                    self.assertTrue(value['cleanup']['group_absent'])
                    with self.assertRaises(ProcessLookupError):
                        os.killpg(group, 0)
                finally:
                    for owned_group in (group, helper.pid):
                        if owned_group is not None:
                            try:
                                os.killpg(owned_group, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                    helper.communicate(timeout=2)


if __name__ == '__main__':
    unittest.main()
