"""Tests for mmap/mailbox robustness, snapshot isolation, image pixels, mesh normals."""

from __future__ import annotations

import mmap
from multiprocessing import shared_memory
from pathlib import Path
import struct
import sys
import threading
import time
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "python") not in sys.path:
    sys.path.insert(0, str(ROOT / "python"))

from adlivelink import LiveLinkClient, MeshData  # noqa: E402
from _fake_server import FakeServer, recv_lines, send_json  # noqa: E402


class ShmAndSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.shms: list[shared_memory.SharedMemory] = []
        self.mmaps: list[mmap.mmap] = []

    def tearDown(self) -> None:
        for m in self.mmaps:
            try:
                m.close()
            except Exception:
                pass
        for shm in self.shms:
            try:
                shm.close()
            except Exception:
                pass
            try:
                shm.unlink()
            except Exception:
                pass

    def _make_mailbox(self, payload: bytes, seq: int) -> tuple[shared_memory.SharedMemory, dict]:
        cap = 64 + len(payload)
        shm = shared_memory.SharedMemory(create=True, size=cap)
        self.shms.append(shm)
        shm.buf[64:64 + len(payload)] = payload
        struct.pack_into("<QQ", shm.buf, 0, seq, len(payload))
        desc = {
            "name": shm.name,
            "offset": 64,
            "size": len(payload),
            "total_size": cap,
            "mailbox": True,
            "revision": 2,  # older than header seq below
        }
        return shm, desc

    def test_mailbox_allow_newer_and_no_mesh_recovery(self):
        pixels = bytes(range(48))
        _shm, desc = self._make_mailbox(pixels, seq=4)  # header seq=4 > desc revision=2
        client = LiveLinkClient(host="127.0.0.1", port=1)

        before_recovery = client._last_torn_recovery
        mesh_result = client._read_mailbox_slice(desc, len(pixels), allow_newer=False)
        self.assertIsNone(mesh_result)
        self.assertFalse(client._snapshot_requested)
        self.assertEqual(client._last_torn_recovery, before_recovery)

        newer_result = client._read_mailbox_slice(desc, len(pixels), allow_newer=True)
        self.assertEqual(bytes(newer_result), pixels)

    def test_read_image_pixels_uses_descriptor_and_allow_newer(self):
        rgba = np.arange(1 * 2 * 4, dtype=np.uint8).reshape(1, 2, 4)
        _shm, desc = self._make_mailbox(rgba.tobytes(), seq=6)

        def handle(_srv, sock):
            def on_cmd(cmd):
                if cmd.get("event") == "READ_IMAGE_PIXELS":
                    send_json(sock, {
                        "event": "WRITE_ACK",
                        "command": "READ_IMAGE_PIXELS",
                        "ok": True,
                        "request_id": cmd.get("request_id"),
                        "result": {
                            "width": 2,
                            "height": 1,
                            "size": desc["size"],
                            "shared_memory": dict(desc),  # revision=2 < seq=6
                        },
                    })

            recv_lines(sock, lambda: False, on_cmd)

        server = FakeServer(handle)
        try:
            client = LiveLinkClient(host="127.0.0.1", port=server.port)
            client.start()
            try:
                self.assertTrue(client.wait_for_ready(2.0))
                arr, meta = client.read_image_pixels("img1", timeout=2.0)
                self.assertIsNotNone(arr, meta)
                np.testing.assert_array_equal(arr, rgba)
            finally:
                client.stop()
        finally:
            server.close()

    def test_read_image_pixels_bad_size_returns_error_dict_not_raise(self):
        bad = b"\x00" * 10  # not 2*3*4

        def handle(_srv, sock):
            def on_cmd(cmd):
                if cmd.get("event") == "READ_IMAGE_PIXELS":
                    send_json(sock, {
                        "event": "WRITE_ACK",
                        "command": "READ_IMAGE_PIXELS",
                        "ok": True,
                        "request_id": cmd.get("request_id"),
                        "result": {
                            "width": 3,
                            "height": 2,
                            "size": len(bad),
                            "data_b64": __import__("base64").b64encode(bad).decode("ascii"),
                        },
                    })

            recv_lines(sock, lambda: False, on_cmd)

        server = FakeServer(handle)
        try:
            client = LiveLinkClient(host="127.0.0.1", port=server.port)
            client.start()
            try:
                self.assertTrue(client.wait_for_ready(2.0))
                arr, meta = client.read_image_pixels("img1", timeout=2.0)
                self.assertIsNone(arr)
                self.assertIn("error", meta)
            finally:
                client.stop()
        finally:
            server.close()

    def test_read_shm_slice_closed_main_ring_returns_none(self):
        client = LiveLinkClient(host="127.0.0.1", port=1)
        mm = mmap.mmap(-1, 4096)
        self.mmaps.append(mm)
        client._shm = mm
        client._shm_name = "test-ring"
        client._shm_size = 4096
        mm.close()
        # Simulate concurrent close race: _close_shm sets _shm None and closes old ref.
        self.assertIsNone(client._read_shm_slice({"name": "test-ring", "offset": 0}, 64))
        client._close_shm()
        self.assertIsNone(client._shm)

    def test_snapshot_shallow_copy_isolation_and_deep_copy(self):
        client = LiveLinkClient(host="127.0.0.1", port=1)
        orig_pos = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]], dtype=np.float32)
        mesh = MeshData(
            mesh_uuid="m1",
            positions=orig_pos,
            normals=np.ones((2, 3), dtype=np.float32),
            indices=np.empty((0, 3), dtype=np.uint32),
            material_indices=np.empty((0,), dtype=np.int32),
        )
        with client._lock:
            client._scene.meshes["m1"] = mesh
            client._scene.scene_info.scene_uuid = "scene-1"
            client._scene.scene_info.frame_current = 5
            client._scene.frame = 5

        snap1 = client.snapshot()
        self.assertIs(snap1.meshes["m1"].positions, orig_pos)  # zero-copy array preserved

        # Rebinding positions on the live MeshData and mutating scene_info in place
        # must not corrupt the already-returned snapshot's fields.
        mesh.positions = np.zeros((2, 3), dtype=np.float32)
        client._scene.scene_info.frame_current = 99
        self.assertIs(snap1.meshes["m1"].positions, orig_pos)
        self.assertEqual(float(snap1.meshes["m1"].positions[0, 0]), 1.0)
        self.assertEqual(snap1.scene_info.frame_current, 5)
        self.assertEqual(snap1.frame, snap1.scene_info.frame_current)

        # Apply real FRAME_CHANGE in-place path on scene_info (sock unused for this event)
        client._apply_message({"event": "FRAME_CHANGE", "frame": 42}, None)
        self.assertEqual(snap1.scene_info.frame_current, 5)

        deep = client.snapshot(deep=True)
        self.assertIsNot(deep.meshes["m1"].positions, mesh.positions)
        self.assertIsNot(deep.meshes["m1"].normals, mesh.normals)
        orig_pos[0, 0] = 777.0
        if deep.meshes["m1"].positions.shape == orig_pos.shape:
            self.assertNotEqual(float(deep.meshes["m1"].positions[0, 0]), 777.0)
        client._close_shm()
        client._close_mailboxes()

    def test_mesh_vertices_update_invalidates_normals(self):
        positions = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0]], dtype=np.float32)
        payload = positions.tobytes()
        shm = shared_memory.SharedMemory(create=True, size=len(payload))
        self.shms.append(shm)
        shm.buf[:len(payload)] = payload

        client = LiveLinkClient(host="127.0.0.1", port=1)
        old_normals = np.ones((3, 3), dtype=np.float32)
        mesh = MeshData(
            mesh_uuid="mesh-v",
            positions=positions.copy(),
            normals=old_normals,
            indices=np.array([[0, 1, 2]], dtype=np.uint32),
            material_indices=np.zeros((1,), dtype=np.int32),
        )
        with client._lock:
            client._scene.meshes["mesh-v"] = mesh
        client._connected = True
        client._running = True
        try:
            rev = client._apply_mesh_vertices_update({
                "event": "MESH_VERTICES_UPDATE",
                "mesh_uuid": "mesh-v",
                "vertex_count": 3,
                "coordinates_bytes": len(payload),
                "shared_memory": {"name": shm.name, "offset": 0, "size": len(payload), "total_size": len(payload)},
            })
        finally:
            client._running = False
            client.stop()
        self.assertGreater(rev, 0)
        updated = client._scene.meshes["mesh-v"]
        np.testing.assert_array_equal(updated.positions, positions)
        self.assertEqual(updated.normals.shape, (0, 3))
        self.assertEqual(updated.normals.dtype, np.float32)


    def test_mesh_update_decodes_sections_10_to_12_with_unaligned_offsets(self):
        # V=3, N=1 -> vertex_weights_bytes = 22 (2 mod 4), so sections 10-12 start
        # at offsets not divisible by 4. Verify cursor advancement and dtypes.
        positions = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0]], dtype=np.float32)
        normals = np.tile(np.array([[0, 0, 1]], dtype=np.float32), (3, 1))
        indices = np.array([[0, 1, 2]], dtype=np.uint32)
        mat_indices = np.array([0], dtype=np.int32)
        vw_offsets = np.array([0, 1, 1, 1], dtype=np.uint32)
        vw_weights = np.array([0.75], dtype=np.float32)
        vw_groups = np.array([0], dtype=np.uint16)
        vw_block = vw_offsets.tobytes() + vw_weights.tobytes() + vw_groups.tobytes()
        self.assertEqual(len(vw_block) % 4, 2)

        prim_quads = np.array([[0, 1, 2, 0xFFFFFFFF]], dtype=np.uint32)
        tangents = np.arange(12, dtype=np.float32).reshape(3, 4) * 0.1
        float_attr = np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]], dtype=np.float32)
        bool_attr = np.array([[1], [0], [1]], dtype=np.int32)
        ga_block = float_attr.tobytes() + bool_attr.tobytes()

        payload = (
            positions.tobytes() + normals.tobytes() + indices.tobytes() + mat_indices.tobytes()
            + vw_block + prim_quads.tobytes() + tangents.tobytes() + ga_block
        )
        shm = shared_memory.SharedMemory(create=True, size=len(payload))
        self.shms.append(shm)
        shm.buf[:len(payload)] = payload

        def run_apply(has_tangents: bool) -> MeshData:
            mesh_info = {
                "vertex_count": 3, "index_count": 3, "triangle_count": 1, "loop_count": 3,
                "has_uv": False, "per_corner_normals": False,
                "coordinates_bytes": 36, "normals_bytes": 36, "indices_bytes": 12,
                "material_indices_bytes": 4, "uvs_bytes": 0, "triangle_loops_bytes": 0,
                "extra_uvs_bytes": 0, "color_attributes_bytes": 0,
                "vertex_weights_bytes": len(vw_block), "vertex_weight_count": 1,
                "vertex_group_names": ["g0"],
                "prim_quads_bytes": 16, "tangents_bytes": 48, "has_tangents": has_tangents,
                "generic_attributes_bytes": len(ga_block),
                "generic_attributes": [
                    {"name": "f2", "domain": "POINT", "data_type": "FLOAT2", "components": 2, "count": 3, "bytes": 24},
                    {"name": "b1", "domain": "POINT", "data_type": "BOOLEAN", "components": 1, "count": 3, "bytes": 12},
                ],
            }
            client = LiveLinkClient(host="127.0.0.1", port=1)
            rev = client._apply_mesh_update({
                "event": "MESH_UPDATE",
                "mesh_uuid": "m-ext",
                "mesh": mesh_info,
                "shared_memory": {"name": shm.name, "offset": 0, "size": len(payload), "total_size": len(payload)},
            })
            self.assertGreater(rev, 0)
            out = client.snapshot(deep=True).meshes["m-ext"]
            client.stop()
            return out

        m = run_apply(True)
        np.testing.assert_array_equal(m.prim_quads, prim_quads)
        self.assertTrue(m.has_tangents)
        np.testing.assert_allclose(m.tangents, tangents, rtol=1e-6)
        np.testing.assert_allclose(m.generic_attributes["f2"].values, float_attr)
        np.testing.assert_array_equal(m.generic_attributes["b1"].values, bool_attr)
        self.assertEqual(m.generic_attributes["b1"].values.dtype, np.int32)
        self.assertEqual(m.generic_attributes["f2"].values.dtype, np.float32)
        self.assertAlmostEqual(float(m.vertex_weights.weights[0]), 0.75)

        # When has_tangents is False, tangents stay None/empty but generic attrs must not shift.
        m2 = run_apply(False)
        self.assertFalse(m2.has_tangents)
        self.assertIsNone(m2.tangents)
        np.testing.assert_allclose(m2.generic_attributes["f2"].values, float_attr)
        np.testing.assert_array_equal(m2.generic_attributes["b1"].values, bool_attr)


if __name__ == "__main__":
    unittest.main()
