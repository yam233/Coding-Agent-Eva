import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from datasets import load_from_disk
from harness.datasets.prepare_layered import build, validate_source
from harness.common.paths import ROOT


def read_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


class BuildTests(unittest.TestCase):
    def test_export_preserves_data_isolates_inputs_and_is_reproducible(self):
        original = {r['instance_id']: r for r in load_from_disk(str(ROOT / 'data/raw/swe_bench_lite'))['test']}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            version = root / 'VERSION.md'
            version.write_text('# Existing version\n')
            output = root / 'first'
            build(output, version)
            self.assertTrue(version.read_text().startswith('# Existing version\n'))
            expected = {'all': 300, 'smoke': 15, 'regression': 75}
            ids = {}
            for name, count in expected.items():
                rows = read_rows(output / name / 'evaluation.jsonl')
                self.assertEqual(len(rows), count)
                ids[name] = {r['instance_id'] for r in rows}
                self.assertEqual(len(ids[name]), count)
                for row in rows:
                    source = original[row['instance_id']]
                    self.assertEqual({k: v for k, v in row.items() if k != 'evaluation_labels'}, source)
                inputs = read_rows(output / name / 'agent-inputs.jsonl')
                for row in inputs:
                    self.assertEqual(set(row), {'instance_id', 'repo', 'base_commit', 'problem_statement'})
                manifest = json.loads((output / name / 'manifest.json').read_text())
                self.assertEqual(manifest['source']['revision'], '6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2')
                if name != 'all':
                    self.assertEqual(manifest['parent']['derived_version'], 'swe-bench-lite-labeled-candidate-v1')
                if name == 'regression':
                    prerequisite = manifest['selection']['prerequisite']
                    self.assertEqual(prerequisite['derived_version'], 'swe-bench-lite-smoke-candidate-v1')
                    self.assertEqual(prerequisite['manifest_sha256'], hashlib.sha256((output / 'smoke/manifest.json').read_bytes()).hexdigest())
                for filename, expected_hash in manifest['files_sha256'].items():
                    self.assertEqual(hashlib.sha256((output / name / filename).read_bytes()).hexdigest(), expected_hash)
            self.assertTrue(ids['smoke'] < ids['regression'] < ids['all'])
            self.assertEqual(len({r['repo'] for r in read_rows(output / 'regression/evaluation.jsonl')}), 12)
            self.assertEqual(len(read_rows(output / 'review-queue.jsonl')), 300)
            bundle = json.loads((output / 'manifest.json').read_text())
            for filename, digest in bundle['files_sha256'].items():
                self.assertEqual(hashlib.sha256((output / filename).read_bytes()).hexdigest(), digest)
            matrix = json.loads((output / 'scenario-matrix.json').read_text())
            self.assertEqual(sum(cell['count'] for cell in matrix['cells']), 300)
            saved_version = version.read_text()
            with self.assertRaises(FileExistsError):
                build(output, version)
            self.assertEqual(version.read_text(), saved_version)
            version2 = root / 'VERSION2.md'
            version2.write_text('# Existing version\n')
            output2 = root / 'second'
            build(output2, version2)
            for path in output.rglob('*'):
                if path.is_file() and path.name in ('evaluation.jsonl', 'agent-inputs.jsonl', 'instance_ids.txt', 'scenario-matrix.json', 'review-queue.jsonl'):
                    self.assertEqual(path.read_bytes(), (output2 / path.relative_to(output)).read_bytes())

    def test_checksum_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'part').write_text('corrupted')
            with self.assertRaises(ValueError):
                validate_source(root, {'files_sha256': {'part': '0'*64}})

    def test_protected_output_and_version_paths_rejected_before_source_read(self):
        # A temporary ROOT keeps this negative test from ever touching real mother data.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for folder in ('data/raw', 'data/processed/smoke-v1'):
                protected = root / folder
                protected.mkdir(parents=True)
                existing = protected / 'manifest.json'
                existing.write_text('ORIGINAL')
                with patch('harness.datasets.prepare_layered.ROOT', root):
                    with self.assertRaisesRegex(ValueError, 'protected'):
                        build(root / 'new-output', existing)
                    with self.assertRaisesRegex(ValueError, 'protected'):
                        build(protected / 'nested-output', root / 'VERSION.md')
                self.assertEqual(existing.read_text(), 'ORIGINAL')
                self.assertFalse((root / 'new-output').exists())

    def test_existing_version_entry_prevents_new_publish(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            version = root / 'VERSION.md'
            version.write_text('swe-bench-lite-labeled-candidate-v1')
            with self.assertRaises(ValueError):
                build(root / 'output', version)
            self.assertFalse((root / 'output').exists())


if __name__ == '__main__':
    unittest.main()
