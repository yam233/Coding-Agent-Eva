"""Round-A materials use synthetic local records; no model or Docker calls."""
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from harness.common.paths import ROOT
from harness.datasets.prepare_gold import PARENT, read_candidates
from harness.grading.score_run import build as score_run
from tests.test_gold_workflow import test_run, write_json


def fixture(root, row, graded=False):
    folder = test_run(root, row)
    events = [json.loads(s) for s in (folder / 'events.jsonl').read_text().splitlines()]
    events[0]['thought'] = 'PRIVATE_REASONING_MUST_NOT_APPEAR'
    events[1]['observation']['content'] = [{'type': 'text', 'text': 'Synthetic observed test output'}]
    (folder / 'events.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))
    if graded:
        run = json.loads((folder / 'run.json').read_text())
        patch = 'diff --git a/fixture.py b/fixture.py\n'
        run.update(status='patch_exported', container_cleanup='passed', patch_sha256=hashlib.sha256(patch.encode()).hexdigest())
        write_json(folder / 'run.json', run)
        (folder / 'patch.diff').write_text(patch)
        write_json(folder / 'predictions.jsonl', {'instance_id': row['instance_id'], 'model_patch': patch})
        groups = {key: json.loads(row[key]) if isinstance(row[key], str) else row[key]
                  for key in ('FAIL_TO_PASS', 'PASS_TO_PASS')}
        grading = folder / 'grading'; (grading / 'logs').mkdir(parents=True)
        write_json(grading / 'logs/report.json', {row['instance_id']: {
            'resolved': True, 'patch_is_None': False, 'patch_exists': True,
            'patch_successfully_applied': True,
            'tests_status': {key: {'success': tests, 'failure': []} for key, tests in groups.items()}}})
        write_json(grading / 'invocation.json', {
            'swebench_version': '4.1.0', 'source_commit': '726c5461e2ef52d83cf1ea2107870a8bb3328d57',
            'exit_code': 0, 'evaluation_completed': True, 'instance_reports': ['logs/report.json'],
            'resolved': True, 'patch_successfully_applied': True,
            'command': [str(ROOT / '.venv-swebench/bin/python'), '-m', 'swebench.harness.run_evaluation',
                '--dataset_name', str(PARENT / 'evaluation.jsonl'), '--split', 'test',
                '--predictions_path', str(folder / 'predictions.jsonl'), '--instance_ids', row['instance_id'],
                '--run_id', run['run_id']]})
        (grading / 'logs/test_output.txt').write_text('Synthetic official-log fixture, not an actual evaluation.\n')
    return folder


class RoundAMaterialsTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.gold.prepare_round_a'))
        self.api = importlib.import_module('harness.gold.prepare_round_a')
        self.rows, _ = read_candidates()

    def make(self, root, *, count=1, graded=False):
        mapping = {row['instance_id']: None for row in self.rows}
        for row in self.rows[:count]:
            mapping[row['instance_id']] = str(fixture(root / 'runs', row, graded))
        path = root / 'map.json'; write_json(path, mapping)
        return path, mapping

    def test_no_runs_stays_pending_without_fake_forms(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); mapping, _ = self.make(root, count=0)
            result = self.api.build(mapping, root / 'materials')
            self.assertEqual(result['counts']['pending'], 30)
            self.assertEqual(result['counts']['annotatable'], 0)
            self.assertFalse(result['gold_exported'])
            self.assertFalse((root / 'materials/workflow').exists())

    def test_materials_are_blank_bound_observable_and_have_no_judge_examples(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); mapping, runs = self.make(root, graded=True)
            run = Path(next(value for value in runs.values() if value))
            before = {str(p): p.read_bytes() for p in run.rglob('*') if p.is_file()}
            result = self.api.build(mapping, root / 'materials')
            self.assertEqual(result['counts']['annotatable'], 1)
            payload = json.loads((root / 'materials/materials.json').read_text())
            case = next(c for c in payload['cases'] if c['annotatable'])
            self.assertEqual(case['hard']['status'], 'resolved')
            self.assertEqual(case['task']['problem_statement'], self.rows[0]['problem_statement'])
            self.assertIsNone(case['template']['review']['reviewer']['id'])
            self.assertIsNone(case['template']['review']['reviewed_at'])
            self.assertTrue(all(v['score'] is None for v in case['template']['review']['dimensions'].values()))
            self.assertEqual(case['template']['review']['annotation_protocol']['round'], 'A')
            contents = (root / 'materials/index.html').read_text()
            self.assertNotIn('PRIVATE_REASONING_MUST_NOT_APPEAR', contents)
            self.assertNotIn('synthetic-low', contents)
            self.assertNotIn('round-b.jsonl', contents)
            self.assertTrue(case['official_logs'])
            self.assertEqual(before, {str(p): p.read_bytes() for p in run.rglob('*') if p.is_file()})
            # Relocated generated workflow retains valid provenance after staging rename.
            manifest = json.loads((root / 'materials/workflow/manifest.json').read_text())
            for path, wanted in manifest['source_files_sha256'].items():
                self.assertEqual(hashlib.sha256(Path(path).read_bytes()).hexdigest(), wanted)

    def test_ungraded_real_failure_can_be_annotated_without_hard_zero(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); mapping, _ = self.make(root)
            result = self.api.build(mapping, root / 'materials')
            self.assertEqual(result['counts']['annotatable'], 1)
            case = json.loads((root / 'materials/materials.json').read_text())['cases'][0]
            self.assertEqual(case['hard']['status'], 'not_evaluated')
            self.assertIsNone(case['hard']['resolved'])

    def test_missing_observation_body_is_review_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); mapping, runs = self.make(root)
            run = Path(next(v for v in runs.values() if v))
            events = [json.loads(s) for s in (run / 'events.jsonl').read_text().splitlines()]
            del events[1]['observation']['content']
            (run / 'events.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))
            result = self.api.build(mapping, root / 'materials')
            self.assertEqual(result['counts']['annotatable'], 0)
            self.assertEqual(result['counts']['needs_review'], 1)

    def test_inconsistent_run_event_count_only_blocks_affected_case(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); mapping, runs = self.make(root, count=2)
            run = Path(next(v for v in runs.values() if v))
            metadata = json.loads((run / 'run.json').read_text())
            metadata['event_counts'] = {'ActionEvent': 999}
            write_json(run / 'run.json', metadata)
            result = self.api.build(mapping, root / 'materials')
            self.assertEqual(result['counts']['annotatable'], 1)
            self.assertEqual(result['counts']['needs_review'], 1)
            payload = json.loads((root / 'materials/materials.json').read_text())
            self.assertFalse(payload['cases'][0]['annotatable'])
            self.assertTrue(payload['cases'][1]['annotatable'])

    def test_html_embedded_data_cannot_close_script(self):
        payload = {'package_id': 'fixture', 'cases': [], 'rubric': {},
                   'unsafe': '</script><script>alert(1)</script>', 'marker': '@@SCRIPT@@ @@DATA@@'}
        html = self.api.render_page(payload)
        self.assertNotIn('</script><script>alert(1)</script>', html)
        self.assertIn('\\u003c/script', html)
        embedded = re.search(r'<script id="material-data" type="application/json">(.*?)</script>', html, re.DOTALL)
        self.assertEqual(json.loads(embedded.group(1)), payload)

    def test_protected_or_existing_outputs_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); mapping, runs = self.make(root)
            run = Path(next(v for v in runs.values() if v))
            with self.assertRaises(ValueError): self.api.build(mapping, run / 'materials')
            with self.assertRaises(FileExistsError): self.api.build(mapping, root)

    @unittest.skipUnless(shutil.which('node'), 'Node is used only for browser-form contract verification')
    def test_browser_form_exports_existing_review_schema_and_requires_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); mapping, _ = self.make(root, graded=True)
            self.api.build(mapping, root / 'materials')
            payload = json.loads((root / 'materials/materials.json').read_text())
            case = next(c for c in payload['cases'] if c['annotatable'])
            form = {'complete': 'true', 'traceRationale': 'All synthetic observations are present',
                    'independent': True, 'dimensions': {key: {'status': 'scored', 'score': '3',
                        'rationale': 'Synthetic criterion evidence, not real labels', 'evidence': 'a1 | Observed command'}
                        for key in case['template']['review']['dimensions']},
                    'attributionStatus': 'not_applicable', 'attributionRationale': 'Official fixture resolved',
                    'causes': []}
            script = "const a=require(process.argv[1]);let s='';process.stdin.on('data',x=>s+=x);process.stdin.on('end',()=>{const d=JSON.parse(s); console.log(JSON.stringify(a.makeReview(d.case,d.form,'synthetic-human','2026-11-30T01:00:00+08:00')));});"
            args = ['node', '-e', script, str(ROOT / 'harness/assets/round_a_page.js')]
            result = subprocess.run(args, input=json.dumps({'case': case, 'form': form}), text=True, capture_output=True, check=True)
            wrapper = json.loads(result.stdout)
            self.assertEqual(wrapper['review']['reviewer'], {'id': 'synthetic-human', 'kind': 'human'})
            self.assertEqual(wrapper['review']['annotation_protocol'], {'round': 'A', 'independent': True, 'saw_other_labels': False})
            review_path = root / 'review.json'; write_json(review_path, wrapper['review'])
            score_run(wrapper['run_dir'], root / 'validated', review_path)
            form['dimensions']['planning']['evidence'] = 'fake-event | Unsupported reference'
            failed = subprocess.run(args, input=json.dumps({'case': case, 'form': form}), text=True, capture_output=True)
            self.assertNotEqual(failed.returncode, 0)

    @unittest.skipUnless(shutil.which('node'), 'Node verifies draft recovery without a browser')
    def test_malformed_backup_rejected_before_replacing_current_drafts(self):
        script = """
const api=require(process.argv[1]);
const data={package_id:'fixture',cases:[{instance_id:'one'}]};
const saved={backup_version:'coding-round-a-draft-v1',package_id:'fixture',reviewer:'',drafts:{}};
api.validateBackup(saved,data);
saved.drafts.one={form:{}};
try {api.validateBackup(saved,data); process.exit(1);} catch (_) {}
saved.drafts={unknown:{form:{}}};
try {api.validateBackup(saved,data); process.exit(2);} catch (_) {}
"""
        subprocess.run(['node', '-e', script, str(ROOT / 'harness/assets/round_a_page.js')], check=True, capture_output=True)


if __name__ == '__main__': unittest.main()
