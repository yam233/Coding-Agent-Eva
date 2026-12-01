"""HTTP boundary tests use synthetic responses and never contact a provider."""

import importlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError


class FakeResponse(io.BytesIO):
    status = 200


def response(**changes):
    body = {'model': 'provider-actual-model',
            'choices': [{'finish_reason': 'stop', 'message': {'content': '{"ok": true}'}}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120}}
    body.update(changes)
    return FakeResponse(json.dumps(body).encode())


class JudgeClientTests(unittest.TestCase):
    def setUp(self):
        self.api = importlib.import_module('harness.grading.judge.judge_client')
        self.config = self.api.load_config()
        self.messages = [{'role': 'system', 'content': 'Return a JSON object.'},
                         {'role': 'user', 'content': 'Synthetic unit test.'}]

    def call(self, result=None, *, config=None):
        captured = {}

        class Opener:
            def open(inner, request, timeout):
                captured.update(request=request, timeout=timeout)
                if isinstance(result, Exception):
                    raise result
                return result if result is not None else response()

        with patch.dict('os.environ', {'OPENCODE_API_KEY': 'test-secret-not-real'}), \
                patch.object(self.api, 'build_opener', return_value=Opener()):
            value = self.api.request_completion(self.messages, config or self.config)
        return value, captured

    def test_pinned_config_and_minimal_chat_request(self):
        self.assertEqual(self.config['model_id'], 'deepseek-v4-pro')
        self.assertEqual(self.config['temperature'], 0)
        self.assertEqual(self.config['max_output_tokens'], 8192)
        self.assertNotIn('api_key', self.config)
        result, sent = self.call()
        request = sent['request']
        self.assertEqual(request.full_url, self.config['base_url'] + '/chat/completions')
        body = json.loads(request.data)
        self.assertEqual(body, {'model': 'deepseek-v4-pro', 'temperature': 0,
                               'max_tokens': 8192, 'stream': False, 'messages': self.messages})
        self.assertEqual(request.get_header('Authorization'), 'Bearer test-secret-not-real')
        self.assertEqual(request.get_header('User-agent'), 'coding-agent-eval-harness/0.1 Judge/1')
        self.assertRegex(request.get_header('X-opencode-session') or '', r'^judge-[0-9a-f]{64}$')
        self.assertEqual(sent['timeout'], 120)
        self.assertEqual(result.pop('usage_normalized')['total_tokens'], 120)
        self.assertEqual(result, {'finish_reason': 'stop', 'content': '{"ok": true}', 'model': 'provider-actual-model',
                                  'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120}})
        self.assertNotIn('test-secret-not-real', json.dumps(result))

    def test_rejects_unsafe_or_invalid_configuration_before_network(self):
        cases = [('base_url', 'http://example.test/v1'),
                 ('base_url', 'https://user:password@example.test/v1'),
                 ('base_url', 'https://example.test/v1?api_key=secret'),
                 ('base_url', 'https://example.test/v1#fragment'),
                 ('temperature', 1), ('temperature', False),
                 ('max_output_tokens', 0), ('timeout_seconds', True),
                 ('model_id', ''), ('key_env', 'bad=env'), ('num_retries', 1)]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                config = dict(self.config, **{key: value})
                with self.assertRaises(ValueError):
                    self.call(config=config)

    def test_load_config_refuses_secret_fields_and_normalizes_model_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'judge.json'
            config = dict(self.config, model_id='openai/custom-judge')
            path.write_text(json.dumps(config))
            self.assertEqual(self.api.load_config(path)['model_id'], 'custom-judge')
            path.write_text(json.dumps(dict(config, api_key='never-load-this')))
            with self.assertRaises(ValueError):
                self.api.load_config(path)

    def test_errors_do_not_echo_provider_or_credentials_and_do_not_retry(self):
        errors = [HTTPError('https://provider.test', 429, 'test-secret-not-real', {},
                            io.BytesIO(b'private-provider-details')),
                  URLError('test-secret-not-real'), TimeoutError('test-secret-not-real')]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(RuntimeError) as caught:
                    self.call(error)
                self.assertNotIn('test-secret-not-real', str(caught.exception))
                self.assertNotIn('private-provider-details', str(caught.exception))
                self.assertIsNone(caught.exception.__cause__)
                if isinstance(error, HTTPError):
                    self.assertEqual(getattr(caught.exception, 'status_code', None), 429)
                    self.assertEqual(getattr(caught.exception, 'reason', None), 'http_error')

    def test_http_error_keeps_safe_usage_and_duplicate_response_cannot_be_scored(self):
        error = HTTPError('https://provider.test', 429, 'private', {}, io.BytesIO(json.dumps({
            'error': {'message': 'should never be stored'}, 'usage': {'prompt_tokens': 2, 'completion_tokens': 3,
            'opencode': {'allowance': 0.02, 'billing_source': 'go'}, 'reasoning_content': 'private'}}).encode()))
        with self.assertRaises(self.api.JudgeClientError) as caught:
            self.call(error)
        self.assertEqual(caught.exception.receipt['usage_normalized']['allowance_usd'], .02)
        self.assertNotIn('private', json.dumps(caught.exception.receipt))
        raw = response().read().replace(b'"prompt_tokens": 100', b'"prompt_tokens": 1, "prompt_tokens": 100')
        with self.assertRaises(RuntimeError):
            self.call(FakeResponse(raw))

    def test_redirect_handler_refuses_to_forward_authorization(self):
        handler = self.api.NoRedirect()
        with self.assertRaises(HTTPError):
            handler.redirect_request(None, None, 302, 'redirect', {}, 'https://other.test')

    def test_rejects_truncated_multiple_empty_or_tool_responses(self):
        bad_choices = [[], [{'finish_reason': 'length', 'message': {'content': '{}'}}],
                       [{'finish_reason': 'stop', 'message': {'content': ''}}],
                       [{'finish_reason': 'stop', 'message': {'content': None}}],
                       [{'finish_reason': 'stop', 'message': {'content': '{}', 'tool_calls': [{}]}}],
                       [{'finish_reason': 'stop', 'message': {'content': '{}'}}] * 2]
        for choices in bad_choices:
            with self.subTest(choices=choices):
                with self.assertRaises(RuntimeError):
                    self.call(response(choices=choices))
        for payload in (response(model=''), response(usage={'total_tokens': -1}),
                        response(usage={'total_tokens': True}), FakeResponse(b'not-json')):
            with self.assertRaises(RuntimeError):
                self.call(payload)

    def test_input_and_response_caps_fail_without_silent_truncation(self):
        with self.assertRaises(ValueError):
            self.call(config=dict(self.config, max_input_bytes=1))
        with self.assertRaises(RuntimeError):
            self.call(FakeResponse(b'x' * 1025), config=dict(self.config, max_response_bytes=1024))

    def test_missing_usage_is_explicit_and_private_reasoning_is_not_returned(self):
        payload = response(usage=None)
        result, _ = self.call(payload)
        self.assertIsNone(result['usage'])
        payload = response(choices=[{'finish_reason': 'stop', 'message': {
            'content': '{}', 'reasoning_content': 'private reasoning not returned'}}])
        result, _ = self.call(payload)
        self.assertEqual(set(result), {'content', 'model', 'finish_reason', 'usage', 'usage_normalized'})
        self.assertNotIn('private reasoning', json.dumps(result))

    def test_provider_cannot_echo_credential_into_saved_output(self):
        with self.assertRaises(RuntimeError) as caught:
            self.call(response(choices=[{'finish_reason': 'stop', 'message': {
                'content': 'test-secret-not-real'}}]))
        self.assertNotIn('test-secret-not-real', str(caught.exception))

    def test_network_failure_has_exactly_one_attempt(self):
        attempts = []

        class Opener:
            def open(inner, request, timeout):
                attempts.append(request)
                raise URLError('private details')

        with patch.dict('os.environ', {'OPENCODE_API_KEY': 'test-secret-not-real'}), \
                patch.object(self.api, 'build_opener', return_value=Opener()):
            with self.assertRaises(RuntimeError):
                self.api.request_completion(self.messages, self.config)
        self.assertEqual(len(attempts), 1)

    def test_unsupported_message_role_or_nontext_content_is_rejected(self):
        for messages in ([{'role': 'tool', 'content': '{}'}],
                         [{'role': 'user', 'content': [{'type': 'image'}]}], []):
            self.messages = messages
            with self.assertRaises(ValueError):
                self.call()


if __name__ == '__main__':
    unittest.main()
