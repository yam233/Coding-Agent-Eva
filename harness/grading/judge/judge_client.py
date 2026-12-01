"""Bounded OpenAI-compatible chat transport; credentials never enter artifacts.

The default provider/model are an explicit snapshot of the project's existing
OpenCode Go configuration, not a silent alias to its changing defaults. This
module sends one request with no retries, tools, or redirect credential forwarding.
"""

import hashlib
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from harness.runtime.usage import normalize_usage, strict_json, validate_normalized_usage
from harness.runtime.openhands_config import ROOT, read_api_key

CONFIG_PATH = ROOT / 'config/judge-v1.json'
_FIELDS = {'config_version', 'provider', 'source_config', 'base_url', 'model_id',
           'key_env', 'key_file', 'temperature', 'max_output_tokens',
           'timeout_seconds', 'max_input_bytes', 'max_response_bytes', 'num_retries'}


class JudgeInputLimit(ValueError):
    def __init__(self, size, limit, *, omissions=None, issues=None):
        super().__init__(f'context_limit: {size} input bytes exceeds {limit}')
        self.details = {'reason': 'context_limit', 'input_bytes': size, 'max_input_bytes': limit,
                        'observation_omissions': omissions or [], 'projection_issues': issues or []}


class JudgeClientError(RuntimeError):
    """Safe structured transport failure without provider bodies or headers."""

    def __init__(self, reason, *, status_code=None):
        self.reason = reason
        self.status_code = status_code
        summary = 'Judge request failed: ' + reason
        if status_code is not None:
            summary += f' (status {status_code})'
        super().__init__(summary)


def _configuration(value):
    v2 = isinstance(value, dict) and value.get('config_version') == 'coding-judge-client-v2'
    expected = _FIELDS | {'prompt_version', 'observation_excerpt'} if v2 else _FIELDS
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError('Judge config has missing or unsupported fields; never store API keys in it')
    result = dict(value)
    for name in ('config_version', 'provider', 'source_config', 'base_url', 'model_id', 'key_env', 'key_file'):
        if not isinstance(result[name], str) or not result[name].strip() or result[name] != result[name].strip():
            raise ValueError('Judge config contains an invalid text field')
    if v2:
        excerpt = result['observation_excerpt']
        sizes = {'threshold_utf8_bytes': 8192, 'head_utf8_bytes': 4096, 'tail_utf8_bytes': 4096}
        if (result['prompt_version'] != 'coding-judge-prompt-v2' or result['max_output_tokens'] != 4096
                or excerpt != sizes or any(type(v) is not int for v in excerpt.values())):
            raise ValueError('Unsupported concise Judge prompt, cap or excerpt policy')
    elif result['config_version'] != 'coding-judge-client-v1':
        raise ValueError('Unsupported Judge client configuration version')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', result['key_env']):
        raise ValueError('Invalid credential environment variable name')
    url = urlsplit(result['base_url'])
    if (url.scheme != 'https' or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment
            or any(c.isspace() or ord(c) < 32 for c in result['base_url'])):
        raise ValueError('Judge endpoint must be HTTPS without credentials, query, or fragment')
    try:
        url.port
    except ValueError:
        raise ValueError('Invalid Judge endpoint port') from None
    result['base_url'] = result['base_url'].rstrip('/')
    if result['model_id'].startswith('openai/'):
        result['model_id'] = result['model_id'][len('openai/'):]
    if not result['model_id'] or any(c.isspace() for c in result['model_id']):
        raise ValueError('Invalid Judge model ID')
    if type(result['temperature']) not in (int, float) or result['temperature'] != 0:
        raise ValueError('Judge temperature must be zero')
    if type(result['num_retries']) is not int or result['num_retries'] != 0:
        raise ValueError('Judge retries must be zero')
    for name in ('max_output_tokens', 'timeout_seconds', 'max_input_bytes', 'max_response_bytes'):
        if type(result[name]) is not int or result[name] <= 0:
            raise ValueError('Judge budgets must be positive integers')
    if '\x00' in result['key_file']:
        raise ValueError('Invalid credential file path')
    return result


def load_config(path=CONFIG_PATH):
    """Read a serializable, credential-free provider configuration snapshot."""
    try:
        config = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValueError('Cannot read Judge configuration JSON') from None
    return _configuration(config)


class NoRedirect(HTTPRedirectHandler):
    """Refuse all redirects, including same-host redirects, before resending."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPError(newurl, code, 'Judge redirects are disabled', headers, fp)


def _message_payload(messages):
    if not isinstance(messages, list) or not messages:
        raise ValueError('Judge messages must be a nonempty list')
    for message in messages:
        if (not isinstance(message, dict) or set(message) != {'role', 'content'}
                or message['role'] not in ('system', 'user', 'assistant')
                or not isinstance(message['content'], str) or not message['content'].strip()):
            raise ValueError('Judge messages must contain only a permitted role and text content')
    return messages


def _accounting(usage):
    safe = {name: usage[name] for name in ('prompt_tokens', 'completion_tokens', 'total_tokens')
            if isinstance(usage, dict) and type(usage.get(name)) is int and usage[name] >= 0}
    return {'usage': safe if isinstance(usage, dict) else None, 'usage_normalized': normalize_usage(usage)}


def visible_response(response):
    """Select visible text and safe accounting from a live, cached or imported envelope."""
    if not isinstance(response, dict):
        raise ValueError('Expected Judge response object')
    if any(response.get(k) is not None and not isinstance(response[k], str) for k in ('content', 'model')):
        raise ValueError('Expected visible Judge text and model name')
    accounting = _accounting(response.get('usage'))
    supplied = response.get('usage_normalized')
    if supplied is not None:
        validate_normalized_usage(supplied)
        template = normalize_usage(None)
        normalized = {k: supplied.get(k) for k in template}
        normalized['billed_tokens'] = {k: supplied.get('billed_tokens', {}).get(k) for k in template['billed_tokens']}
        if normalized['billing_source'] not in ('free', 'balance', 'go', 'go-plus', 'byok'):
            normalized['billing_source'] = None
        accounting['usage_normalized'] = normalized
    finish = response.get('finish_reason')
    if finish not in (None, 'stop', 'length', 'content_filter', 'tool_calls', 'function_call'):
        finish = 'unknown'
    return {'content': response.get('content'), 'model': response.get('model'), 'finish_reason': finish, **accounting}


def _result(raw):
    try:
        value = strict_json(raw)
    except (UnicodeError, ValueError, RecursionError):
        raise RuntimeError('Malformed Judge response JSON') from None
    if not isinstance(value, dict):
        raise RuntimeError('Judge response must be an object')
    usage = value.get('usage')
    accounting = _accounting(usage)

    def invalid(reason):
        error = JudgeClientError(reason)
        error.receipt = accounting
        return error

    if usage is not None and (not isinstance(usage, dict) or any(
            name in usage and name not in accounting['usage']
            for name in ('prompt_tokens', 'completion_tokens', 'total_tokens'))):
        raise invalid('Invalid Judge usage metadata')
    choices = value.get('choices')
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise invalid('Judge response must contain exactly one choice')
    choice = choices[0]
    if choice.get('finish_reason') != 'stop':
        error = invalid('Judge response did not finish normally; no truncated score is accepted')
        finish = choice.get('finish_reason')
        error.receipt['finish_reason'] = finish if finish in ('length', 'content_filter', 'tool_calls', 'function_call') else 'unknown'
        message = choice.get('message')
        if isinstance(message, dict) and isinstance(message.get('content'), str):
            error.receipt['content'] = message['content']
        if isinstance(value.get('model'), str):
            error.receipt['model'] = value['model']
        raise error
    message = choice.get('message')
    if (not isinstance(message, dict) or not isinstance(message.get('content'), str)
            or not message['content'].strip() or message.get('tool_calls') or message.get('function_call')):
        raise invalid('Judge response lacks final text or requests tool execution')
    model = value.get('model')
    if not isinstance(model, str) or not model.strip():
        raise invalid('Judge response lacks its actual model ID')
    # Provider private-reasoning fields, IDs and arbitrary metadata are excluded.
    return {'content': message['content'], 'model': model, 'finish_reason': 'stop', **accounting}


def wire_body(messages, config):
    payload = {'model': config['model_id'], 'temperature': config['temperature'],
               'max_tokens': config['max_output_tokens'], 'stream': False,
               'messages': _message_payload(messages)}
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
    if len(body) > config['max_input_bytes']:
        raise JudgeInputLimit(len(body), config['max_input_bytes'])
    return body


def request_completion(messages, config, *, before_send=None):
    """Send one bounded HTTPS chat request and return final text, model and usage.

    Network failures contain only a status/type, never provider error bodies,
    request headers, endpoint query parameters, or credentials.
    """
    config = _configuration(config)
    body = wire_body(messages, config)
    key_path = Path(config['key_file'])
    if not key_path.is_absolute():
        key_path = ROOT / key_path
    try:
        key = read_api_key(key_path, {'OPENCODE_API_KEY': os.environ.get(config['key_env'], '')})
    except (ValueError, OSError, UnicodeError):
        raise ValueError('Judge credential is missing or invalid; check the configured env/file') from None
    request = Request(config['base_url'] + '/chat/completions', data=body,
                      headers={'Authorization': 'Bearer ' + key,
                               'Content-Type': 'application/json', 'Accept': 'application/json',
                               'User-Agent': 'coding-agent-eval-harness/0.1 Judge/1',
                               'x-opencode-session': 'judge-' + hashlib.sha256(body).hexdigest()}, method='POST')
    opener = build_opener(NoRedirect())
    if before_send is not None:
        before_send()
    try:
        with opener.open(request, timeout=config['timeout_seconds']) as handle:
            if handle.status != 200:
                raise JudgeClientError('unexpected_http_status', status_code=handle.status)
            raw = handle.read(config['max_response_bytes'] + 1)
    except HTTPError as exc:
        error = JudgeClientError('http_error', status_code=exc.code)
        try:
            raw = exc.read(config['max_response_bytes'] + 1)
            if len(raw) <= config['max_response_bytes'] and key.encode() not in raw:
                value = strict_json(raw)
                if isinstance(value, dict) and isinstance(value.get('usage'), dict):
                    error.receipt = _accounting(value['usage'])
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            exc.close()
        raise error from None
    except (URLError, OSError, TimeoutError):
        raise JudgeClientError('network_error') from None
    if len(raw) > config['max_response_bytes']:
        raise RuntimeError('Judge response exceeds max_response_bytes; no partial result accepted')
    if key.encode('utf-8') in raw:
        raise RuntimeError('Judge response contained credential material; discarded')
    return _result(raw)
