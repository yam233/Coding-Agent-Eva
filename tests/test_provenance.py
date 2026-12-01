"""Historical source hashes remain verifiable after code is moved."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness.common import provenance


def sha(content):
    return hashlib.sha256(content).hexdigest()


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.archive = self.root / 'harness/assets/provenance'
        self.archive.mkdir(parents=True)
        self.name = 'harness/old_module.py'
        self.content = b'original = True\n'
        self.expected = sha(self.content)
        self.snapshot = self.archive / f'{self.expected}.txt'
        self.snapshot.write_bytes(self.content)
        index = {'version': 'harness-source-archive-v1', 'entries': [
            {'path': self.name, 'sha256': self.expected, 'snapshot': self.snapshot.name}]}
        self.index = self.archive / 'index.json'
        self.index.write_text(json.dumps(index), encoding='utf-8')
        self.pin = patch.object(provenance, 'ARCHIVE_INDEX_SHA256', sha(self.index.read_bytes()))
        self.pin.start()
        self.addCleanup(self.pin.stop)

    def test_matching_current_source_needs_no_archive(self):
        current = self.root / self.name
        current.write_bytes(self.content)
        self.index.unlink()
        self.assertEqual(provenance.resolve_source(self.name, self.expected, self.root), current)

    def test_missing_or_changed_current_source_uses_exact_snapshot(self):
        self.assertEqual(provenance.resolve_source(self.name, self.expected, self.root), self.snapshot)
        (self.root / self.name).write_text('new implementation\n')
        self.assertEqual(provenance.resolve_source(self.name, self.expected, self.root), self.snapshot)

    def test_unknown_path_and_unknown_hash_are_rejected(self):
        for name, expected in [('harness/unknown.py', self.expected),
                               (self.name, sha(b'unknown historical version'))]:
            with self.subTest(name=name, expected=expected), self.assertRaises(ValueError):
                provenance.resolve_source(name, expected, self.root)

    def test_changed_snapshot_cannot_satisfy_old_hash(self):
        self.snapshot.write_bytes(b'tampered\n')
        with self.assertRaises(ValueError):
            provenance.resolve_source(self.name, self.expected, self.root)

    def test_changed_index_is_rejected_even_with_valid_snapshot(self):
        self.index.write_bytes(self.index.read_bytes() + b'\n')
        with self.assertRaises(ValueError):
            provenance.resolve_source(self.name, self.expected, self.root)

    def test_paths_outside_harness_and_noncanonical_paths_are_rejected(self):
        for name in ('../harness/old_module.py', '/harness/old_module.py', 'data/old_module.py',
                     'harness/../old_module.py', 'harness//old_module.py',
                     'harness/./old_module.py', 'harness\\old_module.py', 'harness',
                     'harness/old\x00module.py'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                provenance.resolve_source(name, self.expected, self.root)

    def test_hash_must_be_lowercase_sha256(self):
        for expected in (None, '', 'f' * 63, 'G' * 64, self.expected.upper()):
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                provenance.resolve_source(self.name, expected, self.root)

    def test_source_symlink_is_rejected_even_when_archive_matches(self):
        (self.root / self.name).symlink_to(self.snapshot)
        with self.assertRaises(ValueError):
            provenance.resolve_source(self.name, self.expected, self.root)

    def test_archive_snapshot_and_index_symlinks_are_rejected(self):
        for target in (self.snapshot, self.index):
            with self.subTest(target=target.name):
                content = target.read_bytes()
                actual = self.root / f'{target.name}.actual'
                actual.write_bytes(content)
                target.unlink()
                target.symlink_to(actual)
                with self.assertRaises(ValueError):
                    provenance.resolve_source(self.name, self.expected, self.root)
                target.unlink()
                target.write_bytes(content)

    def test_symlink_in_archive_ancestor_is_rejected(self):
        actual = self.root / 'saved-assets'
        assets = self.root / 'harness/assets'
        assets.rename(actual)
        assets.symlink_to(actual, target_is_directory=True)
        with self.assertRaises(ValueError):
            provenance.resolve_source(self.name, self.expected, self.root)

    def test_repository_archive_matches_all_registered_sources(self):
        self.pin.stop()
        root = provenance.ROOT
        index_path = root / 'harness/assets/provenance/index.json'
        self.assertEqual(sha(index_path.read_bytes()), provenance.ARCHIVE_INDEX_SHA256)
        entries = json.loads(index_path.read_text())['entries']
        self.assertEqual(len(entries), 21)
        for entry in entries:
            with self.subTest(path=entry['path']):
                path = provenance.resolve_source(entry['path'], entry['sha256'])
                self.assertEqual(sha(path.read_bytes()), entry['sha256'])
                archived = index_path.parent / entry['snapshot']
                self.assertEqual(sha(archived.read_bytes()), entry['sha256'])


if __name__ == '__main__':
    unittest.main()
