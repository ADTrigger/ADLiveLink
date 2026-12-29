"""Unit tests for view_state ortho/camera write and uuid_registry coverage."""

from __future__ import annotations

import math
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fakes import FakeMatrix, load_addon_modules, make_bpy, make_mathutils  # noqa: E402


UUID_PROPERTY = "_live_link_uuid"


def _identity16():
    return [
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def _translation16(x, y, z):
    return [
        1.0, 0.0, 0.0, x,
        0.0, 1.0, 0.0, y,
        0.0, 0.0, 1.0, z,
        0.0, 0.0, 0.0, 1.0,
    ]


def _perspective_matrix(aspect=16.0 / 9.0):
    # m11 / m00 == aspect, both non-zero.
    return FakeMatrix([
        [1.125, 0.0, 0.0, 0.0],
        [0.0, 1.125 * aspect, 0.0, 0.0],
        [0.0, 0.0, -1.002, -0.2],
        [0.0, 0.0, -1.0, 0.0],
    ])


class ViewAndUuidTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bpy = make_bpy()
        cls.mathutils = make_mathutils()
        mods = load_addon_modules(cls.bpy, cls.mathutils)
        cls.view_state = mods["view_state"]
        cls.uuid_reg = mods["uuid_registry"]

    def setUp(self):
        self.bpy.reset_data()
        self.bpy.context.window_manager.windows = []
        self.bpy.context.area = None
        self.uuid_reg._VALID_UUID_STRINGS.clear()
        self.scene = self.bpy.data.scenes.new(name="Scene")
        self.bpy.context.scene = self.scene

    def _install_viewport(self, perspective="ORTHO", view_distance=10.0, lens=50.0, sensor_width=None, window_matrix=None):
        r3d = SimpleNamespace(
            view_perspective=perspective,
            view_distance=view_distance,
            view_matrix=FakeMatrix.identity(),
            window_matrix=window_matrix,
        )
        attrs = {
            "region_3d": r3d,
            "lens": lens,
            "clip_start": 0.1,
            "clip_end": 100.0,
        }
        if sensor_width is not None:
            attrs["sensor_width"] = sensor_width
        space = SimpleNamespace(**attrs)
        area = SimpleNamespace(type="VIEW_3D", width=1280, height=720, spaces=SimpleNamespace(active=space))
        window = SimpleNamespace(screen=SimpleNamespace(areas=[area]))
        self.bpy.context.window_manager.windows = [window]
        return space, r3d

    # ------------------------------------------------------------------
    # 6. uuid_registry Text + Collection
    # ------------------------------------------------------------------
    def test_ensure_all_uuids_assigns_texts_and_collections(self):
        txt = self.bpy.data.texts.new("notes.txt")
        col = self.bpy.data.collections.new("LightsGroup")
        obj = self.bpy.data.objects.new("Cube", None)
        self.assertFalse(txt.get(UUID_PROPERTY))
        self.assertFalse(col.get(UUID_PROPERTY))

        owners, index = self.uuid_reg.ensure_all_uuids_and_owners()

        for block in (txt, col, obj):
            u = block.get(UUID_PROPERTY)
            self.assertIsInstance(u, str)
            self.assertTrue(self.uuid_reg._valid_uuid(u))
            self.assertEqual(owners[u], block.as_pointer())
            self.assertIs(index[u], block)

        self.assertEqual(self.uuid_reg.data_block_kind(txt), "TEXT")
        self.assertEqual(self.uuid_reg.data_block_kind(col), "COLLECTION")

    def test_ensure_all_uuids_handles_missing_optional_collections(self):
        # Simulate older/minimal bpy.data lacking texts/collections attributes.
        saved_texts = self.bpy.data.texts
        saved_cols = self.bpy.data.collections
        try:
            delattr(self.bpy.data, "texts")
            delattr(self.bpy.data, "collections")
            obj = self.bpy.data.objects.new("Cube", None)
            owners, _ = self.uuid_reg.ensure_all_uuids_and_owners()
            self.assertIn(obj.get(UUID_PROPERTY), owners)
        finally:
            self.bpy.data.texts = saved_texts
            self.bpy.data.collections = saved_cols

    # ------------------------------------------------------------------
    # 4. apply_view_state_write viewport / camera branches
    # ------------------------------------------------------------------
    def test_view_write_with_viewport_moves_camera_and_succeeds(self):
        cam_data = self.bpy.data.cameras.new("CamData")
        cam_data.type = "PERSP"
        cam_data.lens = 50.0
        cam_data.sensor_width = 36.0
        cam_data.sensor_height = 24.0
        cam_data.ortho_scale = 6.0
        cam_data.clip_start = 0.1
        cam_data.clip_end = 1000.0
        cam_obj = self.bpy.data.objects.new("Cam", cam_data)
        cam_obj.type = "CAMERA"
        cam_obj.update_tag = lambda: None
        self.scene.camera = cam_obj

        space, r3d = self._install_viewport(perspective="PERSP")
        target_matrix = _translation16(3.0, 4.0, 5.0)
        ok, err, touched, _ = self.view_state.apply_view_state_write(
            {"matrix_world": target_matrix, "set_camera_view": True}, self.scene
        )
        self.assertTrue(ok, err)
        self.assertEqual(err, "")
        self.assertIs(touched, cam_obj)
        self.assertEqual(cam_obj.matrix_world, FakeMatrix(target_matrix[i : i + 4] for i in range(0, 16, 4)))
        self.assertEqual(r3d.view_perspective, "CAMERA")
        self.assertIsNotNone(space)

    def test_view_write_without_viewport_with_scene_camera_succeeds(self):
        cam_data = self.bpy.data.cameras.new("CamData")
        cam_data.type = "PERSP"
        cam_data.lens = 50.0
        cam_data.sensor_width = 36.0
        cam_data.ortho_scale = 5.0
        cam_data.clip_start = 0.1
        cam_data.clip_end = 1000.0
        cam_obj = self.bpy.data.objects.new("Cam", cam_data)
        cam_obj.type = "CAMERA"
        cam_uuid = str(uuid4())
        cam_obj[UUID_PROPERTY] = cam_uuid
        self.scene.camera = cam_obj
        self.bpy.context.window_manager.windows = []

        target_matrix = _translation16(10.0, -2.0, 3.0)
        ok, err, touched, out_uuid = self.view_state.apply_view_state_write(
            {"matrix_world": target_matrix}, self.scene
        )
        self.assertTrue(ok, err)
        self.assertEqual(err, "")
        self.assertIs(touched, cam_obj)
        self.assertEqual(out_uuid, cam_uuid)
        self.assertEqual(
            cam_obj.matrix_world,
            FakeMatrix([target_matrix[i : i + 4] for i in range(0, 16, 4)]),
        )
        self.assertEqual(cam_data.lens, 50.0)

    def test_view_write_without_viewport_and_without_camera_fails_accurately(self):
        self.scene.camera = None
        self.bpy.context.window_manager.windows = []
        ok, err, touched, out_uuid = self.view_state.apply_view_state_write(
            {"matrix_world": _identity16()}, self.scene
        )
        self.assertFalse(ok)
        self.assertEqual(err, "No 3D viewport and no scene camera to control")
        self.assertIsNone(touched)
        self.assertEqual(out_uuid, "")

    # ------------------------------------------------------------------
    # 8. Free-view ortho_scale formula and round-trip
    # ------------------------------------------------------------------
    def test_free_view_ortho_scale_extract_matches_blender_formula(self):
        self.scene.camera = None
        _, r3d = self._install_viewport(perspective="ORTHO", view_distance=10.0, lens=50.0, sensor_width=36.0)
        _sig, state = self.view_state.collect_view_state_if_changed(self.scene, None)
        self.assertIsNotNone(state)
        self.assertEqual(state["projection"], "ORTHO")
        # Blender C: ortho_scale = dist * sensor_size / lens = 10 * 36 / 50 = 7.2
        self.assertTrue(math.isclose(state["ortho_scale"], 7.2, rel_tol=1e-9))

        # Default sensor_width when space lacks sensor_width uses 36mm.
        _, r3d2 = self._install_viewport(perspective="ORTHO", view_distance=5.0, lens=50.0, sensor_width=None)
        _sig2, state2 = self.view_state.collect_view_state_if_changed(self.scene, None)
        self.assertTrue(math.isclose(state2["ortho_scale"], 3.6, rel_tol=1e-9))
        self.assertIsNotNone(r3d2)
        self.assertEqual(r3d.view_distance, 10.0)

    def test_free_view_ortho_scale_write_then_extract_round_trip(self):
        self.scene.camera = None
        space, r3d = self._install_viewport(perspective="PERSP", view_distance=1.0, lens=50.0, sensor_width=36.0)

        ok, err, _, _ = self.view_state.apply_view_state_write(
            {
                "matrix_world": _identity16(),
                "set_camera_view": False,
                "update_camera_data": True,
                "projection": "ORTHO",
                "ortho_scale": 10.0,
            },
            self.scene,
        )
        self.assertTrue(ok, err)
        self.assertEqual(r3d.view_perspective, "ORTHO")
        # view_distance = 10 * 50 / 36 = 13.8888...
        self.assertTrue(math.isclose(r3d.view_distance, 10.0 * 50.0 / 36.0, rel_tol=1e-9))

        _sig, state = self.view_state.collect_view_state_if_changed(self.scene, None)
        self.assertTrue(math.isclose(state["ortho_scale"], 10.0, rel_tol=1e-9))

        # Round-trip also consistent when lens_mm is supplied in the same command.
        ok2, _, _, _ = self.view_state.apply_view_state_write(
            {
                "matrix_world": _identity16(),
                "set_camera_view": False,
                "update_camera_data": True,
                "projection": "ORTHO",
                "lens_mm": 35.0,
                "ortho_scale": 8.0,
            },
            self.scene,
        )
        self.assertTrue(ok2)
        self.assertEqual(space.lens, 35.0)
        _sig2, state2 = self.view_state.collect_view_state_if_changed(self.scene, None)
        self.assertTrue(math.isclose(state2["ortho_scale"], 8.0, rel_tol=1e-9))

    def test_camera_path_a_ortho_scale_unchanged(self):
        cam_data = self.bpy.data.cameras.new("CamData")
        cam_data.type = "ORTHO"
        cam_data.lens = 50.0
        cam_data.sensor_width = 36.0
        cam_data.ortho_scale = 4.0
        cam_data.clip_start = 0.1
        cam_data.clip_end = 100.0
        cam_obj = self.bpy.data.objects.new("Cam", cam_data)
        cam_obj.type = "CAMERA"
        self.scene.camera = cam_obj
        space, r3d = self._install_viewport(perspective="CAMERA", view_distance=7.0)
        r3d.window_matrix = _perspective_matrix()

        ok, err, _, _ = self.view_state.apply_view_state_write(
            {
                "matrix_world": _identity16(),
                "set_camera_view": True,
                "projection": "ORTHO",
                "ortho_scale": 12.5,
            },
            self.scene,
        )
        self.assertTrue(ok, err)
        self.assertEqual(cam_data.ortho_scale, 12.5)
        self.assertEqual(r3d.view_distance, 7.0)
        self.assertIsNotNone(space)

    def test_free_view_fov_uses_sensor_width_and_sensor_fit(self):
        self.scene.camera = None
        # Default horizontal fit, aspect ~ 1 (m11/m00 = 1).
        space, _ = self._install_viewport(
            perspective="PERSP", view_distance=10.0, lens=50.0, sensor_width=30.0, window_matrix=_perspective_matrix(aspect=1.0)
        )
        _sig, state = self.view_state.collect_view_state_if_changed(self.scene, None)
        expected = math.degrees(2.0 * math.atan(30.0 / (2.0 * 50.0)))
        self.assertTrue(math.isclose(state["fov_degrees"], expected, rel_tol=1e-6))

        # Vertical fit with wide aspect uses vertical sensor size * aspect.
        space.sensor_fit = "VERTICAL"
        space.sensor_height = 24.0
        window_matrix = _perspective_matrix(aspect=2.0)
        space.region_3d.window_matrix = window_matrix
        _sig, state2 = self.view_state.collect_view_state_if_changed(self.scene, None)
        expected_vfit = math.degrees(2.0 * math.atan(24.0 * 2.0 / (2.0 * 50.0)))
        self.assertTrue(math.isclose(state2["fov_degrees"], expected_vfit, rel_tol=1e-6))

        # Without window_matrix aspect, falls back cleanly to horizontal approximation.
        space.region_3d.window_matrix = None
        _sig, state3 = self.view_state.collect_view_state_if_changed(self.scene, None)
        self.assertTrue(math.isfinite(state3["fov_degrees"]))
        self.assertGreater(state3["fov_degrees"], 0.0)


if __name__ == "__main__":
    unittest.main()
