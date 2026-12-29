"""Unit tests for ADLiveLink addon writer fixes (pure Python mocks, no Blender)."""

from __future__ import annotations

import math
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fakes import (  # noqa: E402
    BadPropValue,
    FakeMatrix,
    load_addon_modules,
    make_bpy,
    make_mathutils,
)


UUID_PROPERTY = "_live_link_uuid"


def _identity16():
    return [
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def _triangle_payload(vertices=(0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0), indices=(0, 1, 2)) -> bytes:
    return struct.pack("<9f", *vertices) + struct.pack("<3I", *indices)


def _find_background_node(world):
    for node in world.node_tree.nodes:
        if node.type == "BACKGROUND":
            return node
    return None


class FakeMailbox:
    def __init__(self):
        self.calls = []

    def write(self, key, data):
        desc = {"shm_name": f"shm_{len(self.calls)}", "size": len(data), "key": key}
        self.calls.append((key, bytes(data), desc))
        return desc


class WriterFixesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bpy = make_bpy()
        cls.mathutils = make_mathutils()
        mods = load_addon_modules(cls.bpy, cls.mathutils)
        cls.writer = mods["writer"]
        cls.uuid_reg = mods["uuid_registry"]

    def setUp(self):
        self.bpy.reset_data()
        self.bpy.context.window_manager.windows = []
        self.bpy.context.area = None
        self.writer.clear_uuid_index()
        self.uuid_reg._VALID_UUID_STRINGS.clear()
        self.scene = self.bpy.data.scenes.new(name="MainScene")
        self.bpy.context.scene = self.scene
        self.uuid_owners = {}
        self.shm_cache = None

    def _new_with_uuid(self, collection, name, uuid_str=None, **extra):
        item = collection.new(name)
        u = uuid_str or str(uuid4())
        item[UUID_PROPERTY] = u
        for k, v in extra.items():
            setattr(item, k, v)
        return item, u

    # ------------------------------------------------------------------
    # 1. :eval mesh vertices write guard
    # ------------------------------------------------------------------
    def test_eval_with_shape_keys_rejected_without_touching_vertices(self):
        mesh, _ = self._new_with_uuid(self.bpy.data.meshes, "EvalMesh")
        mesh.vertices.add(3)
        mesh.shape_keys = SimpleNamespace(key_blocks=[SimpleNamespace(name="Basis")])
        obj, obj_uuid = self._new_with_uuid(self.bpy.data.objects, "SkObj", data=mesh)
        obj.type = "MESH"
        orig_co = [tuple(v.co) for v in mesh.vertices]
        coords = struct.pack("<9f", *([5.0] * 9))
        ok, err, out_mesh, out_uuid = self.writer.apply_mesh_vertices_write(
            {
                "mesh_uuid": f"{obj_uuid}:eval",
                "vertex_count": 3,
                "coordinates_bytes": 36,
                "_payload_bytes": coords,
            },
            self.shm_cache,
        )
        self.assertFalse(ok)
        self.assertIn("rest mesh", err)
        self.assertIn("allow_base_mesh_write", err)
        self.assertIs(out_mesh, mesh)
        self.assertEqual(out_uuid, f"{obj_uuid}:eval")
        self.assertEqual([tuple(v.co) for v in mesh.vertices], orig_co)

    def test_eval_with_modifiers_rejected_and_override_allows(self):
        mesh, _ = self._new_with_uuid(self.bpy.data.meshes, "ModMesh")
        mesh.vertices.add(3)
        obj, obj_uuid = self._new_with_uuid(self.bpy.data.objects, "ModObj", data=mesh)
        obj.type = "MESH"
        obj.modifiers.new(name="Displace", type="DISPLACE")

        coords = struct.pack("<9f", *([2.0] * 9))
        cmd = {
            "mesh_uuid": f"{obj_uuid}:eval",
            "vertex_count": 3,
            "coordinates_bytes": 36,
            "_payload_bytes": coords,
        }
        ok, err, _, _ = self.writer.apply_mesh_vertices_write(dict(cmd), self.shm_cache)
        self.assertFalse(ok)
        self.assertIn("modifiers", err)
        self.assertTrue(all(tuple(v.co) == (0.0, 0.0, 0.0) for v in mesh.vertices))

        cmd["allow_base_mesh_write"] = True
        ok, err, _, _ = self.writer.apply_mesh_vertices_write(dict(cmd), self.shm_cache)
        self.assertTrue(ok, err)
        self.assertEqual(tuple(mesh.vertices[1].co), (2.0, 2.0, 2.0))

    def test_plain_mesh_uuid_and_clean_mesh_eval_still_write(self):
        mesh, mesh_uuid = self._new_with_uuid(self.bpy.data.meshes, "PlainMesh")
        mesh.vertices.add(3)
        coords = struct.pack("<9f", *([1.5] * 9))
        ok, _, _, _ = self.writer.apply_mesh_vertices_write(
            {
                "mesh_uuid": mesh_uuid,
                "vertex_count": 3,
                "coordinates_bytes": 36,
                "_payload_bytes": coords,
            },
            self.shm_cache,
        )
        self.assertTrue(ok)
        self.assertEqual(tuple(mesh.vertices[0].co), (1.5, 1.5, 1.5))

        # :eval on a pure mesh with no shape keys and no modifiers is allowed by default.
        obj, obj_uuid = self._new_with_uuid(self.bpy.data.objects, "PureObj", data=mesh)
        obj.type = "MESH"
        ok, err, _, _ = self.writer.apply_mesh_vertices_write(
            {
                "mesh_uuid": f"{obj_uuid}:eval",
                "vertex_count": 3,
                "coordinates_bytes": 36,
                "_payload_bytes": struct.pack("<9f", *([3.0] * 9)),
            },
            self.shm_cache,
        )
        self.assertTrue(ok, err)
        self.assertEqual(tuple(mesh.vertices[2].co), (3.0, 3.0, 3.0))

    def test_curve_eval_uuid_returns_clean_false(self):
        curve_data = self.bpy.data.curves.new("CurveData")
        obj, obj_uuid = self._new_with_uuid(self.bpy.data.objects, "CurveObj", data=curve_data)
        obj.type = "CURVE"
        ok, err, mesh, out_uuid = self.writer.apply_mesh_vertices_write(
            {"mesh_uuid": f"{obj_uuid}:eval", "vertex_count": 3},
            self.shm_cache,
        )
        self.assertFalse(ok)
        self.assertIn("Mesh not found", err)
        self.assertIsNone(mesh)
        self.assertEqual(out_uuid, f"{obj_uuid}:eval")

    # ------------------------------------------------------------------
    # 2. apply_mesh_data_write pre-validation + orphan cleanup + rollback
    # ------------------------------------------------------------------
    def _assert_no_meshes_or_owners(self, mesh_uuid):
        self.assertEqual(len(self.bpy.data.meshes), 0)
        self.assertNotIn(mesh_uuid, self.uuid_owners)
        self.assertNotIn(mesh_uuid, self.writer._UUID_INDEX)

    def test_mesh_data_foreach_set_uses_unsigned_uint32_buffers(self):
        mesh_uuid = str(uuid4())
        base_payload = _triangle_payload()
        ok, err, mesh, _ = self.writer.apply_mesh_data_write(
            {
                "mesh_uuid": mesh_uuid,
                "create_if_missing": True,
                "vertex_count": 3,
                "index_count": 3,
                "_payload_bytes": base_payload,
            },
            self.shm_cache,
            self.uuid_owners,
            self.scene,
        )
        self.assertTrue(ok, err)

        from unittest import mock

        seen = []

        def spy_poly(poly_self, prop, values):
            seen.append((prop, getattr(values, "typecode", None), str(getattr(values, "dtype", ""))))
            return [setattr(p, prop, int(v)) for p, v in zip(poly_self._items, values)]

        def spy_loop(loop_self, prop, values):
            seen.append((prop, getattr(values, "typecode", None), str(getattr(values, "dtype", ""))))
            return [setattr(l, prop, int(v)) for l, v in zip(loop_self._items, values)]

        payload = base_payload + struct.pack("<I", 2)
        with mock.patch.object(type(mesh.polygons), "foreach_set", spy_poly), mock.patch.object(
            type(mesh.loops), "foreach_set", spy_loop
        ):
            ok, err, _, _ = self.writer.apply_mesh_data_write(
                {
                    "mesh_uuid": mesh_uuid,
                    "vertex_count": 3,
                    "index_count": 3,
                    "material_indices_bytes": 4,
                    "_payload_bytes": payload,
                },
                self.shm_cache,
                self.uuid_owners,
                self.scene,
            )
        self.assertTrue(ok, err)
        by_prop = {prop: (typecode, dtype) for prop, typecode, dtype in seen}
        for prop in ("loop_start", "loop_total", "material_index", "vertex_index"):
            typecode, dtype = by_prop[prop]
            self.assertTrue(typecode == "I" or dtype == "uint32", f"{prop} got {typecode}/{dtype}")

    def test_mesh_data_invalid_vertex_count_creates_no_orphan(self):
        mesh_uuid = str(uuid4())
        ok, err, _, _ = self.writer.apply_mesh_data_write(
            {
                "mesh_uuid": mesh_uuid,
                "create_if_missing": True,
                "vertex_count": -3,
                "index_count": 3,
                "_payload_bytes": b"",
            },
            self.shm_cache,
            self.uuid_owners,
            self.scene,
        )
        self.assertFalse(ok)
        self.assertIn("vertex_count", err)
        self._assert_no_meshes_or_owners(mesh_uuid)

    def test_mesh_data_short_payload_creates_no_orphan(self):
        mesh_uuid = str(uuid4())
        ok, err, _, _ = self.writer.apply_mesh_data_write(
            {
                "mesh_uuid": mesh_uuid,
                "create_if_missing": True,
                "vertex_count": 3,
                "index_count": 3,
                "_payload_bytes": b"\x00" * 10,
            },
            self.shm_cache,
            self.uuid_owners,
            self.scene,
        )
        self.assertFalse(ok)
        self.assertIn("shared memory payload", err)
        self._assert_no_meshes_or_owners(mesh_uuid)

    def test_mesh_data_index_out_of_range_creates_no_orphan(self):
        mesh_uuid = str(uuid4())
        payload = _triangle_payload(indices=(0, 1, 9))
        ok, err, _, _ = self.writer.apply_mesh_data_write(
            {
                "mesh_uuid": mesh_uuid,
                "create_if_missing": True,
                "vertex_count": 3,
                "index_count": 3,
                "_payload_bytes": payload,
            },
            self.shm_cache,
            self.uuid_owners,
            self.scene,
        )
        self.assertFalse(ok)
        self.assertIn("out of range", err)
        self._assert_no_meshes_or_owners(mesh_uuid)

    def test_mesh_data_non_multiple_of_3_index_count_no_orphan(self):
        mesh_uuid = str(uuid4())
        ok, _, _, _ = self.writer.apply_mesh_data_write(
            {
                "mesh_uuid": mesh_uuid,
                "create_if_missing": True,
                "vertex_count": 3,
                "index_count": 2,
                "indices_bytes": 8,
                "_payload_bytes": struct.pack("<12fI", *([0.0] * 12), 0),
            },
            self.shm_cache,
            self.uuid_owners,
            self.scene,
        )
        self.assertFalse(ok)
        self._assert_no_meshes_or_owners(mesh_uuid)

    def test_mesh_data_post_create_failure_removes_created_mesh_and_object(self):
        mesh_uuid = str(uuid4())
        obj_uuid = str(uuid4())
        # Force object link failure after custom_properties succeeded to test cleanup path.
        self.scene.collection.objects.link = lambda obj: (_ for _ in ()).throw(RuntimeError("link denied"))
        ok, err, _, out_uuid = self.writer.apply_mesh_data_write(
            {
                "mesh_uuid": mesh_uuid,
                "create_if_missing": True,
                "create_object": True,
                "object_uuid": obj_uuid,
                "vertex_count": 3,
                "index_count": 3,
                "_payload_bytes": _triangle_payload(),
            },
            self.shm_cache,
            self.uuid_owners,
            self.scene,
        )
        self.assertFalse(ok)
        self.assertIn("link denied", err)
        self.assertEqual(out_uuid, mesh_uuid)
        self._assert_no_meshes_or_owners(mesh_uuid)
        self.assertEqual(len(self.bpy.data.objects), 0)
        self.assertNotIn(obj_uuid, self.uuid_owners)
        self.assertNotIn(obj_uuid, self.writer._UUID_INDEX)
        self.assertEqual(self.scene.collection.objects.linked, [])

    def test_mesh_data_custom_props_failure_on_new_mesh_cleans_up(self):
        mesh_uuid = str(uuid4())
        ok, err, _, _ = self.writer.apply_mesh_data_write(
            {
                "mesh_uuid": mesh_uuid,
                "create_if_missing": True,
                "vertex_count": 3,
                "index_count": 3,
                "_payload_bytes": _triangle_payload(),
                "custom_properties": {"bad": BadPropValue()},
            },
            self.shm_cache,
            self.uuid_owners,
            self.scene,
        )
        self.assertFalse(ok)
        self._assert_no_meshes_or_owners(mesh_uuid)
        self.assertEqual(len(self.bpy.data.meshes.removed), 1)

    def test_mesh_data_existing_mesh_mid_write_failure_restores_arrays(self):
        mesh, mesh_uuid = self._new_with_uuid(self.bpy.data.meshes, "ExistingMesh")
        mesh.vertices.add(3)
        mesh.vertices.foreach_set("co", [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0])
        mesh.loops.add(3)
        mesh.loops.foreach_set("vertex_index", [0, 1, 2])
        mesh.polygons.add(1)
        mesh.polygons.foreach_set("loop_start", [0])
        mesh.polygons.foreach_set("loop_total", [3])
        mesh.polygons.foreach_set("material_index", [2])
        uv = mesh.uv_layers.new(name="UVMap")
        uv.uv.foreach_set("vector", [0.1, 0.2, 0.3, 0.4, 0.5, 0.6])
        ca = mesh.color_attributes.new(name="Col", type="FLOAT_COLOR", domain="POINT")
        ca.data.foreach_set("color", [0.1] * 12)
        mesh.normals_split_custom_set([(0.0, 1.0, 0.0)] * 3)
        mesh.update()
        self.uuid_owners[mesh_uuid] = mesh.as_pointer()

        ok, err, out_mesh, out_uuid = self.writer.apply_mesh_data_write(
            {
                "mesh_uuid": mesh_uuid,
                "vertex_count": 3,
                "index_count": 3,
                "_payload_bytes": _triangle_payload(vertices=(9.0, 9.0, 9.0) * 3),
                "custom_properties": {"bad": BadPropValue()},
            },
            self.shm_cache,
            self.uuid_owners,
            self.scene,
        )
        self.assertFalse(ok)
        self.assertIn("previous geometry restored", err)
        self.assertIs(out_mesh, mesh)
        self.assertEqual(out_uuid, mesh_uuid)
        self.assertIn(mesh, list(self.bpy.data.meshes))
        self.assertEqual(len(mesh.vertices), 3)
        co_out = [0.0] * 9
        mesh.vertices.foreach_get("co", co_out)
        self.assertEqual(co_out, [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0])
        mi_out = [0]
        mesh.polygons.foreach_get("material_index", mi_out)
        self.assertEqual(mi_out, [2])
        uv_vals = mesh.uv_layers.get("UVMap").uv.values
        for got, expected in zip(uv_vals, [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]):
            self.assertAlmostEqual(got, expected, places=6)
        for got in mesh.color_attributes.get("Col").data.values:
            self.assertAlmostEqual(got, 0.1, places=6)
        self.assertEqual(mesh._custom_normals_value, [(0.0, 1.0, 0.0)] * 3)
        self.assertEqual(self.uuid_owners[mesh_uuid], mesh.as_pointer())

    # ------------------------------------------------------------------
    # 3. Atomic material / modifier / object transform writes
    # ------------------------------------------------------------------
    def test_material_invalid_metallic_and_base_color_do_not_mutate(self):
        mat, muuid = self._new_with_uuid(self.bpy.data.materials, "Mat")
        mat.metallic = 0.25
        mat.roughness = 0.4
        mat.diffuse_color = (0.2, 0.3, 0.4, 1.0)
        mat["keep"] = 1

        ok, err, _, _ = self.writer.apply_material_write(
            {"material_uuid": muuid, "name": "Renamed", "metallic": "abc"}, self.uuid_owners
        )
        self.assertFalse(ok)
        self.assertIn("metallic", err.lower())
        self.assertEqual(mat.name, "Mat")
        self.assertEqual(mat.metallic, 0.25)
        self.assertEqual(mat.roughness, 0.4)

        ok, _, _, _ = self.writer.apply_material_write(
            {"material_uuid": muuid, "name": "Renamed", "base_color": [1.0, 0.5]}, self.uuid_owners
        )
        self.assertFalse(ok)
        self.assertEqual(mat.name, "Mat")
        self.assertEqual(mat.diffuse_color, (0.2, 0.3, 0.4, 1.0))

    def test_material_custom_props_failure_rolls_back_all_fields_and_sockets(self):
        mat, muuid = self._new_with_uuid(self.bpy.data.materials, "Mat")
        mat.use_nodes = True
        mat.metallic = 0.1
        mat.roughness = 0.2
        mat.diffuse_color = (0.3, 0.4, 0.5, 1.0)
        mat["keep"] = 10
        principled = self.writer._find_principled_bsdf(mat)
        old_bc = tuple(principled.inputs.get("Base Color").default_value)
        old_met = principled.inputs.get("Metallic").default_value
        old_rgh = principled.inputs.get("Roughness").default_value

        ok, err, _, _ = self.writer.apply_material_write(
            {
                "material_uuid": muuid,
                "name": "ChangedName",
                "base_color": [0.9, 0.8, 0.7, 1.0],
                "metallic": 0.99,
                "roughness": 0.88,
                "custom_properties": {"keep": 99, "new_key": 5, "bad": BadPropValue()},
            },
            self.uuid_owners,
        )
        self.assertFalse(ok)
        self.assertIn("Invalid custom property", err)
        self.assertEqual(mat.name, "Mat")
        self.assertEqual(tuple(mat.diffuse_color), (0.3, 0.4, 0.5, 1.0))
        self.assertEqual(mat.metallic, 0.1)
        self.assertEqual(mat.roughness, 0.2)
        self.assertEqual(tuple(principled.inputs.get("Base Color").default_value), old_bc)
        self.assertEqual(principled.inputs.get("Metallic").default_value, old_met)
        self.assertEqual(principled.inputs.get("Roughness").default_value, old_rgh)
        self.assertEqual(mat["keep"], 10)
        self.assertNotIn("new_key", mat)
        self.assertNotIn("bad", mat)
        self.assertGreaterEqual(mat._update_tags, 1)

    def test_material_create_if_missing_failure_cleans_created_material(self):
        muuid = str(uuid4())
        ok, _, out_mat, _ = self.writer.apply_material_write(
            {
                "material_uuid": muuid,
                "create_if_missing": True,
                "name": "TempMat",
                "metallic": 0.7,
                "custom_properties": {"bad": BadPropValue()},
            },
            self.uuid_owners,
        )
        self.assertFalse(ok)
        self.assertIsNone(out_mat)
        self.assertEqual(len(self.bpy.data.materials), 0)
        self.assertNotIn(muuid, self.uuid_owners)

    def test_modifier_add_failure_removes_created_modifier(self):
        obj, obj_uuid = self._new_with_uuid(self.bpy.data.objects, "Cube")
        ok, err, _, _, _ = self.writer.apply_modifier_write(
            {
                "object_uuid": obj_uuid,
                "action": "ADD",
                "modifier_type": "SUBSURF",
                "properties": {"levels": 4, "not_a_real_property": 1},
            },
            self.uuid_owners,
            self.scene,
        )
        self.assertFalse(ok)
        self.assertIn("Unknown modifier property", err)
        self.assertEqual(len(obj.modifiers), 0)

    def test_modifier_update_failure_restores_fields(self):
        obj, obj_uuid = self._new_with_uuid(self.bpy.data.objects, "Cube")
        mod = obj.modifiers.new(name="Sub", type="SUBSURF")
        mod.levels = 2
        ok, err, _, _, _ = self.writer.apply_modifier_write(
            {
                "object_uuid": obj_uuid,
                "action": "UPDATE",
                "name": "Sub",
                "new_name": "HalfRenamed",
                "show_viewport": False,
                "properties": {"levels": 7, "bad_prop": 1},
            },
            self.uuid_owners,
            self.scene,
        )
        self.assertFalse(ok)
        self.assertEqual(mod.name, "Sub")
        self.assertEqual(mod.levels, 2)
        self.assertTrue(mod.show_viewport)

    def test_object_transform_shared_material_slots_and_no_shrink(self):
        mesh, _ = self._new_with_uuid(self.bpy.data.meshes, "SharedMesh")
        m1, _ = self._new_with_uuid(self.bpy.data.materials, "M1")
        m2, _ = self._new_with_uuid(self.bpy.data.materials, "M2")
        m_new, m_new_uuid = self._new_with_uuid(self.bpy.data.materials, "MNew")
        mesh.materials.append(m1)
        mesh.materials.append(m2)

        obj_a = self.bpy.data.objects.new(name="ObjA", object_data=mesh)
        obj_b = self.bpy.data.objects.new(name="ObjB", object_data=mesh)
        obj_a.type = obj_b.type = "MESH"
        a_uuid, b_uuid = str(uuid4()), str(uuid4())
        obj_a[UUID_PROPERTY] = a_uuid
        obj_b[UUID_PROPERTY] = b_uuid

        # Object B stays untouched when Object A switches to OBJECT-linked materials.
        ok, err, _, _ = self.writer.apply_object_transform_write(
            {"object_uuid": a_uuid, "material_uuids": [m_new_uuid]}
        )
        self.assertTrue(ok, err)
        self.assertEqual(len(obj_a.material_slots), 2)
        self.assertEqual(obj_a.material_slots[0].link, "OBJECT")
        self.assertIs(obj_a.material_slots[0].material, m_new)
        self.assertIs(obj_a.material_slots[1].material, m2)

        self.assertEqual(obj_b.material_slots[0].link, "DATA")
        self.assertIs(obj_b.material_slots[0].material, m1)
        self.assertIs(obj_b.material_slots[1].material, m2)
        self.assertEqual(list(mesh.materials), [m1, m2])

        # Longer list never overflows or expands slots.
        ok, _, _, _ = self.writer.apply_object_transform_write(
            {"object_uuid": a_uuid, "material_uuids": [m_new_uuid, str(m2.get(UUID_PROPERTY)), str(uuid4()), "x", "y"]}
        )
        self.assertTrue(ok)
        self.assertEqual(len(obj_a.material_slots), 2)
        self.assertEqual(len(obj_b.material_slots), 2)

    def test_object_transform_none_slot_and_custom_props_rollback(self):
        mesh, _ = self._new_with_uuid(self.bpy.data.meshes, "SharedMesh")
        m1, _ = self._new_with_uuid(self.bpy.data.materials, "M1")
        mesh.materials.append(m1)
        obj = self.bpy.data.objects.new(name="ObjA", object_data=mesh)
        obj_uuid = str(uuid4())
        obj[UUID_PROPERTY] = obj_uuid
        obj["keep"] = 7

        ok, _, _, _ = self.writer.apply_object_transform_write(
            {"object_uuid": obj_uuid, "material_uuids": [None]}
        )
        self.assertTrue(ok)
        self.assertEqual(obj.material_slots[0].link, "OBJECT")
        self.assertIsNone(obj.material_slots[0].material)
        self.assertIs(mesh.materials[0], m1)

        # Custom properties failure rolls back name, matrix, slots, and props.
        ok2, err2, _, _ = self.writer.apply_object_transform_write(
            {
                "object_uuid": obj_uuid,
                "name": "ShouldRevert",
                "matrix_world": [1.0, 0.0, 0.0, 5.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0],
                "material_uuids": [""],
                "custom_properties": {"keep": 99, "bad": BadPropValue()},
            }
        )
        self.assertFalse(ok2)
        self.assertEqual(obj.name, "ObjA")
        self.assertEqual(obj.matrix_world, FakeMatrix.identity())
        self.assertEqual(obj.material_slots[0].link, "OBJECT")
        self.assertIsNone(obj.material_slots[0].material)
        self.assertEqual(obj["keep"], 7)
        self.assertGreaterEqual(obj._update_tags, 1)
        self.assertIs(mesh.materials[0], m1)

        # Pre-validation of matrix_world: bad matrix returns False before touching name.
        ok3, _, _, _ = self.writer.apply_object_transform_write(
            {"object_uuid": obj_uuid, "name": "ShouldNotApply", "matrix_world": [1.0, 2.0]}
        )
        self.assertFalse(ok3)
        self.assertEqual(obj.name, "ObjA")

    # ------------------------------------------------------------------
    # 4. apply_custom_properties_write SCENE + apply_world_write use_nodes
    # ------------------------------------------------------------------
    def test_custom_properties_scene_by_uuid_and_missing_uuid(self):
        s1 = self.scene
        s2 = self.bpy.data.scenes.new(name="SecondScene")
        s2_uuid = str(uuid4())
        s2[UUID_PROPERTY] = s2_uuid

        ok, err, target, out_uuid = self.writer.apply_custom_properties_write(
            {"target_type": "SCENE", "uuid": s2_uuid, "custom_properties": {"lod": 3}},
            s1,
        )
        self.assertTrue(ok, err)
        self.assertIs(target, s2)
        self.assertEqual(s2["lod"], 3)
        self.assertNotIn("lod", s1)

        ok2, err2, target2, _ = self.writer.apply_custom_properties_write(
            {"target_type": "SCENE", "uuid": str(uuid4()), "custom_properties": {"lod": 9}},
            s1,
        )
        self.assertFalse(ok2)
        self.assertIn("Scene not found for uuid", err2)
        self.assertIsNone(target2)
        self.assertNotIn("lod", s1)

        # No uuid falls back to the supplied scene.
        ok3, _, target3, _ = self.writer.apply_custom_properties_write(
            {"target_type": "SCENE", "custom_properties": {"lod": 1}}, s1
        )
        self.assertTrue(ok3)
        self.assertIs(target3, s1)
        self.assertEqual(s1["lod"], 1)

    def test_world_strength_and_env_require_nodes(self):
        world = self.bpy.data.worlds.new("World")
        wuuid = str(uuid4())
        world[UUID_PROPERTY] = wuuid
        world.use_nodes = False

        ok, err, _, _ = self.writer.apply_world_write(
            {"world_uuid": wuuid, "strength": 2.0}, self.scene
        )
        self.assertFalse(ok)
        self.assertIn("use_nodes is False", err)

        ok2, err2, _, _ = self.writer.apply_world_write(
            {"world_uuid": wuuid, "environment_texture": "C:/env/studio.hdr"}, self.scene
        )
        self.assertFalse(ok2)
        self.assertIn("use_nodes", err2)

        # Enabling use_nodes in the same command must succeed and write strength.
        ok3, err3, _, _ = self.writer.apply_world_write(
            {"world_uuid": wuuid, "use_nodes": True, "strength": 3.25}, self.scene
        )
        self.assertTrue(ok3, err3)
        self.assertTrue(world.use_nodes)
        bg = _find_background_node(world)
        self.assertIsNotNone(bg)
        self.assertEqual(bg.inputs.get("Strength").default_value, 3.25)

    # ------------------------------------------------------------------
    # 5. WRITE_RNA_PROPERTY reserved key protection
    # ------------------------------------------------------------------
    def test_rna_property_cannot_change_reserved_uuid_keys(self):
        obj, ouuid = self._new_with_uuid(self.bpy.data.objects, "Cube")
        for path in ('["_live_link_uuid"]', "['_live_link_uuid']"):
            ok, err, _, _, _ = self.writer.apply_rna_property(
                {"target_type": "OBJECT", "uuid": ouuid, "data_path": path, "value": str(uuid4())},
                self.scene,
            )
            self.assertFalse(ok, path)
            self.assertIn("_live_link_uuid", err)
            self.assertEqual(obj[UUID_PROPERTY], ouuid)

        ok_ui, _, _, _, _ = self.writer.apply_rna_property(
            {"target_type": "OBJECT", "uuid": ouuid, "data_path": '["_RNA_UI"]', "value": {}},
            self.scene,
        )
        self.assertFalse(ok_ui)

        # Normal custom properties and normal attributes still work.
        ok2, err2, _, _, val = self.writer.apply_rna_property(
            {"target_type": "OBJECT", "uuid": ouuid, "data_path": '["custom_score"]', "value": 42},
            self.scene,
        )
        self.assertTrue(ok2, err2)
        self.assertEqual(obj["custom_score"], 42)
        self.assertEqual(val, 42)
        self.assertEqual(obj[UUID_PROPERTY], ouuid)

    # ------------------------------------------------------------------
    # 6. Text block write with explicit text_uuid
    # ------------------------------------------------------------------
    def test_text_block_explicit_new_uuid_does_not_overwrite_same_name_text(self):
        existing = self.bpy.data.texts.new("script.py")
        old_uuid = str(uuid4())
        existing[UUID_PROPERTY] = old_uuid
        existing.clear()
        existing.write("ORIGINAL CONTENT")

        new_uuid = str(uuid4())
        ok, err, text_block, out_uuid, info = self.writer.apply_text_block_write(
            {"text_uuid": new_uuid, "name": "script.py", "text": "NEW CONTENT"},
            self.shm_cache,
            self.uuid_owners,
        )
        self.assertTrue(ok, err)
        self.assertIsNot(text_block, existing)
        self.assertEqual(existing.as_string(), "ORIGINAL CONTENT")
        self.assertEqual(existing[UUID_PROPERTY], old_uuid)
        self.assertEqual(text_block.as_string(), "NEW CONTENT")
        self.assertEqual(text_block[UUID_PROPERTY], new_uuid)
        self.assertEqual(out_uuid, new_uuid)
        self.assertEqual(len(self.bpy.data.texts), 2)
        self.assertEqual(info["length"], len("NEW CONTENT"))

        # Without text_uuid, name fallback still updates the existing text block.
        ok2, _, tb2, _, _ = self.writer.apply_text_block_write(
            {"name": "script.py", "text": "APPENDED_OR_REPLACED"},
            self.shm_cache,
            self.uuid_owners,
        )
        self.assertTrue(ok2)
        self.assertIs(tb2, existing)
        self.assertEqual(len(self.bpy.data.texts), 2)

    # ------------------------------------------------------------------
    # 9. Image mailbox isolated per mode
    # ------------------------------------------------------------------
    def test_read_image_pixels_mailbox_key_includes_mode(self):
        image = self.bpy.data.images.new("Tex")
        iuuid = str(uuid4())
        image[UUID_PROPERTY] = iuuid
        mailbox = FakeMailbox()
        control = SimpleNamespace(mailboxes=mailbox)

        descriptors = []
        for mode in ("rgba8", "rgba32f", "packed"):
            ok, err, out_uuid, result = self.writer.apply_read_image_pixels(
                {"image_uuid": iuuid, "mode": mode}, control
            )
            self.assertTrue(ok, err)
            self.assertEqual(out_uuid, iuuid)
            self.assertEqual(result["format"], mode)
            self.assertIs(result["shared_memory"], mailbox.calls[-1][2])
            descriptors.append(result["shared_memory"])

        keys = [call[0] for call in mailbox.calls]
        self.assertEqual(
            keys,
            [f"image:{iuuid}:rgba8", f"image:{iuuid}:rgba32f", f"image:{iuuid}:packed"],
        )
        self.assertEqual(len(set(keys)), 3)
        # Original ACK/result structure preserved.
        self.assertIn("width", result)
        self.assertIn("size", result)


if __name__ == "__main__":
    unittest.main()
