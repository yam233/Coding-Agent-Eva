"""回收仅作用于经独立判定符合条件且空闲的缓存链。"""
from copy import deepcopy
import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from harness.runtime import image_store
from tests.test_image_store import fixture, make_tar


class ReclaimTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.runtime.build_cache_reclaim'))
        self.api = importlib.import_module('harness.runtime.build_cache_reclaim')
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve(); self.store = self.root/'.cache/harness-images'
        self.key = 'example__project-1'; self.tag = 'coding-agent-eval/gold30-example-project-1:v1'
        blobs, index, agent = fixture()
        official_descriptor = json.loads(blobs[agent['Id'][7:]])['manifests'][0]
        official_descriptor = {k: official_descriptor[k] for k in ('digest', 'size', 'mediaType')}
        official = dict(agent, Id=official_descriptor['digest'], Descriptor=official_descriptor)
        repo = 'swebench/sweb.eval.x86_64.example_1776_project-1'
        self.pin = 'docker.io/'+repo+':latest@'+official['Id']
        for ref, desc, inspected in [(self.pin, official_descriptor, official), (self.tag, agent['Descriptor'], agent)]:
            idx = {'schemaVersion': 2, 'manifests': [dict(desc, annotations={
                'io.containerd.image.name': 'docker.io/'+ref.removeprefix('docker.io/').split('@')[0],
                'org.opencontainers.image.ref.name': ref.split('@')[0].rsplit(':',1)[-1]})]}
            image_store._ingest_export(make_tar(blobs, idx), ref, inspected, self.store, image_store.Budget(10))
        self.record = {'instance_id': self.key, 'pinned_ref': self.pin,
                       'tag_ref': 'docker.io/'+repo+':latest',
                       'amd64_manifest': official_descriptor,
                       'image_config': {'rootfs_diff_ids': official['RootFS']['Layers']}}
        self.ids = ['a'*25, 'b'*25]; self.parent = 'c'*25; self.build = 'f'*25
        self.case = self.root/'outputs/experiment/cases'/self.key; self.case.mkdir(parents=True)
        self.images_path = self.case/'images.json'
        self.images = {'pinned_ref':self.pin, 'agent':agent, 'official':official,
                       'created_cache_ids':self.ids}
        self.images_path.write_text(json.dumps(self.images))
        uri = 'pkg:docker/'+repo+'@latest?digest='+official['Id']+'&platform=linux%2Famd64'
        self.metadata = {'buildx.build.ref':'desktop-linux/desktop-linux/'+self.build,
            'containerimage.digest':agent['Id'], 'containerimage.descriptor':agent['Descriptor'],
            'image.name':self.tag, 'buildx.build.provenance':{'materials':[
                {'uri':uri, 'digest':{'sha256':official['Id'][7:]}}]}}
        (self.case/'image-build-metadata.json').write_text(json.dumps(self.metadata))
        self.history = {'Ref':self.build, 'Context':'docker/swebench-agent',
            'Dockerfile':'docker/swebench-agent/Dockerfile', 'Platform':['linux/amd64'],
            'Status':'completed', 'StartedAt':'2026-12-02T03:00:00Z',
            'CompletedAt':'2026-12-02T03:01:00Z',
            'Materials':[{'URI':uri,'Digests':[official['Id']]}],
            'Attachments':[{'Digest':agent['Id'],'Type':'application/vnd.oci.image.index.v1+json'}]}
        self.listing = [{'ref':'desktop-linux/desktop-linux/'+self.build,
            'created_at':self.history['StartedAt'], 'completed_at':self.history['CompletedAt'],
            'status':'Completed'}]
        common = {'CreatedAt':'2026-12-02 03:00:30 +0000 UTC','Mutable':False,
                  'Reclaimable':True,'UsageCount':1,'Type':'regular','Shared':False,'Size':'1MB'}
        self.rows = [dict(common, ID=self.ids[0], Parents=[self.parent]),
                     dict(common, ID=self.ids[1], Parents=[self.ids[0]]),
                     dict(common, ID=self.parent, Parents=None, UsageCount=8, Shared=True)]
        self.calls = []; self.pruned = []; self.live_images = set(); self.fail_prune = None
        self.after_prune = None; self.output = self.root/'outputs/reclaim'
        self.root_patch = patch.object(self.api, 'ROOT', self.root); self.root_patch.start()
        self.addCleanup(self.root_patch.stop)
        self.real_runner = self.api.run_command
        self.docker_patch = patch.object(self.api, 'run_command', side_effect=self.fake_docker)
        self.docker_patch.start(); self.addCleanup(self.docker_patch.stop)

    def fake_docker(self, args, budget, *positional, **kwargs):
        self.calls.append(args)
        prefix = args[:4]
        if prefix == ['docker','buildx','du','--format']:
            stdout = '\n'.join(json.dumps(row) for row in self.rows)
        elif prefix == ['docker','buildx','history','ls']:
            self.assertEqual(args, ['docker','buildx','history','ls','--no-trunc','--format','json'])
            stdout = '\n'.join(json.dumps(row) for row in self.listing)
        elif prefix == ['docker','buildx','history','inspect']:
            stdout = json.dumps(self.history)
        elif args[:3] == ['docker','image','inspect']:
            if args[3] not in self.live_images:
                return subprocess.CompletedProcess(args, 1, '', 'No such image')
            stdout = json.dumps([{'Id':args[3]}])
        elif args[:3] == ['docker','buildx','prune']:
            key = args[5].removeprefix('id=')
            self.assertEqual(args, ['docker','buildx','prune','--force','--filter','id='+key,
                '--filter','immutable=""','--filter','private=""',
                '--filter','type=regular'])
            if self.fail_prune == key:
                raise TimeoutError('Docker prune interrupted')
            self.rows = [row for row in self.rows if row['ID'] != key]
            self.pruned.append(key)
            if self.after_prune:
                self.after_prune(key)
            stdout = 'Total: 1MB\n'
        else:
            raise AssertionError('非预期的 Docker 命令：'+str(args))
        return subprocess.CompletedProcess(args, 0, stdout, '')

    def run_reclaim(self):
        return self.api.reclaim_owned_build_cache(self.record,self.images_path,self.store,self.output,timeout=10)

    def test_exact_leaf_first_reclamation_preserves_parent_and_cold_blobs(self):
        before = sorted(p.name for p in (self.store/'blobs/sha256').iterdir())
        result = self.run_reclaim()
        self.assertEqual(result['status'],'reclaimed')
        self.assertEqual(result['removed_ids'],list(reversed(self.ids)))
        self.assertTrue(Path(result['audit_path']).is_file())
        self.assertEqual(result['pruned_ids'],list(reversed(self.ids)))
        self.assertEqual(self.pruned,list(reversed(self.ids)))
        self.assertEqual([r['ID'] for r in self.rows],[self.parent])
        self.assertEqual(sorted(p.name for p in (self.store/'blobs/sha256').iterdir()),before)
        self.assertEqual(result['ownership'],'inferred')

    def test_shared_cache_or_live_image_is_protected(self):
        self.rows[0]['Shared']=True
        self.assertEqual(self.run_reclaim()['status'],'protected')
        self.assertEqual(self.pruned,[])
        self.rows[0]['Shared']=False
        self.live_images.add(self.images['agent']['Id'])
        self.assertEqual(self.run_reclaim()['status'],'protected')
        self.assertEqual(self.pruned,[])

    def test_corrupt_cold_archive_never_triggers_prune(self):
        p=next((self.store/'blobs/sha256').iterdir());p.write_bytes(b'corrupt')
        self.assertEqual(self.run_reclaim()['status'],'protected')
        self.assertEqual(self.pruned,[])

    def test_other_case_reference_prevents_prune(self):
        p=self.root/'outputs/other/cases/other__project-2/images.json';p.parent.mkdir(parents=True)
        p.write_text(json.dumps({'created_cache_ids':[self.ids[0]]}))
        self.assertEqual(self.run_reclaim()['status'],'protected')
        self.assertEqual(self.pruned,[])

    def test_unrecorded_missing_cache_is_protected(self):
        self.rows=self.rows[1:]
        with patch.object(self.api,'verify_archive',wraps=self.api.verify_archive) as verify:
            result=self.run_reclaim()
        verify.assert_not_called()
        self.assertEqual(result['status'],'protected')
        self.assertEqual(self.pruned,[])

    def test_all_recorded_cache_absent_skips_archive_hashing(self):
        self.rows=[row for row in self.rows if row['ID'] not in self.ids]
        with patch.object(self.api,'verify_archive',wraps=self.api.verify_archive) as verify:
            result=self.run_reclaim()
        verify.assert_not_called()
        self.assertEqual(result['status'],'protected')
        self.assertEqual(result['reason'],'recorded_cache_missing')
        self.assertEqual(result['removed_ids'],[])
        self.assertEqual(self.pruned,[])
        self.assertEqual(self.calls,[['docker','buildx','du','--format','json']])

    def test_preflight_inventory_does_not_replace_before_prune_revalidation(self):
        def changing_docker(args,*positional,**kwargs):
            result=self.fake_docker(args,*positional,**kwargs)
            if args[:4]==['docker','buildx','history','inspect']:
                self.rows.append(dict(self.rows[0],ID='h'*25,Parents=[self.ids[0]]))
            return result
        with patch.object(self.api,'run_command',side_effect=changing_docker):
            result=self.run_reclaim()
        self.assertEqual(result['status'],'protected')
        self.assertEqual(result['reason'],'cache_state_changed_before_prune')
        self.assertEqual(self.pruned,[])

    def test_overlap_or_unavailable_history_is_protected(self):
        self.listing.append(dict(self.listing[0],ref='desktop-linux/desktop-linux/'+'g'*25))
        self.assertEqual(self.run_reclaim()['status'],'protected')
        self.assertEqual(self.pruned,[])

    def test_new_external_child_after_first_removal_stops_remaining_mutations(self):
        def add_child(key):
            self.rows.append(dict(self.rows[0],ID='h'*25,Parents=[self.ids[0]]))
        self.after_prune=add_child
        with self.assertRaises(RuntimeError):self.run_reclaim()
        self.assertEqual(self.pruned,[self.ids[1]])
        audit=json.loads(next(self.output.glob('cache-reclaim-*.json')).read_text())
        self.assertEqual(audit['status'],'failed')
        self.assertEqual(audit['pruned_ids'],[self.ids[1]])

    def test_resume_only_replays_confirmed_pruned_prefix(self):
        self.fail_prune=self.ids[0]
        with self.assertRaises(TimeoutError):self.run_reclaim()
        self.assertEqual(self.pruned,[self.ids[1]])
        self.fail_prune=None
        # 对结果未经确认的 prune 尝试先进行调查；证据不足时拒绝继续。
        with self.assertRaises(RuntimeError):self.run_reclaim()
        self.assertEqual(self.pruned,[self.ids[1]])

    def test_completed_audit_is_idempotent(self):
        self.run_reclaim(); result=self.run_reclaim()
        self.assertEqual(result['status'],'nothing_to_reclaim')
        self.assertEqual(result['removed_ids'],[])
        self.assertEqual(self.pruned,list(reversed(self.ids)))

    def test_confirmed_prefix_resumes_after_nonmutational_failure_is_resolved(self):
        def add_child(key):
            self.rows.append(dict(self.rows[0],ID='h'*25,Parents=[self.ids[0]]))
        self.after_prune=add_child
        with self.assertRaises(RuntimeError):self.run_reclaim()
        self.rows=[row for row in self.rows if row['ID']!='h'*25]
        self.after_prune=None
        result=self.run_reclaim()
        self.assertEqual(result['status'],'reclaimed')
        self.assertEqual(result['removed_ids'],[self.ids[0]])
        self.assertEqual(self.pruned,list(reversed(self.ids)))

    def test_empty_recorded_ids_skips_before_any_docker_query(self):
        self.images['created_cache_ids']=[]
        self.images_path.write_text(json.dumps(self.images))
        result=self.run_reclaim()
        self.assertEqual(result['status'],'protected')
        self.assertEqual(result['removed_ids'],[])
        self.assertEqual(self.calls,[])

    def test_can_borrow_existing_parent_deadline(self):
        from harness.runtime.prepare_images import wall_deadline,Budget
        with wall_deadline(Budget(15)):
            result=self.run_reclaim()
        self.assertEqual(result['status'],'reclaimed')

    def test_parent_deadline_is_propagated_before_any_mutation(self):
        from harness.runtime.prepare_images import wall_deadline,Budget,PreparationTimeout
        def stall(*args,**kwargs):time.sleep(.5)
        with patch.object(self.api,'run_command',side_effect=stall):
            with self.assertRaises(PreparationTimeout),wall_deadline(Budget(.1)):
                self.run_reclaim()
        self.assertEqual(self.pruned,[])

    def test_cli_timeout_reaps_its_grandchild_process_group(self):
        from harness.runtime.prepare_images import Budget
        pidfile=self.root/'grandchild.pid'
        program=("import subprocess,sys,time,signal,pathlib\n"
            "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\n"
            "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
            "def stop(*args):\n child.terminate();child.wait();sys.exit(0)\n"
            "signal.signal(signal.SIGTERM,stop)\ntime.sleep(60)\n")
        try:
            with self.assertRaises(subprocess.TimeoutExpired) as raised:
                self.real_runner([sys.executable,'-c',program,str(pidfile)],Budget(.4),capture=True)
            self.assertTrue(raised.exception.owned_process_cleanup['group_absent'])
            child=int(pidfile.read_text())
            with self.assertRaises(ProcessLookupError):os.kill(child,0)
        finally:
            if pidfile.exists():
                try:os.kill(int(pidfile.read_text()),9)
                except ProcessLookupError:pass


if __name__=='__main__':unittest.main()
