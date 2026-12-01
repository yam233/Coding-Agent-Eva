import copy
import importlib
import importlib.util
import json
from pathlib import Path
import unittest

from harness.common.paths import ROOT


def regression_rows():
    path = ROOT / 'data/processed/layered-candidate-v2/regression/evaluation.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()]


class GoldSelectionTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.datasets.gold_selection'))
        self.api = importlib.import_module('harness.datasets.gold_selection')

    def test_exact_quotas_and_all_observed_scenes_and_repositories(self):
        result = self.api.select_gold_candidates(regression_rows())
        selected = result['rows']
        self.assertEqual(len(selected), 30)
        self.assertEqual(len({row['instance_id'] for row in selected}), 30)
        self.assertEqual(result['coverage']['difficulty_counts'], {'简单': 9, '中等': 15, '困难': 6})
        self.assertEqual(result['coverage']['candidate_scene_count'], 16)
        self.assertEqual(result['coverage']['covered_scene_count'], 16)
        self.assertEqual(result['coverage']['missing_scene_keys'], [])
        self.assertEqual(result['coverage']['selected_repo_count'], 12)
        self.assertEqual(result['coverage']['missing_repos'], [])

    def test_requires_both_sides_of_each_estimated_difficulty_boundary(self):
        result = self.api.select_gold_candidates(regression_rows())
        anchors = result['boundary_required']
        self.assertEqual([row['proxy_score'] for row in anchors], [1, 2, 3, 4])
        by_id = {row['instance_id']: row for row in result['rows']}
        for anchor in anchors:
            self.assertIn(anchor['instance_id'], by_id)
            self.assertEqual(by_id[anchor['instance_id']]['evaluation_labels']['difficulty']['evidence'][0]['score'],
                             anchor['proxy_score'])
        self.assertEqual(result['coverage']['process_score_balance'], 'not_observed')
        self.assertEqual(result['coverage']['rubric_boundary_coverage'], 'not_verified')

    def test_input_order_independent_and_records_preserved(self):
        rows = regression_rows()
        snapshot = copy.deepcopy(rows)
        forward = self.api.select_gold_candidates(rows)
        reverse = self.api.select_gold_candidates(list(reversed(rows)))
        self.assertEqual(forward, reverse)
        self.assertEqual(rows, snapshot)
        by_id = {row['instance_id']: row for row in rows}
        for selected in forward['rows']:
            self.assertIs(selected, by_id[selected['instance_id']])

    def test_rejects_wrong_size_duplicate_ids_and_missing_anchor(self):
        rows = regression_rows()
        with self.assertRaises(ValueError):
            self.api.select_gold_candidates(rows[:-1])
        duplicate = copy.deepcopy(rows)
        duplicate[-1] = copy.deepcopy(duplicate[0])
        with self.assertRaises(ValueError):
            self.api.select_gold_candidates(duplicate)
        no_boundary = copy.deepcopy(rows)
        for row in no_boundary:
            evidence = row['evaluation_labels']['difficulty']['evidence'][0]
            if evidence['score'] == 1:
                evidence['score'] = 0
        with self.assertRaisesRegex(ValueError, 'boundary'):
            self.api.select_gold_candidates(no_boundary)

    def test_rejects_inconsistent_proxy_labels_and_insufficient_hard_capacity(self):
        rows = regression_rows()
        rows[0]['evaluation_labels']['difficulty']['evidence'][0]['score'] = True
        with self.assertRaises(ValueError):
            self.api.select_gold_candidates(rows)
        rows = regression_rows()
        rows[0]['evaluation_labels']['difficulty']['value'] = '困难'
        with self.assertRaises(ValueError):
            self.api.select_gold_candidates(rows)
        rows = regression_rows()
        hard = [row for row in rows if row['evaluation_labels']['difficulty']['value'] == '困难']
        for row in hard[5:]:
            row['evaluation_labels']['difficulty']['value'] = '简单'
            row['evaluation_labels']['difficulty']['evidence'][0]['score'] = 0
        with self.assertRaisesRegex(ValueError, 'Insufficient'):
            self.api.select_gold_candidates(rows)


if __name__ == '__main__':
    unittest.main()
