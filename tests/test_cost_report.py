import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from harness import cost_report
from harness.runtime.usage import BudgetLedger
from tests.test_usage import policy


class CostReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def run_fixture(self, run_id, instance, amounts, **settings):
        folder = self.root / run_id
        folder.mkdir()
        ledger = BudgetLedger(policy(), output=folder)
        for i, amount in enumerate(amounts):
            ledger.reserve(40,10,str(i))
            raw = {'prompt_tokens':20, 'completion_tokens':2}
            if amount is not None:
                raw['cost'] = amount
            ledger.settle(str(i), raw)
        ledger.persist_summary()
        run = {'instance_id':instance,'run_id':run_id,'config':{'instance_id':instance,
               'official_image':instance,'agent_image_tag':instance,'agent_image_id':instance,
               'agent_build_recipe':{'official_image':instance,'sha256':instance,
                                     'build_args':{'TASK_IMAGE':instance}}, **settings},
               'model':'x','status':'patch_exported','usage_summary_file':'usage-summary.json',
               'usage_summary_sha256':hashlib.sha256((folder/'usage-summary.json').read_bytes()).hexdigest()}
        (folder/'run.json').write_text(json.dumps(run))
        return folder

    @patch('harness.cost_report.load_hard_grade')
    def test_groups_comparable_conditions_and_counts_distinct_official_passes(self, hard):
        hard.side_effect = lambda p, r: {'status':'resolved','resolved':True} if r['instance_id']=='a' else {
            'status':'unresolved','resolved':False}
        first = self.run_fixture('r1','a',[1, 0.5])
        again = self.run_fixture('r2','a',[1.5])
        failed = self.run_fixture('r3','b',[2])
        different = self.run_fixture('r4','b',[3],max_iterations=12)
        result = cost_report.build_report(runs=[first, again, failed, different, first])
        groups = sorted(result['agent'],key=lambda g:g['runs'],reverse=True)
        self.assertEqual(len(groups),2)
        self.assertEqual((groups[0]['runs'],groups[0]['attempts'],groups[0]['distinct_resolved']), (3,4,1))
        self.assertEqual(groups[0]['observed_cost_per_pass_usd'],5)
        self.assertIsNone(groups[1]['observed_cost_per_pass_usd'])

    @patch('harness.cost_report.load_hard_grade',return_value={'status':'resolved','resolved':True})
    def test_unknown_cost_includes_retry_and_historical_reuse_does_not_confer_new_pass(self, _hard):
        folder = self.run_fixture('r1','a',[1,None])
        (self.root/'run-map.json').write_text(json.dumps({'a':str(folder)}))
        (self.root/'progress.json').write_text(json.dumps({'states':{'a':{'stage':'completed',
                                                           'reused_historical_run':True}}}))
        group, = cost_report.build_report(runs=[folder], experiments=[self.root])['agent']
        self.assertIsNone(group['observed_cost_per_pass_usd'])
        self.assertEqual(group['known_subtotals']['observed_cost_usd'],1)
        self.assertEqual(group['reused_references'],1)
        self.assertEqual(group['runs'],1)

    @patch('harness.cost_report.load_hard_grade',return_value={'status':'resolved','resolved':True})
    def test_judge_live_expense_separate_from_replay_and_agent(self, _hard):
        run = self.run_fixture('r1','a',[1])
        judges = []
        for mode in ('live','replay','cache_reused'):
            folder = self.root / mode
            folder.mkdir()
            (folder/'response.json').write_text(json.dumps({'usage':{'cost':0.25,'prompt_tokens':9,'completion_tokens':1}}))
            (folder/'manifest.json').write_text(json.dumps({'mode':mode,'source_run_dir':str(run),'identity':{
                'run_id':'r1','instance_id':'a'},'model_id':'judge','judge_config_sha256':'cfg',
                'prompt_sha256':'prompt','status':'scored_candidate'}))
            judges.append(folder)
        result = cost_report.build_report(runs=[run],judges=judges)
        group, = result['judge']
        self.assertEqual(group['observed_cost_per_pass_usd'],0.25)
        self.assertEqual(group['reused_references'],2)
        self.assertEqual(result['agent'][0]['observed_cost_per_pass_usd'],1)

    @patch('harness.cost_report.load_hard_grade',return_value={'status':'resolved','resolved':True})
    def test_interrupted_batch_preserves_completed_and_unknown_condition_rows(self, _hard):
        complete = self.run_fixture('r1','a',[4])
        interrupted = self.root / 'runs' / 'b'
        interrupted.mkdir(parents=True)
        (self.root/'run-map.json').write_text(json.dumps({'a':str(complete),'b':None,'c':None}))
        states = {'a':{'stage':'completed'},'b':{'stage':'needs_investigation'},'c':{'stage':'pending'}}
        (self.root/'progress.json').write_text(json.dumps({'states':states}))
        result = cost_report.build_report(experiments=[self.root])
        group, = result['agent']
        self.assertEqual(group['distinct_resolved'],1)
        self.assertEqual(group['known_subtotals']['observed_cost_usd'],4)
        self.assertIsNone(group['observed_cost_per_pass_usd'])
        unknown, = result['unattributed_agent']
        self.assertEqual(unknown['instance_id'],'b')
        self.assertIsNone(unknown['condition_sha256'])
        self.assertIsNone(unknown['usage']['totals']['observed_cost_usd'])

    @patch('harness.cost_report.load_hard_grade',return_value={'status':'resolved','resolved':True})
    def test_interrupted_run_with_bound_condition_joins_matching_group(self, _hard):
        complete = self.run_fixture('r1','a',[4])
        interrupted = self.root / 'runs' / 'b'
        interrupted.mkdir(parents=True)
        condition = cost_report.agent_condition(json.loads((complete/'run.json').read_text()))
        checkpoint = {'run_id':'unfinished','instance_id':'b','condition':condition,
                      'condition_sha256':cost_report.fingerprint(condition)}
        (interrupted/'runtime-state.json').write_text(json.dumps(checkpoint))
        (self.root/'run-map.json').write_text(json.dumps({'a':str(complete),'b':None}))
        (self.root/'progress.json').write_text(json.dumps({'states':{'a':{'stage':'completed'},
                                                                     'b':{'stage':'agent_running'}}}))
        result = cost_report.build_report(experiments=[self.root])
        self.assertEqual(result['unattributed_agent'],[])
        group, = result['agent']
        self.assertEqual((group['runs'], group['distinct_resolved']),(2,1))
        self.assertEqual(group['known_subtotals']['observed_cost_usd'],4)
        self.assertIsNone(group['totals']['observed_cost_usd'])
        self.assertIsNone(group['observed_cost_per_pass_usd'])

    @patch('harness.cost_report.load_hard_grade',return_value={'status':'resolved','resolved':True})
    def test_partial_unpublished_final_record_preserves_other_runs_and_reports_evidence(self, _hard):
        complete = self.run_fixture('r1','a',[4])
        unfinished = self.root/'runs'/'b'
        unfinished.mkdir(parents=True)
        final_record = unfinished/'run.json'
        (self.root/'progress.json').write_text(json.dumps({'states':{
            'a':{'stage':'completed'}, 'b':{'stage':'agent_running'}}}))
        for partial in (b'', b'{"instance_id":"b",', b'{}'):
            with self.subTest(partial=partial):
                final_record.write_bytes(partial)
                (self.root/'run-map.json').write_text(json.dumps({'a':str(complete),'b':None}))
                result = cost_report.build_report(experiments=[self.root])
                group, = result['agent']
                self.assertEqual(group['known_subtotals']['observed_cost_usd'],4)
                self.assertIsNone(group['observed_cost_per_pass_usd'])
                unknown, = result['unattributed_agent']
                self.assertEqual(unknown['instance_id'],'b')
                self.assertIsNone(unknown['usage']['totals']['observed_cost_usd'])
                diagnostic = unknown['final_record_error']
                self.assertEqual(diagnostic['path'],str(final_record.resolve()))
                self.assertEqual(diagnostic['sha256'],hashlib.sha256(partial).hexdigest())

                (self.root/'run-map.json').write_text(json.dumps({'a':str(complete),'b':str(unfinished)}))
                with self.assertRaises(ValueError):
                    cost_report.build_report(experiments=[self.root])

    @patch('harness.cost_report.load_hard_grade',return_value={'status':'resolved','resolved':True})
    def test_interrupted_journal_keeps_valid_prefix_without_completing_costs(self, _hard):
        published = self.run_fixture('other','a',[1])
        interrupted = self.root / 'runs/b'
        interrupted.mkdir(parents=True)
        condition = cost_report.agent_condition(json.loads((published / 'run.json').read_bytes()))
        checkpoint = dict(run_id='interrupted', instance_id='b', condition=condition,
                          condition_sha256=cost_report.fingerprint(condition))
        (interrupted / 'runtime-state.json').write_text(json.dumps(checkpoint))
        (self.root / 'run-map.json').write_text(json.dumps({'a': str(published), 'b': None}))
        (self.root / 'progress.json').write_text(json.dumps({'states': {
            'a': {'stage': 'completed'}, 'b': {'stage': 'agent_running'}}}))
        ledger = BudgetLedger(policy(), output=interrupted)
        ledger.reserve(40, 10, '1.1')
        ledger.settle('1.1', {'prompt_tokens': 15, 'completion_tokens': 2, 'cost': .58})
        ledger.reserve(40, 10, '1.2', retry=True)
        journal = interrupted / 'usage-attempts.jsonl'
        prefix = journal.read_bytes()
        settlement = json.loads(prefix.splitlines()[1])
        invalid_fee = {**settlement, 'attempt_id': '1.2', 'usage': dict(settlement['usage'], observed_cost_usd=-1)}
        for suffix, status in ((b'', 'unfinalized'), (b'{"event":', 'partial_line'),
                               (json.dumps(settlement).encode() + b'\n', 'invalid_record'),
                               (json.dumps(invalid_fee).encode() + b'\n', 'invalid_record'),
                               (json.dumps(dict(invalid_fee, usage=settlement['usage'], elapsed_seconds=-1)).encode()
                                + b'\n', 'invalid_record'), (None, 'missing')):
            with self.subTest(status=status):
                if suffix is None:
                    journal.unlink()
                else:
                    journal.write_bytes(prefix + suffix)
                group, = cost_report.build_report(experiments=[self.root])['agent']
                row, = (r for r in group['records'] if r['instance_id'] == 'b')
                usage = row['usage']
                self.assertEqual(usage['journal']['status'], status)
                self.assertIsNone(group['observed_cost_per_pass_usd'])
                self.assertIsNone(group['totals']['observed_cost_usd'])
                self.assertIsNone(group['attempts'])
                if suffix is not None:
                    self.assertAlmostEqual(group['known_subtotals']['observed_cost_usd'], 1.58)
                    self.assertEqual(usage['known_subtotals']['total_tokens'], 17)
                    self.assertEqual(group['attempts_lower_bound'], 3)
                    self.assertEqual(group['retry_attempts_lower_bound'], 1)
                    self.assertEqual(usage['unsettled_attempts'], 1)
                    self.assertEqual(usage['journal']['valid_records'], 3)

    @patch('harness.cost_report.load_hard_grade',return_value={'status':'resolved','resolved':True})
    def test_agent_copies_coalesce_and_conflicting_execution_is_rejected(self, _hard):
        original = self.run_fixture('r1', 'a', [0.58])
        archive = self.root / 'archive'
        shutil.copytree(original, archive)
        group, = cost_report.build_report(runs=[original, archive])['agent']
        self.assertEqual((group['runs'], group['attempts'], group['observed_cost_per_pass_usd']), (1, 1, 0.58))
        journal = archive / 'usage-attempts.jsonl'
        contents = journal.read_bytes()
        journal.write_bytes(contents + b'{"event":"settled"}\n')
        with self.assertRaisesRegex(ValueError, 'Conflicting Agent'):
            cost_report.build_report(runs=[original, archive])
        journal.write_bytes(contents)
        record = json.loads((archive / 'run.json').read_bytes())
        record['config']['max_iterations'] = 10
        (archive / 'run.json').write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, 'Conflicting Agent'):
            cost_report.build_report(runs=[original, archive])

    def test_legacy_judge_marks_source_binding_as_unverified(self):
        self.run_fixture('r1','a',[1])
        judge = self.judge_receipt({'usage': {'cost': .25}})
        group, = cost_report.build_report(judges=[judge])['judge']
        self.assertEqual(group['records'][0]['source_run_binding'], 'legacy_unverified')
        self.assertIsNone(group['condition']['agent_condition'])

    def judge_receipt(self, response, failure=None):
        folder = self.root/'judge'
        folder.mkdir(exist_ok=True)
        run = self.root/'r1'
        manifest = {'mode':'live','source_run_dir':str(run),'identity':{'run_id':'r1','instance_id':'a'},
                    'model_id':'judge','status':'scored_candidate','files_sha256':{}}
        for name, value in [('response.json',response), ('failure.json',failure)]:
            if value is not None:
                raw = json.dumps(value).encode()
                (folder/name).write_bytes(raw)
                manifest['files_sha256'][name] = hashlib.sha256(raw).hexdigest()
        (folder/'manifest.json').write_text(json.dumps(manifest))
        return folder

    def test_judge_rejects_changed_missing_and_unbound_receipts(self):
        self.run_fixture('r1','a',[1])
        for name, operation in [('response.json','change'),('failure.json','change'),('response.json','remove'),
                                ('failure.json','remove'),('failure.json','add')]:
            with self.subTest(name=name, operation=operation):
                folder = self.judge_receipt({'usage':{'cost':1}}, None if operation=='add' else {'stage':'model_request'})
                target = folder/name
                if operation == 'remove':
                    target.unlink()
                else:
                    target.write_text(json.dumps({'stage':'prepare','usage':{'cost':0}}))
                with self.assertRaisesRegex(ValueError,'Judge artifact'):
                    cost_report.build_report(judges=[folder])

    def test_invalid_normalized_judge_numbers_do_not_enter_aggregates(self):
        self.run_fixture('r1','a',[1])
        for key,value in [('observed_cost_usd',-1), ('observed_cost_usd', True), ('allowance_usd',float('nan')),
                          ('estimated_cost_usd',float('inf')),('input_tokens',1.5),('total_tokens','20'),
                          ('billed_tokens',{'input':-1})]:
            with self.subTest(key=key, value=value):
                folder = self.judge_receipt({'usage_normalized':{key:value}})
                with self.assertRaises(ValueError):
                    cost_report.build_report(judges=[folder])
