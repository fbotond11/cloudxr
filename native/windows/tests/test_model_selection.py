"""Model selection and the scene fingerprint for native measurements."""
# SPDX-License-Identifier: MIT
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run_measurements import DEFAULT_MODEL, choose_model, scene_sha256


class ModelSelectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scene = Path(directory.name).resolve()
        self.models = self.scene / 'models'
        self.models.mkdir()
        self.default = self.models / DEFAULT_MODEL
        self.default.touch()
        self.obj = self.models / 'rocks.obj'
        self.obj.write_text('mtllib rocks.mtl\n', encoding='utf-8')

    def test_unattended_default_and_explicit_selection(self):
        self.assertEqual(choose_model(self.models), self.default)
        self.assertEqual(choose_model(self.models, 'rocks.obj'), self.obj)
        with self.assertRaisesRegex(ValueError, 'Unknown model'):
            choose_model(self.models, '../rocks.obj')

    def test_menu_retries_and_accepts_a_model_number(self):
        with patch('builtins.input', side_effect=['invalid', '2']), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(choose_model(self.models, interactive=True), self.obj)

    def test_scene_hash_tracks_selected_obj_and_its_diffuse_texture(self):
        material_dir = self.models / 'materials'
        material_dir.mkdir()
        self.obj.write_text('mtllib materials/rocks.mtl\n', encoding='utf-8')
        texture = self.models / 'rocks.jpg'
        texture.write_bytes(b'one')
        (material_dir / 'rocks.mtl').write_text('map_Kd rocks.jpg\n', encoding='utf-8')
        first = scene_sha256(self.scene, self.obj)
        self.default.write_bytes(b'unrelated model')
        self.assertEqual(scene_sha256(self.scene, self.obj), first)
        texture.write_bytes(b'two')
        self.assertNotEqual(scene_sha256(self.scene, self.obj), first)
