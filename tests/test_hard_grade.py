import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch


PIN = '726c5461e2ef52d83cf1ea2107870a8bb3328d57'


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + '\n')


class HardGradeTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.grading.hard_grade'))
        self.api = importlib.import_module('harness.grading.hard_grade')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run_dir = self.root / 'outputs/run-1'
        self.dataset = self.root / 'data/processed/sample'
        self.report_path = self.run_dir / 'grading/logs/report.json'
        self.instance = 'demo__repo-1'
        self.diff = 'diff --git a/example.py b/example.py\n'
        self.dataset.mkdir(parents=True)
        save(self.dataset / 'evaluation.jsonl', {
            'instance_id': self.instance, 'FAIL_TO_PASS': '["fix"]', 'PASS_TO_PASS': ['keep'],
        })
        manifest = {
            'source': {'dataset_id': 'princeton-nlp/SWE-bench_Lite', 'split': 'test',
                       'revision': '6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2'},
            'files_sha256': {'evaluation.jsonl': hashlib.sha256((self.dataset / 'evaluation.jsonl').read_bytes()).hexdigest()},
        }
        save(self.dataset / 'manifest.json', manifest)
        self.run = {
            'run_id': 'run-1', 'instance_id': self.instance, 'status': 'patch_exported',
            'container_cleanup': 'passed', 'patch_sha256': hashlib.sha256(self.diff.encode()).hexdigest(),
            'config': {'derived_dataset': 'data/processed/sample'}, 'dataset_manifest': manifest,
        }
        self.invocation = {
            'swebench_version': '4.1.0', 'source_commit': PIN, 'exit_code': 0,
            'evaluation_completed': True, 'instance_reports': ['logs/report.json'],
            'resolved': True, 'patch_successfully_applied': True,
            'command': [str(self.root / '.venv-swebench/bin/python'), '-m',
                        'swebench.harness.run_evaluation',
                        '--dataset_name', str(self.dataset / 'evaluation.jsonl'),
                        '--split', 'test', '--predictions_path', str(self.run_dir / 'predictions.jsonl'),
                        '--instance_ids', self.instance, '--run_id', 'run-1', '--max_workers', '1'],
        }
        self.report = {
            'resolved': True, 'patch_is_None': False, 'patch_exists': True,
            'patch_successfully_applied': True,
            'tests_status': {
                'FAIL_TO_PASS': {'success': ['fix'], 'failure': []},
                'PASS_TO_PASS': {'success': ['keep'], 'failure': []},
            },
        }
        save(self.run_dir / 'predictions.jsonl', {'instance_id': self.instance, 'model_patch': self.diff})
        (self.run_dir / 'patch.diff').write_text(self.diff)
        self.flush()

    def flush(self):
        save(self.run_dir / 'run.json', self.run)
        save(self.run_dir / 'grading/invocation.json', self.invocation)
        save(self.report_path, {self.instance: self.report})

    def load(self):
        with patch.object(self.api, 'ROOT', self.root):
            return self.api.load_hard_grade(self.run_dir, self.run)

    def test_imports_resolved_with_counts_and_evidence(self):
        got = self.load()
        self.assertEqual(got['status'], 'resolved')
        self.assertIs(got['resolved'], True)
        self.assertEqual(got['test_counts']['FAIL_TO_PASS'], {'success': 1, 'failure': 0, 'total': 1})
        self.assertEqual(got['official_report_path'], 'grading/logs/report.json')
        self.assertIn('grading/logs/report.json', got['source_files'])
        self.assertIn('predictions.jsonl', got['source_files'])

    def test_cost_report_coalesces_identical_official_run_at_either_path_order(self):
        from harness.cost_report import build_report
        from harness.runtime.usage import BudgetLedger
        from tests.test_usage import policy
        ledger = BudgetLedger(policy(), output=self.run_dir)
        ledger.reserve(40, 10, '1.1')
        ledger.settle('1.1', {'prompt_tokens': 15, 'completion_tokens': 2, 'cost': 0.58})
        ledger.persist_summary()
        self.run.update(usage_summary_file='usage-summary.json',
                        usage_summary_sha256=hashlib.sha256((self.run_dir / 'usage-summary.json').read_bytes()).hexdigest())
        self.flush()
        with patch.object(self.api, 'ROOT', self.root):
            for name in ('aaa-copy', 'zzz-copy'):
                archive = self.root / name
                shutil.copytree(self.run_dir, archive)
                standalone, = build_report(runs=[archive])['agent']
                self.assertEqual(standalone['records'][0]['hard_status'], 'invalid')
                self.assertIsNone(standalone['observed_cost_per_pass_usd'])
                for pair in ([archive, self.run_dir], [self.run_dir, archive]):
                    with self.subTest(pair=pair):
                        group, = build_report(runs=pair)['agent']
                        self.assertEqual((group['runs'], group['attempts'], group['distinct_resolved']), (1, 1, 1))
                        self.assertEqual(group['observed_cost_per_pass_usd'], 0.58)
                        self.assertEqual(group['records'][0]['source_run'], str(self.run_dir.resolve()))

    def test_cost_report_rejects_different_grading_inputs_and_reports_in_relocated_copies(self):
        from harness.cost_report import build_report
        archive = self.root / 'first'
        other = self.root / 'second'
        for folder in (archive, other):
            shutil.copytree(self.run_dir, folder)
        with patch.object(self.api, 'ROOT', self.root):
            for name in ('grading/invocation.json', 'predictions.jsonl', 'patch.diff', 'grading/logs/report.json'):
                path = other / name
                original = path.read_bytes()
                path.write_bytes(original + b' ')
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'Conflicting Agent'):
                    build_report(runs=[archive, other])
                path.write_bytes(original)

    def test_imports_unresolved_without_subjective_override(self):
        self.report['resolved'] = self.invocation['resolved'] = False
        self.report['tests_status']['FAIL_TO_PASS'] = {'success': [], 'failure': ['fix']}
        self.flush()
        got = self.load()
        self.assertEqual(got['status'], 'unresolved')
        self.assertIs(got['resolved'], False)

    def test_empty_pass_to_pass_is_valid_when_declared_empty(self):
        row = json.loads((self.dataset / 'evaluation.jsonl').read_text())
        row['PASS_TO_PASS'] = []
        save(self.dataset / 'evaluation.jsonl', row)
        self.run['dataset_manifest']['files_sha256']['evaluation.jsonl'] = hashlib.sha256((self.dataset / 'evaluation.jsonl').read_bytes()).hexdigest()
        save(self.dataset / 'manifest.json', self.run['dataset_manifest'])
        self.report['tests_status']['PASS_TO_PASS'] = {'success': [], 'failure': []}
        self.flush()
        self.assertEqual(self.load()['status'], 'resolved')

    def test_absent_or_incomplete_grading_is_not_a_failed_task(self):
        (self.run_dir / 'grading/invocation.json').unlink()
        got = self.load()
        self.assertEqual(got['status'], 'not_evaluated')
        self.assertIsNone(got['resolved'])
        self.report['resolved'] = self.invocation['resolved'] = False
        del self.report['tests_status']
        self.invocation['evaluation_completed'] = False
        self.flush()
        got = self.load()
        self.assertEqual(got['status'], 'not_evaluated')
        self.assertIsNone(got['resolved'])
        self.assertIs(got['official_reported_resolved'], False)
        self.report_path.unlink()
        self.assertEqual(self.load()['status'], 'not_evaluated')

    def test_rejects_inconsistent_or_wrong_instance_reports(self):
        self.report['tests_status']['PASS_TO_PASS']['success'] = []
        self.flush()
        self.assertEqual(self.load()['status'], 'invalid')
        self.report['tests_status']['PASS_TO_PASS']['success'] = ['keep']
        self.flush()
        save(self.report_path, {'other__repo-9': self.report})
        self.assertEqual(self.load()['status'], 'invalid')

    def test_rejects_nonboolean_and_contradictory_official_flags(self):
        for value in ('false', 0, None):
            self.report['resolved'] = value
            self.flush()
            self.assertEqual(self.load()['status'], 'invalid')
        self.report['resolved'] = False
        self.invocation['resolved'] = False
        self.flush()
        self.assertEqual(self.load()['status'], 'invalid')

    def test_rejects_patch_dataset_and_version_mismatch(self):
        save(self.run_dir / 'predictions.jsonl', {'instance_id': self.instance, 'model_patch': 'changed'})
        self.assertEqual(self.load()['status'], 'invalid')
        save(self.run_dir / 'predictions.jsonl', {'instance_id': self.instance, 'model_patch': self.diff})
        self.invocation['source_commit'] = 'other'
        self.flush()
        self.assertEqual(self.load()['status'], 'invalid')
        self.invocation['source_commit'] = PIN
        self.flush()
        (self.dataset / 'evaluation.jsonl').write_text('{}\n')
        self.assertEqual(self.load()['status'], 'invalid')

    def test_rejects_report_path_traversal_and_symlink_escape(self):
        self.invocation['instance_reports'] = ['../outside.json']
        self.flush()
        self.assertEqual(self.load()['status'], 'invalid')
        self.invocation['instance_reports'] = ['logs/report.json']
        self.flush()
        outside = self.root / 'outside.json'
        save(outside, {self.instance: self.report})
        self.report_path.unlink()
        self.report_path.symlink_to(outside)
        self.assertEqual(self.load()['status'], 'invalid')

    def test_duplicate_or_overlapping_test_ids_are_invalid(self):
        for group in ({'success': ['fix', 'fix'], 'failure': []},
                      {'success': ['fix'], 'failure': ['fix']},
                      {'success': '["fix"]', 'failure': []}):
            self.report['tests_status']['FAIL_TO_PASS'] = group
            self.flush()
            self.assertEqual(self.load()['status'], 'invalid')

    def test_unexported_and_synthetic_are_not_officially_scored(self):
        self.run['status'] = 'failed'
        self.flush()
        self.assertEqual(self.load()['status'], 'not_evaluated')
        self.run['status'] = 'patch_exported'
        self.run['instance_id'] = 'syn-security-001'
        self.flush()
        self.assertEqual(self.load()['status'], 'not_evaluated')

    def test_rejects_copied_grading_command_from_another_run_or_dataset(self):
        original = list(self.invocation['command'])
        substitutions = {
            '--predictions_path': str(self.root / 'outputs/other-run/predictions.jsonl'),
            '--run_id': 'other-run', '--instance_ids': 'demo__repo-2',
            '--dataset_name': str(self.root / 'data/processed/other/evaluation.jsonl'),
            '--split': 'dev',
        }
        for flag, value in substitutions.items():
            with self.subTest(flag=flag):
                self.invocation['command'] = list(original)
                self.invocation['command'][original.index(flag) + 1] = value
                self.flush()
                self.assertEqual(self.load()['status'], 'invalid')
        self.invocation['command'] = list(original)
        self.invocation['command'].insert(original.index('--instance_ids') + 2, 'demo__repo-2')
        self.flush()
        self.assertEqual(self.load()['status'], 'invalid')

    def test_requires_unique_complete_command_binding_flags(self):
        original = list(self.invocation['command'])
        for flag in ('--predictions_path', '--run_id', '--instance_ids', '--dataset_name', '--split'):
            index = original.index(flag)
            for command in (original[:index] + original[index + 2:],
                            original + original[index:index + 2],
                            original + [flag + '=' + original[index + 1]]):
                with self.subTest(flag=flag, command=command):
                    self.invocation['command'] = command
                    self.flush()
                    self.assertEqual(self.load()['status'], 'invalid')
        self.invocation.pop('command')
        self.flush()
        self.assertEqual(self.load()['status'], 'invalid')

    def test_rejects_wrong_module_and_ambiguous_abbreviated_critical_option(self):
        original = list(self.invocation['command'])
        for command in (['sh', '-c', 'python -m swebench.harness.run_evaluation'],
                        [original[0], '-m', 'another.grader', *original[3:]],
                        original + ['--predictions_pat', str(self.root / 'other.jsonl')],
                        'python -m swebench.harness.run_evaluation'):
            self.invocation['command'] = command
            self.flush()
            self.assertEqual(self.load()['status'], 'invalid')

    def test_relative_command_paths_resolve_from_grading_working_directory(self):
        command = self.invocation['command']
        command[command.index('--predictions_path') + 1] = '../predictions.jsonl'
        command[command.index('--dataset_name') + 1] = '../../../data/processed/sample/evaluation.jsonl'
        self.flush()
        self.assertEqual(self.load()['status'], 'resolved')


if __name__ == '__main__':
    unittest.main()
