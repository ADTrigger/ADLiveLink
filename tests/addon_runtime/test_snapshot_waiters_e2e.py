"""End-to-end snapshot barrier isolation tests with real TCP transport and SDK clients.

Uses the fake-bpy bootstrap only to load runtime.py; ControlChannel, sockets, shared
memory, and adlivelink.LiveLinkClient are all real.
"""

from __future__ import annotations

from types import SimpleNamespace
import sys
import time
from pathlib import Path
from uuid import uuid4
import unittest
from unittest import mock

import _bootstrap
from _bootstrap import FakeCollection, FakeID, bpy, load_module

runtime_mod = load_module("runtime")
transport = load_module("transport")

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "python"))
from adlivelink import LiveLinkClient  # noqa: E402


class SnapshotWaitersEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.ring = transport.SharedMemoryRingBuffer(4 * 1024 * 1024, name=f"adll-snap-e2e-{uuid4().hex}")
        self.control = transport.ControlChannel("127.0.0.1", 0, self.ring)
        self.control._latest_ready = {
            "event": "READY",
            "protocol_version": 2,
            "shared_memory": self.ring.name,
            "shared_memory_size": self.ring.total_size,
            "capabilities": ["app_message", "subscriptions"],
        }
        self.control.start()

        self.rt = runtime_mod.LiveLinkRuntime()
        self.rt._registered = True
        self.rt.control = self.control
        self.rt._last_client_version = self.control.client_version
        self.scene = FakeID("Scene", objects=FakeCollection())
        self.rt._last_scene_pointer = self.scene.as_pointer()
        self.rt._last_scene_object_count = 0
        self._old_scene = getattr(bpy.context, "scene", None)
        self._old_depsgraph = getattr(bpy.context, "evaluated_depsgraph_get", None)
        bpy.context.scene = self.scene
        bpy.context.evaluated_depsgraph_get = lambda: SimpleNamespace()

        self.rt._scene_sync = mock.MagicMock()
        self.rt._instances_sync = mock.MagicMock()
        self.rt._geometry_sync = mock.MagicMock()
        self.rt._viewport_sync = mock.MagicMock()
        self.rt._ui_context_sync = mock.MagicMock()
        self.rt._sync_evaluated_instances = mock.MagicMock()
        self.rt._rebuild_dependency_maps = mock.MagicMock()
        self.rt._process_write_commands = mock.MagicMock(return_value=False)
        self.rt._update_session_file = mock.MagicMock()
        self.rt.flush_dirty_objects = mock.MagicMock(return_value=False)
        self.rt._poll_outliner_visibility = mock.MagicMock(return_value=False)
        self.rt._flush_auxiliary_updates = mock.MagicMock(return_value=False)
        self.rt._scene_sync.last_scene_info_poll = time.monotonic()
        self.rt._scene_sync.sync_scene_info.return_value = False
        self.rt._instances_sync.poll_modifiers.return_value = False
        self._uuid_patch = mock.patch.object(runtime_mod, "ensure_all_uuids_and_owners", return_value=({}, {}))
        self._idx_patch = mock.patch.object(runtime_mod, "set_uuid_index")
        self._text_patch = mock.patch.object(runtime_mod, "_is_text_input_active", return_value=False)
        self._uuid_patch.start()
        self._idx_patch.start()
        self._text_patch.start()
        self.addCleanup(self._stop_all)
        self.clients: list[LiveLinkClient] = []

    def _stop_all(self):
        for c in self.clients:
            try:
                c.stop()
            except Exception:
                pass
        self._text_patch.stop()
        self._idx_patch.stop()
        self._uuid_patch.stop()
        bpy.context.scene = self._old_scene
        if self._old_depsgraph is not None:
            bpy.context.evaluated_depsgraph_get = self._old_depsgraph
        self.control.defer_ring_close()
        self.control.stop(timeout=3.0)
        try:
            self.ring.close()
        except Exception:
            pass

    def _new_client(self, topics, *, auto_snapshot=False):
        c = LiveLinkClient(
            host="127.0.0.1",
            port=self.control.port,
            subscriptions=list(topics),
            auto_request_snapshot=auto_snapshot,
            ready_timeout=3.0,
        )
        self.clients.append(c)
        c.start()
        self.assertTrue(c.wait_for_ready(3.0))
        return c

    def _pump_until(self, predicate, timeout=3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.rt.timer_tick()
            if predicate():
                return True
            time.sleep(0.01)
        return bool(predicate())

    def test_directed_barriers_do_not_release_unrelated_or_partial_clients(self):
        client_a = self._new_client(["render_geometry"], auto_snapshot=True)
        client_b = self._new_client(["scene_meta"], auto_snapshot=False)
        client_c = self._new_client(["app_message"], auto_snapshot=False)

        # A's auto REQUEST_SNAPSHOT should complete A only; B and C must stay uncompleted.
        self.assertTrue(self._pump_until(lambda: client_a.wait_for_snapshot(0.05)))
        self.assertFalse(client_b.wait_for_snapshot(0.1))
        self.assertFalse(client_c.wait_for_snapshot(0.05))

        # Ingest B's manual REQUEST_SNAPSHOT while scene is temporarily deferred so the
        # snapshot batch itself has not run yet.
        client_b.request_snapshot()
        bpy.context.scene = None
        try:
            self.assertTrue(self._pump_until(lambda: len(self.rt._snapshot_waiters) == 1, timeout=2.0))
        finally:
            bpy.context.scene = self.scene
        self.assertFalse(client_b.wait_for_snapshot(0.05))

        # A partial geometry-only snapshot batch must not release B (which awaits scene_meta).
        self.rt.publish_scene_snapshot(topics={transport.TOPIC_RENDER_GEOMETRY})
        self.assertFalse(client_b.wait_for_snapshot(0.2))
        self.assertTrue(client_a.wait_for_snapshot(0.05))
        self.assertEqual(len(self.rt._snapshot_waiters), 1)

        # Once B's own scene_meta batch runs, B completes and A remains complete.
        self.assertTrue(self._pump_until(lambda: client_b.wait_for_snapshot(0.05)))
        self.assertTrue(client_a.wait_for_snapshot(0.05))
        self.assertEqual(self.rt._snapshot_waiters, {})

        # Non-scene-only subscription gets an immediate directed empty completion barrier.
        client_c.request_snapshot()
        self.assertTrue(self._pump_until(lambda: client_c.wait_for_snapshot(0.05)))
        self.assertTrue(client_a.wait_for_snapshot(0.05))


if __name__ == "__main__":
    unittest.main()
