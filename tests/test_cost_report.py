import hashlib
import json
from pathlib import Path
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
