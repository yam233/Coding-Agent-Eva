import copy
import importlib
import importlib.util
import unittest

from harness.gold.annotation_agreement import DIMENSIONS, compare_reviews


SHA = 'f' * 64


def reviews():
    rounds = []
    for slot, who, day in [('A', 'person-a', 1), ('B', 'person-b', 2)]:
        rows = []
        for i in range(30):
            rating = 1 if i < 10 else 3 if i < 20 else 5
            evidence = [{'event_id': f'action-{i}', 'supports': 'Observed task behavior'}]
            rows.append({
                'identity': {'instance_id': f'task-{i:02}', 'run_id': f'run-{i}',
                             'run_sha256': 'a' * 64, 'events_sha256': 'b' * 64,
                             'rubric_sha256': 'c' * 64, 'hard_evidence_sha256': 'd' * 64,
                             'implementation_sha256': 'e' * 64},
                'rubric_version': 'coding-rubric-v1', 'status': 'reviewed',
                'reviewer': {'id': who, 'kind': 'human'},
                'reviewed_at': f'2026-11-{day:02}T10:00:00+08:00',
                'annotation_protocol': {'round': slot, 'independent': True, 'saw_other_labels': False},
                'trace_assessment': {'complete_for_scoring': True, 'rationale': 'Full fixture evidence checked'},
                'dimensions': {name: {'status': 'scored', 'score': rating, 'rationale': 'Literal fixture rating',
                                     'evidence': copy.deepcopy(evidence)} for name in DIMENSIONS},
                'attribution': {'status': 'not_applicable', 'items': [], 'rationale': 'Fixture task resolved'},
            })
        rounds.append(rows)
    return rounds


def ready_decisions(api, comparison):
    decisions = api.adjudication_template(comparison, SHA)
    decisions.update(status='reviewed', adjudicator={'id': 'arbiter', 'kind': 'human'},
                     reviewed_at='2026-11-03T10:00:00+08:00',
                     participants=['person-a', 'person-b', 'arbiter'],
                     rationale='Joint review of original labels and source evidence')
    return decisions


class GoldAdjudicationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.gold.gold_adjudication'))
        self.api = importlib.import_module('harness.gold.gold_adjudication')

    def test_all_agreed_balanced_reviews_can_be_promoted_without_changing_source(self):
        a, b = reviews()
        original = copy.deepcopy((a, b))
        comparison = compare_reviews(a, b, 'dual_human')
        result = self.api.adjudicate(a, b, comparison, ready_decisions(self.api, comparison), SHA)
        self.assertEqual(result['status'], 'gold_ready')
        self.assertEqual(len(result['labels']), 30)
        self.assertEqual(result['readiness']['balance']['low'], 10)
        self.assertEqual(result['readiness']['balance']['middle'], 10)
        self.assertEqual(result['readiness']['balance']['high'], 10)
        self.assertEqual(result['pre_adjudication_metrics'], comparison['dimensions'])
        self.assertNotIn('annotation_protocol', result['labels'][0])
        self.assertEqual(len(result['labels'][0]['gold_provenance']['source_annotations']), 2)
        self.assertEqual((a, b), original)

    def test_even_one_point_difference_requires_explicit_nonaveraged_decision(self):
        a, b = reviews()
        b[0]['dimensions']['planning']['score'] = 2
        comparison = compare_reviews(a, b, 'dual_human')
        template = self.api.adjudication_template(comparison, SHA)
        self.assertEqual(template['cases'][0]['dimensions']['planning']['score'], None)
        self.assertFalse(template['cases'][0]['severe'])
        decisions = ready_decisions(self.api, comparison)
        decisions['cases'] = []
        with self.assertRaisesRegex(ValueError, 'Missing'):
            self.api.adjudicate(a, b, comparison, decisions, SHA)
        decisions = ready_decisions(self.api, comparison)
        choice = copy.deepcopy(b[0]['dimensions']['planning'])
        choice['rationale'] = 'Joint review confirms the higher observed behavior anchor'
        decisions['cases'][0].update(rationale='Compared original evidence', rubric_note='Clarify minor planning deviation')
        decisions['cases'][0]['dimensions']['planning'] = choice
        result = self.api.adjudicate(a, b, comparison, decisions, SHA)
        self.assertEqual(result['labels'][0]['dimensions']['planning']['score'], 2)
        self.assertEqual(result['rubric_revision_candidates'][0]['instance_id'], 'task-00')
        self.assertEqual(result['pre_adjudication_metrics']['planning']['unweighted_kappa']['value'],
                         comparison['dimensions']['planning']['unweighted_kappa']['value'])

    def test_severe_differences_need_joint_participants_and_valid_integer_evidence(self):
        a, b = reviews()
        b[0]['dimensions']['debugging']['score'] = 3
        comparison = compare_reviews(a, b, 'dual_human')
        decisions = ready_decisions(self.api, comparison)
        item = decisions['cases'][0]
        self.assertTrue(item['severe'])
        item['rationale'] = 'Jointly resolved the two-point difference'
        item['dimensions']['debugging'] = copy.deepcopy(b[0]['dimensions']['debugging'])
        for change in ('fraction', 'empty_evidence'):
            bad = copy.deepcopy(decisions)
            if change == 'fraction':
                bad['cases'][0]['dimensions']['debugging']['score'] = 2.5
            else:
                bad['cases'][0]['dimensions']['debugging']['evidence'] = []
            with self.assertRaises(ValueError):
                self.api.adjudicate(a, b, comparison, bad, SHA)
        decisions['participants'] = ['person-a', 'arbiter']
        result = self.api.adjudicate(a, b, comparison, decisions, SHA)
        self.assertEqual(result['status'], 'not_ready')
        self.assertEqual(result['labels'], [])

    def test_pending_shared_attribution_still_requires_a_decision(self):
        a, b = reviews()
        for row in (a[0], b[0]):
            row['attribution'] = {'status': 'pending', 'items': [], 'rationale': ''}
        comparison = compare_reviews(a, b, 'dual_human')
        decisions = ready_decisions(self.api, comparison)
        self.assertTrue(decisions['cases'][0]['attribution_required'])
        self.assertEqual(decisions['cases'][0]['dimensions'], {})
        decisions['cases'][0].update(rationale='Unable to establish a supported primary cause', attribution={
            'status': 'reviewed', 'rationale': 'Evidence reviewed but cause remains unknown',
            'items': [{'tag': 'unknown', 'role': 'primary', 'rationale': 'Causal evidence is insufficient', 'evidence': []}]})
        result = self.api.adjudicate(a, b, comparison, decisions, SHA)
        self.assertEqual(result['status'], 'gold_ready')
        self.assertEqual(result['labels'][0]['attribution']['items'][0]['tag'], 'unknown')

    def test_resolved_attribution_conflict_can_resolve_to_not_applicable(self):
        a, b = reviews()
        b[0]['attribution'] = {'status': 'pending', 'items': [], 'rationale': ''}
        comparison = compare_reviews(a, b, 'dual_human')
        decisions = ready_decisions(self.api, comparison)
        decisions['cases'][0].update(rationale='Both reviewers checked the successful official result',
            attribution={'status': 'not_applicable', 'items': [],
                         'rationale': 'The task is resolved; no task-failure cause applies'})
        result = self.api.adjudicate(a, b, comparison, decisions, SHA)
        self.assertEqual(result['status'], 'gold_ready')
        self.assertEqual(result['labels'][0]['attribution']['status'], 'not_applicable')
        self.assertEqual(result['labels'][0]['attribution']['items'], [])
        decisions['cases'][0]['attribution']['rationale'] = ''
        with self.assertRaises(ValueError):
            self.api.adjudicate(a, b, comparison, decisions, SHA)

    def test_stale_comparison_and_unjustified_changed_agreement_are_rejected(self):
        a, b = reviews()
        comparison = compare_reviews(a, b, 'dual_human')
        decisions = ready_decisions(self.api, comparison)
        with self.assertRaisesRegex(ValueError, 'hash'):
            self.api.adjudicate(a, b, comparison, decisions, '0' * 64)
        tampered = copy.deepcopy(comparison)
        tampered['counts']['paired'] = 99
        with self.assertRaisesRegex(ValueError, 'comparison'):
            self.api.adjudicate(a, b, tampered, decisions, SHA)
        decisions['cases'] = [{'instance_id': 'task-00', 'dimensions': {'planning': copy.deepcopy(a[0]['dimensions']['planning'])},
                               'rationale': 'No actual conflict', 'rubric_note': ''}]
        with self.assertRaisesRegex(ValueError, 'Unexpected'):
            self.api.adjudicate(a, b, comparison, decisions, SHA)

    def test_draft_ai_or_early_adjudication_is_not_gold(self):
        a, b = reviews()
        comparison = compare_reviews(a, b, 'dual_human')
        draft = self.api.adjudication_template(comparison, SHA)
        self.assertEqual(self.api.adjudicate(a, b, comparison, draft, SHA)['status'], 'not_ready')
        for field, value in [('adjudicator', {'id': 'arbiter', 'kind': 'agent'}),
                             ('reviewed_at', '2026-11-01T12:00:00+08:00')]:
            decisions = ready_decisions(self.api, comparison)
            decisions[field] = value
            result = self.api.adjudicate(a, b, comparison, decisions, SHA)
            self.assertEqual(result['status'], 'not_ready')
            self.assertEqual(result['labels'], [])

    def test_insufficient_score_balance_prevents_gold_even_with_perfect_kappa(self):
        a, b = reviews()
        for rows in (a, b):
            for row in rows[:10]:
                for value in row['dimensions'].values():
                    value['score'] = 3
        comparison = compare_reviews(a, b, 'dual_human')
        self.assertTrue(comparison['quality_gate_pass'])
        result = self.api.adjudicate(a, b, comparison, ready_decisions(self.api, comparison), SHA)
        self.assertEqual(result['status'], 'not_ready')
        self.assertEqual(result['readiness']['balance']['low'], 0)
        self.assertEqual(result['labels'], [])
        self.assertEqual(len(result['candidate_labels']), 30)

    def test_na_decision_keeps_null_without_averaging(self):
        a, b = reviews()
        b[0]['dimensions']['debugging'].update(status='not_applicable', score=None,
                                              rationale='No genuine recovery opportunity', evidence=[])
        comparison = compare_reviews(a, b, 'dual_human')
        decisions = ready_decisions(self.api, comparison)
        decisions['cases'][0]['rationale'] = 'Jointly checked applicability'
        decisions['cases'][0]['dimensions']['debugging'] = copy.deepcopy(b[0]['dimensions']['debugging'])
        result = self.api.adjudicate(a, b, comparison, decisions, SHA)
        self.assertEqual(result['status'], 'gold_ready')
        self.assertIsNone(result['labels'][0]['dimensions']['debugging']['score'])
        self.assertEqual(result['readiness']['balance']['complete_numeric'], 29)


if __name__ == '__main__':
    unittest.main()
