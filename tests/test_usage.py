import concurrent.futures
import unittest

from harness.runtime import usage


def policy(cap=1000000, **kwargs):
    return dict(version='agent-budget-v1', estimator='utf8-framed-v1',
                max_total_tokens=cap, max_output_tokens=4096, **kwargs)


class UsageTests(unittest.TestCase):
    def test_provider_fields_are_allowlisted_and_subcounts_inclusive(self):
        raw = {'prompt_tokens': 30, 'completion_tokens': 7, 'total_tokens': 37,
               'prompt_tokens_details': {'cached_tokens': 20},
               'completion_tokens_details': {'reasoning_tokens': 4}, 'cost': 0,
               'opencode': {'billing_source': 'go', 'list_cost': 0.03, 'allowance': 0.02,
                            'tokens': {'input': 10, 'cache_read': 20, 'cache_write_5m': 0,
                                       'cache_write_1h': 0, 'output': 7, 'reasoning': 4},
                            'secret': 'PRIVATE'}}
        us = usage.normalize_usage(raw)
        self.assertEqual([us[k] for k in ('input_tokens', 'output_tokens', 'total_tokens',
                                          'cache_read_tokens', 'reasoning_tokens')], [30, 7, 37, 20, 4])
        self.assertEqual(us['billed_tokens']['input'], 10)
        self.assertEqual([us[k] for k in ('observed_cost_usd','allowance_usd','list_cost_usd')], [0,0.02,0.03])
        self.assertNotIn('PRIVATE', str(us))
        del raw['prompt_tokens'], raw['completion_tokens'], raw['total_tokens']
        self.assertEqual(usage.normalize_usage(raw)['total_tokens'], 37)

    def test_unknown_estimates_and_malformed_totals_do_not_become_actuals(self):
        for raw in [None, {}, {'prompt_tokens': True,'completion_tokens':4},
                    {'prompt_tokens': 2,'completion_tokens':4,'total_tokens':5},
                    {'prompt_tokens':2,'completion_tokens':4,'prompt_tokens_details':{'cached_tokens':3}}]:
            self.assertIsNone(usage.normalize_usage(raw)['total_tokens'])
        for raw in ({'prompt_tokens':2, 'completion_tokens':1, 'prompt_tokens_details':'invalid'},
                    {'prompt_tokens':2, 'completion_tokens':1, 'opencode':{'tokens':'invalid'}}):
            self.assertIsNone(usage.normalize_usage(raw)['total_tokens'])
        for cost in (-1, float('nan'), float('inf'), True, 'PRIVATE'):
            self.assertIsNone(usage.normalize_usage({'cost':cost})['observed_cost_usd'])
        estimated = usage.normalize_usage({'cost':0.01,'opencode':{'estimated':True}})
        self.assertIsNone(estimated['observed_cost_usd'])
        self.assertEqual(estimated['estimated_cost_usd'], 0.01)

    def test_unknown_reservation_survives_concurrent_reserve_and_double_settle(self):
        ledger = usage.BudgetLedger(policy(100))
        def reserve(i):
            try:
                ledger.reserve(40, 20, str(i))
                return str(i)
            except usage.BudgetExhausted:
                return None
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            accepted = list(filter(None, pool.map(reserve, range(4))))
        self.assertEqual(len(accepted), 1)
        ledger.settle(accepted[0], None)
        with self.assertRaises(ValueError):
            ledger.settle(accepted[0], {'prompt_tokens':0,'completion_tokens':0})
        self.assertEqual(ledger.summary()['accounted_tokens'], 60)
        self.assertEqual(ledger.summary()['unknown_usage_attempts'], 1)
        self.assertIsNone(ledger.summary()['totals']['observed_cost_usd'])

    def test_settle_releases_headroom_and_overrun_latches_exhaustion(self):
        ledger = usage.BudgetLedger(policy(100))
        ledger.reserve(80,20,'a')
        ledger.settle('a', {'prompt_tokens':1,'completion_tokens':2})
        ledger.reserve(60,20,'b')
        ledger.settle('b', {'prompt_tokens':61,'completion_tokens':1})
        with self.assertRaisesRegex(usage.BudgetExhausted, 'reservation'):
            ledger.reserve(1,1,'c')
        self.assertEqual(ledger.summary()['accounted_tokens'],65)

    def test_larger_conflicting_billed_counts_still_latch_reservation_overrun(self):
        ledger = usage.BudgetLedger(policy(1000))
        ledger.reserve(20, 10, 'a')
        ledger.settle('a', {'prompt_tokens':2, 'completion_tokens':1, 'opencode':{'tokens':{
            'input':200, 'cache_read':20, 'cache_write_5m':0, 'cache_write_1h':0, 'output':1}}})
        self.assertEqual(ledger.summary()['accounted_tokens'], 221)
        with self.assertRaises(usage.BudgetExhausted):
            ledger.reserve(1, 1, 'b')

    def test_partial_or_disagreeing_billed_subcounts_cannot_release_tokens(self):
        for raw, accounted in [
            ({'prompt_tokens':2, 'completion_tokens':1, 'opencode':{'tokens':{'input':5}}}, 100),
            ({'prompt_tokens':2, 'completion_tokens':1, 'opencode':{'tokens':{'input':120}}}, 121),
            ({'prompt_tokens':5, 'completion_tokens':1, 'prompt_tokens_details':{'cached_tokens':2},
              'opencode':{'tokens':{'input':4}}},100),
            ({'prompt_tokens':20, 'completion_tokens':4, 'prompt_tokens_details':{'cached_tokens':2},
              'opencode':{'tokens':{'cache_read':3}}},100),
            ({'prompt_tokens':20, 'completion_tokens':4, 'completion_tokens_details':{'reasoning_tokens':1},
              'opencode':{'tokens':{'reasoning':3}}},100)
        ]:
            with self.subTest(raw=raw):
                ledger = usage.BudgetLedger(policy(120))
                ledger.reserve(90,10,'first')
                ledger.settle('first', raw)
                summary = ledger.summary()
                self.assertEqual(summary['accounted_tokens'], accounted)
                self.assertEqual(summary['unknown_usage_attempts'], 1)
                self.assertIsNone(summary['totals']['total_tokens'])
                with self.assertRaises(usage.BudgetExhausted):
                    ledger.reserve(90,10,'next')

    def test_money_requires_model_bound_versioned_upper_rates_and_separate_allowance(self):
        for key in ('max_cost_usd','max_allowance_usd'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                usage.BudgetLedger(policy(**{key:0.01}))
        card = {'version':'test-fixture-v1','model':'test-model',
                'allowance_usd_per_million_input_upper':100,'allowance_usd_per_million_output_upper':100}
        ledger = usage.BudgetLedger(policy(max_allowance_usd=0.01, rate_card=card), model='test-model')
        ledger.reserve(50,50,'a')
        ledger.settle('a', {'cost':0,'prompt_tokens':1,'completion_tokens':1})
        with self.assertRaisesRegex(usage.BudgetExhausted,'allowance'):
            ledger.reserve(1,1,'b')
        with self.assertRaises(ValueError):
            usage.BudgetLedger(policy(max_allowance_usd=1,rate_card=card),model='different')
