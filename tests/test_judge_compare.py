import importlib
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from harness.cost_report import build_report
from harness.datasets.prepare_gold import read_candidates
from harness.grading.judge import judge_client, judge_run
from tests.test_gold_workflow import test_run, write_json, json_lines, write_lines
from tests.test_judge_policy_cache import Response
from tests.test_judge_run import reply


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.grading.judge.judge_compare'), 'missing comparison command')
        self.compare = importlib.import_module('harness.grading.judge.judge_compare')
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.runs = []
        for row in read_candidates()[0][:4]:
            run = test_run(self.root / 'runs', row)
            events = json_lines(run / 'events.jsonl')
            events[1]['observation']['content'] = [{'type': 'text', 'text': 'fixture'}]
            write_lines(run / 'events.jsonl', events)
            self.runs.append(run)
        self.cache = self.root / 'cache'
        self.calls = []
        self.truncate_call = 2
        self.usage = {'prompt_tokens': 10, 'completion_tokens': 2, 'cost': 0.01}
        self.key = patch.dict('os.environ', {'OPENCODE_API_KEY': 'local-fixture-test'})
        self.key.start()
        self.addCleanup(self.key.stop)
        opener = patch.object(judge_client, 'build_opener')
        opener.start().return_value.open.side_effect = self.post
        self.addCleanup(opener.stop)

    def post(self, request, timeout):
        self.calls.append(request.data)
        return Response(json.dumps({'model': 'fixture', 'choices': [{
            'finish_reason': 'length' if len(self.calls) == self.truncate_call else 'stop',
            'message': {'content': json.dumps(reply()), 'reasoning_content': 'PRIVATE'}}],
            'usage': self.usage}).encode())

    def cell(self, i, version):
        return self.runs[i].name + '/' + version

    def compare_cases(self, n, name, **kwargs):
        return self.compare.build(self.runs[:n], self.root / name, cache_dir=self.cache, **kwargs)

    def test_plan_before_post_and_offline_limits(self):
        summary = self.compare_cases(3, 'prepare')
        self.assertEqual(summary['planned_cases'], 3)
        self.assertEqual(len(summary['cells']), 6)
        plan = json.loads((self.root / 'prepare/plan.json').read_text())
        self.assertEqual((plan['max_cases'], plan['max_paid_slots']), (3, 3))
        for cell in plan['cells']:
            self.assertGreater(cell['token_bound'], cell['wire_bytes'])
            self.assertTrue(cell['wire_sha256'] and cell['cache_key'] and cell['evidence_sha256'])
        with self.assertRaises(ValueError):
            self.compare_cases(4, 'four')
        with self.assertRaises(ValueError):
            self.compare_cases(2, 'too-many', live=[self.cell(i,v) for i in (0,1) for v in ('v1','v2')])
        with self.assertRaises(ValueError):
            self.compare_cases(1, 'underbudget', live=[self.cell(0,'v1')], max_total_tokens=1)
        self.assertEqual(self.calls, [])

    def test_two_conditions_share_three_slots_and_count_failed_post_once(self):
        live = [self.cell(0,'v1'), self.cell(0,'v2'), self.cell(1,'v2')]
        summary = self.compare_cases(2, 'three', live=live)
        self.assertEqual((len(self.calls), summary['transport_attempts']), (3, 3))
        self.assertEqual(summary['numeric_pairs']['planning'], 0)
        cells = {r['cell']:r for r in summary['cells']}
        failed = cells[live[1]]
        self.assertEqual((failed['finish_reason'], failed['status']), ('length','needs_review'))
        self.assertIsNotNone(failed['transport_elapsed_seconds'])
        self.assertEqual(failed['new_usage']['observed_cost_usd'], 0.01)
        folders = [Path(r['artifact']) for r in summary['cells']]
        self.assertNotIn('PRIVATE', (Path(failed['artifact']) / 'response.json').read_text())
        groups = build_report(judges=folders, judge_attempts=[self.cache/'attempts'])['judge']
        self.assertEqual(sum(g['attempts'] for g in groups), 3)
        reused = self.compare_cases(1, 'reuse', live=[live[0]])
        self.assertEqual(reused['transport_attempts'], 0)
        self.assertEqual(reused['cells'][0]['provenance'], 'cache_reused')
        self.assertIsNone(reused['cells'][0]['new_usage'])
        self.assertEqual(len(self.calls), 3)

    def test_bound_replay_rejects_wrong_cell_and_tampered_request_before_post(self):
        run = self.runs[0]
        archive = self.root / 'source'
        judge_run.run(run, archive, purpose='diagnostic', cache_dir=self.cache)
        source = archive / 'response.json'
        exact = self.compare_cases(1, 'match', replays={self.cell(0,'v1'):source})
        self.assertEqual(exact['cells'][0]['provenance'], 'bound_replay')
        with self.assertRaises(ValueError):
            self.compare_cases(1, 'wrong', live=[self.cell(0,'v1')], replays={self.cell(0,'v2'):source})
        from harness.grading.score_run import digest
        request = json.loads((archive / 'request.json').read_text())
        request['projection']['events'][0]['action']['command'] = 'altered'
        write_json(archive/'request.json', request)
        manifest = json.loads((archive / 'manifest.json').read_text())
        manifest['files_sha256']['request.json'] = digest(archive/'request.json')
        write_json(archive/'manifest.json', manifest)
        with self.assertRaises(ValueError):
            self.compare_cases(1, 'tamper', replays={self.cell(0,'v1'):source}, live=[self.cell(0,'v2')])
        self.assertEqual(len(self.calls), 1)

    def test_bare_response_is_parser_exercise_and_excluded_from_numeric_pairs(self):
        path = self.root / 'answer.json'
        write_json(path, reply())
        a, b = self.cell(0,'v1'), self.cell(0,'v2')
        summary = self.compare_cases(1, 'parser', replays={a:path,b:path})
        self.assertEqual({r['provenance'] for r in summary['cells']}, {'parser_exercise'})
        self.assertEqual(summary['numeric_pairs']['planning'], 0)
        self.assertEqual(self.calls, [])

    def test_stale_other_condition_blocks_first_transport(self):
        baseline = self.compare._check_plan
        checks = 0
        def changed(*args):
            nonlocal checks
            checks += 1
            if checks == 2:
                with (self.runs[1] / 'events.jsonl').open('a') as handle:
                    handle.write(' \n')
            return baseline(*args)
        with patch.object(self.compare, '_check_plan', side_effect=changed), self.assertRaises(ValueError):
            self.compare_cases(2, 'stale', live=[self.cell(0,'v1')])
        self.assertEqual(self.calls, [])

    def test_failed_final_summary_keeps_attempt_journal_and_published_result(self):
        dump = self.compare.dump
        def fail(path, data):
            if path.name == 'comparison.json':
                raise OSError('fixture publication failure')
            dump(path, data)
        with patch.object(self.compare, 'dump', side_effect=fail), self.assertRaises(OSError):
            self.compare_cases(1, 'lost', live=[self.cell(0,'v2')])
        result, = (self.root/'lost/results').glob('*/*')
        groups = build_report(judges=[result], judge_attempts=[self.cache/'attempts'])['judge']
        self.assertEqual([g['attempts'] for g in groups], [1])
        self.assertEqual(groups[0]['totals']['observed_cost_usd'], 0.01)

    def test_loose_response_cannot_discard_explicit_wrong_source_identity(self):
        path = self.root / 'binding.json'
        write_json(path, {'content': json.dumps(reply()), 'model': 'fixture', 'finish_reason': 'stop',
                          'cache_key': 'a'*64})
        with self.assertRaises(ValueError):
            self.compare_cases(1, 'badbinding', replays={self.cell(0,'v2'):path}, live=[self.cell(0,'v1')])
        self.assertEqual(self.calls, [])

    def test_matching_numeric_pair_and_wire_limits(self):
        self.truncate_call = None
        result = self.compare_cases(1, 'pair', live=[self.cell(0,'v1'), self.cell(0,'v2')])
        self.assertEqual(result['numeric_pairs'], dict.fromkeys(reply()['dimensions'], 1))
        self.assertEqual(result['pairs'][0]['v2_minus_v1'], dict.fromkeys(reply()['dimensions'], 0))
        plan = json.loads((self.root/'pair/plan.json').read_text())
        self.assertEqual([c['limits']['max_input_bytes'] for c in plan['cells']], [240000,240000])

    def test_overrun_stops_next_live_cell_unknown_holds_reservation(self):
        live = [self.cell(0,'v1'), self.cell(0,'v2')]
        self.usage = {'completion_tokens_details': {'reasoning_tokens': 10000}}
        report = self.compare_cases(1, 'overrun', live=live)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(report['budget_stop'], 'token_reservation_exceeded')
        self.assertEqual(report['cells'][1]['status'], 'budget_blocked')
        self.usage = {}
        report = self.compare_cases(1, 'unknown', live=[live[1]])
        self.assertEqual(report['accounted_tokens'], report['cells'][1]['token_bound'])
        self.assertEqual(report['transport_attempts'], 1)
        self.assertEqual(sum(g['attempts'] for g in report['cost_groups']), 1)
        self.assertIsNone(report['cells'][1]['new_usage']['total_tokens'])

    def test_unrecognized_event_is_a_reported_unprepared_cell(self):
        events = json_lines(self.runs[0]/'events.jsonl')
        events.append({'id':'future', 'kind':'UnknownNewSDKEvent'})
        write_lines(self.runs[0]/'events.jsonl', events)
        result = self.compare_cases(1, 'unknown-event')
        self.assertEqual([r['status'] for r in result['cells']], ['needs_review','needs_review'])
        self.assertEqual([r['failure']['stage'] for r in result['cells']], ['trace_integrity','trace_integrity'])
        self.assertFalse(any(r['parsed'] for r in result['cells']))

    def test_plan_estimator_cannot_size_a_different_wire_body(self):
        wire = judge_client.wire_body
        def stale(messages, config):
            body = wire(messages, config)
            if (self.root/'changed-estimate/prepared'/self.runs[0].name/'v1/manifest.json').is_file():
                return body.replace(b'fixture', b'f')
            return body
        with patch.object(judge_client, 'wire_body', side_effect=stale), self.assertRaises(ValueError):
            self.compare_cases(1, 'changed-estimate', live=[self.cell(0,'v1')])
        self.assertEqual(self.calls, [])
