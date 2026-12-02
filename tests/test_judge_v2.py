"""冻结基线与绑定来源的简洁 Judge 响应测试。"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from harness.grading.judge import judge_client, judge_run
from harness.grading.score_run import digest
from tests.test_gold_workflow import write_json, write_lines, json_lines
from tests import test_judge_run


class ConciseJudgeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        t = test_judge_run.JudgeRunTests()
        t.setUp()
        self.run_dir = t.fixture(self.root)
        self.config = judge_run.CONFIG_PATH.with_name('judge-v2.json')

    def prepare(self, name, config):
        out = self.root / name
        manifest = judge_run.prepare(self.run_dir, out, config)
        return manifest, json.loads((out / 'request.json').read_text())

    def test_versioned_chinese_full_prompt_and_frozen_v2_concise_contract(self):
        v1, old = self.prepare('baseline', judge_run.CONFIG_PATH)
        self.assertEqual(v1['wire_sha256'], 'cf18faed4ef8a12f075777c8134ab35e70c42c875532a94beeb0d713c792ad9c')
        self.assertEqual(v1['prompt_sha256'], 'b16e8c585fd7ab9836e4f88acb73d97b5b9652a823d82f01b41f5f9edfdecc79')
        self.assertEqual(v1['prompt_version'], 'coding-judge-prompt-v3-zh')
        self.assertEqual(v1['judge_version'], 'coding-judge-v3-zh')
        historical = json.loads(judge_run.CONFIG_PATH.with_name('judge-v1.manifest.json').read_text())
        self.assertEqual(historical['prompt']['sha256'], '7e528593e6683d9e0facde43d6407554834e923e7306345a107273c0db6da739')
        self.assertEqual(v1['judge_config_sha256'], 'b2e876189f099940e7e2485ac1e668504fe41dcbfb15b531ac59e6a4041f0369')
        self.assertTrue(self.config.is_file(), 'opt-in candidate config missing')
        v2, new = self.prepare('candidate', self.config)
        wire = judge_client.wire_body(new['messages'], judge_client.load_config(self.config))
        self.assertEqual(json.loads(wire)['max_tokens'], 4096)
        self.assertLess(len(wire), len(judge_client.wire_body(old['messages'], judge_client.load_config())))
        self.assertEqual(new['messages'][0]['content'].split('\nRubric:\n')[1], old['messages'][0]['content'].split('\nRubric:\n')[1])
        self.assertEqual([m['role'] for m in new['messages']], ['system', 'user'])
        self.assertEqual(new['example_ids'], [])
        self.assertNotEqual(v1['cache_key'], v2['cache_key'])
        self.assertNotEqual(v1['condition']['projection_version'], v2['condition']['projection_version'])

    def test_chinese_concise_prompt_has_an_independent_version_and_cache_identity(self):
        from harness.grading.judge.judge_version import PROMPT_V2, PROMPT_V3_ZH
        original, old_request = self.prepare('old-concise', self.config)
        config = json.loads(self.config.read_text())
        config['prompt_version'] = 'coding-judge-prompt-v3-concise-zh'
        path = self.root / 'chinese-concise.json'
        write_json(path, config)
        translated, new_request = self.prepare('chinese-concise', path)
        self.assertEqual(original['prompt_version'], 'coding-judge-prompt-v2')
        self.assertEqual(translated['prompt_version'], 'coding-judge-prompt-v3-concise-zh')
        self.assertEqual(translated['judge_version'], 'coding-judge-v3-concise-zh')
        self.assertEqual(old_request['messages'][0]['content'].split('\nRubric:\n')[0], PROMPT_V2)
        self.assertEqual(new_request['messages'][0]['content'].split('\nRubric:\n')[0], PROMPT_V3_ZH)
        self.assertIn('简体中文', PROMPT_V3_ZH)
        self.assertNotEqual(original['prompt_sha256'], translated['prompt_sha256'])
        self.assertNotEqual(original['cache_key'], translated['cache_key'])
        self.assertEqual(old_request['example_ids'], new_request['example_ids'])
        self.assertEqual(old_request['projection'], new_request['projection'])

    def replay(self, name, answer, finish='stop'):
        source = self.root / (name + '.json')
        write_json(source, {'content': json.dumps(answer), 'model': 'fixture', 'finish_reason': finish})
        return judge_run.run(self.run_dir, self.root / name, self.config, response_path=source)

    def test_scores_only_complete_envelopes_with_strict_current_refs(self):
        answer = test_judge_run.reply()
        self.assertEqual(self.replay('valid', answer)['status'], 'scored_candidate')
        for i, finish in enumerate(('length', None, 'content_filter', 'unknown')):
            name = f'finish-{i}'
            self.assertEqual(self.replay(name, answer, finish)['status'], 'needs_review')
            self.assertFalse((self.root / name / 'review.json').exists())
        for i, change in enumerate(('evidence', 'dimension', 'score')):
            bad = deepcopy(answer)
            if change == 'evidence':
                bad['dimensions']['planning']['evidence'][0]['event_id'] = 'other'
            elif change == 'dimension':
                del bad['dimensions']['context_management']
            else:
                bad['dimensions']['debugging']['score'] = 10
            self.assertEqual(self.replay(f'invalid-{i}', bad)['status'], 'needs_review')

    def test_source_verifiable_unicode_excerpts_and_gap(self):
        events = json_lines(self.run_dir / 'events.jsonl')
        original = 'head文🙂' * 900 + 'MIDDLE-OMITTED' + '尾🙂tail' * 900
        events[1]['observation']['content'][0]['text'] = original
        write_lines(self.run_dir / 'events.jsonl', events)
        manifest, request = self.prepare('prepared', self.config)
        self.assertEqual(manifest['status'], 'needs_review')
        encoded = original.encode()
        user = json.loads(request['messages'][1]['content'])
        record, = user['observation_omissions']
        self.assertIn(record, request['omissions'])
        self.assertEqual((record['event_id'], record['path']), ('o1', '/events/1/observation/content/0/text'))
        self.assertEqual((record['source_utf8_bytes'], record['source_sha256']), (len(encoded), hashlib.sha256(encoded).hexdigest()))
        start, end = record['omitted_utf8_range']
        self.assertTrue(4093 <= start <= 4096 and 4093 <= len(encoded)-end <= 4096)
        text = user['events'][1]['observation']['content'][0]['text']
        self.assertTrue(text.startswith(encoded[:start].decode()) and text.endswith(encoded[end:].decode()))
        self.assertNotIn('MIDDLE-OMITTED', request['messages'][1]['content'])
        self.assertIn('MIDDLE-OMITTED', (self.root / 'prepared/events.jsonl').read_text())
        self.assertEqual(self.replay('overclaims', test_judge_run.reply())['status'], 'needs_review')
        incomplete = test_judge_run.reply()
        incomplete['trace_assessment']['complete_for_scoring'] = False
        self.assertEqual(self.replay('incomplete', incomplete)['status'], 'needs_review')
        self.assertTrue((self.root / 'incomplete/review.json').is_file())
        self.assertIsNone(json.loads((self.root / 'incomplete/score.json').read_text())['composite_score'])

    def test_reprojection_rejects_tampered_excerpt_and_omitted_interval(self):
        from harness.grading.judge.judge_version import JudgeVersion
        from harness.grading.coding_rubric import load_rubric
        events = json_lines(self.run_dir / 'events.jsonl')
        events[1]['observation']['content'] = [{'type': 'thinking', 'thinking': 'private'},
                                                {'type': 'text', 'text': '界'*5000}]
        write_lines(self.run_dir/'events.jsonl', events)
        m, request = self.prepare('source', self.config)
        self.assertEqual(request['projection']['observation_omissions'][0]['path'], '/events/1/observation/content/1/text')
        evidence = json.loads((self.root/'source/evidence.json').read_text())
        incomplete = test_judge_run.reply()
        incomplete['trace_assessment']['complete_for_scoring'] = False
        for item in ('excerpt', 'omission'):
            bad = deepcopy(request)
            if item == 'excerpt':
                bad['projection']['events'][1]['observation']['content'][0]['text'] += '!'
            else:
                bad['projection']['observation_omissions'][0]['omitted_utf8_range'][0] -= 1
            with self.assertRaisesRegex(ValueError, '原始证据'):
                JudgeVersion(judge_client.load_config(self.config)).parse(json.dumps(incomplete), request=bad,
                    events=events, terminal=None, identity=m['identity'], hard=evidence['sources']['hard'],
                    trace=evidence['trace'], rubric=load_rubric(), sources=evidence['sources'],
                    model_id='fixture', reviewed_at='2026-12-02T00:00:00+08:00')

    def test_context_failures_keep_the_observation_omissions_for_inspection(self):
        events = json_lines(self.run_dir / 'events.jsonl')
        events[1]['observation']['content'][0]['text'] = '界'*10000
        events[0]['action']['command'] = 'x'*240000
        write_lines(self.run_dir/'events.jsonl', events)
        m = judge_run.prepare(self.run_dir, self.root/'oversize', self.config)
        self.assertIsNone(m['cache_key'])
        failure = json.loads((self.root/'oversize/failure.json').read_text())
        self.assertEqual(failure['reason'], 'context_limit')
        self.assertGreater(failure['input_bytes'], failure['max_input_bytes'])
        self.assertEqual(failure['observation_omissions'][0]['event_id'], 'o1')

    def test_stub_config_and_known_sdk_clip_in_string_observation(self):
        cfg = judge_client.load_config(self.config)
        cfg['prompt_version'] = 'coding-judge-prompt-v1'
        path = self.root/'wrong-version.json'
        write_json(path, cfg)
        with self.assertRaises(ValueError):
            judge_client.load_config(path)
        events = json_lines(self.run_dir/'events.jsonl')
        events[1]['observation'] = {'kind':'FileEditorObservation','content':'[output truncated]'}
        events[1]['tool_name'] = events[0]['tool_name'] = 'file_editor'
        write_lines(self.run_dir/'events.jsonl', events)
        m, _ = self.prepare('clipped', self.config)
        self.assertEqual(m['status'], 'needs_review')

    def test_direct_replay_rejects_v1_artifact_and_calibration_reproduces_v2(self):
        from harness.datasets.prepare_gold import read_candidates
        from harness.grading.judge.calibrate_judge import _judge
        fixture = self.root / 'fixture.json'
        write_json(fixture, {'content': json.dumps(test_judge_run.reply()), 'model': 'fixture', 'finish_reason': 'stop'})
        old = self.root/'old'
        judge_run.run(self.run_dir, old, response_path=fixture)
        mismatch = judge_run.run(self.run_dir, self.root/'wrong', self.config, response_path=old/'response.json')
        self.assertEqual(mismatch['status'], 'needs_review')
        same = self.root/'same'
        m = judge_run.run(self.run_dir, same, self.config, response_path=fixture)
        review = json.loads((same/'review.json').read_text())
        scratch = self.root/'scratch'
        scratch.mkdir()
        checked = _judge(same, {'review':review,'run_dir':str(self.run_dir)}, {r['instance_id']:r
                         for r in read_candidates()[0]}, {}, scratch, 0)
        self.assertEqual(checked[:3], (review,m,'fixture'))
        self.assertFalse(checked[3])

    def test_imported_visible_answer_must_be_bounded_text_without_private_fields(self):
        for name, content in (('oversize', 'x'*1050000), ('nested', {'reasoning_content': 'private-sentinel'})):
            source = self.root/(name + '.json')
            write_json(source, {'content':content, 'finish_reason':'length', 'model':'fixture'})
            m = judge_run.run(self.run_dir, self.root/name, self.config, response_path=source)
            self.assertEqual(m['status'], 'needs_review')
            self.assertFalse((self.root/name/'response.json').exists())

    def test_replay_artifacts_only_publish_strict_bare_v1_or_sanitized_envelopes(self):
        private = 'fixture-private-response-marker'
        bad_review = test_judge_run.reply()
        bad_review['dimensions']['planning']['reasoning_content'] = private
        provider = {'choices': [{'finish_reason': 'stop', 'message': {
            'content': json.dumps(test_judge_run.reply()), 'reasoning_content': private}}]}
        for version, config in (('v1', judge_run.CONFIG_PATH), ('v2', self.config)):
            for kind, incoming in (
                    ('unknown', {'analysis': private}),
                    ('provider', provider),
                    ('private-review', bad_review),
                    ('model', {'content': 'public answer', 'model': {'analysis': private}, 'finish_reason': 'length'}),
                    ('truncated', {'content': 'permitted excerpt', 'model': 'fixture', 'finish_reason': 'length',
                                   'reasoning_content': private, 'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})):
                with self.subTest(version=version, kind=kind):
                    source = self.root / f'{version}-{kind}.json'
                    out = self.root / f'{version}-{kind}'
                    write_json(source, incoming)
                    manifest = judge_run.run(self.run_dir, out, config, response_path=source)
                    self.assertEqual(manifest['status'], 'needs_review')
                    self.assertFalse((out/'review.json').exists())
                    self.assertFalse(any(private.encode() in f.read_bytes() for f in out.rglob('*') if f.is_file()))
                    if kind == 'truncated':
                        response = json.loads((out/'response.json').read_text())
                        self.assertEqual((response['content'], response['finish_reason']), ('permitted excerpt','length'))
                        self.assertEqual(response['usage_normalized']['total_tokens'], 15)
                    elif kind == 'model':
                        self.assertIsNone(manifest['returned_model'])
        valid = self.root/'bare.json'
        write_json(valid, test_judge_run.reply())
        self.assertEqual(judge_run.run(self.run_dir, self.root/'bare-v1', response_path=valid)['status'], 'scored_candidate')
        self.assertEqual(judge_run.run(self.run_dir, self.root/'bare-v2', self.config, response_path=valid)['status'], 'needs_review')
        self.assertFalse((self.root/'bare-v2/response.json').exists())

    def test_sanitized_mixed_observation_reports_clip_and_accepts_incomplete_review(self):
        events = json_lines(self.run_dir/'events.jsonl')
        events[1]['tool_name'] = events[0]['tool_name'] = 'file_editor'
        events[1]['observation'] = {'kind': 'FileEditorObservation', 'content': [
            {'type': 'thinking', 'thinking': 'private observation'},
            {'type': 'text', 'text': '[output truncated]'}]}
        write_lines(self.run_dir/'events.jsonl', events)
        manifest, request = self.prepare('mixed', self.config)
        self.assertEqual(manifest['status'], 'needs_review')
        self.assertIn('explicit_output_truncation:o1', request['projection']['issues'])
        self.assertNotIn('private observation', request['messages'][1]['content'])
        incomplete = test_judge_run.reply()
        incomplete['trace_assessment']['complete_for_scoring'] = False
        result = self.replay('mixed-replay', incomplete)
        self.assertEqual(result['status'], 'needs_review')
        self.assertTrue((self.root/'mixed-replay/review.json').is_file())
        self.assertIsNone(json.loads((self.root/'mixed-replay/score.json').read_text())['composite_score'])

    def test_wire_only_context_limit_preserves_existing_projection_omissions(self):
        events = json_lines(self.run_dir/'events.jsonl')
        events[1]['observation']['content'][0]['text'] = '界'*4000
        write_lines(self.run_dir/'events.jsonl', events)
        _, reference = self.prepare('wire-reference', self.config)
        cfg = judge_client.load_config(self.config)
        cfg['max_input_bytes'] = reference['input_bytes']
        config_path = self.root/'wire-limit.json'
        write_json(config_path, cfg)
        m, request = self.prepare('wire-overflow', config_path)
        self.assertIsNone(m['cache_key'])
        failure = json.loads((self.root/'wire-overflow/failure.json').read_text())
        self.assertGreater(failure['input_bytes'], request['input_bytes'])
        self.assertEqual(failure['max_input_bytes'], request['input_bytes'])
        self.assertEqual(failure['observation_omissions'], request['projection']['observation_omissions'])
        self.assertEqual(failure['projection_issues'], request['projection']['issues'])
