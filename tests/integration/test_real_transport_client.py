"""Cross-module integration test: real addon ControlChannel <-> real Python LiveLinkClient.

Runs without Blender: transport.py uses only stdlib sockets and Windows named shared
memory. Tests cover snapshot barrier events, separate :verts mailbox fast-path updates,
image mailbox newer-revision reads, and IMAGE_DELETE mailbox cleanup over real IPC.
"""

from __future__ import annotations

import importlib.util
import sys
import time
import unittest
from pathlib import Path
from uuid import uuid4

import numpy as np

REPO = Path(__file__).resolve().parents[2]
TRANSPORT_PATH = REPO / "addon" / "ad_live_link" / "transport.py"


def _load_transport():
    spec = importlib.util.spec_from_file_location("_adll_transport_e2e", TRANSPORT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {TRANSPORT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sys.path.insert(0, str(REPO / "python"))
from adlivelink.client import LiveLinkClient  # noqa: E402


class RealTransportClientE2ETest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tp = _load_transport()

    def setUp(self) -> None:
        tag = uuid4().hex[:12]
        self.ring = self.tp.SharedMemoryRingBuffer(2 * 1024 * 1024, name=f"adll-e2e-ring-{tag}")
        self.control = self.tp.ControlChannel("127.0.0.1", 0, self.ring)
        self.control._latest_ready = {
            "event": "READY",
            "protocol_version": 2,
            "shared_memory": self.ring.name,
            "shared_memory_size": self.ring.total_size,
            "capabilities": ["app_message", "subscriptions", "mesh_attributes"],
        }
        self.control.start()
        self.client = LiveLinkClient(
            host="127.0.0.1",
            port=self.control.port,
            auto_request_snapshot=False,
            ready_timeout=3.0,
        )

    def tearDown(self) -> None:
        self.client.stop()
        self.control.defer_ring_close()
        self.control.stop(timeout=3.0)
        # SharedMemoryRingBuffer.close() closes and unlinks; call defensively if needed.
        try:
            self.ring.close()
        except (BufferError, FileNotFoundError, OSError):
            pass

    def _publish_mesh(self, mesh_uuid: str, positions: np.ndarray, indices: np.ndarray) -> None:
        vc = int(len(positions))
        tc = int(indices.shape[0])
        ic = int(indices.size)
        normals = np.tile(np.array([[0.0, 0.0, 1.0]], dtype=np.float32), (vc, 1))
        mat_indices = np.zeros((tc,), dtype=np.int32)
        payload = (
            positions.astype(np.float32).tobytes()
            + normals.astype(np.float32).tobytes()
            + indices.astype(np.uint32).tobytes()
            + mat_indices.astype(np.int32).tobytes()
        )
        shm = self.control.mailboxes.write(mesh_uuid, payload)
        msg = {
            "event": "MESH_UPDATE",
            "mesh_uuid": mesh_uuid,
            "mesh": {
                "vertex_count": vc,
                "index_count": ic,
                "triangle_count": tc,
                "loop_count": ic,
                "has_uv": False,
                "per_corner_normals": False,
                "coordinates_bytes": vc * 12,
                "normals_bytes": vc * 12,
                "indices_bytes": ic * 4,
                "material_indices_bytes": tc * 4,
                "uvs_bytes": 0,
                "triangle_loops_bytes": 0,
                "extra_uvs_bytes": 0,
                "color_attributes_bytes": 0,
                "vertex_weights_bytes": 0,
                "vertex_weight_count": 0,
            },
            "shared_memory": shm,
        }
        self.control.publish(msg)

    def test_snapshot_barrier_and_verts_mailbox_over_real_ipc(self) -> None:
        self.client.start()
        self.assertTrue(self.client.wait_for_ready(3.0))

        # VIEW_UPDATE alone must not complete wait_for_snapshot.
        self.control.publish({"event": "VIEW_UPDATE", "projection": "PERSP"})
        self.assertFalse(self.client.wait_for_snapshot(0.3))

        mesh_uuid = f"mesh-{uuid4().hex[:8]}"
        pos = np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float32)
        idx = np.array([[0, 1, 2]], dtype=np.uint32)
        self._publish_mesh(mesh_uuid, pos, idx)
        # Barrier event emitted at the end of a snapshot batch.
        self.control.publish({"event": "SCENE_SNAPSHOT_COMPLETE", "topics": ["render_geometry"]})

        self.assertTrue(self.client.wait_for_snapshot(3.0))
        mesh = self.client.snapshot().meshes.get(mesh_uuid)
        self.assertIsNotNone(mesh)
        np.testing.assert_allclose(mesh.positions, pos, atol=1e-6)
        np.testing.assert_array_equal(mesh.indices, idx)
        self.assertEqual(mesh.normals.shape, (3, 3))

        # Manual request_snapshot invalidates completion until the next barrier.
        self.client.request_snapshot()
        self.assertFalse(self.client.wait_for_snapshot(0.2))

        # Positions-only update goes to the separate :verts mailbox and clears stale normals.
        pos2 = pos.copy()
        pos2[:, 2] = 0.5
        v_shm = self.control.mailboxes.write(f"{mesh_uuid}:verts", pos2.astype(np.float32).tobytes())
        self.control.publish(
            {
                "event": "MESH_VERTICES_UPDATE",
                "mesh_uuid": mesh_uuid,
                "vertex_count": 3,
                "coordinates_bytes": pos2.size * 4,
                "shared_memory": v_shm,
            }
        )
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            snap = self.client.snapshot()
            m = snap.meshes.get(mesh_uuid)
            if m is not None and np.allclose(m.positions[:, 2], 0.5):
                break
            time.sleep(0.02)
        snap = self.client.snapshot()
        m = snap.meshes[mesh_uuid]
        np.testing.assert_allclose(m.positions, pos2, atol=1e-6)
        self.assertEqual(m.normals.shape, (0, 3))
        np.testing.assert_array_equal(m.indices, idx)

        # Barrier completes the pending snapshot state again.
        self.control.publish({"event": "SCENE_SNAPSHOT_COMPLETE", "topics": ["render_geometry"]})
        self.assertTrue(self.client.wait_for_snapshot(2.0))

    def test_image_mailbox_allow_newer_and_release_over_real_shared_memory(self) -> None:
        store = self.control.mailboxes
        key = f"image:{uuid4().hex}:rgba8"
        d1 = store.write(key, b"\x11" * 16)
        got = self.client._read_shm_slice(d1, 16, allow_newer=True)
        self.assertEqual(got, b"\x11" * 16)

        # Simulate a concurrent newer write to the same image+mode mailbox.
        store.write(key, b"\x22" * 16)
        self.assertIsNone(self.client._read_mailbox_slice(d1, 16, allow_newer=False))
        got_newer = self.client._read_mailbox_slice(d1, 16, allow_newer=True)
        self.assertEqual(got_newer, b"\x22" * 16)

        # Mode-suffixed keys for the same image are all retired by prefix on IMAGE_DELETE.
        prefix_root = key[: -len(":rgba8")]
        store.write(f"{prefix_root}:rgba32f", b"\x33" * 16)
        self.control.publish({"event": "IMAGE_DELETE", "image_uuid": prefix_root.split(":", 1)[1]})
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with store._lock:
                remaining = [k for k in store._mailboxes if k.startswith(f"{prefix_root}:")]
            if not remaining:
                break
            time.sleep(0.02)
        with store._lock:
            remaining = [k for k in store._mailboxes if k.startswith(f"{prefix_root}:")]
        self.assertEqual(remaining, [])


if __name__ == "__main__":
    unittest.main()
