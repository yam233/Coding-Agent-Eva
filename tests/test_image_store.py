"""任何移除前，冷存储归档都必须保留完整 OCI 身份标识。"""
import hashlib
import importlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import subprocess
import sys
import time
import shutil
import unittest
from unittest.mock import patch


def desc(data, kind):
    return {'mediaType': kind, 'digest': 'sha256:' + hashlib.sha256(data).hexdigest(), 'size': len(data)}


def fixture():
    blobs = {}
    def add(value, kind):
        raw = json.dumps(value, separators=(',', ':')).encode() if isinstance(value, dict) else value
        d = desc(raw, kind); blobs[d['digest'][7:]] = raw
        return d
    cfg = add({'architecture': 'amd64', 'os': 'linux', 'rootfs': {'type': 'layers', 'diff_ids': ['sha256:'+'1'*64]},
               'config': {'Labels': {'recipe': 'fixed'}}}, 'application/vnd.oci.image.config.v1+json')
    layer = add(b'compressed layer fixture', 'application/vnd.oci.image.layer.v1.tar+gzip')
    image = add({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                 'config': cfg, 'layers': [layer]}, 'application/vnd.oci.image.manifest.v1+json')
    att_cfg = add({'architecture': 'unknown', 'os': 'unknown', 'rootfs': {'type': 'layers', 'diff_ids': []}},
                  'application/vnd.oci.image.config.v1+json')
    att = add({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json', 'config': att_cfg,
               'layers': [add(b'{"attestation":true}', 'application/vnd.in-toto+json')]},
              'application/vnd.oci.image.manifest.v1+json')
    root = add({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json',
                'manifests': [dict(image, platform={'os': 'linux', 'architecture': 'amd64'}),
                              dict(att, platform={'os': 'unknown', 'architecture': 'unknown'})]},
               'application/vnd.oci.image.index.v1+json')
    idx = {'schemaVersion': 2, 'manifests': [dict(root, annotations={'io.containerd.image.name': 'docker.io/coding-agent-eval/test:v1',
                                                                 'org.opencontainers.image.ref.name': 'v1'})]}
    inspect = {'Id': root['digest'], 'Descriptor': root, 'Architecture': 'amd64', 'Os': 'linux',
               'RootFS': {'Type': 'layers', 'Layers': ['sha256:'+'1'*64]}, 'Config': {'Labels': {'recipe': 'fixed'}}}
    return blobs, idx, inspect


def make_tar(blobs, idx, extras=()):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as tar:
        for name, raw in [(f'blobs/sha256/{key}', value) for key, value in blobs.items()] + [
            ('index.json', json.dumps(idx).encode()), ('oci-layout', b'{"imageLayoutVersion":"1.0.0"}'),
            ('manifest.json', b'[]')]:
            item = tarfile.TarInfo(name); item.size = len(raw); tar.addfile(item, io.BytesIO(raw))
        for item, raw in extras:
            tar.addfile(item, io.BytesIO(raw) if raw is not None else None)
    stream.seek(0)
    return stream


class ImageStoreTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.runtime.image_store'), '缺少冷存储归档实现')
        self.api = importlib.import_module('harness.runtime.image_store')
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve(); self.store = self.root/'store'; self.output = self.root/'out'
        self.output.mkdir(); self.ref = 'coding-agent-eval/test:v1'

    def test_complete_index_and_attestation_are_preserved_and_verified(self):
        blobs, idx, inspect = fixture()
        record = self.api._ingest_export(make_tar(blobs, idx), self.ref, inspect, self.store, self.api.Budget(10))
        self.assertEqual(record['identity']['Id'], inspect['Id'])
        self.assertEqual(len(record['blobs']), len(blobs))
        self.assertEqual(record['index'], idx)
        self.assertEqual(self.api.verify_archive(self.ref, self.store)['status'], 'verified')

    def test_config_hash_must_agree_before_publishing(self):
        blobs,idx,inspect=fixture();inspect['Config']['Labels']['recipe']='different'
        with self.assertRaisesRegex(ValueError,'配置'):
            self.api._ingest_export(make_tar(blobs,idx),self.ref,inspect,self.store,self.api.Budget(10))
        self.assertFalse(self.api.record_path(self.ref,self.store).exists())

    def test_pinned_export_without_name_is_bound_for_offline_restore(self):
        blobs,idx,inspect=fixture();idx['manifests'][0].pop('annotations')
        ref='docker.io/coding-agent-eval/test:v1@'+inspect['Id']
        record=self.api._ingest_export(make_tar(blobs,idx),ref,inspect,self.store,self.api.Budget(10))
        self.assertEqual(record['index']['manifests'][0]['annotations']['io.containerd.image.name'],
                         'docker.io/coding-agent-eval/test:v1')

    def test_record_cannot_redirect_import_to_a_foreign_reference(self):
        blobs,idx,inspect=fixture()
        self.api._ingest_export(make_tar(blobs,idx),self.ref,inspect,self.store,self.api.Budget(10))
        path=self.api.record_path(self.ref,self.store);r=json.loads(path.read_text())
        r['index']['manifests'][0]['annotations']['io.containerd.image.name']='docker.io/foreign/image:v1'
        path.write_text(json.dumps(r))
        with self.assertRaisesRegex(ValueError,'引用'):self.api.verify_archive(self.ref,self.store)

    def test_stalled_export_is_cancelled_without_ready_record(self):
        _,_,inspect=fixture();children=[];real_popen=subprocess.Popen
        def child(*args,**kwargs):
            p=real_popen([sys.executable,'-c',"import sys,time;sys.stdout.buffer.write(b'x'*128);sys.stdout.flush();time.sleep(30)"],**kwargs)
            children.append(p);return p
        started=time.monotonic()
        with patch.object(self.api,'inspect_image',return_value=inspect),patch.object(self.api.subprocess,'Popen',side_effect=child):
            with self.assertRaises(TimeoutError):self.api.archive_image(self.ref,self.store,self.output,timeout=.2)
        self.assertLess(time.monotonic()-started,3)
        self.assertIsNotNone(children[0].poll())
        self.assertFalse(self.api.record_path(self.ref,self.store).exists())

    def test_archive_capacity_guard_preserves_reserve_and_no_partial_record(self):
        blobs,idx,inspect=fixture();usage=shutil.disk_usage(self.root)
        with patch.object(self.api.shutil,'disk_usage',return_value=type(usage)(usage.total,usage.used,1024)):
            with self.assertRaises(OSError):
                self.api._ingest_export(make_tar(blobs,idx),self.ref,inspect,self.store,self.api.Budget(10),min_free_bytes=1024)
        self.assertFalse(self.api.record_path(self.ref,self.store).exists())
        self.assertEqual(list((self.store/'blobs/sha256').glob('*.part')),[])

    def test_corrupted_config_identity_in_record_prevents_verification(self):
        blobs,idx,inspect=fixture();self.api._ingest_export(make_tar(blobs,idx),self.ref,inspect,self.store,self.api.Budget(10))
        path=self.api.record_path(self.ref,self.store);record=json.loads(path.read_text())
        record['identity']['config_sha256']='f'*64;path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError,'配置'):self.api.verify_archive(self.ref,self.store)

    def test_alternative_reference_annotation_cannot_redirect_import(self):
        blobs,idx,inspect=fixture();self.api._ingest_export(make_tar(blobs,idx),self.ref,inspect,self.store,self.api.Budget(10))
        path=self.api.record_path(self.ref,self.store);record=json.loads(path.read_text())
        record['index']['manifests'][0]['annotations']['org.opencontainers.image.ref.name']='foreign/image:latest'
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError,'引用'):self.api.verify_archive(self.ref,self.store)

    def test_record_descriptor_metadata_and_rootfs_type_are_bound(self):
        for field in ('descriptor','rootfs'):
            with self.subTest(field=field):
                blobs,idx,inspect=fixture()
                reference=self.ref+field
                idx['manifests'][0]['annotations']['io.containerd.image.name']='docker.io/'+reference
                idx['manifests'][0]['annotations']['org.opencontainers.image.ref.name']='v1'+field
                self.api._ingest_export(make_tar(blobs,idx),reference,inspect,self.store,self.api.Budget(10))
                path=self.api.record_path(reference,self.store);record=json.loads(path.read_text())
                if field=='descriptor':record['identity']['Descriptor']['size']+=1
                else:record['identity']['RootFS']['Type']='foreign'
                path.write_text(json.dumps(record))
                with self.assertRaises(ValueError):self.api.verify_archive(reference,self.store)

    def test_original_descriptor_cannot_introduce_foreign_import_name(self):
        blobs,idx,image=fixture();self.api._ingest_export(make_tar(blobs,idx),self.ref,image,self.store,self.api.Budget(10))
        path=self.api.record_path(self.ref,self.store);record=json.loads(path.read_text())
        record['identity']['Descriptor']['annotations']={'org.opencontainers.image.ref.name':'foreign/image:latest'}
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError,'引用'):self.api.verify_archive(self.ref,self.store)

    def test_complete_local_graph_archives_without_reexport(self):
        blobs,idx,image=fixture();directory=self.store/'blobs/sha256';directory.mkdir(parents=True)
        for key,value in blobs.items():(directory/key).write_bytes(value)
        with patch.object(self.api,'inspect_image',return_value=image),patch.object(self.api.subprocess,'Popen',side_effect=AssertionError('非预期的 Docker 导出')):
            result=self.api.archive_image(self.ref,self.store,self.output)
        self.assertEqual(result['identity']['Id'],image['Id'])
        self.assertEqual(result['archive_mode'],'verified_local_graph')
        self.assertEqual(len(result['blobs']),len(blobs))
        self.assertEqual(self.api.verify_archive(self.ref,self.store)['status'],'verified')

    def test_missing_root_can_be_seeded_with_exact_pinned_manifest(self):
        blobs,idx,image=fixture();directory=self.store/'blobs/sha256';directory.mkdir(parents=True)
        root_key=image['Id'][7:]
        for key,value in blobs.items():
            if key!=root_key:(directory/key).write_bytes(value)
        with patch.object(self.api,'inspect_image',return_value=image),patch.object(self.api.subprocess,'Popen',side_effect=AssertionError('非预期的 Docker 导出')):
            result=self.api.archive_image(self.ref,self.store,self.output,root_manifest_bytes=blobs[root_key].decode())
        self.assertEqual(result['archive_mode'],'verified_local_graph')
        self.assertEqual((directory/root_key).read_bytes(),blobs[root_key])
        self.assertEqual(result['new_blob_bytes'],len(blobs[root_key]))

    def test_pinned_manifest_digest_mismatch_never_publishes(self):
        _,_,image=fixture()
        with patch.object(self.api,'inspect_image',return_value=image),patch.object(self.api.subprocess,'Popen',side_effect=AssertionError('非预期的 Docker 导出')):
            with self.assertRaisesRegex(ValueError,'摘要'):
                self.api.archive_image(self.ref,self.store,self.output,root_manifest_bytes=b'wrong manifest')
        self.assertFalse(self.api.record_path(self.ref,self.store).exists())

    def test_corrupt_existing_local_blob_does_not_fall_back_to_export(self):
        blobs,idx,image=fixture();directory=self.store/'blobs/sha256';directory.mkdir(parents=True)
        for key,value in blobs.items():(directory/key).write_bytes(value)
        root=directory/image['Id'][7:];root.write_bytes(b'corrupt')
        with patch.object(self.api,'inspect_image',return_value=image),patch.object(self.api.subprocess,'Popen',side_effect=AssertionError('非预期的 Docker 导出')):
            with self.assertRaisesRegex(ValueError,'摘要'):
                self.api.archive_image(self.ref,self.store,self.output)
        self.assertEqual(root.read_bytes(),b'corrupt')
        self.assertFalse(self.api.record_path(self.ref,self.store).exists())

    def test_missing_graph_content_falls_back_to_bounded_export(self):
        blobs,idx,image=fixture();directory=self.store/'blobs/sha256';directory.mkdir(parents=True)
        # 仅含根节点的缓存是不完整而非损坏；导出可以补齐缺失内容。
        (directory/image['Id'][7:]).write_bytes(blobs[image['Id'][7:]])
        archive=self.root/'fixture.tar';archive.write_bytes(make_tar(blobs,idx).getvalue())
        real_popen=subprocess.Popen
        def exporter(*args,**kwargs):
            return real_popen([sys.executable,'-c','import pathlib,sys;sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())',str(archive)],**kwargs)
        with patch.object(self.api,'inspect_image',return_value=image),patch.object(self.api.subprocess,'Popen',side_effect=exporter):
            result=self.api.archive_image(self.ref,self.store,self.output)
        self.assertEqual(result['archive_mode'],'docker_export')
        self.assertEqual(self.api.verify_archive(self.ref,self.store)['status'],'verified')

    def test_corrupt_blob_does_not_publish_record(self):
        blobs, idx, inspect = fixture(); key = next(iter(blobs)); blobs[key] += b'bad'
        with self.assertRaisesRegex(ValueError, '摘要'):
            self.api._ingest_export(make_tar(blobs, idx), self.ref, inspect, self.store, self.api.Budget(10))
        self.assertFalse(self.api.record_path(self.ref, self.store).exists())

    def test_missing_attestation_prevents_complete_archive(self):
        blobs, idx, inspect = fixture(); del blobs[next(k for k,v in blobs.items() if b'attestation' in v)]
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.api._ingest_export(make_tar(blobs, idx), self.ref, inspect, self.store, self.api.Budget(10))
        self.assertFalse(self.api.record_path(self.ref, self.store).exists())

    def test_different_root_identity_is_rejected(self):
        blobs, idx, inspect = fixture(); inspect['Id'] = 'sha256:'+'f'*64
        with self.assertRaisesRegex(ValueError, '身份标识'):
            self.api._ingest_export(make_tar(blobs, idx), self.ref, inspect, self.store, self.api.Budget(10))

    def test_archive_traversal_and_symlink_members_are_rejected(self):
        for name, kind in [('../outside', tarfile.REGTYPE), ('blobs/sha256/'+'f'*64, tarfile.SYMTYPE)]:
            with self.subTest(name=name):
                blobs, idx, inspect = fixture(); entry=tarfile.TarInfo(name);entry.type=kind;entry.linkname='/tmp/foreign'
                with self.assertRaisesRegex(ValueError, '成员'):
                    self.api._ingest_export(make_tar(blobs, idx, [(entry,None)]), self.ref, inspect, self.store, self.api.Budget(10))
        self.assertFalse((self.root/'outside').exists())

    def test_existing_symlink_blob_is_never_followed(self):
        blobs, idx, inspect = fixture(); key=next(iter(blobs)); directory=self.store/'blobs/sha256';directory.mkdir(parents=True)
        source=self.root/'outside';source.write_bytes(blobs[key]);(directory/key).symlink_to(source)
        with self.assertRaisesRegex(ValueError, '符号链接'):
            self.api._ingest_export(make_tar(blobs,idx),self.ref,inspect,self.store,self.api.Budget(10))

    def test_existing_verified_content_is_not_rewritten(self):
        blobs, idx, inspect = fixture()
        self.api._ingest_export(make_tar(blobs,idx),self.ref,inspect,self.store,self.api.Budget(10))
        stats={p.name:(p.stat().st_ino,p.stat().st_mtime_ns) for p in (self.store/'blobs/sha256').iterdir()}
        self.api._ingest_export(make_tar(blobs,idx),self.ref,inspect,self.store,self.api.Budget(10))
        self.assertEqual(stats,{p.name:(p.stat().st_ino,p.stat().st_mtime_ns) for p in (self.store/'blobs/sha256').iterdir()})

    def test_verify_rechecks_blob_corruption_and_record_reference(self):
        blobs,idx,inspect=fixture();self.api._ingest_export(make_tar(blobs,idx),self.ref,inspect,self.store,self.api.Budget(10))
        path=self.store/'blobs/sha256'/next(iter(blobs));path.write_bytes(b'bad')
        with self.assertRaises(ValueError):self.api.verify_archive(self.ref,self.store)

    def test_restore_preserves_original_descriptor_then_binds_untagged_id(self):
        blobs,idx,image=fixture()
        self.api._ingest_export(make_tar(blobs,idx),self.ref,image,self.store,self.api.Budget(10))
        state={'loaded':False,'tagged':False};loaded={};commands=[]
        def inspection(reference,budget):
            if state['loaded'] and reference==image['Id']:return image
            if state['tagged'] and reference in (self.ref,'docker.io/'+self.ref):return image
            return None
        def importing(members,args,budget,log,audit):
            loaded['index']=json.loads(next(path for path,name in members if name=='index.json').read_text())
            state['loaded']=True
        def command(args,budget,log):
            commands.append(args)
            if args==['docker','image','tag',image['Id'],'docker.io/'+self.ref]:state['tagged']=True
            return subprocess.CompletedProcess(args,0)
        with patch.object(self.api,'inspect_image',side_effect=inspection),patch.object(self.api,'stream_archive',side_effect=importing),patch.object(self.api,'run_command',side_effect=command,create=True):
            result=self.api.restore_image(self.ref,self.store,self.output)
        self.assertEqual(result['status'],'restored')
        self.assertEqual(loaded['index']['manifests'],[image['Descriptor']])
        self.assertEqual(commands,[['docker','image','tag',image['Id'],'docker.io/'+self.ref]])

    def test_restore_preserves_original_named_descriptor_annotations(self):
        blobs,idx,image=fixture();image['Descriptor']['annotations']={'org.opencontainers.image.ref.name':'docker.io/'+self.ref}
        self.api._ingest_export(make_tar(blobs,idx),self.ref,image,self.store,self.api.Budget(10))
        state={'loaded':False};loaded={}
        def inspection(reference,budget):return image if state['loaded'] else None
        def importing(members,args,budget,log,audit):
            loaded['index']=json.loads(next(path for path,name in members if name=='index.json').read_text())
            state['loaded']=True
        with patch.object(self.api,'inspect_image',side_effect=inspection),patch.object(self.api,'stream_archive',side_effect=importing),patch.object(self.api,'run_command',create=True) as command:
            result=self.api.restore_image(self.ref,self.store,self.output)
        self.assertEqual(result['status'],'restored')
        self.assertEqual(loaded['index']['manifests'],[image['Descriptor']])
        command.assert_not_called()

    def test_restore_refuses_foreign_tag_appearing_during_import(self):
        blobs,idx,image=fixture();self.api._ingest_export(make_tar(blobs,idx),self.ref,image,self.store,self.api.Budget(10))
        state={'loaded':False};foreign=dict(image,Id='sha256:'+'f'*64)
        foreign['Descriptor']=dict(image['Descriptor'],digest=foreign['Id'])
        def inspection(reference,budget):
            if not state['loaded']:return None
            return image if reference==image['Id'] else foreign
        def importing(*args):state['loaded']=True
        with patch.object(self.api,'inspect_image',side_effect=inspection),patch.object(self.api,'stream_archive',side_effect=importing),patch.object(self.api,'run_command',create=True) as command:
            with self.assertRaisesRegex(ValueError,'身份标识'):self.api.restore_image(self.ref,self.store,self.output)
        command.assert_not_called()

    def test_restore_refuses_identity_change_after_load(self):
        blobs,idx,inspect=fixture();self.api._ingest_export(make_tar(blobs,idx),self.ref,inspect,self.store,self.api.Budget(10))
        changed=dict(inspect,Id='sha256:'+'f'*64)
        with patch.object(self.api,'inspect_image',side_effect=[None,None,changed]),patch.object(self.api,'stream_archive'):
            with self.assertRaisesRegex(ValueError,'身份标识'):self.api.restore_image(self.ref,self.store,self.output)

    def test_truncated_export_cannot_be_published(self):
        blobs,idx,inspect=fixture();raw=make_tar(blobs,idx).getvalue()
        with self.assertRaises((ValueError,tarfile.ReadError)):
            self.api._ingest_export(io.BytesIO(raw[:1000]),self.ref,inspect,self.store,self.api.Budget(10))
        self.assertFalse(self.api.record_path(self.ref,self.store).exists())


if __name__ == '__main__':unittest.main()
