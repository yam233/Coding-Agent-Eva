import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from harness.runtime.openhands_config import read_api_key, select_model, verify_smoke_result


class OpenHandsConfigTests(unittest.TestCase):
    def test_missing_key_fails_with_actionable_error(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, 'API Key'):
                read_api_key(Path(folder) / 'missing', {})

    def test_blank_key_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'key'
            path.write_text(' \n')
            with self.assertRaises(ValueError):
                read_api_key(path, {})

    def test_env_key_overrides_file_and_trims_whitespace(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'key'
            path.write_text('file-secret\n')
            self.assertEqual(read_api_key(path, {'OPENCODE_API_KEY': ' env-secret\n'}), 'env-secret')
            self.assertEqual(read_api_key(path, {}), 'file-secret')

    def test_invalid_key_error_does_not_echo_secret(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'key'
            path.write_text('sensitive-first-line\nsensitive-second-line')
            with self.assertRaises(ValueError) as caught:
                read_api_key(path, {})
            self.assertNotIn('sensitive', str(caught.exception))

    def test_unknown_model_does_not_fall_back(self):
        config = {'models': {'flash': 'openai/deepseek-v4.1-flash', 'pro': 'openai/deepseek-v4-pro'}}
        self.assertEqual(select_model(config, 'pro'), 'openai/deepseek-v4-pro')
        with self.assertRaises(ValueError):
            select_model(config, 'typo')

    def test_success_requires_finished_agent_and_correct_file(self):
        def state(status):
            return SimpleNamespace(execution_status=SimpleNamespace(value=status))

        self.assertEqual(verify_smoke_result(state('finished'), 0, 'openhands-smoke-ok\n'), 'finished')
        for status, code, content in (
            ('error', 0, 'openhands-smoke-ok\n'),
            ('paused', 0, 'openhands-smoke-ok\n'),
            ('finished', 1, ''),
            ('finished', 0, 'wrong-output'),
        ):
            with self.subTest(status=status, code=code, content=content):
                with self.assertRaises(RuntimeError):
                    verify_smoke_result(state(status), code, content)
