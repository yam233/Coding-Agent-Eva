import copy
import json
from unittest.mock import patch
from pathlib import Path
import tempfile
import unittest

from harness import batch_run


def policy():
    return {'version': 'gold30-execution-policy-v1', 'model_request_max_attempts': 3,
            'model_request_budget_seconds': 115, 'agent_timeout_seconds': 600,
            'idle_timeout_seconds': 300, 'image_prepare_timeout_seconds': 600,
            'evaluation_timeout_seconds': 600, 'proxy_url': 'http://127.0.0.1:7890',
            'first_instances': ['sympy__sympy-19007', 'scikit-learn__scikit-learn-15535']}


class ExecutionPolicyTests(unittest.TestCase):
    def test_single_case_policy_disables_automatic_request_retries(self):
        path = batch_run.ROOT / 'config/execution-gold30-v4.json'
        value, binding = batch_run.load_execution_policy(path)
        cfg = batch_run.apply_execution_policy({}, value)
        self.assertEqual(cfg['request_max_attempts'], 1)
        self.assertEqual(cfg['agent_timeout_seconds'], 300)
        self.assertEqual(cfg['request_total_timeout_seconds'], 115)
        self.assertEqual(cfg['evaluation_timeout_seconds'], 600)
        self.assertEqual(value['image_prepare_timeout_seconds'], 600)
        self.assertEqual(value['first_instances'], ['scikit-learn__scikit-learn-15535'])
        self.assertEqual(binding['sha256'], batch_run.digest(path))

    def test_new_batches_bind_resource_limits_and_legacy_policy_stays_distinct(self):
        with tempfile.TemporaryDirectory() as td, patch.object(batch_run, '_build') as invoke:
            batch_run.build('registry', td)
            bound, _ = batch_run.load_execution_policy(invoke.call_args.args[6])
        cfg = batch_run.apply_execution_policy({}, bound)
        self.assertEqual(cfg['resource_budget']['max_total_tokens'], 1_000_000)
        self.assertEqual(cfg['execution_policy_version'], 'execution-budget-v1')
        self.assertNotIn('resource_budget', batch_run.apply_execution_policy({}, policy()))

    def test_five_minute_policy_requires_bounded_agent_and_verified_mirror(self):
        content = dict(policy(), version='gold30-execution-policy-v2',
                       agent_timeout_seconds=300,
                       apt_mirror='https://mirrors.aliyun.com/ubuntu/')
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'policy.json'
            path.write_text(json.dumps(content))
            actual, _ = batch_run.load_execution_policy(path)
            self.assertEqual(batch_run.apply_execution_policy({}, actual)['agent_timeout_seconds'], 300)
            for key, value in [('agent_timeout_seconds', 301),
                               ('apt_mirror', 'https://unverified.invalid/ubuntu/')]:
                with self.subTest(key=key):
                    path.write_text(json.dumps(dict(content, **{key: value})))
                    with self.assertRaises(ValueError):
                        batch_run.load_execution_policy(path)

    def test_verified_ustc_mirror_preserves_model_and_execution_limits(self):
        original=json.loads((batch_run.ROOT/'config/execution-gold30-v4.json').read_text())
        value=dict(original,apt_mirror='https://mirrors.ustc.edu.cn/ubuntu/')
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'policy.json';path.write_text(json.dumps(value))
            actual,_=batch_run.load_execution_policy(path)
            self.assertEqual(batch_run.apply_execution_policy({},actual),
                             batch_run.apply_execution_policy({},original))
            self.assertEqual(actual['model_request_max_attempts'],1)
            self.assertEqual(actual['agent_timeout_seconds'],300)

    def test_policy_applies_short_budgets_without_mutating_fixed_model_parameters(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'policy.json'
            path.write_text(json.dumps(policy()))
            value, binding = batch_run.load_execution_policy(path)
            original = batch_run.task_config({'instance_id': 'sympy__sympy-19007',
                                             'pinned_ref': 'repo@sha256:' + 'a' * 64})
            before = copy.deepcopy(original)
            cfg = batch_run.apply_execution_policy(original, value)
            self.assertEqual(original, before)
            self.assertEqual(cfg['temperature'], 0)
            self.assertEqual(cfg['max_iterations'], 60)
            self.assertEqual(cfg['max_output_tokens'], 4096)
            self.assertEqual(cfg['request_timeout_seconds'], 120)
            self.assertEqual(cfg['agent_timeout_seconds'], 600)
            self.assertEqual(cfg['evaluation_timeout_seconds'], 600)
            self.assertEqual(cfg['request_total_timeout_seconds'], 115)
            self.assertEqual(cfg['model_transport'], 'host-relay-v1')
            self.assertEqual(binding['sha256'], batch_run.digest(path))

    def test_rejects_unbounded_or_inconsistent_retry_and_time_budgets(self):
        for field, value in [('model_request_max_attempts', 9), ('agent_timeout_seconds', 9999),
                             ('idle_timeout_seconds', 601), ('model_request_budget_seconds', 120),
                             ('image_prepare_timeout_seconds', 0), ('proxy_url', 'http://evil.invalid'),
                             ('model_request_max_attempts', True), ('unexpected', 'setting')]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as td:
                content = policy(); content[field] = value
                path = Path(td) / 'policy.json'; path.write_text(json.dumps(content))
                with self.assertRaises(ValueError):
                    batch_run.load_execution_policy(path)

    def test_prioritizing_cached_instances_keeps_every_selected_case_once(self):
        records = [{'instance_id': value} for value in ('a', 'b', 'c')]
        self.assertEqual([r['instance_id'] for r in batch_run.order_records(records, ['c'])], ['c', 'a', 'b'])
        for first in (['c', 'c'], ['outside']):
            with self.assertRaises(ValueError):
                batch_run.order_records(records, first)


if __name__ == '__main__':
    unittest.main()
