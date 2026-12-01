"""Failure diagnostics are bounded, read-only, and never become predictions."""
import base64
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


class FailureEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.runtime.failure_evidence'))
        self.api = importlib.import_module('harness.runtime.failure_evidence')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.container = 'a' * 64
        self.base = 'b' * 40

    def payload(self):
        return {'diff': {'data': base64.b64encode(b'change API_SECRET\n').decode(), 'exit_code': 0, 'truncated': False},
                'status': {'data': base64.b64encode(b' M tracked.py\n').decode(), 'exit_code': 0, 'truncated': False},
                'untracked': [{'path': 'new.py', 'data': base64.b64encode(b'token=SESSION_SECRET\n').decode()}],
                'omissions': []}

    def test_unknown_stop_only_records_metadata_without_container_access(self):
        with patch.object(self.api, '_collect', side_effect=AssertionError('must not call Docker')):
            result = self.api.capture_failure(self.container, self.base, self.root, [], verified_stopped=False)
        self.assertEqual(result['status'], 'skipped')
        self.assertFalse(result['resume_supported'])
        self.assertEqual(result['files'], [])
        self.assertFalse((self.root / 'predictions.jsonl').exists())

    def test_invalid_id_or_commit_is_rejected_before_access(self):
        for container, base in [('name', self.base), (self.container, 'HEAD'), ('a' * 63, self.base)]:
            with self.subTest(container=container, base=base), patch.object(self.api, '_collect') as call:
                with self.assertRaises(ValueError):
                    self.api.capture_failure(container, base, self.root, [], verified_stopped=True)
                call.assert_not_called()

    def test_persisted_diagnostics_redact_secrets_and_include_hashes(self):
        with patch.object(self.api, '_collect', return_value=self.payload()):
            result = self.api.capture_failure(self.container, self.base, self.root,
                                              ['API_SECRET', 'SESSION_SECRET'], verified_stopped=True)
        self.assertEqual(result['status'], 'captured')
        self.assertTrue(result['diagnostic_only'])
        for item in result['files']:
            content = (self.root / item['path']).read_bytes()
            self.assertEqual(hashlib.sha256(content).hexdigest(), item['sha256'])
        for path in self.root.rglob('*'):
            if path.is_file():
                self.assertNotIn(b'API_SECRET', path.read_bytes())
                self.assertNotIn(b'SESSION_SECRET', path.read_bytes())
        self.assertFalse((self.root / 'patch.diff').exists())
        self.assertFalse((self.root / 'predictions.jsonl').exists())

    def test_timeout_keeps_sanitized_failure_metadata(self):
        with patch.object(self.api, '_collect', side_effect=TimeoutError('API_SECRET')):
            result = self.api.capture_failure(self.container, self.base, self.root, ['API_SECRET'], verified_stopped=True)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error_type'], 'TimeoutError')
        self.assertNotIn('API_SECRET', json.dumps(result))

    def test_untrusted_payload_paths_and_sizes_do_not_escape_output(self):
        for name, content in [('../escaped', b'bad'), ('/absolute', b'bad'), ('.secrets/key', b'bad'),
                              ('.ssh/id_rsa', b'bad'), ('.netrc', b'bad'),
                              ('binary', b'\xff'), ('huge', b'x' * (1024 * 1024 + 1))]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                payload = self.payload()
                payload['untracked'] = [{'path': name, 'data': base64.b64encode(content).decode()}]
                with patch.object(self.api, '_collect', return_value=payload):
                    result = self.api.capture_failure(self.container, self.base, Path(td), [], verified_stopped=True)
                self.assertFalse(any(x.get('source_path') == name for x in result['files']))
                self.assertTrue(result['omissions'])

    def test_total_diagnostic_content_is_bounded(self):
        payload = self.payload()
        payload['diff']['data'] = base64.b64encode(b'x' * (10 * 1024 * 1024)).decode()
        with patch.object(self.api, '_collect', return_value=payload):
            result = self.api.capture_failure(self.container, self.base, self.root, [], verified_stopped=True)
        self.assertEqual(result['captured_bytes'], 10 * 1024 * 1024)
        self.assertFalse(any('/untracked/' in x['path'] for x in result['files']))
        self.assertTrue(result['omissions'])

    def test_existing_snapshot_is_not_overwritten(self):
        with patch.object(self.api, '_collect', return_value=self.payload()):
            self.api.capture_failure(self.container, self.base, self.root, [], verified_stopped=True)
            with self.assertRaises(FileExistsError):
                self.api.capture_failure(self.container, self.base, self.root, [], verified_stopped=True)

    def test_collector_kills_a_stalled_process_within_deadline(self):
        real_popen = subprocess.Popen
        def sleeping_process(args, **kwargs):
            return real_popen([sys.executable, '-c', 'import time; time.sleep(10)'], **kwargs)
        started = time.monotonic()
        with patch.object(self.api.subprocess, 'Popen', side_effect=sleeping_process):
            with self.assertRaises(TimeoutError):
                self.api._collect(self.container, self.base, .1)
        self.assertLess(time.monotonic() - started, 2)

    def test_collector_rejects_excessive_stdout_without_unbounded_read(self):
        real_popen = subprocess.Popen
        def oversized_process(args, **kwargs):
            script = 'import sys; sys.stdout.buffer.write(b"x" * (21 * 1024 * 1024))'
            return real_popen([sys.executable, '-c', script], **kwargs)
        with patch.object(self.api.subprocess, 'Popen', side_effect=oversized_process):
            with self.assertRaisesRegex(ValueError, 'response limit'):
                self.api._collect(self.container, self.base, 3)

    def test_local_collection_script_preserves_git_and_ignores_symlinks(self):
        repo = self.root / 'repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        (repo / 'tracked.py').write_text('before\n')
        subprocess.run(['git', '-C', str(repo), 'add', 'tracked.py'], check=True)
        subprocess.run(['git', '-C', str(repo), '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
                        'commit', '-qm', 'fixture'], check=True)
        commit = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
        (repo / 'tracked.py').write_text('after\n')
        (repo / 'new.py').write_text('new\n')
        (repo / '.env').write_text('secret value\n')
        (repo / 'key.pem').write_text('private key\n')
        (repo / 'binary').write_bytes(b'\xff')
        (repo / 'large').write_bytes(b'x' * (1024 * 1024 + 1))
        (repo / 'link').symlink_to(repo / '.env')
        before = subprocess.check_output(['git', '-C', str(repo), 'diff', '--cached', '--binary'])
        index_before = (repo / '.git/index').read_bytes()
        result = subprocess.run([sys.executable, '-c', self.api.COLLECT_SCRIPT, commit, '10'],
                                cwd=repo, capture_output=True, timeout=12, check=True)
        payload = json.loads(result.stdout)
        self.assertIn('+after', base64.b64decode(payload['diff']['data']).decode())
        self.assertEqual([x['path'] for x in payload['untracked']], ['new.py'])
        self.assertEqual(before, subprocess.check_output(['git', '-C', str(repo), 'diff', '--cached', '--binary']))
        self.assertEqual(index_before, (repo / '.git/index').read_bytes())
        self.assertEqual((repo / 'tracked.py').read_text(), 'after\n')
        self.assertNotIn(b'secret value', result.stdout)


if __name__ == '__main__':
    unittest.main()
