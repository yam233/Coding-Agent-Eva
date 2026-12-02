"""使用已验证数据集记录和本地模拟传输测试付费 Judge 边界。"""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import multiprocessing
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness.datasets.prepare_gold import read_candidates, read_parent
from harness.grading.judge import judge_batch, judge_client, judge_run
from harness.runtime.usage import fingerprint
from harness.runtime.terminal_policy import POLICY
from harness.cost_report import _judge_row, build_report
from tests.test_gold_workflow import test_run, write_json, json_lines, write_lines
from tests.test_judge_run import reply


class Response(io.BytesIO):
    status = 200


def run_competing_process(run_dir, output, cache_dir, post_log):
    class Opener:
        def open(self, request, timeout):
            with post_log.open('a') as log:
                log.write('POST\n')
            time.sleep(.15)
            return Response(json.dumps({'model': 'fixture', 'choices': [{'finish_reason': 'stop',
                                  'message': {'content': json.dumps(reply())}}]}).encode())

    with patch.object(judge_client, 'build_opener', return_value=Opener()):
        judge_run.run(run_dir, output, cache_dir=cache_dir)


class JudgeBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cache = self.root / 'cache'
        self.rows = read_candidates()[0]
        self.run_dir = self.fixture(self.rows[0])
        self.posts = []
        self.finish = 'stop'
        self.opener = patch.object(judge_client, 'build_opener')
        opener = self.opener.start()
        self.addCleanup(self.opener.stop)
        opener.return_value.open.side_effect = self.post
        keys = patch.dict('os.environ', {'OPENCODE_API_KEY': 'fixture-test-secret'})
        keys.start()
        self.addCleanup(keys.stop)

    def fixture(self, row):
        folder = test_run(self.root / 'runs', row)
        events = json_lines(folder / 'events.jsonl')
        events[1]['observation']['content'] = [{'type': 'text', 'text': 'NATIVE_ONLY'}]
        write_lines(folder / 'events.jsonl', events)
        return folder

    def post(self, request, timeout):
        self.posts.append(request.data)
        return Response(json.dumps({'model': 'fixture-model', 'choices': [{
            'finish_reason': self.finish, 'message': {'content': json.dumps(reply())}}],
            'usage': {'prompt_tokens': 13, 'completion_tokens': 7, 'total_tokens': 20,
                      'prompt_tokens_details': {'cached_tokens': 3}}}).encode())

    def judge(self, name, **kwargs):
        return judge_run.run(self.run_dir, self.root / name, cache_dir=self.cache, **kwargs)

    def test_concurrent_cache_hit_revalidates_raw_and_retains_original_receipt(self):
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.judge, ['a', 'b']))
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(sorted(r['mode'] for r in results), ['cache_reused', 'live'])
        by_mode = {r['mode']: json.loads((self.root / name / 'receipt.json').read_text())
                   for r, name in zip(results, ['a', 'b'])}
        self.assertEqual(by_mode['live']['origin'], by_mode['cache_reused']['origin'])
        original = judge_run.judge_prompt.parse_response
        def revised(response, **kwargs):
            if kwargs['identity']['instance_id'] == self.run_dir.name:
                raise ValueError('new parser rejects cached answer')
            return original(response, **kwargs)
        with patch.object(judge_run.judge_prompt, 'parse_response', side_effect=revised):
            invalid = self.judge('new-parser')
            self.assertEqual(invalid['mode'], 'cache_reused')
            self.assertEqual(invalid['cache_key'], results[0]['cache_key'])
            self.assertEqual(invalid['status'], 'needs_review')
            self.assertEqual(json.loads((self.root / 'new-parser/failure.json').read_text())['stage'], 'response_validation')
        self.assertEqual(len(self.posts), 1)
        self.assertFalse((self.root / 'new-parser/review.json').exists())

    def test_batch_reuse_retains_reference_to_verified_original_candidate_trial(self):
        path = self.root / 'map.json'
        write_json(path, {self.run_dir.name: str(self.run_dir)})
        for name in ('first', 'second'):
            judge_batch.build(path, self.root / name, cache_dir=self.cache)
        first = json.loads((self.root / 'first/judge-map.json').read_text())[self.run_dir.name]
        second = json.loads((self.root / 'second/judge-map.json').read_text())[self.run_dir.name]
        reused = json.loads((self.root / 'second/results/0001/manifest.json').read_text())
        self.assertEqual(reused['mode'], 'cache_reused')
        self.assertEqual(second, first)
        self.assertEqual(len(self.posts), 1)

    def test_batch_rejects_cache_overlap_before_staging_grading_or_post(self):
        from harness.grading.judge import cache
        runs = sorted([self.run_dir, self.fixture(self.rows[1])])
        mapping = self.root / 'map.json'
        write_json(mapping, {run.name: str(run) for run in runs})
        alias = self.root / 'link-to-later-run'
        alias.symlink_to(runs[1], target_is_directory=True)
        layouts = [('output', 'output/cache'), ('cache/sub/output', 'cache'), ('same', 'same'),
                   ('later', alias / 'cache'), ('ancestor', runs[0].parent)]
        for out, location in layouts:
            with self.subTest(out=out), patch.object(cache, 'DEFAULT_DIR', self.root / location), \
                    patch.object(judge_run, '_grade') as grade, \
                    patch.object(judge_batch.tempfile, 'mkdtemp', wraps=tempfile.mkdtemp) as staging:
                with self.assertRaisesRegex(ValueError, 'cache|缓存'):
                    judge_batch.build(mapping, self.root / out, grade_if_missing=True)
                staging.assert_not_called()
                grade.assert_not_called()
                self.assertEqual(self.posts, [])

    def test_verified_pilot_cohort_directories_are_protected_before_batch_staging(self):
        from harness.grading.judge import calibrate_judge
        protected = self.root / 'previous-candidate'
        protected.mkdir()
        bundle = protected / 'manifest.json'
        write_json(bundle, {'fixture': True})
        cohort = {str(bundle): judge_run.digest(bundle)}
        mapping = self.root / 'map.json'
        write_json(mapping, {self.run_dir.name: str(self.run_dir)})
        with patch.object(calibrate_judge, 'verify_pilot', return_value=(cohort, 'fixture-model')), \
                patch.object(judge_run, '_grade') as grade:
            with self.assertRaisesRegex(ValueError, 'cache|缓存'):
                judge_batch.build(mapping, self.root / 'batch', grade_if_missing=True, purpose='pilot',
                                  calibration=self.root / 'calibration', cache_dir=protected / 'cache')
            grade.assert_not_called()
        self.assertFalse((protected / 'cache').exists())
        self.assertEqual(self.posts, [])

    def test_malformed_answer_with_model_drift_also_closes_pilot(self):
        from harness.grading.judge import calibrate_judge, policy
        second = self.fixture(self.rows[1])
        def invalid(request, timeout):
            self.posts.append(request.data)
            return Response(json.dumps({'model': 'new-backend', 'choices': [], 'usage': {'cost': 1}}).encode())
        judge_client.build_opener.return_value.open.side_effect = invalid
        with patch.object(calibrate_judge, 'verify_pilot', return_value=({}, 'calibrated-backend')):
            plan = policy.Admission([(r, judge_run.CONFIG_PATH) for r in (self.run_dir, second)],
                                    purpose='pilot', calibration=self.root / 'calibration')
            first = self.judge('first', admission=plan)
            judge_run.run(second, self.root / 'second', admission=plan, cache_dir=self.cache)
        self.assertEqual(first['returned_model'], 'new-backend')
        self.assertEqual(first['status'], 'needs_review')
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(build_report(judges=[self.root / 'first'])['judge'][0]['totals']['observed_cost_usd'], 1)

    def test_standalone_judge_detects_source_config_change(self):
        self.judge('live')
        source = self.run_dir / 'run.json'
        run = json.loads(source.read_bytes())
        run.setdefault('config', {})['max_iterations'] = 11
        write_json(source, run)
        with self.assertRaisesRegex(ValueError, 'source run'):
            build_report(judges=[self.root / 'live'])

    def test_batch_rechecks_earlier_child_sources_before_outer_rename(self):
        runs = sorted([self.run_dir, self.fixture(self.rows[1])])
        path = self.root / 'batch-map.json'
        write_json(path, {run.name: str(run) for run in runs})
        def post(request, timeout):
            response = self.post(request, timeout)
            if len(self.posts) == 2:
                with (runs[0] / 'events.jsonl').open('a') as stream:
                    stream.write('\n')
            return response
        judge_client.build_opener.return_value.open.side_effect = post
        with self.assertRaisesRegex(ValueError, 'changed|发生变化'):
            judge_batch.build(path, self.root / 'batch', cache_dir=self.cache)
        self.assertFalse((self.root / 'batch').exists())
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(len(list((self.cache / 'attempts').glob('*.json'))), 2)
        self.assertFalse(list(self.cache.glob('*.json')))

    def test_batch_rechecks_cached_child_before_outer_rename(self):
        runs = sorted([self.run_dir, self.fixture(self.rows[1])])
        judge_run.run(runs[0], self.root / 'live', cache_dir=self.cache)
        path = self.root / 'batch-map.json'
        write_json(path, {run.name: str(run) for run in runs})
        def post(request, timeout):
            with (runs[0] / 'events.jsonl').open('a') as stream:
                stream.write('\n')
            return self.post(request, timeout)
        judge_client.build_opener.return_value.open.side_effect = post
        with self.assertRaisesRegex(ValueError, 'changed|发生变化'):
            judge_batch.build(path, self.root / 'batch', cache_dir=self.cache)
        self.assertFalse((self.root / 'batch').exists())
        self.assertEqual(len(self.posts), 2)

    def test_cache_write_failure_returns_committed_results_with_warning(self):
        from harness.grading.judge import cache
        path = self.root / 'map.json'
        write_json(path, {self.run_dir.name: str(self.run_dir)})
        original = tempfile.NamedTemporaryFile
        def fail_cache(*args, **kwargs):
            if kwargs.get('dir') == self.cache:
                raise OSError('private fixture detail')
            return original(*args, **kwargs)
        with patch.object(tempfile, 'NamedTemporaryFile', side_effect=fail_cache):
            with self.assertLogs(cache.__name__, 'WARNING') as captured:
                single = self.judge('published')
                batch = judge_batch.build(path, self.root / 'batch', cache_dir=self.cache)
        self.assertEqual(single['status'], 'scored_candidate')
        self.assertEqual(batch['status'], 'completed_candidate')
        self.assertEqual(batch, json.loads((self.root / 'batch/manifest.json').read_text()))
        self.assertEqual(len(captured.records), 2)
        self.assertNotIn('private fixture detail', str(captured.output))
        self.assertFalse(list(self.cache.glob('*.json')))
        self.assertEqual(build_report(judge_attempts=[self.cache / 'attempts'])['judge'][0]['attempts'], 2)

    def test_pilot_rechecks_exact_target_after_cohort_verification_without_spending_slot(self):
        from harness.grading.judge import calibrate_judge, policy
        meta = json.loads((self.run_dir / 'run.json').read_text())
        meta.update(status='patch_exported', container_cleanup='passed')
        write_json(self.run_dir / 'run.json', meta)
        prepared = judge_run.prepare(self.run_dir, self.root / 'prepared')
        cell = (self.run_dir, judge_run.CONFIG_PATH)
        events_path = self.run_dir / 'events.jsonl'
        original = events_path.read_bytes()
        (self.run_dir / 'grading').mkdir()
        invocation = self.run_dir / 'grading/invocation.json'
        def changed_events(*args):
            events_path.write_bytes(original + b'\n')
            return {}, 'fixture-model'
        def new_official(*args):
            write_json(invocation, {})
            return {}, 'fixture-model'
        # 完整群组评估器另有测试。其返回值会在读取群组期间，
        # 为当前目标安排一次确定性变化。
        with patch.object(calibrate_judge, 'verify_pilot', return_value=({}, 'fixture-model')):
            plan = policy.Admission([cell], purpose='pilot', calibration=self.root / 'calibration',
                                    expected_keys={cell: prepared['cache_key']})
        for label, mutate in [('events', changed_events), ('official', new_official)]:
            with patch.object(calibrate_judge, 'verify_pilot', side_effect=mutate):
                with self.assertRaisesRegex(ValueError, 'changed|发生变化'):
                    self.judge(label, admission=plan)
            self.assertEqual(len(self.posts), 0)
            self.assertFalse(list((self.cache / 'attempts').glob('*.json')))
            events_path.write_bytes(original)
            invocation.unlink(missing_ok=True)
        with patch.object(calibrate_judge, 'verify_pilot', return_value=({}, 'fixture-model')):
            self.assertEqual(self.judge('restored', admission=plan)['status'], 'scored_candidate')
        self.assertEqual(len(self.posts), 1)

    def test_diagnostic_cache_cannot_replace_fresh_candidate_trial(self):
        first = self.judge('diagnostic', purpose='diagnostic')
        second = self.judge('reuse')
        third = self.judge('fresh', fresh_candidate=True)
        self.assertEqual([(m['mode'], m['purpose']) for m in (first, second, third)],
                         [('live', 'diagnostic'), ('cache_reused', 'candidate'), ('live', 'candidate')])
        for purpose in ('diagnostic', 'pilot'):
            with self.assertRaises(ValueError):
                self.judge(purpose + '-fresh', purpose=purpose, fresh_candidate=True)
        self.assertEqual(len(self.posts), 2)

    def test_official_hard_evidence_invalidates_even_with_unchanged_run_and_events(self):
        meta = json.loads((self.run_dir / 'run.json').read_text())
        meta.update(status='patch_exported', container_cleanup='passed')
        write_json(self.run_dir / 'run.json', meta)
        first = self.judge('no-grading')
        (self.run_dir / 'grading').mkdir()
        write_json(self.run_dir / 'grading/invocation.json', {'source_commit': 'unrecognized'})
        second = self.judge('invalid-grading')
        self.assertNotEqual(first['cache_key'], second['cache_key'])
        self.assertEqual(len(self.posts), 2)

    def test_independent_processes_coalesce_one_paid_post(self):
        ctx = multiprocessing.get_context('spawn')
        log = self.root / 'posts'
        processes = [ctx.Process(target=run_competing_process,
                     args=(self.run_dir, self.root / name, self.cache, log)) for name in ('p1', 'p2')]
        for process in processes:
            process.start()
        for process in processes:
            process.join(20)
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(log.read_text().splitlines(), ['POST'])
        modes = [json.loads((self.root / name / 'manifest.json').read_text())['mode'] for name in ('p1', 'p2')]
        self.assertEqual(sorted(modes), ['cache_reused', 'live'])

    def test_new_official_file_during_transport_cannot_publish_stale_cache(self):
        meta = json.loads((self.run_dir / 'run.json').read_text())
        meta.update(status='patch_exported', container_cleanup='passed')
        write_json(self.run_dir / 'run.json', meta)
        def changed(request, timeout):
            (self.run_dir / 'grading').mkdir()
            write_json(self.run_dir / 'grading/invocation.json', {})
            return self.post(request, timeout)
        judge_client.build_opener.return_value.open.side_effect = changed
        with self.assertRaisesRegex(ValueError, 'changed|发生变化'):
            self.judge('mutating')
        self.assertFalse((self.root / 'mutating').exists())
        self.assertFalse(list(self.cache.glob('*.json')))

        group, = build_report(judge_attempts=[self.cache / 'attempts'])['judge']
        self.assertEqual(group['attempts'], 1)
        self.assertEqual(group['totals']['total_tokens'], 20)
        self.assertEqual(group['distinct_resolved'], 0)

    def test_interrupted_transport_retains_unknown_prepost_attempt(self):
        def interrupt(request, timeout):
            group, = build_report(judge_attempts=[self.cache / 'attempts'])['judge']
            self.assertEqual(group['unknown_usage_attempts'], 1)
            raise KeyboardInterrupt()
        judge_client.build_opener.return_value.open.side_effect = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.judge('interrupted')
        group, = build_report(judge_attempts=[self.cache / 'attempts'])['judge']
        self.assertEqual(group['attempts'], 1)
        self.assertEqual(group['unknown_usage_attempts'], 1)
        self.assertFalse((self.root / 'interrupted').exists())
        self.assertFalse(list(self.cache.glob('*.json')))

    def test_failed_publication_never_exposes_cache_and_journal_deduplicates(self):
        def conflict(request, timeout):
            (self.root / 'conflict').mkdir()
            return self.post(request, timeout)
        judge_client.build_opener.return_value.open.side_effect = conflict
        with self.assertRaises(FileExistsError):
            self.judge('conflict')
        judge_client.build_opener.return_value.open.side_effect = self.post
        original = Path.rename
        def fail_final(path, target):
            if target.name in ('rename-fail', 'batch-rename-fail'):
                raise OSError('injected final rename failure')
            return original(path, target)
        with patch.object(Path, 'rename', fail_final):
            with self.assertRaises(OSError):
                self.judge('rename-fail')
            mapping = self.root / 'map.json'
            write_json(mapping, {self.run_dir.name: str(self.run_dir)})
            with self.assertRaises(OSError):
                judge_batch.build(mapping, self.root / 'batch-rename-fail', cache_dir=self.cache)
        self.assertFalse(list(self.cache.glob('*.json')))
        self.judge('good')
        group, = build_report(judges=[self.root / 'good'], judge_attempts=[self.cache / 'attempts'])['judge']
        self.assertEqual(len(self.posts), 4)
        self.assertEqual(group['attempts'], 4)
        self.assertEqual(group['totals']['total_tokens'], 80)
        self.assertEqual(len(group['records']), 4)

    def test_cost_report_rejects_changed_or_contradictory_journal_entries(self):
        import shutil
        self.judge('good')
        path, = (self.cache / 'attempts').glob('*.json')
        other = self.root / 'copy'
        other.mkdir()
        duplicate = other / path.name
        shutil.copyfile(path, duplicate)
        folders = [path.parent, other]
        group, = build_report(judge_attempts=folders)['judge']
        self.assertEqual(group['attempts'], 1)
        entry = json.loads(duplicate.read_text())
        entry['usage_normalized']['total_tokens'] = 21
        write_json(duplicate, entry)
        with self.assertRaisesRegex(ValueError, 'checksum|校验值'):
            build_report(judge_attempts=folders)
        del entry['checksum']
        write_json(duplicate, dict(entry, checksum=fingerprint(entry)))
        with self.assertRaisesRegex(ValueError, 'Contradictory|矛盾'):
            build_report(judge_attempts=folders)
        with self.assertRaisesRegex(ValueError, 'Contradictory|矛盾'):
            build_report(judges=[self.root / 'good'], judge_attempts=[other])
        entry['usage_normalized']['total_tokens'] = False
        write_json(duplicate, dict(entry, checksum=fingerprint(entry)))
        with self.assertRaisesRegex(ValueError, 'metric|指标'):
            build_report(judge_attempts=[other])

    def test_paid_result_with_missing_attempt_id_cannot_double_count_journal(self):
        self.judge('paid')
        folder = self.root / 'paid'
        path = folder / 'receipt.json'
        receipt = json.loads(path.read_text())
        receipt['attempt_id'] = None
        write_json(path, receipt)
        manifest = json.loads((folder / 'manifest.json').read_text())
        manifest['files_sha256']['receipt.json'] = judge_run.digest(path)
        write_json(folder / 'manifest.json', manifest)
        with self.assertRaisesRegex(ValueError, 'attempt|尝试'):
            build_report(judges=[folder], judge_attempts=[self.cache / 'attempts'])

    def test_strict_replay_rejects_ambiguous_bare_and_enveloped_reviews(self):
        raw = json.dumps(reply())
        cases = ['{"trace_assessment": {}, ' + raw[1:],
                 '{"finish_reason":"length","finish_reason":"stop","model":"fixture","content":' + json.dumps(raw) + '}']
        for i, value in enumerate(cases):
            path = self.root / ('ambiguous-' + str(i))
            path.write_text(value)
            result = self.judge('replay-' + str(i), response_path=path)
            self.assertEqual(result['status'], 'needs_review')
            self.assertEqual(result['mode'], 'replay')
            self.assertFalse((self.root / ('replay-' + str(i)) / 'review.json').exists())
        self.assertFalse(self.posts)

    def test_corrupt_cache_fails_closed_and_never_scores(self):
        self.judge('first')
        entry, = self.cache.glob('*.json')
        value = json.loads(entry.read_text())
        value['response']['content'] = '{}'
        write_json(entry, value)
        self.assertEqual(self.judge('corrupt')['status'], 'needs_review')
        self.assertEqual(len(self.posts), 1)

    def test_evidence_and_config_bytes_invalidate(self):
        first = self.judge('first')
        events = json_lines(self.run_dir / 'events.jsonl')
        events[1]['observation']['content'][0]['text'] += ' changed'
        write_lines(self.run_dir / 'events.jsonl', events)
        second = self.judge('second')
        config = self.root / 'config.json'
        config.write_bytes(judge_run.CONFIG_PATH.read_bytes() + b' ')
        third = self.judge('third', config_path=config)
        self.assertEqual(len({m['cache_key'] for m in [first, second, third]}), 3)
        self.assertEqual(len(self.posts), 3)

    def test_failed_paid_receipt_and_local_failure_have_distinct_costs(self):
        self.finish = 'length'
        self.assertEqual(self.judge('short')['status'], 'needs_review')
        self.assertFalse(list(self.cache.glob('*.json')))
        saved = json.loads((self.root / 'short/response.json').read_text())
        self.assertEqual(saved['finish_reason'], 'length')
        costs = _judge_row(self.root / 'short')['usage']
        self.assertEqual(costs['attempts'], 1)
        self.assertEqual(costs['totals']['total_tokens'], 20)
        self.assertEqual(costs['totals']['cache_read_tokens'], 3)
        with patch.object(judge_client, 'read_api_key', side_effect=ValueError()):
            self.judge('missing-key')
        self.assertEqual(_judge_row(self.root / 'missing-key')['usage']['attempts'], 0)
        self.assertEqual(len(self.posts), 1)

    def test_truncated_visible_reply_survives_for_inspection_without_replay_score(self):
        self.finish = 'length'
        self.judge('short')
        path = self.root / 'short/response.json'
        saved = json.loads(path.read_text())
        self.assertEqual(json.loads(saved['content']), reply())
        self.assertEqual(saved['finish_reason'], 'length')
        result = judge_run.run(self.run_dir, self.root / 'replay', response_path=path)
        self.assertEqual(result['status'], 'needs_review')
        self.assertFalse((self.root / 'replay/review.json').exists())
        self.assertEqual(len(self.posts), 1)

    def test_diagnostic_can_pin_exact_prepared_request_before_post(self):
        from harness.grading.judge.policy import Admission
        plan = [(self.run_dir, judge_run.CONFIG_PATH)]
        prepared = judge_run.prepare(self.run_dir, self.root / 'request')
        self.assertRegex(prepared.get('cache_key') or '', '^[a-f0-9]{64}$')
        good = Admission(plan, purpose='diagnostic', expected_keys={plan[0]: prepared['cache_key']})
        stale = Admission(plan, purpose='diagnostic', expected_keys={plan[0]: '0' * 64})
        denied = self.judge('stale', admission=stale)
        self.assertEqual(denied['status'], 'needs_review')
        self.assertEqual(len(self.posts), 0)
        self.assertEqual(self.judge('good', admission=good)['status'], 'scored_candidate')
        import hashlib
        self.assertEqual(prepared['wire_sha256'], hashlib.sha256(self.posts[0]).hexdigest())

    def test_different_thirty_row_manifest_is_rejected_even_if_locally_rehashed(self):
        from harness.grading.judge import policy
        import shutil
        from harness.datasets.prepare_gold import OUTPUT
        from harness.specialty.specialty_artifacts import digest
        alternative = self.root / 'different-30'
        shutil.copytree(OUTPUT, alternative)
        eval_path = alternative / 'evaluation.jsonl'
        rows = json_lines(eval_path)
        selected = {r['instance_id'] for r in rows}
        rows[-1] = next(r for r in read_parent()[0] if r['instance_id'] not in selected)
        write_lines(eval_path, rows)
        manifest = json.loads((alternative / 'manifest.json').read_text())
        manifest['files_sha256']['evaluation.jsonl'] = digest(eval_path)
        write_json(alternative / 'manifest.json', manifest)
        with self.assertRaisesRegex(ValueError, 'pinned|固定'):
            policy.pinned_candidates(alternative)

    def test_unselected_direct_and_batch_denied_before_grading_or_post(self):
        ids = {r['instance_id'] for r in self.rows}
        outside = self.fixture(next(r for r in read_parent()[0] if r['instance_id'] not in ids))
        path = self.root / 'map.json'
        write_json(path, {p.name: str(p) for p in [self.run_dir, outside]})
        with patch.object(judge_run, '_grade') as grade:
            with self.assertRaisesRegex(ValueError, 'candidate|selected|候选|所选'):
                judge_run.run(outside, self.root / 'direct', grade_if_missing=True, cache_dir=self.cache)
            with self.assertRaisesRegex(ValueError, 'candidate|selected|候选|所选'):
                judge_batch.build(path, self.root / 'batch', grade_if_missing=True, cache_dir=self.cache)
            grade.assert_not_called()
        self.assertEqual(self.posts, [])
        import sys
        for module, args in ((judge_run, ['run', str(outside)]), (judge_batch, ['--run-map', str(path)])):
            with patch.object(sys, 'argv', ['judge', *args, '--output', str(self.root / 'cli')]):
                with self.assertRaisesRegex(ValueError, 'candidate|selected|候选|所选'):
                    module.main()
        self.assertEqual(self.posts, [])

    def test_diagnostic_mixed_conditions_share_one_frozen_plan(self):
        from harness.grading.judge.policy import Admission
        other = self.root / 'alternate.json'
        other.write_bytes(judge_run.CONFIG_PATH.read_bytes() + b' ')
        second = self.fixture(self.rows[1])
        plan = [(self.run_dir, judge_run.CONFIG_PATH), (self.run_dir, other), (second, other)]
        with self.assertRaisesRegex(ValueError, 'limit|额度|上限'):
            Admission([*plan, (second, judge_run.CONFIG_PATH)], purpose='diagnostic')
        admission = Admission(plan, purpose='diagnostic')
        self.finish = 'length'
        for index, (run, config) in enumerate(plan):
            out = self.root / str(index)
            result = judge_run.run(run, out, config, admission=admission, cache_dir=self.cache)
            self.assertEqual(result['status'], 'needs_review')
        result = self.judge('repeat', admission=admission)
        self.assertEqual(result['status'], 'needs_review')
        self.assertEqual(len(self.posts), 3)

    def test_bounded_terminal_uses_only_admitted_content_and_hashes_panes(self):
        run = self.run_dir
        path = run / 'terminal-source/pane-0001.pty'
        path.parent.mkdir()
        path.write_bytes(b'raw pane only')
        pane = {'pane': 'pane-0001', 'path': 'terminal-source/pane-0001.pty',
                'source_complete': True, 'omitted_bytes': 0, 'stored_bytes': 13,
                'sha256': judge_run.digest(path)}
        source = {'version': POLICY['version'], 'complete': True, 'omissions': [], 'panes': [pane],
                  'actions': [{'pane': pane['pane'], 'action_id': 'a1', 'tool_call_id': 'call1'}]}
        write_json(run / 'terminal-source.json', source)
        content = [{'type': 'text', 'text': 'VISIBLE'}, {'type': 'text', 'text': 'BOUNDARY'}]
        record = {'version': 'terminal-wire-content-v1', 'content': content, 'content_redacted': False,
                  'content_sha256_before_redaction': fingerprint(content), 'tool_call_id': 'call1',
                  'attempt_id': 'first', 'scope': 'admitted_outbound_request'}
        write_lines(run / 'terminal-views.jsonl', [record])
        meta = json.loads((run / 'run.json').read_text())
        meta['config']['terminal_policy'] = POLICY
        meta.update(terminal_source_sha256=judge_run.digest(run / 'terminal-source.json'),
                    terminal_views_sha256=judge_run.digest(run / 'terminal-views.jsonl'))
        write_json(run / 'run.json', meta)
        out = self.judge('bounded')
        self.assertEqual(out['status'], 'scored_candidate')
        body = json.loads(json.loads(self.posts[-1])['messages'][-1]['content'])
        self.assertNotIn('NATIVE_ONLY', json.dumps(body))
        self.assertNotIn('raw pane only', json.dumps(body))
        self.assertIn(content, [v['content'] for v in body['terminal_evidence']['admitted_views']])
        self.assertIn(str(path), out['source_files_sha256'])
        # 多份不同的已准入视图不能被表述为同一个确定观察结果。
        write_lines(run / 'terminal-views.jsonl', [record, dict(record, content='other',
                    content_sha256_before_redaction=fingerprint('other'), attempt_id='second')])
        meta['terminal_views_sha256'] = judge_run.digest(run / 'terminal-views.jsonl')
        write_json(run / 'run.json', meta)
        multiple = judge_run.prepare(run, self.root / 'multiple')
        self.assertEqual(multiple['status'], 'needs_review')
        proj = json.loads((self.root / 'multiple/request.json').read_text())['projection']
        self.assertIn('missing_unmatched_or_multiple_terminal_views', proj['issues'])
        for name, change in [('missing', {'actions': []}), ('overflow', {'complete': False})]:
            write_json(run / 'terminal-source.json', dict(source, **change))
            write_lines(run / 'terminal-views.jsonl', [record])
            meta.update(terminal_source_sha256=judge_run.digest(run / 'terminal-source.json'),
                        terminal_views_sha256=judge_run.digest(run / 'terminal-views.jsonl'))
            write_json(run / 'run.json', meta)
            self.assertEqual(judge_run.prepare(run, self.root / name)['status'], 'needs_review')
        path.write_bytes(b'changed')
        result = self.judge('changed-pane')
        self.assertEqual(result['status'], 'needs_review')
        self.assertEqual(len(self.posts), 1)

    def test_valid_parameter_rejection_needs_no_pty_and_keeps_admitted_error_text(self):
        run = self.run_dir
        events = json_lines(run / 'events.jsonl')
        events[0]['action'] = None
        error_text = "Error validating tool 'terminal': Unterminated string. Arguments: unparseable JSON"
        events[1] = {'kind': 'AgentErrorEvent', 'id': 'rejected', 'source': 'agent',
                     'parent_id': 'a1', 'tool_name': 'terminal', 'tool_call_id': 'call1',
                     'error': error_text, 'classification': {'kind': 'agent_action'}}
        write_lines(run / 'events.jsonl', events)
        source = {'version': POLICY['version'], 'complete': True, 'omissions': [],
                  'panes': [], 'actions': []}
        write_json(run / 'terminal-source.json', source)
        meta = json.loads((run / 'run.json').read_text())
        meta['config']['terminal_policy'] = POLICY
        meta['event_counts'] = {'ActionEvent': 1, 'AgentErrorEvent': 1, 'ConversationErrorEvent': 1}
        meta['terminal_source_sha256'] = judge_run.digest(run / 'terminal-source.json')
        write_json(run / 'run.json', meta)
        self.assertEqual(judge_run.prepare(run, self.root / 'rejected-without-view')['status'], 'request_prepared')

        record = {'version': 'terminal-wire-content-v1', 'content': error_text, 'content_redacted': False,
                  'content_sha256_before_redaction': fingerprint(error_text), 'tool_call_id': 'call1',
                  'attempt_id': 'after-rejection', 'scope': 'admitted_outbound_request'}
        write_lines(run / 'terminal-views.jsonl', [record])
        meta['terminal_views_sha256'] = judge_run.digest(run / 'terminal-views.jsonl')
        write_json(run / 'run.json', meta)
        out = self.root / 'rejected-with-view'
        self.assertEqual(judge_run.prepare(run, out)['status'], 'request_prepared')
        request = json.loads((out / 'request.json').read_text())
        terminal = request['projection']['terminal_evidence']
        self.assertEqual(terminal['actions'], [])
        self.assertEqual(terminal['panes'], [])
        self.assertEqual(terminal['admitted_views'][0]['content'], error_text)
        self.assertFalse(request['projection']['needs_review'])

        # 非 SDK 验证错误或错误绑定不允许获得免 PTY 资格。
        for label, changes in [('unbound', {'parent_id': 'other'}), ('not-validation', {'error': 'failed'})]:
            malformed = [dict(event) for event in events]
            malformed[1].update(changes)
            write_lines(run / 'events.jsonl', malformed)
            self.assertEqual(judge_run.prepare(run, self.root / label)['status'], 'needs_review')

        # 真正执行的动作即使有 model view，也不能缺少源 PTY。
        events[0]['action'] = {'kind': 'TerminalAction', 'command': 'python local_check.py'}
        events[1] = {'kind': 'ObservationEvent', 'id': 'o1', 'source': 'environment',
                     'tool_name': 'terminal', 'tool_call_id': 'call1', 'action_id': 'a1',
                     'observation': {'kind': 'TerminalObservation', 'content': [{'type': 'text', 'text': 'done'}]}}
        write_lines(run / 'events.jsonl', events)
        meta['event_counts'] = {'ActionEvent': 1, 'ObservationEvent': 1, 'ConversationErrorEvent': 1}
        write_json(run / 'run.json', meta)
        missing = self.root / 'executed-without-pty'
        self.assertEqual(judge_run.prepare(run, missing)['status'], 'needs_review')
        projection = json.loads((missing / 'request.json').read_text())['projection']
        self.assertIn('unmatched_terminal_action_or_observation', projection['issues'])
        self.assertEqual(self.posts, [])
