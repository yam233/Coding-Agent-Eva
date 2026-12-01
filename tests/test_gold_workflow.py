import copy
import importlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from harness.common.paths import ROOT
from harness.datasets.prepare_gold import OUTPUT, PARENT, read_candidates


VERSION_TEXT = '# Versions\n\n## 衍生数据集清单\n\nKEEP OLD\n\n## 实验记录索引\n\n## 版本变更日志\n'


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def json_lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def write_lines(path, rows):
    path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')


def test_run(root, row):
    """Tiny synthetic execution record for workflow tests, never an actual Agent run."""
    path = root / row['instance_id']
    path.mkdir(parents=True)
    events = [
        {'kind': 'ActionEvent', 'id': 'a1', 'source': 'agent', 'tool_name': 'terminal',
         'tool_call_id': 'call1', 'action': {'kind': 'TerminalAction', 'command': 'python local_check.py'}},
        {'kind': 'ObservationEvent', 'id': 'o1', 'source': 'environment', 'tool_name': 'terminal',
         'tool_call_id': 'call1', 'action_id': 'a1',
         'observation': {'kind': 'TerminalObservation', 'exit_code': 1, 'is_error': False}},
        {'kind': 'ConversationErrorEvent', 'id': 'e1', 'source': 'environment', 'code': 'MaxIterationsReached'},
    ]
    run = {'run_id': 'synthetic-workflow-test-' + row['instance_id'], 'instance_id': row['instance_id'],
           'base_commit': row['base_commit'], 'status': 'failed', 'termination_reason': 'MaxIterationsReached',
           'config': {'derived_dataset': PARENT.relative_to(ROOT).as_posix(), 'max_iterations': 3},
           'dataset_manifest': json.loads((PARENT / 'manifest.json').read_text()),
           'event_counts': {'ActionEvent': 1, 'ObservationEvent': 1, 'ConversationErrorEvent': 1}}
    write_json(path / 'run.json', run)
    write_lines(path / 'events.jsonl', events)
    return path


def fill_reviews(wrappers, slot):
    rows = copy.deepcopy(wrappers)
    for i, wrapper in enumerate(rows):
        review = wrapper['review']
        review.update(status='reviewed', reviewer={'id': 'fixture-human-' + slot, 'kind': 'human'},
                      reviewed_at=f'2026-11-0{1 if slot == "A" else 2}T10:00:00+08:00')
        review['annotation_protocol'] = {'round': slot, 'independent': True, 'saw_other_labels': False}
        review['trace_assessment'] = {'complete_for_scoring': True, 'rationale': 'Complete synthetic fixture checked'}
        for dimension in review['dimensions'].values():
            dimension.update(status='scored', score=1 if i < 10 else 3 if i < 20 else 5,
                             rationale='Literal synthetic fixture score, never a real model label',
                             evidence=[{'event_id': 'a1', 'supports': 'Fixture action reference'}])
        review['attribution'] = {'status': 'reviewed', 'rationale': 'Only the known termination is asserted',
            'items': [{'tag': 'budget_exhausted', 'role': 'primary', 'rationale': 'Recorded fixture iteration limit',
                       'evidence': [{'source': 'run', 'pointer': '/termination_reason', 'supports': 'Runner termination'}]}]}
    return rows


class GoldWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.gold.gold_workflow'))
        self.api = importlib.import_module('harness.gold.gold_workflow')
        self.rows, _ = read_candidates(OUTPUT)

    def prepare_fixture(self, root, count=1):
        mapping = {row['instance_id']: None for row in self.rows}
        for row in self.rows[:count]:
            mapping[row['instance_id']] = str(test_run(root / 'runs', row))
        run_map = root / 'run-map.json'
        write_json(run_map, mapping)
        self.api.prepare(run_map, root / 'prepared')
        return root / 'prepared'

    def test_prepare_allows_partial_runs_but_never_invents_labels(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = self.prepare_fixture(root)
            a, b = json_lines(out / 'round-a.jsonl'), json_lines(out / 'round-b.jsonl')
            self.assertEqual(len(a), 1)
            self.assertEqual(a[0]['review']['identity'], b[0]['review']['identity'])
            self.assertIsNone(a[0]['review']['reviewer']['id'])
            self.assertTrue(all(item['score'] is None for item in a[0]['review']['dimensions'].values()))
            self.assertEqual(a[0]['review']['annotation_protocol']['round'], 'A')
            self.assertEqual(b[0]['review']['annotation_protocol']['round'], 'B')
            manifest = json.loads((out / 'manifest.json').read_text())
            self.assertEqual(len(manifest['ready_instance_ids']), 1)
            self.assertEqual(len(manifest['pending_instance_ids']), 29)
            self.assertFalse(manifest['gold_exported'])
            self.assertEqual(json.loads((Path(a[0]['run_dir']) / 'run.json').read_text())['status'], 'failed')

    def test_no_runs_wrong_task_and_wrong_commit_fail_without_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mapping = {row['instance_id']: None for row in self.rows}
            run_map = root / 'map.json'
            write_json(run_map, mapping)
            with self.assertRaisesRegex(ValueError, 'No ready'):
                self.api.prepare(run_map, root / 'none')
            self.assertFalse((root / 'none').exists())
            run = test_run(root / 'runs', self.rows[0])
            mapping[self.rows[0]['instance_id']] = str(run)
            write_json(run_map, mapping)
            metadata = json.loads((run / 'run.json').read_text())
            metadata['base_commit'] = '0' * 40
            write_json(run / 'run.json', metadata)
            with self.assertRaisesRegex(ValueError, 'base_commit'):
                self.api.prepare(run_map, root / 'bad-commit')
            metadata['base_commit'] = self.rows[0]['base_commit']
            metadata['instance_id'] = 'not-selected'
            write_json(run / 'run.json', metadata)
            with self.assertRaises(ValueError):
                self.api.prepare(run_map, root / 'wrong-task')
            self.assertFalse((root / 'wrong-task').exists())

    def test_empty_comparison_is_pending_and_cannot_publish_gold(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            a, b = root / 'a.jsonl', root / 'b.jsonl'
            a.write_text(''); b.write_text('')
            report = self.api.compare(a, b, 'dual_human', root / 'comparison')
            self.assertFalse(report['quality_gate_pass'])
            self.assertEqual(report['status'], 'pending')
            self.assertTrue(all(d['unweighted_kappa']['value'] is None for d in report['dimensions'].values()))
            version = root / 'VERSION.md'
            version.write_text(VERSION_TEXT)
            with self.assertRaisesRegex(ValueError, 'not ready'):
                self.api.finalize(root / 'comparison', root / 'comparison/adjudication-template.json',
                                  root / 'gold', version_path=version)
            self.assertFalse((root / 'gold').exists())
            self.assertEqual(version.read_text(), VERSION_TEXT)

    def test_future_and_stale_reviews_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prepared = self.prepare_fixture(root)
            a, b = fill_reviews(json_lines(prepared / 'round-a.jsonl'), 'A'), fill_reviews(json_lines(prepared / 'round-b.jsonl'), 'B')
            pa, pb = root / 'a.jsonl', root / 'b.jsonl'
            a[0]['review']['reviewed_at'] = '2099-01-01T00:00:00+00:00'
            write_lines(pa, a); write_lines(pb, b)
            with self.assertRaisesRegex(ValueError, 'future'):
                self.api.compare(pa, pb, 'dual_human', root / 'future')
            a[0]['review']['reviewed_at'] = '2026-11-01T10:00:00+08:00'
            a[0]['review']['identity']['events_sha256'] = '0' * 64
            write_lines(pa, a)
            with self.assertRaisesRegex(ValueError, 'identity'):
                self.api.compare(pa, pb, 'dual_human', root / 'stale')
            self.assertFalse((root / 'stale').exists())

    def test_source_tampering_and_protected_output_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            a, b = root / 'a.jsonl', root / 'b.jsonl'
            a.write_text(''); b.write_text('')
            with self.assertRaises(ValueError):
                self.api.compare(a, b, 'dual_human', ROOT / 'data/processed/not-an-analysis')
            self.api.compare(a, b, 'dual_human', root / 'comparison')
            a.write_text('\n')
            version = root / 'VERSION.md'; version.write_text(VERSION_TEXT)
            with self.assertRaisesRegex(ValueError, 'Source'):
                self.api.finalize(root / 'comparison', root / 'comparison/adjudication-template.json',
                                  root / 'gold', version_path=version)
            self.assertFalse((root / 'gold').exists())

    def test_review_cannot_predate_recorded_trajectory_completion(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mapping = {row['instance_id']: None for row in self.rows}
            run = test_run(root / 'runs', self.rows[0])
            metadata = json.loads((run / 'run.json').read_text())
            metadata['finished_at'] = '2026-11-20T10:00:00+08:00'
            write_json(run / 'run.json', metadata)
            mapping[self.rows[0]['instance_id']] = str(run)
            run_map = root / 'map.json'; write_json(run_map, mapping)
            self.api.prepare(run_map, root / 'prepared')
            pa, pb = root / 'a.jsonl', root / 'b.jsonl'
            write_lines(pa, fill_reviews(json_lines(root / 'prepared/round-a.jsonl'), 'A'))
            write_lines(pb, fill_reviews(json_lines(root / 'prepared/round-b.jsonl'), 'B'))
            with self.assertRaisesRegex(ValueError, 'predates'):
                self.api.compare(pa, pb, 'self_repeat', root / 'backdated')
            self.assertFalse((root / 'backdated').exists())

    def test_complete_synthetic_fixture_rounds_publish_thirty_source_validated_labels(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prepared = self.prepare_fixture(root, 30)
            pa, pb = root / 'a.jsonl', root / 'b.jsonl'
            write_lines(pa, fill_reviews(json_lines(prepared / 'round-a.jsonl'), 'A'))
            write_lines(pb, fill_reviews(json_lines(prepared / 'round-b.jsonl'), 'B'))
            report = self.api.compare(pa, pb, 'dual_human', root / 'comparison')
            self.assertTrue(report['quality_gate_pass'])
            decisions = json.loads((root / 'comparison/adjudication-template.json').read_text())
            decisions.update(status='reviewed', adjudicator={'id': 'fixture-arbiter', 'kind': 'human'},
                             reviewed_at='2026-11-03T10:00:00+08:00',
                             participants=['fixture-human-A', 'fixture-human-B', 'fixture-arbiter'],
                             rationale='Synthetic workflow fixture consensus; no real labels produced')
            decision_path = root / 'decisions.json'; write_json(decision_path, decisions)
            version = root / 'VERSION.md'; version.write_text(VERSION_TEXT)
            result = self.api.finalize(root / 'comparison', decision_path, root / 'gold', version_path=version)
            self.assertEqual(result['status'], 'gold_ready')
            labels = json_lines(root / 'gold/gold-labels.jsonl')
            self.assertEqual(len(labels), 30)
            self.assertTrue(all(item['review']['gold_status'] == 'gold' for item in labels))
            self.assertIn('KEEP OLD', version.read_text())
            self.assertIn('6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2', version.read_text())
            self.assertIn('coding-agent-gold-labels-v1', version.read_text())
            self.assertEqual(json.loads((root / 'gold/pre-adjudication-agreement.json').read_text()), report)

    def test_version_target_cannot_mutate_a_historical_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prepared = self.prepare_fixture(root)
            a = fill_reviews(json_lines(prepared / 'round-a.jsonl'), 'A')
            b = fill_reviews(json_lines(prepared / 'round-b.jsonl'), 'B')
            pa, pb = root / 'a.jsonl', root / 'b.jsonl'
            write_lines(pa, a); write_lines(pb, b)
            self.api.compare(pa, pb, 'dual_human', root / 'comparison')
            historical = Path(a[0]['run_dir']) / 'repro/VERSION.md'
            historical.parent.mkdir()
            historical.write_text(VERSION_TEXT)
            with self.assertRaisesRegex(ValueError, 'VERSION.*source'):
                self.api.finalize(root / 'comparison', root / 'comparison/adjudication-template.json',
                                  root / 'gold', version_path=historical)
            self.assertEqual(historical.read_text(), VERSION_TEXT)
            self.assertFalse((root / 'gold').exists())


if __name__ == '__main__':
    unittest.main()
