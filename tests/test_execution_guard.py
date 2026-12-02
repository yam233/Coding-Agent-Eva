"""基于观察到的工具语义而非模型判断；不调用 Docker 或网络。"""
import importlib
import unittest


def action(key, command, **args):
    return {'kind': 'ActionEvent', 'id': key, 'tool_name': 'terminal',
            'action': {'command': command, 'is_input': False, **args}}


def observation(key, code, **args):
    return {'kind': 'ObservationEvent', 'id': 'o-' + key, 'action_id': key,
            'tool_name': 'terminal', 'observation': {'exit_code': code, **args}}


class ExecutionGuardTests(unittest.TestCase):
    def guard(self):
        module = importlib.import_module('harness.runtime.execution_guard')
        return module.ExecutionGuard()

    def test_reissuing_unfinished_command_latches_stop_with_event_evidence(self):
        guard = self.guard()
        guard.observe(action('a1', 'python tests.py'))
        guard.observe(observation('a1', -1))
        guard.observe(action('a2', 'python tests.py', timeout=240))
        self.assertEqual(guard.violation['reason'], 'RepeatedUnfinishedCommand')
        self.assertEqual(guard.violation['event_ids'], ['a1', 'o-a1', 'a2'])
        guard.observe(observation('a2', 0))
        self.assertEqual(guard.violation['reason'], 'RepeatedUnfinishedCommand')

    def test_waiting_and_input_are_not_restarting_a_command(self):
        for command, args in [('', {}), ('answer', {'is_input': True}), ('C-c', {})]:
            with self.subTest(command=command):
                guard = self.guard()
                guard.observe(action('a1', 'python tests.py'))
                guard.observe(observation('a1', -1))
                guard.observe(action('wait', command, **args))
                guard.observe(observation('wait', 0))
                guard.observe(action('a2', 'python tests.py'))
                self.assertIsNone(guard.violation)

    def test_two_identical_failed_attempts_signal_stop_on_third_action(self):
        guard = self.guard()
        for key in ('a1', 'a2'):
            guard.observe(action(key, 'pytest missing.py'))
            self.assertIsNone(guard.violation)
            guard.observe(observation(key, 2))
        guard.observe(action('a3', 'pytest missing.py'))
        self.assertEqual(guard.violation['reason'], 'RepeatedFailedCommand')
        self.assertEqual(guard.violation['failed_attempts'], 2)

    def test_successful_reruns_and_intervening_edits_do_not_trigger(self):
        for intervening in (action('fix', "python -c 'fix()'"),
                {'kind': 'ActionEvent', 'id': 'edit', 'tool_name': 'file_editor',
                 'action': {'command': 'str_replace', 'path': '/testbed/code.py'}}):
            guard = self.guard()
            for key in ('a1', 'a2'):
                guard.observe(action(key, 'pytest tests.py'))
                guard.observe(observation(key, 1))
            guard.observe(intervening)
            guard.observe(action('a3', 'pytest tests.py'))
            guard.observe(observation('a3', 0))
            guard.observe(action('a4', 'pytest tests.py'))
            self.assertIsNone(guard.violation)

    def test_duplicate_delivery_does_not_count_as_a_second_action(self):
        guard = self.guard()
        first = action('a1', 'pytest')
        guard.observe(first)
        guard.observe(observation('a1', -1))
        guard.observe(first)
        self.assertIsNone(guard.violation)

    def test_validation_rejection_preserves_pending_command_monitoring(self):
        for tool in ('terminal', 'file_editor'):
            with self.subTest(tool=tool):
                guard = self.guard()
                guard.observe(action('running', 'pytest tests.py'))
                guard.observe(observation('running', -1))
                guard.observe({'kind': 'ActionEvent', 'id': 'rejected',
                               'tool_name': tool, 'action': None})
                guard.observe({'kind': 'AgentErrorEvent', 'id': 'rejection-error',
                               'parent_id': 'rejected', 'tool_name': tool})
                self.assertIsNone(guard.violation)
                guard.observe(action('again', 'pytest tests.py'))
                self.assertEqual(guard.violation['reason'], 'RepeatedUnfinishedCommand')
                self.assertEqual(guard.violation['event_ids'], ['running', 'o-running', 'again'])
