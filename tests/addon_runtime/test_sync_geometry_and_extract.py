"""Offline tests for EDIT UV fast-path guard and extractor tangent cleanup."""

from __future__ import annotations

from array import array
import unittest
from unittest import mock

import _bootstrap
from _bootstrap import FakeCollection, FakeDataBuffer, FakeID, load_module

sync_geometry = load_module("sync_geometry")
extractor = load_module("extractor")


class _ForeachSeq(FakeCollection):
    def __init__(self, rows, size_per_item=1):
        super().__init__(rows)
        self.size_per_item = size_per_item

    def foreach_get(self, prop, out):
        if self.size_per_item == 1:
            for i, item in enumerate(self):
                out[i] = item
        else:
            for i, item in enumerate(self):
                for c in range(self.size_per_item):
                    out[i * self.size_per_item + c] = item[c]


class _UVLayer:
    def __init__(self, name="UVMap", uvs=()):
        self.name = name
        self.data = FakeDataBuffer(list(uvs), "uv")


class _UVLayers(FakeCollection):
    def __init__(self, layers, active=None):
        super().__init__(layers)
        self.active = active if active is not None else (layers[0] if layers else None)


class _Attributes(FakeCollection):
    def get(self, name):
        for attr in self:
            if getattr(attr, "name", None) == name:
                return attr
        return None


class FakeEvalObj:
    def __init__(self, mesh):
        self._mesh = mesh
        self.clear_count = 0

    def to_mesh(self, *args, **kwargs):
        return self._mesh

    def to_mesh_clear(self):
        self.clear_count += 1


class _FakeMailboxHandle:
    def __init__(self):
        self.view = memoryview(bytearray(65536))
        self._committed = False

    def commit(self):
        self._committed = True
        return {"name": "fake-mb", "offset": 64, "size": len(self.view), "total_size": len(self.view), "mailbox": True, "revision": 2}

    def abort(self):
        pass


class _FakeMailboxStore:
    def __init__(self):
        self.keys = []

    def begin_write(self, key, size):
        self.keys.append(key)
        h = _FakeMailboxHandle()
        h.view = h.view[:size]
        return h


def _make_uv_mesh(uv_coords):
    uv_layer = _UVLayer("UVMap", uv_coords)
    mesh = type("Mesh", (), {})()
    mesh.vertices = _ForeachSeq([(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)], 3)
    mesh.loops = _ForeachSeq([0, 1, 2])
    mesh.polygons = FakeCollection([type("P", (), {"loop_total": 3})()])
    mesh.loop_triangles = []
    mesh.uv_layers = _UVLayers([uv_layer])
    mesh.color_attributes = []
    mesh.attributes = _Attributes()
    return mesh


class EditUVFastPathTests(unittest.TestCase):
    def setUp(self):
        self.control = type("Ctrl", (), {})()
        self.control.mailboxes = _FakeMailboxStore()
        self.control.publish = lambda *a, **k: None
        self.syncer = sync_geometry.RenderGeometrySyncer()
        self.uvs = [0.0, 0.0, 1.0, 0.0, 0.0, 1.0]
        self.mesh = _make_uv_mesh(self.uvs)
        self.eval_obj = FakeEvalObj(self.mesh)
        self.obj = FakeID("Obj", type="MESH", data=self.mesh, modifiers=[], material_slots=[], vertex_groups=[])

    def _extract(self):
        with mock.patch.object(
            sync_geometry, "mesh_vertices_byte_size", lambda m: len(m.vertices) * 12
        ), mock.patch.object(
            sync_geometry, "mesh_update_byte_size", lambda m, **kw: 256
        ), mock.patch.object(
            sync_geometry,
            "collect_mesh_vertices_update",
            lambda muid, m, target=None: (
                {
                    "event": "MESH_VERTICES_UPDATE",
                    "mesh_uuid": muid,
                    "vertex_count": len(m.vertices),
                    "coordinates_bytes": len(m.vertices) * 12,
                },
                bytes(len(target) if target is not None else len(m.vertices) * 12),
            ),
        ), mock.patch.object(
            sync_geometry,
            "collect_mesh_update",
            lambda muid, m, target=None, **kw: ({"event": "MESH_UPDATE", "mesh_uuid": muid, "mesh": {}}, bytes(len(target) if target is not None else 256)),
        ):
            return self.syncer.extract_for_single_object(
                self.control,
                self.obj,
                self.eval_obj,
                "mesh-uv-1",
                mode_category="EDIT",
                in_non_object_mode=True,
                in_sculpt_mode=False,
                active_obj=self.obj,
                materials_changed=False,
                depsgraph=None,
            )

    def test_uv_change_triggers_full_mesh_update_but_unchanged_uv_stays_vertices_only(self):
        # 1. Baseline topology + UV hash established via full update.
        status, meta, _ = self._extract()
        self.assertEqual((status, meta["event"]), ("ok", "MESH_UPDATE"))
        self.assertIn("mesh-uv-1", self.syncer.mesh_uv_hashes)

        # 2. UV unchanged: fast path emits positions-only MESH_VERTICES_UPDATE on :verts key.
        status, meta, _ = self._extract()
        self.assertEqual((status, meta["event"]), ("ok", "MESH_VERTICES_UPDATE"))
        self.assertEqual(self.control.mailboxes.keys[-1], "mesh-uv-1:verts")
        self.assertEqual(meta["coordinates_bytes"], 3 * 12)
        self.assertNotIn("normals_bytes", meta)  # positions-only fast path

        # 3. UV edited (vertex positions unchanged): must fall back to full MESH_UPDATE.
        self.mesh.uv_layers.active.data.values[2] = 0.75
        status, meta, _ = self._extract()
        self.assertEqual((status, meta["event"]), ("ok", "MESH_UPDATE"))
        self.assertNotEqual(meta["event"], "MESH_VERTICES_UPDATE")
        # Full mesh key (no :verts suffix) written after UV change.
        self.assertEqual(self.control.mailboxes.keys[-1], "mesh-uv-1")

        # 4. Subsequent unchanged UV returns to fast path (new UV hash cached).
        status, meta, _ = self._extract()
        self.assertEqual((status, meta["event"]), ("ok", "MESH_VERTICES_UPDATE"))

        # 5. Lifecycle cleanup clears UV hashes.
        self.syncer.clear_caches()
        self.assertEqual(self.syncer.mesh_uv_hashes, {})
        self._extract()
        self.assertIn("mesh-uv-1", self.syncer.mesh_uv_hashes)
        self.syncer.prune_stale_meshes(self.control, active_meshes=set())
        self.assertEqual(self.syncer.mesh_uv_hashes, {})
        self.syncer.reset()
        self.assertEqual(self.syncer.mesh_uv_hashes, {})

    def test_unreadable_active_uv_layer_falls_back_to_full_mesh_update(self):
        status, meta, _ = self._extract()
        self.assertEqual((status, meta["event"]), ("ok", "MESH_UPDATE"))

        class UnreadableUVData:
            def __len__(self):
                return 3

            def foreach_get(self, _prop, _out):
                raise RuntimeError("UV data is unavailable")

        self.mesh.uv_layers.active.data = UnreadableUVData()
        status, meta, _ = self._extract()
        self.assertEqual((status, meta["event"]), ("ok", "MESH_UPDATE"))


class NonNumpyTangentCleanupTests(unittest.TestCase):
    def test_calc_tangents_runtime_error_calls_free_tangents_without_numpy(self):
        uv_layer = _UVLayer("UVMap", [0.0, 0.0, 1.0, 0.0, 0.0, 1.0])
        poly = type("P", (), {"loop_total": 3})()

        class Triangles(FakeCollection):
            def foreach_get(self, prop, out):
                vals = {
                    "vertices": [0, 1, 2],
                    "loops": [0, 1, 2],
                    "material_index": [0],
                    "polygon_index": [0],
                }[prop]
                for i, v in enumerate(vals):
                    out[i] = v

        class Loops(FakeCollection):
            def foreach_get(self, prop, out):
                vals = {
                    "tangent": [1.0] * 9,
                    "bitangent_sign": [1.0] * 3,
                    "vertex_index": [0, 1, 2],
                }.get(prop, [0.0] * len(out))
                for i, v in enumerate(vals):
                    out[i] = v

        class Vertices(FakeCollection):
            def foreach_get(self, prop, out):
                for i in range(len(out)):
                    out[i] = 0.0

        class Polygons(FakeCollection):
            def foreach_get(self, prop, out):
                for i in range(len(out)):
                    out[i] = 1 if prop == "loop_total" else 0

        free_calls = []

        class Mesh:
            vertices = Vertices([0, 1, 2])
            loops = Loops([0, 1, 2])
            polygons = Polygons([poly])
            loop_triangles = Triangles([0])
            uv_layers = _UVLayers([uv_layer])
            color_attributes = []
            attributes = _Attributes()

            def calc_loop_triangles(self):
                pass

            def calc_tangents(self, uvmap=None):
                raise RuntimeError("tangent calculation failed")

            def free_tangents(self):
                free_calls.append(1)

        mesh = Mesh()
        with mock.patch.object(extractor, "np", None):
            payload, meta = extractor._mesh_binary(mesh)
        self.assertEqual(free_calls, [1], "free_tangents() must be called after RuntimeError")
        self.assertEqual(meta["tangents_bytes"], 3 * 16)  # binary layout unchanged
        self.assertFalse(meta["has_tangents"])


if __name__ == "__main__":
    unittest.main()
