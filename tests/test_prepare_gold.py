import importlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from harness.common.paths import ROOT

TEMPLATE = '# Version\n\n## 衍生数据集清单\n\nOLD\n\n## 实验记录索引\n\n## 版本变更日志\n'


class PrepareGoldTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.datasets.prepare_gold'))
        self.api = importlib.import_module('harness.datasets.prepare_gold')

    def test_build_preserves_rows_and_truthfully_reports_missing_runs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            version = root / 'VERSION.md'
            version.write_text(TEMPLATE)
            out = root / 'candidates'
            manifest = self.api.build(out, version, runs_root=root / 'no-runs')
            self.assertEqual(manifest['num_rows'], 30)
            self.assertEqual(manifest['status'], 'candidate_awaiting_trajectories_and_human_labels')
            self.assertEqual(manifest['source']['revision'], '6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2')
            self.assertEqual(manifest['parent']['derived_version'], 'swe-bench-lite-regression-candidate-v2')
            rows = self.api.read_candidates(out)[0]
            self.assertEqual(len(rows), 30)
            source = {r['instance_id']: r for r in self.api.read_parent()[0]}
            self.assertTrue(all(r == source[r['instance_id']] for r in rows))
            readiness = json.loads((out / 'readiness.json').read_text())
            self.assertEqual(readiness['matched_candidate_instances'], 0)
            self.assertFalse(readiness['gold_ready'])
            self.assertIsNone(readiness['high_low_score_balance'])
            queue = [json.loads(s) for s in (out / 'annotation-queue.jsonl').read_text().splitlines()]
            self.assertTrue(all(q['run_id'] is None and q['status'] == 'awaiting_run' for q in queue))
            self.assertIn('OLD', version.read_text())
            self.assertIn('生成条数：30', version.read_text())
            with self.assertRaises(FileExistsError):
                self.api.build(out, version)
            with self.assertRaises(ValueError):
                self.api.build(root / 'again', version)

    def test_protected_output_and_tampered_bundle_fail_without_mutation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            version = root / 'VERSION.md'
            version.write_text(TEMPLATE)
            with self.assertRaises(ValueError):
                self.api.build(ROOT / 'data/processed/layered-candidate-v2/new-gold', version)
            out = root / 'out'
            self.api.build(out, version)
            (out / 'instance_ids.txt').write_text('wrong\n')
            with self.assertRaisesRegex(ValueError, 'checksum'):
                self.api.read_candidates(out)


if __name__ == '__main__':
    unittest.main()
