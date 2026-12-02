import copy
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from harness.datasets.prepare_gold import read_candidates, OUTPUT


class GoldBatchTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.batch_run'))
        self.api = importlib.import_module('harness.batch_run')

    def test_config_uses_fixed_candidate_and_budgets(self):
        row = read_candidates()[0][0]
        record = {'instance_id':row['instance_id'], 'pinned_ref':'docker.io/swebench/test@sha256:'+'a'*64}
        cfg = self.api.task_config(record)
        self.assertEqual(cfg['derived_dataset'], 'data/processed/gold-candidate-v1')
        self.assertEqual(cfg['temperature'], 0)
        self.assertEqual(cfg['evaluation_timeout_seconds'], 1800)
        self.assertEqual(cfg['max_iterations'], 60)
        self.assertEqual(cfg['official_image'], record['pinned_ref'])

    def test_storage_policy_requires_bounded_execution_and_retains_archives(self):
        for policy, cleanup in [(None, False), ('execution.json', True)]:
            with self.assertRaisesRegex(ValueError, '存储'):
                self.api.build('registry.json', 'output', execution_policy=policy,
                               cleanup=cleanup, storage_policy='storage.json')

    def test_resume_never_reexecutes_a_recorded_agent_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertFalse(self.api.has_recorded_run(root))
            (root/'run.json').write_text(json.dumps({'status':'failed','instance_id':'x'}))
            self.assertTrue(self.api.has_recorded_run(root))
            (root/'run.json').write_text(json.dumps({'status':'patch_exported'}))
            self.assertTrue(self.api.has_recorded_run(root))

    def test_cleanup_targets_only_verified_new_cache_ids(self):
        before = {'old', 'shared-before'}
        after = [{'ID':'old','Reclaimable':True},{'ID':'new','Reclaimable':True},
                 {'ID':'busy','Reclaimable':False}]
        self.assertEqual(self.api.new_cache_ids(before, after), ['new'])

    def test_cli_keeps_images_unless_cleanup_is_explicit(self):
        for flags, expected in [([], False), (['--keep-images'], False)]:
            with self.subTest(flags=flags), patch.object(sys, 'argv',
                    ['batch_run', '--registry', 'registry.json', '--output', 'output', *flags]), \
                    patch.object(self.api, 'build', return_value={'recorded_runs': 0, 'planned': 30, 'states': {}}) as build, \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(self.api.main(), 0)
                self.assertIs(build.call_args.args[4], expected)

    def test_cli_next_one_and_explicit_new_case_limit(self):
        for flags, expected in [(['--next-one'], 1), (['--max-new-cases', '2'], 2), ([], None)]:
            with self.subTest(flags=flags), patch.object(sys, 'argv',
                    ['batch_run', '--registry', 'registry.json', '--output', 'output', *flags]), \
                    patch.object(self.api, 'build', return_value={'recorded_runs': 0, 'planned': 30, 'states': {}}) as build, \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(self.api.main(), 0)
                self.assertEqual(build.call_args.kwargs['max_new_cases'], expected)

    def test_cli_rejects_invalid_or_conflicting_case_limits(self):
        for flags in (['--limit', '-1'], ['--max-new-cases', '0'],
                      ['--max-new-cases', '-2'], ['--next-one', '--max-new-cases', '2']):
            with self.subTest(flags=flags), patch.object(sys, 'argv',
                    ['batch_run', '--registry', 'registry.json', '--output', 'output', *flags]), \
                    patch.object(self.api, 'build') as build, redirect_stdout(io.StringIO()), \
                    patch('sys.stderr', new=io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    self.api.main()
                self.assertEqual(error.exception.code, 2)
                build.assert_not_called()

    def test_bounded_cleanup_rejects_failed_owned_cache_pruning(self):
        record = {'tag_ref': 'example/task:latest', 'pinned_ref': 'example/task@sha256:' + 'a' * 64,
                  'amd64_manifest': {'digest': 'sha256:' + 'a' * 64}}
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            (folder / 'images.json').write_text(json.dumps({'created_cache_ids': ['owned-cache']}))
            def command(args, *_):
                return 1 if args[:3] == ['docker', 'buildx', 'prune'] else 0
            with patch('harness.batch_run.bounded_command', side_effect=command):
                with self.assertRaises(RuntimeError):
                    self.api.cleanup_images(record, {'agent_image_tag': 'agent:task'}, folder, 60)
            self.assertEqual(json.loads((folder / 'cleanup.json').read_text())['status'], 'unverified')

    def test_registry_must_cover_exact_candidate_and_pin_raw_manifests(self):
        rows, _ = read_candidates()
        payload = {'schemaVersion':2,'mediaType':'application/vnd.oci.image.manifest.v1+json'}
        raw = json.dumps(payload)
        sha = 'sha256:' + hashlib.sha256(raw.encode()).hexdigest()
        value = {'candidate_manifest_sha256':hashlib.sha256((OUTPUT/'manifest.json').read_bytes()).hexdigest(),
                 'instances':[{'instance_id':row['instance_id'],'status':'resolved',
                     'pinned_ref':f'docker.io/swebench/test@{sha}',
                     'amd64_manifest':{'digest':sha,'raw':raw}} for row in rows]}
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'registry.json';path.write_text(json.dumps(value))
            self.assertEqual(len(self.api.load_registry(path)),30)
            bad=copy.deepcopy(value);bad['instances'].pop();path.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):self.api.load_registry(path)
            bad=copy.deepcopy(value);bad['instances'][0]['amd64_manifest']['raw']='{}';path.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):self.api.load_registry(path)

    def test_cli_keeps_images_by_default_and_with_keep_flag(self):
        for flags in ([], ['--keep-images']):
            with self.subTest(flags=flags), patch.object(sys, 'argv',
                    ['batch_run', '--registry', 'registry.json', '--output', 'output', *flags]), \
                    patch.object(self.api, 'build', return_value={'recorded_runs': 0, 'planned': 30, 'states': {}}) as build, \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(self.api.main(), 0)
                self.assertIs(build.call_args.args[4], False)


    def test_cli_rejects_explicit_cleanup_before_calling_build(self):
        error = io.StringIO()
        with patch.object(sys, 'argv', [
                'batch_run', '--registry', 'registry.json', '--output', 'output', '--cleanup-images']), \
                patch.object(self.api, 'build', return_value={'recorded_runs': 0, 'states': {}}) as build, \
                redirect_stdout(io.StringIO()), redirect_stderr(error):
            with self.assertRaises(SystemExit) as caught:
                self.api.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn('镜像保留', error.getvalue())
        build.assert_not_called()


    def test_legacy_preparation_reuses_only_the_same_verified_recipe(self):
        from test_prepare_images import registry_fixture
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, row = registry_fixture(root)
            cfg = self.api.task_config(row)
            digest = row['amd64_manifest']['digest']
            official = {'Id': digest, 'Architecture': 'amd64', 'Os': 'linux',
                        'Descriptor': {'digest': digest}, 'RootFS': {'Layers': []}}
            agent_id = 'sha256:' + 'e' * 64
            recipe = cfg.get('agent_build_recipe', {'sha256': 'expected-recipe'})
            agent = dict(official, Id=agent_id, Config={'Labels': {
                'org.coding-agent-eval.build-recipe-sha256': recipe['sha256'],
                'org.coding-agent-eval.apt-mirror': ''}})
            with patch.object(self.api, 'inspect_image', side_effect=[official, agent]), \
                    patch.object(self.api, 'command') as command:
                self.api.prepare_image(row, cfg, root)
            command.assert_not_called()
            saved = json.loads((root / 'images.json').read_text())
            self.assertEqual(saved.get('build_recipe'), recipe)
            self.assertEqual(saved['agent']['Id'], agent_id)
            wrong = dict(agent, Config={'Labels': {}})
            with patch.object(self.api, 'inspect_image', side_effect=[official, wrong]), \
                    patch.object(self.api, 'command') as command:
                with self.assertRaisesRegex(ValueError, '配方'):
                    self.api.prepare_image(row, cfg, root)
            command.assert_not_called()


    def test_legacy_preparation_verifies_layers_from_manifest_only_registry(self):
        from test_prepare_images import registry_fixture
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, row = registry_fixture(root)
            row.pop('image_config')
            cfg = self.api.task_config(row)
            digest = row['amd64_manifest']['digest']
            official = {'Id': digest, 'Architecture': 'amd64', 'Os': 'linux',
                        'Descriptor': {'digest': digest}, 'RootFS': {'Layers': ['sha256:' + 'a' * 64]}}
            agent_id = 'sha256:' + 'e' * 64
            agent = dict(official, Id=agent_id, Config={'Labels': {
                'org.coding-agent-eval.build-recipe-sha256': cfg['agent_build_recipe']['sha256'],
                'org.coding-agent-eval.apt-mirror': ''}})
            with patch.object(self.api, 'inspect_image', side_effect=[official, agent]), \
                    patch.object(self.api, 'command') as command:
                self.api.prepare_image(row, cfg, root)
            command.assert_not_called()
            self.assertEqual(json.loads((root / 'images.json').read_text())['agent']['Id'], agent_id)
            wrong = dict(agent, RootFS={'Layers': ['sha256:' + 'b' * 64]})
            with patch.object(self.api, 'inspect_image', side_effect=[official, wrong]), \
                    patch.object(self.api, 'command') as command:
                with self.assertRaisesRegex(ValueError, 'Agent 镜像.*基础镜像'):
                    self.api.prepare_image(row, cfg, root)
            command.assert_not_called()




class GoldBatchStopTests(unittest.TestCase):
    """通过受控外部依赖验证真实协调进程。"""

    def setUp(self):
        self.api = importlib.import_module('harness.batch_run')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.output = self.root / 'experiment'
        self.registry = self.root / 'registry.json'
        rows, _ = read_candidates()
        self.keys = [row['instance_id'] for row in rows]
        raw = json.dumps({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json'})
        sha = 'sha256:' + hashlib.sha256(raw.encode()).hexdigest()
        self.api.dump(self.registry, {
            'candidate_manifest_sha256': hashlib.sha256((OUTPUT / 'manifest.json').read_bytes()).hexdigest(),
            'instances': [{'instance_id': key, 'status': 'resolved',
                           'pinned_ref': f'docker.io/swebench/test@{sha}',
                           'amd64_manifest': {'digest': sha, 'raw': raw}} for key in self.keys],
        })
        self.agent_exit = 0
        self.grader_exit = 0
        self.commands = []
        self.command_environments = []
        self.container_names = ''
        self.docker_exit = 0
        self.timeout_inventory_environments = []
        self.start_patch('prepare_image', return_value=None)
        self.start_patch('command', side_effect=self.external_command)
        self.start_patch('subprocess.run', side_effect=self.docker_inventory)
        # 协调进程测试不能依赖本机当前容量。
        self.disk_usage = self.start_patch('shutil.disk_usage', return_value=
            self.api.shutil._ntuple_diskusage(128 * 2**30, 64 * 2**30, 64 * 2**30))
        self.stdout = io.StringIO()

    def start_patch(self, name, **kwargs):
        mock = patch('harness.batch_run.' + name, **kwargs)
        value = mock.start()
        self.addCleanup(mock.stop)
        return value

    def write_run(self, index=0, **overrides):
        key = self.keys[index]
        run = {'instance_id': key, 'run_id': f'run-{index}', 'status': 'patch_exported',
               'container_id': f'agent-{index}', 'container_cleanup': 'passed', 'event_counts': {}}
        run.update(overrides)
        self.api.dump(self.output / 'runs' / key / 'run.json', run)
        return run

    def external_command(self, args, log, timeout, env=None):
        self.commands.append(args)
        self.command_environments.append(env)
        if args[2] == 'harness.runtime.run_gold_task':
            target = Path(args[args.index('--output') + 1])
            self.write_run(self.keys.index(target.name))
            return self.agent_exit
        if args[2] == 'harness.grading.grade_swebench':
            (Path(args[3]) / 'grading').mkdir()
            return self.grader_exit
        raise AssertionError('编排测试出现非预期的外部命令')

    def docker_inventory(self, args, **kwargs):
        # 安全检查必须只读，并包含已停止的容器。
        self.assertEqual(args[:3], ['docker', 'ps', '--all'])
        if '{{.ID}}' in args:
            self.assertIn('--no-trunc', args)
            self.timeout_inventory_environments.append(kwargs.get('env'))
            return subprocess.CompletedProcess(args, self.docker_exit, self.container_names, '')
        self.assertIn('{{.Names}}', args)
        return subprocess.CompletedProcess(args, self.docker_exit, self.container_names, '')

    def build(self, **kwargs):
        kwargs.setdefault('limit', 2)
        kwargs.setdefault('cleanup', False)
        with redirect_stdout(self.stdout):
            if 'execution_policy' not in kwargs and not kwargs['cleanup']:
                del kwargs['cleanup']
                return self.api._build(self.registry, self.output, **kwargs)
            return self.api.build(self.registry, self.output, **kwargs)

    def assert_stopped_at_first(self, result):
        self.assertEqual(result['states'][self.keys[0]]['stage'], 'needs_investigation')
        self.assertEqual(result['states'][self.keys[1]]['stage'], 'pending')
        self.assertFalse((self.output / 'runs' / self.keys[1]).exists())

    def bounded_policy(self):
        from test_execution_policy import policy
        value = policy(); value['first_instances'] = []
        path = self.root / 'policy.json'
        path.write_text(json.dumps(value))
        return path

    def test_stream_image_import_is_forwarded_and_frozen_in_baseline(self):
        policy = self.bounded_policy()
        def prepare_only(args, log, timeout, env=None):
            self.commands.append(args)
            return 1
        with patch.object(self.api, 'bounded_command', side_effect=prepare_only):
            result = self.build(execution_policy=policy, stream_image_import=True)
        self.assert_stopped_at_first(result)
        self.assertIn('--stream-import', self.commands[0])
        baseline = json.loads((self.output / 'experiment.json').read_text())
        self.assertEqual(baseline['image_import_transport'], 'oci-stream-v1')
        with self.assertRaisesRegex(ValueError, '基线已变化'):
            self.build(execution_policy=policy)

    def test_stream_image_import_requires_bounded_execution_policy(self):
        with self.assertRaises(ValueError):
            self.build(stream_image_import=True)

    def test_storage_policy_is_frozen_and_capacity_failure_never_starts_agent(self):
        from contextlib import nullcontext
        policy=self.bounded_policy()
        storage=self.root/'storage.json'
        value={'version':'bounded-image-storage-v1','reserve_bytes':10,'workspace_bytes':20,
               'operation_timeout_seconds':300,'store':'.cache/harness-images'}
        storage.write_text(json.dumps(value))
        with patch('harness.runtime.image_retention.storage_lock',return_value=nullcontext()), \
             patch('harness.runtime.image_retention.ensure_capacity',side_effect=RuntimeError('disk full')):
            result=self.build(execution_policy=policy,storage_policy=storage)
            self.assert_stopped_at_first(result)
            self.assertEqual(self.commands,[])
            baseline=json.loads((self.output/'experiment.json').read_text())
            self.assertEqual(baseline['image_retention'],'verified-cold-store-v1')
            self.assertEqual(baseline['storage'],value)
            value['reserve_bytes']=11;storage.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError,'基线已变化'):
                self.build(execution_policy=policy,storage_policy=storage)

    def test_recovery_accepts_finalized_timeout_before_coordinator_saved_terminal_state(self):
        self.write_timeout()
        self.api.dump(self.output / 'cases' / self.keys[0] / 'state.json', {'stage':'agent_running'})
        with patch.object(self.api, 'bounded_command') as invoke:
            result = self.build(execution_policy=self.bounded_policy(),
                                continue_on_agent_timeout=True, limit=1)
        self.assertEqual(result['states'][self.keys[0]]['stage'], 'agent_failed')
        self.assertEqual(result['processed_count'], 1)
        self.assertEqual(result['valid_official_results'], 0)
        self.assertEqual(result['agent_timeout_count'], 1)
        invoke.assert_not_called()

    def test_cli_stream_import_is_explicit(self):
        for flags, expected in [([], False), (['--stream-image-import'], True)]:
            with self.subTest(flags=flags), patch.object(sys, 'argv',
                    ['batch_run', '--registry', 'r', '--output', 'o', *flags]), \
                    patch.object(self.api, 'build', return_value={'recorded_runs':0,'states':{}}) as build, \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(self.api.main(), 0)
                self.assertIs(build.call_args.kwargs['stream_image_import'], expected)

    def write_timeout(self, index=0, **overrides):
        run = self.write_run(index, status='failed', termination_reason='AgentWallClockTimeout',
            deadline_reason='AgentWallClockTimeout', partial_patch=False,
            finished_at='2026-12-02T01:23:20+08:00', container_id='a' * 64,
            config={'instance_id': self.keys[index], 'agent_timeout_seconds': 300},
            source_files_sha256={'runner.py': 'a' * 64},
            deadline_stop={'container_removed': True, 'verify_exit_code': 0,
                           'model_calls_cancelled': True, 'reason': 'AgentWallClockTimeout'})
        run.update(overrides)
        folder = self.output / 'runs' / self.keys[index]
        self.api.dump(folder / 'run.json', run)
        self.api.dump(folder / 'task.json', {'instance_id': self.keys[index]})
        (folder / 'events.jsonl').write_text('{"id":"last-action"}\n')
        return run

    def test_opt_in_timeout_continues_without_grading_or_repeating_failed_agent(self):
        policy = self.bounded_policy()
        def execute(args, log, timeout, env=None):
            self.commands.append(args)
            if args[2] == 'harness.runtime.run_gold_task':
                target = Path(args[args.index('--output') + 1])
                index = self.keys.index(target.name)
                if index == 0:
                    self.write_timeout(index)
                    return 1
                self.write_run(index)
            elif args[2] == 'harness.grading.grade_swebench':
                self.assertEqual(Path(args[3]).name, self.keys[1])
                (Path(args[3]) / 'grading').mkdir()
            return 0
        with patch.object(self.api, 'bounded_command', side_effect=execute), \
                patch.object(self.api, 'load_hard_grade', return_value={'status':'unresolved','resolved':False}):
            result = self.build(execution_policy=policy, continue_on_agent_timeout=True)
            self.assertEqual(result['states'][self.keys[0]]['stage'], 'agent_failed')
            self.assertEqual(result['states'][self.keys[0]]['hard_status'], 'not_evaluated')
            self.assertIsNone(result['states'][self.keys[0]]['resolved'])
            self.assertEqual(result['states'][self.keys[1]]['stage'], 'completed')
            self.assertEqual(result['processed_count'], 2)
            self.assertEqual(result['agent_timeout_count'], 1)
            self.assertEqual(result['valid_official_results'], 1)
            before = len(self.commands)
            self.build(execution_policy=policy, continue_on_agent_timeout=True)
            self.assertEqual(len(self.commands), before)
            with self.assertRaisesRegex(ValueError, '基线已变化'):
                self.build(execution_policy=policy)

    def test_timeout_option_does_not_continue_network_or_unverified_cleanup(self):
        policy = self.bounded_policy()
        for override in ({'termination_reason':'LLMServiceUnavailableError'},
                         {'container_cleanup':'unverified'},
                         {'deadline_stop':{'container_removed':False}},
                         {'partial_patch':True}):
            with self.subTest(override=override):
                self.output = self.root / ('experiment-' + str(len(list(self.root.glob('experiment-*')))))
                def execute(args, log, timeout, env=None):
                    self.commands.append(args)
                    if args[2] == 'harness.runtime.run_gold_task':
                        self.write_timeout(**override)
                        return 1
                    return 0
                with patch.object(self.api, 'bounded_command', side_effect=execute):
                    result = self.build(execution_policy=policy, continue_on_agent_timeout=True)
                self.assert_stopped_at_first(result)

    def test_timeout_option_stops_if_owned_container_still_exists(self):
        self.container_names = 'a' * 64 + '\n'
        def execute(args, log, timeout, env=None):
            if args[2] == 'harness.runtime.run_gold_task':
                self.write_timeout()
                return 1
            return 0
        with patch.object(self.api, 'bounded_command', side_effect=execute):
            result = self.build(execution_policy=self.bounded_policy(), continue_on_agent_timeout=True)
        self.assert_stopped_at_first(result)

    def test_explicit_timeout_seed_retains_source_evidence_and_never_calls_grader(self):
        self.write_timeout()
        folder = self.output / 'runs' / self.keys[0]
        mapping = {key: str(folder) if key == self.keys[0] else None for key in self.keys}
        path = self.root / 'seeds.json'; self.api.dump(path, mapping)
        records = self.api.load_registry(self.registry)
        with self.assertRaises(ValueError):
            self.api.load_seed_runs(path, records)
        selected, sources = self.api.load_seed_runs(path, records, continue_on_agent_timeout=True)
        self.assertEqual(selected[self.keys[0]]['stage'], 'agent_failed')
        self.assertEqual(selected[self.keys[0]]['hard_status'], 'not_evaluated')
        self.assertEqual(sources[str(folder / 'events.jsonl')], self.api.digest(folder / 'events.jsonl'))
        (folder / 'events.jsonl').write_text('{}\n')
        with self.assertRaises(ValueError):
            self.api.verify_sources(sources)

    def test_seed_option_rejects_other_failures_and_incomplete_timeout_evidence(self):
        records = self.api.load_registry(self.registry)
        path = self.root / 'seeds.json'; folder = self.output / 'runs' / self.keys[0]
        self.api.dump(path, {key: str(folder) if key == self.keys[0] else None for key in self.keys})
        for override in ({'termination_reason':'RepeatedFailedCommand'},
                         {'container_cleanup':'unverified'}, {'finished_at':None},
                         {'source_files_sha256':{}}, {'deadline_stop':{'container_removed':False}},
                         {'config':{'instance_id':'wrong-task','agent_timeout_seconds':300}}):
            with self.subTest(override=override):
                self.write_timeout(**override)
                with self.assertRaises(ValueError):
                    self.api.load_seed_runs(path, records, continue_on_agent_timeout=True)

    def test_cli_timeout_flag_is_explicit_and_failed_outcomes_do_not_fake_a_nonzero_exit(self):
        result = {'recorded_runs':1, 'states':{'one':{'stage':'agent_failed','hard_status':'not_evaluated'}}}
        for flags, expected in [([],False), (['--continue-on-agent-timeout'],True)]:
            with patch.object(sys, 'argv', ['batch_run','--registry','registry.json','--output','output',*flags]), \
                    patch.object(self.api,'build',return_value=result) as build, redirect_stdout(self.stdout):
                self.assertEqual(self.api.main(),0)
                self.assertEqual(build.call_args.kwargs['continue_on_agent_timeout'],expected)

    def test_timeout_option_requires_explicit_execution_policy(self):
        with self.assertRaises(ValueError):
            self.build(continue_on_agent_timeout=True)
        self.assertEqual(self.commands, [])

    def test_timeout_cleanup_check_uses_the_agent_docker_environment(self):
        profile, _ = self.environment_profile()
        def execute(args, log, timeout, env=None):
            if args[2] == 'harness.runtime.run_gold_task':
                self.write_timeout()
                return 1
            return 0
        with patch.object(self.api, 'bounded_command', side_effect=execute):
            result = self.build(execution_policy=self.bounded_policy(),
                continue_on_agent_timeout=True, agent_environment=profile, limit=1)
        self.assertEqual(result['states'][self.keys[0]]['stage'], 'agent_failed')
        self.assertIsNotNone(self.timeout_inventory_environments[0])
        self.assertEqual(self.timeout_inventory_environments[0]['DOCKER_HOST'], 'unix:///agent.sock')

    def test_timeout_seed_is_skipped_when_new_experiment_processes_next_case(self):
        self.write_timeout()
        folder = self.output / 'runs' / self.keys[0]
        seeds = self.root / 'seeds.json'
        self.api.dump(seeds, {key: str(folder) if key == self.keys[0] else None for key in self.keys})
        self.output = self.root / 'new-experiment'
        def execute(args, log, timeout, env=None):
            if args[2] == 'harness.runtime.prepare_images':
                self.assertEqual(args[args.index('--instance-id') + 1], self.keys[1])
                return 0
            return self.external_command(args, log, timeout, env)
        with patch.object(self.api, 'bounded_command', side_effect=execute), \
                patch.object(self.api, 'load_hard_grade', return_value={'status':'resolved','resolved':True}):
            result = self.build(execution_policy=self.bounded_policy(), seed_run_map=seeds,
                                continue_on_agent_timeout=True)
        self.assertEqual(result['processed_count'], 2)
        self.assertEqual(result['states'][self.keys[0]]['run_dir'], str(folder))
        self.assertEqual(result['states'][self.keys[0]]['stage'], 'agent_failed')
        self.assertEqual(result['states'][self.keys[1]]['stage'], 'completed')
        self.assertFalse((self.output / 'runs' / self.keys[0]).exists())

    def complete_prefix(self, count):
        for index in range(count):
            self.write_run(index)
            self.api.dump(self.output / 'cases' / self.keys[index] / 'state.json',
                          {'stage': 'completed', 'hard_status': 'resolved', 'resolved': True})

    def test_next_one_skips_completed_prefix_and_stops_after_one_new_case(self):
        self.complete_prefix(3)
        with patch.object(self.api, 'load_hard_grade', return_value={'status': 'resolved', 'resolved': True}):
            result = self.build(limit=None, max_new_cases=1)
            self.assertEqual(result['states'][self.keys[3]]['stage'], 'completed')
            self.assertEqual(result['states'][self.keys[4]]['stage'], 'pending')
            self.assertEqual(result['valid_official_results'], 4)
            self.assertFalse((self.output / 'runs' / self.keys[4]).exists())
            resumed = self.build(limit=None, max_new_cases=1)
        self.assertEqual(resumed['states'][self.keys[4]]['stage'], 'completed')
        self.assertEqual(resumed['states'][self.keys[5]]['stage'], 'pending')
        agents = [args for args in self.commands if args[2] == 'harness.runtime.run_gold_task']
        self.assertEqual([Path(args[args.index('--output') + 1]).name for args in agents], self.keys[3:5])

    def test_new_case_limit_preserves_existing_prefix_limit(self):
        self.complete_prefix(3)
        result = self.build(limit=3, max_new_cases=1)
        self.assertEqual(result['states'][self.keys[3]]['stage'], 'pending')
        self.assertEqual(self.commands, [])

    def test_case_limits_reject_nonpositive_bool_and_noninteger_before_work(self):
        for name in ('limit', 'max_new_cases'):
            for value in ((-1, True, False, 1.5, '1') if name == 'limit' else (0, -1, True, False, 1.5, '1')):
                with self.subTest(name=name, value=value):
                    with self.assertRaisesRegex(ValueError, name):
                        self.build(**{name: value})
        self.assertEqual(self.commands, [])
        self.assertFalse((self.output / 'experiment.json').exists())

    def test_next_one_does_not_bypass_existing_investigation(self):
        self.complete_prefix(3)
        self.api.dump(self.output / 'cases' / self.keys[7] / 'state.json',
                      {'stage': 'needs_investigation', 'error_type': 'AgentRepeatedToolFailure'})
        result = self.build(limit=None, max_new_cases=1)
        self.assertEqual(result['states'][self.keys[3]]['stage'], 'pending')
        self.assertEqual(self.commands, [])

    def test_next_one_stops_at_failed_preparation_without_starting_next_case(self):
        self.complete_prefix(3)
        with patch.object(self.api, 'prepare_image', side_effect=RuntimeError('preparation failed')):
            result = self.build(limit=None, max_new_cases=1)
        self.assertEqual(result['states'][self.keys[3]]['stage'], 'needs_investigation')
        self.assertEqual(result['states'][self.keys[4]]['stage'], 'pending')
        self.assertEqual(self.commands, [])

    def test_bounded_baseline_binds_execution_guard_source(self):
        policy = self.bounded_policy()
        def execute(args, log, timeout, env=None):
            if args[2] == 'harness.runtime.prepare_images':
                return 1  # 检查冻结基线，不启动 Agent
            self.fail('检查来源绑定不需要 Agent')
        with patch.object(self.api, 'bounded_command', side_effect=execute):
            self.build(execution_policy=policy, max_new_cases=1)
        baseline = json.loads((self.output / 'experiment.json').read_text())
        source = self.api.ROOT / 'harness/runtime/execution_guard.py'
        self.assertEqual(baseline['source_files_sha256'][str(source)], self.api.digest(source))

    def test_default_api_retains_images_after_verifying_container_cleanup(self):
        with patch.object(self.api, 'cleanup_images') as cleanup, \
                patch.object(self.api, 'load_hard_grade', return_value={'status': 'resolved', 'resolved': True}), \
                patch.object(self.api, 'DEFAULT_POLICY', self.bounded_policy()), \
                patch.object(self.api, 'bounded_command', side_effect=lambda args, log, timeout, env=None:
                    0 if args[2] == 'harness.runtime.prepare_images' else self.external_command(args, log, timeout, env)), \
                redirect_stdout(self.stdout):
            result = self.api.build(self.registry, self.output, limit=1)
        self.assertEqual(result['states'][self.keys[0]]['stage'], 'completed')
        self.assertEqual(result['states'][self.keys[0]]['grader_container_cleanup'], 'passed')
        cleanup.assert_not_called()
        baseline = json.loads((self.output / 'experiment.json').read_text())
        self.assertEqual(baseline['image_retention'], 'keep')
        with self.assertRaisesRegex(ValueError, '镜像保留'):
            self.api.build(self.registry, self.output, limit=1, cleanup=True)

    def test_five_minute_policy_forwards_mirror_and_stops_after_timeout(self):
        path = self.bounded_policy()
        value = json.loads(path.read_text())
        value.update(version='gold30-execution-policy-v2', agent_timeout_seconds=300,
                     apt_mirror='https://mirrors.aliyun.com/ubuntu/')
        path.write_text(json.dumps(value))
        def execute(args, log, timeout, env=None):
            self.commands.append(args)
            if args[2] == 'harness.runtime.prepare_images':
                self.assertEqual(args[args.index('--apt-mirror') + 1], value['apt_mirror'])
            elif args[2] == 'harness.runtime.run_gold_task':
                config = json.loads(Path(args[args.index('--config') + 1]).read_text())
                self.assertEqual(config['agent_timeout_seconds'], 300)
                self.write_run(status='failed', termination_reason='AgentWallClockTimeout')
                return 1
            else:
                self.fail('超时任务不得进入判分或下一个任务')
            return 0
        with patch('harness.batch_run.bounded_command', side_effect=execute):
            result = self.build(execution_policy=path)
        self.assert_stopped_at_first(result)
        self.assertEqual(len(self.commands), 2)

    def test_bounded_policy_stops_on_any_failed_run_and_does_not_retry_it(self):
        policy = self.bounded_policy()
        def execute(args, log, timeout, env=None):
            self.commands.append(args)
            if args[2] == 'harness.runtime.run_gold_task':
                self.write_run(status='failed', termination_reason='AgentNoProgressTimeout')
            return 0
        with patch('harness.batch_run.bounded_command', side_effect=execute):
            result = self.build(execution_policy=policy)
            self.assert_stopped_at_first(result)
            self.assertEqual(len(self.commands), 2)  # 镜像准备和一次 Agent 尝试
            self.commands.clear()
            result = self.build(execution_policy=policy)
            self.assert_stopped_at_first(result)
            self.assertEqual(self.commands, [])

    def test_interrupted_active_stage_without_run_directory_never_restarts(self):
        policy = self.bounded_policy()
        for stage in ('preparing_image', 'agent_running', 'official_grading', 'cleaning'):
            with self.subTest(stage=stage):
                path = self.output / 'cases' / self.keys[0] / 'state.json'
                self.api.dump(path, {'stage': stage})
                with patch('harness.batch_run.bounded_command') as execute:
                    result = self.build(execution_policy=policy)
                self.assert_stopped_at_first(result)
                execute.assert_not_called()

    def test_bounded_policy_resumes_exported_patch_without_rerunning_agent(self):
        policy = self.bounded_policy()
        self.write_run()
        calls = []
        def execute(args, log, timeout, env=None):
            calls.append(args[2])
            if args[2] == 'harness.grading.grade_swebench':
                (Path(args[3]) / 'grading').mkdir()
            return 0
        with patch('harness.batch_run.bounded_command', side_effect=execute), \
                patch('harness.batch_run.load_hard_grade', return_value={'status': 'unresolved', 'resolved': False}):
            result = self.build(execution_policy=policy, limit=1)
        self.assertEqual(result['states'][self.keys[0]]['stage'], 'completed')
        self.assertEqual(calls, ['harness.runtime.prepare_images', 'harness.grading.grade_swebench'])
        self.assertEqual(result['valid_official_results'], 1)

    def test_bounded_policy_does_not_mark_invalid_grading_completed(self):
        policy = self.bounded_policy()
        self.write_run()
        def execute(args, log, timeout, env=None):
            if args[2] == 'harness.grading.grade_swebench':
                (Path(args[3]) / 'grading').mkdir()
            return 0
        with patch('harness.batch_run.bounded_command', side_effect=execute), \
                patch('harness.batch_run.load_hard_grade', return_value={'status': 'invalid', 'resolved': None}):
            result = self.build(execution_policy=policy)
        self.assert_stopped_at_first(result)
        self.assertEqual(result['valid_official_results'], 0)

    def test_resume_stops_before_any_work_when_any_case_needs_investigation(self):
        self.write_run()
        # 后续用例也可能拥有超时进程；--limit 不能绕过该限制。
        state = {'stage': 'needs_investigation', 'grader_exit_code': 124,
                 'error_type': 'OfficialGraderOuterTimeout'}
        self.api.dump(self.output / 'cases' / self.keys[5] / 'state.json', state)
        result = self.build()
        self.assertEqual(result['states'][self.keys[0]]['stage'], 'pending')
        self.assertEqual(result['states'][self.keys[5]], state)
        self.assertEqual(self.commands, [])

    def test_existing_run_with_failed_agent_cleanup_stops_without_repayment(self):
        self.write_run(status='failed', container_cleanup='RuntimeError')
        result = self.build()
        self.assert_stopped_at_first(result)
        self.assertEqual(self.commands, [])

    def test_agent_outer_timeout_stops_even_if_it_wrote_run_metadata(self):
        self.agent_exit = 124
        result = self.build()
        self.assert_stopped_at_first(result)
        self.assertEqual(result['states'][self.keys[0]]['agent_exit_code'], 124)
        self.assertEqual(len(self.commands), 1)

    def test_grader_outer_timeout_stops_and_resume_cannot_bypass_it(self):
        self.write_run()
        self.grader_exit = 124
        result = self.build()
        self.assert_stopped_at_first(result)
        count = len(self.commands)
        resumed = self.build()
        self.assert_stopped_at_first(resumed)
        self.assertEqual(len(self.commands), count)

    def test_preparation_exception_stops_even_when_paid_run_already_exists(self):
        for exception in (RuntimeError('resource failure'), KeyError('malformed image metadata')):
            with self.subTest(exception=type(exception).__name__):
                self.write_run()
                with patch.object(self.api, 'prepare_image', side_effect=exception):
                    result = self.build()
                self.assert_stopped_at_first(result)
                self.assertEqual(self.commands, [])
                # 只恢复本测试的夹具状态，以验证下一种异常。
                (self.output / 'cases' / self.keys[0] / 'state.json').unlink()

    def test_exact_official_container_remaining_after_grade_stops_batch(self):
        self.write_run()
        self.container_names = f'sweb.eval.{self.keys[0]}.run-0\n'
        result = self.build()
        self.assert_stopped_at_first(result)
        self.assertEqual(len(self.commands), 1)

    def test_unavailable_docker_inventory_cannot_confirm_grader_cleanup(self):
        self.write_run()
        self.docker_exit = 1
        result = self.build()
        self.assert_stopped_at_first(result)

    def test_other_containers_do_not_block_or_repeat_recorded_agent(self):
        self.write_run()
        self.container_names = (f'sweb.eval.{self.keys[0]}.run-0-extra\n'
                                'user-postgres\n')
        result = self.build()
        self.assertEqual(result['states'][self.keys[0]]['stage'], 'completed')
        self.assertEqual(result['states'][self.keys[1]]['stage'], 'completed')
        agents = [args for args in self.commands if args[2] == 'harness.runtime.run_gold_task']
        self.assertEqual(len(agents), 1)
        self.assertEqual(Path(agents[0][agents[0].index('--output') + 1]).name, self.keys[1])

    def test_model_service_failures_stop_batch_and_preserve_paid_run(self):
        for reason in ('LLMServiceUnavailableError', 'LLMAuthenticationError', 'LLMRateLimitError'):
            with self.subTest(reason=reason):
                self.write_run(status='failed', termination_reason=reason)
                path = self.output / 'runs' / self.keys[0] / 'run.json'
                before = path.read_bytes()
                result = self.build()
                self.assert_stopped_at_first(result)
                self.assertEqual(result['states'][self.keys[0]]['error_type'], reason)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(self.commands, [])
                (self.output / 'cases' / self.keys[0] / 'state.json').unlink()

    def environment_profile(self):
        config = self.root / 'agent-docker' / 'config.json'
        self.api.dump(config, {'currentContext': 'default', 'proxies': {}})
        profile = self.root / 'agent-environment.json'
        self.api.dump(profile, {'DOCKER_CONFIG': str(config.parent), 'DOCKER_HOST': 'unix:///agent.sock'})
        return profile, config

    def test_agent_environment_isolated_from_grader_preparation_cleanup_and_parent(self):
        profile, config = self.environment_profile()
        parent = {'DOCKER_CONFIG': '/parent-config', 'DOCKER_CONTEXT': 'desktop-linux',
                  'DOCKER_HOST': 'unix:///parent.sock', 'PATH': '/usr/bin:/bin'}
        boundaries = []
        with patch.dict(os.environ, parent, clear=True), \
                patch.object(self.api, 'prepare_image', side_effect=lambda *args: boundaries.append(dict(os.environ))), \
                patch.object(self.api, 'cleanup_images', side_effect=lambda *args: boundaries.append(dict(os.environ))):
            result = self.build(agent_environment=profile, cleanup=False)
            self.assertEqual(dict(os.environ), parent)
        self.assertEqual(result['states'][self.keys[1]]['stage'], 'completed')
        self.assertEqual(boundaries, [parent] * 2)
        for args, env in zip(self.commands, self.command_environments):
            if args[2] == 'harness.runtime.run_gold_task':
                self.assertEqual(env['DOCKER_CONFIG'], str(config.parent))
                self.assertEqual(env['DOCKER_HOST'], 'unix:///agent.sock')
                self.assertNotIn('DOCKER_CONTEXT', env)
                self.assertEqual(env['PATH'], parent['PATH'])
            else:
                self.assertIsNone(env)
        baseline = json.loads((self.output / 'experiment.json').read_text())['agent_environment']
        self.assertEqual(baseline['path'], str(profile.resolve()))
        self.assertEqual(baseline['sha256'], hashlib.sha256(profile.read_bytes()).hexdigest())
        self.assertEqual(baseline['docker_config'], {
            'path': str(config.resolve()), 'sha256': hashlib.sha256(config.read_bytes()).hexdigest()})

    def test_environment_whitelist_rejects_unsafe_or_ambiguous_profiles(self):
        profile, _ = self.environment_profile()
        invalid = [json.dumps({'HTTP_PROXY': 'http://unexpected'}),
                   json.dumps({'DOCKER_HOST': 'unix:///agent.sock', 'DOCKER_CONTEXT': 'other'}),
                   json.dumps({'DOCKER_CONFIG': 1}), json.dumps({'DOCKER_HOST': ''}),
                   json.dumps({'DOCKER_CONFIG': 'bad\x00path'}),
                   '{"DOCKER_HOST":"unix:///a.sock","DOCKER_HOST":"unix:///b.sock"}']
        for raw in invalid:
            with self.subTest(profile=raw):
                profile.write_text(raw)
                with self.assertRaises(ValueError):
                    self.build(agent_environment=profile)
                self.assertEqual(self.commands, [])

    def test_environment_null_explicitly_removes_inherited_setting(self):
        profile, config = self.environment_profile()
        self.api.dump(profile, {'DOCKER_CONFIG': str(config.parent), 'DOCKER_CONTEXT': None, 'DOCKER_HOST': None})
        with patch.dict(os.environ, {'DOCKER_CONTEXT': 'inherited', 'DOCKER_HOST': 'unix:///old.sock'}):
            self.build(agent_environment=profile)
        env = self.command_environments[0]
        self.assertNotIn('DOCKER_CONTEXT', env)
        self.assertNotIn('DOCKER_HOST', env)

    def test_no_environment_preserves_legacy_baseline_shape_and_process_inheritance(self):
        self.build()
        baseline = json.loads((self.output / 'experiment.json').read_text())
        self.assertNotIn('agent_environment', baseline)
        self.assertEqual(self.command_environments, [None] * len(self.commands))

    def test_resume_rejects_changed_profile_config_path_or_omitted_environment(self):
        profile, config = self.environment_profile()
        self.build(agent_environment=profile)
        command_count = len(self.commands)
        old_profile, old_config = profile.read_bytes(), config.read_bytes()
        with self.assertRaises(ValueError):
            self.build()
        for changed in (profile, config):
            with self.subTest(changed=changed.name):
                changed.write_bytes(changed.read_bytes() + b'\n')
                with self.assertRaises(ValueError):
                    self.build(agent_environment=profile)
                profile.write_bytes(old_profile)
                config.write_bytes(old_config)
        alternative = self.root / 'other-profile.json'
        alternative.write_bytes(old_profile)
        with self.assertRaises(ValueError):
            self.build(agent_environment=alternative)
        self.assertEqual(len(self.commands), command_count)

    def test_config_mutation_during_preparation_stops_before_agent(self):
        profile, config = self.environment_profile()
        with patch.object(self.api, 'prepare_image', side_effect=lambda *args: config.write_text('{}\n')):
            result = self.build(agent_environment=profile)
        self.assert_stopped_at_first(result)
        self.assertEqual(self.commands, [])

    def test_profile_mutation_during_agent_stops_before_grading(self):
        profile, _ = self.environment_profile()
        def invoke_then_mutate(*args, **kwargs):
            code = self.external_command(*args, **kwargs)
            profile.write_bytes(profile.read_bytes() + b'\n')
            return code
        with patch.object(self.api, 'command', side_effect=invoke_then_mutate):
            result = self.build(agent_environment=profile)
        self.assert_stopped_at_first(result)
        self.assertEqual(len(self.commands), 1)

    def test_public_limit_rejects_negative_before_lock_and_zero_selects_no_work(self):
        with patch.object(self.api, 'bounded_command', return_value=1) as command:
            with self.assertRaisesRegex(ValueError, 'limit'):
                self.api.build(self.registry, self.output, limit=-1)
            command.assert_not_called()
        self.assertFalse(self.output.exists())
        result = self.api.build(self.registry, self.output, limit=0)
        self.assertTrue(all(row['stage'] == 'pending' for row in result['states'].values()))
        self.assertEqual(self.commands, [])
        self.api.prepare_image.assert_not_called()


    def test_api_rejects_cleanup_before_output_image_or_container_work(self):
        for policy in (None, self.bounded_policy()):
            with self.subTest(policy=policy), \
                    patch.object(self.api, 'load_registry', return_value=[]) as registry, \
                    patch.object(self.api, 'prepare_image') as prepare, \
                    patch.object(self.api.subprocess, 'run') as docker:
                with self.assertRaisesRegex(ValueError, '镜像保留'):
                    self.build(cleanup=True, execution_policy=policy)
                registry.assert_not_called()
                prepare.assert_not_called()
                docker.assert_not_called()
                self.assertFalse(self.output.exists())
                self.assertEqual(self.commands, [])


    def test_default_api_retains_images_when_container_cleanup_is_unverified(self):
        self.container_names = f'sweb.eval.{self.keys[0]}.run-0\n'
        result = self.build(limit=1)
        self.assert_stopped_at_first(result)
        self.assertEqual(result['states'][self.keys[0]]['grader_container_cleanup'], 'unverified')
        self.assertEqual([args[2] for args in self.commands],
                         ['harness.runtime.run_gold_task', 'harness.grading.grade_swebench'])




class GoldBatchCommandEnvironmentTests(unittest.TestCase):
    def test_command_passes_environment_to_child_without_changing_parent(self):
        from harness.batch_run import command
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'command.log'
            env = dict(os.environ, DOCKER_HOST='unix:///isolated.sock')
            before = os.environ.get('DOCKER_HOST')
            code = command([sys.executable, '-c', 'import os; print(os.environ["DOCKER_HOST"])'], log, 10, env=env)
            self.assertEqual(code, 0)
            self.assertTrue(log.read_text().rstrip().endswith('unix:///isolated.sock'))
            self.assertEqual(os.environ.get('DOCKER_HOST'), before)


if __name__ == '__main__':unittest.main()
