"""有预算限制的 OpenAI 兼容聊天传输；凭据不会进入产物。

默认服务商和模型是项目现有 OpenCode Go 配置的明确快照，
不会静默跟随其不断变化的默认值。本模块只发送一次请求，
不重试、不使用工具，也不通过重定向转发凭据。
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
        super().__init__(f'context_limit: {size} 输入字节超过上限 {limit}')
        self.details = {'reason': 'context_limit', 'input_bytes': size, 'max_input_bytes': limit,
                        'observation_omissions': omissions or [], 'projection_issues': issues or []}


class JudgeClientError(RuntimeError):
    """安全的结构化传输失败，不包含服务商响应正文或标头。"""

    def __init__(self, reason, *, status_code=None):
        self.reason = reason
        self.status_code = status_code
        summary = 'Judge 请求失败：' + reason
        if status_code is not None:
            summary += f'（状态 {status_code}）'
        super().__init__(summary)


def _configuration(value):
    v2 = isinstance(value, dict) and value.get('config_version') == 'coding-judge-client-v2'
    expected = _FIELDS | {'prompt_version', 'observation_excerpt'} if v2 else _FIELDS
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError('Judge 配置缺少字段或包含不支持的字段；禁止在其中存储 API 密钥')
    result = dict(value)
    for name in ('config_version', 'provider', 'source_config', 'base_url', 'model_id', 'key_env', 'key_file'):
        if not isinstance(result[name], str) or not result[name].strip() or result[name] != result[name].strip():
            raise ValueError('Judge 配置包含无效文本字段')
    if v2:
        excerpt = result['observation_excerpt']
        sizes = {'threshold_utf8_bytes': 8192, 'head_utf8_bytes': 4096, 'tail_utf8_bytes': 4096}
        if (result['prompt_version'] not in ('coding-judge-prompt-v2', 'coding-judge-prompt-v3-concise-zh')
                or result['max_output_tokens'] != 4096
                or excerpt != sizes or any(type(v) is not int for v in excerpt.values())):
            raise ValueError('不支持的简洁 Judge 提示词、上限或摘录策略')
    elif result['config_version'] != 'coding-judge-client-v1':
        raise ValueError('不支持的 Judge 客户端配置版本')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', result['key_env']):
        raise ValueError('凭据环境变量名称无效')
    url = urlsplit(result['base_url'])
    if (url.scheme != 'https' or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment
            or any(c.isspace() or ord(c) < 32 for c in result['base_url'])):
        raise ValueError('Judge 端点必须使用 HTTPS，且不能包含凭据、查询参数或片段')
    try:
        url.port
    except ValueError:
        raise ValueError('Judge 端点端口无效') from None
    result['base_url'] = result['base_url'].rstrip('/')
    if result['model_id'].startswith('openai/'):
        result['model_id'] = result['model_id'][len('openai/'):]
    if not result['model_id'] or any(c.isspace() for c in result['model_id']):
        raise ValueError('Judge 模型 ID 无效')
    if type(result['temperature']) not in (int, float) or result['temperature'] != 0:
        raise ValueError('Judge temperature 必须为零')
    if type(result['num_retries']) is not int or result['num_retries'] != 0:
        raise ValueError('Judge 重试次数必须为零')
    for name in ('max_output_tokens', 'timeout_seconds', 'max_input_bytes', 'max_response_bytes'):
        if type(result[name]) is not int or result[name] <= 0:
            raise ValueError('Judge 预算必须为正整数')
    if '\x00' in result['key_file']:
        raise ValueError('凭据文件路径无效')
    return result


def load_config(path=CONFIG_PATH):
    """读取可序列化且不含凭据的服务商配置快照。"""
    try:
        config = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValueError('无法读取 Judge 配置 JSON') from None
    return _configuration(config)


class NoRedirect(HTTPRedirectHandler):
    """在重新发送请求前拒绝所有重定向，包括同主机重定向。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPError(newurl, code, 'Judge 已禁用重定向', headers, fp)


def _message_payload(messages):
    if not isinstance(messages, list) or not messages:
        raise ValueError('Judge 消息必须为非空列表')
    for message in messages:
        if (not isinstance(message, dict) or set(message) != {'role', 'content'}
                or message['role'] not in ('system', 'user', 'assistant')
                or not isinstance(message['content'], str) or not message['content'].strip()):
            raise ValueError('Judge 消息只能包含允许的角色和文本内容')
    return messages


def _accounting(usage):
    safe = {name: usage[name] for name in ('prompt_tokens', 'completion_tokens', 'total_tokens')
            if isinstance(usage, dict) and type(usage.get(name)) is int and usage[name] >= 0}
    return {'usage': safe if isinstance(usage, dict) else None, 'usage_normalized': normalize_usage(usage)}


def visible_response(response):
    """从实时、缓存或导入响应中选择可见文本和安全的计费信息。"""
    if not isinstance(response, dict):
        raise ValueError('Judge 响应必须为对象')
    if any(response.get(k) is not None and not isinstance(response[k], str) for k in ('content', 'model')):
        raise ValueError('必须提供 Judge 可见文本与模型名称')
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
        raise RuntimeError('Judge 响应 JSON 格式无效') from None
    if not isinstance(value, dict):
        raise RuntimeError('Judge 响应必须为对象')
    usage = value.get('usage')
    accounting = _accounting(usage)

    def invalid(reason):
        error = JudgeClientError(reason)
        error.receipt = accounting
        if isinstance(value.get('model'), str):
            error.receipt['model'] = value['model']
        return error

    if usage is not None and (not isinstance(usage, dict) or any(
            name in usage and name not in accounting['usage']
            for name in ('prompt_tokens', 'completion_tokens', 'total_tokens'))):
        raise invalid('Judge 用量元数据无效')
    choices = value.get('choices')
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise invalid('Judge 响应必须恰有一个 choice')
    choice = choices[0]
    if choice.get('finish_reason') != 'stop':
        error = invalid('Judge 响应未正常完成，不接受截断的评分')
        finish = choice.get('finish_reason')
        error.receipt['finish_reason'] = finish if finish in ('length', 'content_filter', 'tool_calls', 'function_call') else 'unknown'
        message = choice.get('message')
        if isinstance(message, dict) and isinstance(message.get('content'), str):
            error.receipt['content'] = message['content']
        raise error
    message = choice.get('message')
    if (not isinstance(message, dict) or not isinstance(message.get('content'), str)
            or not message['content'].strip() or message.get('tool_calls') or message.get('function_call')):
        raise invalid('Judge 响应缺少最终文本或请求执行工具')
    model = value.get('model')
    if not isinstance(model, str) or not model.strip():
        raise invalid('Judge 响应缺少实际模型 ID')
    # 排除服务商私有推理字段、ID 和任意元数据。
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
    """发送一次有额度限制的 HTTPS 聊天请求，返回最终文本、模型和用量。

    网络失败只包含状态或类型，不包含服务商错误正文、请求标头、
    端点查询参数或凭据。
    """
    config = _configuration(config)
    body = wire_body(messages, config)
    key_path = Path(config['key_file'])
    if not key_path.is_absolute():
        key_path = ROOT / key_path
    try:
        key = read_api_key(key_path, {'OPENCODE_API_KEY': os.environ.get(config['key_env'], '')})
    except (ValueError, OSError, UnicodeError):
        raise ValueError('Judge 凭据缺失或无效，请检查配置的环境变量或文件') from None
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
        raise RuntimeError('Judge 响应超过 max_response_bytes，不接受部分结果')
    if key.encode('utf-8') in raw:
        raise RuntimeError('Judge 响应包含凭据信息，已丢弃')
    return _result(raw)
