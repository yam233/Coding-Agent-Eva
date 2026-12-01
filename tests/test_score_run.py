import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from harness.common.paths import ROOT


def make_run(root):
    root.mkdir()
    events = [
        {'id': 'a1', 'kind': 'ActionEvent', 'source': 'agent', 'tool_name': 'terminal', 'tool_call_id': 'c1',
         'action': {'kind': 'TerminalAction', 'command': 'python check.py'}, 'thought': 'PRIVATE_REASONING_NOT_FOR_EXPORT'},
        {'id': 'o1', 'kind': 'ObservationEvent', 'source': 'environment', 'tool_name': 'terminal', 'tool_call_id': 'c1',
         'action_id': 'a1', 'observation': {'kind': 'TerminalObservation', 'exit_code': 1, 'is_error': False}},
        {'id': 'e1', 'kind': 'ConversationErrorEvent', 'source': 'environment', 'code': 'MaxIterationsReached'},
    ]
    run = {'run_id': 'fixture-run', 'instance_id': 'fixture-task', 'status': 'failed',
           'termination_reason': 'MaxIterationsReached', 'config': {'max_iterations': 3},
           'event_counts': {'ActionEvent': 1, 'ObservationEvent': 1, 'ConversationErrorEvent': 1}}
    (root / 'run.json').write_text(json.dumps(run))
    (root / 'events.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))


class ScoreRunTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.grading.score_run'))
        self.api = importlib.import_module('harness.grading.score_run')

    def test_builds_pending_evidence_without_modifying_or_scoring_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run = root / 'run'
            make_run(run)
            original = {p.name: p.read_bytes() for p in run.iterdir()}
            out = root / 'analysis'
            self.api.build(run, out)
            score = json.loads((out / 'score.json').read_text())
            self.assertEqual(score['hard']['status'], 'not_evaluated')
            self.assertIsNone(score['hard_points'])
            self.assertIsNone(score['composite_score'])
            self.assertEqual(score['process']['scored_dimensions'], 0)
            self.assertEqual(score['attribution']['status'], 'pending')
            self.assertEqual(original, {p.name: p.read_bytes() for p in run.iterdir()})
            evidence = json.loads((out / 'evidence.json').read_text())
            self.assertTrue(evidence['trace']['integrity']['structurally_valid'])
            self.assertNotIn('PRIVATE_REASONING_NOT_FOR_EXPORT', (out / 'evidence.json').read_text())
            manifest = json.loads((out / 'manifest.json').read_text())
            for name, wanted in manifest['files_sha256'].items():
                self.assertEqual(hashlib.sha256((out / name).read_bytes()).hexdigest(), wanted)

    def test_review_uses_current_identity_and_real_references(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run = root / 'run'
            make_run(run)
            self.api.build(run, root / 'first')
            review = json.loads((root / 'first/review-template.json').read_text())
            review.update(status='reviewed', reviewer={'id': 'test-reviewer', 'kind': 'agent'},
                          reviewed_at='2026-11-30T16:00:00+08:00')
            review['trace_assessment'] = {'complete_for_scoring': True, 'rationale': 'All fixture events are present'}
            for dimension in review['dimensions'].values():
                dimension['rationale'] = 'Insufficient task evidence in this fixture'
            review['dimensions']['tool_use'].update(status='scored', score=3,
                rationale='Fixture criterion example, not a real model score',
                evidence=[{'event_id': 'a1', 'supports': 'Recorded attempted command'}])
            review['attribution'] = {'status': 'reviewed', 'rationale': 'Known termination, no inferred capability cause',
                'items': [{'tag': 'budget_exhausted', 'role': 'primary', 'rationale': 'Explicit recorded iteration termination',
                    'evidence': [{'source': 'run', 'pointer': '/termination_reason', 'supports': 'Runner termination field'}]}]}
            path = root / 'review.json'
            path.write_text(json.dumps(review))
            self.api.build(run, root / 'reviewed', path)
            score = json.loads((root / 'reviewed/score.json').read_text())
            self.assertEqual(score['review_status'], 'reviewed')
            self.assertEqual(score['process']['scored_dimensions'], 1)
            self.assertIsNone(score['composite_score'])
            self.assertEqual(json.loads((root / 'reviewed/review.json').read_text()), review)
            with (run / 'events.jsonl').open('a') as handle:
                handle.write(json.dumps({'id': 'new', 'kind': 'MessageEvent', 'source': 'agent'}) + '\n')
            with self.assertRaisesRegex(ValueError, 'identity'):
                self.api.build(run, root / 'stale', path)
            self.assertFalse((root / 'stale').exists())

    def test_refuses_existing_output_or_outputs_inside_run_and_datasets(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run = root / 'run'
            make_run(run)
            with self.assertRaises(ValueError):
                self.api.build(run, run / 'new-output')
            with self.assertRaises(ValueError):
                self.api.build(run, ROOT / 'data/processed/rubric-test-output')
            out = root / 'existing'
            out.mkdir()
            with self.assertRaises(FileExistsError):
                self.api.build(run, out)


if __name__ == '__main__':
    unittest.main()
