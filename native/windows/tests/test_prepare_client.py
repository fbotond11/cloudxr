"""Prevent accidental use of the normal, newer sample or an incomplete measured build."""
# SPDX-License-Identifier: MIT
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import prepare_client as client


class PrepareClientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.source = Path(self.temp.name) / 'magnum-web'
        self.source.mkdir()
        self.metadata = {'schemaVersion': 1, 'sdkVersion': client.SDK_VERSION,
                         'sampleRevision': client.SAMPLE_REVISION, 'measurementsEnabled': True,
                         'measurementClientSha256': client.client_sha256(),
                         'desktopEmulator': {'startup': 'before-sample-entry'}}
        self.manifest()
        for filename in ['index.html', 'bundle.js', 'measurements/capabilities.html',
                         'measurements/capabilities.js', 'measurements/vendor/iwer-2.2.1.min.js',
                         'measurements/vendor/iwer-devui-2.2.0.min.js']:
            file = self.source / filename
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text('fixture: ' + filename, encoding='utf-8')

    def manifest(self):
        (self.source / 'measurement-build.json').write_text(json.dumps(self.metadata), encoding='utf-8')

    def tearDown(self):
        self.temp.cleanup()

    def test_matching_magnum_build_is_copied_without_npm_or_source_changes(self):
        destination = Path(self.temp.name) / 'native-web'
        before = (self.source / 'bundle.js').read_bytes()
        with patch.object(client, 'WEB_ROOT', destination), patch.object(client, 'build_client') as rebuild:
            actual = client.prepare(self.source)
        rebuild.assert_not_called()
        self.assertEqual(actual, destination)
        self.assertEqual((destination / 'bundle.js').read_bytes(), before)
        self.assertEqual((self.source / 'bundle.js').read_bytes(), before)

    def test_another_sdk_or_measurement_source_is_rejected(self):
        for field, value in [('sdkVersion', '6.4.0'), ('measurementClientSha256', '0' * 64)]:
            with self.subTest(field=field):
                original = self.metadata[field]
                self.metadata[field] = value
                self.manifest()
                with self.assertRaises(ValueError):
                    client.validate_web_root(self.source)
                self.metadata[field] = original

    def test_missing_emulator_asset_is_rejected_before_runtime_start(self):
        (self.source / 'measurements/vendor/iwer-2.2.1.min.js').unlink()
        with self.assertRaisesRegex(ValueError, 'Incomplete client build'):
            client.validate_web_root(self.source)


if __name__ == '__main__':
    unittest.main()
