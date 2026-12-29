"""Offline tests for LiveLinkRuntime fixes and panel subscription label formatting."""

from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest import mock

import _bootstrap
from _bootstrap import FakeCollection, FakeID, bpy, load_module

runtime_mod = load_module("runtime")
panel_mod = load_module("panel")
transport = load_module("transport")

IDENTITY = (
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 1.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
)


def make_object(name="Cube", obj_uuid=None):
    mesh_data = FakeID(f"{name}Data", shape_keys=None, materials=[])
    obj = FakeID(
        name,
        type="MESH",
        data=mesh_data,
        modifiers=[],
        material_slots=[],
        matrix_world=IDENTITY,
        users_collection=[],
        hide_render=False,
        visible_camera=True,
        visible_diffuse=True,
        visible_glossy=True,
        visible_transmission=True,
        visible_shadow=True,
        visible_volume_scatter=True,
        is_shadow_catcher=False,
        is_holdout=False,
    )
    if obj_uuid:
        obj["_live_link_uuid"] = obj_uuid
    obj.visible_get = lambda view_layer=None: True
    obj.hide_get = lambda: False
    obj.evaluated_get = lambda depsgraph: obj
    return obj


class SnapshotBarrierTests(unittest.TestCase):
    def setUp(self):
        self.rt = runtime_mod.LiveLinkRuntime()
        self.scene = FakeID("Scene", objects=FakeCollection())
        self._old_scene = bpy.context.scene
        bpy.context.scene = self.scene
        bpy.context.evaluated_depsgraph_get = lambda: SimpleNamespace()
        self.addCleanup(lambda: setattr(bpy.context, "scene", self._old_scene))

        self.rt.control = mock.MagicMock()
        self.rt._scene_sync = mock.MagicMock()
        self.rt._instances_sync = mock.MagicMock()
        self.rt._geometry_sync = mock.MagicMock()
        self.rt._viewport_sync = mock.MagicMock()
        self.rt._ui_context_sync = mock.MagicMock()
        self.rt._sync_evaluated_instances = mock.MagicMock()
        self.rt._rebuild_dependency_maps = mock.MagicMock()

    def test_normal_completion_publishes_directed_barrier_only_to_satisfied_waiters(self):
        active = frozenset({
            transport.TOPIC_RENDER_GEOMETRY,
            transport.TOPIC_RENDER_INSTANCES,
            transport.TOPIC_VIEWPORT,
        })
        self.rt.control.get_active_topics.return_value = active
        waiter_a, waiter_b = object(), object()
        self.rt._snapshot_waiters[waiter_a] = frozenset({transport.TOPIC_RENDER_GEOMETRY})
        # waiter_b needs viewport too, which is not in this batch's target topics.
        self.rt._snapshot_waiters[waiter_b] = frozenset({transport.TOPIC_RENDER_GEOMETRY, transport.TOPIC_VIEWPORT})
        with mock.patch.object(runtime_mod, "ensure_all_uuids_and_owners", return_value=({}, {})), mock.patch.object(
            runtime_mod, "set_uuid_index"
        ):
            self.rt.publish_scene_snapshot(topics={transport.TOPIC_RENDER_GEOMETRY})

        calls = self.rt.control.publish.call_args_list
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0].args[0],
            {"event": "SCENE_SNAPSHOT_COMPLETE", "topics": [transport.TOPIC_RENDER_GEOMETRY]},
        )
        self.assertIs(calls[0].kwargs["target_client"], waiter_a)
        self.assertNotIn(waiter_a, self.rt._snapshot_waiters)
        self.assertIn(waiter_b, self.rt._snapshot_waiters)
        self.assertIn(transport.TOPIC_VIEWPORT, self.rt._pending_snapshot_topics)
        self.assertTrue(self.rt._snapshot_pending)

    def test_no_waiters_does_not_broadcast_partial_barrier(self):
        active = frozenset({transport.TOPIC_RENDER_GEOMETRY})
        self.rt.control.get_active_topics.return_value = active
        with mock.patch.object(runtime_mod, "ensure_all_uuids_and_owners", return_value=({}, {})), mock.patch.object(
            runtime_mod, "set_uuid_index"
        ):
            self.rt.publish_scene_snapshot(topics=active)
        self.rt.control.publish.assert_not_called()

    def test_broadcast_complete_only_for_explicit_global_flag(self):
        active = frozenset({transport.TOPIC_RENDER_GEOMETRY})
        self.rt.control.get_active_topics.return_value = active
        self.rt._snapshot_waiters[object()] = active
        with mock.patch.object(runtime_mod, "ensure_all_uuids_and_owners", return_value=({}, {})), mock.patch.object(
            runtime_mod, "set_uuid_index"
        ):
            self.rt.publish_scene_snapshot(topics=active, broadcast_complete=True)
        self.assertEqual(len(self.rt.control.publish.call_args_list), 1)
        self.rt.control.publish.assert_called_with({"event": "SCENE_SNAPSHOT_COMPLETE", "topics": sorted(active)})
        self.assertEqual(self.rt._snapshot_waiters, {})

    def test_empty_target_topics_sends_directed_empty_barrier_to_waiters(self):
        self.rt.control.get_active_topics.return_value = frozenset()
        self.rt._pending_snapshot_topics = {transport.TOPIC_RENDER_GEOMETRY}
        waiter = object()
        self.rt._snapshot_waiters[waiter] = frozenset({transport.TOPIC_RENDER_GEOMETRY})
        self.rt.publish_scene_snapshot(topics=[transport.TOPIC_RENDER_GEOMETRY])
        self.rt.control.publish.assert_called_once_with(
            {"event": "SCENE_SNAPSHOT_COMPLETE", "topics": []}, target_client=waiter
        )
        self.assertEqual(self.rt._snapshot_waiters, {})
        self.assertFalse(self.rt._snapshot_pending)

    def test_history_transition_or_missing_scene_defers_without_barrier(self):
        self.rt._history_transition = True
        self.rt.publish_scene_snapshot()
        self.rt.control.publish.assert_not_called()
        self.assertTrue(self.rt._snapshot_pending)

        self.rt._history_transition = False
        self.rt._snapshot_pending = False
        bpy.context.scene = None
        self.rt.publish_scene_snapshot()
        self.rt.control.publish.assert_not_called()
        self.assertTrue(self.rt._snapshot_pending)


class LoadAndSceneSwitchCleanupTests(unittest.TestCase):
    def test_on_load_post_purges_mesh_delete_before_mailbox_clear_and_snapshot(self):
        rt = runtime_mod.LiveLinkRuntime()
        rt._registered = True
        rt.control = mock.MagicMock()
        rt.control.get_active_topics.return_value = frozenset({transport.TOPIC_RENDER_GEOMETRY})
        rt._update_session_file = mock.MagicMock()
        rt.publish_scene_snapshot = mock.MagicMock()

        order = []
        rt.control.purge_events.side_effect = lambda ev: order.append(("purge", ev)) or 0
        rt.control.mailboxes.clear.side_effect = lambda: order.append(("clear",))
        rt.publish_scene_snapshot.side_effect = lambda **_kw: order.append(("snapshot",))

        old_timers = bpy.app.timers
        from _bootstrap import FakeTimers
        bpy.app.timers = FakeTimers()
        try:
            with mock.patch.object(runtime_mod, "runtime", rt), mock.patch.object(
                runtime_mod, "ensure_all_uuids_and_owners", return_value=({}, {})
            ), mock.patch.object(runtime_mod, "set_uuid_index"):
                runtime_mod.on_load_post(None)
        finally:
            bpy.app.timers = old_timers

        self.assertEqual(order[0], ("purge", {"MESH_DELETE"}))
        self.assertEqual(order[1], ("clear",))
        self.assertEqual(order[2], ("snapshot",))


class TimerOverflowRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.rt = runtime_mod.LiveLinkRuntime()
        self.rt._registered = True
        self.rt._last_client_version = 0
        self.scene = FakeID("Scene", objects=FakeCollection())
        self._old_scene = bpy.context.scene
        bpy.context.scene = self.scene
        self.addCleanup(lambda: setattr(bpy.context, "scene", self._old_scene))
        self.rt._last_scene_pointer = self.scene.as_pointer()
        self.rt._last_scene_object_count = 0

        self.rt.control = mock.MagicMock()
        self.rt.control.pop_client_events.return_value = []
        self.rt.control.pop_disconnected_clients.return_value = []
        self.rt.control.next_command_with_client.return_value = (None, None)
        self.rt.control.client_version = 0
        self.rt.control.get_active_topics.return_value = frozenset({transport.TOPIC_RENDER_GEOMETRY})
        self.rt.control.consume_publish_overflow.return_value = True
        self.rt.publish_scene_snapshot = mock.MagicMock()

    def test_overflow_triggers_snapshot_and_throttles_within_quarter_second(self):
        clock = [10.0]
        with mock.patch.object(runtime_mod, "perf_counter", side_effect=lambda: clock[0]), mock.patch.object(
            runtime_mod, "_is_text_input_active", return_value=False
        ):
            # Tick 1: overflow consumed -> snapshot scheduled and executed in the same tick.
            self.rt.timer_tick()
            self.assertEqual(self.rt.publish_scene_snapshot.call_count, 1)
            self.assertFalse(self.rt._snapshot_pending)
            self.assertEqual(self.rt._last_overflow_snapshot_time, 10.0)

            # Tick 2 at +0.1s: overflow flag still consumed, but snapshot throttled.
            clock[0] = 10.1
            self.rt.timer_tick()
            self.assertEqual(self.rt.publish_scene_snapshot.call_count, 1)
            self.assertFalse(self.rt._snapshot_pending)

            # Tick 3 at +0.3s: throttle window elapsed -> snapshot again.
            clock[0] = 10.3
            self.rt.timer_tick()
            self.assertEqual(self.rt.publish_scene_snapshot.call_count, 2)

    def test_overflow_topics_include_geometry_and_instances_intersected_with_active(self):
        active = frozenset({transport.TOPIC_RENDER_GEOMETRY, transport.TOPIC_RENDER_INSTANCES})
        self.rt.control.get_active_topics.return_value = active
        seen_topics = []
        self.rt.publish_scene_snapshot.side_effect = lambda topics=None, **kw: seen_topics.append(set(topics or ()))
        with mock.patch.object(runtime_mod, "perf_counter", side_effect=lambda: 20.0), mock.patch.object(
            runtime_mod, "_is_text_input_active", return_value=False
        ):
            self.rt.timer_tick()
        self.assertEqual(seen_topics[0], {transport.TOPIC_RENDER_GEOMETRY, transport.TOPIC_RENDER_INSTANCES})

    def test_scene_datablock_switch_releases_image_mailboxes(self):
        self.rt._last_scene_pointer = self.scene.as_pointer() + 999
        self.rt.control.consume_publish_overflow.return_value = False
        self.rt._update_session_file = mock.MagicMock()
        self.rt._geometry_sync.clear_caches = mock.MagicMock()
        with mock.patch.object(runtime_mod, "_is_text_input_active", return_value=False):
            self.rt.timer_tick()
        self.rt.control.mailboxes.release_prefix.assert_called_once_with("image:")
        self.rt._geometry_sync.clear_caches.assert_called_once()
        self.assertTrue(self.rt._snapshot_pending or self.rt.publish_scene_snapshot.called)


class EchoFalseBroadcastTests(unittest.TestCase):
    def setUp(self):
        self.rt = runtime_mod.LiveLinkRuntime()
        self.rt.control = mock.MagicMock()
        self.rt.control.client_count.return_value = 2  # multi-client

    def _run(self, command, obj, obj_uuid="obj-1"):
        with mock.patch.object(
            runtime_mod, "apply_object_transform_write", return_value=(True, "", obj, obj_uuid)
        ):
            return self.rt._execute_single_write_command("client-sender", command, None, self.rt._instances_sync)

    def test_material_or_name_change_broadcasts_full_instance_update(self):
        mat = FakeID("NewMat")
        mat["_live_link_uuid"] = "mat-new-uuid"
        obj = make_object("RenamedCube", obj_uuid="obj-1")
        obj.material_slots = [SimpleNamespace(material=mat)]
        self.rt._instances_sync.instance_meshes["obj-1"] = "mesh-asset-1"

        result = self._run(
            {"event": "WRITE_OBJECT_TRANSFORM", "object_uuid": "obj-1", "material_uuids": ["mat-new-uuid"], "name": "RenamedCube"},
            obj,
        )
        self.assertTrue(result)
        self.rt.control.publish.assert_called_once()
        payload = self.rt.control.publish.call_args.args[0]
        self.assertEqual(payload["event"], "INSTANCE_UPDATE")
        self.assertEqual(payload["object_uuid"], "obj-1")
        self.assertEqual(payload["material_uuids"], ["mat-new-uuid"])
        self.assertEqual(payload["name"], "RenamedCube")
        self.assertEqual(payload["mesh_uuid"], "mesh-asset-1")
        self.assertEqual(len(payload["matrix_world"]), 16)
        self.assertIn("visible_viewport", payload)
        self.assertIn("source_uuid", payload)
        self.assertEqual(self.rt.control.publish.call_args.kwargs.get("exclude_client"), "client-sender")

    def test_name_only_change_broadcasts_instance_update_with_name(self):
        obj = make_object("JustRenamed", obj_uuid="obj-2")
        self._run({"event": "WRITE_OBJECT_TRANSFORM", "object_uuid": "obj-2", "name": "JustRenamed"}, obj, "obj-2")
        self.rt.control.publish.assert_called_once()
        payload = self.rt.control.publish.call_args.args[0]
        self.assertEqual(payload["event"], "INSTANCE_UPDATE")
        self.assertEqual(payload["name"], "JustRenamed")
        self.assertEqual(len(payload["matrix_world"]), 16)

    def test_pure_matrix_transform_keeps_object_transform_broadcast(self):
        obj = make_object("MatrixOnly", obj_uuid="obj-3")
        self._run({"event": "WRITE_OBJECT_TRANSFORM", "object_uuid": "obj-3", "matrix_world": list(IDENTITY[0]) * 4}, obj, "obj-3")
        self.rt.control.publish.assert_called_once()
        payload = self.rt.control.publish.call_args.args[0]
        self.assertEqual(payload["event"], "OBJECT_TRANSFORM")
        self.assertEqual(payload["object_uuid"], "obj-3")
        self.assertEqual(len(payload["matrix_world"]), 16)
        self.assertNotIn("name", payload)


class InstanceRenameTrackingTests(unittest.TestCase):
    def setUp(self):
        self.rt = runtime_mod.LiveLinkRuntime()
        self.rt.control = mock.MagicMock()
        self._old_scene = bpy.context.scene
        self._old_vl = getattr(bpy.context, "view_layer", None)
        bpy.context.view_layer = None
        self.addCleanup(lambda: setattr(bpy.context, "scene", self._old_scene))
        self.addCleanup(lambda: setattr(bpy.context, "view_layer", self._old_vl))

    def test_mesh_rename_emits_instance_update_once_and_cleans_removed_keys(self):
        obj = make_object("OriginalName", obj_uuid="obj-ren-1")
        evaluated = SimpleNamespace(original=obj)
        instance = SimpleNamespace(
            object=evaluated, is_instance=False, parent=None, persistent_id=(), matrix_world=IDENTITY
        )
        depsgraph = SimpleNamespace(object_instances=[instance], view_layer=None)
        scene = FakeID("Scene", objects=FakeCollection([obj]))
        bpy.context.scene = scene

        # Initial snapshot establishes instance_names.
        self.rt._sync_evaluated_instances(depsgraph, include_instances=True, include_geometry=False, scene=scene)
        inst_updates = [
            c.args[0] for c in self.rt.control.publish.call_args_list if c.args[0].get("event") == "INSTANCE_UPDATE"
        ]
        self.assertEqual(len(inst_updates), 1)
        self.assertEqual(inst_updates[0]["name"], "OriginalName")
        self.assertIn("obj-ren-1", self.rt._instances_sync.instance_names)

        # Unchanged second pass: no INSTANCE_UPDATE, no OBJECT_TRANSFORM.
        self.rt.control.publish.reset_mock()
        self.rt._sync_evaluated_instances(depsgraph, include_instances=True, include_geometry=False, scene=scene)
        self.rt.control.publish.assert_not_called()

        # Pure rename (matrix unchanged): emits INSTANCE_UPDATE with new name, not OBJECT_TRANSFORM.
        obj.name = "RenamedByUser"
        self.rt._sync_evaluated_instances(depsgraph, include_instances=True, include_geometry=False, scene=scene)
        events = [c.args[0] for c in self.rt.control.publish.call_args_list]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "INSTANCE_UPDATE")
        self.assertEqual(events[0]["name"], "RenamedByUser")
        self.assertEqual(self.rt._instances_sync.instance_names.get("obj-ren-1"), "RenamedByUser")

        # Instance removed -> instance_names rebuilt without stale entry, OBJECT_DELETE emitted.
        self.rt.control.publish.reset_mock()
        depsgraph.object_instances = []
        scene.objects = FakeCollection()
        self.rt._sync_evaluated_instances(depsgraph, include_instances=True, include_geometry=False, scene=scene)
        self.assertNotIn("obj-ren-1", self.rt._instances_sync.instance_names)
        deleted = [c.args[0] for c in self.rt.control.publish.call_args_list if c.args[0].get("event") == "OBJECT_DELETE"]
        self.assertEqual(len(deleted), 1)

    def test_render_only_second_pass_rename_also_emits_instance_update(self):
        # Object not in depsgraph.object_instances (viewport-hidden render-visible) uses second pass.
        obj = make_object("HiddenRender", obj_uuid="obj-hidden-1")
        depsgraph = SimpleNamespace(object_instances=[], view_layer=None)
        scene = FakeID("Scene", objects=FakeCollection([obj]))
        bpy.context.scene = scene

        with mock.patch.object(runtime_mod, "object_outliner_visibility", return_value=(False, True)):
            self.rt._sync_evaluated_instances(depsgraph, include_instances=True, include_geometry=False, scene=scene)
            first_names = [c.args[0]["name"] for c in self.rt.control.publish.call_args_list if c.args[0]["event"] == "INSTANCE_UPDATE"]
            self.assertEqual(first_names, ["HiddenRender"])

            self.rt.control.publish.reset_mock()
            obj.name = "HiddenRenamed"
            self.rt._sync_evaluated_instances(depsgraph, include_instances=True, include_geometry=False, scene=scene)
            events = [c.args[0] for c in self.rt.control.publish.call_args_list]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["event"], "INSTANCE_UPDATE")
            self.assertEqual(events[0]["name"], "HiddenRenamed")


class StartRollbackTests(unittest.TestCase):
    def setUp(self):
        # Clear global handler lists before each test.
        for name in ("depsgraph_update_post", "frame_change_post", "load_post", "save_post",
                     "undo_pre", "undo_post", "redo_pre", "redo_post"):
            getattr(bpy.app.handlers, name).clear()

    def _make_control_factory(self):
        created = []

        def factory(host, port, ring):
            c = mock.MagicMock()
            c.port = 45678
            c.stop.return_value = True
            c.get_client_ids.return_value = []
            c.pop_client_events.return_value = []
            created.append(c)
            return c

        return factory, created

    def test_failed_start_rolls_back_and_can_restart_cleanly(self):
        rt = runtime_mod.LiveLinkRuntime()
        factory, created_controls = self._make_control_factory()
        ring_instances = []

        class FakeRing:
            def __init__(self, size, name):
                self.total_size = size
                self.name = name
                self.closed = False
                ring_instances.append(self)

            def close(self):
                self.closed = True

        old_timers = bpy.app.timers
        from _bootstrap import FakeTimers
        fake_timers = FakeTimers()
        bpy.app.timers = fake_timers
        try:
            with mock.patch.object(runtime_mod, "ensure_all_uuids_and_owners", return_value=({}, {})), mock.patch.object(
                runtime_mod, "set_uuid_index"
            ), mock.patch.object(runtime_mod, "SharedMemoryRingBuffer", FakeRing), mock.patch.object(
                runtime_mod, "ControlChannel", side_effect=factory
            ), mock.patch.object(
                runtime_mod, "write_session"
            ), mock.patch.object(
                runtime_mod, "remove_session"
            ), mock.patch.object(
                runtime_mod, "clear_uuid_index"
            ):
                with mock.patch.object(rt, "publish_scene_snapshot", side_effect=[RuntimeError("boom"), None]) as snap:
                    with self.assertRaises(RuntimeError):
                        rt.start()

                    # Failed start must reset flags, remove handlers, and not leave timer/control/ring alive.
                    self.assertFalse(rt._registered)
                    self.assertFalse(rt._timer_registered)
                    self.assertNotIn(runtime_mod._timer_tick, fake_timers.registered)
                    self.assertIsNone(rt.control)
                    self.assertIsNone(rt.ring)
                    self.assertTrue(ring_instances[0].closed)
                    self.assertTrue(created_controls[0].stop.called)
                    for name in ("depsgraph_update_post", "frame_change_post", "load_post", "save_post",
                                 "undo_pre", "undo_post", "redo_pre", "redo_post"):
                        self.assertEqual(getattr(bpy.app.handlers, name), [], f"{name} should be rolled back")

                    # Second start succeeds and registers timer once.
                    rt.start()
                    self.assertTrue(rt._registered)
                    self.assertTrue(rt._timer_registered)
                    self.assertIn(runtime_mod._timer_tick, fake_timers.registered)
                    self.assertEqual(len(bpy.app.handlers.depsgraph_update_post), 1)
                    rt.start()  # idempotent when already registered
                    self.assertEqual(len(bpy.app.handlers.depsgraph_update_post), 1)

                rt.stop()
                self.assertFalse(rt._registered)
                self.assertNotIn(runtime_mod._timer_tick, fake_timers.registered)
        finally:
            bpy.app.timers = old_timers
            for name in ("depsgraph_update_post", "frame_change_post", "load_post", "save_post",
                         "undo_pre", "undo_post", "redo_pre", "redo_post"):
                getattr(bpy.app.handlers, name).clear()

    def test_stop_is_safe_when_half_initialized(self):
        rt = runtime_mod.LiveLinkRuntime()
        rt._registered = False
        rt.control = None
        rt.ring = None
        with mock.patch.object(runtime_mod, "remove_session"), mock.patch.object(runtime_mod, "clear_uuid_index"):
            rt.stop()
        self.assertFalse(rt._registered)


class PanelTopicsLabelTests(unittest.TestCase):
    def test_all_requires_full_core_topic_coverage(self):
        core = sorted(transport.ALL_TOPICS)
        self.assertEqual(panel_mod._format_topics_label(core), "all")
        self.assertEqual(panel_mod._format_topics_label(core + ["native_shader_trees"]), "all")
        # 5 topics with one missing core topic must NOT display "all".
        five_missing = core[:5]
        label = panel_mod._format_topics_label(five_missing)
        self.assertNotEqual(label, "all")
        self.assertEqual(label, ", ".join(five_missing))
        self.assertEqual(panel_mod._format_topics_label([]), "none")


if __name__ == "__main__":
    unittest.main()
