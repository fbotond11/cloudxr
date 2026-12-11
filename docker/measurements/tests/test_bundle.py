"""Verify that the transferable source contains every browser build input."""
# SPDX-License-Identifier: MIT
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from make_bundle import main

WORKSPACE = Path(__file__).resolve().parents[3]
TEST_TEMP = (WORKSPACE / 'tmp' / 'measurement-bundle-tests').resolve()
TEST_TEMP.relative_to(WORKSPACE)
TEST_TEMP.mkdir(parents=True, exist_ok=True)


class SourceBundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TEST_TEMP)
        self.archive_path = Path(self.temp.name) / 'source.tar.gz'
        with contextlib.redirect_stdout(io.StringIO()):
            main(['--output', str(self.archive_path)])
        self.archive = tarfile.open(self.archive_path)

    def tearDown(self):
        self.archive.close()
        self.temp.cleanup()

    def test_every_frontend_build_input_survives_packaging(self):
        client = WORKSPACE / 'docker' / 'measurements' / 'client'
        required = {file.relative_to(WORKSPACE).as_posix() for file in client.iterdir() if file.is_file()}
        self.assertIn('docker/measurements/client/capabilities.html', required)
        self.assertFalse(required - set(self.archive.getnames()), 'Source bundle omitted frontend build inputs')

    def test_manifest_covers_archive_bytes_and_safe_regular_paths(self):
        manifest = json.load(self.archive.extractfile('MEASUREMENTS-MANIFEST.json'))
        manifest_paths = {entry['path'] for entry in manifest['files']}
        self.assertEqual(manifest_paths, set(self.archive.getnames()) - {'MEASUREMENTS-MANIFEST.json'})
        for member in self.archive.getmembers():
            self.assertTrue(member.isfile())
            self.assertFalse(member.name.startswith('/'))
            self.assertNotIn('..', Path(member.name).parts)
        for entry in manifest['files']:
            data = self.archive.extractfile(entry['path']).read()
            self.assertEqual(hashlib.sha256(data).hexdigest(), entry['sha256'])


if __name__ == '__main__':
    unittest.main()
