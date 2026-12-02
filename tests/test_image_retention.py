"""冷存储保留策略绝不能移除未归档或共享镜像。"""
import importlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.runtime.image_retention'))
        self.api = importlib.import_module('harness.runtime.image_retention')
        self.record = {'instance_id': 'example__project-1',
                       'tag_ref': 'docker.io/swebench/sweb.eval.x86_64.example_1776_project-1:latest',
                       'pinned_ref': 'docker.io/swebench/sweb.eval.x86_64.example_1776_project-1:latest@sha256:'+'a'*64,
                       'amd64_manifest': {'digest': 'sha256:'+'a'*64, 'raw_json': '{}'}}
        self.image = {'Id': 'sha256:'+'b'*64,
                      'RepoTags': ['coding-agent-eval/gold30-example-project-1:v1'],
                      'RepoDigests': ['coding-agent-eval/gold30-example-project-1@sha256:'+'b'*64]}

    def test_recipe_tag_is_bound_and_used_for_storage_admission(self):
        import shutil
        from harness.runtime import prepare_images
        recipe = prepare_images.agent_recipe(self.record, None, prepare_images.Budget(5),
                                             proxy_url=prepare_images.DEFAULT_IMAGE_PROXY)
        tag = prepare_images.agent_image_tag(self.record, recipe)
        images = {'build_recipe': recipe, 'agent_image_tag': tag}
        self.assertEqual(self.api.recorded_agent_reference(self.record, images), tag)
        with self.assertRaises(ValueError):
            self.api.recorded_agent_reference(self.record, dict(images, agent_image_tag=tag[:-1] + 'z'))
        cfg = {'agent_image_tag': tag, 'agent_build_recipe': recipe}
        current = dict(self.record, image_config={'rootfs_diff_ids': []})
        with tempfile.TemporaryDirectory() as td:
            out = Path(td).resolve()
            with patch.object(self.api, 'inspect', return_value=self.image) as inspected, \
                    patch.object(prepare_images, 'recipe_matches', return_value=True) as checked, \
                    patch.object(self.api, '_first_build_budget') as first, \
                    patch.object(self.api.shutil, 'disk_usage', return_value=shutil._ntuple_diskusage(1000, 960, 40)):
                audit = self.api._ensure_capacity(current, [current], {}, out,
                    {'store': '.cache/harness-images', 'reserve_bytes': 10, 'workspace_bytes': 20,
                     'operation_timeout_seconds': 30}, agent_config=cfg)
            self.assertEqual(audit['status'], 'admitted')
            self.assertIn(tag, [call.args[0] for call in inspected.call_args_list])
            checked.assert_called_once_with(self.image, recipe)
            first.assert_not_called()
        scoped = dict(self.record, agent_image_tag=tag)
        image = dict(self.image, RepoTags=[tag])
        self.assertEqual(self.api.eviction_references(scoped, image, image['Id'], set(), set()),
                         image['RepoTags'] + image['RepoDigests'])

    def test_foreign_alias_protects_whole_image(self):
        self.image['RepoTags'].append('other-project/important:latest')
        with self.assertRaisesRegex(ValueError, '外部引用'):
            self.api.eviction_references(self.record, self.image, self.image['Id'], set(), set())

    def test_stopped_container_or_protected_image_prevents_eviction(self):
        for protected, containers in [(set(), {self.image['Id']}), ({self.image['Id']}, set())]:
            with self.assertRaisesRegex(ValueError, '保护'):
                self.api.eviction_references(self.record, self.image, self.image['Id'], protected, containers)

    def test_identity_change_prevents_eviction(self):
        with self.assertRaisesRegex(ValueError, '身份标识'):
            self.api.eviction_references(self.record, self.image, 'sha256:'+'c'*64, set(), set())

    def test_only_actual_owned_references_are_selected(self):
        self.assertEqual(self.api.eviction_references(self.record, self.image, self.image['Id'], set(), set()),
                         self.image['RepoTags'] + self.image['RepoDigests'])

    def test_corrupt_archive_cannot_trigger_docker_removal(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(self.api, 'verify_archive', side_effect=ValueError('bad checksum')), \
                 patch.object(self.api, 'docker') as docker:
                with self.assertRaisesRegex(ValueError, 'bad checksum'):
                    self.api.remove_archived_image(self.record, self.image, self.image['RepoTags'][0],
                                                   Path(td), Path(td), set(), 30)
                docker.assert_not_called()

    def test_policy_rejects_invalid_budgets_and_external_store(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for reserve, store in [(True, '.cache/harness-images'), (-1, '.cache/harness-images'),
                                   (1024, '/tmp/unrelated-store')]:
                p=root/'policy.json'
                p.write_text(json.dumps({'version':'bounded-image-storage-v1', 'reserve_bytes':reserve,
                    'workspace_bytes':1024, 'operation_timeout_seconds':300,'store':store}))
                with patch.object(self.api,'ROOT',root), self.assertRaises(ValueError):
                    self.api.load_policy(p)

    def test_shared_layers_require_matching_parent_chain(self):
        target=['sha256:'+'a'*64,'sha256:'+'b'*64]
        images=[{'RootFS':{'Layers':['sha256:'+'c'*64,target[1]]}},
                {'RootFS':{'Layers':[target[0],'sha256:'+'d'*64]}}]
        with patch.object(self.api,'docker',side_effect=['one\ntwo\n',json.dumps(images)]):
            self.assertEqual(self.api.installed_layers(target),{target[0]})

    def test_changed_ownership_after_eviction_starts_is_fatal(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);p=root/'images.json'
            p.write_text(json.dumps({'pinned_ref':self.record['pinned_ref'],
                                    'agent':self.image,'official':self.image}))
            policy={'store':str(root),'operation_timeout_seconds':30,'reserve_bytes':1}
            with patch.object(self.api,'inspect',return_value=self.image), \
                 patch.object(self.api,'container_images',return_value=set()), \
                 patch.object(self.api,'archive_image'), \
                 patch.object(self.api,'remove_archived_image',side_effect=[{'status':'evicted'},
                    self.api.ImageOwnershipError('foreign reference appeared')]):
                with self.assertRaisesRegex(RuntimeError,'移除期间'):
                    self.api.evict_case(self.record,p,policy,root,set())

    def test_changed_full_identity_cannot_trigger_removal(self):
        image=dict(self.image,Architecture='amd64',Os='linux',Config={'Env':['A=B']},
                   RootFS={'Type':'layers','Layers':[]},
                   Descriptor={'digest':self.image['Id'],'size':100,'mediaType':'application/vnd.oci.image.index.v1+json'})
        with tempfile.TemporaryDirectory() as td:
            with patch.object(self.api,'verify_archive',return_value={'identity':{'Id':image['Id']},'record_path':'record'}), \
                 patch.object(self.api,'inspect',return_value=image), \
                 patch.object(self.api,'container_images',return_value=set()), \
                 patch.object(self.api,'docker') as command:
                with self.assertRaisesRegex(ValueError,'身份标识'):
                    self.api.remove_archived_image(self.record,image,self.image['RepoTags'][0],
                                                   Path(td),Path(td),set(),30)
                command.assert_not_called()

    def test_space_consumed_after_preparation_prevents_execution(self):
        self.assertTrue(hasattr(self.api,'ensure_execution_space'))
        import shutil
        with patch.object(self.api.shutil,'disk_usage',return_value=shutil._ntuple_diskusage(10000,9950,50)):
            with self.assertRaisesRegex(RuntimeError,'空间'):
                self.api.ensure_execution_space(Path('.'),{'reserve_bytes':100,'workspace_bytes':100})

    def test_absent_candidates_do_not_repeat_expensive_layer_measurement(self):
        import shutil
        from harness.runtime import image_budget
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve();out=root/'outputs/new';out.mkdir(parents=True)
            candidate=dict(self.record,instance_id='example__old-1')
            images=out/'cases'/candidate['instance_id']/'images.json';images.parent.mkdir(parents=True);images.write_text('{}')
            current=dict(self.record,image_config={'rootfs_diff_ids':[]})
            states={current['instance_id']:{'stage':'pending'},candidate['instance_id']:{'stage':'completed'}}
            with patch.object(self.api,'ROOT',root), patch.object(self.api,'inspect',return_value=None), \
                 patch.object(self.api,'installed_layers',return_value=set()), \
                 patch.object(self.api,'evict_case',return_value=[]), \
                 patch.object(self.api,'_first_build_budget',return_value={'required_extra_bytes':1}), \
                 patch.object(self.api.shutil,'disk_usage',return_value=shutil._ntuple_diskusage(10000,9950,50)), \
                 patch.object(image_budget,'estimate_required_bytes',return_value={'required_free_bytes':100}) as measure, \
                 patch.object(self.api.time,'sleep',side_effect=AssertionError('不存在的镜像不能回收空间')):
                with self.assertRaisesRegex(RuntimeError,'不足'):
                    self.api._ensure_capacity(current,[candidate,current],states,out,
                        {'store':'.cache/harness-images','reserve_bytes':10,'workspace_bytes':20,'operation_timeout_seconds':30})
                self.assertEqual(measure.call_count,1)

    def test_first_build_is_budgeted_even_when_official_image_is_installed(self):
        import shutil
        from harness.runtime import image_budget
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve();out=root/'outputs/new';out.mkdir(parents=True)
            current=dict(self.record,image_config={'rootfs_diff_ids':[]})
            def installed(reference):
                return self.image if reference==current['pinned_ref'] else None
            with patch.object(self.api,'ROOT',root), patch.object(self.api,'inspect',side_effect=installed), \
                 patch.object(self.api,'installed_layers',return_value=set()), \
                 patch.object(self.api,'_first_build_budget',return_value={'required_extra_bytes':90}) as first, \
                 patch.object(image_budget,'estimate_required_bytes',return_value={'layers':['verified']}), \
                 patch.object(self.api.shutil,'disk_usage',return_value=shutil._ntuple_diskusage(1000,900,100)):
                with self.assertRaisesRegex(RuntimeError,'不足'):
                    self.api._ensure_capacity(current,[current],{current['instance_id']:{'stage':'pending'}},out,
                        {'store':'.cache/harness-images','reserve_bytes':10,'workspace_bytes':20,'operation_timeout_seconds':30})
                first.assert_called_once_with({'layers':['verified']})
                audit=json.loads(next((out/'cases'/current['instance_id']/'storage').glob('admission-*.json')).read_text())
                self.assertEqual(audit['estimate']['required_free_bytes'],120)

    def test_matching_installed_agent_does_not_reserve_another_build(self):
        import shutil
        from harness.runtime import image_budget, prepare_images
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve();out=root/'outputs/new';out.mkdir(parents=True)
            current=dict(self.record,image_config={'rootfs_diff_ids':[]})
            with patch.object(self.api,'ROOT',root), patch.object(self.api,'inspect',return_value=self.image), \
                 patch.object(prepare_images,'agent_recipe',return_value={}), \
                 patch.object(prepare_images,'recipe_matches',return_value=True), \
                 patch.object(self.api,'_first_build_budget') as first, \
                 patch.object(image_budget,'estimate_required_bytes') as measured, \
                 patch.object(self.api.shutil,'disk_usage',return_value=shutil._ntuple_diskusage(1000,960,40)):
                audit=self.api._ensure_capacity(current,[current],{current['instance_id']:{'stage':'pending'}},out,
                    {'store':'.cache/harness-images','reserve_bytes':10,'workspace_bytes':20,'operation_timeout_seconds':30})
                self.assertEqual(audit['status'],'admitted')
                self.assertEqual(audit['estimate']['required_free_bytes'],30)
                first.assert_not_called();measured.assert_not_called()

    def test_installed_agent_recipe_mismatch_stops_before_capacity_mutations(self):
        from harness.runtime import prepare_images
        with tempfile.TemporaryDirectory() as td:
            out=Path(td).resolve();current=dict(self.record,image_config={'rootfs_diff_ids':[]})
            with patch.object(self.api,'inspect',return_value=self.image), \
                 patch.object(prepare_images,'agent_recipe',return_value={}), \
                 patch.object(prepare_images,'recipe_matches',return_value=False), \
                 patch.object(self.api,'evict_case') as evict:
                with self.assertRaisesRegex(ValueError,'配方'):
                    self.api._ensure_capacity(current,[current],{},out,
                        {'store':'.cache/harness-images','reserve_bytes':10,'workspace_bytes':20,'operation_timeout_seconds':30})
                evict.assert_not_called()

    def test_v2_policy_separates_admission_budget_and_explicit_cache_reclaim(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve();p=root/'policy.json'
            value={'version':'bounded-image-storage-v2','reserve_bytes':100,'workspace_bytes':100,
                   'operation_timeout_seconds':300,'store':'.cache/harness-images',
                   'admission_timeout_seconds':600,'reclaim_archived_build_cache':True}
            p.write_text(json.dumps(value))
            with patch.object(self.api,'ROOT',root):
                actual,_=self.api.load_policy(p)
                self.assertEqual(actual,value)


if __name__ == '__main__':
    unittest.main()
