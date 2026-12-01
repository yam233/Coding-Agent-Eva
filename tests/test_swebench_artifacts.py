import unittest

from harness.common.swebench_artifacts import agent_input, redact, prediction


class ArtifactTests(unittest.TestCase):
    def test_agent_input_excludes_answers_and_hints(self):
        row = dict(instance_id='sympy__sympy-20590', repo='sympy/sympy',
                   base_commit='a'*40, problem_statement='Issue text',
                   patch='ANSWER', test_patch='TEST ANSWER', hints_text='HINT',
                   FAIL_TO_PASS='["hidden_test"]', PASS_TO_PASS='[]')
        self.assertEqual(agent_input(row), {
            'instance_id':'sympy__sympy-20590', 'repo':'sympy/sympy',
            'base_commit':'a'*40, 'problem_statement':'Issue text',
        })

    def test_redaction_preserves_event_shape_and_token_counts(self):
        event = {'kind':'ActionEvent', 'action':{'command':'echo secret-value'},
                 'llm':{'api_key':'different-secret', 'input_tokens':12},
                 'nested':['Bearer secret-value']}
        cleaned = redact(event, ['secret-value'])
        self.assertEqual(cleaned['kind'], 'ActionEvent')
        self.assertEqual(cleaned['llm']['input_tokens'], 12)
        self.assertNotIn('secret-value', str(cleaned))
        self.assertNotIn('different-secret', str(cleaned))
        self.assertEqual(event['action']['command'], 'echo secret-value')

    def test_prediction_does_not_change_patch_or_claim_success(self):
        patch = 'diff --git a/a.py b/a.py\n'
        self.assertEqual(prediction('case-1','model',patch), {
            'instance_id':'case-1', 'model_name_or_path':'model', 'model_patch':patch,
        })
        self.assertEqual(prediction('case-1','model','')['model_patch'], '')
