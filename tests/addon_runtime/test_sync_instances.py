"""Offline tests for collection pointer-set change detection and instance_names cache."""

from __future__ import annotations

import unittest
from unittest import mock

import _bootstrap
from _bootstrap import FakeCollection, FakeID, bpy, load_module

sync_instances = load_module("sync_instances")


class _RecordingControl:
    def __init__(self):
        self.messages = []

    def publish(self, payload, *args, **kwargs):
        self.messages.append(dict(payload))


def _fake_material_payload(mat):
    return {
        "material_uuid": f"mat-{mat.as_pointer()}",
        "event": "MATERIAL_UPDATE",
        "name": mat.name,
        "base_color": [1.0, 1.0, 1.0, 1.0],
        "metallic": 0.0,
        "roughness": 0.5,
        "use_nodes": False,
    }


class CollectionMembershipChangeTests(unittest.TestCase):
    def setUp(self):
        self.syncer = sync_instances.RenderInstancesSyncer()
        self.m1 = FakeID("Mat1")
        self.m2 = FakeID("Mat2")
        bpy.data.materials = FakeCollection([self.m1, self.m2])
        bpy.data.images = FakeCollection()
        bpy.data.lights = FakeCollection()
        bpy.data.armatures = FakeCollection()
        self.scene = FakeID("Scene", objects=FakeCollection())
        self.control = _RecordingControl()

    def test_same_count_delete_and_add_emits_material_delete(self):
        with mock.patch.object(sync_instances, "collect_material_update", side_effect=_fake_material_payload):
            # Initial baseline sync.
            self.syncer.sync_materials(self.control, {}, full_snapshot=False)
            self.assertIn("mat-" + str(self.m1.as_pointer()), self.syncer.known_materials)

            # Steady state: detect_collection_size_changes must NOT set full dirty.
            self.syncer.clear_dirty()
            self.syncer.detect_collection_size_changes(self.scene, 0)
            self.assertFalse(self.syncer.dirty_materials_full)

            # Same window: delete m1 and add m3 -> len stays 2, member pointers change.
            m3 = FakeID("Mat3")
            bpy.data.materials[:] = [self.m2, m3]
            self.assertEqual(len(bpy.data.materials), 2)
            self.syncer.detect_collection_size_changes(self.scene, 0)
            self.assertTrue(self.syncer.dirty_materials_full)

            self.control.messages.clear()
            published = self.syncer.flush_materials(self.control, {})
            self.assertTrue(published)
            deletes = [m for m in self.control.messages if m["event"] == "MATERIAL_DELETE"]
            self.assertEqual(deletes, [{"event": "MATERIAL_DELETE", "material_uuid": f"mat-{self.m1.as_pointer()}"}])

            # After sync, pointer cache is updated so a subsequent tick doesn't re-flag full.
            self.syncer.detect_collection_size_changes(self.scene, 0)
            self.assertFalse(self.syncer.dirty_materials_full)

    def test_pointer_change_flags_for_other_collections(self):
        for attr, flag in (
            ("images", "dirty_images_full"),
            ("lights", "dirty_lights_full"),
            ("armatures", "dirty_armatures_full"),
        ):
            with self.subTest(attr=attr):
                items = [FakeID(f"{attr}-0"), FakeID(f"{attr}-1")]
                setattr(bpy.data, attr, FakeCollection(items))
                setattr(self.syncer, f"last_{attr}_count", 2)
                setattr(self.syncer, f"last_{attr}_pointers", {d.as_pointer() for d in items})
                # Replace index 0 with new pointer, keeping len == 2.
                items[0] = FakeID(f"{attr}-new")
                self.syncer.clear_dirty()
                self.syncer.detect_collection_size_changes(self.scene, 0)
                self.assertTrue(getattr(self.syncer, flag))

    def test_instance_names_lifecycle_reset(self):
        self.assertEqual(self.syncer.instance_names, {})
        self.syncer.instance_names["uuid-1"] = "Cube"
        self.syncer.reset()
        self.assertEqual(self.syncer.instance_names, {})
        self.assertIsNone(self.syncer.last_material_pointers)


if __name__ == "__main__":
    unittest.main()
