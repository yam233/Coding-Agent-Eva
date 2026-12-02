"""中文展示不能改写原始证据或标注身份。"""

import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import re
import tempfile
import unittest


class ChineseReaderTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.gold.prepare_chinese_reader'))
        self.api = importlib.import_module('harness.gold.prepare_chinese_reader')

    def fixture(self, root):
        source = root / 'original'
        source.mkdir()
        payload = {'package_id': 'original-review-identity', 'cases': [
            {'instance_id': 'case-1', 'task': {'problem_statement': 'Original issue'},
             'template': {'review': {'identity': {'run_id': 'original-run'}}}}]}
        (source / 'materials.json').write_text(json.dumps(payload))
        (source / 'index.html').write_text('原始页面')
        (source / 'round-a.template.jsonl').write_text('原始空白表')
        manifest = {'package_id': payload['package_id'], 'files_sha256': {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()}}
        (source / 'manifest.json').write_text(json.dumps(manifest))
        translations = root / 'translations.json'
        translations.write_text(json.dumps([{'instance_id': 'case-1', 'title_zh': '中文标题',
            'problem_statement_zh': '中文问题 </script><script>外部文本</script>',
            'source_problem_statement_sha256': hashlib.sha256(b'Original issue').hexdigest()}]))
        return source, translations

    def test_preserves_evidence_identity_and_escapes_translation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source, translations = self.fixture(root)
            before = {p.name: p.read_bytes() for p in source.iterdir()}
            output = root / 'chinese'
            self.api.build(source, translations, output)
            self.assertEqual(before, {p.name: p.read_bytes() for p in source.iterdir()})
            for name in ('materials.json', 'round-a.template.jsonl'):
                self.assertEqual(before[name], (output / name).read_bytes())
            html = (output / 'index.html').read_text()
            self.assertNotIn('</script><script>外部文本', html)
            match = re.search(r'<script id="task-translations" type="application/json">(.*?)</script>', html, re.S)
            self.assertEqual(json.loads(match.group(1)), json.loads(translations.read_text()))
            manifest = json.loads((output / 'manifest.json').read_text())
            self.assertEqual(manifest['package_id'], 'original-review-identity')
            for name, wanted in manifest['files_sha256'].items():
                self.assertEqual(hashlib.sha256((output / name).read_bytes()).hexdigest(), wanted)

    def test_rejects_wrong_translation_binding_and_modified_source(self):
        for mode in ('hash', 'duplicate', 'source'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                root = Path(td); source, translations = self.fixture(root)
                data = json.loads(translations.read_text())
                if mode == 'hash': data[0]['source_problem_statement_sha256'] = '0' * 64
                elif mode == 'duplicate': data.append(data[0])
                else: (source / 'round-a.template.jsonl').write_text('被修改的空白表')
                translations.write_text(json.dumps(data))
                with self.assertRaises(ValueError): self.api.build(source, translations, root / 'chinese')
                self.assertFalse((root / 'chinese').exists())

    def test_refuses_existing_or_nested_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source, translations = self.fixture(root)
            with self.assertRaises(FileExistsError): self.api.build(source, translations, source)
            with self.assertRaises(ValueError): self.api.build(source, translations, source / 'new')


if __name__ == '__main__':
    unittest.main()
