"""仅验证运行器边界；测试绝不调用模型或 Docker。"""
import copy
from contextlib import ExitStack, contextmanager
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import signal
import subprocess
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

from harness.common.paths import ROOT
from harness.datasets.prepare_gold import read_candidates


def config():
    value = json.loads((ROOT / 'config/swebench-smoke.json').read_text())
    value.update(derived_dataset='data/processed/gold-candidate-v1',
                 instance_id=read_candidates()[0][0]['instance_id'])
    return value


def events():
    return [
        {'id': 'a1', 'kind': 'ActionEvent', 'source': 'agent', 'tool_name': 'terminal', 'tool_call_id': 'c1',
         'action': {'kind': 'TerminalAction', 'command': 'pytest'}},
        {'id': 'o1', 'kind': 'ObservationEvent', 'source': 'environment', 'action_id': 'a1',
         'tool_name': 'terminal', 'tool_call_id': 'c1', 'observation': {'kind': 'TerminalObservation',
         'exit_code': 1, 'is_error': False, 'content': [{'type': 'text', 'text': 'failure'}]}},
        {'id': 'e1', 'kind': 'ConversationErrorEvent', 'source': 'environment', 'code': 'MaxIterationsReached'},
    ]


class RunGoldTaskTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.runtime.run_gold_task'))
        self.api = importlib.import_module('harness.runtime.run_gold_task')

    def test_bounded_runner_cannot_drop_transport_budget_or_raise_output_limit(self):
        from harness import batch_run
        policy, _ = batch_run.load_execution_policy(ROOT / 'config/execution-budget-v1.json')
        cfg = batch_run.apply_execution_policy(config(), policy)
        for change in ({'model_transport':None}, {'resource_budget':None}, {'max_output_tokens':8192},
                       {'agent_timeout_seconds':301}, {'max_iterations':61}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as td:
                path = Path(td) / 'config.json'
                path.write_text(json.dumps(dict(cfg, **change)))
                with self.assertRaises(ValueError):
                    self.api.load_task(path, Path(td) / 'run')

    def test_coordinator_bound_hash_rejects_config_with_removed_limits(self):
        from harness import batch_run
        policy, _ = batch_run.load_execution_policy(ROOT / 'config/execution-budget-v1.json')
        legacy = config()
        expected = self.api.sha(json.dumps(batch_run.apply_execution_policy(legacy, policy)).encode())
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'config.json'
            path.write_text(json.dumps(legacy))
            with self.assertRaisesRegex(ValueError, '协调进程'):
                self.api.load_task(path, Path(td) / 'run', expected_sha256=expected)

    def test_interrupted_final_record_publication_exposes_only_complete_json(self):
        with tempfile.TemporaryDirectory() as td:
            final = Path(td) / 'run.json'
            def interrupt_write(path, _value):
                path.write_text('{"run_id":')
                self.assertFalse(final.exists())
                raise OSError('simulated interruption')
            with patch.object(self.api, 'dump', side_effect=interrupt_write), self.assertRaises(OSError):
                self.api.atomic_dump(final, {'run_id':'example'})
            self.assertFalse(final.exists())
            self.api.atomic_dump(final, {'run_id':'example'})
            self.assertEqual(json.loads(final.read_text()), {'run_id':'example'})

    def test_load_only_selected_immutable_four_field_input(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); path = root / 'cfg.json'; path.write_text(json.dumps(config()))
            cfg, row, manifest, sources = self.api.load_task(path, root / 'run')
            self.assertEqual(set(row), {'instance_id', 'repo', 'base_commit', 'problem_statement'})
            self.assertEqual(manifest['num_rows'], 30)
            self.assertIn(str(path.resolve()), sources)
            self.assertEqual(cfg['temperature'], 0)
            self.assertFalse((root / 'run').exists())

    def test_rejects_changed_dataset_unselected_task_or_unpinned_image(self):
        for key, value in [('derived_dataset', 'data/processed/smoke-v1'),
                           ('instance_id', 'not-selected'), ('official_image', 'swebench/task:latest'),
                           ('max_iterations', True), ('temperature', 1)]:
            with self.subTest(key=key), tempfile.TemporaryDirectory() as td:
                root = Path(td); cfg = config(); cfg[key] = value
                path = root / 'cfg.json'; path.write_text(json.dumps(cfg))
                with self.assertRaises(ValueError):
                    self.api.load_task(path, root / 'run')

    def recipe_task(self, root):
        from harness.batch_run import task_config
        legacy = config()
        cfg = task_config({'instance_id': legacy['instance_id'], 'pinned_ref': legacy['official_image']})
        path = root / 'task-config.json'
        path.write_text(json.dumps(cfg))
        return path, cfg

    def test_recipe_task_requires_matching_preparation_record_and_actual_image_id(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path, config = self.recipe_task(root)
            output = root / 'run'
            with self.assertRaisesRegex(ValueError, '准备记录'):
                self.api.load_task(path, output)
            image_id = 'sha256:' + 'e' * 64
            prepared = root / 'images.json'
            images = {'pinned_ref': config['official_image'], 'agent_image_tag': config['agent_image_tag'],
                      'build_recipe': config['agent_build_recipe'], 'agent': {'Id': image_id}}
            prepared.write_text(json.dumps(images))
            cfg, _, _, sources = self.api.load_task(path, output)
            self.assertEqual(cfg['agent_image_id'], image_id)
            self.assertIn(str(prepared.resolve()), sources)
            prepared.write_text(json.dumps(dict(images, build_recipe={'sha256': 'wrong'})))
            with self.assertRaisesRegex(ValueError, '准备记录'):
                self.api.load_task(path, output)

    def test_retagged_or_wrongly_labelled_image_is_rejected_before_credentials(self):
        for swapped_id, wrong_label in [(True, False), (False, True)]:
            with self.subTest(swapped_id=swapped_id), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                path, cfg = self.recipe_task(root)
                image_id = 'sha256:' + 'e' * 64
                (root / 'images.json').write_text(json.dumps({
                    'pinned_ref': cfg['official_image'], 'agent_image_tag': cfg['agent_image_tag'],
                    'build_recipe': cfg.get('agent_build_recipe'), 'agent': {'Id': image_id}}))
                official = {'Id': 'sha256:' + 'f' * 64, 'Architecture': 'amd64', 'Os': 'linux',
                            'RootFS': {'Layers': ['base-layer']},
                            'Descriptor': {'digest': cfg['official_image'].rsplit('@', 1)[-1]}}
                recipe = cfg.get('agent_build_recipe', {'sha256': 'expected'})
                agent = dict(official, Id='sha256:' + 'd' * 64 if swapped_id else image_id,
                             Config={'Labels': {
                                 'org.coding-agent-eval.build-recipe-sha256': 'wrong' if wrong_label else recipe['sha256'],
                                 'org.coding-agent-eval.apt-mirror': ''}})
                with patch.object(self.api.subprocess, 'check_output', side_effect=[
                        json.dumps([agent]), json.dumps([official])]), \
                        patch.object(self.api, 'read_api_key', side_effect=AssertionError('Image must be verified first')) as credentials:
                    result = self.api.execute(path, root / 'run')
                self.assertEqual(result['status'], 'failed')
                self.assertIn('Agent 镜像', result['error']['message'])
                credentials.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec('openhands'), 'Requires pinned .venv-openhands SDK')
    def test_unreadable_terminal_receipts_still_verify_cleanup_and_publish_failed_run(self):
        from harness import batch_run
        from harness.runtime.model_relay import ModelRelay
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            stack.callback(logging.disable, logging.root.manager.disable)
            root, cid = Path(temp).resolve(), 'c'*64
            output = root/'run'
            path, cfg = self.recipe_task(root)
            policy, _ = batch_run.load_execution_policy(ROOT/'config/execution-budget-v1.json')
            cfg = batch_run.apply_execution_policy(cfg,policy)
            path.write_text(json.dumps(cfg))
            image_id = 'sha256:'+'f'*64
            (root/'images.json').write_text(json.dumps({'pinned_ref':cfg['official_image'],
                'agent_image_tag':cfg['agent_image_tag'],'build_recipe':cfg['agent_build_recipe'],
                'agent':{'Id':image_id}}))
            official = {'Id':image_id,'Architecture':'amd64','Os':'linux','Created':'test',
                'Descriptor':{'digest':cfg['official_image'].rsplit('@',1)[1]},'RootFS':{'Layers':['base']}}
            stack.enter_context(patch.object(self.api.subprocess,'check_output',return_value=json.dumps([official])))
            stack.enter_context(patch.object(self.api,'verify_recipe_agent'))
            stack.enter_context(patch.object(self.api,'read_api_key',return_value='fixture-key'))
            stack.enter_context(patch.object(self.api,'check_ready',return_value={}))
            stack.enter_context(patch.object(self.api,'archive_source',return_value=self.api.source_manifest()))
            fake_relay = stack.enter_context(patch('harness.runtime.model_relay.ModelRelay',autospec=ModelRelay)).return_value
            fake_relay.base_url = 'http://host.docker.internal:1/v1'
            fake_relay.token = 'fixture-relay'
            fake_relay.ledger = None
            fake_relay.summary.return_value = {}
            fake_relay.probe_connection.return_value = {}
            workspace = Mock()
            workspace.get_server_info.return_value = dict.fromkeys(
                ('version','sdk_version','tools_version','workspace_version'),'1.64.1')
            workspace.execute_command.return_value = SimpleNamespace(exit_code=0,stdout='',stderr='')

            @contextmanager
            def manager(image,url,policy,report):
                report.update(container_id=cid,terminal_network={'agent_base_url':url})
                (output/'terminal-views.jsonl').touch()
                yield workspace
            stack.enter_context(patch.object(self.api,'isolated_workspace',manager))
            conversation = stack.enter_context(patch.object(self.api,'create_conversation')).return_value
            conversation.state.execution_status.value = 'finished'
            removed = stack.enter_context(patch.object(self.api,'ensure_container_removed'))
            read = Path.read_bytes
            receipts = {'terminal-source.json','terminal-views.jsonl'}
            def read_except_receipts(path):
                if path.parent == output and path.name in receipts:
                    raise PermissionError('unreadable fixture receipt')
                return read(path)
            stack.enter_context(patch.object(Path,'read_bytes',read_except_receipts))
            stack.enter_context(patch.dict(os.environ,{'OH_SESSION_API_KEYS_0':'before-fixture'}))
            self.api.execute(path, output)
            recorded = json.loads((output/'run.json').read_text())
            self.assertEqual(recorded['status'],'failed')
            self.assertEqual(recorded['container_cleanup'],'passed')
            self.assertEqual(set(recorded['terminal_evidence_errors']), receipts)
            self.assertTrue(all(v == 'PermissionError' for v in recorded['terminal_evidence_errors'].values()))
            self.assertEqual(json.loads((output/'runtime-state.json').read_text())['stage'],'finalized')
            self.assertEqual(os.environ['OH_SESSION_API_KEYS_0'],'before-fixture')
            removed.assert_called_once_with(cid)

    def test_missing_view_sidecar_is_optional_only_when_transport_recorded_no_views(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            (output/'terminal-source.json').write_text('{}')
            for count, expected in [(0,'patch_exported'), (1,'failed')]:
                report = {'status':'patch_exported', 'model_transport':{'summary':{'terminal_views_recorded':count}}}
                self.api.bind_terminal_evidence(output, report)
                self.assertEqual(report['status'],expected)
                if count:
                    self.assertEqual(report['terminal_evidence_errors'],{'terminal-views.jsonl':'FileNotFoundError'})

    def test_output_cannot_overwrite_or_enter_datasets(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); path=root/'cfg.json';path.write_text(json.dumps(config()))
            with self.assertRaises(FileExistsError):
                self.api.load_task(path,root)
            with self.assertRaises(ValueError):
                self.api.load_task(path,ROOT/'data/processed/gold-candidate-v1/new-run')

    def test_task_config_cannot_change_between_loading_and_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);path=root/'cfg.json';path.write_text(json.dumps(config()))
            original=self.api.load_task
            def changed(*args):
                result=original(*args)
                newer=config();newer['max_iterations']=1;path.write_text(json.dumps(newer))
                return result
            with patch('harness.runtime.run_gold_task.load_task',side_effect=changed), \
                    patch('harness.runtime.run_gold_task.read_api_key') as credentials:
                with self.assertRaisesRegex(ValueError,'源配置在准备执行快照期间发生变化'):
                    self.api.execute(path,root/'run')
                credentials.assert_not_called()

    def test_partial_export_requires_actual_budget_error_terminal_state_and_paired_tools(self):
        self.assertTrue(self.api.can_export_partial('MaxIterationsReached','error',events()))
        for reason,state,trace in [('TimeoutError','error',events()),('MaxIterationsReached','running',events()),
                                   ('MaxIterationsReached','error',events()[:1]),
                                   ('MaxIterationsReached','error',events()[:2])]:
            self.assertFalse(self.api.can_export_partial(reason,state,trace))

    def test_partial_export_rejects_unfinished_terminal_command(self):
        for field, value in [('exit_code', -1), ('exit_code', None), ('timeout', True)]:
            trace=events();trace[1]['observation'][field]=value
            self.assertFalse(self.api.can_export_partial('MaxIterationsReached','error',trace))

    def test_archive_deadline_interrupts_blocked_tar_stream(self):
        read_fd, write_fd = os.pipe()
        class BlockedCopy:
            def __init__(self):
                self.stdout=os.fdopen(read_fd,'rb');self.running=True
            def poll(self):
                return None if self.running else -9
            def kill(self):
                if self.running:
                    self.running=False;os.close(write_fd)
            def wait(self,timeout=None):
                if self.running:
                    raise AssertionError('截止时间必须先中断阻塞流')
                return -9
        process=BlockedCopy();trace=events()
        folder='/workspace/conversations/abc/observations'
        trace[1]['observation']['full_output_save_dir']=folder
        with tempfile.TemporaryDirectory() as td, \
                patch('harness.runtime.run_gold_task.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=folder+'\n')), \
                patch('harness.runtime.run_gold_task.subprocess.Popen',return_value=process):
            started=time.monotonic()
            try:
                result=self.api.archive_outputs('container',trace,Path(td),[],timeout_seconds=.05)
                self.assertLess(time.monotonic()-started,1.0)
                self.assertIn('archive_timeout',[o['reason'] for o in result['omissions']])
            finally:
                process.kill();process.stdout.close()

    def test_archive_references_are_narrow_and_never_testbed_or_secret_directories(self):
        trace=events()
        trace[1]['observation']['full_output_save_dir']='/workspace/conversations/abc/observations'
        self.assertEqual(self.api.archive_directories(trace),['/workspace/conversations/abc/observations'])
        for path in ['/testbed','/workspace','/.secrets','/workspace/../testbed','/etc','/workspace/conversations/abc']:
            bad=copy.deepcopy(trace);bad[1]['observation']['full_output_save_dir']=path
            self.assertEqual(self.api.archive_directories(bad),[])

    def test_unknown_interrupt_closes_immediately_without_archive(self):
        with tempfile.TemporaryDirectory() as td:
            report = {'status': 'failed', 'execution_status': 'running', 'termination_reason': 'TimeoutError'}
            conversation = Mock()
            with patch('harness.runtime.run_gold_task.archive_outputs') as archive:
                self.api.finish_conversation(conversation, 'container', events(), Path(td), [], report)
            archive.assert_not_called()
            conversation.close.assert_called_once_with()
            value = json.loads((Path(td) / 'tool-output-archive.json').read_text())
            self.assertEqual(value['status'], 'skipped')

    def test_verified_finished_run_archives_before_conversation_closes(self):
        with tempfile.TemporaryDirectory() as td:
            report = {'status': 'patch_exported', 'execution_status': 'finished', 'partial_patch': False}
            order=[];conversation=Mock();conversation.close.side_effect=lambda:order.append('close')
            def collect(*args):
                order.append('archive');return {'files': []}
            with patch('harness.runtime.run_gold_task.archive_outputs', side_effect=collect):
                self.api.finish_conversation(conversation, 'container', events(), Path(td), [], report)
            self.assertEqual(order, ['archive','close'])

    def test_parameter_rejection_needs_no_pty_but_invalid_or_executed_actions_do(self):
        rejected = [
            {'kind': 'ActionEvent', 'id': 'a1', 'source': 'agent', 'tool_name': 'terminal',
             'tool_call_id': 'call-1', 'action': None},
            {'kind': 'AgentErrorEvent', 'id': 'e1', 'source': 'agent', 'parent_id': 'a1',
             'tool_name': 'terminal', 'tool_call_id': 'call-1', 'classification': {'kind': 'agent_action'},
             'error': "Error validating tool 'terminal': Invalid parameters. Arguments: unparseable JSON"},
        ]
        invalid = copy.deepcopy(rejected)
        invalid[1]['tool_call_id'] = 'different-call'
        for trace, expected in ((rejected, True), (invalid, False), (events(), False)):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as td:
                report = {'status': 'patch_exported', 'execution_status': 'finished',
                          'config': {'terminal_policy': {'enabled': True}}}
                source = dict(self.api.source_manifest(), complete=True)
                with patch.object(self.api, 'archive_source', return_value=source), \
                        patch.object(self.api, 'archive_outputs', return_value={'files': []}):
                    self.api.finish_conversation(Mock(), 'c' * 64, trace, Path(td), [], report)
                saved = json.loads((Path(td) / 'terminal-source.json').read_text())
                self.assertIs(saved['complete'], expected)
                self.assertEqual(bool(saved['omissions']), not expected)

    def test_budget_prompt_is_explicit_only_for_new_transport(self):
        row = {'problem_statement': 'Original issue remains byte-for-byte.'}
        cfg = {'agent_timeout_seconds': 300, 'model_transport': 'host-relay-v1'}
        clock = self.api.task_budget_clock('2023-11-15T06:13:20+08:00', 300)
        legacy = self.api.task_prompt(row, {'agent_timeout_seconds': 300}, None)
        bounded = self.api.task_prompt(row, cfg, clock)
        self.assertNotIn('300 秒', legacy)
        self.assertIn('300 秒', bounded)
        self.assertIn(str(clock['hard_deadline_unix_seconds']), bounded)
        self.assertIn('针对性测试', bounded)
        self.assertTrue(bounded.endswith(row['problem_statement']))

    def test_total_deadline_cannot_be_extended_by_recent_events(self):
        cfg = {'agent_timeout_seconds': 600, 'idle_timeout_seconds': 300}
        self.assertIsNone(self.api.execution_deadline_reason(0, 299, 300, cfg))
        self.assertEqual(self.api.execution_deadline_reason(0, 0, 300, cfg), 'AgentNoProgressTimeout')
        self.assertEqual(self.api.execution_deadline_reason(0, 599, 600, cfg), 'AgentWallClockTimeout')

    def test_transport_cannot_retry_beyond_the_sdk_request_deadline(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); cfg = config()
            cfg.update(model_transport='host-relay-v1', request_max_attempts=3,
                       request_total_timeout_seconds=120, idle_timeout_seconds=300)
            path = root / 'config.json'; path.write_text(json.dumps(cfg))
            with self.assertRaises(ValueError):
                self.api.load_task(path, root / 'new-run')

    def test_model_failure_diagnostics_require_verified_stop(self):
        for status in ('error', 'running'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as td:
                report = {'status': 'failed', 'execution_status': status,
                          'termination_reason': 'LLMServiceUnavailableError',
                          'model_transport': {'mode': 'host-relay-v1'}, 'base_commit': 'a' * 40}
                conversation = Mock()
                with patch('harness.runtime.failure_evidence.capture_failure', return_value={'diagnostic_only': True}) as capture:
                    self.api.finish_conversation(conversation, 'a' * 64, events(), Path(td), [], report)
                self.assertEqual(capture.call_args.kwargs['verified_stopped'], status == 'error')
                self.assertEqual(report['status'], 'failed')
                self.assertFalse((Path(td) / 'predictions.jsonl').exists())
                conversation.close.assert_called_once_with()

    def test_deadline_escapes_sdk_exception_handlers_and_skips_fresh_state(self):
        report = {'termination_reason': 'AgentWallClockTimeout'}
        conversation = Mock()
        order = []
        def sdk_wait(**kwargs):
            try:
                raise self.api.AgentDeadlineExceeded('AgentWallClockTimeout')
            except Exception:
                order.append('swallowed_by_sdk')
        conversation.run.side_effect = sdk_wait
        with self.assertRaisesRegex(RuntimeError, '截止时间'):
            self.api.run_agent_phase(conversation, lambda: 'prompt', {'agent_timeout_seconds': 300}, report, [],
                                     lambda: order.append('abort'))
        self.assertEqual(order, ['abort'])
        conversation.state.refresh_from_server.assert_not_called()
        self.assertNotEqual(report.get('status'), 'patch_exported')

    def test_deadline_during_error_state_refresh_still_aborts_once(self):
        conversation = Mock()
        conversation.run.side_effect = RuntimeError('earlier remote error')
        conversation.state.refresh_from_server.side_effect = self.api.AgentDeadlineExceeded('AgentWallClockTimeout')
        abort = Mock()
        with self.assertRaisesRegex(RuntimeError, '截止时间'):
            self.api.run_agent_phase(conversation, lambda: 'prompt', {'agent_timeout_seconds': 300}, {}, [], abort)
        abort.assert_called_once_with()
        conversation.state.refresh_from_server.assert_called_once_with()

    def test_sdk_wait_timeout_aborts_without_waiting_for_another_alarm(self):
        wrapped = RuntimeError('SDK wait timeout')
        wrapped.original_exception = TimeoutError('Remote run may still be active')
        for error in (TimeoutError('Local wait limit'), wrapped):
            with self.subTest(error=type(error).__name__):
                conversation = Mock()
                conversation.run.side_effect = error
                abort = Mock()
                report = {}
                with self.assertRaisesRegex(RuntimeError, '截止时间'):
                    self.api.run_agent_phase(conversation, lambda: 'prompt',
                        {'agent_timeout_seconds': 300, 'model_transport': 'host-relay-v1'}, report, [], abort)
                abort.assert_called_once_with()
                conversation.state.refresh_from_server.assert_not_called()
                self.assertEqual(report['termination_reason'], 'AgentWallClockTimeout')

    def test_real_signal_interrupts_a_wait_that_catches_regular_exceptions(self):
        conversation = Mock()
        def wait(**kwargs):
            try:
                time.sleep(2)
            except Exception:
                self.fail('SDK 风格的 Exception 处理器不得吞掉截止时间异常')
        conversation.run.side_effect = wait
        def deadline(*args):
            raise self.api.AgentDeadlineExceeded('AgentWallClockTimeout')
        previous = signal.signal(signal.SIGALRM, deadline)
        abort = Mock()
        started = time.monotonic()
        try:
            signal.setitimer(signal.ITIMER_REAL, 0.05)
            with self.assertRaisesRegex(RuntimeError, '截止时间'):
                self.api.run_agent_phase(conversation, lambda: 'prompt', {'agent_timeout_seconds': 300}, {}, [], abort)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        self.assertLess(time.monotonic() - started, 0.5)
        abort.assert_called_once_with()

    def test_deadline_stop_cancels_relay_before_bounded_container_removal(self):
        order = []
        relay = Mock()
        relay.stop_processing.side_effect = lambda: order.append('relay_stop')
        conversation = Mock()
        conversation._ws_client = None
        workspace = SimpleNamespace(_container_id='a' * 64, _stop_logs=Mock())
        report = {'base_commit': 'b' * 40, 'termination_reason': 'AgentWallClockTimeout'}
        def command(args, **kwargs):
            self.assertLessEqual(kwargs['timeout'], 10)
            order.append('remove' if args[1] == 'rm' else 'verify')
            return subprocess.CompletedProcess(args, 0, '', '')
        with tempfile.TemporaryDirectory() as td, patch.object(self.api.subprocess, 'run', side_effect=command):
            self.api.stop_deadline_execution(relay, workspace, conversation, 'a' * 64, Path(td), [], report)
            self.api.finish_conversation(conversation, 'a' * 64, [], Path(td), [], report)
            self.assertFalse((Path(td) / 'predictions.jsonl').exists())
        self.assertEqual(order, ['relay_stop', 'remove', 'verify'])
        self.assertEqual(report['container_cleanup'], 'passed')
        self.assertTrue(report['deadline_stop']['container_removed'])
        self.assertIsNone(workspace._container_id)
        self.assertTrue(conversation._cleanup_complete)
        conversation.close.assert_not_called()
        conversation.state.refresh_from_server.assert_not_called()

    def test_deadline_cleanup_failure_stays_unverified_without_sdk_retry(self):
        conversation = Mock()
        conversation._ws_client = None
        workspace = SimpleNamespace(_container_id='a' * 64, _stop_logs=Mock())
        report = {'base_commit': 'b' * 40, 'termination_reason': 'AgentWallClockTimeout'}
        with tempfile.TemporaryDirectory() as td, patch.object(self.api.subprocess, 'run',
                side_effect=subprocess.TimeoutExpired('docker', 10)) as run:
            self.api.stop_deadline_execution(Mock(), workspace, conversation, 'a' * 64, Path(td), [], report)
            self.api.finish_conversation(conversation, 'a' * 64, [], Path(td), [], report)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(report['container_cleanup'], 'unverified')
        self.assertFalse(report['deadline_stop']['container_removed'])
        self.assertIsNone(workspace._container_id)
        conversation.close.assert_not_called()

    def test_bounded_agent_sends_the_saved_prompt_dated_from_agent_start(self):
        row = {'problem_statement': 'Original issue 脚注\r\nLast line.\n\t'}
        for budget, reserve, finish_by, deadline in ((300, 60, 1700000240, 1700000300),
                (37, 7, 1700000030, 1700000037), (600, 60, 1700000540, 1700000600)):
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as td:
                output = Path(td)
                cfg = {'agent_timeout_seconds': budget, 'model_transport': 'host-relay-v1'}
                report = {'started_at': '2023-11-15T05:13:20+08:00',
                          'agent_started_at': '2023-11-15T06:13:20.925000+08:00'}
                sent = []

                def receive_message(message):
                    path = output / 'issue.md'
                    saved = path.read_bytes() if path.is_file() else None
                    sent.append((message, saved, report.get('task_prompt_sha256')))

                conversation = Mock()
                conversation.send_message.side_effect = receive_message
                conversation.state.execution_status.value = 'finished'
                self.api.run_agent_phase(conversation,
                    lambda: self.api.prepare_task_prompt(row, cfg, report, output), cfg, report, [], self.fail)

                self.assertEqual(len(sent), 1)
                message, raw, digest = sent[0]
                self.assertIsNotNone(raw, '带时间信息的提示词必须在 SDK 接收前保存')
                self.assertEqual(message.encode('utf-8'), raw)
                self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
                self.assertTrue(raw.endswith('\n\nOriginal issue 脚注\r\nLast line.\n\t'.encode('utf-8')))
                self.assertIn(str(finish_by), message)
                self.assertIn(str(deadline), message)
                self.assertEqual(report['agent_budget_clock'], {'start_unix_seconds': 1700000000,
                    'finalization_reserve_seconds': reserve, 'finish_by_unix_seconds': finish_by,
                    'hard_deadline_unix_seconds': deadline})
                self.assertEqual(report['task_prompt_version'], 'coding-gold-budget-prompt-v5')
                self.assertEqual(report['termination_reason'], 'completed')
                self.assertEqual(row, {'problem_statement': 'Original issue 脚注\r\nLast line.\n\t'})
                conversation.run.assert_called_once_with(timeout=budget)

    def test_legacy_agent_sends_the_original_prompt_without_a_budget_clock(self):
        row = {'problem_statement': 'Original issue remains byte-for-byte.\r\n'}
        expected = ('修复仓库 /testbed 中的以下问题。检查代码、实现修复并运行相关本地测试。'
                    '现有测试环境使用 /opt/miniconda3/envs/testbed/bin/python。不要提交 Git commit。'
                    '不要获取外部解答或参考补丁。将最终修改保留在工作树中。'
                    '面向人的说明和最终总结使用简体中文；以下官方问题原文保持原样。'
                    '\n\nOriginal issue remains byte-for-byte.\r\n')
        cfg, report = {'agent_timeout_seconds': 300}, {}
        conversation = Mock()
        conversation.state.execution_status.value = 'finished'
        with tempfile.TemporaryDirectory() as td:
            output = Path(td)
            self.api.run_agent_phase(conversation,
                lambda: self.api.prepare_task_prompt(row, cfg, report, output), cfg, report, [], self.fail)
            self.assertTrue((output / 'issue.md').is_file())
            self.assertEqual((output / 'issue.md').read_bytes(), expected.encode('utf-8'))
        conversation.send_message.assert_called_once_with(expected)
        self.assertNotIn('agent_budget_clock', report)
        self.assertEqual(report['task_prompt_version'], 'coding-gold-task-prompt-v2')

    def test_guard_hit_cannot_be_hidden_by_a_fast_finished_state(self):
        conversation = Mock()
        conversation.state.execution_status.value = 'finished'
        report = {'execution_guard': {'reason': 'RepeatedUnfinishedCommand'}}
        abort = Mock()
        with self.assertRaisesRegex(RuntimeError, '停止'):
            self.api.run_agent_phase(conversation, lambda: 'prompt', {'agent_timeout_seconds': 300}, report, [], abort)
        abort.assert_called_once_with()
        conversation.state.refresh_from_server.assert_not_called()
        self.assertEqual(report['termination_reason'], 'RepeatedUnfinishedCommand')

    def test_uncreated_auxiliary_output_directory_is_not_a_copy_failure(self):
        trace = events()
        trace[1]['observation']['full_output_save_dir'] = '/workspace/conversations/abc/observations'
        with tempfile.TemporaryDirectory() as td, \
                patch.object(self.api.subprocess, 'run', return_value=SimpleNamespace(returncode=3, stdout='')), \
                patch.object(self.api.subprocess, 'Popen') as copy:
            result = self.api.archive_outputs('container', trace, Path(td), [])
        copy.assert_not_called()
        self.assertEqual(result['omissions'], [])
        self.assertEqual(result['not_needed'][0]['reason'], 'output_directory_not_created')

    def test_archive_probe_failure_is_not_silently_treated_as_missing(self):
        trace = events()
        trace[1]['observation']['full_output_save_dir'] = '/workspace/conversations/abc/observations'
        with tempfile.TemporaryDirectory() as td, \
                patch.object(self.api.subprocess, 'run', return_value=SimpleNamespace(returncode=125, stdout='')), \
                patch.object(self.api.subprocess, 'Popen') as copy:
            result = self.api.archive_outputs('container', trace, Path(td), [])
        copy.assert_not_called()
        self.assertEqual(result['omissions'][0]['reason'], 'output_directory_probe_failed')

    def test_missing_referenced_or_large_output_is_not_marked_unnecessary(self):
        for text in ('<response clipped>The complete output has been saved to /workspace/conversations/abc/observations/output.txt',
                     'x' * 30_001):
            trace = events()
            trace[1]['observation']['full_output_save_dir'] = '/workspace/conversations/abc/observations'
            trace[1]['observation']['content'] = [{'type': 'text', 'text': text}]
            with self.subTest(length=len(text)), tempfile.TemporaryDirectory() as td, \
                    patch.object(self.api.subprocess, 'run', return_value=SimpleNamespace(returncode=3, stdout='')):
                result = self.api.archive_outputs('container', trace, Path(td), [])
                self.assertEqual(result['not_needed'], [])
                self.assertEqual(result['omissions'][0]['reason'], 'expected_output_directory_missing')

    @unittest.skipUnless(importlib.util.find_spec('openhands'), '需要锁定的 .venv-openhands SDK')
    def test_relay_conversation_disables_title_in_real_sdk_creation_payload(self):
        import httpx
        from openhands.sdk import Agent, LLM, RemoteConversation, Tool
        from openhands.sdk.subagent import registry
        from openhands.sdk.subagent.schema import AgentDefinition
        from openhands.tools.file_editor import FileEditorTool
        from openhands.tools.terminal import TerminalTool
        received, registered, connections = [], [], []
        session = uuid.UUID('6d8cc5ba-27f7-4017-a1aa-20df4676ad62')
        callback = lambda event: None
        report = {}
        agent = Agent(llm=LLM(model='openai/offline-test', api_key='offline-not-a-key',
                             base_url='http://127.0.0.1:1/v1', num_retries=0),
                      tools=[Tool(name=TerminalTool.name), Tool(name=FileEditorTool.name)])
        definition = AgentDefinition(name='offline-reviewer', description='Offline registration fixture',
                                     tools=['terminal'])
        returned = SimpleNamespace(id=session, delete_on_close=False,
                                   _start_observability_span=lambda *a, **k: None)
        def transport(request):
            self.assertEqual((request.method, request.url.path), ('POST', '/api/conversations'))
            payload = json.loads(request.content)
            received.append(payload)
            return httpx.Response(200, json={'id': str(session)})
        def connected(workspace, info, callbacks, visualizer):
            connections.append((workspace, callbacks, visualizer))
            return returned
        with httpx.Client(base_url='http://offline.test', transport=httpx.MockTransport(transport)) as client:
            workspace = SimpleNamespace(client=client, working_dir='/testbed',
                default_conversation_tags={'evaluation': 'gold-candidate-v1'},
                register_conversation=registered.append)
            with patch.dict(registry._agent_factories, {'offline-reviewer':
                    registry.AgentFactory(lambda llm: agent, definition)}, clear=True), \
                    patch.object(RemoteConversation, '_from_info', side_effect=connected):
                conversation = self.api.create_conversation(agent, workspace, session,
                    {'model_transport': 'host-relay-v1', 'max_iterations': 17}, callback, report)
        self.assertEqual(len(received), 1)
        payload = received[0]
        self.assertIs(payload['autotitle'], False)
        self.assertEqual(payload['conversation_id'], str(session))
        self.assertEqual(payload['max_iterations'], 17)
        self.assertEqual(payload['workspace']['working_dir'], '/testbed')
        self.assertEqual(payload['tags'], {'evaluation': 'gold-candidate-v1'})
        self.assertIsNone(payload.get('initial_message'))
        self.assertEqual(payload['agent']['llm']['model'], 'openai/offline-test')
        self.assertEqual([tool['name'] for tool in payload['agent']['tools']], ['terminal', 'file_editor'])
        self.assertIn('terminal', payload['tool_module_qualnames'])
        self.assertIn('file_editor', payload['tool_module_qualnames'])
        self.assertEqual(payload['agent_definitions'][0]['name'], 'offline-reviewer')
        self.assertEqual(payload['agent_definitions'][0]['tools'], ['terminal'])
        self.assertEqual(registered, [str(session)])
        self.assertEqual(connections, [(workspace, [callback], None)])
        self.assertIs(conversation, returned)
        self.assertTrue(conversation.delete_on_close)
        self.assertIs(report['autotitle'], False)

    @unittest.skipUnless(importlib.util.find_spec('openhands'), '需要锁定的 .venv-openhands SDK')
    def test_legacy_conversation_keeps_factory_defaults(self):
        import openhands.sdk
        agent, workspace, callback = object(), object(), lambda event: None
        session, report = uuid.uuid4(), {}
        returned = object()
        with patch.object(openhands.sdk, 'Conversation', return_value=returned) as factory:
            conversation = self.api.create_conversation(agent, workspace, session,
                {'max_iterations': 17}, callback, report)
        factory.assert_called_once_with(agent=agent, workspace=workspace, conversation_id=session,
            max_iteration_per_run=17, callbacks=[callback], visualizer=None)
        self.assertIs(conversation, returned)
        self.assertNotIn('autotitle', report)


if __name__ == '__main__':
    unittest.main()
