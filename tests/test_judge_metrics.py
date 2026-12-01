import copy
import importlib
import importlib.util
import unittest

from tests.test_gold_adjudication import reviews


def fixture_reviews():
    gold, judge = reviews()
    for row in gold:
        row['gold_status'] = 'gold'
    for row in judge:
        row['reviewer'] = {'id': 'fixture-judge', 'kind': 'agent'}
        row.pop('annotation_protocol')
    return gold, judge


class JudgeMetricsTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.grading.judge.judge_metrics'))
        self.api = importlib.import_module('harness.grading.judge.judge_metrics')

    def test_ordinal_alpha_matches_hand_computed_nonuniform_frequency_distance(self):
        result = self.api.krippendorff_alpha([1, 1, 2, 5], [1, 2, 2, 5])
        self.assertAlmostEqual(result['value'], .79)
        self.assertEqual(result['n_paired'], 4)
        self.assertEqual(result['n_ratings'], 8)
        self.assertEqual(result['distance_matrix'][0][4], 30.25)
        self.assertAlmostEqual(self.api.krippendorff_alpha([1, 1, 2], [1, 2, 2])['value'], 4 / 9)

    def test_missing_constant_empty_and_invalid_ratings_are_explicit(self):
        result = self.api.krippendorff_alpha([1, None, 2], [1, 5, 2])
        self.assertEqual(result['value'], 1)
        self.assertEqual(result['n_paired'], 2)
        self.assertEqual(result['excluded_units'], [1])
        for left, right in [([], []), ([1], [1]), ([3, 3], [3, 3]), ([None], [5])]:
            self.assertIsNone(self.api.krippendorff_alpha(left, right)['value'])
        for left, right in [([True], [1]), ([1.0], [1]), ([0], [1]), ([1], []), ([6], [1])]:
            with self.assertRaises(ValueError):
                self.api.krippendorff_alpha(left, right)

    def test_alpha_is_symmetric_order_independent_and_can_be_negative(self):
        left, right = [1, 1, 2, 5], [1, 2, 2, 5]
        value = self.api.krippendorff_alpha(left, right)['value']
        self.assertEqual(self.api.krippendorff_alpha(right, left)['value'], value)
        self.assertEqual(self.api.krippendorff_alpha(left[::-1], right[::-1])['value'], value)
        self.assertLess(self.api.krippendorff_alpha([1, 5], [5, 1])['value'], 0)

    def test_perfect_calibration_reports_four_dimensions_without_claiming_replacement(self):
        gold, judge = fixture_reviews()
        original = copy.deepcopy((gold, judge))
        report = self.api.compare_judge_reviews(gold, judge)
        self.assertTrue(report['calibration_pass'])
        self.assertFalse(report['full_replacement_approved'])
        for value in report['dimensions'].values():
            self.assertEqual(value['exact_agreement'], 1)
            self.assertEqual(value['ordinal_alpha']['value'], 1)
            self.assertEqual(value['n_paired'], 30)
        self.assertEqual((gold, judge), original)

    def test_abstention_counts_against_gold_denominator_and_all_four_dimensions_gate(self):
        gold, judge = fixture_reviews()
        for row in judge[:5]:
            row['dimensions']['planning'].update(status='insufficient_evidence', score=None)
        report = self.api.compare_judge_reviews(gold, judge)
        planning = report['dimensions']['planning']
        self.assertEqual(planning['n_paired'], 25)
        self.assertAlmostEqual(planning['exact_agreement'], 25 / 30)
        self.assertEqual(planning['paired_exact_agreement'], 1)
        self.assertFalse(report['calibration_pass'])
        self.assertEqual(planning['abstained_or_missing'], 5)

    def test_missing_judge_rows_and_low_numeric_coverage_never_pass(self):
        gold, judge = fixture_reviews()
        partial = self.api.compare_judge_reviews(gold, judge[:-1])
        self.assertFalse(partial['calibration_pass'])
        self.assertEqual(partial['counts']['missing_judge'], ['task-29'])
        for rows in (gold, judge):
            for row in rows[:11]:
                row['dimensions']['debugging'].update(status='not_applicable', score=None)
        report = self.api.compare_judge_reviews(gold, judge)
        self.assertFalse(report['calibration_pass'])
        self.assertEqual(report['dimensions']['debugging']['n_paired'], 19)

    def test_fewshot_overlap_invalid_identity_nonhuman_gold_and_duplicates_rejected(self):
        gold, judge = fixture_reviews()
        with self.assertRaisesRegex(ValueError, 'example'):
            self.api.compare_judge_reviews(gold, judge, excluded_example_instance_ids=['task-00'])
        for mutation in ('identity', 'gold_kind', 'judge_kind', 'candidate', 'duplicate', 'unknown'):
            left, right = copy.deepcopy((gold, judge))
            if mutation == 'identity':
                right[0]['identity']['events_sha256'] = 'f' * 64
            elif mutation == 'gold_kind':
                left[0]['reviewer']['kind'] = 'agent'
            elif mutation == 'judge_kind':
                right[0]['reviewer']['kind'] = 'human'
            elif mutation == 'candidate':
                left[0]['gold_status'] = 'candidate'
            elif mutation == 'duplicate':
                right.append(copy.deepcopy(right[0]))
            else:
                right[0]['identity']['instance_id'] = 'unknown'
            with self.assertRaises(ValueError):
                self.api.compare_judge_reviews(left, right)


if __name__ == '__main__':
    unittest.main()
