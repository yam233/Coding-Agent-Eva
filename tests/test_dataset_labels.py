import copy
import unittest

from harness.dataset_labels import annotate, select_candidates


def example(instance_id='case-1', issue='Function crashes on empty input\n```python\nf([])\n```'):
    return dict(instance_id=instance_id, repo='owner/project', base_commit='a'*40,
                problem_statement=issue, hints_text='HIDDEN',
                patch='diff --git a/mod.py b/mod.py\n--- a/mod.py\n+++ b/mod.py\n@@ -1 +1 @@\n-old\n+new\n',
                test_patch='diff --git a/test.py b/test.py\n',
                FAIL_TO_PASS='["test_one"]', PASS_TO_PASS='["test_existing"]')


class LabelTests(unittest.TestCase):
    def test_original_data_preserved_and_missing_dependency_not_standard_library(self):
        row = example()
        before = copy.deepcopy(row)
        result = annotate(row)
        self.assertEqual(row, before)
        self.assertEqual({k: result[k] for k in row}, before)
        self.assertEqual(result['evaluation_labels']['dependency']['value'], '待确认')
        self.assertEqual(result['evaluation_labels']['review_status'], 'pending')
        self.assertEqual(result['evaluation_labels']['difficulty']['value'], '简单')

    def test_patch_content_with_plus_minus_prefixes_counted(self):
        row = example()
        row['patch'] = 'diff --git a/m b/m\n--- a/m\n+++ b/m\n@@ -1,2 +1,2 @@\n---x\n-old\n+++y\n+new\n'
        m = annotate(row)['evaluation_labels']['metrics']
        self.assertEqual((m['added_lines'], m['deleted_lines'], m['changed_lines']), (2, 2, 4))

    def test_task_uses_request_not_presence_of_test_patch(self):
        self.assertEqual(annotate(example())['evaluation_labels']['task_type']['value'], 'bug修复')
        for title in ('Some module details', 'Add support but fix a crash'):
            self.assertEqual(annotate(example(issue=title))['evaluation_labels']['task_type']['value'], '待确认')
        self.assertEqual(annotate(example(issue='Please support new output format'))['evaluation_labels']['task_type']['value'], '功能新增')

    def test_import_evidence_excludes_repository_itself_and_never_proves_all_dependencies(self):
        row = example(issue='Crash\n```python\nfrom numpy import array\nimport sympy\n```')
        row['repo'] = 'sympy/sympy'
        label = annotate(row)['evaluation_labels']['dependency']
        self.assertEqual(label['value'], '少量第三方依赖')
        self.assertEqual(label['confidence'], 'low')
        self.assertIn('numpy', str(label['evidence']))
        self.assertNotIn('sympy', str(label['evidence']))

    def test_large_test_suite_does_not_change_difficulty(self):
        row = example()
        first = annotate(row)['evaluation_labels']['difficulty']
        row['PASS_TO_PASS'] = [str(i) for i in range(2000)]
        self.assertEqual(annotate(row)['evaluation_labels']['difficulty'], first)

    def test_malformed_tests_and_existing_annotation_rejected(self):
        row = example()
        row['FAIL_TO_PASS'] = '{}'
        with self.assertRaises(ValueError):
            annotate(row)
        with self.assertRaises(ValueError):
            annotate(annotate(example()))


class SamplingTests(unittest.TestCase):
    def test_coverage_subset_and_input_order_reproducibility(self):
        rows = [annotate(example(str(i))) for i in range(12)]
        for i, row in enumerate(rows):
            row['repo'] = ['a/a', 'b/b', 'c/c'][i % 3]
        chosen = select_candidates(rows, 6, 20261129, required_ids=['0'])
        self.assertEqual(len(chosen), 6)
        self.assertEqual(len({r['instance_id'] for r in chosen}), 6)
        self.assertEqual({r['repo'] for r in chosen}, {'a/a', 'b/b', 'c/c'})
        self.assertIn('0', [r['instance_id'] for r in chosen])
        self.assertEqual(chosen, select_candidates(list(reversed(rows)), 6, 20261129, required_ids=['0']))

    def test_invalid_selection_rejected(self):
        rows = [annotate(example())]
        for values, count, required in ((rows*2, 1, []), (rows, 2, []), (rows, 1, ['missing']), (rows, 0, ['case-1'])):
            with self.assertRaises(ValueError):
                select_candidates(values, count, 1, required_ids=required)


if __name__ == '__main__':
    unittest.main()
