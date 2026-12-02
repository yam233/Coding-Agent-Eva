"""仅根据完整、独占的构建时间窗口推断缓存归属。"""
from copy import deepcopy
import importlib
import importlib.util
import unittest


class CacheQualificationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.runtime.build_cache_retention'))
        self.api = importlib.import_module('harness.runtime.build_cache_retention')
        self.ids = ['a' * 25, 'b' * 25]
        self.shared = 'c' * 25
        self.instance = 'example__project-1'
        self.pin = ('docker.io/swebench/sweb.eval.x86_64.example_1776_project-1:latest@sha256:'
                    + 'd' * 64)
        self.agent = 'sha256:' + 'e' * 64
        self.build_ref = 'f' * 25
        uri = ('pkg:docker/swebench/sweb.eval.x86_64.example_1776_project-1@latest'
               '?digest=sha256:' + 'd' * 64 + '&platform=linux%2Famd64')
        self.history = {'Ref': self.build_ref, 'Context': 'docker/swebench-agent',
                        'Dockerfile': 'docker/swebench-agent/Dockerfile',
                        'Platform': ['linux/amd64'], 'Status': 'completed',
                        'StartedAt': '2026-12-02T03:20:16.000000000Z',
                        'CompletedAt': '2026-12-02T03:24:10.000000000Z',
                        'Materials': [{'URI': uri, 'Digests': ['sha256:' + 'd' * 64]}],
                        'Attachments': [{'Digest': self.agent,
                                         'Type': 'application/vnd.oci.image.index.v1+json'}]}
        self.evidence = {
            'instance_id': self.instance, 'pinned_ref': self.pin,
            'agent_image_id': self.agent, 'archived_agent_id': self.agent,
            'archive_verified': True, 'history_inventory_complete': True,
            'cache_inventory_complete': True,
            'known_references': {key: [self.instance] for key in self.ids},
            'build_metadata': {
                'buildx.build.ref': 'desktop-linux/desktop-linux/' + self.build_ref,
                'containerimage.digest': self.agent,
                'containerimage.descriptor': {'digest': self.agent},
                'image.name': 'coding-agent-eval/gold30-example-project-1:v1',
                'buildx.build.provenance': {'materials': [
                    {'uri': uri, 'digest': {'sha256': 'd' * 64}}]}},
            'build_history': self.history,
        }
        self.records = [
            {'ID': self.ids[0], 'Parents': [self.shared], 'CreatedAt':
             '2026-12-02 03:20:16.435848625 +0000 UTC', 'Mutable': False,
             'Reclaimable': True, 'UsageCount': 1, 'Type': 'regular', 'Shared': True},
            {'ID': self.ids[1], 'Parents': [self.ids[0]], 'CreatedAt':
             '2026-12-02 03:24:06.233390593 +0000 UTC', 'Mutable': False,
             'Reclaimable': True, 'UsageCount': 1, 'Type': 'regular', 'Shared': False},
            {'ID': self.shared, 'Parents': None, 'CreatedAt':
             '2026-12-01 00:00:00 +0000 UTC', 'Mutable': False,
             'Reclaimable': True, 'UsageCount': 14, 'Type': 'regular', 'Shared': True},
        ]

    def qualify(self, *, history_entries=None, protected_ids=()):
        return self.api.qualifying_cache_ids(self.ids, self.records, self.evidence,
            [self.history] if history_entries is None else history_entries, protected_ids)

    def assert_refused(self, reason, **kwargs):
        result = self.qualify(**kwargs)
        self.assertEqual(result['qualified_ids'], [])
        self.assertIn(reason, result['reason_codes'])

    def test_exclusive_recorded_chain_qualifies_leaf_first_without_shared_ancestor(self):
        result = self.qualify()
        self.assertEqual(result['qualified_ids'], [self.ids[1], self.ids[0]])
        self.assertEqual(result['ownership'], 'inferred')
        self.assertNotIn(self.shared, result['qualified_ids'])
        self.assertEqual(result['evidence']['external_parent_ids'], [self.shared])

    def test_recipe_cache_requires_the_exact_bound_image_tag(self):
        tag = 'coding-agent-eval/gold30-example-project-1:recipe-' + 'a' * 64
        self.evidence['agent_image_tag'] = tag
        self.evidence['build_metadata']['image.name'] = tag
        self.assertEqual(self.qualify()['qualified_ids'], [self.ids[1], self.ids[0]])
        self.evidence['build_metadata']['image.name'] = tag[:-1] + 'b'
        self.assert_refused('build_identity_unbound')
        self.evidence['agent_image_tag'] = 'foreign/project:recipe-' + 'a' * 64
        self.evidence['build_metadata']['image.name'] = self.evidence['agent_image_tag']
        self.assert_refused('build_identity_unbound')

    def test_overlapping_build_disqualifies_even_if_it_failed(self):
        other = dict(self.history, Ref='g' * 25, Status='failed',
                     StartedAt='2026-12-02T03:21:00Z')
        self.assert_refused('overlapping_build', history_entries=[self.history, other])

    def test_unfinished_overlapping_build_disqualifies(self):
        other = dict(self.history, Ref='g' * 25, Status='running', CompletedAt=None,
                     StartedAt='2026-12-02T03:19:00Z')
        self.assert_refused('overlapping_build', history_entries=[self.history, other])

    def test_nonoverlapping_other_build_is_allowed(self):
        other = dict(self.history, Ref='g' * 25, StartedAt='2026-12-02T03:00:00Z',
                     CompletedAt='2026-12-02T03:10:00Z')
        self.assertEqual(self.qualify(history_entries=[other, self.history])['qualified_ids'],
                         list(reversed(self.ids)))

    def test_foreign_child_prevents_removing_its_parent_chain(self):
        self.records.append(dict(self.records[1], ID='h' * 25))
        self.assert_refused('external_child')

    def test_cache_created_outside_build_window_is_refused(self):
        self.records[0]['CreatedAt'] = '2026-12-02 03:20:15.999999999 +0000 UTC'
        self.assert_refused('cache_outside_build_window')

    def test_nanosecond_boundary_is_not_rounded_into_build_window(self):
        self.history['StartedAt'] = '2026-12-02T03:20:16.435848626Z'
        self.assert_refused('cache_outside_build_window')

    def test_mutable_inuse_or_reused_cache_is_refused(self):
        for field, value in [('Mutable', True), ('Reclaimable', False), ('UsageCount', 2),
                             ('UsageCount', True), ('Type', 'source.local')]:
            with self.subTest(field=field, value=value):
                saved = self.records[0][field]
                self.records[0][field] = value
                self.assert_refused('cache_not_exclusive_idle')
                self.records[0][field] = saved

    def test_protected_or_other_known_reference_is_refused(self):
        self.assert_refused('protected_cache', protected_ids=[self.ids[0]])
        self.evidence['known_references'][self.ids[0]].append('another__project-2')
        self.assert_refused('foreign_known_reference')

    def test_missing_reference_inventory_is_refused(self):
        del self.evidence['known_references'][self.ids[0]]
        self.assert_refused('missing_reference_inventory')

    def test_missing_or_incomplete_inventory_is_refused(self):
        for field in ['history_inventory_complete', 'cache_inventory_complete', 'archive_verified']:
            with self.subTest(field=field):
                self.evidence[field] = False
                self.assert_refused('incomplete_evidence')
                self.evidence[field] = True
        self.assert_refused('current_history_missing', history_entries=[])

    def test_unbound_result_or_material_is_refused(self):
        for field in ['agent_image_id', 'archived_agent_id']:
            with self.subTest(field=field):
                self.evidence[field] = 'sha256:' + 'f' * 64
                self.assert_refused('image_identity_unbound')
                self.evidence[field] = self.agent
        self.history['Materials'][0]['Digests'] = ['sha256:' + '0' * 64]
        self.assert_refused('official_material_unbound')

    def test_wrong_context_platform_or_build_reference_is_refused(self):
        for field, value in [('Context', 'other-project'), ('Platform', ['linux/arm64']),
                             ('Ref', 'z' * 25), ('Status', 'running')]:
            with self.subTest(field=field):
                saved = self.history[field]
                self.history[field] = value
                self.assert_refused('build_identity_unbound')
                self.history[field] = saved

    def test_multiple_unconnected_chains_or_cycle_is_refused(self):
        self.records[1]['Parents'] = [self.shared]
        self.assert_refused('not_one_closed_chain')
        self.records[0]['Parents'] = [self.ids[1]]
        self.records[1]['Parents'] = [self.ids[0]]
        self.assert_refused('not_one_closed_chain')

    def test_duplicate_or_filter_injection_ids_are_refused(self):
        self.ids.append(self.ids[0])
        self.assert_refused('invalid_recorded_ids')
        self.ids = ['id=.*']
        self.assert_refused('invalid_recorded_ids')

    def test_invalid_or_missing_times_do_not_qualify(self):
        self.records[0]['CreatedAt'] = '19 minutes ago'
        self.assert_refused('invalid_cache_time')
        self.history['StartedAt'] = '2026-12-02T03:20:16'
        self.assert_refused('invalid_build_window')

    def test_malformed_parent_or_protection_inventory_is_not_treated_as_empty(self):
        self.records[0]['Parents'] = {}
        self.assert_refused('invalid_cache_inventory')
        self.records[0]['Parents'] = [self.shared]
        self.assert_refused('invalid_protection_inventory', protected_ids=self.ids[0])

    def test_missing_cache_record_or_changed_current_history_is_refused(self):
        self.records.pop(0)
        self.assert_refused('recorded_cache_missing')
        changed = dict(self.history, Context='changed')
        self.assert_refused('current_history_changed', history_entries=[changed])

    def test_does_not_mutate_input_evidence(self):
        before = deepcopy((self.ids, self.records, self.evidence, [self.history]))
        self.qualify()
        self.assertEqual((self.ids, self.records, self.evidence, [self.history]), before)


if __name__ == '__main__':
    unittest.main()
