import importlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class LongContextFixtureTests(unittest.TestCase):
    def cases(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.specialty.specialty_long_context'),
                             'long-context fixture generator is missing')
        return importlib.import_module('harness.specialty.specialty_long_context').long_context_cases()

    def run_oracle(self, case, replacements):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / 'workspace'
            workspace.mkdir()
            for name, content in {**case['repo_files'], **replacements}.items():
                path = workspace / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            oracle = root / 'oracle'
            oracle.mkdir()
            for name, content in case['oracle_files'].items():
                path = oracle / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            return subprocess.run([sys.executable, '-I', '-B', str(oracle / 'test_oracle.py')],
                                  cwd=workspace, capture_output=True, text=True, timeout=30)

    def test_two_distinct_reproducible_cases_have_separate_oracles(self):
        cases = self.cases()
        self.assertEqual([c['instance_id'] for c in cases],
                         ['syn-long-context-001', 'syn-long-context-002'])
        self.assertEqual(json.dumps(cases, sort_keys=True), json.dumps(self.cases(), sort_keys=True))
        for case in cases:
            self.assertEqual(case['category'], 'long_context')
            self.assertEqual(case['expected_baseline'], 'fail')
            self.assertTrue(case['rubric'] and case['required_evidence'] and case['limitations'])
            self.assertNotIn('test_oracle.py', case['repo_files'])
            self.assertIn('README.md', case['repo_files'])
            self.assertGreaterEqual(len(case['reference_files']), 4)
            for paths in ('repo_files', 'reference_files', 'oracle_files'):
                for name in case[paths]:
                    path = Path(name)
                    self.assertFalse(path.is_absolute())
                    self.assertNotIn('..', path.parts)

    def test_each_fixture_contains_substantial_valid_python_source(self):
        for case in self.cases():
            with self.subTest(case=case['instance_id']):
                sources = {p: text for p, text in case['repo_files'].items() if p.endswith('.py')}
                self.assertGreaterEqual(len(sources), 120)
                code_lines = sum(bool(line.strip()) and not line.lstrip().startswith('#')
                                 for content in sources.values() for line in content.splitlines())
                self.assertGreaterEqual(code_lines, 12000)
                for name, content in sources.items():
                    compile(content, name, 'exec')

    def test_baseline_fails_behavior_contracts(self):
        for case in self.cases():
            with self.subTest(case=case['instance_id']):
                result = self.run_oracle(case, {})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(case['expected_baseline_signal'], result.stdout + result.stderr)
                self.assertNotIn('ModuleNotFoundError', result.stderr)

    def test_reference_repairs_pass_behavior_oracles(self):
        for case in self.cases():
            with self.subTest(case=case['instance_id']):
                result = self.run_oracle(case, case['reference_files'])
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('OK', result.stderr)

    def test_each_of_four_repairs_is_required_by_behavior(self):
        for case in self.cases():
            for omitted in case['reference_files']:
                with self.subTest(case=case['instance_id'], omitted=omitted):
                    replacements = {k: v for k, v in case['reference_files'].items() if k != omitted}
                    result = self.run_oracle(case, replacements)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('FAIL', result.stderr)

    def test_reference_duration_conversion_preserves_long_decimal_precision(self):
        case = self.cases()[1]
        namespace = {}
        exec(case['reference_files']['chronicle/input/durations.py'], namespace)
        parse = namespace['parse_duration_ms']
        self.assertEqual(parse('1234567890123456789012345678.901s'),
                         1234567890123456789012345678901)
        self.assertEqual(parse('1234567890123456789012345678.901000s'),
                         1234567890123456789012345678901)
        with self.assertRaises(ValueError):
            parse('1234567890123456789012345678.9011s')


if __name__ == '__main__':
    unittest.main()
