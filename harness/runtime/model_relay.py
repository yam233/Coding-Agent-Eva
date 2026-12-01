"""Per-run, bounded transport retries for non-streaming OpenCode requests.

The SDK keeps its own retries disabled. This relay forwards identical request
bytes, never edits model parameters, and records metadata rather than prompts,
credentials or provider error bodies. No Agent tool action is replayed here.
"""

import asyncio
import concurrent.futures
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import re
import secrets
import threading
import time
from urllib.parse import urlsplit
import uuid

from harness.common.swebench_artifacts import redact
from harness.runtime.terminal_policy import validate_terminal_policy, wire_views
from harness.runtime.usage import BudgetExhausted, BudgetLedger, estimate_request, fingerprint, strict_json


def _exception_metadata(error):
    """Only exception types and symbolic low-level codes may leave this function."""
    chain, seen = [], set()
    while error is not None and id(error) not in seen and len(chain) < 8:
        seen.add(id(error))
        item = {'type': type(error).__module__ + '.' + type(error).__name__}
        if type(getattr(error, 'errno', None)) is int:
            item['errno'] = error.errno
        reason = getattr(error, 'reason', None)
        if isinstance(reason, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,79}', reason):
            item['ssl_reason'] = reason
        chain.append(item)
        error = error.__cause__ or error.__context__
    return chain


def _retry_after(value):
    if not value:
        return 0.0
    try:
        result = float(value)
        return max(0.0, result) if math.isfinite(result) else float('inf')
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0.0


class ModelRelay:
    MAX_BYTES = 16 * 1024 * 1024
    KEEPALIVE_SECONDS = 60.0
    BACKOFF_SECONDS = (2.0, 4.0)
    RETRY_STATUSES = frozenset((429, 502, 503, 504))

    def __init__(self, upstream_base_url, api_key, model_id, output, proxy_url=None,
                 request_budget_seconds=115, max_attempts=3, resource_budget=None, terminal_policy=None, secret_values=()):
        parsed = urlsplit(upstream_base_url)
        production = upstream_base_url.rstrip('/') == 'https://opencode.ai/inference/go/openai/v1'
        local_test = parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost', '::1')
        if (not (production or local_test) or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ValueError('Relay upstream must be the fixed OpenCode endpoint or a loopback test server')
        if not isinstance(api_key, str) or not api_key or not isinstance(model_id, str) or not model_id:
            raise ValueError('Relay requires an API key and model identity')
        if type(max_attempts) is not int or not 1 <= max_attempts <= 3:
            raise ValueError('Relay permits one to three total attempts')
        if (type(request_budget_seconds) not in (int, float)
                or not math.isfinite(request_budget_seconds) or request_budget_seconds <= 0):
            raise ValueError('Relay request budget must be finite and positive')
        if proxy_url is not None:
            proxy = urlsplit(proxy_url)
            if (proxy.scheme != 'http' or proxy.hostname not in ('127.0.0.1', 'localhost', '::1')
                    or proxy.username or proxy.password or proxy.query or proxy.fragment):
                raise ValueError('Relay proxy must be an explicit local HTTP proxy without credentials')
        self.upstream = upstream_base_url.rstrip('/') + '/chat/completions'
        self._api_key, self._model = api_key, model_id.removeprefix('openai/')
        self._output, self._proxy = Path(output), proxy_url
        self.budget, self.max_attempts = float(request_budget_seconds), max_attempts
        self.ledger = (BudgetLedger(resource_budget, model=model_id, output=self._output)
                       if resource_budget is not None else None)
        if terminal_policy is not None:
            validate_terminal_policy(terminal_policy)
            if self.ledger is None:
                raise ValueError('Bounded terminal views require the resource ledger')
        self.terminal_policy = terminal_policy
        self._view_hashes = set()
        self._terminal_view_error = None
        self.token = secrets.token_urlsafe(32)
        self._view_secrets = [api_key, self.token, *secret_values]
        self.base_url = None
        self._lock = threading.Lock()
        self._counts = {'requests': 0, 'attempts': 0, 'succeeded': 0, 'failed': 0, 'rejected': 0}
        self._pending = set()
        self._log = None
        self._closing = False
        self._client = None

    def _record(self, event, **values):
        value = {'timestamp': datetime.now(timezone.utc).isoformat(), 'event': event, **values}
        with self._lock:
            if event == 'request':
                self._counts['requests'] += 1
            elif event == 'attempt':
                self._counts['attempts'] += 1
            elif event == 'complete':
                self._counts['succeeded' if values['relay_status'] == 200 else 'failed'] += 1
            elif event == 'rejected':
                self._counts['requests'] += 1
                self._counts['failed'] += 1
                self._counts['rejected'] += 1
            if self._log is not None:
                self._log.write(json.dumps(value, ensure_ascii=False) + '\n')
                self._log.flush()

    def summary(self):
        with self._lock:
            return {**self._counts, 'max_attempts_per_request': self.max_attempts,
                    'request_budget_seconds': self.budget,
                    'network_route': 'explicit_local_proxy' if self._proxy else 'direct',
                    'sdk_retries': 0, 'request_body_preserved': True,
                    'client_scope': 'relay_lifetime', 'keepalive_seconds': self.KEEPALIVE_SECONDS,
                    'diagnostics_file': 'model-requests.jsonl',
                    **({'terminal_views_recorded': len(self._view_hashes),
                        'terminal_view_error': self._terminal_view_error} if self.terminal_policy else {})}

    @staticmethod
    def _error(status, diagnostic_id):
        return status, json.dumps({'error': {'message': 'Model transport request failed; inspect local diagnostics',
                                           'diagnostic_id': diagnostic_id}}).encode()

    def _budget_failure(self, diagnostic_id):
        self._record('budget_exhausted', diagnostic_id=diagnostic_id, reason=self.ledger.exhausted_reason)
        return 403, json.dumps({'error': {'code': 'budget_exhausted', 'diagnostic_id': diagnostic_id,
                                          'message': 'Run resource budget exhausted'}}).encode()

    def _save_terminal_views(self, views, attempt_id):
        for ident, content in views:
            digest = fingerprint(content)
            if (ident, digest) in self._view_hashes:
                continue
            record = {'version': 'terminal-wire-content-v1', 'tool_call_id': ident, 'attempt_id': attempt_id,
                      'scope': 'admitted_outbound_request', 'content_sha256_before_redaction': digest,
                      'content': content}
            safe = redact(record, self._view_secrets)
            safe['content_redacted'] = safe['content'] != content
            try:
                with (self._output / 'terminal-views.jsonl').open('a', encoding='utf-8') as log:
                    log.write(json.dumps(safe) + '\n')
            except OSError as exc:
                self._terminal_view_error = type(exc).__name__
                raise
            self._view_hashes.add((ident, digest))

    async def _forward(self, body, headers, diagnostic_id):
        import httpx

        retry_errors = (httpx.ConnectError, httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError)
        started = time.monotonic()
        views = []
        if self.ledger is not None:
            try:
                if self.terminal_policy:
                    views = wire_views(strict_json(body)['messages'], self.terminal_policy['view_max_utf8_bytes'])
                input_bound, output_cap = estimate_request(body, self.ledger.config['max_output_tokens'])
            except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
                self._record('unsupported_budget_request', diagnostic_id=diagnostic_id)
                return self._error(400, diagnostic_id)
        for attempt in range(1, self.max_attempts + 1):
            before, status, delay = time.monotonic(), None, 0.0
            failure_status = 502
            fields = {'diagnostic_id': diagnostic_id, 'attempt': attempt}
            retryable = False
            attempt_id = f'{diagnostic_id}.{attempt}'
            unsettled = False
            if self.ledger is not None:
                try:
                    self.ledger.reserve(input_bound, output_cap, attempt_id, retry=attempt > 1)
                except BudgetExhausted:
                    return self._budget_failure(diagnostic_id)
                unsettled = True
            try:
                if views and attempt == 1:
                    self._save_terminal_views(views, attempt_id)
                remaining = max(0.001, self.budget - (before - started))
                timeout = httpx.Timeout(remaining, connect=min(10.0, remaining))
                async with self._client.stream('POST', self.upstream, content=body, headers=headers, timeout=timeout) as response:
                    status = response.status_code
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > self.MAX_BYTES:
                            self._record('attempt', **fields, upstream_status=status,
                                         elapsed_seconds=round(time.monotonic() - before, 4),
                                         outcome='response_size_limit', retryable=False)
                            return self._error(502, diagnostic_id)
                        data.extend(chunk)
                    delay = _retry_after(response.headers.get('retry-after'))
                    failure_status = status if 400 <= status < 600 else 502
                    retryable = status in self.RETRY_STATUSES
                    self._record('attempt', **fields, upstream_status=status,
                                 elapsed_seconds=round(time.monotonic() - before, 4),
                                 response_bytes=len(data), retryable=retryable)
                    if self.ledger is not None:
                        try:
                            parsed = strict_json(data)
                        except (ValueError, UnicodeError, RecursionError):
                            parsed = None
                        usage = parsed.get('usage') if isinstance(parsed, dict) else None
                        self.ledger.settle(attempt_id, usage, http_status=status)
                        unsettled = False
                        if self.ledger.exhausted_reason:
                            return self._budget_failure(diagnostic_id)
                    if status == 200:
                        return 200, bytes(data)
                    if not retryable:
                        return self._error(status if 400 <= status < 600 else 502, diagnostic_id)
            except asyncio.CancelledError:
                self._record('attempt', **fields, upstream_status=status,
                             elapsed_seconds=round(time.monotonic() - before, 4),
                             outcome='deadline_or_shutdown', retryable=False)
                raise
            except retry_errors as error:
                failure_status = 504 if isinstance(error, httpx.TimeoutException) else 502
                chain = _exception_metadata(error)
                retryable = not any(item['type'].endswith('SSLCertVerificationError') for item in chain)
                self._record('attempt', **fields, upstream_status=status,
                             elapsed_seconds=round(time.monotonic() - before, 4),
                             exception_chain=chain, retryable=retryable)
            except Exception as error:
                self._record('attempt', **fields, upstream_status=status,
                             elapsed_seconds=round(time.monotonic() - before, 4),
                             exception_chain=_exception_metadata(error), retryable=False)
                return self._error(502, diagnostic_id)
            finally:
                if unsettled:
                    self.ledger.settle(attempt_id, None, http_status=status)
            if not retryable or attempt == self.max_attempts:
                return self._error(failure_status, diagnostic_id)
            wait = max(self.BACKOFF_SECONDS[attempt - 1], delay)
            if wait >= self.budget - (time.monotonic() - started):
                return self._error(failure_status, diagnostic_id)
            await asyncio.sleep(wait)

    async def _bounded(self, body, headers, diagnostic_id):
        started = time.monotonic()
        self._record('request', diagnostic_id=diagnostic_id, request_sha256=hashlib.sha256(body).hexdigest(),
                     request_bytes=len(body), model=self._model, temperature=0, stream=False)
        try:
            result = await asyncio.wait_for(self._forward(body, headers, diagnostic_id), self.budget)
        except asyncio.TimeoutError:
            result = self._error(504, diagnostic_id)
        except asyncio.CancelledError:
            self._record('complete', diagnostic_id=diagnostic_id, relay_status=503,
                         elapsed_seconds=round(time.monotonic() - started, 4), outcome='shutdown')
            raise
        self._record('complete', diagnostic_id=diagnostic_id, relay_status=result[0],
                     elapsed_seconds=round(time.monotonic() - started, 4))
        return result

    async def _probe(self, timeout_seconds, diagnostic_id):
        import httpx

        started = time.monotonic()
        result = {'diagnostic_id': diagnostic_id, 'method': 'HEAD', 'attempts': 1,
                  'http_reachable': False, 'upstream_status': None,
                  'authorization_sent': False, 'timeout_seconds': timeout_seconds}
        try:
            # Credentials exist only in each model request's explicit headers.
            response = await asyncio.wait_for(self._client.head(self.upstream,
                headers={'User-Agent': 'coding-agent-eval-harness/transport-probe'},
                timeout=httpx.Timeout(timeout_seconds)), timeout_seconds)
            result.update(http_reachable=True, upstream_status=response.status_code, outcome='http_response')
        except asyncio.CancelledError:
            result['outcome'] = 'shutdown' if self._closing else 'deadline'
        except Exception as error:
            result.update(outcome='transport_error', exception_chain=_exception_metadata(error))
        finally:
            result['elapsed_seconds'] = round(time.monotonic() - started, 4)
            self._record('transport_probe', **result)
        return result

    def probe_connection(self, timeout_seconds=8):
        """One unauthenticated HEAD; HTTP reachability does not validate the API key/model."""
        if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
                or not 0 < timeout_seconds <= 8):
            raise ValueError('Connection probe budget must be positive and at most 8 seconds')
        diagnostic_id = uuid.uuid4().hex
        with self._lock:
            if self._closing or self._client is None:
                raise RuntimeError('Model transport connection probe is not available')
            future = asyncio.run_coroutine_threadsafe(self._probe(timeout_seconds, diagnostic_id), self._loop)
            self._pending.add(future)
        try:
            result = future.result(timeout=timeout_seconds)
        except (concurrent.futures.TimeoutError, concurrent.futures.CancelledError):
            future.cancel()
            result = {'http_reachable': False}
        finally:
            with self._lock:
                self._pending.discard(future)
        if not result['http_reachable']:
            raise RuntimeError('Model transport connection probe failed; inspect local diagnostics') from None
        return result

    def __enter__(self):
        import httpx

        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, status, body):
                try:
                    self.send_response(status)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass

            def do_GET(self):
                self.respond(200 if self.path == '/healthz' else 404,
                             b'{"status":"ok"}' if self.path == '/healthz' else b'{}')

            def do_POST(self):
                diagnostic_id = uuid.uuid4().hex

                def reject(status, reason, **metadata):
                    owner._record('rejected', diagnostic_id=diagnostic_id, relay_status=status,
                                  reason=reason, **metadata)
                    return self.respond(*owner._error(status, diagnostic_id))

                if self.path != '/v1/chat/completions':
                    return reject(404, 'unsupported_path')
                provided = self.headers.get('Authorization', '')
                if not provided.isascii() or not hmac.compare_digest(provided, 'Bearer ' + owner.token):
                    return reject(401, 'authentication')
                with owner._lock:
                    stopped = owner._closing
                if stopped:
                    return reject(503, 'execution_stopped')
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                except ValueError:
                    return reject(400, 'body_framing')
                if size > owner.MAX_BYTES:
                    return reject(413, 'body_size_limit')
                if size <= 0 or self.headers.get('Transfer-Encoding'):
                    return reject(400, 'body_framing')
                try:
                    self.connection.settimeout(min(10.0, owner.budget))
                    body = self.rfile.read(size)
                except OSError:
                    return reject(400, 'body_read')
                if len(body) != size:
                    return reject(400, 'body_read')
                try:
                    payload = json.loads(body)
                except (ValueError, UnicodeError):
                    return reject(400, 'invalid_json')
                parameters = payload if isinstance(payload, dict) else {}
                presence = {key: key in parameters for key in ('model', 'temperature', 'stream')}
                matches = {'model': parameters.get('model') == owner._model,
                           'temperature': type(parameters.get('temperature')) in (int, float)
                                          and parameters['temperature'] == 0,
                           'stream': parameters.get('stream', False) is False}
                if not isinstance(payload, dict) or not all(matches.values()):
                    return reject(400, 'parameter_mismatch', parameter_presence=presence,
                                  parameter_matches=matches)
                headers = {'Authorization': 'Bearer ' + owner._api_key, 'Content-Type': 'application/json'}
                for key in ('User-Agent', 'x-opencode-session'):
                    value = self.headers.get(key)
                    if value and len(value) <= 256 and value.isascii() and not any(ord(c) < 32 for c in value):
                        headers[key] = value
                with owner._lock:
                    if owner._closing:
                        future = None
                    else:
                        future = asyncio.run_coroutine_threadsafe(owner._bounded(body, headers, diagnostic_id), owner._loop)
                        owner._pending.add(future)
                if future is None:
                    return reject(503, 'execution_stopped')
                try:
                    result = future.result(timeout=owner.budget + 1)
                except concurrent.futures.TimeoutError:
                    future.cancel()
                    result = owner._error(504, diagnostic_id)
                except concurrent.futures.CancelledError:
                    result = owner._error(503, diagnostic_id)
                except Exception:
                    result = owner._error(502, diagnostic_id)
                finally:
                    with owner._lock:
                        owner._pending.discard(future)
                self.respond(*result)

        # All model calls and the optional probe share this pool on one event loop.
        self._client = httpx.AsyncClient(proxy=self._proxy, trust_env=False, follow_redirects=False,
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4,
                               keepalive_expiry=self.KEEPALIVE_SECONDS))
        self._output.mkdir(parents=True, exist_ok=True)
        self._log = (self._output / 'model-requests.jsonl').open('x', encoding='utf-8')
        if self.ledger is not None:
            (self._output / 'usage-attempts.jsonl').touch(exist_ok=False)
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._loop_thread.start()
        try:
            self._server = ThreadingHTTPServer(('0.0.0.0', 0), Handler)
            self._server.daemon_threads = True
        except Exception:
            asyncio.run_coroutine_threadsafe(self._client.aclose(), self._loop).result(timeout=1)
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._loop_thread.join(timeout=1)
            self._loop.close()
            self._log.close()
            self._log = None
            raise
        self.base_url = f'http://host.docker.internal:{self._server.server_port}/v1'
        self._server_thread = threading.Thread(target=lambda: self._server.serve_forever(poll_interval=0.05), daemon=True)
        self._server_thread.start()
        return self

    def stop_processing(self):
        """Immediately reject new model calls and cancel every in-flight call."""
        with self._lock:
            self._closing = True
            pending = list(self._pending)
        for future in pending:
            future.cancel()

    def __exit__(self, *args):
        self.stop_processing()
        self._server.shutdown()
        self._server.server_close()

        async def drain():
            tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await self._client.aclose()

        try:
            asyncio.run_coroutine_threadsafe(drain(), self._loop).result(timeout=1)
        except (concurrent.futures.TimeoutError, concurrent.futures.CancelledError):
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._loop_thread.join(timeout=1)
        if not self._loop_thread.is_alive():
            self._loop.close()
        with self._lock:
            self._log.close()
            self._log = None
        if self.ledger is not None:
            self.ledger.persist_summary()
