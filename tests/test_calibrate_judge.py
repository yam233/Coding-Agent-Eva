"""All runs, humans, model responses and gold labels here are temporary fixtures."""
import copy
import importlib
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from harness.datasets.prepare_gold import OUTPUT, read_candidates
from harness.specialty.specialty_artifacts import digest, file_hashes
from tests.test_gold_workflow import VERSION_TEXT, fill_reviews, json_lines, test_run, write_json, write_lines


class CalibrateJudgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = None

    @classmethod
    def tearDownClass(cls):
        if cls.fixture is not None:
            cls.fixture.cleanup()

    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.grading.judge.calibrate_judge'))
        self.api = importlib.import_module('harness.grading.judge.calibrate_judge')
        if self.__class__.fixture is None:
            self._make_fixture()

    def _make_fixture(self):
        from harness.gold import gold_workflow
        from harness.grading.judge import judge_run
        cls = self.__class__
        cls.fixture = tempfile.TemporaryDirectory(prefix='synthetic-calibration-test-')
        cls.root = Path(cls.fixture.name)
        rows, _ = read_candidates()
        cls.mapping = {r['instance_id']: str(test_run(cls.root / 'runs', r)) for r in rows}
        for index, run_dir in enumerate(cls.mapping.values()):
            if index == 1:
                # Official grading may appear after making a calibration. Start
                # with a patch-exported source for which no invocation exists.
                path = Path(run_dir) / 'run.json'
                metadata = json.loads(path.read_text())
                metadata.update(status='patch_exported', container_cleanup='passed')
                write_json(path, metadata)
            events_path = Path(run_dir) / 'events.jsonl'
            events = json_lines(events_path)
            events[1]['observation']['content'] = [{'type': 'text', 'text': 'Synthetic check failed.'}]
            if index == 0:
                # SDK save-directory configuration does not mean native text was omitted.
                events[1]['observation']['full_output_save_dir'] = '/tmp/synthetic-test-output'
            write_lines(events_path, events)
        write_json(cls.root / 'run-map.json', cls.mapping)
        gold_workflow.prepare(cls.root / 'run-map.json', cls.root / 'forms')
        a = fill_reviews(json_lines(cls.root / 'forms/round-a.jsonl'), 'A')
        b = fill_reviews(json_lines(cls.root / 'forms/round-b.jsonl'), 'B')
        for wrappers, day in ((a, 1), (b, 8)):
            for wrapper in wrappers:
                wrapper['review']['reviewer']['id'] = 'synthetic-human-self-repeat'
                wrapper['review']['reviewed_at'] = f'2026-11-{day:02}T10:00:00+08:00'
        write_lines(cls.root / 'a.jsonl', a); write_lines(cls.root / 'b.jsonl', b)
        gold_workflow.compare(cls.root / 'a.jsonl', cls.root / 'b.jsonl', 'self_repeat', cls.root / 'comparison')
        decisions = json.loads((cls.root / 'comparison/adjudication-template.json').read_text())
        decisions.update(status='reviewed', adjudicator={'id': 'synthetic-human-self-repeat', 'kind': 'human'},
                         participants=['synthetic-human-self-repeat'], reviewed_at='2026-11-09T10:00:00+08:00',
                         rationale='Synthetic test fixture self-review only; not real human annotation')
        write_json(cls.root / 'decisions.json', decisions)
        (cls.root / 'VERSION.md').write_text(VERSION_TEXT)
        gold_workflow.finalize(cls.root / 'comparison', cls.root / 'decisions.json', cls.root / 'gold',
                               version_path=cls.root / 'VERSION.md')
        cls.judge_map = {}
        for wrapper in json_lines(cls.root / 'gold/gold-labels.jsonl'):
            review = wrapper['review']
            response = {key: review[key] for key in ('trace_assessment', 'dimensions', 'attribution')}
            out = cls.root / 'judges' / review['identity']['instance_id']
            with patch('harness.grading.judge.judge_run.request_completion', side_effect=lambda *a, before_send: (before_send(), {
                    'content': json.dumps(response), 'model': 'verified-serving-alias', 'finish_reason': 'stop', 'usage': {}})[1]):
                result = judge_run.run(wrapper['run_dir'], out, cache_dir=cls.root / 'cache')
            if result['status'] != 'scored_candidate':
                raise AssertionError('Synthetic Judge fixture did not validate')
            cls.judge_map[review['identity']['instance_id']] = str(out)
        write_json(cls.root / 'judge-map.json', cls.judge_map)

    def test_validated_self_repeat_gold_and_uniform_live_judge_can_enter_pilot(self):
        with tempfile.TemporaryDirectory() as td:
            output = Path(td) / 'calibration'
            report = self.api.build(self.root / 'gold', self.root / 'judge-map.json', output)
            self.assertTrue(report['calibration_pass'])
            self.assertTrue(report['eligible_for_pilot'])
            self.assertFalse(report['full_replacement_approved'])
            self.assertEqual(report['gold_annotation_mode'], 'self_repeat')
            self.assertEqual(report['counts']['gold'], 30)
            self.assertTrue((output / 'manifest.json').exists())
            self.assertTrue((output / 'report.md').exists())
            from harness.grading.judge import judge_run, policy
            run = next(iter(self.mapping.values()))
            plan = policy.Admission([(run, judge_run.CONFIG_PATH)], purpose='pilot', calibration=output)
            plan.check(run, judge_run.CONFIG_PATH)
            # Current calibration must be checked at the last paid boundary, even
            # when all previously indexed bytes remain intact.
            extra = output / 'new-unbound-file'
            extra.write_text('added after admission')
            with self.assertRaisesRegex(ValueError, 'inventory'):
                plan.consume(run, judge_run.CONFIG_PATH, '0' * 64)
            extra.unlink()
            other = Path(list(self.mapping.values())[1])
            self.assertNotEqual(str(other), run)
            grading = other / 'grading'
            grading.mkdir()
            try:
                write_json(grading / 'invocation.json', {})
                with self.assertRaisesRegex(ValueError, 'differ|changed|source|identity|checksum'):
                    plan.consume(run, judge_run.CONFIG_PATH, '0' * 64)
            finally:
                shutil.rmtree(grading)
            plan.consume(run, judge_run.CONFIG_PATH, '0' * 64)
            different = Path(td) / 'different.json'
            different.write_bytes(judge_run.CONFIG_PATH.read_bytes() + b' ')
            with self.assertRaisesRegex(ValueError, 'condition|calibration'):
                policy.Admission([(run, different)], purpose='pilot', calibration=output)
            (output / 'calibration.json').write_bytes(b'{}')
            with self.assertRaisesRegex(ValueError, 'changed'):
                plan.check(run, judge_run.CONFIG_PATH)

    def test_pilot_models_match_calibration_for_live_and_cached_results(self):
        from harness.cost_report import build_report
        from harness.grading.judge import judge_batch, judge_run
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            calibration = root / 'calibration'
            result = self.api.build(self.root / 'gold', self.root / 'judge-map.json', calibration)
            self.assertTrue(result['provider_model_alias_differs'])
            self.assertEqual(result['returned_models'], ['verified-serving-alias'])
            first, second = sorted(self.mapping)[:2]
            mapping = root / 'map.json'
            write_json(mapping, {k: self.mapping[k] for k in (first, second)})
            response = json.loads((Path(self.judge_map[first]) / 'response.json').read_bytes())
            alias_hit = judge_run.run(self.mapping[first], root / 'alias-hit', purpose='pilot',
                                      calibration=calibration, cache_dir=self.root / 'cache')
            self.assertEqual((alias_hit['status'], alias_hit['mode']), ('scored_candidate', 'cache_reused'))
            def differing_model(*args, before_send):
                before_send()
                return dict(content=response['content'], model='new-serving-model',
                            finish_reason='stop', usage={'cost': 0.58})

            for preseed in (False, True):
                case = root / str(preseed)
                cache = case / 'cache'
                with self.subTest(preseed=preseed), patch.object(
                        judge_run, 'request_completion', side_effect=differing_model):
                    if preseed:
                        judge_run.run(self.mapping[first], case / 'diagnostic', purpose='diagnostic',
                                      cache_dir=cache)
                    batch = case / 'batch'
                    judge_batch.build(mapping, batch, purpose='pilot', calibration=calibration, cache_dir=cache)
                    child = batch / 'results/0001'
                    manifest = json.loads((child / 'manifest.json').read_bytes())
                    self.assertEqual(manifest['status'], 'needs_review')
                    self.assertEqual(manifest['mode'], 'cache_reused' if preseed else 'live')
                    self.assertEqual(manifest['returned_model'], 'new-serving-model')
                    self.assertEqual(json.loads((child / 'response.json').read_bytes())['content'], response['content'])
                    self.assertEqual(json.loads((child / 'failure.json').read_bytes())['stage'], 'pilot_model_drift')
                    self.assertFalse((child / 'review.json').exists())
                    self.assertEqual(json.loads((batch / 'judge-map.json').read_bytes()), {})
                    self.assertEqual(len(list(cache.glob('*.json'))), int(preseed))
                    group, = build_report(judge_attempts=[cache / 'attempts'])['judge']
                    self.assertEqual(group['attempts'], 1)
                    self.assertEqual(group['known_subtotals']['observed_cost_usd'], 0.58)

    def test_missing_or_candidate_gold_is_rejected_without_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for gold in (root / 'missing', OUTPUT):
                with self.assertRaises((ValueError, FileNotFoundError)):
                    self.api.build(gold, self.root / 'judge-map.json', root / 'bad')
                self.assertFalse((root / 'bad').exists())

    def test_changed_gold_labels_remain_invalid_even_after_local_rehash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shutil.copytree(self.root / 'gold', root / 'forged-gold')
            labels = json_lines(root / 'forged-gold/gold-labels.jsonl')
            labels[0]['review']['dimensions']['planning']['score'] = 4
            write_lines(root / 'forged-gold/gold-labels.jsonl', labels)
            manifest = json.loads((root / 'forged-gold/manifest.json').read_text())
            manifest['files_sha256']['gold-labels.jsonl'] = digest(root / 'forged-gold/gold-labels.jsonl')
            write_json(root / 'forged-gold/manifest.json', manifest)
            with self.assertRaisesRegex(ValueError, 'gold|Gold|adjudicat'):
                self.api.build(root / 'forged-gold', self.root / 'judge-map.json', root / 'bad')
            self.assertFalse((root / 'bad').exists())

    def test_replay_has_exploratory_metrics_but_no_calibration_gate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mapping = copy.deepcopy(self.judge_map)
            key = sorted(mapping)[0]
            from harness.grading.judge import judge_run
            judge_run.run(self.mapping[key], root / 'replay', response_path=Path(mapping[key]) / 'response.json')
            mapping[key] = str(root / 'replay')
            write_json(root / 'map.json', mapping)
            report = self.api.build(self.root / 'gold', root / 'map.json', root / 'analysis')
            self.assertTrue(report['metric_thresholds_pass'])
            self.assertFalse(report['calibration_pass'])
            self.assertFalse(report['eligible_for_pilot'])
            self.assertIn('replay_results_exploratory_only', report['unavailable_reasons'])

    def test_cache_reuse_cannot_be_relabeled_as_fresh_live(self):
        from harness.grading.judge import judge_run
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            key = sorted(self.judge_map)[0]
            manifest = judge_run.run(self.mapping[key], root / 'hit', cache_dir=self.root / 'cache')
            self.assertEqual(manifest['mode'], 'cache_reused')
            write_json(root / 'map.json', dict(self.judge_map, **{key: str(root / 'hit')}))
            shutil.copyfile(Path(self.judge_map[key]) / 'receipt.json', root / 'hit/receipt.json')
            manifest['files_sha256']['receipt.json'] = digest(root / 'hit/receipt.json')
            manifest['mode'] = 'live'
            write_json(root / 'hit/manifest.json', manifest)
            with self.assertRaisesRegex(ValueError, 'receipt'):
                self.api.build(self.root / 'gold', root / 'map.json', root / 'bad')

    def test_pilot_rederives_verified_gold_map_and_rejects_edited_pass(self):
        from harness.grading.judge import judge_run, policy
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            key = sorted(self.judge_map)[0]
            write_json(root / 'map.json', {key: self.judge_map[key]})
            self.api.build(self.root / 'gold', root / 'map.json', root / 'partial')
            data = json.loads((root / 'partial/calibration.json').read_text())
            data.update(eligible_for_pilot=True, calibration_pass=True, unavailable_reasons=[])
            write_json(root / 'partial/calibration.json', data)
            manifest = json.loads((root / 'partial/manifest.json').read_text())
            manifest['calibration_pass'] = True
            manifest['files_sha256']['calibration.json'] = digest(root / 'partial/calibration.json')
            write_json(root / 'partial/manifest.json', manifest)
            with self.assertRaisesRegex(ValueError, 'calibration|Calibration'):
                policy.Admission([(self.mapping[key], judge_run.CONFIG_PATH)], purpose='pilot', calibration=root / 'partial')

    def test_wrong_manifest_model_fewshot_or_request_binding_rejected(self):
        for mutation in ('model', 'fewshot', 'request', 'config_hash', 'returned_model'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                mapping = copy.deepcopy(self.judge_map)
                key = sorted(mapping)[0]
                shutil.copytree(mapping[key], root / 'tampered')
                manifest = json.loads((root / 'tampered/manifest.json').read_text())
                if mutation == 'model':
                    manifest['model_id'] = 'different-model'
                elif mutation == 'fewshot':
                    manifest['example_instance_ids'] = [key]
                elif mutation == 'config_hash':
                    manifest.pop('judge_config_sha256')
                elif mutation == 'returned_model':
                    response = json.loads((root / 'tampered/response.json').read_text())
                    response['model'] = 'different-returned-model'
                    manifest['returned_model'] = response['model']
                    write_json(root / 'tampered/response.json', response)
                    manifest['files_sha256']['response.json'] = digest(root / 'tampered/response.json')
                else:
                    request = json.loads((root / 'tampered/request.json').read_text())
                    request['input_sha256'] = '0' * 64
                    write_json(root / 'tampered/request.json', request)
                    manifest['files_sha256']['request.json'] = digest(root / 'tampered/request.json')
                write_json(root / 'tampered/manifest.json', manifest)
                mapping[key] = str(root / 'tampered')
                write_json(root / 'map.json', mapping)
                with self.assertRaises(ValueError):
                    self.api.build(self.root / 'gold', root / 'map.json', root / 'bad')
                self.assertFalse((root / 'bad').exists())

    def test_no_output_overwrite_and_incomplete_map_does_not_pass(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with self.assertRaises((ValueError, FileExistsError)):
                self.api.build(self.root / 'gold', self.root / 'judge-map.json', self.root / 'gold')
            write_json(root / 'map.json', dict(list(self.judge_map.items())[:-1]))
            report = self.api.build(self.root / 'gold', root / 'map.json', root / 'partial')
            self.assertFalse(report['calibration_pass'])
            self.assertFalse(report['eligible_for_pilot'])
            self.assertEqual(len(report['counts']['missing_judge']), 1)

    def test_analysis_cannot_be_written_inside_a_source_run(self):
        output = Path(next(iter(self.mapping.values()))) / 'forbidden-calibration'
        try:
            with self.assertRaisesRegex(ValueError, 'source'):
                self.api.build(self.root / 'gold', self.root / 'judge-map.json', output)
            self.assertFalse(output.exists())
        finally:
            if output.exists():
                shutil.rmtree(output)

    def test_forged_scored_status_cannot_promote_abstained_judge_result(self):
        from harness.grading.judge import judge_run
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mapping = copy.deepcopy(self.judge_map)
            key = sorted(mapping)[0]
            review = json.loads((Path(mapping[key]) / 'review.json').read_text())
            response = {name: review[name] for name in ('trace_assessment', 'dimensions', 'attribution')}
            response['dimensions']['planning'].update(status='insufficient_evidence', score=None,
                                                       rationale='Fixture lacks criterion evidence', evidence=[])
            with patch('harness.grading.judge.judge_run.request_completion', side_effect=lambda *a, before_send: (before_send(), {
                    'content': json.dumps(response), 'model': 'deepseek-v4-pro', 'finish_reason': 'stop', 'usage': {}})[1]):
                result = judge_run.run(self.mapping[key], root / 'abstention', cache_dir=root / 'cache')
            self.assertEqual(result['status'], 'needs_review')
            result['status'] = 'scored_candidate'
            write_json(root / 'abstention/manifest.json', result)
            mapping[key] = str(root / 'abstention')
            write_json(root / 'map.json', mapping)
            with self.assertRaisesRegex(ValueError, 'incomplete|review|evidence'):
                self.api.build(self.root / 'gold', root / 'map.json', root / 'bad')
            self.assertFalse((root / 'bad').exists())


if __name__ == '__main__':
    unittest.main()
