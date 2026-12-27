"""Real-time ADLiveLink Python client (TCP control + mmap shared memory)."""

from __future__ import annotations

from collections import OrderedDict
import json
import mmap
from multiprocessing import shared_memory
import os
import socket
import struct
import threading
import time
from typing import Any, Callable, Iterable
from uuid import uuid4

import numpy as np

import base64
from .sessions import discover_sessions
from .types import (
    AppMessage,
    ArmatureData,
    BoneData,
    ColorAttributeData,
    ImageData,
    InstanceData,
    LightData,
    MaterialData,
    MaterialTextureRef,
    MeshData,
    ModifierData,
    NodeEditorContext,
    SceneInfo,
    SceneObjectData,
    SceneSnapshot,
    SessionInfo,
    UIContextData,
    VertexGroupWeights,
    ViewState,
    WorldData,
    WriteAck,
)

SHARED_MEMORY_SIZE = 64 * 1024 * 1024
WRITE_SHARED_MEMORY_SIZE = 32 * 1024 * 1024
# Payloads at or above this size get their own block that is unlinked once Blender
# acknowledges the write, so a ring wrap can never corrupt a large write-back.
LARGE_WRITE_THRESHOLD = 256 * 1024
WRITE_BLOB_RETAIN_TIMEOUT = 10.0
# Maximum single JSONL line / unterminated incoming buffer size (matches server limit).
MAX_INCOMING_LINE_BYTES = 4 * 1024 * 1024

TOPIC_APP_MESSAGE = "app_message"
TOPIC_SCENE_META = "scene_meta"
TOPIC_RENDER_INSTANCES = "render_instances"
TOPIC_RENDER_GEOMETRY = "render_geometry"
TOPIC_VIEWPORT = "viewport"
TOPIC_UI_CONTEXT = "ui_context"
TOPIC_ALL = "all"

ALL_TOPICS: frozenset[str] = frozenset(
    {
        TOPIC_APP_MESSAGE,
        TOPIC_SCENE_META,
        TOPIC_RENDER_INSTANCES,
        TOPIC_RENDER_GEOMETRY,
        TOPIC_VIEWPORT,
        TOPIC_UI_CONTEXT,
    }
)

SCENE_TOPICS: frozenset[str] = frozenset(
    {
        TOPIC_SCENE_META,
        TOPIC_RENDER_INSTANCES,
        TOPIC_RENDER_GEOMETRY,
        TOPIC_VIEWPORT,
        TOPIC_UI_CONTEXT,
    }
)

_EVENT_TOPIC: dict[str, str] = {
    "APP_MESSAGE": TOPIC_APP_MESSAGE,
    "SCENE_UPDATE": TOPIC_SCENE_META,
    "FRAME_CHANGE": TOPIC_SCENE_META,
    "WORLD_UPDATE": TOPIC_SCENE_META,
    "WORLD_CLEARED": TOPIC_SCENE_META,
    "SCENE_LOADED": TOPIC_SCENE_META,
    "INSTANCE_UPDATE": TOPIC_RENDER_INSTANCES,
    "OBJECT_TRANSFORM": TOPIC_RENDER_INSTANCES,
    "OBJECT_MODIFIERS_UPDATE": TOPIC_RENDER_INSTANCES,
    "OBJECT_DELETE": TOPIC_RENDER_INSTANCES,
    "SCENE_OBJECT_UPDATE": TOPIC_RENDER_INSTANCES,
    "MATERIAL_UPDATE": TOPIC_RENDER_INSTANCES,
    "MATERIAL_DELETE": TOPIC_RENDER_INSTANCES,
    "IMAGE_UPDATE": TOPIC_RENDER_INSTANCES,
    "IMAGE_DELETE": TOPIC_RENDER_INSTANCES,
    "LIGHT_UPDATE": TOPIC_RENDER_INSTANCES,
    "LIGHT_DELETE": TOPIC_RENDER_INSTANCES,
    "ARMATURE_UPDATE": TOPIC_RENDER_INSTANCES,
    "ARMATURE_DELETE": TOPIC_RENDER_INSTANCES,
    "MESH_UPDATE": TOPIC_RENDER_GEOMETRY,
    "MESH_VERTICES_UPDATE": TOPIC_RENDER_GEOMETRY,
    "MESH_DELETE": TOPIC_RENDER_GEOMETRY,
    "VIEW_UPDATE": TOPIC_VIEWPORT,
    "UI_CONTEXT_UPDATE": TOPIC_UI_CONTEXT,
}


def _normalize_topics(topics: Iterable[str]) -> frozenset[str]:
    if isinstance(topics, (str, bytes)) or not isinstance(topics, Iterable):
        raise ValueError("subscriptions must be an iterable of topic strings")
    normalized: set[str] = set()
    unknown: list[str] = []
    for item in topics:
        if not isinstance(item, str):
            raise ValueError(f"topic name must be a string, got {type(item).__name__}")
        if item == TOPIC_ALL:
            normalized.update(ALL_TOPICS)
        elif item in ALL_TOPICS:
            normalized.add(item)
        else:
            unknown.append(item)
    if unknown:
        raise ValueError(
            f"Unknown subscription topic(s): {', '.join(sorted(set(unknown)))}. "
            f"Valid topics: {', '.join(sorted(ALL_TOPICS | {TOPIC_ALL}))}"
        )
    return frozenset(normalized)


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
        on_app_message: Callable[[AppMessage], None] | None = None,
        subscriptions: Iterable[str] | None = None,
        auto_request_snapshot: bool | None = None,
    ) -> None:
        self._pinned_host = host
        self._pinned_port = port
        self._on_update = on_update
        self._on_write_ack = on_write_ack
        self._on_app_message = on_app_message
        if subscriptions is not None:
            topic_set = _normalize_topics(subscriptions)
            self._subscribed_topic_set: frozenset[str] | None = topic_set
            self._subscriptions: list[str] | None = sorted(topic_set)
        else:
            self._subscribed_topic_set = None
            self._subscriptions = None
        self._auto_request_snapshot_override: bool | None = (
            bool(auto_request_snapshot) if auto_request_snapshot is not None else None
        )
        if self._auto_request_snapshot_override is not None:
            self._auto_request_snapshot = self._auto_request_snapshot_override
        elif self._subscribed_topic_set is None:
            self._auto_request_snapshot = True
        else:
            self._auto_request_snapshot = bool(self._subscribed_topic_set & SCENE_TOPICS)
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._ack_cond = threading.Condition()
        self._acks: dict[str, WriteAck] = {}
        self._active_sock: socket.socket | None = None
        self._write_shm: shared_memory.SharedMemory | None = None
        self._write_shm_size = 0
        self._write_shm_offset = 0
        self._write_ring_inflight: dict[str, tuple[int, int, float]] = {}
        self._write_blobs_lock = threading.Lock()
        self._write_blobs: dict[str, tuple[shared_memory.SharedMemory, float]] = {}
        self._update_event = threading.Event()
        self._ready_event = threading.Event()
        self._running = False
        self._connected = False
        self._has_snapshot_data = False
        self._thread: threading.Thread | None = None
        self._shm: mmap.mmap | None = None
        self._shm_name = ""
        self._shm_size = 0
        self._mailbox_maps: OrderedDict[str, tuple[mmap.mmap, int]] = OrderedDict()
        self._mesh_mailbox_names: dict[str, set[str]] = {}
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
    def capabilities(self) -> frozenset[str]:
        with self._lock:
            return self._scene.capabilities

    def has_capability(self, capability: str) -> bool:
        with self._lock:
            return capability in self._scene.capabilities

    @property
    def active_session(self) -> SessionInfo | None:
        with self._lock:
            return self._active_session

    def start(self) -> None:
        if self._running:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._running = True
        self._thread = threading.Thread(target=self._receive_loop, name="adlivelink-client", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        was_running = self._running
        self._running = False
        thread = self._thread
        if thread is not None:
            if thread is threading.current_thread():
                # Invoked from inside a callback on the receive thread: signal exit and
                # let _receive_loop finish cleanly instead of raising RuntimeError on self-join.
                return
            thread.join(timeout=2.0)
            if not thread.is_alive():
                self._thread = None
        if not was_running and thread is None:
            return
        self._close_shm()
        self._close_mailboxes()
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

    @property
    def subscriptions(self) -> list[str] | None:
        with self._lock:
            return list(self._subscriptions) if self._subscriptions is not None else None

    def set_subscriptions(
        self,
        topics: Iterable[str],
        *,
        request_id: str | None = None,
    ) -> bool:
        """Configure subscribed topics and send SET_SUBSCRIPTIONS if connected.

        The configured topic list is also replayed automatically on reconnect (READY).
        """
        topic_set = _normalize_topics(topics)
        sorted_topics = sorted(topic_set)
        need_snapshot = False
        with self._lock:
            prev_topics = self._subscribed_topic_set
            self._subscribed_topic_set = topic_set
            self._subscriptions = sorted_topics
            if self._auto_request_snapshot_override is None:
                self._auto_request_snapshot = bool(topic_set & SCENE_TOPICS)
            if prev_topics is not None:
                added_scene = (topic_set - prev_topics) & SCENE_TOPICS
                if added_scene and self._connected:
                    need_snapshot = True
            if TOPIC_RENDER_GEOMETRY not in topic_set:
                self._scene.meshes.clear()
            if TOPIC_RENDER_INSTANCES not in topic_set:
                self._scene.instances.clear()
                self._scene.materials.clear()
                self._scene.images.clear()
                self._scene.lights.clear()
                self._scene.armatures.clear()
                self._scene.scene_objects.clear()
                self._scene.modifiers.clear()
            if TOPIC_VIEWPORT not in topic_set:
                self._scene.view = None
            if TOPIC_UI_CONTEXT not in topic_set:
                self._scene.ui_context = None
            if TOPIC_SCENE_META not in topic_set:
                self._scene.world = None
                self._scene.scene_info = None
        cmd: dict[str, Any] = {"event": "SET_SUBSCRIPTIONS", "topics": sorted_topics}
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        sent = self._send_command(cmd)
        if sent and need_snapshot:
            self.request_snapshot()
        return sent

    def wait_for_ready(self, timeout: float = 5.0) -> bool:
        """Block until the client has connected and completed the READY handshake."""
        return self._ready_event.wait(timeout=timeout)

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
        """Return the client write ring; caller must hold ``_send_lock``."""
        target_size = max(WRITE_SHARED_MEMORY_SIZE, int(min_size))
        if self._write_shm is not None and self._write_shm_size >= target_size:
            return self._write_shm
        self._close_write_ring_locked()
        name = f"ad-live-link-in-{os.getpid()}-{uuid4().hex[:12]}"
        self._write_shm = shared_memory.SharedMemory(name=name, create=True, size=target_size)
        self._write_shm_size = target_size
        self._write_shm_offset = 0
        return self._write_shm

    def _close_write_ring_locked(self) -> None:
        """Close the write ring; caller must hold ``_send_lock``."""
        self._write_ring_inflight.clear()
        if self._write_shm is not None:
            try:
                self._write_shm.close()
            except (OSError, BufferError, ValueError):
                pass
            try:
                self._write_shm.unlink()
            except OSError:
                pass
            self._write_shm = None
            self._write_shm_size = 0
            self._write_shm_offset = 0

    def _close_write_shm(self) -> None:
        with self._write_blobs_lock:
            rids = list(self._write_blobs)
        for rid in rids:
            self._release_write_blob(rid)
        with self._send_lock:
            self._close_write_ring_locked()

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

    def send_app_message(
        self,
        channel: str,
        payload: Any,
        *,
        request_id: str | None = None,
    ) -> bool:
        """Send a transient APP_MESSAGE to peer Blender add-ons (never modifies bpy.data or Undo).

        Payloads at or above LARGE_WRITE_THRESHOLD (256 KiB) are automatically staged in shared memory.
        """
        if not channel:
            raise ValueError("channel must be a non-empty string")
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        cmd: dict[str, Any] = {"event": "APP_MESSAGE", "channel": str(channel)}
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        if len(raw) >= LARGE_WRITE_THRESHOLD:
            self._stage_payload(cmd, raw)
            return self._send_staged(cmd)
        cmd["payload"] = payload
        return self._send_command(cmd)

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
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        if raw:
            self._stage_payload(cmd, raw)
        return self._send_staged(cmd)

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

        rid = str(request_id) if request_id is not None else str(uuid4())
        cmd: dict[str, Any] = {
            "event": "READ_RNA_PROPERTY",
            "target_type": target_type,
            "uuid": uuid,
            "data_path": data_path,
            "request_id": rid,
        }
        if target_name is not None:
            cmd["target_name"] = target_name
        return self._send_command(cmd)

    def read_image_pixels(
        self,
        image_uuid: str = "",
        *,
        image_name: str | None = None,
        mode: str = "rgba8",
        inline_base64: bool = False,
        timeout: float = 10.0,
    ) -> tuple[np.ndarray | bytes | None, dict[str, Any]]:
        """Request image pixels ('rgba8' -> uint8(H,W,4), 'rgba32f' -> float32(H,W,4), or 'packed' -> bytes)."""

        rid = str(uuid4())
        cmd: dict[str, Any] = {
            "event": "READ_IMAGE_PIXELS",
            "mode": mode,
            "inline_base64": bool(inline_base64),
            "request_id": rid,
        }
        if image_uuid:
            cmd["image_uuid"] = image_uuid
        if image_name is not None:
            cmd["image_name"] = image_name
        if not self._send_command(cmd):
            return None, {"error": "Not connected"}
        ack = self.wait_for_ack(rid, timeout=timeout)
        if ack is None:
            return None, {"error": "Timed out waiting for READ_IMAGE_PIXELS ack"}
        if not ack.ok or not isinstance(ack.result, dict):
            return None, {"error": ack.error or "READ_IMAGE_PIXELS failed"}

        meta = dict(ack.result)
        size = int(meta.get("size", 0))
        if size == 0:
            raw = b""
        elif "data_b64" in meta:
            raw = base64.b64decode(meta["data_b64"])
        elif isinstance(meta.get("shared_memory"), dict):
            raw_slice = self._read_shm_slice(meta["shared_memory"], size)
            if raw_slice is None:
                return None, {"error": "Failed to read image payload from shared memory"}
            raw = bytes(raw_slice)
        else:
            return None, {"error": "Missing image payload in READ_IMAGE_PIXELS response"}

        if mode == "packed":
            return raw, meta
        w = int(meta.get("width", 0))
        h = int(meta.get("height", 0))
        if w <= 0 or h <= 0:
            return np.empty((0, 0, 4), dtype=np.uint8 if mode == "rgba8" else np.float32), meta
        dtype = np.uint8 if mode == "rgba8" else np.float32
        arr = np.frombuffer(raw, dtype=dtype).copy().reshape(h, w, 4)
        return arr, meta

    def exec_python(
        self,
        code: str,
        *,
        args: Any = None,
        payload: bytes | None = None,
        request_id: str | None = None,
    ) -> bool:
        """Run a script on Blender's main thread (enable it in ADLiveLink add-on preferences).

        The script sees bpy, args, scene, payload (bytes|None) and may assign `result` (JSON-able).
        """

        cmd: dict[str, Any] = {"event": "EXEC_PYTHON", "code": code, "args": args}
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        if payload:
            self._stage_payload(cmd, bytes(payload))
        return self._send_staged(cmd)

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
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        if size > 0:
            self._stage_payload(cmd, raw)
        return self._send_staged(cmd)

    @staticmethod
    def _close_blob(blob: shared_memory.SharedMemory) -> None:
        try:
            blob.close()
        except OSError:
            pass
        try:
            blob.unlink()
        except (FileNotFoundError, OSError):
            pass

    def _release_write_blob(self, request_id) -> None:
        """Unlink a one-off write-back block and release any ring reservation once acknowledged."""

        if not request_id:
            return
        rid = str(request_id)
        with self._send_lock:
            self._write_ring_inflight.pop(rid, None)
        with self._write_blobs_lock:
            entry = self._write_blobs.pop(rid, None)
        if entry is not None:
            self._close_blob(entry[0])

    def _reap_write_blobs(self) -> None:
        now = time.monotonic()
        expired: list[shared_memory.SharedMemory] = []
        with self._write_blobs_lock:
            for rid, (blob, deadline) in list(self._write_blobs.items()):
                if deadline <= now:
                    self._write_blobs.pop(rid, None)
                    expired.append(blob)
        for blob in expired:
            self._close_blob(blob)

    def _stage_one_off_blob(self, command: dict[str, Any], request_id: str, raw: bytes) -> None:
        size = len(raw)
        self._reap_write_blobs()
        blob_name = f"ad-live-link-in-{os.getpid()}-b-{uuid4().hex}"
        blob = shared_memory.SharedMemory(name=blob_name, create=True, size=size)
        blob.buf[:size] = raw
        with self._write_blobs_lock:
            prev = self._write_blobs.pop(request_id, None)
            self._write_blobs[request_id] = (blob, time.monotonic() + WRITE_BLOB_RETAIN_TIMEOUT)
        if prev is not None:
            self._close_blob(prev[0])
        command["shared_memory"] = {
            "name": blob.name,
            "offset": 0,
            "size": size,
            "total_size": size,
        }

    def _stage_payload(self, command: dict[str, Any], raw: bytes) -> None:
        """Attach a shared-memory descriptor to a write-back command.

        Large payloads get a dedicated block that lives until ``WRITE_ACK`` arrives, so a
        ring wrap or a reallocation can never overwrite them. Small payloads use the ring
        with unacknowledged-range protection and fall back to a dedicated block if the
        target ring region is still in-flight.
        """

        request_id = str(command.get("request_id") or uuid4().hex)
        command["request_id"] = request_id
        size = len(raw)
        if size >= LARGE_WRITE_THRESHOLD:
            self._stage_one_off_blob(command, request_id, raw)
            return
        fallback_blob = False
        with self._send_lock:
            shm = self._ensure_write_shm(size)
            aligned = (size + 15) & ~15
            now = time.monotonic()
            expired_rids = [rid for rid, (_s, _e, dl) in self._write_ring_inflight.items() if dl <= now]
            for rid in expired_rids:
                self._write_ring_inflight.pop(rid, None)
            offset = self._write_shm_offset
            if offset + aligned > self._write_shm_size:
                offset = 0
            end = offset + aligned
            overlaps = any(
                not (end <= s or offset >= e)
                for s, e, _dl in self._write_ring_inflight.values()
            )
            if overlaps:
                fallback_blob = True
            else:
                self._write_shm_offset = end
                shm.buf[offset:offset + size] = raw
                self._write_ring_inflight[request_id] = (offset, end, now + WRITE_BLOB_RETAIN_TIMEOUT)
                command["shared_memory"] = {
                    "name": shm.name,
                    "offset": offset,
                    "size": size,
                    "total_size": self._write_shm_size,
                }
        if fallback_blob:
            self._stage_one_off_blob(command, request_id, raw)

    def _send_staged(self, command: dict[str, Any]) -> bool:
        if self._send_command(command):
            return True
        # No connection: drop the one-off block instead of leaking it until the timeout.
        self._release_write_blob(command.get("request_id"))
        return False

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
        if payload:
            self._stage_payload(cmd, payload)
        return self._send_staged(cmd)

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

    def write_modifier(
        self,
        object_uuid: str,
        action: str = "UPDATE",
        *,
        name: str | None = None,
        new_name: str | None = None,
        modifier_type: str | None = None,
        index: int | None = None,
        from_index: int | None = None,
        to_index: int | None = None,
        show_viewport: bool | None = None,
        show_render: bool | None = None,
        show_in_editmode: bool | None = None,
        show_on_cage: bool | None = None,
        is_active: bool | None = None,
        properties: dict[str, Any] | None = None,
        node_inputs: dict[str, Any] | list[dict[str, Any]] | None = None,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        cmd: dict[str, Any] = {
            "event": "WRITE_MODIFIER",
            "object_uuid": object_uuid,
            "action": action.upper(),
        }
        if name is not None:
            cmd["name"] = name
        if new_name is not None:
            cmd["new_name"] = new_name
        if modifier_type is not None:
            cmd["modifier_type"] = modifier_type
        if index is not None:
            cmd["index"] = int(index)
        if from_index is not None:
            cmd["from_index"] = int(from_index)
        if to_index is not None:
            cmd["to_index"] = int(to_index)
        if show_viewport is not None:
            cmd["show_viewport"] = bool(show_viewport)
        if show_render is not None:
            cmd["show_render"] = bool(show_render)
        if show_in_editmode is not None:
            cmd["show_in_editmode"] = bool(show_in_editmode)
        if show_on_cage is not None:
            cmd["show_on_cage"] = bool(show_on_cage)
        if is_active is not None:
            cmd["is_active"] = bool(is_active)
        if properties is not None:
            cmd["properties"] = properties
        if node_inputs is not None:
            cmd["node_inputs"] = node_inputs
        if echo:
            cmd["echo"] = True
        if request_id is not None:
            cmd["request_id"] = str(request_id)
        return self._send_command(cmd)

    def add_modifier(
        self,
        object_uuid: str,
        modifier_type: str,
        *,
        name: str | None = None,
        index: int | None = None,
        properties: dict[str, Any] | None = None,
        node_inputs: dict[str, Any] | list[dict[str, Any]] | None = None,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        return self.write_modifier(
            object_uuid,
            "ADD",
            name=name,
            modifier_type=modifier_type,
            index=index,
            properties=properties,
            node_inputs=node_inputs,
            echo=echo,
            request_id=request_id,
        )

    def update_modifier(
        self,
        object_uuid: str,
        name: str | None = None,
        *,
        index: int | None = None,
        new_name: str | None = None,
        show_viewport: bool | None = None,
        show_render: bool | None = None,
        show_in_editmode: bool | None = None,
        show_on_cage: bool | None = None,
        is_active: bool | None = None,
        properties: dict[str, Any] | None = None,
        node_inputs: dict[str, Any] | list[dict[str, Any]] | None = None,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        return self.write_modifier(
            object_uuid,
            "UPDATE",
            name=name,
            index=index,
            new_name=new_name,
            show_viewport=show_viewport,
            show_render=show_render,
            show_in_editmode=show_in_editmode,
            show_on_cage=show_on_cage,
            is_active=is_active,
            properties=properties,
            node_inputs=node_inputs,
            echo=echo,
            request_id=request_id,
        )

    def remove_modifier(
        self,
        object_uuid: str,
        name: str | None = None,
        *,
        index: int | None = None,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        return self.write_modifier(
            object_uuid,
            "REMOVE",
            name=name,
            index=index,
            echo=echo,
            request_id=request_id,
        )

    def move_modifier(
        self,
        object_uuid: str,
        to_index: int,
        *,
        name: str | None = None,
        from_index: int | None = None,
        echo: bool = False,
        request_id: str | None = None,
    ) -> bool:
        return self.write_modifier(
            object_uuid,
            "MOVE",
            name=name,
            from_index=from_index,
            to_index=to_index,
            echo=echo,
            request_id=request_id,
        )

    def wait_for_snapshot(self, timeout: float = 5.0) -> bool:
        """Block until READY completes and at least one post-handshake scene update arrives."""

        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            with self._lock:
                if self._connected and self._ready_event.is_set() and self._has_snapshot_data:
                    return True
            self._update_event.wait(timeout=0.05)
            self._update_event.clear()
        with self._lock:
            return self._connected and self._ready_event.is_set() and self._has_snapshot_data

    def snapshot(self) -> SceneSnapshot:
        """Return a shallow thread-safe snapshot of the current scene.

        Top-level collection containers (dicts and modifier lists) are copied,
        while individual data objects and numpy arrays are shared references
        and should be treated as read-only by callers.
        """

        with self._lock:
            s = self._scene
            return SceneSnapshot(
                meshes=dict(s.meshes),
                instances=dict(s.instances),
                materials=dict(s.materials),
                images=dict(s.images),
                lights=dict(s.lights),
                armatures=dict(s.armatures),
                scene_objects=dict(s.scene_objects),
                modifiers={k: list(v) for k, v in s.modifiers.items()},
                world=s.world,
                view=s.view,
                scene_info=s.scene_info,
                ui_context=s.ui_context,
                frame=s.frame,
                protocol_version=s.protocol_version,
                capabilities=s.capabilities,
                revision=s.revision,
            )

    def _open_shm(self, name: str, size: int = SHARED_MEMORY_SIZE) -> None:
        size = int(size) if size and int(size) > 0 else SHARED_MEMORY_SIZE
        if not name or (self._shm is not None and self._shm_name == name and self._shm_size == size):
            return
        self._close_shm()
        self._close_mailboxes()
        self._shm = mmap.mmap(-1, size, tagname=name, access=mmap.ACCESS_READ)
        self._shm_name = name
        self._shm_size = size

    def _close_shm(self) -> None:
        if self._shm is not None:
            try:
                self._shm.close()
            except OSError:
                pass
            self._shm = None
            self._shm_name = ""
            self._shm_size = 0

    def _notify(self, rev: int) -> None:
        self._update_event.set()
        cb = self._on_update
        if cb is not None:
            try:
                cb(rev)
            except Exception:
                import traceback

                traceback.print_exc()

    def _request_slice_recovery(self) -> None:
        """Ask for a fresh snapshot when a payload slice could not be read intact."""

        now = time.monotonic()
        if now - self._last_torn_recovery >= 0.5:
            self._last_torn_recovery = now
            self.request_snapshot()

    def _mailbox_view(self, name: str, total_size: int) -> mmap.mmap | None:
        """Map (and LRU-cache) a per-mesh mailbox block; mappings are reused across updates."""

        entry = self._mailbox_maps.get(name)
        if entry is not None and entry[1] >= total_size:
            self._mailbox_maps.move_to_end(name)
            return entry[0]
        if entry is not None:
            try:
                entry[0].close()
            except (OSError, BufferError, ValueError):
                pass
            self._mailbox_maps.pop(name, None)
        try:
            view = mmap.mmap(-1, total_size, tagname=name, access=mmap.ACCESS_READ)
        except OSError:
            return None
        self._mailbox_maps[name] = (view, total_size)
        while len(self._mailbox_maps) > 128:
            _oldest_name, (oldest, _size) = self._mailbox_maps.popitem(last=False)
            try:
                oldest.close()
            except (OSError, BufferError, ValueError):
                pass
        return view

    def _release_mesh_mailboxes(self, mesh_uuid: str) -> None:
        names = self._mesh_mailbox_names.pop(mesh_uuid, None)
        if not names:
            return
        for name in names:
            entry = self._mailbox_maps.pop(name, None)
            if entry is not None:
                try:
                    entry[0].close()
                except (OSError, BufferError, ValueError):
                    pass

    def _close_mailboxes(self) -> None:
        for view, _size in self._mailbox_maps.values():
            try:
                view.close()
            except (OSError, BufferError, ValueError):
                pass
        self._mailbox_maps.clear()
        self._mesh_mailbox_names.clear()

    def _read_mailbox_slice(self, shm_info: dict, size: int) -> bytes | None:
        """Read one revision of a per-mesh mailbox block through its seqlock.

        The block is reused for every update of that mesh, so the slice is only accepted
        when the sequence is unchanged before and after copying. A slice superseded by a
        newer write is skipped silently: the newer revision's message follows on the
        control channel.
        """

        name = str(shm_info.get("name") or "")
        offset = int(shm_info.get("offset", 0))
        total_size = max(int(shm_info.get("total_size", 0)), offset + size)
        view = self._mailbox_view(name, total_size)
        if view is None:
            self._request_slice_recovery()
            return None
        revision = int(shm_info.get("revision", 0) or 0)
        for _attempt in range(16):
            try:
                seq, payload_size = struct.unpack_from("<QQ", view, 0)
            except (struct.error, ValueError):
                self._request_slice_recovery()
                return None
            payload_size = int(payload_size)
            if seq & 1:
                time.sleep(0.001)
                continue
            if seq == 0:
                self._request_slice_recovery()
                return None
            if seq > revision:
                return None  # superseded by a newer revision of the same mailbox key
            if revision and seq < revision:
                self._request_slice_recovery()
                return None
            if payload_size > len(view) - offset or (size > 0 and payload_size < size):
                self._request_slice_recovery()
                return None
            data = bytearray(memoryview(view)[offset:offset + payload_size])
            seq_after = struct.unpack_from("<Q", view, 0)[0]
            if seq_after == seq:
                return data
            time.sleep(0.001)
        self._request_slice_recovery()
        return None

    def _read_shm_slice(self, shm_info: dict, size: int) -> bytes | None:
        """Read payload bytes from a per-mesh mailbox, a one-off block, or the main ring."""

        offset = int(shm_info["offset"])
        blob_name = str(shm_info.get("name") or "")
        if blob_name and blob_name != self._shm_name:
            if shm_info.get("mailbox"):
                return self._read_mailbox_slice(shm_info, size)
            total_size = max(int(shm_info.get("total_size", 0)), offset + size)
            try:
                blob = mmap.mmap(-1, total_size, tagname=blob_name, access=mmap.ACCESS_READ)
            except OSError:
                # The sender already reclaimed the block (retain window/cap exceeded).
                self._request_slice_recovery()
                return None
            try:
                return bytes(memoryview(blob)[offset:offset + size])
            finally:
                blob.close()

        if self._shm is None or offset + size > (self._shm_size or SHARED_MEMORY_SIZE):
            return None
        msg_gen = shm_info.get("generation")
        if msg_gen is None or self._shm[:8] != b"ADLLRING":
            return bytes(memoryview(self._shm)[offset:offset + size])
        msg_gen_u32 = int(msg_gen) & 0xFFFFFFFF
        for _attempt in range(16):
            state_before, seq_before = struct.unpack_from("<QQ", self._shm, 8)
            if seq_before & 1:
                time.sleep(0.001)
                continue
            cur_gen = (state_before >> 32) & 0xFFFFFFFF
            cur_end = state_before & 0xFFFFFFFF
            safe = (cur_gen == msg_gen_u32) or (
                cur_gen == ((msg_gen_u32 + 1) & 0xFFFFFFFF) and cur_end <= offset
            )
            if not safe:
                self._request_slice_recovery()
                return None
            data = bytes(memoryview(self._shm)[offset:offset + size])
            state_after, seq_after = struct.unpack_from("<QQ", self._shm, 8)
            if seq_after == seq_before and state_after == state_before:
                return data
            after_gen = (state_after >> 32) & 0xFFFFFFFF
            after_end = state_after & 0xFFFFFFFF
            after_safe = (after_gen == msg_gen_u32) or (
                after_gen == ((msg_gen_u32 + 1) & 0xFFFFFFFF) and after_end <= offset
            )
            if not after_safe:
                self._request_slice_recovery()
                return None
            time.sleep(0.001)
        self._request_slice_recovery()
        return None

    def _apply_mesh_update(self, msg: dict) -> int:
        shm_info = msg.get("shared_memory")
        mesh_info = msg.get("mesh")
        mesh_uuid = msg.get("mesh_uuid")
        if not mesh_uuid or not shm_info or not mesh_info:
            return 0
        size = int(shm_info.get("size", 0))
        if size < 0:
            return 0
        raw_bytes = self._read_shm_slice(shm_info, size)
        if raw_bytes is None:
            return 0
        shm_name = str(shm_info.get("name") or "")
        if shm_name and shm_info.get("mailbox"):
            self._mesh_mailbox_names.setdefault(mesh_uuid, set()).add(shm_name)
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
        ex_uv_b = int(mesh_info.get("extra_uvs_bytes", 0))
        col_b = int(mesh_info.get("color_attributes_bytes", 0))
        vw_b = int(mesh_info.get("vertex_weights_bytes", 0))
        vw_count = int(mesh_info.get("vertex_weight_count", 0))

        if min(vc, ic, tc, lc, co_b, no_b, id_b, mi_b, uv_b, tl_b, ex_uv_b, col_b, vw_b, vw_count) < 0:
            return 0
        total_needed = co_b + no_b + id_b + mi_b + uv_b + tl_b + ex_uv_b + col_b + vw_b
        if total_needed > len(raw):
            return 0
        if vc and co_b < vc * 12:
            return 0
        if tc and id_b < tc * 12:
            return 0
        if tc and mi_b and mi_b < tc * 4:
            return 0
        if has_uv and lc and uv_b and uv_b < lc * 8:
            return 0
        if tc and tl_b and tl_b < tc * 12:
            return 0

        # Normals are per-vertex (V*3) unless the sender marks them as per-corner
        # (index_count*3) to preserve split normals; fall back to a length check
        # for older senders that do not set the flag.
        per_corner_normals = bool(
            mesh_info.get("per_corner_normals", bool(ic) and ic != vc and no_b >= ic * 12)
        )
        normal_rows = ic if per_corner_normals else vc

        pos = 0
        positions = np.frombuffer(raw[pos:pos + vc * 12], dtype=np.float32).reshape(vc, 3) if vc else np.empty((0, 3), dtype=np.float32)
        pos += co_b
        if normal_rows and no_b >= normal_rows * 12:
            normals = np.frombuffer(raw[pos:pos + normal_rows * 12], dtype=np.float32).reshape(normal_rows, 3)
        else:
            normals = np.empty((0, 3), dtype=np.float32)
        pos += no_b
        indices = np.frombuffer(raw[pos:pos + tc * 12], dtype=np.uint32).reshape(tc, 3) if tc else np.empty((0, 3), dtype=np.uint32)
        pos += id_b
        mat_indices = np.frombuffer(raw[pos:pos + tc * 4], dtype=np.int32) if (tc and mi_b) else np.empty((0,), dtype=np.int32)
        pos += mi_b
        uvs = np.frombuffer(raw[pos:pos + lc * 8], dtype=np.float32).reshape(lc, 2) if (has_uv and lc and uv_b) else None
        pos += uv_b
        tri_loops = np.frombuffer(raw[pos:pos + tc * 12], dtype=np.uint32).reshape(tc, 3) if (tc and tl_b) else None
        pos += tl_b

        # Section 7: extra UV layers (non-active layers in uv_layers order)
        active_uv_layer = str(mesh_info.get("active_uv_layer", ""))
        uv_layers_dict: dict[str, np.ndarray] = {}
        uv_layers_meta = mesh_info.get("uv_layers")
        if isinstance(uv_layers_meta, list) and lc > 0:
            ex_pos = pos
            ex_end = pos + ex_uv_b
            layer_bytes = lc * 8
            active_used = False
            for layer_meta in uv_layers_meta:
                if not isinstance(layer_meta, dict):
                    continue
                lname = str(layer_meta.get("name", ""))
                is_active = bool(layer_meta.get("active", False)) and not active_used
                if is_active and uvs is not None:
                    active_used = True
                    uv_layers_dict[lname] = uvs
                elif ex_pos + layer_bytes <= ex_end:
                    uv_layers_dict[lname] = np.frombuffer(raw[ex_pos:ex_pos + layer_bytes], dtype=np.float32).reshape(lc, 2)
                    ex_pos += layer_bytes
        elif uvs is not None and active_uv_layer:
            uv_layers_dict[active_uv_layer] = uvs
        pos += ex_uv_b

        # Section 8: color attributes (POINT or CORNER RGBA float32)
        active_color_attribute = str(mesh_info.get("active_color_attribute", ""))
        color_attrs_dict: dict[str, ColorAttributeData] = {}
        color_attrs_meta = mesh_info.get("color_attributes")
        if isinstance(color_attrs_meta, list) and col_b > 0:
            c_pos = pos
            c_end = pos + col_b
            for attr_meta in color_attrs_meta:
                if not isinstance(attr_meta, dict):
                    continue
                cname = str(attr_meta.get("name", ""))
                domain = str(attr_meta.get("domain", ""))
                data_type = str(attr_meta.get("data_type", "FLOAT_COLOR"))
                abyte = int(attr_meta.get("bytes", 0))
                count = vc if domain == "POINT" else (lc if domain == "CORNER" else 0)
                needed = count * 16
                if abyte < 0 or c_pos + abyte > c_end:
                    break
                if count > 0 and abyte >= needed:
                    vals = np.frombuffer(raw[c_pos:c_pos + needed], dtype=np.float32).reshape(count, 4)
                    color_attrs_dict[cname] = ColorAttributeData(
                        name=cname,
                        domain=domain,
                        data_type=data_type,
                        values=vals,
                        active=bool(attr_meta.get("active", False)),
                        active_render=bool(attr_meta.get("active_render", False)),
                    )
                c_pos += abyte
        pos += col_b

        # Section 9: sparse CSR vertex group weights
        raw_vg_names = mesh_info.get("vertex_group_names")
        vg_names = [str(n) for n in raw_vg_names] if isinstance(raw_vg_names, list) else []
        if vw_b > 0 and vw_count > 0:
            off_b = (vc + 1) * 4
            w_b = vw_count * 4
            gi_b = vw_count * 2
            if off_b + w_b + gi_b <= vw_b:
                vw_offsets = np.frombuffer(raw[pos:pos + off_b], dtype=np.uint32)
                vw_weights = np.frombuffer(raw[pos + off_b:pos + off_b + w_b], dtype=np.float32)
                vw_indices = np.frombuffer(raw[pos + off_b + w_b:pos + off_b + w_b + gi_b], dtype=np.uint16)
                vertex_weights = VertexGroupWeights(
                    group_names=vg_names,
                    offsets=vw_offsets,
                    weights=vw_weights,
                    group_indices=vw_indices,
                )
            else:
                vertex_weights = VertexGroupWeights(group_names=vg_names)
        else:
            vertex_weights = VertexGroupWeights(group_names=vg_names)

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
                active_uv_layer=active_uv_layer,
                uv_layers=uv_layers_dict,
                active_color_attribute=active_color_attribute,
                color_attributes=color_attrs_dict,
                vertex_weights=vertex_weights,
                per_corner_normals=per_corner_normals,
                vertex_revision=vrev,
                topology_revision=trev,
            )
            self._scene.revision += 1
            rev = self._scene.revision
        return rev

    def _apply_mesh_vertices_update(self, msg: dict) -> int:
        shm_info = msg.get("shared_memory")
        mesh_uuid = msg.get("mesh_uuid")
        if not mesh_uuid or not shm_info:
            return 0
        vc = int(msg.get("vertex_count", 0))
        co_b = int(msg.get("coordinates_bytes", 0))
        if vc < 0 or co_b < 0 or (vc and co_b < vc * 12):
            return 0
        raw_bytes = self._read_shm_slice(shm_info, co_b)
        if raw_bytes is None or (vc and len(raw_bytes) < vc * 12):
            return 0
        shm_name = str(shm_info.get("name") or "")
        if shm_name and shm_info.get("mailbox"):
            self._mesh_mailbox_names.setdefault(mesh_uuid, set()).add(shm_name)
        positions = np.frombuffer(memoryview(raw_bytes)[:vc * 12], dtype=np.float32).reshape(vc, 3) if vc else np.empty((0, 3), dtype=np.float32)

        need_recovery = False
        with self._lock:
            mesh = self._scene.meshes.get(mesh_uuid)
            if mesh is None or mesh.positions.shape[0] != vc:
                need_recovery = True
                rev = 0
            else:
                mesh.positions = positions
                mesh.vertex_revision += 1
                self._scene.revision += 1
                rev = self._scene.revision
        if need_recovery:
            self._request_slice_recovery()
        return rev

    def _apply_message(self, msg: dict, sock: socket.socket) -> int:
        event = msg.get("event")
        if event == "READY":
            shm_name = msg.get("shared_memory", "")
            if shm_name:
                self._open_shm(shm_name, int(msg.get("shared_memory_size") or SHARED_MEMORY_SIZE))
            raw_caps = msg.get("capabilities")
            caps = frozenset(c for c in raw_caps if isinstance(c, str)) if isinstance(raw_caps, list) else frozenset()
            with self._lock:
                self._scene.protocol_version = int(msg.get("protocol_version", 2))
                self._scene.capabilities = caps
                subs = list(self._subscriptions) if self._subscriptions is not None else None
                auto_snap = self._auto_request_snapshot
            if subs is not None and "subscriptions" in caps:
                self._send_command({"event": "SET_SUBSCRIPTIONS", "topics": subs})
            if auto_snap:
                self._send_command({"event": "REQUEST_SNAPSHOT"})
            self._ready_event.set()
            return 0
        if event == "SCENE_LOADED":
            topic_set = self._subscribed_topic_set
            if topic_set is not None and not (topic_set & SCENE_TOPICS):
                return 0
            self._close_mailboxes()
            with self._lock:
                self._has_snapshot_data = False
                self._scene = SceneSnapshot(
                    protocol_version=self._scene.protocol_version,
                    capabilities=self._scene.capabilities,
                    revision=self._scene.revision + 1,
                )
                rev = self._scene.revision
            return rev
        if event in _EVENT_TOPIC:
            topic_set = self._subscribed_topic_set
            if topic_set is not None and _EVENT_TOPIC[event] not in topic_set:
                return 0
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
                self._release_write_blob(ack.request_id)
                with self._ack_cond:
                    self._acks[ack.request_id] = ack
                    while len(self._acks) > 1024:
                        self._acks.pop(next(iter(self._acks)))
                    self._ack_cond.notify_all()
            cb = self._on_write_ack
            if cb is not None:
                try:
                    cb(ack)
                except Exception:
                    import traceback

                    traceback.print_exc()
            return 0
        if event == "APP_MESSAGE":
            channel = str(msg.get("channel", ""))
            rid = msg.get("request_id")
            shm_info = msg.get("shared_memory")
            if isinstance(shm_info, dict):
                size = int(shm_info.get("size", 0))
                raw_bytes = self._read_shm_slice(shm_info, size)
                if raw_bytes is None:
                    return 0
                try:
                    payload = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else None
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return 0
            else:
                payload = msg.get("payload")
            cb = self._on_app_message
            if cb is not None:
                try:
                    cb(
                        AppMessage(
                            channel=channel,
                            payload=payload,
                            request_id=str(rid) if rid is not None else None,
                        )
                    )
                except Exception:
                    import traceback

                    traceback.print_exc()
            return 0
        if event == "MESH_UPDATE":
            return self._apply_mesh_update(msg)
        if event == "MESH_VERTICES_UPDATE":
            return self._apply_mesh_vertices_update(msg)

        rev = 0
        with self._lock:
            if event == "VIEW_UPDATE":
                self._scene.view = ViewState(
                    source=str(msg.get("source", "")),
                    orthographic=(msg.get("projection") == "ORTHO"),
                    matrix_world=_to_mat4(msg["matrix_world"]) if "matrix_world" in msg else np.eye(4, dtype=np.float32),
                    projection_matrix=_to_mat4(msg["projection_matrix"]) if "projection_matrix" in msg else None,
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
                    visible_viewport=bool(msg.get("visible_viewport", True)),
                    visible_render=bool(msg.get("visible_render", True)),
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
                self._scene.modifiers.pop(oid, None)
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "OBJECT_MODIFIERS_UPDATE":
                oid = msg["object_uuid"]
                raw_mods = msg.get("modifiers") or []
                parsed_mods = [
                    ModifierData(
                        index=int(m.get("index", idx)),
                        name=str(m.get("name", "")),
                        type=str(m.get("type", "")),
                        show_viewport=bool(m.get("show_viewport", True)),
                        show_render=bool(m.get("show_render", True)),
                        show_in_editmode=bool(m.get("show_in_editmode", True)),
                        show_on_cage=bool(m.get("show_on_cage", False)),
                        is_active=bool(m.get("is_active", False)),
                        node_group_uuid=m.get("node_group_uuid"),
                        node_group_name=m.get("node_group_name"),
                        properties=dict(m.get("properties") or {}),
                        node_inputs=list(m.get("node_inputs") or []),
                    )
                    for idx, m in enumerate(raw_mods)
                ]
                if parsed_mods:
                    self._scene.modifiers[oid] = parsed_mods
                else:
                    self._scene.modifiers.pop(oid, None)
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "MESH_DELETE":
                mesh_uuid = msg["mesh_uuid"]
                self._scene.meshes.pop(mesh_uuid, None)
                self._release_mesh_mailboxes(mesh_uuid)
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "MATERIAL_UPDATE":
                mid = msg["material_uuid"]
                bc = msg.get("base_color") or [0.8, 0.8, 0.8, 1.0]
                raw_textures = msg.get("textures") or []
                textures = [
                    MaterialTextureRef(
                        node_name=str(t.get("node_name", "")),
                        image_uuid=str(t.get("image_uuid", "")),
                        image_name=str(t.get("image_name", "")),
                        colorspace=str(t.get("colorspace", "")),
                        projection=str(t.get("projection", "FLAT")),
                        extension=str(t.get("extension", "REPEAT")),
                    )
                    for t in raw_textures
                    if isinstance(t, dict)
                ]
                self._scene.materials[mid] = MaterialData(
                    material_uuid=mid,
                    name=msg.get("name", ""),
                    base_color=(float(bc[0]), float(bc[1]), float(bc[2]), float(bc[3] if len(bc) > 3 else 1.0)),
                    metallic=float(msg.get("metallic", 0.0)),
                    roughness=float(msg.get("roughness", 0.5)),
                    use_nodes=bool(msg.get("use_nodes", False)),
                    textures=textures,
                    custom_properties=dict(msg.get("custom_properties") or {}),
                )
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "MATERIAL_DELETE":
                self._scene.materials.pop(msg["material_uuid"], None)
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "IMAGE_UPDATE":
                iid = msg["image_uuid"]
                self._scene.images[iid] = ImageData(
                    image_uuid=iid,
                    name=str(msg.get("name", "")),
                    filepath=str(msg.get("filepath", "")),
                    filepath_raw=str(msg.get("filepath_raw", "")),
                    source=str(msg.get("source", "FILE")),
                    file_format=str(msg.get("file_format", "")),
                    width=int(msg.get("width", 0)),
                    height=int(msg.get("height", 0)),
                    channels=int(msg.get("channels", 4)),
                    is_float=bool(msg.get("is_float", False)),
                    packed=bool(msg.get("packed", False)),
                    colorspace=str(msg.get("colorspace", "")),
                    alpha_mode=str(msg.get("alpha_mode", "STRAIGHT")),
                )
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "IMAGE_DELETE":
                self._scene.images.pop(msg["image_uuid"], None)
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "ARMATURE_UPDATE":
                oid = msg["object_uuid"]
                raw_bones = msg.get("bones") or []
                bones = [
                    BoneData(
                        name=str(b.get("name", "")),
                        parent=str(b["parent"]) if b.get("parent") else None,
                        use_deform=bool(b.get("use_deform", True)),
                        head=tuple(float(v) for v in (b.get("head") or (0.0, 0.0, 0.0))[:3]),
                        tail=tuple(float(v) for v in (b.get("tail") or (0.0, 0.0, 0.0))[:3]),
                        rest_matrix=_to_mat4(b["rest_matrix"]) if "rest_matrix" in b else np.eye(4, dtype=np.float32),
                        pose_matrix=_to_mat4(b["pose_matrix"]) if "pose_matrix" in b else np.eye(4, dtype=np.float32),
                    )
                    for b in raw_bones
                    if isinstance(b, dict)
                ]
                self._scene.armatures[oid] = ArmatureData(
                    object_uuid=oid,
                    data_uuid=str(msg.get("data_uuid", "")),
                    name=str(msg.get("name", "")),
                    matrix_world=_to_mat4(msg["matrix_world"]) if "matrix_world" in msg else np.eye(4, dtype=np.float32),
                    bones=bones,
                )
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "ARMATURE_DELETE":
                self._scene.armatures.pop(msg["object_uuid"], None)
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "UI_CONTEXT_UPDATE":
                raw_ne = msg.get("node_editor")
                node_ed = (
                    NodeEditorContext(
                        tree_type=str(raw_ne.get("tree_type", "")),
                        tree_name=str(raw_ne.get("tree_name", "")),
                        active_node=str(raw_ne.get("active_node", "")),
                        selected_nodes=[str(n) for n in (raw_ne.get("selected_nodes") or [])],
                    )
                    if isinstance(raw_ne, dict)
                    else None
                )
                self._scene.ui_context = UIContextData(
                    mode=str(msg.get("mode", "OBJECT")),
                    workspace=str(msg.get("workspace", "")),
                    active_object_uuid=msg.get("active_object_uuid"),
                    active_object_name=str(msg.get("active_object_name", "")),
                    selected_object_uuids=[str(u) for u in (msg.get("selected_object_uuids") or [])],
                    active_material_index=int(msg.get("active_material_index", -1)),
                    active_material_uuid=msg.get("active_material_uuid"),
                    active_modifier=str(msg.get("active_modifier", "")),
                    active_shape_key=str(msg.get("active_shape_key", "")),
                    active_vertex_group=str(msg.get("active_vertex_group", "")),
                    active_uv_layer=str(msg.get("active_uv_layer", "")),
                    active_color_attribute=str(msg.get("active_color_attribute", "")),
                    active_bone=str(msg.get("active_bone", "")),
                    selected_bones=[str(b) for b in (msg.get("selected_bones") or [])],
                    properties_tabs=[str(t) for t in (msg.get("properties_tabs") or [])],
                    node_editor=node_ed,
                )
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "LIGHT_UPDATE":
                oid = msg["object_uuid"]
                col = msg.get("color") or [1.0, 1.0, 1.0]
                known = {
                    "event", "object_uuid", "data_uuid", "name", "light_type",
                    "color", "energy", "visible_viewport", "visible_render", "matrix_world",
                }
                extra = {k: v for k, v in msg.items() if k not in known}
                self._scene.lights[oid] = LightData(
                    object_uuid=oid,
                    data_uuid=msg.get("data_uuid", ""),
                    name=msg.get("name", ""),
                    light_type=msg.get("light_type", "POINT"),
                    color=(float(col[0]), float(col[1]), float(col[2])),
                    energy=float(msg.get("energy", 0.0)),
                    visible_viewport=bool(msg.get("visible_viewport", True)),
                    visible_render=bool(msg.get("visible_render", True)),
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
            elif event == "WORLD_CLEARED":
                self._scene.world = None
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
            elif event == "SCENE_UPDATE":
                fps = int(msg.get("fps", 24))
                fps_base = float(msg.get("fps_base", 1.0))
                effective_fps = float(msg.get("effective_fps", (fps / fps_base) if fps_base > 0.0 else float(fps)))
                frame_current = int(msg.get("frame_current", self._scene.frame))
                frame_start = int(msg.get("frame_start", 1))
                frame_end = int(msg.get("frame_end", 250))
                frame_step = max(1, int(msg.get("frame_step", 1)))
                default_frame_count = ((frame_end - frame_start) // frame_step + 1) if frame_end >= frame_start else 0
                span_frames = max(0, frame_end - frame_start + 1)
                default_duration = (float(span_frames) / effective_fps) if effective_fps > 0.0 else 0.0
                self._scene.scene_info = SceneInfo(
                    scene_uuid=str(msg.get("scene_uuid", "")),
                    name=str(msg.get("name", "")),
                    fps=fps,
                    fps_base=fps_base,
                    effective_fps=effective_fps,
                    frame_current=frame_current,
                    frame_subframe=float(msg.get("frame_subframe", 0.0)),
                    frame_start=frame_start,
                    frame_end=frame_end,
                    frame_step=frame_step,
                    frame_count=int(msg.get("frame_count", default_frame_count)),
                    duration_seconds=float(msg.get("duration_seconds", default_duration)),
                    use_preview_range=bool(msg.get("use_preview_range", False)),
                    frame_preview_start=int(msg.get("frame_preview_start", frame_start)),
                    frame_preview_end=int(msg.get("frame_preview_end", frame_end)),
                    resolution_x=int(msg.get("resolution_x", 1920)),
                    resolution_y=int(msg.get("resolution_y", 1080)),
                    resolution_percentage=int(msg.get("resolution_percentage", 100)),
                    pixel_aspect_x=float(msg.get("pixel_aspect_x", 1.0)),
                    pixel_aspect_y=float(msg.get("pixel_aspect_y", 1.0)),
                    render_engine=str(msg.get("render_engine", "")),
                    active_camera_uuid=msg.get("active_camera_uuid"),
                    unit_system=str(msg.get("unit_system", "METRIC")),
                    unit_scale_length=float(msg.get("unit_scale_length", 1.0)),
                    view_transform=str(msg.get("view_transform", "")),
                    look=str(msg.get("look", "")),
                    exposure=float(msg.get("exposure", 0.0)),
                    gamma=float(msg.get("gamma", 1.0)),
                    custom_properties=dict(msg.get("custom_properties") or {}),
                )
                self._scene.frame = frame_current
                self._scene.revision += 1
                rev = self._scene.revision
            elif event == "FRAME_CHANGE":
                frame = int(msg.get("frame", 0))
                self._scene.frame = frame
                self._scene.scene_info.frame_current = frame
                if "frame_subframe" in msg:
                    self._scene.scene_info.frame_subframe = float(msg["frame_subframe"])
                self._scene.revision += 1
                rev = self._scene.revision
        return rev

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
                    if b"\n" not in buf:
                        if len(buf) > MAX_INCOMING_LINE_BYTES:
                            break
                        continue
                    lines = buf.split(b"\n")
                    buf = lines.pop()
                    oversized = len(buf) > MAX_INCOMING_LINE_BYTES
                    latest_rev = 0
                    for line in lines:
                        if len(line) > MAX_INCOMING_LINE_BYTES:
                            oversized = True
                            break
                        if not line.strip():
                            continue
                        try:
                            msg = json.loads(line.decode("utf-8"))
                            if not isinstance(msg, dict):
                                continue
                            rev = self._apply_message(msg, sock)
                        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError, struct.error):
                            continue
                        if rev > latest_rev:
                            latest_rev = rev
                            if msg.get("event") != "SCENE_LOADED":
                                with self._lock:
                                    self._has_snapshot_data = True
                    if latest_rev:
                        self._notify(latest_rev)
                    if oversized:
                        break
            except OSError:
                pass
            finally:
                self._connected = False
                self._ready_event.clear()
                with self._send_lock:
                    self._active_sock = None
                self._close_shm()
                self._close_mailboxes()
                sock.close()
                with self._lock:
                    self._has_snapshot_data = False
                    self._scene = SceneSnapshot(
                        protocol_version=self._scene.protocol_version,
                        revision=self._scene.revision + 1,
                    )
                    rev = self._scene.revision
                self._notify(rev)
                if not switching:
                    preferred_pid = 0
                    time.sleep(0.2)
        self._close_write_shm()
