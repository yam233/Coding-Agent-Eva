import importlib
import importlib.util
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest


def action(number, command='python -m unittest'):
    return {'kind': 'ActionEvent', 'id': f'a{number}', 'source': 'agent',
            'tool_name': 'terminal', 'tool_call_id': f'call{number}',
            'action': {'kind': 'TerminalAction', 'command': command, 'is_input': False},
            'thought': 'PRIVATE_THOUGHT', 'reasoning_content': 'PRIVATE_REASONING',
            'thinking_blocks': [{'text': 'PRIVATE_BLOCK'}]}


def observation(number, exit_code=0):
    return {'kind': 'ObservationEvent', 'id': f'o{number}', 'source': 'environment',
            'tool_name': 'terminal', 'tool_call_id': f'call{number}', 'action_id': f'a{number}',
            'observation': {'kind': 'TerminalObservation', 'exit_code': exit_code,
                            'is_error': False, 'timeout': False,
                            'content': [{'type': 'text', 'text': 'FULL_TOOL_OUTPUT'}]}}


def validation_rejection():
    error = "Error validating tool 'terminal': Unterminated string. Arguments: unparseable JSON"
    act = action(1)
    act['action'] = None
    act['tool_call'] = {'id': 'call1', 'name': 'terminal', 'arguments': json.dumps({
        '_openhands_malformed_tool_call': True, 'error': error})}
    rejected = {'id': 'e1', 'kind': 'AgentErrorEvent', 'source': 'agent', 'parent_id': 'a1',
                'tool_name': 'terminal', 'tool_call_id': 'call1', 'error': error,
                'classification': {'kind': 'agent_action', 'retryable': True, 'user_action': 'retry'},
                'validation_errors': None}
    return act, rejected


class TraceEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.common.trace_evidence'))
        self.api = importlib.import_module('harness.common.trace_evidence')

    def test_native_pair_index_preserves_lines_and_excludes_private_reasoning(self):
        rows = [{'id': 'user', 'kind': 'MessageEvent', 'source': 'user',
                 'llm_message': {'role': 'user', 'content': 'TASK_CONTENT'}},
                action(1), observation(1)]
        result = self.api.analyze_trace(rows, {'MessageEvent': 1, 'ActionEvent': 1, 'ObservationEvent': 1})
        self.assertTrue(result['integrity']['structurally_valid'])
        self.assertEqual(result['counts']['ActionEvent'], 1)
        self.assertEqual(result['event_index']['a1']['line'], 2)
        self.assertEqual(result['event_index']['o1']['action_id'], 'a1')
        pair = result['action_observation_pairs'][0]
        self.assertEqual(pair['observation_ids'], ['o1'])
        self.assertEqual(pair['observation_lines'], [3])
        self.assertEqual(pair['observation_results'][0]['exit_code'], 0)
        text = json.dumps(result)
        for hidden in ('PRIVATE_THOUGHT', 'PRIVATE_REASONING', 'PRIVATE_BLOCK', 'FULL_TOOL_OUTPUT', 'TASK_CONTENT'):
            self.assertNotIn(hidden, text)
        self.assertEqual(rows[1]['thought'], 'PRIVATE_THOUGHT')

    def test_duplicate_missing_ids_and_invalid_event_kind_are_not_silent(self):
        scenarios = [[], [action(1), action(1)], [{'kind': 'MessageEvent'}],
                     [{'id': 'm1', 'kind': []}], [{'id': 'm1', 'kind': 'mystery'}]]
        for rows in scenarios:
            with self.subTest(rows=rows):
                result = self.api.analyze_trace(rows)
                self.assertFalse(result['integrity']['structurally_valid'])
                self.assertTrue(result['integrity']['issues'])

    def test_orphan_unmatched_duplicate_and_misordered_observations(self):
        second = observation(1)
        second['id'] = 'second-observation'
        for rows in ([observation(1)], [action(1)], [action(1), observation(1), second],
                     [observation(1), action(1)]):
            with self.subTest(rows=rows):
                result = self.api.analyze_trace(rows)
                self.assertFalse(result['integrity']['structurally_valid'])

    def test_call_and_tool_mismatches_and_expected_counts_are_checked(self):
        for field, value in [('tool_call_id', 'wrong'), ('tool_name', 'file_editor'), ('action_id', None)]:
            obs = observation(1)
            obs[field] = value
            with self.subTest(field=field):
                self.assertFalse(self.api.analyze_trace([action(1), obs])['integrity']['structurally_valid'])
        self.assertFalse(self.api.analyze_trace([action(1), observation(1)],
                                              {'ActionEvent': 2, 'ObservationEvent': 1})['integrity']['structurally_valid'])

    def test_last_usage_snapshot_is_not_sum_and_never_infers_free_usage(self):
        def stats(index, prompt, cost):
            return {'id': f's{index}', 'kind': 'ConversationStateUpdateEvent', 'source': 'agent',
                    'key': 'stats', 'value': {'usage_to_metrics': {'default': {
                        'model_name': 'test-model', 'accumulated_cost': cost,
                        'accumulated_token_usage': {'prompt_tokens': prompt, 'completion_tokens': 7,
                                                     'reasoning_tokens': 2}}}}}
        result = self.api.analyze_trace([stats(1, 100, 0), stats(2, 160, 0)])
        usage = result['latest_usage']['default']
        self.assertEqual(usage['accumulated_token_usage']['prompt_tokens'], 160)
        self.assertEqual(usage['accumulated_token_usage']['completion_tokens'], 7)
        self.assertEqual(usage['event_id'], 's2')
        self.assertEqual(usage['accumulated_cost'], 0)
        self.assertNotIn('actual_cost', usage)

    def test_nonzero_exit_and_repeats_are_observations_not_tool_errors_or_loops(self):
        rows = []
        for i in range(3):
            rows += [action(i), observation(i, 1)]
        result = self.api.analyze_trace(rows)
        self.assertTrue(result['integrity']['structurally_valid'])
        signals = result['signals']
        self.assertEqual(len(signals['nonzero_terminal_exits']), 3)
        self.assertEqual(signals['tool_reported_errors'], [])
        self.assertEqual(signals['repeated_commands'][0]['count'], 3)
        self.assertTrue(signals['repeated_commands'][0]['candidate_only'])
        self.assertNotIn('failure_attributions', result)
        self.assertNotIn('scores', result)

    def test_structured_error_timeout_and_output_references_are_separate(self):
        obs = observation(1, None)
        obs['observation'].update(is_error=True, timeout=True,
                                  metadata={'exit_code': 124}, full_output_save_dir='/workspace/observations/1')
        result = self.api.analyze_trace([action(1), obs])
        signals = result['signals']
        self.assertEqual(signals['nonzero_terminal_exits'][0]['exit_code'], 124)
        self.assertEqual(signals['tool_reported_errors'][0]['event_id'], 'o1')
        self.assertEqual(signals['timeout_observations'][0]['event_id'], 'o1')
        self.assertEqual(signals['external_output_references'][0]['path'], '/workspace/observations/1')
        self.assertNotIn('truncated', signals)

    def test_conflicting_exit_codes_and_missing_tool_fields_invalidate_integrity(self):
        obs = observation(1, 0)
        obs['observation']['metadata'] = {'exit_code': 1}
        self.assertFalse(self.api.analyze_trace([action(1), obs])['integrity']['structurally_valid'])
        act = action(1)
        del act['tool_call_id']
        self.assertFalse(self.api.analyze_trace([act, observation(1)])['integrity']['structurally_valid'])

    def test_state_and_conversation_errors_preserve_only_observable_status(self):
        rows = [
            {'id': 's1', 'kind': 'ConversationStateUpdateEvent', 'key': 'execution_status', 'value': 'error'},
            {'id': 'e1', 'kind': 'ConversationErrorEvent', 'code': 'MaxIterationsReached',
             'classification': {'kind': 'agent_action'}, 'reasoning_content': 'PRIVATE_ERROR_REASONING'},
        ]
        result = self.api.analyze_trace(rows)
        self.assertEqual(result['execution_status'][0]['value'], 'error')
        self.assertEqual(result['conversation_errors'][0]['code'], 'MaxIterationsReached')
        self.assertEqual(result['conversation_errors'][0]['classification_kind'], 'agent_action')
        self.assertNotIn('PRIVATE_ERROR_REASONING', json.dumps(result))

    def test_sdk_parameter_rejection_is_terminal_without_fabricating_an_observation(self):
        for error in ("Error validating tool 'terminal': Unterminated string. Arguments: unparseable JSON",
                      "Error validating tool 'terminal': command is required. Parameters provided: ['timeout']"):
            with self.subTest(error=error):
                act, rejected = validation_rejection()
                rejected['error'] = error
                if 'Parameters provided:' in error:
                    act['tool_call']['arguments'] = '{"timeout": 30}'
                    rejected['validation_errors'] = [{'type': 'missing', 'loc': ['command']}]
                before = deepcopy([act, rejected])
                result = self.api.analyze_trace([act, rejected], {'ActionEvent': 1, 'AgentErrorEvent': 1})
                self.assertTrue(result['integrity']['structurally_valid'], result['integrity']['issues'])
                self.assertEqual(result['counts'].get('ObservationEvent', 0), 0)
                pair = result['action_observation_pairs'][0]
                for field in ('observation_ids', 'observation_lines', 'observation_results'):
                    self.assertEqual(pair[field], [])
                error_fact = result['conversation_errors'][0]
                self.assertEqual(error_fact['event_id'], 'e1')
                self.assertEqual(error_fact['parent_id'], 'a1')
                self.assertEqual(error_fact['tool_name'], 'terminal')
                self.assertEqual(error_fact['tool_call_id'], 'call1')
                self.assertEqual(error_fact['classification_kind'], 'agent_action')
                self.assertEqual([act, rejected], before)
                self.assertNotIn('PRIVATE_REASONING', json.dumps(result))

    def test_parameter_rejection_requires_exact_identity_source_order_and_validation_evidence(self):
        changes = [('parent_id', None), ('parent_id', 'unknown-action'), ('parent_id', 'e1'),
                   ('tool_name', ''), ('tool_name', None), ('tool_name', 'file_editor'),
                   ('tool_call_id', ''), ('tool_call_id', None), ('tool_call_id', 'other-call'),
                   ('source', None), ('source', 'environment'),
                   ('classification', None), ('classification', {'kind': 'unknown'}),
                   ('classification', {'kind': 'internal'}), ('error', None), ('error', ''),
                   ('error', "Tool 'terminal' not found. Available: []"),
                   ('error', 'Unexpected runtime failure'),
                   ('error', "Error validating tool 'file_editor': bad args. Arguments: unparseable JSON")]
        for field, value in changes:
            with self.subTest(field=field, value=value):
                act, rejected = validation_rejection()
                rejected[field] = value
                self.assertFalse(self.api.analyze_trace([act, rejected])['integrity']['structurally_valid'])
        for source in (None, 'environment', 'user'):
            with self.subTest(action_source=source):
                act, rejected = validation_rejection()
                act['source'] = source
                self.assertFalse(self.api.analyze_trace([act, rejected])['integrity']['structurally_valid'])
        act, rejected = validation_rejection()
        for rows in ([act], [rejected], [rejected, act]):
            with self.subTest(order=[e['id'] for e in rows]):
                self.assertFalse(self.api.analyze_trace(rows)['integrity']['structurally_valid'])

    def test_validation_rejection_does_not_relax_other_payloads_or_allow_conflicting_terminals(self):
        for payload in ({'kind': 'TerminalAction', 'command': 'pytest'}, [], '', False, 0):
            with self.subTest(payload=payload):
                act, rejected = validation_rejection()
                act['action'] = payload
                self.assertFalse(self.api.analyze_trace([act, rejected])['integrity']['structurally_valid'])
        act, rejected = validation_rejection()
        del act['action']
        self.assertFalse(self.api.analyze_trace([act, rejected])['integrity']['structurally_valid'])
        act, rejected = validation_rejection()
        other_error = dict(rejected, id='e2')
        for rows in ([act, rejected, other_error], [act, rejected, rejected],
                     [act, observation(1), rejected], [act, rejected, observation(1)],
                     [action(1), observation(1), rejected]):
            with self.subTest(kinds=[e['kind'] for e in rows], ids=[e['id'] for e in rows]):
                self.assertFalse(self.api.analyze_trace(rows)['integrity']['structurally_valid'])

    def test_strict_jsonl_reads_hash_and_rejects_corrupt_or_ambiguous_input(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'events.jsonl'
            path.write_text(json.dumps(action(1)) + '\n' + json.dumps(observation(1)) + '\n')
            result = self.api.load_trace(path)
            self.assertEqual(len(result['sha256']), 64)
            self.assertTrue(result['integrity']['structurally_valid'])
            for malformed in (b'[]\n', b'{}\n\n{}\n', b'not json\n', b'\xff',
                              b'{"id":"x","id":"y","kind":"MessageEvent"}\n',
                              b'{"id":"x","kind":"MessageEvent","number":NaN}\n'):
                with self.subTest(malformed=malformed):
                    path.write_bytes(malformed)
                    with self.assertRaises(ValueError):
                        self.api.load_trace(path)


if __name__ == '__main__':
    unittest.main()
