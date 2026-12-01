"""Synthetic workflow checks; no real Agent execution or model calls."""
import copy
import importlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from harness.grading.coding_rubric import DIMENSIONS
from harness.datasets.prepare_gold import read_candidates
from tests.test_gold_workflow import test_run, write_json


def reply():
    return {'trace_assessment': {'complete_for_scoring': True, 'rationale': 'Synthetic full fixture'},
            'dimensions': {name: {'status': 'scored', 'rationale': 'Synthetic criterion evidence',
                'evidence': [{'event_id': 'a1', 'supports': 'Recorded command'}], 'score': 3}
                for name in DIMENSIONS},
            'attribution': {'status': 'reviewed', 'rationale': 'Explicit fixture termination',
                'items': [{'tag': 'budget_exhausted', 'role': 'primary', 'rationale': 'Known limit',
                    'evidence': [{'source': 'run', 'pointer': '/termination_reason', 'supports': 'Limit reached'}]}]}}


class JudgeRunTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.grading.judge.judge_run'))
        self.api = importlib.import_module('harness.grading.judge.judge_run')
        self.row = read_candidates()[0][0]

    def fixture(self, root):
        run = test_run(root / 'runs', self.row)
        events = [json.loads(line) for line in (run / 'events.jsonl').read_text().splitlines()]
        events[1]['observation']['content'] = [{'type': 'text', 'text': 'Synthetic failing local check'}]
        (run / 'events.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))
        return run

    def test_prepare_binds_original_issue_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); run = self.fixture(root)
            before = {p.name: p.read_bytes() for p in run.iterdir()}
            result = self.api.prepare(run, root / 'prepared')
            self.assertEqual(result['status'], 'request_prepared')
            task = json.loads((root / 'prepared/task.json').read_text())
            self.assertEqual(set(task), {'instance_id', 'repo', 'base_commit', 'problem_statement'})
            self.assertEqual(task['problem_statement'], self.row['problem_statement'])
            self.assertEqual(before, {p.name: p.read_bytes() for p in run.iterdir()})
            self.assertEqual((root / 'prepared/events.jsonl').read_bytes(), before['events.jsonl'])
            self.assertFalse((root / 'prepared/review.json').exists())

    def test_replay_outputs_machine_candidate_never_gold(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); run = self.fixture(root)
            source = root / 'response.json'; write_json(source, reply())
            with patch('harness.grading.judge.judge_run.request_completion') as client:
                result = self.api.run(run, root / 'scored', response_path=source)
            client.assert_not_called()
            self.assertEqual(result['mode'], 'replay')
            self.assertEqual(result['status'], 'scored_candidate')
            review = json.loads((root / 'scored/review.json').read_text())
            score = json.loads((root / 'scored/score.json').read_text())
            self.assertEqual(review['reviewer']['kind'], 'agent')
            self.assertNotIn('gold_status', review)
            self.assertIsNone(score['hard']['resolved'])
            self.assertIsNone(score['composite_score'])
            self.assertFalse(result['calibrated'])

    def test_invalid_reply_preserves_hard_and_records_needs_review(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); run = self.fixture(root)
            source = root / 'response.json'; write_json(source, {'hard': {'resolved': True}})
            result = self.api.run(run, root / 'failed', response_path=source)
            self.assertEqual(result['status'], 'needs_review')
            self.assertFalse((root / 'failed/review.json').exists())
            self.assertIsNone(json.loads((root / 'failed/score.json').read_text())['composite_score'])

    def test_rejects_wrong_commit_and_existing_or_protected_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); run = self.fixture(root)
            with self.assertRaises(ValueError):
                self.api.prepare(run, run / 'nested')
            with self.assertRaises(FileExistsError):
                self.api.prepare(run, run)
            metadata = json.loads((run / 'run.json').read_text())
            metadata['base_commit'] = 'different'
            write_json(run / 'run.json', metadata)
            with self.assertRaisesRegex(ValueError, 'base_commit'):
                self.api.prepare(run, root / 'bad')
            self.assertFalse((root / 'bad').exists())

    def test_live_error_does_not_leak_exception_body(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); run = self.fixture(root)
            with patch('harness.grading.judge.judge_run.request_completion', side_effect=RuntimeError('SECRET_SENTINEL')):
                result = self.api.run(run, root / 'failed', cache_dir=root / 'cache')
            self.assertEqual(result['status'], 'needs_review')
            self.assertNotIn('SECRET_SENTINEL', ''.join(p.read_text() for p in (root / 'failed').rglob('*') if p.is_file()))

    def test_source_changed_during_call_is_not_published(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); run = self.fixture(root)
            def changed(*args, before_send):
                before_send()
                with (run / 'events.jsonl').open('a') as out:
                    out.write('{}\n')
                return {'content': json.dumps(reply()), 'model': 'deepseek-v4-pro', 'usage': {}}
            with patch('harness.grading.judge.judge_run.request_completion', side_effect=changed):
                with self.assertRaisesRegex(ValueError, 'changed'):
                    self.api.run(run, root / 'bad', cache_dir=root / 'cache')
            self.assertFalse((root / 'bad').exists())

    def test_config_cannot_change_between_loading_and_binding_hash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); run = self.fixture(root)
            config_path = root / 'config.json'
            config_path.write_bytes(self.api.CONFIG_PATH.read_bytes())
            original_load = self.api.load_config
            def changed(path):
                loaded = original_load(path)
                different = copy.deepcopy(loaded)
                different['model_id'] = 'changed-model'
                write_json(path, different)
                return loaded
            with patch('harness.grading.judge.judge_run.load_config', side_effect=changed):
                with self.assertRaisesRegex(ValueError, 'config.*changed|Source changed'):
                    self.api.prepare(run, root / 'bad', config_path)
            self.assertFalse((root / 'bad').exists())

    def test_context_limit_never_calls_model_or_invents_scores(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); run = self.fixture(root)
            config = self.api.load_config()
            config['max_input_bytes'] = 10
            config_path = root / 'config.json'; write_json(config_path, config)
            with patch('harness.grading.judge.judge_run.request_completion') as client:
                result = self.api.run(run, root / 'limited', config_path)
            client.assert_not_called()
            self.assertEqual(result['status'], 'needs_review')
            self.assertFalse((root / 'limited/review.json').exists())

    def test_official_grade_is_delegated_and_existing_directory_not_reused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); run = self.fixture(root)
            metadata = {'status': 'patch_exported', 'config': {'evaluation_timeout_seconds': 100}}
            with patch('harness.grading.judge.judge_run.subprocess.run') as call, patch.object(Path, 'is_file', return_value=True):
                call.return_value.returncode = 0
                self.api._grade(run, metadata)
                argv = call.call_args[0][0]
                self.assertEqual(argv[1:3], ['-m', 'harness.grading.grade_swebench'])
                self.assertEqual(argv[3], str(run))
                (run / 'grading').mkdir()
                call.reset_mock()
                self.api._grade(run, metadata)
                call.assert_not_called()

    def test_official_timeout_is_safe_per_case_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); run = self.fixture(root)
            metadata = {'status': 'patch_exported', 'config': {'evaluation_timeout_seconds': 1}}
            error = subprocess.TimeoutExpired(['not-for-display'], 601, output='SECRET_SENTINEL')
            with patch('harness.grading.judge.judge_run.subprocess.run', side_effect=error), patch.object(Path, 'is_file', return_value=True):
                with self.assertRaisesRegex(RuntimeError, 'timed out') as caught:
                    self.api._grade(run, metadata)
            self.assertNotIn('SECRET_SENTINEL', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
