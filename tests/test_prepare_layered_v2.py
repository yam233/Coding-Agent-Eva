import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from harness.common.paths import ROOT
from harness.datasets.prepare_layered_v2 import build, read_parent


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


class LayeredV2BuildTests(unittest.TestCase):
    def test_real_build_preserves_labels_quotas_coverage_and_versions(self):
        parent = ROOT / 'data/processed/layered-candidate-v1/all'
        original = {r['instance_id']: r for r in rows(parent / 'evaluation.jsonl')}
        template = '# Versions\n\n## 衍生数据集清单\n\nOLD RECORD\n\n## 实验记录索引\n\n## 版本变更日志\n\n'
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            version = root / 'VERSION.md'
            version.write_text(template)
            output = root / 'v2'
            bundle = build(output, version)
            self.assertEqual(bundle['counts'], {'smoke': 20, 'regression': 80})
            sets = {}
            for name, expected in [('smoke', {'简单': 10, '中等': 10}), ('regression', {'简单': 24, '中等': 40, '困难': 16})]:
                from collections import Counter
                selected = rows(output / name / 'evaluation.jsonl')
                sets[name] = {r['instance_id'] for r in selected}
                self.assertEqual(len(sets[name]), len(selected))
                self.assertEqual(Counter(r['evaluation_labels']['difficulty']['value'] for r in selected), expected)
                self.assertTrue(all(r == original[r['instance_id']] for r in selected))
                self.assertTrue(all(r['evaluation_labels']['priority']['value'] != 'P2' for r in selected))
                if name == 'smoke':
                    self.assertTrue(all(r['evaluation_labels']['priority']['value'] == 'P0' and r['evaluation_labels']['task_type']['value'] == 'bug修复' for r in selected))
                exported = rows(output / name / 'agent-inputs.jsonl')
                self.assertEqual(exported, [{k:r[k] for k in ('instance_id', 'repo', 'base_commit', 'problem_statement')} for r in selected])
                m = json.loads((output / name / 'manifest.json').read_text())
                self.assertEqual(m['parent']['derived_version'], 'swe-bench-lite-labeled-candidate-v1')
                if name == 'regression':
                    self.assertEqual(m['selection']['prerequisite']['manifest_sha256'], hashlib.sha256((output / 'smoke/manifest.json').read_bytes()).hexdigest())
            self.assertTrue(sets['smoke'] < sets['regression'])
            coverage = json.loads((output / 'coverage.json').read_text())
            self.assertEqual((coverage['eligible_rows'], coverage['target_cells'], coverage['covered_cells']), (147, 16, 16))
            self.assertEqual(coverage['missing_cells'], [])
            self.assertEqual(coverage['regression_repos'], 12)
            self.assertEqual(len(rows(output / 'review-queue.jsonl')), 80)
            self.assertEqual(len(rows(output / 'excluded.jsonl')), 153)
            for f, h in bundle['files_sha256'].items():
                self.assertEqual(hashlib.sha256((output / f).read_bytes()).hexdigest(), h)
            recorded = version.read_text()
            self.assertIn('OLD RECORD', recorded)
            self.assertLess(recorded.index('swe-bench-lite-smoke-candidate-v2'), recorded.index('## 实验记录索引'))
            self.assertEqual(recorded.count('6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2'), 2)
            with self.assertRaises(FileExistsError):
                build(output, version)
            self.assertEqual(recorded, version.read_text())
            second_version = root / 'VERSION2.md'
            second_version.write_text(template)
            build(root / 'rebuild', second_version)
            for p in output.rglob('*'):
                if p.is_file() and p.name != 'manifest.json':
                    self.assertEqual(p.read_bytes(), (root / 'rebuild' / p.relative_to(output)).read_bytes())

    def test_altered_parent_manifest_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp)
            (parent / 'manifest.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'manifest'):
                read_parent(parent)

    def test_refuses_protected_paths_and_duplicate_version_before_mutation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            version = root / 'VERSION.md'
            version.write_text('swe-bench-lite-regression-candidate-v2')
            with self.assertRaises(ValueError):
                build(root / 'new', version)
            self.assertFalse((root / 'new').exists())
            for protected in ('data/raw', 'data/processed/smoke-v1', 'data/processed/layered-candidate-v1'):
                with self.assertRaisesRegex(ValueError, 'protected'):
                    build(ROOT / protected / 'do-not-create', version)
            with self.assertRaisesRegex(ValueError, 'protected'):
                build(root / 'new', ROOT / 'data/raw/swe_bench_lite.manifest.json')


if __name__ == '__main__':
    unittest.main()
