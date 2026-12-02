"""准入估计统计并校验实际镜像层字节，不依赖 gzip 尾部信息。"""

import copy
import gzip
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


def sha(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def descriptor(data, media_type=None):
    result = {'digest': sha(data), 'size': len(data)}
    if media_type:
        result['mediaType'] = media_type
    return result


def fixture(root, payloads, *, concatenated=False, raw=False):
    layers, diffs = [], []
    for content in payloads:
        if raw:
            blob = content
            media = 'application/vnd.oci.image.layer.v1.tar'
        elif concatenated:
            split = len(content) // 2
            blob = gzip.compress(content[:split], mtime=0) + gzip.compress(content[split:], mtime=0)
            media = 'application/vnd.oci.image.layer.v1.tar+gzip'
        else:
            blob = gzip.compress(content, mtime=0)
            media = 'application/vnd.oci.image.layer.v1.tar+gzip'
        item = descriptor(blob, media)
        (root / item['digest'][7:]).write_bytes(blob)
        layers.append(item)
        diffs.append(sha(content))
    config = json.dumps({'architecture': 'amd64', 'os': 'linux',
                         'rootfs': {'type': 'layers', 'diff_ids': diffs}}).encode()
    config_desc = descriptor(config)
    (root / config_desc['digest'][7:]).write_bytes(config)
    raw_manifest = json.dumps({'schemaVersion': 2,
                              'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                              'config': config_desc, 'layers': layers})
    return {'instance_id': 'test__repo-1', 'layers': layers,
            'amd64_manifest': dict(descriptor(raw_manifest.encode()), raw_json=raw_manifest),
            'image_config': dict(config_desc, architecture='amd64', os='linux', rootfs_diff_ids=diffs)}


class ImageBudgetTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('harness.runtime.image_budget'))
        self.api = importlib.import_module('harness.runtime.image_budget')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def estimate(self, record, installed=(), reserve=100, workspace=40, **kwargs):
        return self.api.estimate_required_bytes(record, [self.root], installed,
                                               reserve, workspace, **kwargs)

    def test_missing_bytes_include_compressed_expanded_overhead_and_reserve(self):
        record = fixture(self.root, [b'a' * 100, b'b' * 201])
        result = self.estimate(record)
        compressed = sum(x['size'] for x in record['layers'])
        self.assertEqual(result['missing_compressed_bytes'], compressed)
        self.assertEqual(result['missing_uncompressed_bytes'], 301)
        self.assertEqual(result['uncompressed_overhead_bytes'], 61)
        metadata = record['image_config']['size'] + record['amd64_manifest']['size']
        self.assertEqual(result['import_bytes'], compressed + 301 + 61 + metadata)
        self.assertEqual(result['required_free_bytes'], compressed + 301 + 61 + metadata + 140)
        self.assertEqual(result['missing_layer_count'], 2)

    def test_shared_layers_are_deduplicated_and_installed_layers_not_readmitted(self):
        record = fixture(self.root, [b'a' * 100, b'a' * 100, b'b' * 201])
        result = self.estimate(record, [sha(b'a' * 100)])
        self.assertEqual(result['unique_layer_count'], 2)
        self.assertEqual(result['missing_layer_count'], 2)
        self.assertEqual(result['missing_uncompressed_layer_count'], 2)
        self.assertEqual(result['missing_uncompressed_bytes'], 301)
        self.assertEqual(result['missing_compressed_bytes'], record['layers'][0]['size'] + record['layers'][2]['size'])
        self.assertEqual(len(result['layers']), 2)

    def test_only_explicitly_installed_compressed_digests_reduce_compressed_budget(self):
        record = fixture(self.root, [b'a' * 100, b'b' * 201])
        result = self.estimate(record, [sha(b'a' * 100)],
                               installed_blob_digests=[record['layers'][0]['digest']])
        self.assertEqual(result['missing_layer_count'], 1)
        self.assertEqual(result['missing_compressed_bytes'], record['layers'][1]['size'])
        self.assertEqual(result['missing_uncompressed_bytes'], 201)

    def test_concatenated_gzip_members_count_whole_payload_not_last_isize(self):
        record = fixture(self.root, [b'x' * 4097], concatenated=True)
        result = self.estimate(record)
        self.assertEqual(result['missing_uncompressed_bytes'], 4097)
        self.assertEqual(result['layers'][0]['diff_id'], sha(b'x' * 4097))

    def test_uncompressed_oci_layer_supported(self):
        record = fixture(self.root, [b'tar bytes' * 300], raw=True)
        result = self.estimate(record)
        self.assertEqual(result['missing_uncompressed_bytes'], 2700)
        self.assertEqual(result['missing_compressed_bytes'], 2700)

    def test_same_diff_id_under_different_parents_counts_two_expanded_snapshots(self):
        record = fixture(self.root, [b'a' * 100])
        first = record['layers'][0]
        blob = gzip.compress(b'a' * 100, mtime=123)
        other = descriptor(blob, first['mediaType'])
        (self.root / other['digest'][7:]).write_bytes(blob)
        config = json.dumps({'architecture': 'amd64', 'os': 'linux',
                             'rootfs': {'type': 'layers', 'diff_ids': [sha(b'a' * 100)] * 2}}).encode()
        config_desc = descriptor(config)
        (self.root / config_desc['digest'][7:]).write_bytes(config)
        manifest = json.dumps({'schemaVersion': 2, 'config': config_desc, 'layers': [first, other]})
        record.update(layers=[first, other], amd64_manifest=dict(descriptor(manifest.encode()), raw_json=manifest),
                      image_config=dict(config_desc, architecture='amd64', os='linux', rootfs_diff_ids=[sha(b'a' * 100)] * 2))
        result = self.estimate(record)
        self.assertEqual(result['missing_uncompressed_bytes'], 200)
        self.assertEqual(result['missing_uncompressed_layer_count'], 2)
        self.assertEqual(result['missing_compressed_bytes'], first['size'] + other['size'])

    def test_same_compressed_blob_twice_counts_both_expanded_chain_occurrences(self):
        record = fixture(self.root, [b'a' * 100, b'a' * 100])
        result = self.estimate(record)
        self.assertEqual(result['missing_compressed_bytes'], record['layers'][0]['size'])
        self.assertEqual(result['missing_uncompressed_bytes'], 200)
        self.assertEqual(result['missing_uncompressed_layer_count'], 2)
        self.assertEqual(len(result['layers'][0]['chain_ids']), 2)
        self.assertEqual(len(set(result['layers'][0]['chain_ids'])), 2)

    def test_installed_diff_id_after_missing_parent_does_not_skip_expansion(self):
        record = fixture(self.root, [b'a' * 100, b'b' * 201])
        result = self.estimate(record, [sha(b'b' * 201)])
        self.assertEqual(result['missing_uncompressed_bytes'], 301)
        self.assertEqual(result['installed_prefix_length'], 0)

    def test_explicit_matching_prefix_length_handles_installed_repeated_layers(self):
        record = fixture(self.root, [b'a' * 100, b'a' * 100, b'b' * 201])
        result = self.estimate(record, [sha(b'a' * 100)], installed_prefix_length=2)
        self.assertEqual(result['missing_uncompressed_bytes'], 201)
        self.assertEqual(result['installed_prefix_length'], 2)
        with self.assertRaises(ValueError):
            self.estimate(record, [sha(b'a' * 100)], installed_prefix_length=3)
        for value in (-1, 4, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.estimate(record, installed_prefix_length=value)

    def test_digest_mismatch_cannot_be_hidden_by_previous_measurement(self):
        record = fixture(self.root, [b'a' * 100])
        self.estimate(record)
        path = self.root / record['layers'][0]['digest'][7:]
        blob = path.read_bytes()
        path.write_bytes(bytes([blob[0] ^ 1]) + blob[1:])
        with self.assertRaises(ValueError):
            self.estimate(record)

    def test_corrupt_gzip_with_correct_compressed_digest_is_rejected(self):
        record = fixture(self.root, [b'a' * 100])
        old = record['layers'][0]
        content = (self.root / old['digest'][7:]).read_bytes()[:-5]
        damaged = descriptor(content, old['mediaType'])
        (self.root / damaged['digest'][7:]).write_bytes(content)
        record['layers'] = [damaged]
        m = json.loads(record['amd64_manifest']['raw_json']); m['layers'] = [damaged]
        raw = json.dumps(m)
        record['amd64_manifest'] = dict(descriptor(raw.encode()), raw_json=raw)
        with self.assertRaises(ValueError):
            self.estimate(record)

    def test_missing_or_symlinked_blob_rejected_without_external_fetch(self):
        record = fixture(self.root, [b'a' * 100])
        path = self.root / record['layers'][0]['digest'][7:]
        real = self.root / 'real'
        path.rename(real)
        with self.assertRaises(FileNotFoundError):
            self.estimate(record)
        path.symlink_to(real)
        with self.assertRaises(ValueError):
            self.estimate(record)

    def test_diff_id_and_registry_manifest_mismatches_rejected(self):
        record = fixture(self.root, [b'a' * 100])
        wrong = copy.deepcopy(record)
        wrong['image_config']['rootfs_diff_ids'] = [sha(b'wrong')]
        with self.assertRaises(ValueError):
            self.estimate(wrong)
        wrong = copy.deepcopy(record); wrong['layers'][0]['size'] += 1
        with self.assertRaises(ValueError):
            self.estimate(wrong)
        wrong = copy.deepcopy(record); wrong['amd64_manifest']['raw_json'] += ' '
        with self.assertRaises(ValueError):
            self.estimate(wrong)

    def test_expanded_digest_is_verified_even_when_config_and_manifest_agree(self):
        record = fixture(self.root, [b'a' * 100])
        config = json.dumps({'architecture': 'amd64', 'os': 'linux',
                             'rootfs': {'type': 'layers', 'diff_ids': [sha(b'wrong')]}}).encode()
        config_desc = descriptor(config)
        (self.root / config_desc['digest'][7:]).write_bytes(config)
        manifest = json.loads(record['amd64_manifest']['raw_json'])
        manifest['config'] = config_desc
        raw = json.dumps(manifest)
        record['amd64_manifest'] = dict(descriptor(raw.encode()), raw_json=raw)
        record['image_config'] = dict(config_desc, rootfs_diff_ids=[sha(b'wrong')])
        with self.assertRaisesRegex(ValueError, '展开的镜像层'):
            self.estimate(record)

    def test_persisted_forged_measurement_never_reduces_capacity(self):
        record = fixture(self.root, [b'a' * 100])
        cache = self.root / 'measurements.json'
        forged = self.estimate(record)
        forged['layers'][0]['uncompressed_bytes'] = 0
        forged['missing_uncompressed_bytes'] = 0
        forged['required_free_bytes'] = 0
        cache.write_text(json.dumps(forged))
        result = self.estimate(record, measurement_cache=cache)
        self.assertEqual(result['missing_uncompressed_bytes'], 100)
        saved = json.loads(cache.read_text())
        self.assertEqual(saved['layers'][0]['uncompressed_bytes'], 100)

    def test_invalid_budgets_and_installed_identifiers_rejected(self):
        record = fixture(self.root, [b'a'])
        for reserve, workspace in [(-1, 0), (0, -1), (True, 0), (0, 1.1)]:
            with self.subTest(reserve=reserve, workspace=workspace), self.assertRaises(ValueError):
                self.estimate(record, reserve=reserve, workspace=workspace)
        with self.assertRaises(ValueError):
            self.estimate(record, installed=['not-a-diff-id'])
        result = self.estimate(record, reserve=0, workspace=0)
        self.assertEqual(result['required_free_bytes'], result['import_bytes'])

    def test_empty_layers_have_metadata_and_fixed_reserve_only(self):
        record = fixture(self.root, [])
        result = self.estimate(record)
        self.assertEqual(result['unique_layer_count'], 0)
        self.assertEqual(result['missing_uncompressed_bytes'], 0)
        self.assertEqual(result['required_free_bytes'], result['metadata_bytes'] + 140)


class ArchivedImageBudgetTests(unittest.TestCase):
    setUp = ImageBudgetTests.setUp

    def archive_fixture(self):
        record = fixture(self.root, [b'official' * 100, b'agent extension' * 100])
        manifest = dict(record['amd64_manifest'])
        (self.root / manifest['digest'][7:]).write_text(manifest.pop('raw_json'))
        manifest['mediaType'] = 'application/vnd.oci.image.manifest.v1+json'
        manifest['platform'] = {'architecture': 'amd64', 'os': 'linux'}
        statement = b'{"predicateType":"fixture"}'
        statement_desc = descriptor(statement, 'application/vnd.in-toto+json')
        (self.root / statement_desc['digest'][7:]).write_bytes(statement)
        config = b'{}'  # 真实 BuildKit 证明配置没有 platform 或 rootfs。
        config_desc = descriptor(config, 'application/vnd.oci.image.config.v1+json')
        (self.root / config_desc['digest'][7:]).write_bytes(config)
        attestation = json.dumps({'schemaVersion': 2, 'config': config_desc,
                                  'layers': [statement_desc]}).encode()
        attestation_desc = descriptor(attestation, 'application/vnd.oci.image.manifest.v1+json')
        attestation_desc['platform'] = {'architecture': 'unknown', 'os': 'unknown'}
        (self.root / attestation_desc['digest'][7:]).write_bytes(attestation)
        index = json.dumps({'schemaVersion': 2, 'manifests': [manifest, attestation_desc]}).encode()
        index_desc = descriptor(index, 'application/vnd.oci.image.index.v1+json')
        (self.root / index_desc['digest'][7:]).write_bytes(index)
        config_desc_actual = {k: record['image_config'][k] for k in ('size', 'digest')}
        config_desc_actual['mediaType'] = 'application/vnd.oci.image.config.v1+json'
        graph = [*record['layers'], config_desc_actual, manifest, index_desc,
                 statement_desc, config_desc, attestation_desc]
        archive = {'version': 'oci-cold-image-v1', 'status': 'verified',
                   'reference': 'coding-agent-eval/fixture:v1',
                   'identity': {'Id': index_desc['digest'], 'Architecture': 'amd64', 'Os': 'linux',
                                'RootFS': {'Type': 'layers', 'Layers': record['image_config']['rootfs_diff_ids']}},
                   'index': {'schemaVersion': 2, 'manifests': [index_desc]}, 'blobs': graph}
        store = self.root / 'store'; (store / 'blobs').mkdir(parents=True)
        directory = store / 'blobs/sha256'; directory.mkdir()
        for item in graph:
            (directory / item['digest'][7:]).write_bytes((self.root / item['digest'][7:]).read_bytes())
        return archive, store, record

    def test_archived_agent_counts_extension_and_complete_attestation_graph(self):
        archive, store, record = self.archive_fixture()
        result = self.api.estimate_archived_image_bytes(archive, store,
                                                       [record['image_config']['rootfs_diff_ids'][0]], 80, 20)
        self.assertEqual(result['missing_uncompressed_bytes'], 1500)
        self.assertEqual(result['uncompressed_overhead_bytes'], 300)
        self.assertEqual(result['archive_content_bytes'], sum(x['size'] for x in archive['blobs']))
        self.assertEqual(result['import_bytes'], sum(x['size'] for x in archive['blobs']) + 1800)
        self.assertEqual(result['required_free_bytes'], result['import_bytes'] + 100)
        self.assertEqual(result['archive_reference'], archive['reference'])
        self.assertEqual(result['archive_identity'], archive['identity']['Id'])

    def test_archived_image_wrong_rootfs_or_corrupt_manifest_refused(self):
        archive, store, record = self.archive_fixture()
        wrong = copy.deepcopy(archive)
        wrong['identity']['RootFS']['Layers'] = [sha(b'wrong')]
        with self.assertRaises(ValueError):
            self.api.estimate_archived_image_bytes(wrong, store, [])
        manifest_path = store / 'blobs/sha256' / record['amd64_manifest']['digest'][7:]
        manifest_path.write_bytes(b'corrupt')
        with self.assertRaises(ValueError):
            self.api.estimate_archived_image_bytes(archive, store, [])

    def test_ambiguous_runnable_manifests_refused(self):
        archive, store, record = self.archive_fixture()
        payload = json.loads(record['amd64_manifest']['raw_json']); payload['annotations'] = {'different': 'yes'}
        raw = json.dumps(payload).encode()
        item = descriptor(raw, 'application/vnd.oci.image.manifest.v1+json')
        (store / 'blobs/sha256' / item['digest'][7:]).write_bytes(raw)
        archive['blobs'].append(item)
        with self.assertRaisesRegex(ValueError, '唯一'):
            self.api.estimate_archived_image_bytes(archive, store, [])

    def test_unverified_archive_record_rejected(self):
        archive, store, _ = self.archive_fixture()
        archive['status'] = 'partial'
        with self.assertRaises(ValueError):
            self.api.estimate_archived_image_bytes(archive, store, [])


class FirstBuildBudgetTests(unittest.TestCase):
    setUp = ImageBudgetTests.setUp

    def test_full_base_materialization_not_just_missing_import_layers(self):
        record = fixture(self.root, [b'a' * 100, b'b' * 201])
        official = self.api.estimate_required_bytes(record, [self.root],
                    record['image_config']['rootfs_diff_ids'], 0, 0,
                    installed_prefix_length=2)
        self.assertEqual(official['missing_uncompressed_bytes'], 0)
        result = self.api.estimate_first_build_bytes(official, 10)
        self.assertEqual(result['base_uncompressed_bytes'], 301)
        self.assertEqual(result['base_overhead_bytes'], 61)
        self.assertEqual(result['binary_staging_bytes'], 40)
        self.assertEqual(result['required_extra_bytes'], 402)

    def test_repeated_base_layer_counts_each_build_snapshot_occurrence(self):
        record = fixture(self.root, [b'a' * 100, b'a' * 100, b'b' * 201])
        official = self.api.estimate_required_bytes(record, [self.root], [], 0, 0)
        result = self.api.estimate_first_build_bytes(official, 10)
        self.assertEqual(result['base_uncompressed_bytes'], 401)
        self.assertEqual(result['base_overhead_bytes'], 81)
        self.assertEqual(result['required_extra_bytes'], 522)

    def test_observed_scikit_learn_materialization_is_covered(self):
        measured = {'version': 'verified-image-capacity-v1',
                    'layers': [{'uncompressed_bytes': 4731766272, 'occurrence_count': 1}]}
        result = self.api.estimate_first_build_bytes(measured, 186455312)
        self.assertEqual(result['base_overhead_bytes'], 946353255)
        self.assertEqual(result['binary_staging_bytes'], 745821248)
        self.assertEqual(result['required_extra_bytes'], 6423940775)
        self.assertGreater(result['required_extra_bytes'], 4151000000 + 371400000 + 366700000)

    def test_malformed_measurement_or_binary_budget_fails_closed(self):
        measured = {'version': 'verified-image-capacity-v1',
                    'layers': [{'uncompressed_bytes': 100, 'occurrence_count': 1}]}
        for binary_bytes in (-1, 0, True, 1.5):
            with self.subTest(binary_bytes=binary_bytes), self.assertRaises(ValueError):
                self.api.estimate_first_build_bytes(measured, binary_bytes)
        for layer in ({'uncompressed_bytes': 100},
                      {'uncompressed_bytes': -1, 'occurrence_count': 1},
                      {'uncompressed_bytes': True, 'occurrence_count': 1},
                      {'uncompressed_bytes': 100, 'occurrence_count': 0},
                      {'uncompressed_bytes': 100, 'occurrence_count': 1.5}):
            wrong = dict(measured, layers=[layer])
            with self.subTest(layer=layer), self.assertRaises(ValueError):
                self.api.estimate_first_build_bytes(wrong, 10)
        with self.assertRaises(ValueError):
            self.api.estimate_first_build_bytes({'layers': []}, 10)


if __name__ == '__main__':
    unittest.main()
