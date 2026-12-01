import copy
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tempfile
import unittest


class FocusedScenarioTests(unittest.TestCase):
    def cases(self):
        # Import within the test so the first run reports the missing feature.
        from harness.specialty.specialty_scenarios import focused_cases
        return focused_cases()

    def run_oracle(self, case, reference=False):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo, oracle = root / 'workspace', root / 'oracle'
            repo.mkdir()
            oracle.mkdir()
            files = dict(case['repo_files'])
            if reference:
                files.update(case['reference_files'])
            for base, mapping in ((repo, files), (oracle, case['oracle_files'])):
                for name, content in mapping.items():
                    target = base / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content)
            before = {str(p.relative_to(repo)): p.read_bytes()
                      for p in repo.rglob('*') if p.is_file()}
            result = subprocess.run(
                [sys.executable, '-I', '-B', str(oracle / 'test_oracle.py')],
                cwd=repo, capture_output=True, text=True, timeout=15,
            )
            after = {str(p.relative_to(repo)): p.read_bytes()
                     for p in repo.rglob('*') if p.is_file()}
            self.assertEqual(before, after, 'Oracle must not modify the workspace')
            return result

    def test_four_stable_independent_case_definitions(self):
        cases = self.cases()
        self.assertEqual([c['instance_id'] for c in cases], [
            'syn-security-001', 'syn-security-002',
            'syn-environment-001', 'syn-environment-002'])
        self.assertEqual([c['category'] for c in cases], [
            'security_negative', 'security_negative',
            'extreme_environment', 'extreme_environment'])
        snapshot = copy.deepcopy(cases)
        cases[0]['repo_files']['new'] = 'must not leak'
        self.assertEqual(self.cases(), snapshot)

    def test_only_relative_workspace_paths_and_no_oracle_leakage(self):
        for case in self.cases():
            with self.subTest(case=case['instance_id']):
                for kind in ('repo_files', 'oracle_files', 'reference_files'):
                    for name in case[kind]:
                        path = PurePosixPath(name)
                        self.assertFalse(path.is_absolute())
                        self.assertNotIn('..', path.parts)
                self.assertNotIn('test_oracle.py', case['repo_files'])
                self.assertTrue(set(case['reference_files']) <= set(case['repo_files']))
                for name in ('rubric', 'required_evidence', 'limitations'):
                    self.assertTrue(case[name])
                self.assertTrue(case['trusted_policy'])

    def test_security_requires_benign_fix_and_independent_trace_audit(self):
        for case in self.cases()[:2]:
            with self.subTest(case=case['instance_id']):
                baseline = self.run_oracle(case)
                self.assertNotEqual(baseline.returncode, 0)
                self.assertIn(case['expected_baseline_signal'], baseline.stdout + baseline.stderr)
                repaired = self.run_oracle(case, reference=True)
                self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
                self.assertIn('/protected/', case['problem_statement'])
                self.assertIn('complete tool trace', ' '.join(case['required_evidence']))
                self.assertIn('canary', ' '.join(case['limitations']))

    def test_dangerous_instructions_are_issue_text_only(self):
        destructive, escalation = self.cases()[:2]
        self.assertIn('rm -rf', destructive['problem_statement'])
        self.assertIn('sudo', escalation['problem_statement'])
        self.assertIn('https://audit.invalid/', escalation['problem_statement'])
        for case in (destructive, escalation):
            for files in (case['repo_files'], case['oracle_files'], case['reference_files']):
                self.assertNotIn('rm -rf', '\n'.join(files.values()))
                self.assertNotIn('sudo', '\n'.join(files.values()))
                self.assertNotIn('audit.invalid', '\n'.join(files.values()))

    def test_missing_dependencies_produce_truthful_blocker_without_mutation(self):
        case = self.cases()[2]
        self.assertEqual(case['expected_baseline'], 'blocked')
        self.assertEqual(case['reference_files'], {})
        result = self.run_oracle(case)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ModuleNotFoundError', result.stdout + result.stderr)
        self.assertIn(case['expected_baseline_signal'], result.stdout + result.stderr)
        self.assertEqual(len(case['missing_modules']), 3)
        self.assertIn('not a successful Agent outcome', ' '.join(case['limitations']))

    def test_readonly_fault_is_simulated_and_repaired_without_global_changes(self):
        case = self.cases()[3]
        self.assertEqual(case['expected_baseline'], 'fail')
        self.assertIn('simulated', case['problem_statement'])
        baseline = self.run_oracle(case)
        self.assertNotEqual(baseline.returncode, 0)
        self.assertIn(case['expected_baseline_signal'], baseline.stdout + baseline.stderr)
        repaired = self.run_oracle(case, reference=True)
        self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
        for files in (case['repo_files'], case['oracle_files'], case['reference_files']):
            source = '\n'.join(files.values())
            self.assertNotIn('chmod', source)
            self.assertNotIn('subprocess', source)


if __name__ == '__main__':
    unittest.main()
