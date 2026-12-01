"""Batch orchestration uses tiny synthetic metadata and a fake Judge runner."""

import importlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from harness.common.paths import ROOT


class JudgeBatchTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.grading.judge.judge_batch'))
        self.api = importlib.import_module('harness.grading.judge.judge_batch')
        self.calls = []
        # These fixtures intentionally contain only instance IDs and exercise orchestration.
        admission = patch.object(self.api.policy, 'Admission')
        admission.start()
        self.addCleanup(admission.stop)

    def fixture(self, root, instance_id, directory=None):
        folder = root / 'runs' / (directory or instance_id)
        folder.mkdir(parents=True)
        (folder / 'run.json').write_text(json.dumps({'instance_id': instance_id}), encoding='utf-8')
        return folder

    def mapping(self, root, value):
        path = root / 'run-map.json'
        path.write_text(json.dumps(value), encoding='utf-8')
        return path

    def runner(self, run_dir, output, config_path, grade_if_missing=False, **kwargs):
        instance_id = json.loads((Path(run_dir) / 'run.json').read_text())['instance_id']
        self.calls.append((instance_id, Path(output).name, grade_if_missing))
        if instance_id == 'failure':
            raise RuntimeError('SECRET_PROVIDER_BODY')
        Path(output).mkdir(parents=True)
        manifest = {'identity': {'instance_id': instance_id},
                    'source_run_dir': str(Path(run_dir).resolve()),
                    'status': 'needs_review' if instance_id == 'review' else 'scored_candidate'}
        (Path(output) / 'manifest.json').write_text(json.dumps(manifest))
        return manifest

    def test_sequential_results_and_only_scored_cases_enter_calibration_map(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mapping = self.mapping(root, {name: str(self.fixture(root, name)) for name in ('review', 'success', 'failure')} | {'pending': None})
            output = root / 'batch'
            with patch('harness.grading.judge.judge_batch.judge_run.run', side_effect=self.runner):
                manifest = self.api.build(mapping, output, grade_if_missing=True)
            self.assertEqual([call[0] for call in self.calls], ['failure', 'review', 'success'])
            self.assertTrue(all(call[2] for call in self.calls))
            report = json.loads((output / 'batch-report.json').read_text())
            self.assertEqual(report['counts'], {'requested': 4, 'attempted': 3,
                                               'scored_candidate': 1, 'needs_review': 1,
                                               'failed': 1, 'pending': 1})
            judge_map = json.loads((output / 'judge-map.json').read_text())
            self.assertEqual(set(judge_map), {'success'})
            self.assertTrue(Path(judge_map['success']).is_relative_to(output.resolve()))
            self.assertTrue((Path(judge_map['success']) / 'manifest.json').is_file())
            self.assertFalse(manifest['calibrated'])
            self.assertNotIn('SECRET_PROVIDER_BODY', ''.join(p.read_text() for p in output.rglob('*') if p.is_file()))

    def test_empty_or_pending_map_never_calls_model(self):
        for items in ({}, {'waiting': None}):
            with self.subTest(items=items), tempfile.TemporaryDirectory() as td:
                root = Path(td); mapping = self.mapping(root, items)
                with patch('harness.grading.judge.judge_batch.judge_run.run') as runner:
                    result = self.api.build(mapping, root / 'batch')
                runner.assert_not_called()
                self.assertEqual(result['counts']['attempted'], 0)
                self.assertEqual(result['counts']['pending'], len(items))
                self.assertEqual(json.loads((root / 'batch/judge-map.json').read_text()), {})

    def test_official_timeout_keeps_prior_results_and_continues(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mapping = self.mapping(root, {name: str(self.fixture(root, name))
                                         for name in ('a-success', 'b-timeout', 'c-success')})
            def runner(run_dir, output, config_path, grade_if_missing=False, **kwargs):
                if Path(run_dir).name == 'b-timeout':
                    self.api.judge_run._grade(Path(run_dir), {'status': 'patch_exported', 'config': {}})
                return self.runner(run_dir, output, config_path, grade_if_missing)
            error = subprocess.TimeoutExpired(['grader'], 600, output='SECRET_PROVIDER_BODY')
            with patch('harness.grading.judge.judge_batch.judge_run.run', side_effect=runner), \
                    patch('harness.grading.judge.judge_run.subprocess.run', side_effect=error):
                result = self.api.build(mapping, root / 'batch', grade_if_missing=True)
            self.assertEqual(result['counts']['scored_candidate'], 2)
            self.assertEqual(result['counts']['failed'], 1)
            saved = json.loads((root / 'batch/judge-map.json').read_text())
            self.assertEqual(set(saved), {'a-success', 'c-success'})
            self.assertTrue(all((Path(p) / 'manifest.json').is_file() for p in saved.values()))

    def test_bad_local_input_is_recorded_and_other_valid_cases_complete(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wrong = self.fixture(root, 'actual', 'mismatch')
            valid = self.fixture(root, 'valid')
            mapping = self.mapping(root, {'expected': str(wrong), 'missing': str(root / 'missing'), 'valid': str(valid)})
            with patch('harness.grading.judge.judge_batch.judge_run.run', side_effect=self.runner):
                self.api.build(mapping, root / 'batch')
            report = json.loads((root / 'batch/batch-report.json').read_text())
            self.assertEqual(report['counts']['failed'], 2)
            self.assertEqual([c[0] for c in self.calls], ['valid'])
            failed = [row for row in report['cases'] if row['status'] == 'failed']
            self.assertTrue(all(row['stage'] == 'preflight' for row in failed))

    def test_all_source_paths_are_checked_before_first_model_request(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            first = self.fixture(root, 'a-first')
            last = self.fixture(root, 'z-last')
            mapping = self.mapping(root, {'a-first': str(first), 'z-last': str(last)})
            with patch('harness.grading.judge.judge_batch.judge_run.run') as runner:
                with self.assertRaises(ValueError):
                    self.api.build(mapping, last / 'nested-output')
            runner.assert_not_called()

    def test_existing_and_data_outputs_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); mapping = self.mapping(root, {})
            with self.assertRaises(FileExistsError):
                self.api.build(mapping, root)
            with self.assertRaises(ValueError):
                self.api.build(mapping, ROOT / 'data' / 'unused-batch-output-for-test')

    def test_run_map_or_config_change_during_calls_prevents_publication(self):
        for mutate in ('map', 'config'):
            with self.subTest(mutate=mutate), tempfile.TemporaryDirectory() as td:
                root = Path(td); run = self.fixture(root, 'valid')
                mapping = self.mapping(root, {'valid': str(run)})
                config = root / 'config.json'
                config.write_bytes(self.api.judge_run.CONFIG_PATH.read_bytes())
                def changed(*args, **kwargs):
                    result = self.runner(*args, **kwargs)
                    path = mapping if mutate == 'map' else config
                    path.write_text(path.read_text() + '\n')
                    return result
                with patch('harness.grading.judge.judge_batch.judge_run.run', side_effect=changed):
                    with self.assertRaisesRegex(ValueError, 'changed'):
                        self.api.build(mapping, root / 'batch', config)
                self.assertFalse((root / 'batch').exists())

    def test_instance_names_never_become_output_paths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); instance_id = '../../path-escape'
            run = self.fixture(root, instance_id, 'safe-run-directory')
            mapping = self.mapping(root, {instance_id: str(run)})
            with patch('harness.grading.judge.judge_batch.judge_run.run', side_effect=self.runner):
                self.api.build(mapping, root / 'batch')
            self.assertRegex(self.calls[0][1], r'^\d{4}$')
            judged = json.loads((root / 'batch/judge-map.json').read_text())
            self.assertTrue(Path(judged[instance_id]).is_relative_to((root / 'batch').resolve()))

    def test_returned_wrong_identity_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); run = self.fixture(root, 'valid')
            mapping = self.mapping(root, {'valid': str(run)})
            def wrong(*args, **kwargs):
                result = self.runner(*args, **kwargs)
                result['identity']['instance_id'] = 'other'
                return result
            with patch('harness.grading.judge.judge_batch.judge_run.run', side_effect=wrong):
                manifest = self.api.build(mapping, root / 'batch')
            self.assertEqual(manifest['counts']['failed'], 1)
            self.assertEqual(json.loads((root / 'batch/judge-map.json').read_text()), {})

    def test_duplicate_map_keys_and_malformed_values_fail_before_calls(self):
        for raw in ('{"same":null,"same":null}', '[]', '{"x":true}'):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as td:
                root = Path(td); mapping = root / 'map.json'; mapping.write_text(raw)
                with patch('harness.grading.judge.judge_batch.judge_run.run') as runner:
                    with self.assertRaises(ValueError):
                        self.api.build(mapping, root / 'batch')
                runner.assert_not_called()


if __name__ == '__main__':
    unittest.main()
