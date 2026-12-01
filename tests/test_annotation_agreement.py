import copy
import importlib
import importlib.util
import unittest


DIMENSIONS = ('planning', 'tool_use', 'debugging', 'context_management')


def review(index, score, round_name, reviewer_id=None, kind='human', when=None):
    return {
        'identity': {'instance_id': f'case-{index:02d}', 'run_id': f'run-{index:02d}',
                     'run_sha256': 'a' * 64, 'events_sha256': 'b' * 64,
                     'rubric_sha256': 'c' * 64, 'hard_evidence_sha256': 'd' * 64,
                     'implementation_sha256': 'e' * 64},
        'rubric_version': 'coding-rubric-v1', 'status': 'reviewed',
        'reviewer': {'id': reviewer_id or ('reviewer-' + round_name), 'kind': kind},
        'reviewed_at': when or ('2026-11-30T10:00:00+08:00' if round_name == 'A' else '2026-11-30T11:00:00+08:00'),
        'trace_assessment': {'complete_for_scoring': True, 'rationale': 'Test fixture evidence reviewed'},
        'annotation_protocol': {'round': round_name, 'independent': True, 'saw_other_labels': False},
        'dimensions': {name: {'status': 'scored', 'score': score,
                               'rationale': 'Fixture criterion supported',
                               'evidence': [{'event_id': 'event-one', 'supports': 'Fixture behavior'}]}
                       for name in DIMENSIONS},
        'attribution': {'status': 'not_applicable', 'items': [], 'rationale': 'Fixture task resolved'},
    }


def matching_reviews(count=30, **kwargs):
    return ([review(i, i % 5 + 1, 'A', **kwargs) for i in range(count)],
            [review(i, i % 5 + 1, 'B', **kwargs) for i in range(count)])


class AnnotationAgreementTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.gold.annotation_agreement'))
        self.api = importlib.import_module('harness.gold.annotation_agreement')

    def test_unweighted_reference_value_and_linear_distance(self):
        result = self.api.cohen_kappa([3, 1, 3, 3, 1, 2], [1, 1, 3, 3, 1, 3])
        self.assertAlmostEqual(result['value'], 3 / 7)
        self.assertEqual(result['n'], 6)
        self.assertEqual(result['confusion_matrix'][2][0], 1)
        self.assertAlmostEqual(self.api.cohen_kappa([1, 2, 3], [1, 3, 2], weights='linear')['value'], .25)
        self.assertAlmostEqual(self.api.cohen_kappa([1, 2, 3], [1, 3, 2])['value'], 0)

    def test_empty_and_single_shared_label_are_undefined(self):
        for left, right in (([], []), ([3] * 30, [3] * 30)):
            result = self.api.cohen_kappa(left, right)
            self.assertIsNone(result['value'])
            self.assertIsNotNone(result['reason'])
        self.assertEqual(self.api.cohen_kappa([1] * 5, [5] * 5)['value'], 0)

    def test_rejects_nonordinal_scores_lengths_and_unknown_weights(self):
        for value in (True, 0, 6, 3.0, '3', None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.api.cohen_kappa([value], [3])
        with self.assertRaises(ValueError):
            self.api.cohen_kappa([1], [])
        with self.assertRaises(ValueError):
            self.api.cohen_kappa([1, 2], [1, 2], weights='quadratic')

    def test_two_independent_humans_pass_with_full_varied_pairs(self):
        left, right = matching_reviews()
        original = copy.deepcopy(left)
        result = self.api.compare_reviews(left, list(reversed(right)), mode='dual_human')
        self.assertTrue(result['human_eligible'])
        self.assertTrue(result['quality_gate_pass'])
        self.assertEqual(result['counts']['paired'], 30)
        self.assertEqual(result['counts']['adjudication_cases'], 0)
        self.assertEqual(result['dimensions']['planning']['unweighted_kappa']['value'], 1)
        self.assertEqual(left, original)

    def test_na_is_excluded_not_zero_and_status_mismatch_needs_adjudication(self):
        left, right = matching_reviews()
        left[0]['dimensions']['debugging'].update(status='not_applicable', score=None)
        right[0]['dimensions']['debugging'].update(status='not_applicable', score=None)
        left[1]['dimensions']['debugging'].update(status='insufficient_evidence', score=None)
        result = self.api.compare_reviews(left, right, mode='dual_human')
        dimension = result['dimensions']['debugging']
        self.assertEqual(dimension['n_paired'], 28)
        self.assertEqual(len(dimension['excluded']), 2)
        self.assertEqual(dimension['unweighted_kappa']['value'], 1)
        self.assertTrue(result['cases'][1]['requires_adjudication'])
        self.assertEqual(result['cases'][1]['differences'][0]['kind'], 'status')

    def test_all_score_differences_need_decision_but_two_points_escalate(self):
        left, right = matching_reviews()
        right[0]['dimensions']['planning']['score'] = 3
        right[1]['dimensions']['tool_use']['score'] = 3
        result = self.api.compare_reviews(left, right, mode='dual_human')
        self.assertEqual(result['counts']['adjudication_cases'], 2)
        self.assertEqual(result['counts']['severe_cases'], 1)
        self.assertEqual(result['cases'][0]['severe_dimension_ids'], ['planning'])
        self.assertEqual(result['cases'][1]['severe_dimension_ids'], [])
        self.assertAlmostEqual(result['dimensions']['planning']['mean_absolute_difference'], 2 / 30)

    def test_attribution_primary_or_contributing_difference_needs_decision(self):
        left, right = matching_reviews()
        for rows in (left, right):
            rows[0]['attribution'] = {'status': 'reviewed', 'rationale': 'Fixture cause', 'items': [
                {'tag': 'planning_error', 'role': 'primary', 'rationale': 'Fixture explanation',
                 'evidence': [{'event_id': 'event-one', 'supports': 'Fixture cause'}]}]}
        right[0]['attribution']['items'][0]['tag'] = 'tool_call_error'
        result = self.api.compare_reviews(left, right, mode='dual_human')
        self.assertTrue(result['cases'][0]['requires_adjudication'])
        self.assertEqual(result['cases'][0]['differences'][0]['kind'], 'attribution')

    def test_incomplete_unmatched_and_empty_sets_cannot_qualify(self):
        left, right = matching_reviews(29)
        self.assertFalse(self.api.compare_reviews(left, right, mode='dual_human')['quality_gate_pass'])
        result = self.api.compare_reviews([review(0, 1, 'A')], [review(1, 1, 'B')], mode='dual_human')
        self.assertEqual(result['counts']['paired'], 0)
        self.assertEqual(result['counts']['unmatched_a'], ['case-00'])
        self.assertEqual(result['counts']['unmatched_b'], ['case-01'])
        self.assertFalse(result['quality_gate_pass'])
        empty = self.api.compare_reviews([], [], mode='dual_human')
        self.assertEqual(empty['status'], 'pending')
        self.assertFalse(empty['quality_gate_pass'])

    def test_constant_or_too_few_numeric_pairs_never_pass_threshold(self):
        left, right = matching_reviews()
        for rows in (left, right):
            for item in rows:
                item['dimensions']['planning']['score'] = 3
            for item in rows[:11]:
                item['dimensions']['debugging'].update(status='not_applicable', score=None)
        result = self.api.compare_reviews(left, right, mode='dual_human')
        self.assertIsNone(result['dimensions']['planning']['unweighted_kappa']['value'])
        self.assertEqual(result['dimensions']['debugging']['n_paired'], 19)
        self.assertFalse(result['quality_gate_pass'])

    def test_self_repeat_requires_same_human_and_full_week_between_rounds(self):
        left, right = matching_reviews(reviewer_id='one-person')
        self.assertFalse(self.api.compare_reviews(left, right, mode='dual_human')['human_eligible'])
        self.assertFalse(self.api.compare_reviews(left, right, mode='self_repeat')['human_eligible'])
        for row in right:
            row['reviewed_at'] = '2026-12-07T10:00:00+08:00'
        result = self.api.compare_reviews(left, right, mode='self_repeat')
        self.assertTrue(result['quality_gate_pass'])
        self.assertEqual(result['round_gap_seconds'], 7 * 86400)
        left[-1]['reviewed_at'] = '2026-11-30T10:00:01+08:00'
        self.assertFalse(self.api.compare_reviews(left, right, mode='self_repeat')['human_eligible'])

    def test_agents_and_nonblind_attestations_are_exploratory_only(self):
        for change in ('agent', 'saw_labels', 'not_independent', 'multiple_people'):
            left, right = matching_reviews()
            if change == 'agent':
                for row in right:
                    row['reviewer']['kind'] = 'agent'
            elif change == 'saw_labels':
                right[0]['annotation_protocol']['saw_other_labels'] = True
            elif change == 'not_independent':
                left[0]['annotation_protocol']['independent'] = False
            else:
                left[0]['reviewer']['id'] = 'third-person'
            result = self.api.compare_reviews(left, right, mode='dual_human')
            self.assertEqual(result['dimensions']['planning']['unweighted_kappa']['value'], 1)
            self.assertFalse(result['human_eligible'])
            self.assertFalse(result['quality_gate_pass'])

    def test_duplicate_identity_rubric_and_malformed_review_rejected(self):
        for change in ('duplicate', 'run_mismatch', 'rubric_mismatch', 'bad_time', 'draft', 'missing_attestation', 'bad_score'):
            left, right = matching_reviews()
            if change == 'duplicate':
                left.append(copy.deepcopy(left[0]))
            elif change == 'run_mismatch':
                right[0]['identity']['run_id'] = 'different-run'
            elif change == 'rubric_mismatch':
                right[0]['identity']['rubric_sha256'] = 'f' * 64
            elif change == 'bad_time':
                left[0]['reviewed_at'] = '2026-11-30T10:00:00'
            elif change == 'draft':
                left[0]['status'] = 'draft'
            elif change == 'missing_attestation':
                left[0].pop('annotation_protocol')
            else:
                left[0]['dimensions']['planning']['score'] = True
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.api.compare_reviews(left, right, mode='dual_human')


if __name__ == '__main__':
    unittest.main()
