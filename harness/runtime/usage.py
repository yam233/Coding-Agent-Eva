"""Client-side admission and allowlisted OpenAI/OpenCode response accounting."""

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import threading
import time


class BudgetExhausted(RuntimeError):
    """No further upstream attempts are admitted for this run."""


def fingerprint(value):
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def _count(n):
    return n if type(n) is int and 0 <= n <= 2**63 - 1 else None


def _amount(n):
    if type(n) in (int, float) and 0 <= n <= 1e100 and math.isfinite(n):
        return n
    return None


def _object(value):
    return value if isinstance(value, dict) else {}


# Only named numeric fields leave the response parser. OpenCode's billed input
# excludes cache while OpenAI prompt_tokens already includes it.
BILLED = ('input', 'output', 'reasoning', 'cache_read', 'cache_write_5m', 'cache_write_1h')
METRICS = ('input_tokens', 'output_tokens', 'total_tokens', 'cache_read_tokens',
           'cache_write_tokens', 'reasoning_tokens', 'observed_cost_usd', 'estimated_cost_usd',
           'list_cost_usd', 'allowance_usd')


def _token_floors(billed, prompt, completion, cached, reasoning):
    # OpenCode's noncached input and cache buckets are disjoint. Missing
    # buckets contribute nothing to *this lower bound*, never to a settled total.
    cache_reads = max(cached or 0, billed['cache_read'] or 0)
    input_floor = sum(billed[k] or 0 for k in ('input', 'cache_write_5m', 'cache_write_1h')) + cache_reads
    output_floor = max(completion or 0, billed['output'] or 0, reasoning or 0, billed['reasoning'] or 0)
    return max(prompt or 0, input_floor), output_floor


def normalize_usage(response_usage):
    raw = _object(response_usage)
    provider = _object(raw.get('opencode'))
    tokens = _object(provider.get('tokens'))
    billed = {k: _count(tokens.get(k)) for k in BILLED}
    invalid = (any(billed[k] is None for k in BILLED if k in tokens)
               or any(k in raw and not isinstance(raw[k], dict)
                      for k in ('prompt_tokens_details', 'completion_tokens_details', 'opencode'))
               or 'tokens' in provider and not isinstance(provider['tokens'], dict))
    prompt, completion, total = (_count(raw.get(k)) for k in
                                 ('prompt_tokens', 'completion_tokens', 'total_tokens'))
    invalid |= any(k in raw and _count(raw[k]) is None for k in
                   ('prompt_tokens', 'completion_tokens', 'total_tokens'))
    details = _object(raw.get('prompt_tokens_details'))
    out_details = _object(raw.get('completion_tokens_details'))
    cached = _count(details.get('cached_tokens', billed['cache_read']))
    reasoning = _count(out_details.get('reasoning_tokens', billed['reasoning']))
    invalid |= ('cached_tokens' in details and cached is None
                or 'reasoning_tokens' in out_details and reasoning is None)
    writes = None
    if billed['cache_write_5m'] is not None and billed['cache_write_1h'] is not None:
        writes = billed['cache_write_5m'] + billed['cache_write_1h']
    if None not in (writes, billed['input'], billed['cache_read']):
        billed_input = billed['input'] + billed['cache_read'] + writes
        invalid |= prompt is not None and prompt != billed_input
        prompt = billed_input if prompt is None else prompt
    if completion is None:
        completion = billed['output']
    invalid |= (billed['output'] is not None and completion != billed['output']
                or cached is not None and prompt is not None and cached + (writes or 0) > prompt
                or reasoning is not None and completion is not None and reasoning > completion)
    input_floor, output_floor = _token_floors(billed, prompt, completion, cached, reasoning)
    invalid |= (prompt is not None and input_floor > prompt
                or completion is not None and output_floor > completion
                or billed['cache_read'] is not None and cached != billed['cache_read']
                or billed['reasoning'] is not None and reasoning != billed['reasoning'])
    complete = prompt is not None and completion is not None and not invalid
    consistent = complete and (total is None or total == prompt + completion)
    amount = _amount(raw.get('cost'))
    estimated = provider.get('estimated', False) if isinstance(raw.get('opencode', {}), dict) else None
    source = provider.get('billing_source')
    return {'input_tokens': prompt, 'output_tokens': completion,
            'total_tokens': prompt + completion if consistent else None,
            'reported_total_tokens': total, 'cache_read_tokens': cached, 'cache_write_tokens': writes,
            'reasoning_tokens': reasoning, 'billed_tokens': billed,
            'billing_source': source if source in ('free', 'balance', 'go', 'go-plus', 'byok') else None,
            'observed_cost_usd': amount if estimated is False else None,
            'estimated_cost_usd': amount if estimated is True else None,
            'list_cost_usd': _amount(provider.get('list_cost')), 'allowance_usd': _amount(provider.get('allowance'))}


def strict_json(body):
    """Read UTF-8 JSON without discarding duplicate members or accepting NaN."""
    def unique_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('Duplicate JSON member')
        return result

    def nonfinite(_):
        raise ValueError('Nonfinite JSON number')

    return json.loads(body.decode('utf-8'), object_pairs_hook=unique_keys, parse_constant=nonfinite)


def estimate_request(body, output_limit):
    """Conservative text-only UTF-8 byte estimate, including serialized tools and framing."""
    payload = strict_json(body)
    fields = {'model', 'temperature', 'stream', 'messages', 'tools', 'tool_choice',
              'parallel_tool_calls', 'max_tokens', 'max_completion_tokens', 'n', 'top_p',
              'stop', 'presence_penalty', 'frequency_penalty', 'seed', 'reasoning_effort',
              'stream_options', 'response_format', 'user', 'prompt_cache_key'}
    if 'prompt_cache_key' in payload:
        key = payload['prompt_cache_key']
        if not isinstance(key, str) or not 0 < len(key.encode()) <= 256:
            raise ValueError('Invalid bounded prompt cache key')
    if set(payload) - fields or type(payload.get('n', 1)) is not int or payload.get('n', 1) != 1:
        raise ValueError('Unsupported bounded request parameters')
    caps = [payload[k] for k in ('max_tokens', 'max_completion_tokens') if k in payload]
    if len(caps) != 1 or type(caps[0]) is not int or not 0 < caps[0] <= output_limit:
        raise ValueError('A bounded request needs one explicit output cap')
    messages = payload.get('messages')
    tools = payload.get('tools', [])
    if not isinstance(messages, list) or not messages or not isinstance(tools, list):
        raise ValueError('Unsupported messages or tools')
    for msg in messages:
        if not isinstance(msg, dict) or set(msg) - {'role','name','content','tool_calls','tool_call_id',
                                                    'reasoning_content','function_call'}:
            raise ValueError('Unsupported message representation')
        content = msg.get('content')
        if isinstance(content, list):
            if any(not isinstance(part, dict) or part.get('type') != 'text'
                   or not isinstance(part.get('text'), str) for part in content):
                raise ValueError('Only text content can be bounded')
        elif content is not None and not isinstance(content, str):
            raise ValueError('Only text content can be bounded')
    if any(not isinstance(tool, dict) or tool.get('type') != 'function' for tool in tools):
        raise ValueError('Only local function tools can be bounded')
    # A byte per token over the full wire JSON, plus provider chat/tool framing.
    # The bound is client-side. Provider overrun latches the ledger closed.
    return len(body) + 256 + 64 * (len(messages) + len(tools)), caps[0]


MONEY = {'cost': 'observed_cost_usd', 'allowance': 'allowance_usd'}


def validate_budget(config, model=None):
    required = {'version', 'estimator', 'max_total_tokens', 'max_output_tokens'}
    if (not isinstance(config, dict) or not required <= set(config)
            or set(config) - required - {'max_cost_usd', 'max_allowance_usd', 'rate_card'}
            or config['version'] != 'agent-budget-v1' or config['estimator'] != 'utf8-framed-v1'
            or _count(config['max_total_tokens']) is None or not 0 < config['max_total_tokens'] <= 1_000_000
            or _count(config['max_output_tokens']) is None or not 0 < config['max_output_tokens'] <= 4096):
        raise ValueError('Invalid versioned resource budget')
    caps = [k for k in MONEY if 'max_' + k + '_usd' in config]
    if caps or 'rate_card' in config:
        card = config.get('rate_card')
        names = {f'{k}_usd_per_million_{side}_upper' for k in caps for side in ('input', 'output')}
        if (not caps or not isinstance(card, dict) or set(card) != {'model', 'version', *names}
                or any(not isinstance(card[k], str) or not card[k].strip() for k in ('version', 'model'))
                or model is not None and card['model'] != model
                or any(_amount(card[k]) is None for k in names)
                or any(_amount(config['max_' + k + '_usd']) is None for k in caps)):
            raise ValueError('Monetary caps require a matching versioned upper-bound rate card')


def validate_normalized_usage(value):
    if not isinstance(value, dict):
        raise ValueError('Invalid normalized usage object')
    for key in (*METRICS, 'reported_total_tokens'):
        number = value.get(key)
        validate = _amount if key.endswith('_usd') else _count
        if number is not None and validate(number) is None:
            raise ValueError('Invalid normalized usage metric: ' + key)
    billed = value.get('billed_tokens', {})
    if (not isinstance(billed, dict)
            or any(n is not None and _count(n) is None for n in billed.values())):
        raise ValueError('Invalid normalized billed token counts')


def aggregate_usage(usages):
    """Totals are complete or null; observed subtotals and coverage stay inspectable."""
    totals, known, coverage = {}, {}, {}
    for key in METRICS:
        values = [us[key] for us in usages if us.get(key) is not None]
        coverage[key] = len(values)
        known[key] = sum(values) if values else None
        totals[key] = sum(values) if len(values) == len(usages) else None
    return {'totals': totals, 'known_subtotals': known, 'known_attempts_by_metric': coverage}


def settle_token_reservation(normalized, input_bound, output_cap):
    """Charge missing usage conservatively and latch on any supplied overrun evidence."""
    reserved = input_bound + output_cap
    total = normalized['total_tokens']
    input_floor, output_floor = _token_floors(normalized['billed_tokens'], normalized['input_tokens'],
                                             normalized['output_tokens'], normalized['cache_read_tokens'],
                                             normalized['reasoning_tokens'])
    observed = max(normalized['reported_total_tokens'] or 0, input_floor + output_floor)
    charge = max(total if total is not None else reserved, observed)
    return charge, input_floor > input_bound or output_floor > output_cap or observed > reserved


def _journal_event(record, reserved, settled):
    if not isinstance(record, dict) or not isinstance(record.get('attempt_id'), str) or not record['attempt_id']:
        raise ValueError('Invalid journal attempt ID')
    timestamp = record.get('timestamp')
    if not isinstance(timestamp, str) or datetime.fromisoformat(timestamp).tzinfo is None:
        raise ValueError('Invalid journal timestamp')
    attempt = record['attempt_id']
    if record.get('event') == 'reserved':
        inputs, outputs = record.get('input_upper_bound'), record.get('output_cap')
        money = record.get('reserved_usd')
        if (attempt in reserved or not _count(inputs) or not _count(outputs) or outputs > 4096
                or type(record.get('retry')) is not bool or not isinstance(money, dict)
                or money.keys() - MONEY.keys() or any(_amount(n) is None for n in money.values())):
            raise ValueError('Invalid journal reservation')
        reserved[attempt] = (inputs, outputs, record['retry'])
        return
    if record.get('event') != 'settled' or attempt not in reserved or attempt in settled:
        raise ValueError('Settlement requires a unique matching reservation')
    status = record.get('http_status')
    if (_amount(record.get('elapsed_seconds')) is None or 'http_status' not in record
            or status is not None and (type(status) is not int or not 100 <= status <= 599)):
        raise ValueError('Invalid journal settlement metadata')
    usage = record.get('usage')
    validate_normalized_usage(usage)
    if (usage.keys() != normalize_usage(None).keys() or usage['billed_tokens'].keys() != set(BILLED)
            or usage['billing_source'] not in (None, 'free', 'balance', 'go', 'go-plus', 'byok')):
        raise ValueError('Invalid journal usage schema')
    total = usage['total_tokens']
    if total is not None and (usage['input_tokens'] is None or usage['output_tokens'] is None
            or total != usage['input_tokens'] + usage['output_tokens']
            or usage['reported_total_tokens'] not in (None, total)):
        raise ValueError('Invalid journal token total')
    inputs, outputs, _ = reserved[attempt]
    accounted, _ = settle_token_reservation(usage, inputs, outputs)
    if _count(record.get('accounted_tokens')) != accounted:
        raise ValueError('Invalid journal token settlement')
    settled[attempt] = usage


def interrupted_usage(folder):
    """Recover only an intact prefix. An unpublished ledger has no completeness seal."""
    path = Path(folder) / 'usage-attempts.jsonl'
    reserved, settled = {}, {}
    journal = {'path': str(path), 'status': 'unfinalized', 'valid_records': 0}
    try:
        with path.open('rb') as stream:
            for number, raw in enumerate(stream, 1):
                if not raw.endswith(b'\n'):
                    journal.update(status='partial_line', stopped_at_line=number)
                    break
                try:
                    _journal_event(strict_json(raw), reserved, settled)
                except (ValueError, RecursionError):
                    journal.update(status='invalid_record', stopped_at_line=number)
                    break
                journal['valid_records'] += 1
    except FileNotFoundError:
        journal['status'] = 'missing'
    except OSError:
        journal['status'] = 'unreadable'
    usage = aggregate_usage(list(settled.values()))
    usage.update(totals=dict.fromkeys(METRICS), attempts=None, retry_attempts=None,
                 unknown_usage_attempts=None, attempts_lower_bound=len(reserved),
                 retry_attempts_lower_bound=sum(retry for _, _, retry in reserved.values()),
                 unsettled_attempts=len(reserved) - len(settled), journal=journal)
    return usage


class BudgetLedger:
    def __init__(self, config, model=None, output=None):
        validate_budget(config, model)
        if 'rate_card' in config and not model:
            raise ValueError('Budget ledger requires the actual model for a monetary cap')
        self.config = deepcopy(config)
        self._lock = threading.Lock()
        self._attempts = {}
        self._accounted_tokens = 0
        self._money = {k: Decimal(0) for k in MONEY if 'max_' + k + '_usd' in config}
        self.exhausted_reason = None
        self._output = Path(output) if output is not None else None

    def _event(self, event, **values):
        if self._output is not None:
            with (self._output / 'usage-attempts.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(dict(event=event, timestamp=datetime.now(timezone.utc).isoformat(),
                                             **values), allow_nan=False) + '\n')

    def _deny(self, reason):
        self.exhausted_reason = self.exhausted_reason or reason
        raise BudgetExhausted(self.exhausted_reason)

    def reserve(self, input_upper_bound, output_cap, attempt_id, *, retry=False):
        with self._lock:
            if self.exhausted_reason:
                self._deny(self.exhausted_reason)
            if (attempt_id in self._attempts or _count(input_upper_bound) is None or not input_upper_bound
                    or _count(output_cap) is None or not 0 < output_cap <= self.config['max_output_tokens']):
                raise ValueError('Invalid attempt reservation')
            total = input_upper_bound + output_cap
            if self._accounted_tokens + total > self.config['max_total_tokens']:
                self._deny('total_tokens')
            amounts = {}
            for key, accounted in self._money.items():
                card = self.config['rate_card']
                amounts[key] = sum(Decimal(str(card[f'{key}_usd_per_million_{side}_upper'])) * count
                                   for side, count in [('input',input_upper_bound), ('output',output_cap)]) / 1000000
                if accounted + amounts[key] > Decimal(str(self.config['max_' + key + '_usd'])):
                    self._deny(key + '_usd')
            self._event('reserved', attempt_id=attempt_id, retry=retry, input_upper_bound=input_upper_bound,
                        output_cap=output_cap, reserved_usd={k: float(v) for k, v in amounts.items()})
            self._attempts[attempt_id] = dict(input=input_upper_bound, output=output_cap, money=amounts,
                                              start=time.monotonic(), retry=retry, settled=False, usage={})
            self._accounted_tokens += total
            for key, value in amounts.items():
                self._money[key] += value

    def settle(self, attempt_id, usage, *, http_status=None):
        normalized = normalize_usage(usage)
        with self._lock:
            entry = self._attempts[attempt_id]
            if entry['settled']:
                raise ValueError('Attempt already settled')
            reserved = entry['input'] + entry['output']
            actual, overrun = settle_token_reservation(normalized, entry['input'], entry['output'])
            if overrun:
                self.exhausted_reason = 'token_reservation_exceeded'
            self._accounted_tokens += actual - reserved
            for key, value in entry['money'].items():
                amount = normalized[MONEY[key]]
                if amount is not None:
                    actual_money = Decimal(str(amount))
                    self._money[key] += actual_money - value
                    if actual_money > value:
                        self.exhausted_reason = key + '_reservation_exceeded'
            entry.update(settled=True, usage=normalized)
            self._event('settled', attempt_id=attempt_id, http_status=http_status, usage=normalized,
                        elapsed_seconds=round(time.monotonic() - entry['start'], 6), accounted_tokens=actual)

    def summary(self):
        with self._lock:
            usages = [a['usage'] for a in self._attempts.values()]
            return {'version': 'usage-summary-v1', 'policy': deepcopy(self.config),
                    'budget_sha256': fingerprint(self.config), 'attempts': len(usages),
                    'retry_attempts': sum(a['retry'] for a in self._attempts.values()),
                    'unknown_usage_attempts': sum(u.get('total_tokens') is None for u in usages),
                    'unsettled_attempts': sum(not a['settled'] for a in self._attempts.values()),
                    'accounted_tokens': self._accounted_tokens, 'exhausted_reason': self.exhausted_reason,
                    'accounted_usd': {k: float(v) for k, v in self._money.items()},
                    'attempts_file': 'usage-attempts.jsonl', **aggregate_usage(usages)}

    def persist_summary(self):
        if self._output is not None:
            summary = self.summary()
            path = self._output / 'usage-summary.json'
            tmp = path.with_suffix('.tmp')
            tmp.write_text(json.dumps(summary, indent=2, allow_nan=False) + '\n')
            tmp.replace(path)
