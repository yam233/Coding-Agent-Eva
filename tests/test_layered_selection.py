import copy
from collections import Counter
import random
import unittest

from harness.dataset_labels import annotate
from harness.datasets.layered_selection import (
    REGRESSION_QUOTAS,
    SMOKE_QUOTAS,
    eligible_pools,
    scene_key,
    select_with_quotas,
)


def example(instance_id, difficulty='简单', priority='P0', task='bug修复',
            dependency='待确认', clarity='含复现线索', repo='owner/project',
            boundaries=()):
    row = annotate(dict(
        instance_id=instance_id, repo=repo, base_commit='a' * 40,
        problem_statement='Function crashes\n```python\nf()\n```', hints_text='',
        patch='diff --git a/mod.py b/mod.py\n--- a/mod.py\n+++ b/mod.py\n@@ -1 +1 @@\n-old\n+new\n',
        test_patch='diff --git a/test.py b/test.py\n',
        FAIL_TO_PASS='["test_one"]', PASS_TO_PASS='["test_existing"]',
    ))
    labels = row['evaluation_labels']
    for name, value in (('difficulty', difficulty), ('priority', priority),
                        ('task_type', task), ('dependency', dependency),
                        ('input_clarity', clarity)):
        labels[name]['value'] = value
    labels['boundary_signals'] = [dict(value=value, rule='fixture', evidence=[],
                                      confidence='low', status='auto_candidate')
                                  for value in boundaries]
    return row


def ids(rows):
    return [row['instance_id'] for row in rows]


class EligibilityTests(unittest.TestCase):
    def test_only_mainstream_easy_medium_p0_bugs_enter_smoke(self):
        rows = [example('easy'), example('medium', difficulty='中等'),
                example('hard', difficulty='困难'),
                example('feature', task='功能新增'),
                example('p1-bug', priority='P1'), example('p2', priority='P2')]
        before = copy.deepcopy(rows)
        smoke, regression = eligible_pools(rows)
        self.assertEqual(ids(smoke), ['easy', 'medium'])
        self.assertEqual(ids(regression), ['easy', 'medium', 'hard', 'feature', 'p1-bug'])
        self.assertEqual(rows, before)

    def test_regression_accepts_all_p0_and_only_known_core_p1_tasks(self):
        rows = [example('p0-unknown', task='待确认'),
                example('bug', priority='P1'),
                example('feature', priority='P1', task='功能新增'),
                example('refactor', priority='P1', task='重构'),
                example('tests', priority='P1', task='测试生成'),
                example('unknown', priority='P1', task='待确认'),
                example('other', priority='P1', task='文档'),
                example('p2', priority='P2')]
        _, regression = eligible_pools(rows)
        self.assertEqual(ids(regression), ['p0-unknown', 'bug', 'feature', 'refactor', 'tests'])

    def test_primary_scene_uses_all_five_label_dimensions(self):
        row = example('scene', difficulty='困难', priority='P1', task='重构',
                      dependency='少量第三方依赖', clarity='描述型待确认')
        self.assertEqual(scene_key(row), ('P1', '重构', '困难', '少量第三方依赖', '描述型待确认'))


class QuotaSelectionTests(unittest.TestCase):
    def test_exact_smoke_regression_quotas_and_required_prefix_preserve_rows(self):
        rows = [example(f'{difficulty}-{i}', difficulty=difficulty,
                        priority='P0' if i % 2 == 0 else 'P1',
                        repo=f'owner/project-{i % 5}')
                for difficulty in ('简单', '中等', '困难') for i in range(60)]
        before = copy.deepcopy(rows)
        smoke_pool, regression_pool = eligible_pools(rows)
        smoke = select_with_quotas(smoke_pool, SMOKE_QUOTAS, cover_cells=False)
        regression = select_with_quotas(regression_pool, REGRESSION_QUOTAS,
                                        required_ids=ids(smoke))
        self.assertEqual(Counter(r['evaluation_labels']['difficulty']['value'] for r in smoke),
                         {'简单': 10, '中等': 10})
        self.assertEqual(Counter(r['evaluation_labels']['difficulty']['value'] for r in regression),
                         {'简单': 24, '中等': 40, '困难': 16})
        self.assertEqual(regression[:20], smoke)
        self.assertEqual(len(set(ids(regression))), 80)
        self.assertEqual(rows, before)

    def test_selection_is_independent_of_pool_order_and_keeps_required_order(self):
        rows = [example(str(i), repo=f'owner/project-{i % 4}',
                        dependency='待确认' if i % 2 else '少量第三方依赖')
                for i in range(20)]
        shuffled = list(rows)
        random.Random(7).shuffle(shuffled)
        first = select_with_quotas(rows, {'简单': 8}, seed=17, required_ids=['7', '2'])
        second = select_with_quotas(shuffled, {'简单': 8}, seed=17, required_ids=['7', '2'])
        self.assertEqual(first, second)
        self.assertEqual(ids(first)[:2], ['7', '2'])

    def test_missing_scenes_take_priority_over_repeated_scene_diversity(self):
        rows = [example('required'), example('duplicate', repo='new/repo',
                                                  boundaries=['异常或报错']),
                example('missing', dependency='少量第三方依赖')]
        selected = select_with_quotas(rows, {'简单': 2}, required_ids=['required'])
        self.assertEqual(ids(selected), ['required', 'missing'])

    def test_missing_scenes_reserve_slots_in_their_own_difficulty(self):
        rows = [example('required'), example('repeat', repo='new/repo'),
                example('missing', dependency='少量第三方依赖'),
                example('medium', difficulty='中等')]
        selected = select_with_quotas(rows, {'简单': 2, '中等': 1}, required_ids=['required'])
        self.assertEqual(set(ids(selected)), {'required', 'missing', 'medium'})
        with self.assertRaises(ValueError):
            select_with_quotas(rows, {'简单': 1, '中等': 1}, required_ids=['required'])

    def test_unseen_repository_wins_before_balance_and_hash_ties(self):
        rows = [example('required'), example('same'), example('fresh', repo='other/repo')]
        selected = select_with_quotas(rows, {'简单': 2}, required_ids=['required'])
        self.assertEqual(ids(selected), ['required', 'fresh'])

    def test_unseen_boundary_is_used_after_scene_coverage(self):
        rows = [example('required'), example('same'),
                example('boundary', boundaries=['异常或报错'])]
        selected = select_with_quotas(rows, {'简单': 2}, required_ids=['required'])
        self.assertEqual(ids(selected), ['required', 'boundary'])

    def test_coverage_can_be_disabled_but_new_scenes_still_have_priority(self):
        rows = [example('required'), example('repeat', repo='new/repo'),
                example('other', dependency='少量第三方依赖'),
                example('medium', difficulty='中等')]
        selected = select_with_quotas(rows, {'简单': 2}, required_ids=['required'], cover_cells=False)
        self.assertEqual(ids(selected), ['required', 'other'])

    def test_zero_quota_scene_is_infeasible_with_coverage_enabled(self):
        rows = [example('easy'), example('hard', difficulty='困难')]
        with self.assertRaises(ValueError):
            select_with_quotas(rows, {'简单': 1, '困难': 0})
        self.assertEqual(ids(select_with_quotas(rows, {'简单': 1, '困难': 0}, cover_cells=False)), ['easy'])

    def test_insufficient_difficulty_cannot_borrow_another_quota(self):
        rows = [example('easy-1'), example('easy-2'), example('medium', difficulty='中等')]
        with self.assertRaises(ValueError):
            select_with_quotas(rows, {'简单': 1, '中等': 2})

    def test_required_rows_cannot_exceed_difficulty_quota(self):
        rows = [example('easy-1'), example('easy-2'), example('medium', difficulty='中等')]
        with self.assertRaises(ValueError):
            select_with_quotas(rows, {'简单': 1, '中等': 1}, required_ids=['easy-1', 'easy-2'])

    def test_duplicate_or_unavailable_required_ids_are_rejected(self):
        rows = [example('one'), example('two')]
        for required in (['one', 'one'], ['missing']):
            with self.subTest(required=required), self.assertRaises(ValueError):
                select_with_quotas(rows, {'简单': 2}, required_ids=required)

    def test_duplicate_pool_ids_are_rejected(self):
        with self.assertRaises(ValueError):
            select_with_quotas([example('one'), example('one')], {'简单': 1})

    def test_invalid_quotas_and_unknown_difficulty_are_rejected(self):
        for quotas in ({'简单': -1}, {'简单': 1.5}, {'简单': True}, {'未知': 1}, None):
            with self.subTest(quotas=quotas), self.assertRaises(ValueError):
                select_with_quotas([example('one')], quotas)
        with self.assertRaises(ValueError):
            select_with_quotas([example('unknown', difficulty='待确认')], {'简单': 0}, cover_cells=False)

    def test_empty_pool_and_zero_quotas_return_empty_selection(self):
        self.assertEqual(select_with_quotas([], {'简单': 0, '中等': 0, '困难': 0}), [])


if __name__ == '__main__':
    unittest.main()
