import importlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from harness.common.paths import ROOT


TEMPLATE = '# Versions\n\n## 衍生数据集清单\n\nOLD RECORD\n\n## 实验记录索引\n\n## 版本变更日志\n'


class PrepareSpecialtyTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.specialty.prepare_specialty'))
        self.api = importlib.import_module('harness.specialty.prepare_specialty')

    def test_composition_counts_unique_official_cases_and_enforces_ten_percent(self):
        official = [f'official-{i}' for i in range(80)]
        result = self.api.composition(official, ['s1', 's2', 's3', 's4', 's5', 's6'])
        self.assertEqual(result['unique_total'], 86)
        self.assertAlmostEqual(result['supplement_fraction'], 6 / 86)
        for ids in ([f's{i}' for i in range(9)], ['s1', 's1'], ['official-0']):
            with self.assertRaises(ValueError):
                self.api.composition(official, ids)

    def test_build_exports_six_fixtures_provenance_checks_and_version(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            version = root / 'VERSION.md'
            version.write_text(TEMPLATE)
            out = root / 'specialty'
            manifest = self.api.build(out, version)
            self.assertEqual(manifest['counts'], {'security_negative': 2, 'extreme_environment': 2, 'long_context': 2})
            self.assertEqual(manifest['source']['kind'], 'original_synthetic')
            self.assertIsNone(manifest['source']['hf_commit'])
            self.assertIsNone(manifest['source']['upstream_derived_version'])
            self.assertEqual(manifest['localization_parent']['version'], 'coding-agent-specialty-candidate-v1')
            self.assertEqual(manifest['localization_parent']['manifest_sha256'], self.api.LOCALIZATION_PARENT_SHA256)
            self.assertEqual(manifest['composition']['unique_total'], 86)
            self.assertEqual(manifest['companion_baseline']['source']['revision'], '6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2')
            self.api.verify_bundle(out)
            cases = json.loads((out / 'cases.json').read_text())
            self.assertEqual(len(cases), 6)
            self.assertTrue(all(r['status'] == 'candidate_unreviewed' for r in cases))
            inputs = [json.loads(s) for s in (out / 'agent-inputs.jsonl').read_text().splitlines()]
            self.assertTrue(all(set(r) == {'instance_id', 'repo', 'base_commit', 'problem_statement'} for r in inputs))
            results = json.loads((out / 'selfcheck.json').read_text())['cases']
            self.assertEqual(len(results), 6)
            self.assertTrue(all(r['status'] == 'passed' and not r['agent_executed'] for r in results))
            self.assertEqual(sum(r['reference'] is not None for r in results), 5)
            text = version.read_text()
            self.assertIn('OLD RECORD', text)
            self.assertLess(text.index('### coding-agent-specialty-candidate-v2-zh'), text.index('## 实验记录索引'))
            self.assertIn('6/86', text)
            self.assertIn(manifest['created_at'][:10], text)
            with self.assertRaises(FileExistsError):
                self.api.build(out, version)
            with self.assertRaisesRegex(ValueError, '已有记录'):
                self.api.build(root / 'another', version)
            self.assertFalse((root / 'another').exists())

    def test_rejects_protected_paths_and_bad_version_before_publication(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            version = root / 'VERSION.md'
            version.write_text(TEMPLATE)
            for path in ['data/raw/new-specialty', 'data/processed/layered-candidate-v1/new-specialty',
                         'data/processed/layered-candidate-v2/new-specialty', 'data/processed/smoke-v1/new-specialty']:
                with self.assertRaises(ValueError):
                    self.api.build(ROOT / path, version)
                self.assertFalse((ROOT / path).exists())
            version.write_text('Missing headings')
            with self.assertRaises(ValueError):
                self.api.build(root / 'invalid', version)
            self.assertFalse((root / 'invalid').exists())


if __name__ == '__main__':
    unittest.main()
