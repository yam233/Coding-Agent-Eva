"""Exercise the real local HTTP relay without calling an external model."""

import hashlib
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

    def budget_request(self, relay, size=5, **params):
        return self.call(relay, json.dumps(dict(model='deepseek-v4.1-flash', temperature=0,
            max_tokens=4096, messages=[{'role':'user','content':'x' * size}], **params)).encode())

    def budget_relay(self, cap):
        return self.relay(resource_budget={'version':'agent-budget-v1','estimator':'utf8-framed-v1',
            'max_total_tokens':cap, 'max_output_tokens':4096}, request_budget_seconds=2)

    def test_million_token_admission_denial_precedes_upstream(self):
        with self.budget_relay(1_000_000) as relay:
            status, data, _ = self.budget_request(relay, size=999_990)
            self.assertEqual(status, 403)
            self.assertEqual(json.loads(data)['error']['code'], 'budget_exhausted')
            self.assertEqual(self.requests, [])

    def test_retry_reserves_same_bytes_and_settles_unknown_transport_once(self):
        self.statuses = [503, 200]
        self.response = b'{"usage":{"prompt_tokens":15,"completion_tokens":3,"cost":0.25}}'
        with patch.object(self.ModelRelay, 'BACKOFF_SECONDS', (0.01,0.01)), self.budget_relay(10000) as relay:
            self.assertEqual(self.budget_request(relay)[0], 200)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0]['body'], self.requests[1]['body'])
        summary = json.loads((self.root / 'usage-summary.json').read_text())
        self.assertEqual((summary['attempts'], summary['unknown_usage_attempts']), (2,1))
        self.assertIsNone(summary['totals']['observed_cost_usd'])
        events = [json.loads(x) for x in (self.root / 'usage-attempts.jsonl').read_text().splitlines()]
        self.assertEqual([x['event'] for x in events], ['reserved','settled','reserved','settled'])
        self.assertNotEqual(events[0]['attempt_id'], events[2]['attempt_id'])
        self.assertEqual(events[1]['http_status'], 503)
        self.assertEqual(events[3]['usage']['observed_cost_usd'], 0.25)

    def test_retry_without_enough_remaining_budget_never_reaches_provider(self):
        self.statuses = [503,200]
        with patch.object(self.ModelRelay, 'BACKOFF_SECONDS', (0.01,0.01)), self.budget_relay(7000) as relay:
            self.assertEqual(self.budget_request(relay)[0], 403)
        self.assertEqual(len(self.requests), 1)

    def test_cancelled_and_overrun_responses_stay_accounted(self):
        self.response = b'{"usage":{"prompt_tokens":9999,"completion_tokens":3}}'
        with self.budget_relay(100000) as relay:
            self.assertEqual(self.budget_request(relay)[0], 403)
            self.assertEqual(self.budget_request(relay)[0], 403)
        self.assertEqual(len(self.requests), 1)

    def test_concurrent_and_cancelled_requests_hold_original_reservation(self):
        self.delay = 1.5
        with self.budget_relay(7000) as relay:
            client = threading.Thread(target=lambda:self.budget_request(relay), daemon=True)
            client.start()
            until = time.monotonic()+1
            while not self.requests and time.monotonic() < until:
                time.sleep(0.005)
            self.assertEqual(self.budget_request(relay)[0], 403)
            relay.stop_processing()
            client.join(timeout=1)
        self.assertEqual(len(self.requests), 1)
        summary = json.loads((self.root / 'usage-summary.json').read_text())
        self.assertEqual(summary['unknown_usage_attempts'], 1)
        self.assertGreaterEqual(summary['accounted_tokens'], 4096)

    def test_missing_cap_nontext_and_multiple_completions_fail_closed(self):
        with self.budget_relay(1_000_000) as relay:
            self.assertEqual(self.call(relay)[0],400)
            self.assertEqual(self.budget_request(relay,n=2)[0],400)
            body = json.dumps({'model':'deepseek-v4.1-flash','temperature':0,'max_tokens':4096,
                'messages':[{'role':'user','content':[{'type':'image_url','image_url':{'url':'image'}}]}]}).encode()
            self.assertEqual(self.call(relay,body)[0],400)
        self.assertEqual(self.requests, [])

    def test_ambiguous_receipt_cannot_refund_a_reservation(self):
        self.response = b'{"usage":{"prompt_tokens":300,"prompt_tokens":0,"completion_tokens":0,"cost":0}}'
        with self.budget_relay(7000) as relay:
            self.assertEqual(self.budget_request(relay)[0], 200)
            self.assertEqual(self.budget_request(relay)[0], 403)
        self.assertEqual(len(self.requests), 1)
        summary = json.loads((self.root / 'usage-summary.json').read_text())
        self.assertEqual(summary['unknown_usage_attempts'], 1)
        self.assertGreater(summary['accounted_tokens'], 4096)
        self.assertIsNone(summary['totals']['observed_cost_usd'])

    def test_duplicate_request_keys_and_utf16_not_forwarded_by_bounded_relay(self):
        with self.budget_relay(10000) as relay:
            base = '{"model":"deepseek-v4.1-flash","temperature":0,"messages":[{"role":"user","content":"x"}]'
            for body in ((base + ',"max_tokens":999999,"max_tokens":1}').encode(),
                         (base + ',"max_tokens":10}').encode('utf-16')):
                self.assertEqual(self.call(relay, body)[0], 400)
        self.assertEqual(self.requests, [])

    @unittest.skipUnless(importlib.util.find_spec('openhands'), 'requires the pinned SDK')
    def test_real_sdk_model_request_passes_text_budget_on_loopback(self):
        from openhands.sdk import LLM
        from openhands.sdk.llm.message import Message, TextContent
        self.response = json.dumps({'id':'fixture', 'model':'deepseek-v4.1-flash','object':'chat.completion',
            'choices':[{'index':0, 'finish_reason':'stop','message':{'role':'assistant','content':'ok'}}],
            'usage':{'prompt_tokens':12,'completion_tokens':1,'total_tokens':13}}).encode()
        with self.budget_relay(10000) as relay:
            llm = LLM(model='openai/deepseek-v4.1-flash', api_key=relay.token, temperature=0,
                      base_url=relay.base_url.replace('host.docker.internal','127.0.0.1'), max_output_tokens=4096,
                      timeout=2, num_retries=0)
            llm.completion(messages=[Message(role='user',content=[TextContent(text='hello')])])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(json.loads((self.root/'usage-summary.json').read_text())['accounted_tokens'], 13)

    @unittest.skipUnless(importlib.util.find_spec('openhands'), 'requires the pinned SDK')
    def test_conversation_owned_cache_key_reaches_loopback_provider(self):
        from openhands.sdk import Agent, Conversation, LLM
        from openhands.sdk.workspace import LocalWorkspace
        self.response = json.dumps({'id':'fixture','model':'deepseek-v4.1-flash','object':'chat.completion',
            'choices':[{'index':0,'finish_reason':'stop','message':{'role':'assistant','content':'done'}}],
            'usage':{'prompt_tokens':12,'completion_tokens':1,'total_tokens':13}}).encode()
        with self.budget_relay(100000) as relay:
            llm = LLM(model='openai/deepseek-v4.1-flash', api_key=relay.token, temperature=0,
                base_url=relay.base_url.replace('host.docker.internal','127.0.0.1'),
                max_output_tokens=4096, timeout=2, num_retries=0)
            conversation = Conversation(agent=Agent(llm=llm,tools=[]),
                workspace=LocalWorkspace(working_dir=str(self.root)), persistence_dir=str(self.root/'sdk'),
                visualizer=None,max_iteration_per_run=2)
            try:
                conversation.send_message('Return done.')
                conversation.run()
                self.assertEqual(conversation.state.execution_status.value, 'finished')
                self.assertEqual(json.loads(self.requests[0]['body'])['prompt_cache_key'],str(conversation.id))
            finally:
                conversation.close()

    def test_terminal_wire_limit_precedes_reservation_and_archives_one_redacted_view(self):
        from harness.runtime.terminal_policy import POLICY
        budget = {'version':'agent-budget-v1','estimator':'utf8-framed-v1',
                  'max_total_tokens':100000,'max_output_tokens':4096}
        history = [{'role':'assistant','tool_calls':[{'id':'call-1','function':{'name':'terminal'}}]},
                   {'role':'tool','tool_call_id':'call-1','content':'long'*2048}]
        body = {'model':'deepseek-v4.1-flash','temperature':0,'max_tokens':4096,'messages':history}
        with self.relay(resource_budget=budget, terminal_policy=POLICY) as relay:
            self.assertEqual(self.call(relay,json.dumps(body).encode())[0],400)
            self.assertFalse(self.requests)
            history[-1]['content'] = 'UPSTREAM_SECRET in view'
            for _ in range(2):
                self.assertEqual(self.call(relay,json.dumps(body).encode())[0],200)
        records = [json.loads(row) for row in (self.root/'terminal-views.jsonl').read_text().splitlines()]
        self.assertEqual(len(records),1)
        self.assertEqual(records[0]['content'],'<REDACTED> in view')
        self.assertTrue(records[0]['content_redacted'])
        self.assertEqual(records[0]['tool_call_id'],'call-1')
        self.assertEqual(json.loads(self.requests[0]['body'])['messages'],history)
        self.assertEqual(json.loads((self.root/'usage-summary.json').read_text())['attempts'],2)

    def test_terminal_extra_part_fields_are_rejected_before_budget_evidence_or_upstream(self):
        from harness.runtime.terminal_policy import POLICY

        budget = {'version':'agent-budget-v1','estimator':'utf8-framed-v1',
                  'max_total_tokens':100000,'max_output_tokens':4096}
        with self.relay(resource_budget=budget, terminal_policy=POLICY) as relay:
            for extra in ({'UPSTREAM_SECRET':'small'}, {'unused':'x'*5000}):
                part = {'type':'text','text':'ok', **extra}
                body = {'model':'deepseek-v4.1-flash', 'temperature':0, 'max_tokens':4096,
                        'messages':[{'role':'assistant','tool_calls':[{'id':'c','function':{'name':'terminal'}}]},
                                    {'role':'tool','tool_call_id':'c','content':[part]}]}
                with self.subTest(field=next(iter(extra))):
                    self.assertEqual(self.call(relay,json.dumps(body).encode())[0],400)
        self.assertEqual(self.requests,[])
        self.assertEqual((self.root/'usage-attempts.jsonl').read_bytes(), b'')
        self.assertFalse((self.root/'terminal-views.jsonl').exists())
        self.assertEqual(json.loads((self.root/'usage-summary.json').read_text())['attempts'],0)
        self.assertNotIn('UPSTREAM_SECRET',(self.root/'model-requests.jsonl').read_text())

    def test_multipart_terminal_wire_evidence_matches_each_loopback_request(self):
        from harness.runtime.terminal_policy import POLICY
        forms = [
            [{'type':'text','text':'a'}, {'type':'text','text':'b'}],
            'a\nb',
            [{'type':'text','text':'a\nb'}],
        ]
        budget = {'version':'agent-budget-v1','estimator':'utf8-framed-v1',
                  'max_total_tokens':100000,'max_output_tokens':4096}
        with self.relay(resource_budget=budget,terminal_policy=POLICY) as relay:
            for content in forms + forms[:1]:
                history = [{'role':'assistant','tool_calls':[{'id':'c','function':{'name':'terminal'}}]},
                           {'role':'tool','tool_call_id':'c','content':content}]
                body = json.dumps({'model':'deepseek-v4.1-flash','temperature':0,
                                   'max_tokens':4096,'messages':history}).encode()
                self.assertEqual(self.call(relay,body)[0],200)
                self.assertEqual(self.requests[-1]['body'],body)
        records = [json.loads(line) for line in (self.root/'terminal-views.jsonl').read_text().splitlines()]
        self.assertEqual(len(records),3)
        for record, request in zip(records,self.requests):
            actual = json.loads(request['body'])['messages'][-1]['content']
            self.assertEqual(record['content'], actual)
            canonical = json.dumps(actual,sort_keys=True,separators=(',',':'),ensure_ascii=True)
            self.assertEqual(record['content_sha256_before_redaction'],hashlib.sha256(canonical.encode()).hexdigest())
            self.assertEqual(record['version'],'terminal-wire-content-v1')
            self.assertFalse(record['content_redacted'])
        self.assertEqual(len({r['content_sha256_before_redaction'] for r in records}),3)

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
