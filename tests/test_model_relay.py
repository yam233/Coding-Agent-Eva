"""Exercise the real local HTTP relay without calling an external model."""

import importlib.util
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from unittest.mock import patch


HTTPX_AVAILABLE = importlib.util.find_spec('httpx') is not None


@unittest.skipUnless(HTTPX_AVAILABLE, 'Run relay transport tests with .venv-openhands Python (httpx lock)')
class ModelRelayTests(unittest.TestCase):
    def setUp(self):
        from harness.runtime.model_relay import ModelRelay
        self.ModelRelay = ModelRelay
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.requests = []
        self.head_requests = []
        self.head_status = 401
        self.head_delay = 0
        self.statuses = [200]
        self.delay = 0
        self.retry_after = None
        self.response = b'{"choices":[{"message":{"content":"ok"}}]}'
        self.truncate_response = False
        owner = self

        class Upstream(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def handle(self):
                try:
                    super().handle()
                except (ConnectionResetError, BrokenPipeError):
                    pass  # Cancellation/size-limit tests deliberately close connections.

            def do_HEAD(self):
                owner.head_requests.append({'path': self.path, 'headers': dict(self.headers),
                                            'client_address': self.client_address})
                time.sleep(owner.head_delay)
                try:
                    self.send_response(owner.head_status)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                owner.requests.append({'path': self.path, 'body': body, 'headers': dict(self.headers),
                                       'client_address': self.client_address})
                time.sleep(owner.delay)
                status = owner.statuses.pop(0) if len(owner.statuses) > 1 else owner.statuses[0]
                response = (owner.response if status == 200
                            else b'{"error":"UPSTREAM_SECRET raw provider response"}')
                try:
                    self.send_response(status)
                    self.send_header('Content-Type', 'application/json')
                    if owner.retry_after is not None:
                        self.send_header('Retry-After', owner.retry_after)
                    self.send_header('Content-Length', str(len(response) + (100 if owner.truncate_response else 0)))
                    self.end_headers()
                    self.wfile.write(response)
                    if owner.truncate_response:
                        self.wfile.flush()
                        self.close_connection = True
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1'
        self.opener = build_opener(ProxyHandler({}))

    def relay(self, **kwargs):
        return self.ModelRelay(self.url, 'UPSTREAM_SECRET', 'openai/deepseek-v4.1-flash',
                               self.root, **kwargs)

    def call(self, relay, payload=None, token=None, path='/chat/completions'):
        body = payload or b'{"model":"deepseek-v4.1-flash","temperature":0,"stream":false,"messages":[{"role":"user","content":"PROMPT_SECRET"}]}'
        request = Request(relay.base_url.replace('host.docker.internal', '127.0.0.1') + path,
                          data=body, headers={'Authorization': 'Bearer ' + (token or relay.token),
                                             'Content-Type': 'application/json',
                                             'x-opencode-session': 'session-test',
                                             'X-Should-Not-Forward': 'private'}, method='POST')
        try:
            response = self.opener.open(request, timeout=4)
        except HTTPError as error:
            response = error
        with response:
            return response.status, response.read(), body

    def test_transient_statuses_retry_exact_body_then_return_one_complete_response(self):
        self.statuses = [503, 503, 200]
        with patch.object(self.ModelRelay, 'BACKOFF_SECONDS', (0.01, 0.01)):
            with self.relay(request_budget_seconds=2) as relay:
                status, response, original = self.call(relay)
                summary = relay.summary()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(response)['choices'][0]['message']['content'], 'ok')
        self.assertEqual(len(self.requests), 3)
        self.assertTrue(all(item['body'] == original for item in self.requests))
        self.assertTrue(all(item['path'] == '/v1/chat/completions' for item in self.requests))
        self.assertTrue(all(item['headers']['Authorization'] == 'Bearer UPSTREAM_SECRET' for item in self.requests))
        self.assertTrue(all('X-Should-Not-Forward' not in item['headers'] for item in self.requests))
        self.assertEqual(summary['attempts'], 3)
        log = (self.root / 'model-requests.jsonl').read_text()
        self.assertNotIn('UPSTREAM_SECRET', log)
        self.assertNotIn('PROMPT_SECRET', log)
        self.assertNotIn(relay.token, log)
        attempts = [json.loads(line) for line in log.splitlines() if json.loads(line)['event'] == 'attempt']
        self.assertEqual([item['upstream_status'] for item in attempts], [503, 503, 200])

    def test_sequential_model_requests_reuse_one_upstream_tcp_connection(self):
        with self.relay(request_budget_seconds=2) as relay:
            self.assertEqual(self.call(relay)[0], 200)
            self.assertEqual(self.call(relay)[0], 200)
            self.assertEqual(relay.summary()['requests'], 2)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0]['client_address'], self.requests[1]['client_address'])

    def test_unauthenticated_probe_reuses_client_without_counting_as_model_call(self):
        with self.relay(request_budget_seconds=2) as relay:
            result = relay.probe_connection(timeout_seconds=1)
            self.assertTrue(result['http_reachable'])
            self.assertEqual(result['upstream_status'], 401)
            self.assertEqual(relay.summary()['requests'], 0)
            self.assertEqual(relay.summary()['attempts'], 0)
            self.assertEqual(self.call(relay)[0], 200)
            self.head_status = 404
            self.assertEqual(relay.probe_connection(timeout_seconds=1)['upstream_status'], 404)
            self.assertEqual(relay.summary()['requests'], 1)
        self.assertEqual(len(self.head_requests), 2)
        self.assertEqual(self.head_requests[0]['path'], '/v1/chat/completions')
        self.assertTrue(all('Authorization' not in item['headers'] for item in self.head_requests))
        self.assertTrue(all(item['client_address'] == self.requests[0]['client_address'] for item in self.head_requests))
        log = (self.root / 'model-requests.jsonl').read_text()
        records = [json.loads(line) for line in log.splitlines()]
        probes = [row for row in records if row['event'] == 'transport_probe']
        self.assertEqual(len(probes), 2)
        self.assertEqual(probes[0]['upstream_status'], 401)
        self.assertEqual(probes[0]['attempts'], 1)
        self.assertFalse(probes[0]['authorization_sent'])
        self.assertNotIn('UPSTREAM_SECRET', log)

    def test_probe_has_one_bounded_attempt_and_never_retries(self):
        self.head_delay = 1
        with self.relay(request_budget_seconds=2) as relay:
            started = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, 'connection probe failed'):
                relay.probe_connection(timeout_seconds=0.15)
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(relay.summary()['requests'], 0)
        self.assertEqual(len(self.head_requests), 1)
        self.assertEqual(self.requests, [])
        records = [json.loads(line) for line in (self.root / 'model-requests.jsonl').read_text().splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['event'], 'transport_probe')
        self.assertEqual(records[0]['attempts'], 1)
        self.assertIsNone(records[0]['upstream_status'])

    def test_stop_processing_cancels_probe_and_rejects_probe_after_stop(self):
        self.head_delay = 1
        with self.relay(request_budget_seconds=2) as relay:
            errors = []
            def probe():
                try:
                    relay.probe_connection(timeout_seconds=2)
                except RuntimeError as error:
                    errors.append(str(error))
            client = threading.Thread(target=probe, daemon=True)
            client.start()
            deadline = time.monotonic() + 1
            while not self.head_requests and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual(len(self.head_requests), 1)
            started = time.monotonic()
            relay.stop_processing()
            client.join(timeout=0.5)
            self.assertFalse(client.is_alive())
            self.assertLess(time.monotonic() - started, 0.8)
            self.assertEqual(errors, ['Model transport connection probe failed; inspect local diagnostics'])
            with self.assertRaisesRegex(RuntimeError, 'not available'):
                relay.probe_connection(timeout_seconds=1)
            self.assertEqual(relay.summary()['requests'], 0)
        self.assertEqual(len(self.head_requests), 1)
        self.assertEqual(self.requests, [])
        records = [json.loads(line) for line in (self.root / 'model-requests.jsonl').read_text().splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['outcome'], 'shutdown')

    def test_probe_rejects_invalid_or_overlong_budget_without_network(self):
        with self.relay(request_budget_seconds=2) as relay:
            for value in (True, 0, -1, 8.01, float('inf'), float('nan')):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    relay.probe_connection(timeout_seconds=value)
        self.assertEqual(self.head_requests, [])

    def test_authentication_error_is_not_retried_or_reflected(self):
        self.statuses = [401]
        with self.relay(request_budget_seconds=2) as relay:
            status, response, _ = self.call(relay)
        self.assertEqual(status, 401)
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn(b'UPSTREAM_SECRET', response)
        self.assertIn('diagnostic_id', json.loads(response)['error'])

    def test_rejects_wrong_token_or_parameters_without_contacting_upstream(self):
        with self.relay(request_budget_seconds=2) as relay:
            self.assertEqual(self.call(relay, token='wrong')[0], 401)
            for payload in (b'{"model":"other","temperature":0}',
                            b'{"model":"deepseek-v4.1-flash","temperature":1}',
                            b'{"model":"deepseek-v4.1-flash","temperature":0,"stream":true}'):
                self.assertEqual(self.call(relay, payload=payload)[0], 400)
            self.assertEqual(self.call(relay, path='/responses')[0], 404)
        self.assertEqual(self.requests, [])

    def test_total_deadline_stops_slow_request_and_shutdown_is_bounded(self):
        self.delay = 1
        started = time.monotonic()
        with self.relay(request_budget_seconds=0.2) as relay:
            status, response, _ = self.call(relay)
        elapsed = time.monotonic() - started
        self.assertEqual(status, 504)
        self.assertLess(elapsed, 0.9)
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn(b'UPSTREAM_SECRET', response)
        records = [json.loads(line) for line in (self.root / 'model-requests.jsonl').read_text().splitlines()]
        self.assertTrue(any(record.get('upstream_status') is None for record in records if record['event'] == 'attempt'))

    def test_total_attempt_limit_stops_repeated_service_error(self):
        self.statuses = [503]
        with patch.object(self.ModelRelay, 'BACKOFF_SECONDS', (0.01, 0.01)):
            with self.relay(request_budget_seconds=2, max_attempts=3) as relay:
                status, _, _ = self.call(relay)
        self.assertEqual(status, 503)
        self.assertEqual(len(self.requests), 3)

    def test_request_size_limit_precedes_upstream_call(self):
        with patch.object(self.ModelRelay, 'MAX_BYTES', 32):
            with self.relay(request_budget_seconds=2) as relay:
                status, _, _ = self.call(relay)
        self.assertEqual(status, 413)
        self.assertEqual(self.requests, [])

    def test_retry_after_beyond_budget_stops_without_early_retry(self):
        self.statuses = [429]
        self.retry_after = '30'
        started = time.monotonic()
        with self.relay(request_budget_seconds=1) as relay:
            status, _, _ = self.call(relay)
        self.assertEqual(status, 429)
        self.assertEqual(len(self.requests), 1)
        self.assertLess(time.monotonic() - started, 0.8)

    def test_connect_failure_logs_no_invented_upstream_status(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            unused_port = listener.getsockname()[1]
        with patch.object(self.ModelRelay, 'BACKOFF_SECONDS', (0.01, 0.01)):
            with self.ModelRelay(f'http://127.0.0.1:{unused_port}/v1', 'UPSTREAM_SECRET',
                                 'openai/deepseek-v4.1-flash', self.root, request_budget_seconds=1) as relay:
                status, response, _ = self.call(relay)
        self.assertEqual(status, 502)
        self.assertNotIn(b'UPSTREAM_SECRET', response)
        events = [json.loads(line) for line in (self.root / 'model-requests.jsonl').read_text().splitlines()]
        attempts = [event for event in events if event['event'] == 'attempt']
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all(item['upstream_status'] is None for item in attempts))
        self.assertTrue(all(item['exception_chain'][0]['type'] == 'httpx.ConnectError' for item in attempts))

    def test_response_size_limit_returns_diagnostic_without_retrying(self):
        self.response = b'{"content":"' + b'x' * 500 + b'"}'
        with patch.object(self.ModelRelay, 'MAX_BYTES', 256):
            with self.relay(request_budget_seconds=1) as relay:
                status, _, _ = self.call(relay)
        self.assertEqual(status, 502)
        self.assertEqual(len(self.requests), 1)

    def test_shutdown_cancels_inflight_transport_and_reports_unavailable(self):
        self.delay = 2
        relay = self.relay(request_budget_seconds=3)
        relay.__enter__()
        outcome = []
        client = threading.Thread(target=lambda: outcome.append(self.call(relay)), daemon=True)
        client.start()
        deadline = time.monotonic() + 1
        while not self.requests and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(self.requests)
        started = time.monotonic()
        relay.__exit__(None, None, None)
        client.join(timeout=0.5)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertFalse(client.is_alive())
        self.assertEqual(outcome[0][0], 503)

    def test_stop_processing_cancels_inflight_and_rejects_new_calls_before_close(self):
        self.delay = 2
        with self.relay(request_budget_seconds=3) as relay:
            outcome = []
            client = threading.Thread(target=lambda: outcome.append(self.call(relay)), daemon=True)
            client.start()
            deadline = time.monotonic() + 1
            while not self.requests and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertTrue(self.requests)
            started = time.monotonic()
            relay.stop_processing()
            client.join(timeout=0.5)
            self.assertLess(time.monotonic() - started, 0.8)
            self.assertFalse(client.is_alive())
            self.assertEqual(outcome[0][0], 503)
            self.assertEqual(self.call(relay)[0], 503)
            self.assertEqual(len(self.requests), 1)
        records = [json.loads(line) for line in (self.root / 'model-requests.jsonl').read_text().splitlines()]
        self.assertTrue(any(row.get('reason') == 'execution_stopped' for row in records))

    def test_non_ascii_token_is_rejected_without_upstream_request(self):
        with self.relay(request_budget_seconds=1) as relay:
            self.assertEqual(self.call(relay, token='wrong-é')[0], 401)
        self.assertEqual(self.requests, [])

    def test_http_200_with_truncated_body_never_counts_as_success_after_exhaustion(self):
        self.truncate_response = True
        with patch.object(self.ModelRelay, 'BACKOFF_SECONDS', (0.01, 0.01)):
            with self.relay(request_budget_seconds=2) as relay:
                status, response, _ = self.call(relay)
                summary = relay.summary()
        self.assertEqual(status, 502)
        self.assertEqual(len(self.requests), 3)
        self.assertIn('diagnostic_id', json.loads(response)['error'])
        self.assertEqual(summary['succeeded'], 0)
        self.assertEqual(summary['failed'], 1)
        events = [json.loads(line) for line in (self.root / 'model-requests.jsonl').read_text().splitlines()]
        attempts = [item for item in events if item['event'] == 'attempt']
        self.assertEqual([item['upstream_status'] for item in attempts], [200, 200, 200])
        self.assertTrue(all(item['exception_chain'][0]['type'] == 'httpx.RemoteProtocolError' for item in attempts))
        self.assertEqual(events[-1]['relay_status'], 502)

    def test_http_200_with_truncated_body_never_becomes_success_when_no_retry_time_remains(self):
        self.truncate_response = True
        with self.relay(request_budget_seconds=0.5) as relay:
            status, _, _ = self.call(relay)
            summary = relay.summary()
        self.assertIn(status, (502, 504))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(summary['succeeded'], 0)
        self.assertEqual(summary['failed'], 1)

    def test_local_rejections_log_only_safe_parameter_booleans_and_fixed_reason(self):
        with self.relay(request_budget_seconds=1) as relay:
            self.assertEqual(self.call(relay, token='AUTH_SECRET')[0], 401)
            payload = b'{"model":"MODEL_SECRET","temperature":1,"messages":["PROMPT_SECRET"]}'
            self.assertEqual(self.call(relay, payload=payload)[0], 400)
            self.assertEqual(self.call(relay, payload=b'INVALID_JSON_SECRET')[0], 400)
            with patch.object(relay, 'MAX_BYTES', 16):
                self.assertEqual(self.call(relay)[0], 413)
        self.assertEqual(self.requests, [])
        log = (self.root / 'model-requests.jsonl').read_text()
        rejected = [json.loads(line) for line in log.splitlines() if json.loads(line)['event'] == 'rejected']
        self.assertEqual([item['reason'] for item in rejected],
                         ['authentication', 'parameter_mismatch', 'invalid_json', 'body_size_limit'])
        parameters = rejected[1]
        self.assertEqual(parameters['parameter_presence'], {'model': True, 'temperature': True, 'stream': False})
        self.assertEqual(parameters['parameter_matches'], {'model': False, 'temperature': False, 'stream': True})
        for secret in ('AUTH_SECRET', 'MODEL_SECRET', 'PROMPT_SECRET', 'INVALID_JSON_SECRET', 'UPSTREAM_SECRET', relay.token):
            self.assertNotIn(secret, log)


if __name__ == '__main__':
    unittest.main()
