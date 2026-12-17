"""Blender handlers that connect scene changes to the transport layer."""

from __future__ import annotations

import ctypes
import json
import sys
from time import perf_counter
from uuid import uuid4
import zlib

import bpy
from bpy.app.handlers import persistent

from .config import CONTROL_HOST, CONTROL_PORT, SHARED_MEMORY_TOTAL_SIZE
from .extractor import (
    MESH_CONVERTIBLE_TYPES,
    collect_instance_binding,
    collect_instance_transform_update,
    collect_light_update,
    collect_material_update,
    collect_mesh_update,
    collect_mesh_vertices_update,
    collect_scene_object_update,
    collect_world_update,
    instance_uuid,
    mesh_asset_uuid,
    object_material_uuids,
)
from .session_registry import remove_session, write_session
from .transport import ControlChannel, IncomingSharedMemoryCache, SharedMemoryRingBuffer
from .uuid_registry import UUID_PROPERTY, build_uuid_owners, ensure_all_uuids, ensure_unique_uuid
from .view_state import apply_view_state_write, collect_view_state_if_changed
from .writer import (
    apply_binary_blob_write,
    apply_exec_python,
    apply_rna_property,
    apply_text_block_write,
    apply_camera_write,
    apply_custom_properties_write,
    apply_delete_datablock,
    apply_frame_write,
    apply_light_write,
    apply_material_write,
    apply_mesh_data_write,
    apply_mesh_vertices_write,
    apply_object_transform_write,
    apply_world_write,
)

_WRITE_COMMAND_EVENTS = frozenset(
    {
        "WRITE_MATERIAL_DATA",
        "WRITE_MESH_VERTICES",
        "WRITE_MESH_DATA",
        "WRITE_OBJECT_TRANSFORM",
        "WRITE_LIGHT_DATA",
        "WRITE_WORLD_DATA",
        "WRITE_CAMERA_DATA",
        "WRITE_VIEW_STATE",
        "WRITE_FRAME",
        "WRITE_CUSTOM_PROPERTIES",
        "DELETE_DATABLOCK",
        "WRITE_TEXT_BLOCK",
        "WRITE_BINARY_BLOB",
        "WRITE_RNA_PROPERTY",
        "READ_RNA_PROPERTY",
        "EXEC_PYTHON",
    }
)


def _build_win32_ime_probe():
    """Return a zero-arg callable that reports whether Blender's UI thread has an active IME context."""

    if sys.platform != "win32":
        return lambda: False
    from ctypes import wintypes

    class _GuiThreadInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hwndActive", wintypes.HWND),
            ("hwndFocus", wintypes.HWND),
            ("hwndCapture", wintypes.HWND),
            ("hwndMenuOwner", wintypes.HWND),
            ("hwndMoveSize", wintypes.HWND),
            ("hwndCaret", wintypes.HWND),
            ("rcCaret", wintypes.RECT),
        ]

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        imm32 = ctypes.WinDLL("imm32", use_last_error=True)
    except OSError:
        return lambda: False

    info_size = ctypes.sizeof(_GuiThreadInfo)

    def _active() -> bool:
        info = _GuiThreadInfo()
        info.cbSize = info_size
        if not user32.GetGUIThreadInfo(kernel32.GetCurrentThreadId(), ctypes.byref(info)):
            return False
        for hwnd in (info.hwndFocus, info.hwndActive):
            if not hwnd:
                continue
            himc = imm32.ImmGetContext(hwnd)
            if himc:
                imm32.ImmReleaseContext(hwnd, himc)
                return True
        return False

    return _active


_is_text_input_active = _build_win32_ime_probe()
EDIT_MODE_MIN_FLUSH_INTERVAL = 0.008
EDIT_MODE_MAX_FLUSH_INTERVAL = 0.25


class LiveLinkRuntime:
    def __init__(self):
        self.ring = None
        self.control = None
        self._incoming_shm = IncomingSharedMemoryCache()
        self._deferred_commands = []
        self._suppressed_mesh_echoes: dict[int, float] = {}
        self._registered = False
        self._known_instances = {}
        self._instance_meshes = {}
        self._instance_materials = {}
        self._mesh_topologies = {}
        self._mesh_mat_hashes = {}
        self._sculpt_payload_hashes = {}
        self._known_materials = {}
        self._known_lights = {}
        self._known_scene_objects = {}
        self._scene_object_matrices = {}
        self._last_world_signature = None
        self._dirty_materials = False
        self._dirty_lights = False
        self._dirty_world = False
        self._dirty_scene_objects = False
        self._last_view_signature = None
        self._timer_registered = False
        self._view_draw_handler = None
        self._uuid_owners = {}
        self._mesh_users = {}
        self._dependency_users = {}
        self._object_uuids = {}
        self._modifier_dependency_attributes = {}
        self._object_matrices = {}
        self._object_mode_active = None
        self._was_non_object_mode = False
        self._snapshot_pending = False
        self._history_transition = False
        self._structure_dirty = False
        self._last_scene_object_count = -1
        self._last_scene_pointer = None
        self._last_activity_time = perf_counter()
        self._last_edit_flush = 0.0
        self._last_edit_extract_s = 0.0
        self.sync_edit_mode = False
        self.sync_sculpt_mode = False
        self.sync_pose_mode = False
        self.sync_other_modes = False
        # Remote script execution is opt-in only (default OFF, toggled from the ADLiveLink panel).
        self.allow_exec_python = False
        self._pending_source_updates = {}
        self._last_consistency_check = 0.0
        self._stats = {"depsgraph": 0, "marked_coalesced": 0, "batches": 0,
                       "mesh_updates": 0, "payload_bytes": 0, "extract_ms": 0.0}
        self._stats_interval_start = perf_counter()

    @staticmethod
    def _mode_category(mode: str | None) -> str:
        if not mode or mode == "OBJECT":
            return "OBJECT"
        if mode.startswith("EDIT_"):
            return "EDIT"
        if mode.startswith("SCULPT"):
            return "SCULPT"
        if mode == "POSE":
            return "POSE"
        return "OTHER"

    @classmethod
    def _is_non_object_mode(cls) -> bool:
        return cls._mode_category(getattr(bpy.context, "mode", None)) != "OBJECT"

    def _is_sync_mode_allowed(self) -> bool:
        category = self._mode_category(getattr(bpy.context, "mode", None))
        if category == "OBJECT":
            return True
        if category == "EDIT":
            return self.sync_edit_mode
        if category == "SCULPT":
            return self.sync_sculpt_mode
        if category == "POSE":
            return self.sync_pose_mode
        return self.sync_other_modes

    def set_sync_mode_flags(
        self,
        *,
        edit: bool | None = None,
        sculpt: bool | None = None,
        pose: bool | None = None,
        other: bool | None = None,
    ) -> None:
        was_allowed = self._is_sync_mode_allowed()
        if edit is not None:
            self.sync_edit_mode = bool(edit)
        if sculpt is not None:
            self.sync_sculpt_mode = bool(sculpt)
        if pose is not None:
            self.sync_pose_mode = bool(pose)
        if other is not None:
            self.sync_other_modes = bool(other)
        now_allowed = self._is_sync_mode_allowed()
        if was_allowed == now_allowed or not self._is_non_object_mode():
            return
        if now_allowed:
            self._snapshot_pending = True
        else:
            self._object_mode_active = False
            self._pending_source_updates.clear()

    def set_sync_edit_mode(self, enabled: bool) -> None:
        self.set_sync_mode_flags(edit=enabled)

    def start(self):
        if self._registered:
            return
        ensure_all_uuids()
        self._uuid_owners = build_uuid_owners()
        shared_memory_name = f"ad-live-link-{uuid4().hex}"
        self.ring = SharedMemoryRingBuffer(SHARED_MEMORY_TOTAL_SIZE, shared_memory_name)
        self.control = ControlChannel(CONTROL_HOST, CONTROL_PORT, self.ring)
        try:
            self.control.start()
        except Exception:
            self.ring.close()
            self.ring = None
            self.control = None
            raise
        bpy.app.handlers.depsgraph_update_post.append(on_depsgraph_update)
        bpy.app.handlers.frame_change_post.append(on_frame_change)
        bpy.app.handlers.load_post.append(on_load_post)
        bpy.app.handlers.save_post.append(on_save_post)
        bpy.app.handlers.undo_pre.append(on_undo_redo_pre)
        bpy.app.handlers.undo_post.append(on_undo_redo_post)
        bpy.app.handlers.redo_pre.append(on_undo_redo_pre)
        bpy.app.handlers.redo_post.append(on_undo_redo_post)
        self._registered = True
        self._update_session_file()
        self.control.publish({"event": "READY", "protocol_version": 2, "control_host": CONTROL_HOST,
                              "control_port": self.control.port, "shared_memory": self.ring.name})
        wm = getattr(bpy.context, "window_manager", None)
        if wm is not None:
            self.sync_edit_mode = bool(getattr(wm, "live_link_sync_edit_mode", self.sync_edit_mode))
            self.sync_sculpt_mode = bool(getattr(wm, "live_link_sync_sculpt_mode", self.sync_sculpt_mode))
            self.sync_pose_mode = bool(getattr(wm, "live_link_sync_pose_mode", self.sync_pose_mode))
            self.sync_other_modes = bool(getattr(wm, "live_link_sync_other_modes", self.sync_other_modes))
            self.allow_exec_python = bool(getattr(wm, "live_link_allow_exec_python", self.allow_exec_python))
        self._object_mode_active = self._is_sync_mode_allowed()
        if self._object_mode_active:
            self.publish_scene_snapshot()
        else:
            self._snapshot_pending = True
        bpy.app.timers.register(_timer_tick, first_interval=0.05, persistent=True)
        self._timer_registered = True
        if self._view_draw_handler is None and hasattr(bpy.types, "SpaceView3D"):
            self._view_draw_handler = bpy.types.SpaceView3D.draw_handler_add(
                _on_view3d_draw, (), "WINDOW", "POST_VIEW"
            )

    def start_deferred(self):
        self.start()
        return None

    def stop(self):
        if not self._registered:
            return
        if self._view_draw_handler is not None and hasattr(bpy.types, "SpaceView3D"):
            try:
                bpy.types.SpaceView3D.draw_handler_remove(self._view_draw_handler, "WINDOW")
            except (ValueError, RuntimeError):
                pass
            self._view_draw_handler = None
        if self._timer_registered and bpy.app.timers.is_registered(_timer_tick):
            bpy.app.timers.unregister(_timer_tick)
        self._timer_registered = False
        _remove_handler(bpy.app.handlers.depsgraph_update_post, on_depsgraph_update)
        _remove_handler(bpy.app.handlers.frame_change_post, on_frame_change)
        _remove_handler(bpy.app.handlers.load_post, on_load_post)
        _remove_handler(bpy.app.handlers.save_post, on_save_post)
        _remove_handler(bpy.app.handlers.undo_pre, on_undo_redo_pre)
        _remove_handler(bpy.app.handlers.undo_post, on_undo_redo_post)
        _remove_handler(bpy.app.handlers.redo_pre, on_undo_redo_pre)
        _remove_handler(bpy.app.handlers.redo_post, on_undo_redo_post)
        remove_session()
        self._incoming_shm.close_all()
        self._deferred_commands.clear()
        self._suppressed_mesh_echoes.clear()
        self.control.stop()
        self.ring.close()
        self.control = None
        self.ring = None
        self._known_instances.clear()
        self._instance_meshes.clear()
        self._instance_materials.clear()
        self._mesh_topologies.clear()
        self._mesh_mat_hashes.clear()
        self._sculpt_payload_hashes.clear()
        self._known_materials.clear()
        self._known_lights.clear()
        self._known_scene_objects.clear()
        self._scene_object_matrices.clear()
        self._last_world_signature = None
        self._dirty_materials = False
        self._dirty_lights = False
        self._dirty_world = False
        self._dirty_scene_objects = False
        self._last_view_signature = None
        self._uuid_owners.clear()
        self._mesh_users.clear()
        self._dependency_users.clear()
        self._object_uuids.clear()
        self._modifier_dependency_attributes.clear()
        self._pending_source_updates.clear()
        self._object_matrices.clear()
        self._object_mode_active = None
        self._was_non_object_mode = False
        self._snapshot_pending = False
        self._history_transition = False
        self._structure_dirty = False
        self._last_scene_object_count = -1
        self._last_scene_pointer = None
        self._last_edit_extract_s = 0.0
        self._registered = False

    def _update_session_file(self, scene=None) -> None:
        if self.control is not None and self.ring is not None and self.control.port:
            write_session(CONTROL_HOST, self.control.port, self.ring.name, scene=scene)

    def publish_scene_updates(self, depsgraph):
        if self._history_transition or not self._is_sync_mode_allowed():
            return
        self._stats["depsgraph"] += 1
        mode_category = self._mode_category(getattr(bpy.context, "mode", None))
        in_non_object_mode = mode_category != "OBJECT"
        in_sculpt_mode = mode_category == "SCULPT"
        active_obj = getattr(bpy.context, "active_object", None) if in_sculpt_mode else None
        now = perf_counter()
        if self._suppressed_mesh_echoes:
            expired = [ptr for ptr, deadline in self._suppressed_mesh_echoes.items() if deadline < now]
            for ptr in expired:
                self._suppressed_mesh_echoes.pop(ptr, None)
        consumed_mesh_echoes = set()
        for update in depsgraph.updates:
            data_block = getattr(update.id, "original", update.id)
            if isinstance(data_block, (bpy.types.Scene, bpy.types.Collection)):
                if not in_non_object_mode:
                    self._structure_dirty = True
            if isinstance(data_block, bpy.types.Material):
                self._dirty_materials = True
            if isinstance(data_block, bpy.types.ShaderNodeTree):
                self._dirty_materials = True
                self._dirty_world = True
            if isinstance(data_block, bpy.types.World):
                self._dirty_world = True
            if isinstance(data_block, bpy.types.Light):
                self._dirty_lights = True
            if isinstance(data_block, (bpy.types.Camera, bpy.types.Armature, bpy.types.Lattice)):
                self._dirty_scene_objects = True
            if isinstance(data_block, (bpy.types.Mesh, bpy.types.Curve, bpy.types.MetaBall)):
                if update.is_updated_geometry or in_sculpt_mode:
                    mesh_ptr = data_block.as_pointer()
                    if mesh_ptr in self._suppressed_mesh_echoes:
                        consumed_mesh_echoes.add(mesh_ptr)
                    else:
                        for object_uuid in self._mesh_users.get(mesh_ptr, ()):
                            self._record_pending_source(object_uuid, geometry=True)
            if isinstance(data_block, bpy.types.Object):
                if data_block.type == "LIGHT":
                    self._dirty_lights = True
                elif data_block.type in MESH_CONVERTIBLE_TYPES or data_block.is_instancer:
                    pointer = data_block.as_pointer()
                    object_uuid = self._object_uuids.get(pointer)
                    if not object_uuid:
                        self._structure_dirty = True
                    else:
                        if update.is_updated_geometry or (in_sculpt_mode and data_block == active_obj):
                            data_ptr = data_block.data.as_pointer() if data_block.data is not None else 0
                            if data_ptr and data_ptr in self._suppressed_mesh_echoes:
                                consumed_mesh_echoes.add(data_ptr)
                            else:
                                self._record_pending_source(object_uuid, geometry=True)
                                if data_block.is_instancer or (not in_non_object_mode and data_block.modifiers):
                                    self._structure_dirty = True
                        elif update.is_updated_transform:
                            self._record_pending_source(object_uuid, transform=True)
                        if update.is_updated_shading:
                            self._dirty_materials = True
                            self._record_pending_source(object_uuid, transform=True)
                else:
                    self._dirty_scene_objects = True
            if update.is_updated_geometry or update.is_updated_transform:
                for object_uuid in self._dependency_users.get(data_block.as_pointer(), ()):
                    self._record_pending_source(
                        object_uuid,
                        geometry=bool(update.is_updated_geometry),
                        transform=bool(update.is_updated_transform),
                    )
        for ptr in consumed_mesh_echoes:
            self._suppressed_mesh_echoes.pop(ptr, None)

    def _record_pending_source(self, object_uuid, geometry=False, transform=False):
        flags = self._pending_source_updates.get(object_uuid)
        if flags is None:
            self._pending_source_updates[object_uuid] = [bool(geometry), bool(transform)]
        else:
            self._stats["marked_coalesced"] += 1
            flags[0] = flags[0] or bool(geometry)
            flags[1] = flags[1] or bool(transform)

    @staticmethod
    def _mesh_material_index_hash(mesh) -> int:
        poly_count = len(mesh.polygons)
        if poly_count == 0:
            return 0
        try:
            from array import array
            mat_ids = array("i", [0]) * poly_count
            mesh.polygons.foreach_get("material_index", mat_ids)
            return zlib.crc32(mat_ids.tobytes())
        except Exception:
            return 0

    def flush_dirty_objects(self) -> bool:
        if not self._is_sync_mode_allowed():
            self._pending_source_updates.clear()
            return False
        scene = getattr(bpy.context, "scene", None)
        if scene is None or not self._pending_source_updates:
            return False
        pending = self._pending_source_updates
        self._pending_source_updates = {}
        pending_objects = {}
        for obj in scene.objects:
            pointer = obj.as_pointer()
            object_uuid = self._object_uuids.get(pointer)
            if object_uuid in pending:
                geometry, transform = pending[object_uuid]
                pending_objects[pointer] = (obj, object_uuid, geometry, transform)
        if not pending_objects:
            return False
        started = perf_counter()
        depsgraph = bpy.context.evaluated_depsgraph_get()

        # O(dirty_objects) fast path for known single-instance objects (both transform-only and Edit Mode geometry).
        all_single_known = (
            not self._structure_dirty
            and all(
                self._known_instances.get(pointer) == {object_uuid}
                for pointer, (_obj, object_uuid, _geometry, _transform) in pending_objects.items()
            )
        )
        if all_single_known:
            mode_category = self._mode_category(getattr(bpy.context, "mode", None))
            in_non_object_mode = mode_category != "OBJECT"
            in_sculpt_mode = mode_category == "SCULPT"
            active_obj = getattr(bpy.context, "active_object", None) if in_sculpt_mode else None
            published = False
            sent_meshes = set()
            for _pointer, (obj, object_uuid, geometry, _transform) in pending_objects.items():
                evaluated_obj = obj.evaluated_get(depsgraph)
                matrix = self._matrix_signature(evaluated_obj)
                material_uuids = object_material_uuids(obj)
                mat_tuple = tuple(material_uuids)
                materials_changed = self._instance_materials.get(object_uuid) != mat_tuple
                if geometry and obj.type in MESH_CONVERTIBLE_TYPES and obj.data is not None:
                    mesh_uuid = mesh_asset_uuid(obj)
                    if mesh_uuid not in sent_meshes:
                        # In Sculpt Mode without modifiers/shape keys, PBVH writes directly to obj.data
                        # and does not refresh evaluated_obj.to_mesh().
                        use_original_mesh = (
                            obj.type == "MESH"
                            and in_sculpt_mode
                            and obj == active_obj
                            and not obj.modifiers
                            and obj.data.shape_keys is None
                        )
                        empty_mesh = False
                        if use_original_mesh:
                            source_mesh = obj.data
                            topology = (
                                len(source_mesh.vertices),
                                len(source_mesh.loops),
                                len(source_mesh.polygons),
                            )
                            if topology == self._mesh_topologies.get(mesh_uuid):
                                metadata, payload = collect_mesh_vertices_update(mesh_uuid, source_mesh)
                            else:
                                metadata, payload = collect_mesh_update(mesh_uuid, source_mesh)
                                self._mesh_topologies[mesh_uuid] = topology
                        else:
                            cached_topology = self._mesh_topologies.get(mesh_uuid)
                            try_light_mesh = (
                                obj.type == "MESH"
                                and in_non_object_mode
                                and cached_topology is not None
                                and not materials_changed
                            )
                            evaluated_mesh = evaluated_obj.to_mesh(preserve_all_data_layers=not try_light_mesh)
                            need_full_mesh = False
                            try:
                                if evaluated_mesh is None or len(evaluated_mesh.vertices) == 0:
                                    empty_mesh = True
                                else:
                                    topology = (
                                        len(evaluated_mesh.vertices),
                                        len(evaluated_mesh.loops),
                                        len(evaluated_mesh.polygons),
                                    )
                                    mat_hash = (
                                        self._mesh_material_index_hash(evaluated_mesh)
                                        if (mode_category == "EDIT" and len(obj.material_slots) > 1)
                                        else None
                                    )
                                    mat_assign_changed = (
                                        mat_hash is not None
                                        and self._mesh_mat_hashes.get(mesh_uuid) != mat_hash
                                    )
                                    if try_light_mesh and topology == cached_topology and not mat_assign_changed:
                                        metadata, payload = collect_mesh_vertices_update(mesh_uuid, evaluated_mesh)
                                    elif try_light_mesh:
                                        need_full_mesh = True
                                    else:
                                        metadata, payload = collect_mesh_update(mesh_uuid, evaluated_mesh)
                                        self._mesh_topologies[mesh_uuid] = topology
                                        if mat_hash is not None:
                                            self._mesh_mat_hashes[mesh_uuid] = mat_hash
                            finally:
                                evaluated_obj.to_mesh_clear()
                            if need_full_mesh:
                                evaluated_mesh = evaluated_obj.to_mesh()
                                try:
                                    if evaluated_mesh is None or len(evaluated_mesh.vertices) == 0:
                                        empty_mesh = True
                                    else:
                                        topology = (
                                            len(evaluated_mesh.vertices),
                                            len(evaluated_mesh.loops),
                                            len(evaluated_mesh.polygons),
                                        )
                                        metadata, payload = collect_mesh_update(mesh_uuid, evaluated_mesh)
                                        self._mesh_topologies[mesh_uuid] = topology
                                        if mode_category == "EDIT" and len(obj.material_slots) > 1:
                                            self._mesh_mat_hashes[mesh_uuid] = self._mesh_material_index_hash(evaluated_mesh)
                                finally:
                                    evaluated_obj.to_mesh_clear()

                        if empty_mesh:
                            self._structure_dirty = True
                            continue

                        if in_sculpt_mode and payload:
                            payload_sig = (topology, zlib.crc32(payload))
                            if self._sculpt_payload_hashes.get(mesh_uuid) == payload_sig:
                                sent_meshes.add(mesh_uuid)
                                continue
                            self._sculpt_payload_hashes[mesh_uuid] = payload_sig

                        self.control.publish(metadata, payload)
                        if payload:
                            self._stats["mesh_updates"] += 1
                            self._stats["payload_bytes"] += len(payload)
                        sent_meshes.add(mesh_uuid)
                    if self._instance_meshes.get(object_uuid) != mesh_uuid or materials_changed:
                        if material_uuids is None:
                            material_uuids = list(mat_tuple)
                        self._instance_meshes[object_uuid] = mesh_uuid
                        self._instance_materials[object_uuid] = mat_tuple
                        self._object_matrices[object_uuid] = matrix
                        self.control.publish(
                            {
                                "event": "INSTANCE_UPDATE",
                                "object_uuid": object_uuid,
                                "source_uuid": object_uuid,
                                "mesh_uuid": mesh_uuid,
                                "is_instance": False,
                                "object_type": obj.type,
                                "name": obj.name,
                                "material_uuids": material_uuids,
                                "matrix_world": list(matrix),
                            }
                        )
                    elif matrix != self._object_matrices.get(object_uuid):
                        self._object_matrices[object_uuid] = matrix
                        self.control.publish(
                            {
                                "event": "OBJECT_TRANSFORM",
                                "object_uuid": object_uuid,
                                "matrix_world": list(matrix),
                            }
                        )
                    published = True
                elif materials_changed and obj.type in MESH_CONVERTIBLE_TYPES:
                    mesh_uuid = self._instance_meshes.get(object_uuid) or mesh_asset_uuid(obj)
                    self._instance_meshes[object_uuid] = mesh_uuid
                    self._instance_materials[object_uuid] = mat_tuple
                    self._object_matrices[object_uuid] = matrix
                    self.control.publish(
                        {
                            "event": "INSTANCE_UPDATE",
                            "object_uuid": object_uuid,
                            "source_uuid": object_uuid,
                            "mesh_uuid": mesh_uuid,
                            "is_instance": False,
                            "object_type": obj.type,
                            "name": obj.name,
                            "material_uuids": material_uuids,
                            "matrix_world": list(matrix),
                        }
                    )
                    published = True
                elif matrix != self._object_matrices.get(object_uuid):
                    self._object_matrices[object_uuid] = matrix
                    self.control.publish(
                        {
                            "event": "OBJECT_TRANSFORM",
                            "object_uuid": object_uuid,
                            "matrix_world": list(matrix),
                        }
                    )
                    published = True
            elapsed_s = perf_counter() - started
            if in_non_object_mode:
                self._last_edit_extract_s = elapsed_s
            self._stats["batches"] += 1
            self._stats["extract_ms"] += elapsed_s * 1000.0
            return published

        changed_sources = {
            pointer: (obj, geometry, transform)
            for pointer, (obj, _object_uuid, geometry, transform) in pending_objects.items()
        }
        self._sync_evaluated_instances(depsgraph, changed_sources, scene=scene)
        elapsed_s = perf_counter() - started
        if self._is_non_object_mode():
            self._last_edit_extract_s = elapsed_s
        self._stats["batches"] += 1
        self._stats["extract_ms"] += elapsed_s * 1000.0
        return True

    def publish_scene_snapshot(self):
        scene = getattr(bpy.context, "scene", None)
        if self._history_transition or scene is None or not self._is_sync_mode_allowed():
            self._snapshot_pending = True
            return
        ensure_all_uuids()
        self._uuid_owners = build_uuid_owners()
        depsgraph = bpy.context.evaluated_depsgraph_get()
        signature, view_state = collect_view_state_if_changed(scene, None)
        if view_state is not None:
            self.control.publish(view_state)
            self._last_view_signature = signature
        self._pending_source_updates.clear()
        self._sync_materials(full_snapshot=True)
        self._sync_world(scene, full_snapshot=True)
        self._sync_evaluated_instances(depsgraph, full_snapshot=True, scene=scene)
        self._sync_lights(depsgraph, scene, full_snapshot=True)
        self._sync_non_mesh_objects(depsgraph, scene, full_snapshot=True)
        self._rebuild_dependency_maps(scene=scene)
        self._last_scene_object_count = len(scene.objects)
        self._last_scene_pointer = scene.as_pointer()
        self._structure_dirty = False
        self._dirty_materials = False
        self._dirty_lights = False
        self._dirty_world = False
        self._dirty_scene_objects = False
        self._snapshot_pending = False

    @staticmethod
    def _matrix_signature(obj):
        return tuple(float(value) for row in obj.matrix_world for value in row)

    def publish_scene_structure_changes(self):
        scene = getattr(bpy.context, "scene", None)
        if scene is None:
            return
        depsgraph = bpy.context.evaluated_depsgraph_get()
        self._sync_materials(full_snapshot=False)
        self._sync_world(scene, full_snapshot=False)
        self._sync_evaluated_instances(depsgraph, scene=scene)
        self._sync_lights(depsgraph, scene, full_snapshot=False)
        self._sync_non_mesh_objects(depsgraph, scene, full_snapshot=False)
        self._rebuild_dependency_maps(scene=scene)
        self._last_scene_object_count = len(scene.objects)
        self._last_scene_pointer = scene.as_pointer()
        self._structure_dirty = False
        self._dirty_materials = False
        self._dirty_lights = False
        self._dirty_world = False
        self._dirty_scene_objects = False

    def _flush_auxiliary_updates(self, scene) -> bool:
        if not (self._dirty_materials or self._dirty_lights or self._dirty_world or self._dirty_scene_objects):
            return False
        published = False
        depsgraph = None
        if self._dirty_materials:
            self._dirty_materials = False
            published = self._sync_materials(full_snapshot=False) or published
        if self._dirty_world:
            self._dirty_world = False
            published = self._sync_world(scene, full_snapshot=False) or published
        if self._dirty_lights:
            self._dirty_lights = False
            depsgraph = depsgraph or bpy.context.evaluated_depsgraph_get()
            published = self._sync_lights(depsgraph, scene, full_snapshot=False) or published
        if self._dirty_scene_objects:
            self._dirty_scene_objects = False
            depsgraph = depsgraph or bpy.context.evaluated_depsgraph_get()
            published = self._sync_non_mesh_objects(depsgraph, scene, full_snapshot=False) or published
        return published

    @staticmethod
    def _material_signature(payload: dict) -> tuple:
        custom_props = payload.get("custom_properties") or {}
        custom_json = json.dumps(custom_props, sort_keys=True, separators=(",", ":")) if custom_props else ""
        return (
            payload["name"],
            tuple(payload["base_color"]),
            payload["metallic"],
            payload["roughness"],
            payload["use_nodes"],
            custom_json,
        )

    def _sync_materials(self, full_snapshot=False) -> bool:
        published = False
        current = {}
        for material in bpy.data.materials:
            ensure_unique_uuid(material, self._uuid_owners)
            payload = collect_material_update(material)
            mat_uuid = payload["material_uuid"]
            sig = self._material_signature(payload)
            current[mat_uuid] = sig
            if full_snapshot or self._known_materials.get(mat_uuid) != sig:
                self.control.publish(payload)
                published = True
        for stale_uuid in set(self._known_materials) - set(current):
            self.control.publish({"event": "MATERIAL_DELETE", "material_uuid": stale_uuid})
            published = True
        self._known_materials = current
        return published

    @staticmethod
    def _light_signature(payload: dict) -> tuple:
        return (
            payload["name"],
            payload["data_uuid"],
            payload["light_type"],
            tuple(payload["color"]),
            payload["energy"],
            tuple(payload["matrix_world"]),
            payload.get("shadow_soft_size"),
            payload.get("angle"),
            payload.get("spot_size"),
            payload.get("spot_blend"),
            payload.get("shape"),
            payload.get("size"),
            payload.get("size_y"),
        )

    @staticmethod
    def _world_signature(payload: dict) -> tuple:
        return (
            payload["world_uuid"],
            payload["name"],
            tuple(payload["color"]),
            payload["strength"],
            payload["environment_texture"],
        )

    def _sync_world(self, scene, full_snapshot=False) -> bool:
        world = getattr(scene, "world", None)
        if world is None:
            return False
        ensure_unique_uuid(world, self._uuid_owners)
        payload = collect_world_update(world)
        sig = self._world_signature(payload)
        if full_snapshot or self._last_world_signature != sig:
            self.control.publish(payload)
            self._last_world_signature = sig
            return True
        return False

    def _sync_lights(self, depsgraph, scene, full_snapshot=False) -> bool:
        published = False
        current = {}
        for obj in scene.objects:
            if obj.type != "LIGHT" or obj.data is None:
                continue
            ensure_unique_uuid(obj, self._uuid_owners)
            ensure_unique_uuid(obj.data, self._uuid_owners)
            payload = collect_light_update(obj, depsgraph)
            light_uuid = payload["object_uuid"]
            sig = self._light_signature(payload)
            current[light_uuid] = sig
            if full_snapshot or self._known_lights.get(light_uuid) != sig:
                self.control.publish(payload)
                published = True
        for stale_uuid in set(self._known_lights) - set(current):
            self.control.publish({"event": "LIGHT_DELETE", "object_uuid": stale_uuid})
            published = True
        self._known_lights = current
        return published

    def _sync_non_mesh_objects(self, depsgraph, scene, full_snapshot=False) -> bool:
        published = False
        rendered_pointers = set(self._known_instances.keys())
        current_meta = {}
        current_matrices = {}
        for obj in scene.objects:
            if obj.type == "LIGHT":
                continue
            if obj.type in MESH_CONVERTIBLE_TYPES and obj.as_pointer() in rendered_pointers:
                continue
            ensure_unique_uuid(obj, self._uuid_owners)
            if obj.data is not None:
                ensure_unique_uuid(obj.data, self._uuid_owners)
            payload = collect_scene_object_update(obj, depsgraph)
            obj_uuid = payload["object_uuid"]
            cam_info = payload.get("camera")
            meta_sig = (
                payload["object_type"],
                payload["name"],
                payload["data_uuid"],
                tuple(sorted(cam_info.items())) if cam_info is not None else None,
            )
            mat_sig = tuple(payload["matrix_world"])
            current_meta[obj_uuid] = meta_sig
            current_matrices[obj_uuid] = mat_sig
            if full_snapshot or self._known_scene_objects.get(obj_uuid) != meta_sig:
                self.control.publish(payload)
                published = True
            elif self._scene_object_matrices.get(obj_uuid) != mat_sig:
                self.control.publish(
                    {
                        "event": "OBJECT_TRANSFORM",
                        "object_uuid": obj_uuid,
                        "matrix_world": payload["matrix_world"],
                    }
                )
                published = True
        for stale_uuid in set(self._known_scene_objects) - set(current_meta):
            if stale_uuid not in self._object_matrices:
                self.control.publish({"event": "OBJECT_DELETE", "object_uuid": stale_uuid})
                published = True
        self._known_scene_objects = current_meta
        self._scene_object_matrices = current_matrices
        return published

    def _sync_evaluated_instances(self, depsgraph, changed_sources=None, full_snapshot=False, scene=None):
        scene = scene or getattr(bpy.context, "scene", None)
        if scene is None:
            return
        changed_sources = changed_sources or {}
        scene_object_pointers = {obj.as_pointer() for obj in scene.objects}
        current_instances = {}
        instance_meshes = {}
        instance_materials = {}
        matrices = {}
        sent_meshes = set()
        active_meshes = set()
        empty_meshes = set()
        in_sculpt_mode = self._mode_category(getattr(bpy.context, "mode", None)) == "SCULPT"
        active_obj = getattr(bpy.context, "active_object", None) if in_sculpt_mode else None
        for instance in depsgraph.object_instances:
            if instance.object is None:
                continue
            evaluated_obj = instance.object
            original_obj = evaluated_obj.original
            source_pointer = original_obj.as_pointer()
            if original_obj.type not in MESH_CONVERTIBLE_TYPES or source_pointer not in scene_object_pointers:
                continue
            _source_uuid, render_uuid = instance_uuid(instance)
            mesh_uuid = mesh_asset_uuid(original_obj)
            if mesh_uuid in empty_meshes:
                continue
            source_change = changed_sources.get(source_pointer)
            geometry_changed = bool(source_change and source_change[1])
            transform_changed = bool(source_change and source_change[2])
            matrix = tuple(float(value) for row in instance.matrix_world for value in row)
            material_uuids = object_material_uuids(original_obj)
            mat_tuple = tuple(material_uuids)
            is_new_instance = render_uuid not in self._known_instances.get(source_pointer, set())
            mesh_binding_changed = self._instance_meshes.get(render_uuid) != mesh_uuid
            materials_changed = self._instance_materials.get(render_uuid) != mat_tuple
            mesh_unknown = mesh_uuid not in self._mesh_topologies
            matrix_changed = matrix != self._object_matrices.get(render_uuid)

            if (full_snapshot or mesh_unknown or geometry_changed) and mesh_uuid not in sent_meshes:
                use_original_mesh = (
                    original_obj.type == "MESH"
                    and in_sculpt_mode
                    and original_obj == active_obj
                    and not original_obj.modifiers
                    and original_obj.data is not None
                    and original_obj.data.shape_keys is None
                )
                empty_mesh = False
                if use_original_mesh:
                    source_mesh = original_obj.data
                    topology = (
                        len(source_mesh.vertices),
                        len(source_mesh.loops),
                        len(source_mesh.polygons),
                    )
                    metadata, payload = collect_mesh_update(mesh_uuid, source_mesh)
                    self._mesh_topologies[mesh_uuid] = topology
                else:
                    evaluated_mesh = evaluated_obj.to_mesh()
                    try:
                        if evaluated_mesh is None or len(evaluated_mesh.vertices) == 0:
                            empty_mesh = True
                        else:
                            topology = (
                                len(evaluated_mesh.vertices),
                                len(evaluated_mesh.loops),
                                len(evaluated_mesh.polygons),
                            )
                            metadata, payload = collect_mesh_update(mesh_uuid, evaluated_mesh)
                            self._mesh_topologies[mesh_uuid] = topology
                    finally:
                        evaluated_obj.to_mesh_clear()
                if empty_mesh:
                    empty_meshes.add(mesh_uuid)
                    continue
                self.control.publish(metadata, payload)
                if payload:
                    self._stats["mesh_updates"] += 1
                    self._stats["payload_bytes"] += len(payload)
                sent_meshes.add(mesh_uuid)

            active_meshes.add(mesh_uuid)
            current_instances.setdefault(source_pointer, set()).add(render_uuid)
            instance_meshes[render_uuid] = mesh_uuid
            instance_materials[render_uuid] = mat_tuple
            matrices[render_uuid] = matrix

            if full_snapshot or is_new_instance or mesh_binding_changed or materials_changed:
                self.control.publish(collect_instance_binding(instance, mesh_uuid, material_uuids))
            elif matrix_changed or transform_changed:
                self.control.publish(collect_instance_transform_update(instance))

        old_render_ids = set(self._object_matrices)
        new_render_ids = set(matrices)
        for object_uuid in old_render_ids - new_render_ids:
            self.control.publish({"event": "OBJECT_DELETE", "object_uuid": object_uuid})

        stale_meshes = set(self._mesh_topologies) - active_meshes
        for mesh_uuid in stale_meshes:
            self._mesh_topologies.pop(mesh_uuid, None)
            self.control.publish({"event": "MESH_DELETE", "mesh_uuid": mesh_uuid})

        self._known_instances = current_instances
        self._instance_meshes = instance_meshes
        self._instance_materials = instance_materials
        self._object_matrices = matrices

    def _rebuild_dependency_maps(self, scene=None):
        scene = scene or getattr(bpy.context, "scene", None)
        if scene is None:
            return
        mesh_users = {}
        dependency_users = {}
        object_uuids = {}
        for obj in scene.objects:
            if obj.type not in MESH_CONVERTIBLE_TYPES or obj.data is None:
                continue
            ensure_unique_uuid(obj, self._uuid_owners)
            ensure_unique_uuid(obj.data, self._uuid_owners)
            object_uuid = obj.get(UUID_PROPERTY)
            if not object_uuid:
                continue
            object_uuids[obj.as_pointer()] = object_uuid
            mesh_users.setdefault(obj.data.as_pointer(), set()).add(object_uuid)
            shape_keys = getattr(obj.data, "shape_keys", None)
            if shape_keys is not None:
                dependency_users.setdefault(shape_keys.as_pointer(), set()).add(object_uuid)
            if obj.modifiers or shape_keys is not None:
                dependency_users.setdefault(obj.as_pointer(), set()).add(object_uuid)
            for modifier in obj.modifiers:
                dependency_pointers = set()
                for attribute in self._modifier_dependency_attributes_for(modifier):
                    dependency = getattr(modifier, attribute, None)
                    if not isinstance(dependency, bpy.types.ID) or dependency == obj:
                        continue
                    self._add_dependency_user(dependency, object_uuid, dependency_users, dependency_pointers)
        self._mesh_users = mesh_users
        self._dependency_users = dependency_users
        self._object_uuids = object_uuids

    @staticmethod
    def _add_dependency_user(dependency, object_uuid, dependency_users, dependency_pointers):
        pointer = dependency.as_pointer()
        if pointer not in dependency_pointers:
            dependency_users.setdefault(pointer, set()).add(object_uuid)
            dependency_pointers.add(pointer)
        dependency = getattr(dependency, "original", dependency)
        if isinstance(dependency, bpy.types.Object) and dependency.data is not None:
            data_pointer = dependency.data.as_pointer()
            if data_pointer not in dependency_pointers:
                dependency_users.setdefault(data_pointer, set()).add(object_uuid)
                dependency_pointers.add(data_pointer)
            shape_keys = getattr(dependency.data, "shape_keys", None)
            if shape_keys is not None:
                shape_key_pointer = shape_keys.as_pointer()
                if shape_key_pointer not in dependency_pointers:
                    dependency_users.setdefault(shape_key_pointer, set()).add(object_uuid)
                    dependency_pointers.add(shape_key_pointer)

    def _modifier_dependency_attributes_for(self, modifier):
        type_name = modifier.bl_rna.identifier
        attributes = self._modifier_dependency_attributes.get(type_name)
        if attributes is None:
            attributes = tuple(
                prop.identifier
                for prop in modifier.bl_rna.properties
                if prop.type == "POINTER" and prop.identifier not in {"id_data", "rna_type"}
            )
            self._modifier_dependency_attributes[type_name] = attributes
        return attributes

    def publish_view_update(self) -> bool:
        scene = getattr(bpy.context, "scene", None)
        if scene is None or not self._is_sync_mode_allowed():
            return False
        signature, state = collect_view_state_if_changed(scene, self._last_view_signature)
        if state is None:
            return False
        self.control.publish(state)
        self._last_view_signature = signature
        return True

    def on_view3d_draw(self) -> None:
        """Synchronously push viewport camera changes on every Blender 3D redraw (0ms timer lag)."""
        if not self._registered or self.control is None or self._history_transition:
            return
        try:
            if self.publish_view_update():
                self._last_activity_time = perf_counter()
        except Exception:
            pass

    def _send_write_ack(
        self, client, command: dict, ok: bool, error: str, target_uuid: str, result=None, stdout: str = ""
    ) -> None:
        request_id = command.get("request_id")
        if request_id is None and not command.get("ack", False):
            return
        ack = {
            "event": "WRITE_ACK",
            "command": command.get("event", ""),
            "ok": bool(ok),
            "uuid": target_uuid,
        }
        if request_id is not None:
            ack["request_id"] = str(request_id)
        if error:
            ack["error"] = error
        if result is not None:
            ack["result"] = result
        if stdout:
            ack["stdout"] = stdout
        self.control.send_to_client(client, ack)

    def _process_write_commands(self, scene) -> bool:
        if not self._deferred_commands:
            return False
        batch = self._deferred_commands
        self._deferred_commands = []
        did_write = False
        for client, command in batch:
            event = command.get("event")
            echo = bool(command.get("echo", False))
            if event == "WRITE_MATERIAL_DATA":
                ok, error, material, mat_uuid = apply_material_write(command, self._uuid_owners)
                if ok and material is not None:
                    did_write = True
                    if not echo:
                        payload = collect_material_update(material)
                        self._known_materials[mat_uuid] = self._material_signature(payload)
                self._send_write_ack(client, command, ok, error, mat_uuid)
            elif event == "WRITE_MESH_VERTICES":
                ok, error, mesh, mesh_uuid = apply_mesh_vertices_write(
                    command, self._incoming_shm, client_key=client
                )
                if ok and mesh is not None:
                    did_write = True
                    if not echo:
                        self._suppressed_mesh_echoes[mesh.as_pointer()] = perf_counter() + 0.25
                self._send_write_ack(client, command, ok, error, mesh_uuid)
            elif event == "WRITE_MESH_DATA":
                ok, error, mesh, mesh_uuid = apply_mesh_data_write(
                    command, self._incoming_shm, self._uuid_owners, scene, client_key=client
                )
                if ok and mesh is not None:
                    did_write = True
                    self._mesh_topologies[mesh_uuid] = (
                        len(mesh.vertices),
                        len(mesh.loops),
                        len(mesh.polygons),
                    )
                    if not echo:
                        self._suppressed_mesh_echoes[mesh.as_pointer()] = perf_counter() + 0.25
                    if command.get("create_object", False):
                        self._structure_dirty = True
                self._send_write_ack(client, command, ok, error, mesh_uuid)
            elif event == "WRITE_OBJECT_TRANSFORM":
                ok, error, obj, obj_uuid = apply_object_transform_write(command)
                if ok and obj is not None:
                    did_write = True
                    if not echo:
                        mat_sig = self._matrix_signature(obj)
                        if obj_uuid in self._object_matrices:
                            self._object_matrices[obj_uuid] = mat_sig
                        if obj_uuid in self._scene_object_matrices:
                            self._scene_object_matrices[obj_uuid] = mat_sig
                        if "material_uuids" in command and obj_uuid in self._instance_materials:
                            self._instance_materials[obj_uuid] = tuple(object_material_uuids(obj))
                self._send_write_ack(client, command, ok, error, obj_uuid)
            elif event == "WRITE_LIGHT_DATA":
                ok, error, obj, obj_uuid = apply_light_write(command, self._uuid_owners, scene)
                if ok and obj is not None:
                    did_write = True
                    if not echo:
                        payload = collect_light_update(obj)
                        self._known_lights[obj_uuid] = self._light_signature(payload)
                self._send_write_ack(client, command, ok, error, obj_uuid)
            elif event == "WRITE_WORLD_DATA":
                ok, error, world, world_uuid = apply_world_write(command, scene)
                if ok and world is not None:
                    did_write = True
                    if not echo:
                        payload = collect_world_update(world)
                        self._last_world_signature = self._world_signature(payload)
                self._send_write_ack(client, command, ok, error, world_uuid)
            elif event == "WRITE_CAMERA_DATA":
                ok, error, obj, obj_uuid = apply_camera_write(command, self._uuid_owners, scene)
                if ok and obj is not None:
                    did_write = True
                    if not echo:
                        payload = collect_scene_object_update(obj)
                        cam_info = payload.get("camera")
                        self._known_scene_objects[obj_uuid] = (
                            payload["object_type"],
                            payload["name"],
                            payload["data_uuid"],
                            tuple(sorted(cam_info.items())) if cam_info is not None else None,
                        )
                        self._scene_object_matrices[obj_uuid] = tuple(payload["matrix_world"])
                self._send_write_ack(client, command, ok, error, obj_uuid)
            elif event == "WRITE_VIEW_STATE":
                ok, error, obj, obj_uuid = apply_view_state_write(command, scene)
                if ok:
                    did_write = True
                    # The viewport/camera just moved because of us; drop the cached view
                    # signature so the next publish_view_update recomputes consistently.
                    self._last_view_signature = None
                    if obj is not None:
                        payload = collect_scene_object_update(obj)
                        cam_info = payload.get("camera")
                        self._known_scene_objects[obj_uuid] = (
                            payload["object_type"],
                            payload["name"],
                            payload["data_uuid"],
                            tuple(sorted(cam_info.items())) if cam_info is not None else None,
                        )
                        self._scene_object_matrices[obj_uuid] = tuple(payload["matrix_world"])
                self._send_write_ack(client, command, ok, error, obj_uuid)
            elif event == "WRITE_FRAME":
                ok, error, frame = apply_frame_write(command, scene)
                if ok:
                    did_write = True
                self._send_write_ack(client, command, ok, error, str(frame))
            elif event == "WRITE_CUSTOM_PROPERTIES":
                ok, error, target, target_uuid = apply_custom_properties_write(command, scene)
                if ok and target is not None:
                    did_write = True
                    if not echo and isinstance(target, bpy.types.Material):
                        payload = collect_material_update(target)
                        self._known_materials[payload["material_uuid"]] = self._material_signature(payload)
                self._send_write_ack(client, command, ok, error, target_uuid)
            elif event == "DELETE_DATABLOCK":
                ok, error, target_uuid = apply_delete_datablock(command)
                if ok:
                    did_write = True
                    self._structure_dirty = True
                self._send_write_ack(client, command, ok, error, target_uuid)
            elif event == "WRITE_TEXT_BLOCK":
                ok, error, _blk, text_uuid, result = apply_text_block_write(
                    command, self._incoming_shm, self._uuid_owners, client_key=client
                )
                did_write = did_write or ok
                self._send_write_ack(client, command, ok, error, text_uuid, result=result)
            elif event == "WRITE_BINARY_BLOB":
                ok, error, _tgt, target_uuid, result = apply_binary_blob_write(
                    command, self._incoming_shm, scene, client_key=client
                )
                did_write = did_write or ok
                self._send_write_ack(client, command, ok, error, target_uuid, result=result)
            elif event in {"WRITE_RNA_PROPERTY", "READ_RNA_PROPERTY"}:
                ok, error, _tgt, target_uuid, result = apply_rna_property(
                    command, scene, read=(event == "READ_RNA_PROPERTY")
                )
                if event == "WRITE_RNA_PROPERTY":
                    did_write = did_write or ok
                self._send_write_ack(client, command, ok, error, target_uuid, result=result)
            elif event == "EXEC_PYTHON":
                stdout = ""
                result = None
                if not self.allow_exec_python:
                    ok = False
                    error = (
                        "EXEC_PYTHON is disabled. Enable 'Allow remote script execution' "
                        "in the Blender ADLiveLink panel first."
                    )
                else:
                    ok, error, result, stdout = apply_exec_python(
                        command, self._incoming_shm, scene, client_key=client
                    )
                    did_write = True
                    self._structure_dirty = True
                    self._dirty_materials = True
                    self._dirty_lights = True
                    self._dirty_world = True
                    self._dirty_scene_objects = True
                self._send_write_ack(client, command, ok, error, "", result=result, stdout=stdout)
        return did_write

    def timer_tick(self):
        if not self._registered or self.control is None:
            self._timer_registered = False
            return None
        for disconnected in self.control.pop_disconnected_clients():
            self._incoming_shm.release_owner(disconnected)
        client, command = self.control.next_command_with_client()
        while command is not None:
            event = command.get("event")
            if event == "REQUEST_SNAPSHOT":
                self._snapshot_pending = True
            elif event in _WRITE_COMMAND_EVENTS:
                self._deferred_commands.append((client, command))
            client, command = self.control.next_command_with_client()
        if self._history_transition:
            return 0.02
        # Defer depsgraph evaluation, IDProperty writes, and UI inspection while a text box / IME session is active.
        if _is_text_input_active():
            return 0.05
        scene = getattr(bpy.context, "scene", None)
        if scene is None:
            return 0.02
        did_write = self._process_write_commands(scene)
        if did_write:
            self._last_activity_time = perf_counter()
        if not self._is_sync_mode_allowed():
            self._object_mode_active = False
            self._pending_source_updates.clear()
            return 0.033
        scene_pointer = scene.as_pointer()
        if self._last_scene_pointer is not None and scene_pointer != self._last_scene_pointer:
            self._last_scene_pointer = scene_pointer
            self._mesh_topologies.clear()
            self._sculpt_payload_hashes.clear()
            self._snapshot_pending = True
            self._update_session_file(scene)
        if not self._object_mode_active or self._snapshot_pending:
            self._object_mode_active = True
            self.publish_scene_snapshot()
            self.publish_view_update()
            now = perf_counter()
            self._last_consistency_check = now
            self._last_activity_time = now
            self._last_edit_flush = now
            return 0.016

        if len(scene.objects) != self._last_scene_object_count:
            self._structure_dirty = True

        now = perf_counter()
        mode_category = self._mode_category(getattr(bpy.context, "mode", None))
        in_non_object_mode = mode_category != "OBJECT"
        if self._was_non_object_mode and not in_non_object_mode:
            # Exiting non-Object mode: ensure any same-count topology edits are synced cleanly.
            self._mesh_topologies.clear()
            self._sculpt_payload_hashes.clear()
            self._snapshot_pending = True
            self._was_non_object_mode = False
            self.publish_scene_snapshot()
            self.publish_view_update()
            self._last_consistency_check = now
            self._last_activity_time = now
            return 0.016
        self._was_non_object_mode = in_non_object_mode

        if in_non_object_mode:
            mode_interval = max(
                EDIT_MODE_MIN_FLUSH_INTERVAL,
                min(EDIT_MODE_MAX_FLUSH_INTERVAL, self._last_edit_extract_s * 1.5),
            )
            if now - self._last_edit_flush >= mode_interval:
                if mode_category == "SCULPT" and not self._pending_source_updates:
                    active_obj = getattr(bpy.context, "active_object", None)
                    if active_obj is not None and active_obj.type == "MESH":
                        active_uuid = self._object_uuids.get(active_obj.as_pointer())
                        if active_uuid:
                            self._record_pending_source(active_uuid, geometry=True)
                if self._pending_source_updates:
                    did_flush = self.flush_dirty_objects()
                    self._last_edit_flush = now
                else:
                    did_flush = False
            else:
                did_flush = False
        else:
            did_flush = self.flush_dirty_objects()
        if self._flush_auxiliary_updates(scene):
            did_flush = True
        did_view = self.publish_view_update()
        consistency_interval = 0.25 if in_non_object_mode else 0.15
        if self._structure_dirty and now - self._last_consistency_check >= consistency_interval:
            self.publish_scene_structure_changes()
            self._last_consistency_check = now
            did_flush = True
        if did_flush or did_view:
            self._last_activity_time = now
        if now - self._stats_interval_start >= 5.0:
            elapsed = now - self._stats_interval_start
            print(
                "Live Link performance | "
                f"depsgraph {self._stats['depsgraph'] / elapsed:.1f}/s, "
                f"flush batches {self._stats['batches'] / elapsed:.1f}/s, "
                f"dirty merges {self._stats['marked_coalesced']}, "
                f"mesh updates {self._stats['mesh_updates']}, "
                f"mesh data {self._stats['payload_bytes'] / elapsed / (1024 * 1024):.2f} MiB/s, "
                f"extraction {self._stats['extract_ms'] / elapsed:.2f} ms/s"
            )
            self._stats = {"depsgraph": 0, "marked_coalesced": 0, "batches": 0,
                           "mesh_updates": 0, "payload_bytes": 0, "extract_ms": 0.0}
            self._stats_interval_start = now
        if now - self._last_activity_time < 0.25:
            return 0.004
        return 0.02


def _remove_handler(handler_list, callback):
    while callback in handler_list:
        handler_list.remove(callback)


def _timer_tick():
    return runtime.timer_tick()


def _on_view3d_draw():
    runtime.on_view3d_draw()


@persistent
def on_depsgraph_update(scene, depsgraph):
    if runtime.control is not None:
        runtime.publish_scene_updates(depsgraph)


@persistent
def on_frame_change(scene, depsgraph):
    if runtime.control is not None and not _is_text_input_active() and runtime._is_sync_mode_allowed():
        runtime.publish_scene_updates(depsgraph)
        runtime.publish_view_update()
        runtime.control.publish({"event": "FRAME_CHANGE", "frame": scene.frame_current})


@persistent
def on_load_post(_dummy):
    runtime._history_transition = False
    ensure_all_uuids()
    runtime._uuid_owners = build_uuid_owners()
    runtime._pending_source_updates.clear()
    runtime._object_uuids.clear()
    runtime._object_matrices.clear()
    runtime._instance_meshes.clear()
    runtime._instance_materials.clear()
    runtime._mesh_topologies.clear()
    runtime._sculpt_payload_hashes.clear()
    runtime._known_materials.clear()
    runtime._known_lights.clear()
    runtime._known_scene_objects.clear()
    runtime._scene_object_matrices.clear()
    runtime._last_world_signature = None
    runtime._last_view_signature = None
    runtime._last_scene_pointer = None
    if runtime._registered and not bpy.app.timers.is_registered(_timer_tick):
        bpy.app.timers.register(_timer_tick, first_interval=0.05, persistent=True)
        runtime._timer_registered = True
    wm = getattr(bpy.context, "window_manager", None)
    if wm is not None:
        runtime.sync_edit_mode = bool(getattr(wm, "live_link_sync_edit_mode", runtime.sync_edit_mode))
        runtime.sync_sculpt_mode = bool(getattr(wm, "live_link_sync_sculpt_mode", runtime.sync_sculpt_mode))
        runtime.sync_pose_mode = bool(getattr(wm, "live_link_sync_pose_mode", runtime.sync_pose_mode))
        runtime.sync_other_modes = bool(getattr(wm, "live_link_sync_other_modes", runtime.sync_other_modes))
        runtime.allow_exec_python = bool(getattr(wm, "live_link_allow_exec_python", runtime.allow_exec_python))
    if runtime.control is not None:
        runtime._update_session_file()
        if runtime._is_sync_mode_allowed():
            runtime.control.publish({"event": "SCENE_LOADED"})
            runtime.publish_scene_snapshot()
        else:
            runtime._snapshot_pending = True


@persistent
def on_save_post(_dummy):
    if runtime.control is not None:
        runtime._update_session_file()


@persistent
def on_undo_redo_pre(_dummy=None):
    runtime._history_transition = True
    runtime._pending_source_updates.clear()
    runtime._mesh_users.clear()
    runtime._dependency_users.clear()
    runtime._object_uuids.clear()


@persistent
def on_undo_redo_post(_dummy=None):
    runtime._history_transition = False
    runtime._pending_source_updates.clear()
    runtime._mesh_users.clear()
    runtime._dependency_users.clear()
    runtime._object_uuids.clear()
    runtime._uuid_owners.clear()
    runtime._instance_meshes.clear()
    runtime._instance_materials.clear()
    runtime._mesh_topologies.clear()
    runtime._sculpt_payload_hashes.clear()
    runtime._known_materials.clear()
    runtime._known_lights.clear()
    runtime._known_scene_objects.clear()
    runtime._scene_object_matrices.clear()
    runtime._last_world_signature = None
    runtime._snapshot_pending = True


runtime = LiveLinkRuntime()
