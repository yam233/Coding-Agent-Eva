import copy
import importlib
import importlib.util
import unittest


DIMENSIONS = ('planning', 'tool_use', 'debugging', 'context_management')


def inputs():
    rubric = {'rubric_version': 'coding-rubric-v1', 'hard_weight': .6, 'soft_weight': .4,
              'dimensions': {name: {'weight': .1} for name in DIMENSIONS},
              'failure_tags': {name: {} for name in ('planning_error', 'dependency_issue', 'loop', 'unknown')}}
    identity = {'run_id': 'run-one', 'instance_id': 'task-one', 'events_sha256': 'a' * 64,
                'rubric_sha256': 'b' * 64, 'run_sha256': 'c' * 64, 'hard_evidence_sha256': 'd' * 64}
    trace = {'integrity': {'structurally_valid': True, 'issues': []},
             'event_index': {'a1': {'kind': 'ActionEvent', 'line': 1}, 'o1': {'kind': 'ObservationEvent', 'line': 2}}}
    hard = {'status': 'resolved', 'resolved': True}
    evidence = [{'event_id': 'a1', 'supports': 'Observable sequence and action relevant to the criterion'}]
    review = {'identity': identity, 'rubric_version': 'coding-rubric-v1', 'status': 'reviewed',
              'reviewer': {'id': 'test-reviewer', 'kind': 'human'}, 'reviewed_at': '2026-11-30T15:00:00+08:00',
              'trace_assessment': {'complete_for_scoring': True, 'rationale': 'Compared all recorded actions and observations'},
              'dimensions': {name: {'status': 'scored', 'score': 3, 'rationale': 'Criterion supported by cited behavior',
                                     'evidence': copy.deepcopy(evidence)} for name in DIMENSIONS},
              'attribution': {'status': 'not_applicable', 'items': [], 'rationale': 'Task resolved'}}
    sources = {'run': {'termination_reason': 'MaxIterationsReached'}, 'hard': hard}
    return hard, trace, review, rubric, identity, sources


class CodingRubricTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.grading.coding_rubric'))
        self.api = importlib.import_module('harness.grading.coding_rubric')

    def test_weighted_boundaries_preserve_official_boolean(self):
        for resolved, rating, expected in ((True, 5, 100), (True, 3, 80), (False, 5, 40), (False, 1, 0)):
            with self.subTest(resolved=resolved, rating=rating):
                args = inputs()
                args[0].update(status='resolved' if resolved else 'unresolved', resolved=resolved)
                if not resolved:
                    args[2]['attribution'] = {'status': 'pending', 'items': [], 'rationale': ''}
                for value in args[2]['dimensions'].values():
                    value['score'] = rating
                result = self.api.score_review(*args)
                self.assertEqual(result['composite_score'], expected)
                self.assertIs(result['hard']['resolved'], resolved)

    def test_na_missing_and_draft_do_not_impute_or_renormalize(self):
        for state in ('not_applicable', 'insufficient_evidence'):
            args = inputs()
            args[2]['dimensions']['debugging'].update(status=state, score=None, rationale='No observed recovery opportunity', evidence=[])
            result = self.api.score_review(*args)
            self.assertIsNone(result['composite_score'])
            self.assertEqual(result['process']['scored_dimensions'], 3)
            self.assertEqual(result['process']['observed_points'], 15)
        args = inputs()
        args[2]['status'] = 'draft'
        self.assertIsNone(self.api.score_review(*args)['composite_score'])

    def test_ungraded_or_broken_trace_never_becomes_hard_zero_or_total(self):
        args = inputs()
        args[0].update(status='not_evaluated', resolved=None)
        result = self.api.score_review(*args)
        self.assertIsNone(result['hard_points'])
        self.assertIsNone(result['composite_score'])
        args = inputs()
        args[1]['integrity'] = {'structurally_valid': False, 'issues': ['Unmatched action']}
        result = self.api.score_review(*args)
        self.assertIsNone(result['composite_score'])

    def test_rejects_stale_review_and_untraceable_evidence(self):
        args = inputs()
        args[2]['identity'] = dict(args[4], events_sha256='e' * 64)
        with self.assertRaisesRegex(ValueError, 'identity'):
            self.api.score_review(*args)
        args = inputs()
        args[2]['dimensions']['planning']['evidence'][0]['event_id'] = 'unknown'
        with self.assertRaisesRegex(ValueError, 'event'):
            self.api.score_review(*args)

    def test_rejects_invalid_scores_and_fabricated_review_status(self):
        for value in (True, 0, 6, 3.0, '3'):
            args = inputs()
            args[2]['dimensions']['planning']['score'] = value
            with self.assertRaises(ValueError):
                self.api.score_review(*args)
        args = inputs()
        args[2]['reviewer']['id'] = None
        with self.assertRaises(ValueError):
            self.api.score_review(*args)

    def test_attribution_validates_primary_and_source_evidence_without_autoinference(self):
        args = inputs()
        args[0].update(status='unresolved', resolved=False)
        args[2]['attribution'] = {'status': 'reviewed', 'rationale': 'Observed failure explanation', 'items': [
            {'tag': 'planning_error', 'role': 'primary', 'rationale': 'Unsupported sequence led to repeated edits',
             'evidence': [{'event_id': 'a1', 'supports': 'Relevant action'}]},
            {'tag': 'dependency_issue', 'role': 'contributing', 'rationale': 'Runtime metadata corroboration',
             'evidence': [{'source': 'run', 'pointer': '/termination_reason', 'supports': 'Recorded termination, interpretation is reviewer responsibility'}]},
        ]}
        result = self.api.score_review(*args)
        self.assertEqual(len(result['attribution']['items']), 2)
        args[2]['attribution']['items'][1]['role'] = 'primary'
        with self.assertRaises(ValueError):
            self.api.score_review(*args)
        args[2]['attribution']['items'][1]['role'] = 'contributing'
        args[2]['attribution']['items'][1]['evidence'][0]['pointer'] = '/nonexistent'
        with self.assertRaisesRegex(ValueError, 'pointer'):
            self.api.score_review(*args)

    def test_generated_template_is_pending_and_has_no_invented_scores(self):
        hard, trace, _, rubric, identity, sources = inputs()
        review = self.api.review_template(identity, rubric, hard['status'])
        self.assertEqual(review['status'], 'draft')
        self.assertTrue(all(r['score'] is None for r in review['dimensions'].values()))
        result = self.api.score_review(hard, trace, review, rubric, identity, sources)
        self.assertIsNone(result['composite_score'])
        self.assertEqual(result['process']['scored_dimensions'], 0)

    def test_official_unresolved_cannot_opt_out_of_failure_attribution(self):
        args = inputs()
        args[0].update(status='unresolved', resolved=False)
        args[2]['attribution'] = {'status': 'not_applicable', 'items': [], 'rationale': 'Not examined'}
        with self.assertRaisesRegex(ValueError, 'unresolved'):
            self.api.score_review(*args)


if __name__ == '__main__':
    unittest.main()
