"""Real-time ADLiveLink Python client (TCP control + mmap shared memory)."""

from __future__ import annotations

import json
import mmap
from multiprocessing import shared_memory
import os
import socket
import struct
import threading
import time
from typing import Any, Callable
from uuid import uuid4

import numpy as np

from .sessions import discover_sessions
from .types import (
    InstanceData,
    LightData,
    MaterialData,
    MeshData,
    SceneObjectData,
    SceneSnapshot,
    SessionInfo,
    ViewState,
    WorldData,
    WriteAck,
)

SHARED_MEMORY_SIZE = 64 * 1024 * 1024
WRITE_SHARED_MEMORY_SIZE = 32 * 1024 * 1024


def _to_mat4(values) -> np.ndarray:
    return np.asarray(values, dtype=np.float32).reshape(4, 4)


class LiveLinkClient:
    """Thread-safe real-time client for ADLiveLink."""

    def __init__(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        on_update: Callable[[int], None] | None = None,
        on_write_ack: Callable[[WriteAck], None] | None = None,
    ) -> None:
        self._pinned_host = host
        self._pinned_port = port
        self._on_update = on_update
        self._on_write_ack = on_write_ack
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._ack_cond = threading.Condition()
        self._acks: dict[str, WriteAck] = {}
        self._active_sock: socket.socket | None = None
        self._write_shm: shared_memory.SharedMemory | None = None
        self._write_shm_size = 0
        self._write_shm_offset = 0
        self._update_event = threading.Event()
        self._running = False
        self._connected = False
        self._thread: threading.Thread | None = None
        self._shm: mmap.mmap | None = None
        self._shm_name = ""
        self._last_torn_recovery = 0.0
        self._active_session: SessionInfo | None = None
        self._switch_delta = 0
        self._switch_index: int | None = None
        self._snapshot_requested = False
        self._scene = SceneSnapshot()

    def __enter__(self) -> "LiveLinkClient":
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def revision(self) -> int:
        with self._lock:
            return self._scene.revision

    @property
    def active_session(self) -> SessionInfo | None:
        with self._lock:
            return self._active_session

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._receive_loop, name="adlivelink-client", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._close_shm()
        self._close_write_shm()
        self._connected = False

    def switch_next(self) -> None:
        with self._lock:
            self._switch_delta += 1

    def switch_prev(self) -> None:
        with self._lock:
            self._switch_delta -= 1

    def switch_to(self, index: int) -> None:
        with self._lock:
            self._switch_index = int(index)

    def request_snapshot(self) -> None:
        self._snapshot_requested = True

    def _send_command(self, payload: dict[str, Any]) -> bool:
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with self._send_lock:
            sock = self._active_sock
            if sock is None:
                return False
            try:
                sock.sendall(data)
                return True
            except OSError:
                return False

    def _ensure_write_shm(self, min_size: int) -> shared_memory.SharedMemory:
        target_size = max(WRITE_SHARED_MEMORY_SIZE, int(min_size))
        if self._write_shm is not None and self._write_shm_size >= target_size:
            return self._write_shm
        self._close_write_shm()
        name = f"ad-live-link-in-{os.getpid()}-{uuid4().hex[:12]}"
        self._write_shm = shared_memory.SharedMemory(name=name, create=True, size=target_size)
        self._write_shm_size = target_size
        self._write_shm_offset = 0
        return self._write_shm

    def _close_write_shm(self) -> None:
        if self._write_shm is not None:
            try:
                self._write_shm.close()
            except OSError:
                pass
            try:
                self._write_shm.unlink()
            except OSError:
                pass
            self._write_shm = None
            self._write_shm_size = 0
            self._write_shm_offset = 0

    def write_material(
        self,
        material_uuid: str,
        *,
        name: str | None = None,
        base_color: tuple[float, float, float, float] | list[float] | None = None,
        metallic: float | None = None,
        roughness: float | None = None,
        use_nodes: bool | None = None,
        custom_properties: dict[str, Any] | None = None,
        create_if_missing: bool = False,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        cmd: dict[str, Any] = {
            "event": "WRITE_MATERIAL_DATA",
            "material_uuid": material_uuid,
        }
        if name is not None:
            cmd["name"] = name
        if base_color is not None:
            cmd["base_color"] = [float(c) for c in base_color]
        if metallic is not None:
            cmd["metallic"] = float(metallic)
        if roughness is not None:
            cmd["roughness"] = float(roughness)
        if use_nodes is not None:
            cmd["use_nodes"] = bool(use_nodes)
        if custom_properties is not None:
            cmd["custom_properties"] = custom_properties
        if create_if_missing:
            cmd["create_if_missing"] = True
        if echo:
            cmd["echo"] = True
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def wait_for_ack(self, request_id: str, timeout: float = 5.0) -> WriteAck | None:
        """Block until the WRITE_ACK for request_id arrives (None on timeout)."""

        request_id = str(request_id)
        with self._ack_cond:
            if not self._ack_cond.wait_for(lambda: request_id in self._acks, timeout=timeout):
                return None
            return self._acks.pop(request_id)

    def write_text_block(
        self,
        name: str,
        text: str,
        *,
        append: bool = False,
        text_uuid: str | None = None,
        fake_user: bool = True,
        custom_properties: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> bool:
        """Create/update a bpy.data.texts block (persisted in the .blend)."""

        cmd: dict[str, Any] = {"event": "WRITE_TEXT_BLOCK", "name": name, "text": text,
                               "append": bool(append), "fake_user": bool(fake_user)}
        if text_uuid is not None:
            cmd["text_uuid"] = text_uuid
        if custom_properties is not None:
            cmd["custom_properties"] = custom_properties
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def write_binary_blob(
        self,
        target_type: str,
        uuid: str,
        key: str,
        data: bytes,
        *,
        target_name: str | None = None,
        request_id: str | None = None,
    ) -> bool:
        """Store raw bytes as an ID property on any datablock (shared-memory transfer)."""

        raw = bytes(data)
        cmd: dict[str, Any] = {"event": "WRITE_BINARY_BLOB", "target_type": target_type,
                               "uuid": uuid, "key": key, "size": len(raw)}
        if target_name is not None:
            cmd["target_name"] = target_name
        if raw:
            cmd["shared_memory"] = self._stage_write_bytes(raw)
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def delete_binary_blob(self, target_type: str, uuid: str, key: str, *, request_id: str | None = None) -> bool:
        cmd: dict[str, Any] = {"event": "WRITE_BINARY_BLOB", "target_type": target_type,
                               "uuid": uuid, "key": key, "delete": True}
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def write_rna_property(
        self,
        target_type: str,
        uuid: str,
        data_path: str,
        value: Any,
        *,
        target_name: str | None = None,
        request_id: str | None = None,
    ) -> bool:
        """Set any RNA/ID property, e.g. "modifiers['Sub'].levels" or 'location[2]'.

        value may be {"$ref": {"target_type": ..., "uuid": ...}} to assign a datablock pointer.
        """

        cmd: dict[str, Any] = {"event": "WRITE_RNA_PROPERTY", "target_type": target_type,
                               "uuid": uuid, "data_path": data_path, "value": value}
        if target_name is not None:
            cmd["target_name"] = target_name
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def read_rna_property(
        self,
        target_type: str,
        uuid: str,
        data_path: str,
        *,
        target_name: str | None = None,
        request_id: str | None = None,
    ) -> bool:
        """Read any RNA/ID property; the value comes back in WriteAck.result."""

        cmd: dict[str, Any] = {"event": "READ_RNA_PROPERTY", "target_type": target_type,
                               "uuid": uuid, "data_path": data_path}
        if target_name is not None:
            cmd["target_name"] = target_name
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def exec_python(
        self,
        code: str,
        *,
        args: Any = None,
        payload: bytes | None = None,
        request_id: str | None = None,
    ) -> bool:
        """Run a script on Blender's main thread (needs 'Allow remote script execution' enabled in Blender).

        The script sees bpy, args, scene, payload (bytes|None) and may assign `result` (JSON-able).
        """

        cmd: dict[str, Any] = {"event": "EXEC_PYTHON", "code": code, "args": args}
        if payload:
            cmd["shared_memory"] = self._stage_write_bytes(bytes(payload))
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def write_mesh_vertices(
        self,
        mesh_uuid: str,
        positions: np.ndarray,
        *,
        update_normals: bool = True,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        arr = np.ascontiguousarray(positions, dtype=np.float32)
        if arr.ndim == 2 and arr.shape[1] == 3:
            vertex_count = int(arr.shape[0])
        elif arr.ndim == 1 and arr.size % 3 == 0:
            vertex_count = int(arr.size // 3)
        else:
            raise ValueError("positions must have shape (V, 3) or flat length V*3")
        raw = arr.tobytes()
        size = len(raw)
        cmd: dict[str, Any] = {
            "event": "WRITE_MESH_VERTICES",
            "mesh_uuid": mesh_uuid,
            "vertex_count": vertex_count,
            "coordinates_bytes": size,
            "update_normals": bool(update_normals),
            "echo": bool(echo),
        }
        if size > 0:
            with self._send_lock:
                shm = self._ensure_write_shm(size)
                aligned = (size + 15) & ~15
                if self._write_shm_offset + aligned > self._write_shm_size:
                    self._write_shm_offset = 0
                offset = self._write_shm_offset
                self._write_shm_offset = offset + aligned
                shm.buf[offset:offset + size] = raw
                cmd["shared_memory"] = {
                    "name": shm.name,
                    "offset": offset,
                    "size": size,
                    "total_size": self._write_shm_size,
                }
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def _stage_write_bytes(self, raw: bytes) -> dict[str, Any]:
        size = len(raw)
        with self._send_lock:
            shm = self._ensure_write_shm(size)
            aligned = (size + 15) & ~15
            if self._write_shm_offset + aligned > self._write_shm_size:
                self._write_shm_offset = 0
            offset = self._write_shm_offset
            self._write_shm_offset = offset + aligned
            shm.buf[offset:offset + size] = raw
            return {
                "name": shm.name,
                "offset": offset,
                "size": size,
                "total_size": self._write_shm_size,
            }

    @staticmethod
    def _flatten_mat4(matrix_world) -> list[float]:
        arr = np.asarray(matrix_world, dtype=np.float32).reshape(16)
        return [float(v) for v in arr]

    def write_mesh_data(
        self,
        mesh_uuid: str,
        positions: np.ndarray,
        indices: np.ndarray,
        *,
        name: str | None = None,
        material_indices: np.ndarray | None = None,
        uvs: np.ndarray | None = None,
        custom_properties: dict[str, Any] | None = None,
        create_if_missing: bool = False,
        create_object: bool = False,
        object_uuid: str | None = None,
        object_name: str | None = None,
        matrix_world=None,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        pos_arr = np.ascontiguousarray(positions, dtype=np.float32).reshape(-1, 3)
        idx_arr = np.ascontiguousarray(indices, dtype=np.uint32).reshape(-1)
        if idx_arr.size % 3 != 0:
            raise ValueError("indices length must be a multiple of 3")
        vc = int(pos_arr.shape[0])
        ic = int(idx_arr.size)
        chunks = [pos_arr.tobytes(), idx_arr.tobytes()]
        co_bytes = len(chunks[0])
        idx_bytes = len(chunks[1])
        mat_idx_bytes = 0
        uv_bytes = 0
        if material_indices is not None:
            mi_arr = np.ascontiguousarray(material_indices, dtype=np.int32).reshape(-1)
            raw_mi = mi_arr.tobytes()
            mat_idx_bytes = len(raw_mi)
            chunks.append(raw_mi)
        if uvs is not None:
            uv_arr = np.ascontiguousarray(uvs, dtype=np.float32).reshape(-1, 2)
            raw_uv = uv_arr.tobytes()
            uv_bytes = len(raw_uv)
            chunks.append(raw_uv)
        payload = b"".join(chunks)

        cmd: dict[str, Any] = {
            "event": "WRITE_MESH_DATA",
            "mesh_uuid": mesh_uuid,
            "vertex_count": vc,
            "index_count": ic,
            "coordinates_bytes": co_bytes,
            "indices_bytes": idx_bytes,
            "material_indices_bytes": mat_idx_bytes,
            "uvs_bytes": uv_bytes,
        }
        if name is not None:
            cmd["name"] = name
        if payload:
            cmd["shared_memory"] = self._stage_write_bytes(payload)
        if custom_properties is not None:
            cmd["custom_properties"] = custom_properties
        if create_if_missing:
            cmd["create_if_missing"] = True
        if create_object:
            cmd["create_object"] = True
        if object_uuid is not None:
            cmd["object_uuid"] = object_uuid
        if object_name is not None:
            cmd["object_name"] = object_name
        if matrix_world is not None:
            cmd["matrix_world"] = self._flatten_mat4(matrix_world)
        if echo:
            cmd["echo"] = True
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def write_object_transform(
        self,
        object_uuid: str,
        *,
        matrix_world=None,
        name: str | None = None,
        material_uuids: list[str | None] | None = None,
        custom_properties: dict[str, Any] | None = None,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        cmd: dict[str, Any] = {"event": "WRITE_OBJECT_TRANSFORM", "object_uuid": object_uuid}
        if matrix_world is not None:
            cmd["matrix_world"] = self._flatten_mat4(matrix_world)
        if name is not None:
            cmd["name"] = name
        if material_uuids is not None:
            cmd["material_uuids"] = list(material_uuids)
        if custom_properties is not None:
            cmd["custom_properties"] = custom_properties
        if echo:
            cmd["echo"] = True
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def write_light(
        self,
        object_uuid: str,
        *,
        data_uuid: str | None = None,
        name: str | None = None,
        light_type: str | None = None,
        color: tuple[float, float, float] | list[float] | None = None,
        energy: float | None = None,
        matrix_world=None,
        shadow_soft_size: float | None = None,
        angle: float | None = None,
        spot_size: float | None = None,
        spot_blend: float | None = None,
        shape: str | None = None,
        size: float | None = None,
        size_y: float | None = None,
        custom_properties: dict[str, Any] | None = None,
        create_if_missing: bool = False,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        cmd: dict[str, Any] = {"event": "WRITE_LIGHT_DATA", "object_uuid": object_uuid}
        if data_uuid is not None:
            cmd["data_uuid"] = data_uuid
        if name is not None:
            cmd["name"] = name
        if light_type is not None:
            cmd["light_type"] = light_type
        if color is not None:
            cmd["color"] = [float(c) for c in color[:3]]
        if energy is not None:
            cmd["energy"] = float(energy)
        if matrix_world is not None:
            cmd["matrix_world"] = self._flatten_mat4(matrix_world)
        if shadow_soft_size is not None:
            cmd["shadow_soft_size"] = float(shadow_soft_size)
        if angle is not None:
            cmd["angle"] = float(angle)
        if spot_size is not None:
            cmd["spot_size"] = float(spot_size)
        if spot_blend is not None:
            cmd["spot_blend"] = float(spot_blend)
        if shape is not None:
            cmd["shape"] = shape
        if size is not None:
            cmd["size"] = float(size)
        if size_y is not None:
            cmd["size_y"] = float(size_y)
        if custom_properties is not None:
            cmd["custom_properties"] = custom_properties
        if create_if_missing:
            cmd["create_if_missing"] = True
        if echo:
            cmd["echo"] = True
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def write_world(
        self,
        *,
        world_uuid: str = "",
        name: str | None = None,
        color: tuple[float, float, float] | list[float] | None = None,
        strength: float | None = None,
        environment_texture: str | None = ...,  # type: ignore[assignment]
        custom_properties: dict[str, Any] | None = None,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        cmd: dict[str, Any] = {"event": "WRITE_WORLD_DATA"}
        if world_uuid:
            cmd["world_uuid"] = world_uuid
        if name is not None:
            cmd["name"] = name
        if color is not None:
            cmd["color"] = [float(c) for c in color[:3]]
        if strength is not None:
            cmd["strength"] = float(strength)
        if environment_texture is not ...:
            cmd["environment_texture"] = environment_texture
        if custom_properties is not None:
            cmd["custom_properties"] = custom_properties
        if echo:
            cmd["echo"] = True
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def write_camera(
        self,
        object_uuid: str,
        *,
        data_uuid: str | None = None,
        name: str | None = None,
        matrix_world=None,
        camera_type: str | None = None,
        lens_mm: float | None = None,
        sensor_width_mm: float | None = None,
        ortho_scale: float | None = None,
        clip_start: float | None = None,
        clip_end: float | None = None,
        set_active: bool = False,
        custom_properties: dict[str, Any] | None = None,
        create_if_missing: bool = False,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        cmd: dict[str, Any] = {"event": "WRITE_CAMERA_DATA", "object_uuid": object_uuid}
        if data_uuid is not None:
            cmd["data_uuid"] = data_uuid
        if name is not None:
            cmd["name"] = name
        if matrix_world is not None:
            cmd["matrix_world"] = self._flatten_mat4(matrix_world)
        if camera_type is not None:
            cmd["camera_type"] = camera_type
        if lens_mm is not None:
            cmd["lens_mm"] = float(lens_mm)
        if sensor_width_mm is not None:
            cmd["sensor_width_mm"] = float(sensor_width_mm)
        if ortho_scale is not None:
            cmd["ortho_scale"] = float(ortho_scale)
        if clip_start is not None:
            cmd["clip_start"] = float(clip_start)
        if clip_end is not None:
            cmd["clip_end"] = float(clip_end)
        if set_active:
            cmd["set_active"] = True
        if custom_properties is not None:
            cmd["custom_properties"] = custom_properties
        if create_if_missing:
            cmd["create_if_missing"] = True
        if echo:
            cmd["echo"] = True
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def write_view_state(
        self,
        *,
        matrix_world,
        projection: str | None = None,
        lens_mm: float | None = None,
        sensor_width_mm: float | None = None,
        ortho_scale: float | None = None,
        clip_start: float | None = None,
        clip_end: float | None = None,
        set_camera_view: bool = True,
        update_camera_data: bool = True,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        """Drive Blender's 3D viewport camera from an external viewer (reverse of VIEW_UPDATE)."""

        cmd: dict[str, Any] = {
            "event": "WRITE_VIEW_STATE",
            "matrix_world": self._flatten_mat4(matrix_world),
            "set_camera_view": bool(set_camera_view),
            "update_camera_data": bool(update_camera_data),
        }
        if projection is not None:
            cmd["projection"] = projection
        if lens_mm is not None:
            cmd["lens_mm"] = float(lens_mm)
        if sensor_width_mm is not None:
            cmd["sensor_width_mm"] = float(sensor_width_mm)
        if ortho_scale is not None:
            cmd["ortho_scale"] = float(ortho_scale)
        if clip_start is not None:
            cmd["clip_start"] = float(clip_start)
        if clip_end is not None:
            cmd["clip_end"] = float(clip_end)
        if echo:
            cmd["echo"] = True
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def write_frame(self, frame: int, *, request_id: str | None = None) -> bool:
        cmd: dict[str, Any] = {"event": "WRITE_FRAME", "frame": int(frame)}
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def write_custom_properties(
        self,
        target_type: str,
        uuid: str,
        custom_properties: dict[str, Any],
        *,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        cmd: dict[str, Any] = {
            "event": "WRITE_CUSTOM_PROPERTIES",
            "target_type": target_type,
            "uuid": uuid,
            "custom_properties": custom_properties,
        }
        if echo:
            cmd["echo"] = True
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def delete_datablock(
        self,
        target_type: str,
        uuid: str,
        *,
        request_id: str | None = None,
    ) -> bool:
        cmd: dict[str, Any] = {
            "event": "DELETE_DATABLOCK",
            "target_type": target_type,
            "uuid": uuid,
        }
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def wait_for_snapshot(self, timeout: float = 5.0) -> bool:
        """Block until at least one scene update arrives after connection."""

        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            with self._lock:
                if self._connected and self._scene.revision > 0:
                    return True
            self._update_event.wait(timeout=0.05)
            self._update_event.clear()
        with self._lock:
            return self._connected and self._scene.revision > 0

    def snapshot(self) -> SceneSnapshot:
        """Return a shallow thread-safe snapshot of the current scene."""

        with self._lock:
            s = self._scene
            return SceneSnapshot(
                meshes=dict(s.meshes),
                instances=dict(s.instances),
                materials=dict(s.materials),
                lights=dict(s.lights),
                scene_objects=dict(s.scene_objects),
                world=s.world,
                view=s.view,
                frame=s.frame,
                protocol_version=s.protocol_version,
                revision=s.revision,
            )

    def _open_shm(self, name: str) -> None:
        if not name or (self._shm is not None and self._shm_name == name):
            return
        self._close_shm()
        self._shm = mmap.mmap(-1, SHARED_MEMORY_SIZE, tagname=name, access=mmap.ACCESS_READ)
        self._shm_name = name

    def _close_shm(self) -> None:
        if self._shm is not None:
            try:
                self._shm.close()
            except OSError:
                pass
            self._shm = None
            self._shm_name = ""

    def _notify(self, rev: int) -> None:
        self._update_event.set()
        if self._on_update is not None:
            self._on_update(rev)

    def _read_shm_slice(self, shm_info: dict, size: int) -> bytes | None:
        """Read payload bytes from either a dedicated blob SHM or the main ring buffer with tear detection."""

        offset = int(shm_info["offset"])
        blob_name = str(shm_info.get("name") or "")
        if blob_name and blob_name != self._shm_name:
            total_size = max(int(shm_info.get("total_size", 0)), offset + size)
            try:
                blob = mmap.mmap(-1, total_size, tagname=blob_name, access=mmap.ACCESS_READ)
            except OSError:
                return None
            try:
                return bytes(memoryview(blob)[offset:offset + size])
            finally:
                blob.close()

        if self._shm is None or offset + size > SHARED_MEMORY_SIZE:
            return None
        data = bytes(memoryview(self._shm)[offset:offset + size])
        msg_gen = shm_info.get("generation")
        if msg_gen is not None and self._shm[:8] == b"ADLLRING":
            state = struct.unpack_from("<Q", self._shm, 8)[0]
            cur_gen = (state >> 32) & 0xFFFFFFFF
            cur_end = state & 0xFFFFFFFF
            msg_gen_u32 = int(msg_gen) & 0xFFFFFFFF
            safe = (cur_gen == msg_gen_u32) or (
                cur_gen == ((msg_gen_u32 + 1) & 0xFFFFFFFF) and cur_end <= offset
            )
            if not safe:
                now = time.monotonic()
                if now - self._last_torn_recovery >= 0.5:
                    self._last_torn_recovery = now
                    self.request_snapshot()
                return None
        return data

    def _apply_mesh_update(self, msg: dict) -> None:
        shm_info = msg.get("shared_memory")
        mesh_info = msg.get("mesh")
        mesh_uuid = msg.get("mesh_uuid")
        if not mesh_uuid or not shm_info or not mesh_info:
            return
        size = int(shm_info["size"])
        raw_bytes = self._read_shm_slice(shm_info, size)
        if raw_bytes is None:
            return
        raw = memoryview(raw_bytes)

        vc = int(mesh_info.get("vertex_count", 0))
        ic = int(mesh_info.get("index_count", 0))
        tc = int(mesh_info.get("triangle_count", ic // 3))
        lc = int(mesh_info.get("loop_count", 0))
        has_uv = bool(mesh_info.get("has_uv", False))

        co_b = int(mesh_info.get("coordinates_bytes", 0))
        no_b = int(mesh_info.get("normals_bytes", 0))
        id_b = int(mesh_info.get("indices_bytes", 0))
        mi_b = int(mesh_info.get("material_indices_bytes", 0))
        uv_b = int(mesh_info.get("uvs_bytes", 0))
        tl_b = int(mesh_info.get("triangle_loops_bytes", 0))

        pos = 0
        positions = np.frombuffer(raw[pos:pos + co_b], dtype=np.float32).copy().reshape(vc, 3) if vc else np.empty((0, 3), dtype=np.float32)
        pos += co_b
        normals = np.frombuffer(raw[pos:pos + no_b], dtype=np.float32).copy().reshape(vc, 3) if (vc and no_b) else np.empty((0, 3), dtype=np.float32)
        pos += no_b
        indices = np.frombuffer(raw[pos:pos + id_b], dtype=np.uint32).copy().reshape(tc, 3) if tc else np.empty((0, 3), dtype=np.uint32)
        pos += id_b
        mat_indices = np.frombuffer(raw[pos:pos + mi_b], dtype=np.int32).copy() if (tc and mi_b) else np.empty((0,), dtype=np.int32)
        pos += mi_b
        uvs = np.frombuffer(raw[pos:pos + uv_b], dtype=np.float32).copy().reshape(lc, 2) if (has_uv and lc and uv_b) else None
        pos += uv_b
        tri_loops = np.frombuffer(raw[pos:pos + tl_b], dtype=np.uint32).copy().reshape(tc, 3) if (has_uv and tc and tl_b) else None

        with self._lock:
            prev = self._scene.meshes.get(mesh_uuid)
            vrev = (prev.vertex_revision + 1) if prev else 1
            trev = (prev.topology_revision + 1) if prev else 1
            self._scene.meshes[mesh_uuid] = MeshData(
                mesh_uuid=mesh_uuid,
                positions=positions,
                normals=normals,
                indices=indices,
                material_indices=mat_indices,
                uvs=uvs,
                triangle_loops=tri_loops,
                has_uv=has_uv,
                vertex_revision=vrev,
                topology_revision=trev,
            )
            self._scene.revision += 1
            rev = self._scene.revision
        self._notify(rev)

    def _apply_mesh_vertices_update(self, msg: dict) -> None:
        shm_info = msg.get("shared_memory")
        mesh_uuid = msg.get("mesh_uuid")
        if not mesh_uuid or not shm_info:
            return
        vc = int(msg.get("vertex_count", 0))
        co_b = int(msg.get("coordinates_bytes", 0))
        raw_bytes = self._read_shm_slice(shm_info, co_b)
        if raw_bytes is None:
            return
        positions = np.frombuffer(raw_bytes, dtype=np.float32).copy().reshape(vc, 3) if vc else np.empty((0, 3), dtype=np.float32)

        with self._lock:
            mesh = self._scene.meshes.get(mesh_uuid)
            if mesh is None:
                return
            mesh.positions = positions
            mesh.vertex_revision += 1
            self._scene.revision += 1
            rev = self._scene.revision
        self._notify(rev)

    def _apply_message(self, msg: dict, sock: socket.socket) -> None:
        event = msg.get("event")
        if event == "READY":
            shm_name = msg.get("shared_memory", "")
            if shm_name:
                self._open_shm(shm_name)
            with self._lock:
                self._scene.protocol_version = int(msg.get("protocol_version", 2))
            sock.sendall(b'{"event":"REQUEST_SNAPSHOT"}\n')
            return
        if event == "SCENE_LOADED":
            with self._lock:
                self._scene = SceneSnapshot(
                    protocol_version=self._scene.protocol_version,
                    revision=self._scene.revision + 1,
                )
                rev = self._scene.revision
            self._notify(rev)
            return
        if event == "WRITE_ACK":
            ack = WriteAck(
                command=str(msg.get("command", "")),
                ok=bool(msg.get("ok", False)),
                uuid=str(msg.get("uuid", "")),
                request_id=str(msg.get("request_id", "")),
                error=str(msg.get("error", "")),
                result=msg.get("result"),
                stdout=str(msg.get("stdout", "")),
            )
            if ack.request_id:
                with self._ack_cond:
                    self._acks[ack.request_id] = ack
                    while len(self._acks) > 1024:
                        self._acks.pop(next(iter(self._acks)))
                    self._ack_cond.notify_all()
            if self._on_write_ack is not None:
                self._on_write_ack(ack)
            return
        if event == "MESH_UPDATE":
            self._apply_mesh_update(msg)
            return
        if event == "MESH_VERTICES_UPDATE":
            self._apply_mesh_vertices_update(msg)
            return

        rev = 0
        with self._lock:
            if event == "VIEW_UPDATE":
                self._scene.view = ViewState(
                    source=str(msg.get("source", "")),
                    orthographic=(msg.get("projection") == "ORTHO"),
                    matrix_world=_to_mat4(msg["matrix_world"]) if "matrix_world" in msg else np.eye(4, dtype=np.float32),
                    fov_degrees=float(msg.get("fov_degrees", 45.0)),
                    lens_mm=float(msg.get("lens_mm", 50.0)),
                    sensor_width_mm=float(msg.get("sensor_width_mm", 36.0)),
                    ortho_scale=float(msg.get("ortho_scale", 10.0)),
                    clip_start=float(msg.get("clip_start", 0.01)),
                    clip_end=float(msg.get("clip_end", 1000.0)),
                )
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "INSTANCE_UPDATE":
                oid = msg["object_uuid"]
                self._scene.instances[oid] = InstanceData(
                    object_uuid=oid,
                    source_uuid=msg.get("source_uuid", oid),
                    mesh_uuid=msg["mesh_uuid"],
                    name=msg.get("name", ""),
                    object_type=msg.get("object_type", "MESH"),
                    is_instance=bool(msg.get("is_instance", False)),
                    material_uuids=list(msg.get("material_uuids") or []),
                    matrix_world=_to_mat4(msg["matrix_world"]),
                )
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "OBJECT_TRANSFORM":
                oid = msg["object_uuid"]
                mat = _to_mat4(msg["matrix_world"])
                if oid in self._scene.instances:
                    self._scene.instances[oid].matrix_world = mat
                    self._scene.revision += 1
                    rev = self._scene.revision
                elif oid in self._scene.scene_objects:
                    self._scene.scene_objects[oid].matrix_world = mat
                    self._scene.revision += 1
                    rev = self._scene.revision
            elif event == "OBJECT_DELETE":
                oid = msg["object_uuid"]
                self._scene.instances.pop(oid, None)
                self._scene.scene_objects.pop(oid, None)
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "MESH_DELETE":
                self._scene.meshes.pop(msg["mesh_uuid"], None)
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "MATERIAL_UPDATE":
                mid = msg["material_uuid"]
                bc = msg.get("base_color") or [0.8, 0.8, 0.8, 1.0]
                self._scene.materials[mid] = MaterialData(
                    material_uuid=mid,
                    name=msg.get("name", ""),
                    base_color=(float(bc[0]), float(bc[1]), float(bc[2]), float(bc[3] if len(bc) > 3 else 1.0)),
                    metallic=float(msg.get("metallic", 0.0)),
                    roughness=float(msg.get("roughness", 0.5)),
                    use_nodes=bool(msg.get("use_nodes", False)),
                    custom_properties=dict(msg.get("custom_properties") or {}),
                )
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "MATERIAL_DELETE":
                self._scene.materials.pop(msg["material_uuid"], None)
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "LIGHT_UPDATE":
                oid = msg["object_uuid"]
                col = msg.get("color") or [1.0, 1.0, 1.0]
                known = {"event", "object_uuid", "data_uuid", "name", "light_type", "color", "energy", "matrix_world"}
                extra = {k: v for k, v in msg.items() if k not in known}
                self._scene.lights[oid] = LightData(
                    object_uuid=oid,
                    data_uuid=msg.get("data_uuid", ""),
                    name=msg.get("name", ""),
                    light_type=msg.get("light_type", "POINT"),
                    color=(float(col[0]), float(col[1]), float(col[2])),
                    energy=float(msg.get("energy", 0.0)),
                    matrix_world=_to_mat4(msg["matrix_world"]),
                    extra=extra,
                )
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "LIGHT_DELETE":
                self._scene.lights.pop(msg["object_uuid"], None)
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "WORLD_UPDATE":
                col = msg.get("color") or [0.05, 0.05, 0.05]
                self._scene.world = WorldData(
                    world_uuid=msg.get("world_uuid", ""),
                    name=msg.get("name", ""),
                    color=(float(col[0]), float(col[1]), float(col[2])),
                    strength=float(msg.get("strength", 1.0)),
                    environment_texture=msg.get("environment_texture"),
                )
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "SCENE_OBJECT_UPDATE":
                oid = msg["object_uuid"]
                self._scene.scene_objects[oid] = SceneObjectData(
                    object_uuid=oid,
                    object_type=msg.get("object_type", ""),
                    name=msg.get("name", ""),
                    data_uuid=msg.get("data_uuid"),
                    matrix_world=_to_mat4(msg["matrix_world"]),
                    camera=msg.get("camera"),
                )
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "FRAME_CHANGE":
                self._scene.frame = int(msg.get("frame", 0))
                self._scene.revision += 1
                rev = self._scene.revision
        if rev:
            self._notify(rev)

    def _select_target(self, preferred_pid: int) -> tuple[SessionInfo, int]:
        sessions = discover_sessions()
        with self._lock:
            delta = self._switch_delta
            self._switch_delta = 0
            explicit_idx = self._switch_index
            self._switch_index = None

        if self._pinned_port is not None:
            host = self._pinned_host or "127.0.0.1"
            for s in sessions:
                if s.port == self._pinned_port:
                    return s, s.pid
            return SessionInfo(pid=0, host=host, port=self._pinned_port), 0

        if not sessions:
            return SessionInfo(pid=0, host=self._pinned_host or "127.0.0.1", port=8765), 0

        cur_idx = 0
        found = False
        for i, s in enumerate(sessions):
            if s.pid == preferred_pid:
                cur_idx = i
                found = True
                break
        if explicit_idx is not None and 0 <= explicit_idx < len(sessions):
            idx = explicit_idx
        elif delta != 0:
            idx = ((cur_idx if found else 0) + delta) % len(sessions)
        else:
            idx = cur_idx if found else 0
        target = sessions[idx]
        return target, target.pid

    def _receive_loop(self) -> None:
        preferred_pid = 0
        while self._running:
            target, preferred_pid = self._select_target(preferred_pid)
            with self._lock:
                self._active_session = target
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.5)
            try:
                sock.connect((target.host, target.port))
            except OSError:
                sock.close()
                preferred_pid = 0
                time.sleep(0.3)
                continue

            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(0.2)
            with self._send_lock:
                self._active_sock = sock
            self._connected = True
            buf = b""
            switching = False
            try:
                while self._running:
                    if self._pinned_port is None:
                        with self._lock:
                            if self._switch_delta != 0 or self._switch_index is not None:
                                switching = True
                                break
                    if self._snapshot_requested:
                        self._snapshot_requested = False
                        self._send_command({"event": "REQUEST_SNAPSHOT"})
                    try:
                        chunk = sock.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if line.strip():
                            self._apply_message(json.loads(line.decode("utf-8")), sock)
            except OSError:
                pass
            finally:
                self._connected = False
                with self._send_lock:
                    self._active_sock = None
                self._close_shm()
                sock.close()
                with self._lock:
                    self._scene = SceneSnapshot(
                        protocol_version=self._scene.protocol_version,
                        revision=self._scene.revision + 1,
                    )
                    rev = self._scene.revision
                self._notify(rev)
                if not switching:
                    preferred_pid = 0
                    time.sleep(0.2)
