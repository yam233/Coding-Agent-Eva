"""Index observable OpenHands 1.64.1 events without assigning ability scores.

Structural consistency is necessary, not sufficient, evidence of trace completeness.
Native events remain the source of truth; this index excludes reasoning and output text.
"""

from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path


TRACE_ANALYSIS_REVISION = 'trace-evidence-v2-sdk-validation-rejections'

# Concrete event names exposed by the pinned SDK, plus its conversation error callback.
KNOWN_KINDS = {
    'ACPToolCallEvent', 'ActionEvent', 'AgentErrorEvent', 'CondensationSummaryEvent',
    'ConversationErrorEvent', 'ConversationStateUpdateEvent', 'HookExecutionEvent',
    'InterruptEvent', 'LLMCompletionLogEvent', 'MessageEditEvent', 'MessageEvent',
    'ObservationEvent', 'PauseEvent', 'ReactionEvent', 'SecurityAnalysisEvent',
    'StreamingDeltaEvent', 'SystemPromptEvent', 'TokenEvent',
}
ACTION_FIELDS = ('kind', 'command', 'path', 'is_input', 'reset', 'timeout', 'insert_line', 'view_range')
TOKEN_FIELDS = ('prompt_tokens', 'completion_tokens', 'cache_read_tokens', 'cache_write_tokens',
                'reasoning_tokens', 'context_window', 'per_turn_token')


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _action_summary(payload):
    result = {}
    for key in ACTION_FIELDS:
        value = payload.get(key)
        if value is None or isinstance(value, (str, bool)) or _number(value):
            if key in payload:
                result[key] = value
        elif key == 'view_range' and isinstance(value, list) and all(type(v) is int for v in value):
            result[key] = list(value)
    return result


def _usage_snapshot(value, event_id, line):
    if not isinstance(value, dict) or not isinstance(value.get('usage_to_metrics'), dict):
        raise ValueError('stats has no usage_to_metrics mapping')
    result = {}
    for name, metric in value['usage_to_metrics'].items():
        if not isinstance(name, str) or not isinstance(metric, dict):
            raise ValueError('invalid stats metric')
        record = {'event_id': event_id, 'line': line}
        if isinstance(metric.get('model_name'), str):
            record['model_name'] = metric['model_name']
        if _number(metric.get('accumulated_cost')):
            record['accumulated_cost'] = metric['accumulated_cost']
        tokens = metric.get('accumulated_token_usage', {})
        if not isinstance(tokens, dict):
            raise ValueError('invalid accumulated_token_usage')
        record['accumulated_token_usage'] = {k: tokens[k] for k in TOKEN_FIELDS if _number(tokens.get(k))}
        result[name] = record
    return result


def _is_parameter_validation_error(event, tool_name):
    classification, message = event.get('classification'), event.get('error')
    if (not isinstance(classification, dict) or classification.get('kind') != 'agent_action'
            or not isinstance(message, str)):
        return False
    prefix = f"Error validating tool '{tool_name}': "
    if not message.startswith(prefix):
        return False
    detail = message[len(prefix):]
    suffix = '. Arguments: unparseable JSON'
    if detail.endswith(suffix):
        return bool(detail[:-len(suffix)].strip())
    explanation, separator, parameters = detail.rpartition('. Parameters provided: ')
    return bool(separator and explanation.strip() and parameters.startswith('[') and parameters.endswith(']'))


def analyze_trace(events: list[dict], expected_counts: dict | None = None) -> dict:
    if not isinstance(events, list) or any(not isinstance(e, dict) for e in events):
        raise ValueError('Trace must be a list of event objects')
    issues, event_index, actions, observations = [], {}, {}, []
    null_actions, validation_error_actions = set(), set()
    agent_errors, action_error_ids = [], defaultdict(list)
    counts, command_ids = Counter(), defaultdict(list)
    signals = {key: [] for key in ('nonzero_terminal_exits', 'tool_reported_errors',
                                  'timeout_observations', 'repeated_commands', 'external_output_references')}
    latest_usage, statuses, errors = {}, [], []
    if not events:
        issues.append('empty_trace')
    for line, event in enumerate(events, 1):
        event_id, kind = event.get('id'), event.get('kind')
        if isinstance(kind, str):
            counts[kind] += 1
        if not isinstance(kind, str) or kind not in KNOWN_KINDS:
            issues.append(f'invalid_event_kind:line={line}')
        if not isinstance(event_id, str) or not event_id.strip():
            issues.append(f'missing_event_id:line={line}')
            continue
        if event_id in event_index:
            issues.append(f'duplicate_event_id:{event_id}:line={line}')
            continue
        indexed = {'line': line, 'kind': kind if isinstance(kind, str) else None,
                   'source': event.get('source') if isinstance(event.get('source'), str) else None}
        event_index[event_id] = indexed
        if kind in ('ActionEvent', 'ObservationEvent', 'AgentErrorEvent'):
            for key in ('tool_name', 'tool_call_id'):
                value = event.get(key)
                indexed[key] = value if isinstance(value, str) else None
                if not isinstance(value, str) or not value:
                    issues.append(f'missing_{key}:{event_id}')
        if kind == 'ActionEvent':
            payload = event.get('action')
            if not isinstance(payload, dict):
                if 'action' in event and payload is None:
                    null_actions.add(event_id)
                else:
                    issues.append(f'invalid_action_payload:{event_id}')
                payload = {}
            summary = _action_summary(payload)
            indexed['action_summary'] = summary
            actions[event_id] = {'action_id': event_id, 'action_line': line,
                                 'tool_name': indexed['tool_name'], 'tool_call_id': indexed['tool_call_id'],
                                 'action_summary': summary, 'observation_ids': [], 'observation_lines': [],
                                 'observation_results': []}
            command = summary.get('command')
            if indexed['tool_name'] == 'terminal' and isinstance(command, str) and command.strip():
                command_ids[command].append(event_id)
        elif kind == 'ObservationEvent':
            action_id = event.get('action_id')
            indexed['action_id'] = action_id if isinstance(action_id, str) else None
            payload = event.get('observation')
            if not isinstance(payload, dict):
                issues.append(f'invalid_observation_payload:{event_id}')
                payload = {}
            metadata = payload.get('metadata') if isinstance(payload.get('metadata'), dict) else {}
            direct_exit, meta_exit = payload.get('exit_code'), metadata.get('exit_code')
            if direct_exit is not None and meta_exit is not None and direct_exit != meta_exit:
                issues.append(f'conflicting_exit_code:{event_id}')
            exit_code = direct_exit if direct_exit is not None else meta_exit
            if exit_code is not None and type(exit_code) is not int:
                issues.append(f'invalid_exit_code:{event_id}')
                exit_code = None
            summary = {'kind': payload.get('kind') if isinstance(payload.get('kind'), str) else None,
                       'exit_code': exit_code,
                       'is_error': payload.get('is_error') if type(payload.get('is_error')) is bool else None,
                       'timeout': payload.get('timeout') if type(payload.get('timeout')) is bool else None}
            indexed['observation_summary'] = summary
            fact = {'event_id': event_id, 'line': line, 'action_id': indexed['action_id']}
            observations.append((event_id, indexed, summary))
            if indexed['tool_name'] == 'terminal' and exit_code is not None and exit_code != 0:
                signals['nonzero_terminal_exits'].append({**fact, 'exit_code': exit_code})
            if summary['is_error'] is True:
                signals['tool_reported_errors'].append(dict(fact))
            if summary['timeout'] is True:
                signals['timeout_observations'].append(dict(fact))
            output_path = payload.get('full_output_save_dir')
            if isinstance(output_path, str) and output_path:
                signals['external_output_references'].append({**fact, 'path': output_path})
        elif kind == 'ConversationStateUpdateEvent':
            key = event.get('key')
            if key == 'stats':
                try:
                    latest_usage = _usage_snapshot(event.get('value'), event_id, line)
                except ValueError:
                    latest_usage = {}
                    issues.append(f'invalid_stats:{event_id}')
            elif key == 'execution_status':
                value = event.get('value')
                if not isinstance(value, str):
                    issues.append(f'invalid_execution_status:{event_id}')
                else:
                    statuses.append({'event_id': event_id, 'line': line, 'value': value})
        elif kind in ('ConversationErrorEvent', 'AgentErrorEvent'):
            error = {'event_id': event_id, 'line': line, 'kind': kind}
            if isinstance(event.get('code'), str):
                error['code'] = event['code']
            classification = event.get('classification')
            if isinstance(classification, dict) and isinstance(classification.get('kind'), str):
                error['classification_kind'] = classification['kind']
            if kind == 'AgentErrorEvent':
                parent_id = event.get('parent_id')
                indexed['parent_id'] = parent_id if isinstance(parent_id, str) else None
                error.update({key: indexed[key] for key in ('parent_id', 'tool_name', 'tool_call_id')})
                agent_errors.append((event_id, indexed, event))
            errors.append(error)
    for event_id, indexed, summary in observations:
        action_id = indexed['action_id']
        if not action_id or action_id not in actions:
            issues.append(f'orphan_observation:{event_id}')
            continue
        pair = actions[action_id]
        if indexed['line'] <= pair['action_line']:
            issues.append(f'observation_precedes_action:{event_id}')
        for field in ('tool_name', 'tool_call_id'):
            if indexed[field] != pair[field]:
                issues.append(f'{field}_mismatch:{event_id}')
        pair['observation_ids'].append(event_id)
        pair['observation_lines'].append(indexed['line'])
        pair['observation_results'].append({'event_id': event_id, 'line': indexed['line'], **summary})
    for event_id, indexed, event in agent_errors:
        action_id = indexed['parent_id']
        if not action_id or action_id not in actions:
            issues.append(f'orphan_agent_error:{event_id}')
            continue
        pair = actions[action_id]
        action_error_ids[action_id].append(event_id)
        valid_binding = True
        if indexed['line'] <= pair['action_line']:
            issues.append(f'agent_error_precedes_action:{event_id}')
            valid_binding = False
        if indexed['source'] != 'agent' or event_index[action_id]['source'] != 'agent':
            issues.append(f'agent_error_source_mismatch:{event_id}')
            valid_binding = False
        for field in ('tool_name', 'tool_call_id'):
            value = indexed[field]
            if not isinstance(value, str) or not value.strip() or value != pair[field]:
                issues.append(f'agent_error_{field}_mismatch:{event_id}')
                valid_binding = False
        if action_id not in null_actions or not _is_parameter_validation_error(event, pair['tool_name']):
            issues.append(f'invalid_agent_error_terminal:{event_id}')
        elif valid_binding:
            validation_error_actions.add(action_id)
    for action_id, pair in actions.items():
        error_ids = action_error_ids[action_id]
        if len(error_ids) > 1:
            issues.append(f'duplicate_agent_errors:{action_id}')
        if error_ids and pair['observation_ids']:
            issues.append(f'conflicting_action_terminals:{action_id}')
        rejected_parameters = (action_id in validation_error_actions and len(error_ids) == 1
                               and not pair['observation_ids'])
        if action_id in null_actions and not rejected_parameters:
            issues.append(f'invalid_action_payload:{action_id}')
        if not pair['observation_ids'] and not rejected_parameters:
            issues.append(f'unmatched_action:{action_id}')
        elif len(pair['observation_ids']) > 1:
            issues.append(f'duplicate_observations:{action_id}')
    for command, ids in command_ids.items():
        if len(ids) >= 3:
            signals['repeated_commands'].append({'command': command, 'action_ids': ids,
                                                 'count': len(ids), 'candidate_only': True,
                                                 'meaning': 'Exact repeated terminal commands; not proof of a loop'})
    if expected_counts is not None:
        if (not isinstance(expected_counts, dict)
                or any(not isinstance(k, str) or type(v) is not int or v < 0 for k, v in expected_counts.items())):
            raise ValueError('expected_counts must contain nonnegative integer event counts')
        for kind in sorted(set(expected_counts) | set(counts)):
            if expected_counts.get(kind, 0) != counts.get(kind, 0):
                issues.append(f'event_count_mismatch:{kind}:expected={expected_counts.get(kind, 0)}:actual={counts.get(kind, 0)}')
    return {'analysis_revision': TRACE_ANALYSIS_REVISION, 'counts': dict(counts), 'event_index': event_index,
            'action_observation_pairs': list(actions.values()),
            'integrity': {'structurally_valid': not issues, 'issues': issues},
            'signals': signals, 'latest_usage': latest_usage,
            'execution_status': statuses, 'conversation_errors': errors}


def _strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON object key: {key}')
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f'Nonstandard JSON numeric constant: {value}')


def load_trace(path, expected_counts=None):
    raw = Path(path).read_bytes()
    try:
        text = raw.decode('utf-8')
    except UnicodeError as exc:
        raise ValueError('Trace must be UTF-8 JSONL') from exc
    events = []
    for line, content in enumerate(text.splitlines(), 1):
        try:
            event = json.loads(content, object_pairs_hook=_strict_object, parse_constant=_invalid_constant)
        except ValueError as exc:
            raise ValueError(f'Invalid trace JSON on line {line}') from exc
        if not isinstance(event, dict):
            raise ValueError(f'Trace line {line} must be an object')
        events.append(event)
    result = analyze_trace(events, expected_counts)
    result['sha256'] = hashlib.sha256(raw).hexdigest()
    return result
