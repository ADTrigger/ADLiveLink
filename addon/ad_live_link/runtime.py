"""Blender handlers and scheduler that connect scene syncers to the transport layer."""

from __future__ import annotations

import ctypes
import json
import sys
from time import perf_counter
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent

from . import app_bus
from .config import CONTROL_HOST, CONTROL_PORT
from .extractor import (
    MESH_CONVERTIBLE_TYPES,
    collect_instance_binding,
    collect_instance_transform_update,
    collect_light_update,
    collect_material_update,
    collect_object_instance_binding,
    collect_object_modifiers_update,
    collect_render_visible_collection_pointers,
    collect_scene_update,
    collect_world_update,
    instance_uuid,
    mesh_asset_uuid,
    object_collection_names,
    object_material_uuids,
    object_outliner_visibility,
    object_visibility_signature,
)
from .preferences import allow_exec_python, shared_memory_total_size
from .session_registry import remove_session, write_session
from .sync_geometry import RenderGeometrySyncer
from .sync_instances import RenderInstancesSyncer
from .sync_scene import SceneMetaSyncer
from .sync_ui_context import UIContextSyncer
from .sync_viewport import ViewportSyncer
from .transport import (
    ALL_TOPICS,
    SCENE_TOPICS,
    TOPIC_NATIVE_SHADER_TREES,
    TOPIC_RENDER_GEOMETRY,
    TOPIC_RENDER_INSTANCES,
    TOPIC_SCENE_META,
    TOPIC_UI_CONTEXT,
    TOPIC_VIEWPORT,
    ControlChannel,
    IncomingSharedMemoryCache,
    SharedMemoryRingBuffer,
)
from .uuid_registry import UUID_PROPERTY, ensure_all_uuids_and_owners, ensure_unique_uuid
from .view_state import apply_view_state_write
from .writer import (
    apply_binary_blob_write,
    apply_camera_write,
    apply_custom_properties_write,
    apply_delete_datablock,
    apply_exec_python,
    apply_frame_write,
    apply_light_write,
    apply_material_write,
    apply_mesh_data_write,
    apply_mesh_vertices_write,
    apply_modifier_write,
    apply_object_transform_write,
    apply_read_image_pixels,
    apply_rna_property,
    apply_text_block_write,
    apply_world_write,
    clear_uuid_index,
    materialize_payload,
    rebuild_uuid_index,
    set_uuid_index,
)

_WRITE_COMMAND_EVENTS = frozenset(
    {
        "WRITE_MATERIAL_DATA",
        "WRITE_MESH_VERTICES",
        "WRITE_MESH_DATA",
        "WRITE_OBJECT_TRANSFORM",
        "WRITE_MODIFIER",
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
        "READ_IMAGE_PIXELS",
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
        user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(_GuiThreadInfo)]
        user32.GetGUIThreadInfo.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        imm32.ImmGetContext.argtypes = [wintypes.HWND]
        imm32.ImmGetContext.restype = wintypes.HANDLE
        imm32.ImmReleaseContext.argtypes = [wintypes.HWND, wintypes.HANDLE]
        imm32.ImmReleaseContext.restype = wintypes.BOOL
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
UNDO_DIFF_DEBOUNCE_SECONDS = 0.08


class LiveLinkRuntime:
    def __init__(self):
        self.ring = None
        self.control = None
        self._incoming_shm = IncomingSharedMemoryCache()
        self._scene_sync = SceneMetaSyncer()
        self._instances_sync = RenderInstancesSyncer()
        self._geometry_sync = RenderGeometrySyncer()
        self._viewport_sync = ViewportSyncer()
        self._ui_context_sync = UIContextSyncer()
        self._deferred_commands = []
        self._registered = False
        self._last_client_version = -1
        self._timer_registered = False
        self._view_draw_handler = None
        self._uuid_owners = {}
        self._mesh_users = {}
        self._dependency_users = {}
        self._object_uuids = {}
        self._uuid_to_obj_ref = {}
        self._modifier_dependency_attributes = {}
        self._was_non_object_mode = False
        self._snapshot_pending = False
        self._pending_snapshot_topics: set[str] = set()
        self._snapshot_waiters: dict[object, frozenset[str]] = {}
        self._undo_diff_pending = False
        self._undo_diff_due_at = 0.0
        self._history_transition = False
        self._structure_dirty = False
        self._last_scene_object_count = -1
        self._last_scene_pointer = None
        self._last_activity_time = perf_counter()
        self._last_edit_flush = 0.0
        self._last_edit_extract_s = 0.0
        self._pending_source_updates = {}
        self._last_consistency_check = 0.0
        self._last_overflow_snapshot_time = 0.0
        self._last_visibility_poll = 0.0
        self._last_visibility_fingerprint = None
        self._stats = {
            "depsgraph": 0,
            "marked_coalesced": 0,
            "batches": 0,
            "mesh_updates": 0,
            "payload_bytes": 0,
            "extract_ms": 0.0,
        }
        self._stats_interval_start = perf_counter()

    @staticmethod
    def _mode_category(mode: str | None) -> str:
        if not mode or mode == "OBJECT":
            return "OBJECT"
        if mode.startswith("EDIT_"):
            return "EDIT"
        if mode.startswith("SCULPT"):
            return "SCULPT"
        if mode.startswith("PAINT_"):
            return "PAINT"
        if mode == "POSE":
            return "POSE"
        return "OTHER"

    @classmethod
    def _is_non_object_mode(cls) -> bool:
        return cls._mode_category(getattr(bpy.context, "mode", None)) != "OBJECT"

    def _active_topics(self) -> frozenset[str]:
        if self.control is None:
            return frozenset()
        return self.control.get_active_topics()

    def start(self):
        if self._registered:
            return
        self._uuid_owners, uuid_index = ensure_all_uuids_and_owners()
        set_uuid_index(uuid_index)
        shared_memory_name = f"ad-live-link-{uuid4().hex}"
        self.ring = SharedMemoryRingBuffer(shared_memory_total_size(), shared_memory_name)
        self.control = ControlChannel(CONTROL_HOST, CONTROL_PORT, self.ring)
        try:
            self.control.start()
        except Exception:
            self.ring.close()
            self.ring = None
            self.control = None
            raise
        try:
            bpy.app.handlers.depsgraph_update_post.append(on_depsgraph_update)
            bpy.app.handlers.frame_change_post.append(on_frame_change)
            bpy.app.handlers.load_post.append(on_load_post)
            bpy.app.handlers.save_post.append(on_save_post)
            bpy.app.handlers.undo_pre.append(on_undo_redo_pre)
            bpy.app.handlers.undo_post.append(on_undo_redo_post)
            bpy.app.handlers.redo_pre.append(on_undo_redo_pre)
            bpy.app.handlers.redo_post.append(on_undo_redo_post)
            self._registered = True
            app_bus.attach_runtime(self.control)
            self._update_session_file()
            self.control.publish(
                {
                    "event": "READY",
                    "protocol_version": 2,
                    "control_host": CONTROL_HOST,
                    "control_port": self.control.port,
                    "shared_memory": self.ring.name,
                    "shared_memory_size": self.ring.total_size,
                    "capabilities": [
                        "app_message",
                        "subscriptions",
                        "mesh_attributes",
                        "ui_context",
                        "armatures",
                        "images",
                        "extended_lights",
                        "camera_dof",
                        "instance_visibility",
                        "native_shader_trees",
                    ],
                }
            )
            self.publish_scene_snapshot()
            bpy.app.timers.register(_timer_tick, first_interval=0.05, persistent=True)
            self._timer_registered = True
            if self._view_draw_handler is None and hasattr(bpy.types, "SpaceView3D"):
                self._view_draw_handler = bpy.types.SpaceView3D.draw_handler_add(
                    _on_view3d_draw, (), "WINDOW", "POST_VIEW"
                )
        except Exception:
            try:
                self.stop()
            except Exception:
                for handler_list, callback in (
                    (bpy.app.handlers.depsgraph_update_post, on_depsgraph_update),
                    (bpy.app.handlers.frame_change_post, on_frame_change),
                    (bpy.app.handlers.load_post, on_load_post),
                    (bpy.app.handlers.save_post, on_save_post),
                    (bpy.app.handlers.undo_pre, on_undo_redo_pre),
                    (bpy.app.handlers.undo_post, on_undo_redo_post),
                    (bpy.app.handlers.redo_pre, on_undo_redo_pre),
                    (bpy.app.handlers.redo_post, on_undo_redo_post),
                ):
                    try:
                        _remove_handler(handler_list, callback)
                    except Exception:
                        pass
                try:
                    if self._timer_registered and bpy.app.timers.is_registered(_timer_tick):
                        bpy.app.timers.unregister(_timer_tick)
                except Exception:
                    pass
                self._timer_registered = False
                self._registered = False
                app_bus.detach_runtime(self.control)
                if self.control is not None:
                    try:
                        self.control.stop()
                    except Exception:
                        pass
                    self.control = None
                if self.ring is not None:
                    try:
                        self.ring.close()
                    except Exception:
                        pass
                    self.ring = None
            raise

    def start_deferred(self):
        self.start()
        return None

    def restart(self):
        self.stop()
        self.start()

    def stop(self):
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
        connected_ids = self.control.get_client_ids() if self.control is not None else []
        app_bus.detach_runtime(self.control)
        stopped_cleanly = self.control.stop() if self.control is not None else True
        pending_events = self.control.pop_client_events() if self.control is not None else []
        notified_disconnected: set[int] = set()
        for ev, cid in pending_events:
            if ev == "disconnected":
                notified_disconnected.add(cid)
                app_bus.dispatch_client_event("disconnected", cid)
        for cid in connected_ids:
            if cid not in notified_disconnected:
                app_bus.dispatch_client_event("disconnected", cid)
        if self.ring is not None:
            if stopped_cleanly:
                self.ring.close()
            elif self.control is not None:
                self.control.defer_ring_close()
        self.control = None
        self.ring = None
        self._scene_sync.reset(clear_poll=True)
        self._instances_sync.reset()
        self._geometry_sync.reset()
        self._viewport_sync.reset()
        self._ui_context_sync.reset()
        self._uuid_owners.clear()
        clear_uuid_index()
        self._mesh_users.clear()
        self._dependency_users.clear()
        self._object_uuids.clear()
        self._uuid_to_obj_ref.clear()
        self._modifier_dependency_attributes.clear()
        self._pending_source_updates.clear()
        self._was_non_object_mode = False
        self._snapshot_pending = False
        self._pending_snapshot_topics.clear()
        self._snapshot_waiters.clear()
        self._history_transition = False
        self._structure_dirty = False
        self._last_scene_object_count = -1
        self._last_scene_pointer = None
        self._last_edit_extract_s = 0.0
        self._last_client_version = -1
        self._last_overflow_snapshot_time = 0.0
        self._registered = False

    def _update_session_file(self, scene=None) -> None:
        if self.control is not None and self.ring is not None and self.control.port:
            write_session(CONTROL_HOST, self.control.port, self.ring.name, scene=scene)

    def publish_scene_updates(self, depsgraph):
        if self._history_transition:
            return
        active = self._active_topics()
        want_meta = TOPIC_SCENE_META in active
        want_instances = TOPIC_RENDER_INSTANCES in active
        want_geometry = TOPIC_RENDER_GEOMETRY in active
        if not (want_meta or want_instances or want_geometry):
            return
        self._stats["depsgraph"] += 1
        mode_category = self._mode_category(getattr(bpy.context, "mode", None))
        in_non_object_mode = mode_category != "OBJECT"
        in_sculpt_mode = mode_category == "SCULPT"
        active_obj = getattr(bpy.context, "active_object", None) if in_sculpt_mode else None
        self._geometry_sync.prune_expired_echoes(perf_counter())
        consumed_mesh_echoes: set[int] = set()
        for update in depsgraph.updates:
            data_block = getattr(update.id, "original", update.id)
            data_block_ptr = data_block.as_pointer()
            if want_meta and isinstance(data_block, bpy.types.Scene):
                self._scene_sync.dirty_scene_info = True
            if (want_instances or want_geometry) and isinstance(data_block, (bpy.types.Scene, bpy.types.Collection)):
                if want_instances:
                    self._instances_sync.dirty_lights_full = True
                if not in_non_object_mode:
                    self._structure_dirty = True
            if want_instances and isinstance(data_block, bpy.types.Material):
                self._instances_sync.dirty_materials.add(data_block_ptr)
            if want_instances and isinstance(data_block, bpy.types.Image):
                self._instances_sync.dirty_images.add(data_block_ptr)
            if isinstance(data_block, bpy.types.ShaderNodeTree):
                if want_instances:
                    for material in bpy.data.materials:
                        material_tree = getattr(material, "node_tree", None)
                        if material_tree is not None and material_tree.as_pointer() == data_block_ptr:
                            self._instances_sync.dirty_materials.add(material.as_pointer())
                if want_meta:
                    self._scene_sync.dirty_world = True
            elif want_instances and isinstance(data_block, bpy.types.GeometryNodeTree):
                self._instances_sync.dirty_modifiers_full = True
            if want_meta and isinstance(data_block, bpy.types.World):
                self._scene_sync.dirty_world = True
            if want_instances and isinstance(data_block, bpy.types.Light):
                self._instances_sync.dirty_lights.add(data_block_ptr)
            if want_instances and isinstance(data_block, bpy.types.Armature):
                self._instances_sync.dirty_armatures.add(data_block_ptr)
                self._instances_sync.dirty_scene_objects.add(data_block_ptr)
            elif want_instances and isinstance(data_block, (bpy.types.Camera, bpy.types.Lattice)):
                self._instances_sync.dirty_scene_objects.add(data_block_ptr)
            if want_geometry and isinstance(data_block, (bpy.types.Mesh, bpy.types.Curve, bpy.types.MetaBall)):
                if update.is_updated_geometry or in_sculpt_mode:
                    mesh_ptr = data_block.as_pointer()
                    if self._geometry_sync.is_echo_suppressed(mesh_ptr):
                        consumed_mesh_echoes.add(mesh_ptr)
                    else:
                        for object_uuid in self._mesh_users.get(mesh_ptr, ()):
                            self._record_pending_source(object_uuid, geometry=True)
            if isinstance(data_block, bpy.types.Object):
                if (
                    want_instances
                    and getattr(data_block, "modifiers", None)
                    and (update.is_updated_geometry or not update.is_updated_transform)
                ):
                    self._instances_sync.dirty_modifiers.add(data_block_ptr)
                if data_block.type == "LIGHT":
                    if want_instances:
                        self._instances_sync.dirty_lights.add(data_block_ptr)
                elif data_block.type == "ARMATURE":
                    if want_instances:
                        self._instances_sync.dirty_armatures.add(data_block_ptr)
                        self._instances_sync.dirty_scene_objects.add(data_block_ptr)
                elif data_block.type in MESH_CONVERTIBLE_TYPES or data_block.is_instancer:
                    if want_instances or want_geometry:
                        pointer = data_block.as_pointer()
                        object_uuid = self._object_uuids.get(pointer)
                        if not object_uuid:
                            self._structure_dirty = True
                        else:
                            self._uuid_to_obj_ref[object_uuid] = (pointer, data_block.name)
                            if update.is_updated_geometry or (in_sculpt_mode and data_block == active_obj):
                                data_ptr = data_block.data.as_pointer() if data_block.data is not None else 0
                                if data_ptr and self._geometry_sync.is_echo_suppressed(data_ptr):
                                    consumed_mesh_echoes.add(data_ptr)
                                else:
                                    if want_geometry:
                                        self._record_pending_source(object_uuid, geometry=True)
                                    if data_block.is_instancer or (not in_non_object_mode and data_block.modifiers):
                                        self._structure_dirty = True
                            elif want_instances and update.is_updated_transform:
                                self._record_pending_source(object_uuid, transform=True)
                            elif want_instances and not update.is_updated_shading:
                                # Outliner hide/show or ray-visibility flags changed without geometry/transform flag
                                self._structure_dirty = True
                            if want_instances and update.is_updated_shading:
                                for slot in getattr(data_block, "material_slots", ()):
                                    material = getattr(slot, "material", None)
                                    if material is not None:
                                        self._instances_sync.dirty_materials.add(material.as_pointer())
                                self._record_pending_source(object_uuid, transform=True)
                elif want_instances:
                    self._instances_sync.dirty_scene_objects.add(data_block_ptr)
            if (want_instances or want_geometry) and (update.is_updated_geometry or update.is_updated_transform):
                for object_uuid in self._dependency_users.get(data_block.as_pointer(), ()):
                    self._record_pending_source(
                        object_uuid,
                        geometry=bool(want_geometry and update.is_updated_geometry),
                        transform=bool(want_instances and update.is_updated_transform),
                    )
        self._geometry_sync.consume_echoes(consumed_mesh_echoes)

    def _record_pending_source(self, object_uuid, geometry=False, transform=False):
        flags = self._pending_source_updates.get(object_uuid)
        if flags is None:
            self._pending_source_updates[object_uuid] = [bool(geometry), bool(transform)]
        else:
            self._stats["marked_coalesced"] += 1
            flags[0] = flags[0] or bool(geometry)
            flags[1] = flags[1] or bool(transform)

    def flush_dirty_objects(self) -> bool:
        scene = getattr(bpy.context, "scene", None)
        if scene is None or not self._pending_source_updates:
            return False
        active = self._active_topics()
        want_instances = TOPIC_RENDER_INSTANCES in active
        want_geometry = TOPIC_RENDER_GEOMETRY in active
        if not (want_instances or want_geometry):
            self._pending_source_updates.clear()
            return False
        pending = self._pending_source_updates
        self._pending_source_updates = {}
        pending_objects = {}
        for object_uuid, (geometry, transform) in pending.items():
            obj_ref = self._uuid_to_obj_ref.get(object_uuid)
            if obj_ref is None:
                continue
            pointer, obj_name = obj_ref
            obj = scene.objects.get(obj_name)
            if obj is None or obj.as_pointer() != pointer:
                self._structure_dirty = True
                continue
            pending_objects[pointer] = (obj, object_uuid, geometry, transform)
        if not pending_objects:
            return False
        started = perf_counter()
        depsgraph = bpy.context.evaluated_depsgraph_get()
        inst = self._instances_sync

        # O(dirty_objects) fast path for known single-instance objects (both transform-only and Edit Mode geometry).
        all_single_known = (
            not self._structure_dirty
            and all(
                inst.known_instances.get(pointer) == {object_uuid}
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
                matrix = inst.matrix_signature(evaluated_obj)
                material_uuids = object_material_uuids(obj)
                mat_tuple = tuple(material_uuids)
                materials_changed = inst.instance_materials.get(object_uuid) != mat_tuple
                current_name = str(getattr(obj, "name", "") or "")
                name_changed = inst.instance_names.get(object_uuid) != current_name
                if geometry and want_geometry and obj.type in MESH_CONVERTIBLE_TYPES and obj.data is not None:
                    mesh_uuid = mesh_asset_uuid(obj)
                    if mesh_uuid not in sent_meshes:
                        status, metadata, payload = self._geometry_sync.extract_for_single_object(
                            self.control,
                            obj,
                            evaluated_obj,
                            mesh_uuid,
                            mode_category=mode_category,
                            in_non_object_mode=in_non_object_mode,
                            in_sculpt_mode=in_sculpt_mode,
                            active_obj=active_obj,
                            materials_changed=materials_changed,
                            depsgraph=depsgraph,
                        )
                        if status == "empty":
                            self._structure_dirty = True
                            continue
                        if status == "unchanged":
                            sent_meshes.add(mesh_uuid)
                            continue
                        self.control.publish(metadata)
                        if payload:
                            self._stats["mesh_updates"] += 1
                            self._stats["payload_bytes"] += len(payload)
                        sent_meshes.add(mesh_uuid)
                    if want_instances and (
                        inst.instance_meshes.get(object_uuid) != mesh_uuid or materials_changed or name_changed
                    ):
                        view_layer = getattr(depsgraph, "view_layer", None) or getattr(bpy.context, "view_layer", None)
                        inst.instance_meshes[object_uuid] = mesh_uuid
                        inst.instance_materials[object_uuid] = mat_tuple
                        inst.instance_names[object_uuid] = current_name
                        inst.instance_visibility[object_uuid] = object_visibility_signature(obj, view_layer=view_layer)
                        inst.object_matrices[object_uuid] = matrix
                        self.control.publish(
                            collect_object_instance_binding(
                                obj,
                                matrix,
                                mesh_uuid,
                                material_uuids,
                                object_uuid=object_uuid,
                                view_layer=view_layer,
                            )
                        )
                    elif want_instances and matrix != inst.object_matrices.get(object_uuid):
                        inst.object_matrices[object_uuid] = matrix
                        self.control.publish(
                            {
                                "event": "OBJECT_TRANSFORM",
                                "object_uuid": object_uuid,
                                "matrix_world": list(matrix),
                            }
                        )
                    published = True
                elif want_instances and materials_changed and obj.type in MESH_CONVERTIBLE_TYPES:
                    view_layer = getattr(depsgraph, "view_layer", None) or getattr(bpy.context, "view_layer", None)
                    mesh_uuid = inst.instance_meshes.get(object_uuid) or mesh_asset_uuid(obj)
                    inst.instance_meshes[object_uuid] = mesh_uuid
                    inst.instance_materials[object_uuid] = mat_tuple
                    inst.instance_names[object_uuid] = current_name
                    inst.instance_visibility[object_uuid] = object_visibility_signature(obj, view_layer=view_layer)
                    inst.object_matrices[object_uuid] = matrix
                    self.control.publish(
                        collect_object_instance_binding(
                            obj,
                            matrix,
                            mesh_uuid,
                            material_uuids,
                            object_uuid=object_uuid,
                            view_layer=view_layer,
                        )
                    )
                    published = True
                elif want_instances and matrix != inst.object_matrices.get(object_uuid):
                    inst.object_matrices[object_uuid] = matrix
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
        self._sync_evaluated_instances(
            depsgraph,
            changed_sources,
            scene=scene,
            include_instances=want_instances,
            include_geometry=want_geometry,
        )
        elapsed_s = perf_counter() - started
        if self._is_non_object_mode():
            self._last_edit_extract_s = elapsed_s
        self._stats["batches"] += 1
        self._stats["extract_ms"] += elapsed_s * 1000.0
        return True

    def _sync_evaluated_instances(
        self,
        depsgraph,
        changed_sources=None,
        full_snapshot=False,
        scene=None,
        *,
        include_instances: bool = True,
        include_geometry: bool = True,
        check_mesh_hashes: bool = False,
    ):
        scene = scene or getattr(bpy.context, "scene", None)
        if scene is None or (not include_instances and not include_geometry):
            return
        changed_sources = changed_sources or {}
        scene_object_pointers = {obj.as_pointer() for obj in scene.objects}
        current_instances = {}
        instance_meshes = {}
        instance_materials = {}
        instance_names = {}
        instance_visibility = {}
        matrices = {}
        sent_meshes = set()
        active_meshes = set()
        empty_meshes = set()
        in_sculpt_mode = self._mode_category(getattr(bpy.context, "mode", None)) == "SCULPT"
        active_obj = getattr(bpy.context, "active_object", None) if in_sculpt_mode else None
        inst = self._instances_sync
        geom = self._geometry_sync
        view_layer = getattr(depsgraph, "view_layer", None) or getattr(bpy.context, "view_layer", None)
        render_vis_cols = collect_render_visible_collection_pointers(view_layer)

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
            current_name = str(getattr(original_obj, "name", "") or "")
            vis_sig = object_visibility_signature(
                original_obj, view_layer=view_layer, render_visible_collections=render_vis_cols
            )
            is_new_instance = render_uuid not in inst.object_matrices
            mesh_binding_changed = inst.instance_meshes.get(render_uuid) != mesh_uuid
            materials_changed = inst.instance_materials.get(render_uuid) != mat_tuple
            name_changed = inst.instance_names.get(render_uuid) != current_name
            visibility_changed = inst.instance_visibility.get(render_uuid) != vis_sig
            mesh_unknown = mesh_uuid not in geom.mesh_topologies
            matrix_changed = matrix != inst.object_matrices.get(render_uuid)

            if include_geometry and (full_snapshot or check_mesh_hashes or mesh_unknown or geometry_changed) and mesh_uuid not in sent_meshes:
                status, metadata, payload = geom.extract_for_instance(
                    self.control,
                    original_obj,
                    evaluated_obj,
                    mesh_uuid,
                    in_sculpt_mode=in_sculpt_mode,
                    active_obj=active_obj,
                    depsgraph=depsgraph,
                    check_unchanged=check_mesh_hashes and not full_snapshot and not mesh_unknown,
                )
                if status == "empty":
                    empty_meshes.add(mesh_uuid)
                    continue
                if status == "ok":
                    self.control.publish(metadata)
                    if payload:
                        self._stats["mesh_updates"] += 1
                        self._stats["payload_bytes"] += len(payload)
                sent_meshes.add(mesh_uuid)

            active_meshes.add(mesh_uuid)
            current_instances.setdefault(source_pointer, set()).add(render_uuid)
            instance_meshes[render_uuid] = mesh_uuid
            instance_materials[render_uuid] = mat_tuple
            instance_names[render_uuid] = current_name
            instance_visibility[render_uuid] = vis_sig
            matrices[render_uuid] = matrix

            if include_instances:
                if (
                    full_snapshot
                    or is_new_instance
                    or mesh_binding_changed
                    or materials_changed
                    or visibility_changed
                    or name_changed
                ):
                    self.control.publish(
                        collect_instance_binding(
                            instance,
                            mesh_uuid,
                            material_uuids,
                            view_layer=view_layer,
                            render_visible_collections=render_vis_cols,
                        )
                    )
                elif matrix_changed or transform_changed:
                    self.control.publish(collect_instance_transform_update(instance))

        # Second pass: keep viewport-hidden but render-visible mesh objects synced for F12 / offline renders
        if scene is not None:
            for obj in scene.objects:
                source_pointer = obj.as_pointer()
                if source_pointer in current_instances:
                    continue
                if obj.type not in MESH_CONVERTIBLE_TYPES or obj.data is None:
                    continue
                vis_vp, vis_rd = object_outliner_visibility(
                    obj, view_layer=view_layer, render_visible_collections=render_vis_cols
                )
                if not vis_rd:
                    continue
                render_uuid = ensure_unique_uuid(obj, self._uuid_owners)
                ensure_unique_uuid(obj.data, self._uuid_owners)
                mesh_uuid = mesh_asset_uuid(obj)
                if mesh_uuid in empty_meshes:
                    continue
                evaluated_obj = obj.evaluated_get(depsgraph) if depsgraph is not None else obj
                source_change = changed_sources.get(source_pointer)
                geometry_changed = bool(source_change and source_change[1])
                transform_changed = bool(source_change and source_change[2])
                matrix = inst.matrix_signature(evaluated_obj)
                material_uuids = object_material_uuids(obj)
                mat_tuple = tuple(material_uuids)
                current_name = str(getattr(obj, "name", "") or "")
                vis_sig = object_visibility_signature(
                    obj, view_layer=view_layer, render_visible_collections=render_vis_cols
                )
                is_new_instance = render_uuid not in inst.object_matrices
                mesh_binding_changed = inst.instance_meshes.get(render_uuid) != mesh_uuid
                materials_changed = inst.instance_materials.get(render_uuid) != mat_tuple
                name_changed = inst.instance_names.get(render_uuid) != current_name
                visibility_changed = inst.instance_visibility.get(render_uuid) != vis_sig
                mesh_unknown = mesh_uuid not in geom.mesh_topologies
                matrix_changed = matrix != inst.object_matrices.get(render_uuid)

                if include_geometry and (full_snapshot or check_mesh_hashes or mesh_unknown or geometry_changed) and mesh_uuid not in sent_meshes:
                    status, metadata, payload = geom.extract_for_instance(
                        self.control,
                        obj,
                        evaluated_obj,
                        mesh_uuid,
                        in_sculpt_mode=False,
                        active_obj=None,
                        depsgraph=depsgraph,
                        check_unchanged=check_mesh_hashes and not full_snapshot and not mesh_unknown,
                    )
                    if status == "empty":
                        empty_meshes.add(mesh_uuid)
                        continue
                    if status == "ok":
                        self.control.publish(metadata)
                        if payload:
                            self._stats["mesh_updates"] += 1
                            self._stats["payload_bytes"] += len(payload)
                    sent_meshes.add(mesh_uuid)

                active_meshes.add(mesh_uuid)
                current_instances.setdefault(source_pointer, set()).add(render_uuid)
                instance_meshes[render_uuid] = mesh_uuid
                instance_materials[render_uuid] = mat_tuple
                instance_names[render_uuid] = current_name
                instance_visibility[render_uuid] = vis_sig
                matrices[render_uuid] = matrix

                if include_instances:
                    if (
                        full_snapshot
                        or is_new_instance
                        or mesh_binding_changed
                        or materials_changed
                        or visibility_changed
                        or name_changed
                    ):
                        self.control.publish(
                            collect_object_instance_binding(
                                obj,
                                matrix,
                                mesh_uuid,
                                material_uuids,
                                object_uuid=render_uuid,
                                view_layer=view_layer,
                                render_visible_collections=render_vis_cols,
                            )
                        )
                    elif matrix_changed or transform_changed:
                        self.control.publish(
                            {
                                "event": "OBJECT_TRANSFORM",
                                "object_uuid": render_uuid,
                                "matrix_world": list(matrix),
                            }
                        )

        if include_instances:
            for object_uuid in set(inst.object_matrices) - set(matrices):
                self.control.publish({"event": "OBJECT_DELETE", "object_uuid": object_uuid})
            inst.known_instances = current_instances
            inst.instance_meshes = instance_meshes
            inst.instance_materials = instance_materials
            inst.instance_names = instance_names
            inst.instance_visibility = instance_visibility
            inst.object_matrices = matrices

        if include_geometry:
            geom.prune_stale_meshes(self.control, active_meshes)

    def _complete_snapshot_waiters(self, target_topics: frozenset[str], active_scene: frozenset[str]) -> None:
        """Send directed completion barriers to clients whose requested scene topics are ready.

        Runs inside ``publish`` FIFO order after the batch's messages, so a targeted
        completion marker cannot overtake shared-memory mesh updates or leak completion
        to unrelated clients that requested a different (still pending) snapshot.
        """
        if not self._snapshot_waiters or self.control is None:
            return
        done = []
        for client, requested in list(self._snapshot_waiters.items()):
            effective = requested & active_scene
            if effective and not effective.issubset(target_topics):
                # Keep uncovered active topics queued for the next batch.
                self._pending_snapshot_topics.update(effective - target_topics)
                continue
            done.append((client, target_topics & effective))
        for client, covered in done:
            self._snapshot_waiters.pop(client, None)
            self.control.publish(
                {"event": "SCENE_SNAPSHOT_COMPLETE", "topics": sorted(covered)},
                target_client=client,
            )
        if self._pending_snapshot_topics:
            self._snapshot_pending = True

    def publish_scene_snapshot(
        self,
        topics=None,
        *,
        full_snapshot: bool = True,
        check_mesh_hashes: bool = False,
        broadcast_complete: bool = False,
    ):
        scene = getattr(bpy.context, "scene", None)
        requested = SCENE_TOPICS if topics is None else (frozenset(topics) & SCENE_TOPICS)
        if self._history_transition or scene is None:
            self._pending_snapshot_topics.update(requested)
            self._snapshot_pending = bool(self._pending_snapshot_topics)
            return
        active = self._active_topics()
        target_topics = requested & active
        if not target_topics:
            self._pending_snapshot_topics.difference_update(requested)
            self._snapshot_pending = bool(self._pending_snapshot_topics)
            if broadcast_complete:
                self.control.publish({"event": "SCENE_SNAPSHOT_COMPLETE", "topics": []})
                self._snapshot_waiters.clear()
            self._complete_snapshot_waiters(frozenset(), active & SCENE_TOPICS)
            return
        want_viewport = TOPIC_VIEWPORT in target_topics
        want_meta = TOPIC_SCENE_META in target_topics
        want_instances = TOPIC_RENDER_INSTANCES in target_topics
        want_geometry = TOPIC_RENDER_GEOMETRY in target_topics
        want_ui_context = TOPIC_UI_CONTEXT in target_topics
        want_shader_trees = TOPIC_NATIVE_SHADER_TREES in target_topics
        if want_meta or want_instances or want_geometry or want_shader_trees:
            self._uuid_owners, uuid_index = ensure_all_uuids_and_owners()
            set_uuid_index(uuid_index)
        if want_viewport:
            self._viewport_sync.publish_if_changed(self.control, force=full_snapshot)
        if want_meta:
            self._scene_sync.sync_all(self.control, self._uuid_owners, scene, full_snapshot=full_snapshot)
        if want_shader_trees and not (want_instances or want_geometry):
            self._instances_sync.sync_material_trees(self.control, self._uuid_owners, full_snapshot=full_snapshot)
        if want_instances or want_geometry:
            depsgraph = bpy.context.evaluated_depsgraph_get()
            if want_instances and want_geometry:
                self._pending_source_updates.clear()
            if want_instances:
                self._instances_sync.sync_images(self.control, self._uuid_owners, full_snapshot=full_snapshot)
                self._instances_sync.sync_materials(self.control, self._uuid_owners, full_snapshot=full_snapshot)
            if want_shader_trees:
                self._instances_sync.sync_material_trees(self.control, self._uuid_owners, full_snapshot=full_snapshot)
            self._sync_evaluated_instances(
                depsgraph,
                full_snapshot=full_snapshot,
                scene=scene,
                include_instances=want_instances,
                include_geometry=want_geometry,
                check_mesh_hashes=check_mesh_hashes,
            )
            if want_instances:
                self._instances_sync.sync_lights(
                    self.control, self._uuid_owners, depsgraph, scene, full_snapshot=full_snapshot
                )
                self._instances_sync.sync_armatures(
                    self.control, self._uuid_owners, depsgraph, scene, full_snapshot=full_snapshot
                )
                self._instances_sync.sync_non_mesh_objects(
                    self.control, self._uuid_owners, depsgraph, scene, full_snapshot=full_snapshot
                )
                self._instances_sync.sync_modifiers(
                    self.control, self._uuid_owners, scene, full_snapshot=full_snapshot
                )
                self._instances_sync.clear_dirty()
            self._rebuild_dependency_maps(scene=scene, skip_uuid_index_rebuild=True)
            self._last_scene_object_count = len(scene.objects)
            self._last_scene_pointer = scene.as_pointer()
            self._was_non_object_mode = self._is_non_object_mode()
            self._structure_dirty = False
        if want_ui_context:
            self._ui_context_sync.publish_if_changed(self.control, force=full_snapshot)
        self._pending_snapshot_topics.difference_update(target_topics)
        self._snapshot_pending = bool(self._pending_snapshot_topics)
        if broadcast_complete:
            self.control.publish({"event": "SCENE_SNAPSHOT_COMPLETE", "topics": sorted(target_topics)})
            self._snapshot_waiters.clear()
        self._complete_snapshot_waiters(target_topics, active & SCENE_TOPICS)

    def publish_scene_structure_changes(self):
        scene = getattr(bpy.context, "scene", None)
        if scene is None:
            return
        active = self._active_topics()
        want_meta = TOPIC_SCENE_META in active
        want_instances = TOPIC_RENDER_INSTANCES in active
        want_geometry = TOPIC_RENDER_GEOMETRY in active
        want_shader_trees = TOPIC_NATIVE_SHADER_TREES in active
        if not (want_meta or want_instances or want_geometry or want_shader_trees):
            self._structure_dirty = False
            return
        if want_meta:
            self._scene_sync.sync_all(self.control, self._uuid_owners, scene, full_snapshot=False)
        if want_shader_trees and not (want_instances or want_geometry):
            self._instances_sync.sync_material_trees(self.control, self._uuid_owners, full_snapshot=False)
        if want_instances or want_geometry:
            depsgraph = bpy.context.evaluated_depsgraph_get()
            if want_instances:
                self._instances_sync.sync_images(self.control, self._uuid_owners, full_snapshot=False)
                self._instances_sync.sync_materials(self.control, self._uuid_owners, full_snapshot=False)
            if want_shader_trees:
                self._instances_sync.sync_material_trees(self.control, self._uuid_owners, full_snapshot=False)
            self._sync_evaluated_instances(
                depsgraph,
                scene=scene,
                include_instances=want_instances,
                include_geometry=want_geometry,
            )
            if want_instances:
                self._instances_sync.sync_lights(self.control, self._uuid_owners, depsgraph, scene, full_snapshot=False)
                self._instances_sync.sync_armatures(
                    self.control, self._uuid_owners, depsgraph, scene, full_snapshot=False
                )
                self._instances_sync.sync_non_mesh_objects(
                    self.control, self._uuid_owners, depsgraph, scene, full_snapshot=False
                )
                self._instances_sync.sync_modifiers(self.control, self._uuid_owners, scene, full_snapshot=False)
                self._instances_sync.clear_dirty()
            self._rebuild_dependency_maps(scene=scene)
            self._last_scene_object_count = len(scene.objects)
            self._last_scene_pointer = scene.as_pointer()
        self._structure_dirty = False

    @staticmethod
    def _visibility_fingerprint(scene, view_layer) -> tuple:
        col_entries = []
        root = getattr(view_layer, "layer_collection", None) if view_layer is not None else None
        if root is not None:
            stack = [root]
            while stack:
                lc = stack.pop()
                col = getattr(lc, "collection", None)
                if col is not None:
                    col_entries.append(
                        (
                            col.as_pointer(),
                            bool(getattr(lc, "exclude", False)),
                            bool(getattr(lc, "hide_viewport", False)),
                            bool(getattr(col, "hide_viewport", False)),
                            bool(getattr(col, "hide_render", False)),
                        )
                    )
                children = getattr(lc, "children", None)
                if children:
                    stack.extend(children)
        obj_entries = []
        for obj in scene.objects:
            if obj.type != "LIGHT" and obj.type not in MESH_CONVERTIBLE_TYPES:
                continue
            try:
                hide_eye = bool(obj.hide_get(view_layer=view_layer)) if view_layer is not None else bool(obj.hide_get())
            except Exception:
                hide_eye = False
            obj_entries.append(
                (
                    obj.as_pointer(),
                    hide_eye,
                    bool(getattr(obj, "hide_viewport", False)),
                    bool(getattr(obj, "hide_render", False)),
                )
            )
        return (tuple(col_entries), tuple(obj_entries))

    def _poll_outliner_visibility(self, scene, now: float) -> bool:
        if now - self._last_visibility_poll < 0.2:
            return False
        self._last_visibility_poll = now
        view_layer = getattr(bpy.context, "view_layer", None)
        fp = self._visibility_fingerprint(scene, view_layer)
        if self._last_visibility_fingerprint is None:
            self._last_visibility_fingerprint = fp
            return False
        if fp != self._last_visibility_fingerprint:
            self._last_visibility_fingerprint = fp
            self._instances_sync.dirty_lights_full = True
            self._structure_dirty = True
            return True
        return False

    def _flush_auxiliary_updates(self, scene) -> bool:
        active = self._active_topics()
        want_meta = TOPIC_SCENE_META in active
        want_instances = TOPIC_RENDER_INSTANCES in active
        if not (want_meta or want_instances):
            return False
        if want_instances:
            self._instances_sync.detect_collection_size_changes(scene, self._last_scene_object_count)
        want_shader_trees = TOPIC_NATIVE_SHADER_TREES in active
        has_meta_dirty = want_meta and self._scene_sync.has_dirty()
        has_inst_dirty = (want_instances or want_shader_trees) and self._instances_sync.has_dirty()
        if not (has_meta_dirty or has_inst_dirty):
            return False
        published = False
        depsgraph = None
        if want_meta and self._scene_sync.dirty_scene_info:
            self._scene_sync.dirty_scene_info = False
            published = self._scene_sync.sync_scene_info(self.control, self._uuid_owners, scene) or published
        if want_instances or want_shader_trees:
            published = (
                self._instances_sync.flush_materials(
                    self.control, self._uuid_owners, include_trees=want_shader_trees
                )
                or published
            )
        if want_meta and self._scene_sync.dirty_world:
            self._scene_sync.dirty_world = False
            published = self._scene_sync.sync_world(self.control, self._uuid_owners, scene) or published
        if want_instances:
            rest_pub, depsgraph = self._instances_sync.flush_rest(
                self.control, self._uuid_owners, depsgraph, scene
            )
            published = rest_pub or published
        return published

    def _rebuild_dependency_maps(self, scene=None, *, skip_uuid_index_rebuild: bool = False):
        scene = scene or getattr(bpy.context, "scene", None)
        if scene is None:
            return
        mesh_users = {}
        dependency_users = {}
        object_uuids = {}
        uuid_to_obj_ref = {}
        for obj in scene.objects:
            if obj.type not in MESH_CONVERTIBLE_TYPES or obj.data is None:
                continue
            ensure_unique_uuid(obj, self._uuid_owners)
            ensure_unique_uuid(obj.data, self._uuid_owners)
            object_uuid = obj.get(UUID_PROPERTY)
            if not object_uuid:
                continue
            pointer = obj.as_pointer()
            object_uuids[pointer] = object_uuid
            uuid_to_obj_ref[object_uuid] = (pointer, obj.name)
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
        self._uuid_to_obj_ref = uuid_to_obj_ref
        if not skip_uuid_index_rebuild:
            rebuild_uuid_index()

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
        if TOPIC_VIEWPORT not in self._active_topics():
            return False
        return self._viewport_sync.publish_if_changed(self.control)

    def on_view3d_draw(self) -> None:
        """Synchronously push viewport camera changes on every Blender 3D redraw (0ms timer lag)."""
        if (
            not self._registered
            or self.control is None
            or self._history_transition
            or TOPIC_VIEWPORT not in self._active_topics()
        ):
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

    def _materialize_deferred_payloads(self) -> None:
        """Copy deferred write payloads out of client shared memory.

        Keeps the client's buffer reusable within one timer tick even when execution is
        postponed (undo transition, IME/text input, missing scene).
        """
        for client, command in self._deferred_commands:
            if command.get("_payload_bytes") is not None:
                continue
            if not isinstance(command.get("shared_memory"), dict):
                continue
            try:
                materialize_payload(command, self._incoming_shm, client)
            except Exception:
                continue

    def _process_write_commands(self, scene) -> bool:
        if not self._deferred_commands:
            return False
        batch = self._deferred_commands
        self._deferred_commands = []
        did_write = False
        inst = self._instances_sync
        start_time = perf_counter()
        budget_seconds = 0.016
        for idx, (client, command) in enumerate(batch):
            try:
                did_write = self._execute_single_write_command(client, command, scene, inst) or did_write
            except Exception as exc:
                import traceback

                traceback.print_exc()
                self._send_write_ack(
                    client,
                    command if isinstance(command, dict) else {},
                    False,
                    f"{type(exc).__name__}: {exc}",
                    "",
                )
            if idx + 1 < len(batch) and (perf_counter() - start_time) >= budget_seconds:
                self._deferred_commands = batch[idx + 1:] + self._deferred_commands
                self._materialize_deferred_payloads()
                break
        return did_write

    def _execute_single_write_command(self, client, command: dict, scene, inst) -> bool:
        did_write = False
        if not isinstance(command, dict):
            return False
        event = command.get("event")
        echo = bool(command.get("echo", False))
        multi_client = self.control is not None and self.control.client_count() > 1
        if event == "WRITE_MATERIAL_DATA":
            ok, error, material, mat_uuid = apply_material_write(command, self._uuid_owners)
            if ok and material is not None:
                did_write = True
                if not echo:
                    payload = collect_material_update(material)
                    inst.known_materials[mat_uuid] = inst.material_signature(payload)
                    if multi_client:
                        self.control.publish(payload, exclude_client=client)
            self._send_write_ack(client, command, ok, error, mat_uuid)
        elif event == "WRITE_MESH_VERTICES":
            ok, error, mesh, mesh_uuid = apply_mesh_vertices_write(
                command, self._incoming_shm, client_key=client
            )
            if ok and mesh is not None:
                did_write = True
                if not echo and not multi_client:
                    self._geometry_sync.suppress_echo(mesh.as_pointer())
            self._send_write_ack(client, command, ok, error, mesh_uuid)
        elif event == "WRITE_MESH_DATA":
            ok, error, mesh, mesh_uuid = apply_mesh_data_write(
                command, self._incoming_shm, self._uuid_owners, scene, client_key=client
            )
            if ok and mesh is not None:
                did_write = True
                self._geometry_sync.mesh_topologies[mesh_uuid] = (
                    len(mesh.vertices),
                    len(mesh.loops),
                    len(mesh.polygons),
                )
                if not echo and not multi_client:
                    self._geometry_sync.suppress_echo(mesh.as_pointer())
                if command.get("create_object", False):
                    self._structure_dirty = True
            self._send_write_ack(client, command, ok, error, mesh_uuid)
        elif event == "WRITE_OBJECT_TRANSFORM":
            ok, error, obj, obj_uuid = apply_object_transform_write(command)
            if ok and obj is not None:
                did_write = True
                if not echo:
                    mat_sig = inst.matrix_signature(obj)
                    if obj_uuid in inst.object_matrices:
                        inst.object_matrices[obj_uuid] = mat_sig
                    if obj_uuid in inst.scene_object_matrices:
                        inst.scene_object_matrices[obj_uuid] = mat_sig
                    if "material_uuids" in command and obj_uuid in inst.instance_materials:
                        inst.instance_materials[obj_uuid] = tuple(object_material_uuids(obj))
                    if multi_client:
                        has_material_or_name = "material_uuids" in command or "name" in command
                        if has_material_or_name and (
                            obj.type in MESH_CONVERTIBLE_TYPES or obj_uuid in inst.instance_meshes
                        ):
                            mesh_uuid = inst.instance_meshes.get(obj_uuid) or mesh_asset_uuid(obj)
                            inst.instance_meshes[obj_uuid] = mesh_uuid
                            material_uuids = object_material_uuids(obj)
                            inst.instance_materials[obj_uuid] = tuple(material_uuids)
                            inst.instance_names[obj_uuid] = str(getattr(obj, "name", "") or "")
                            self.control.publish(
                                collect_object_instance_binding(
                                    obj,
                                    mat_sig,
                                    mesh_uuid,
                                    material_uuids,
                                    object_uuid=obj_uuid,
                                    view_layer=getattr(bpy.context, "view_layer", None),
                                ),
                                exclude_client=client,
                            )
                        else:
                            self.control.publish(
                                {
                                    "event": "OBJECT_TRANSFORM",
                                    "object_uuid": obj_uuid,
                                    "matrix_world": list(mat_sig),
                                },
                                exclude_client=client,
                            )
            self._send_write_ack(client, command, ok, error, obj_uuid)
        elif event == "WRITE_MODIFIER":
            ok, error, obj, obj_uuid, result = apply_modifier_write(command, self._uuid_owners, scene)
            if ok and obj is not None:
                did_write = True
                if not echo:
                    payload = collect_object_modifiers_update(obj)
                    if payload.get("modifiers"):
                        inst.known_modifiers[obj_uuid] = inst.modifiers_signature(payload)
                        inst.modifier_quick[obj.as_pointer()] = inst.modifier_quick_signature(obj)
                    else:
                        inst.known_modifiers.pop(obj_uuid, None)
                        inst.modifier_quick.pop(obj.as_pointer(), None)
                    if multi_client:
                        self.control.publish(payload, exclude_client=client)
                else:
                    inst.dirty_modifiers.add(obj.as_pointer())
                self._structure_dirty = True
                if obj_uuid in inst.object_matrices:
                    self._record_pending_source(obj_uuid, geometry=True)
            self._send_write_ack(client, command, ok, error, obj_uuid, result=result)
        elif event == "WRITE_LIGHT_DATA":
            ok, error, obj, obj_uuid = apply_light_write(command, self._uuid_owners, scene)
            if ok and obj is not None:
                did_write = True
                if not echo:
                    payload = collect_light_update(obj)
                    inst.known_lights[obj_uuid] = inst.light_signature(payload)
                    if multi_client:
                        self.control.publish(payload, exclude_client=client)
            self._send_write_ack(client, command, ok, error, obj_uuid)
        elif event == "WRITE_WORLD_DATA":
            ok, error, world, world_uuid = apply_world_write(command, scene)
            if ok and world is not None:
                did_write = True
                if not echo:
                    payload = collect_world_update(world)
                    self._scene_sync.last_world_signature = self._scene_sync.world_signature(payload)
                    if multi_client:
                        self.control.publish(payload, exclude_client=client)
            self._send_write_ack(client, command, ok, error, world_uuid)
        elif event == "WRITE_CAMERA_DATA":
            ok, error, obj, obj_uuid = apply_camera_write(command, self._uuid_owners, scene)
            if ok and obj is not None:
                did_write = True
                if command.get("set_active", False):
                    self._scene_sync.dirty_scene_info = True
                if not echo:
                    inst.record_scene_object(obj, obj_uuid)
            self._send_write_ack(client, command, ok, error, obj_uuid)
        elif event == "WRITE_VIEW_STATE":
            ok, error, obj, obj_uuid = apply_view_state_write(command, scene)
            if ok:
                did_write = True
                # The viewport/camera just moved because of us; drop the cached view
                # signature so the next publish_view_update recomputes consistently.
                self._viewport_sync.invalidate()
                if obj is not None:
                    inst.record_scene_object(obj, obj_uuid)
            self._send_write_ack(client, command, ok, error, obj_uuid)
        elif event == "WRITE_FRAME":
            ok, error, frame = apply_frame_write(command, scene)
            if ok:
                did_write = True
                if self._structure_dirty:
                    self.publish_scene_structure_changes()
                self.flush_dirty_objects()
                self._flush_auxiliary_updates(scene)
                self.publish_view_update()
            self._send_write_ack(client, command, ok, error, str(frame))
        elif event == "WRITE_CUSTOM_PROPERTIES":
            ok, error, target, target_uuid = apply_custom_properties_write(command, scene)
            if ok and target is not None:
                did_write = True
                if not echo and isinstance(target, bpy.types.Material):
                    payload = collect_material_update(target)
                    inst.known_materials[payload["material_uuid"]] = inst.material_signature(payload)
                    if multi_client:
                        self.control.publish(payload, exclude_client=client)
                elif isinstance(target, bpy.types.Scene):
                    if not echo:
                        payload = collect_scene_update(target)
                        self._scene_sync.last_scene_info_signature = self._scene_sync.scene_info_signature(payload)
                        if multi_client:
                            self.control.publish(payload, exclude_client=client)
                    else:
                        self._scene_sync.dirty_scene_info = True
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
                if ok and isinstance(_tgt, bpy.types.Scene):
                    self._scene_sync.dirty_scene_info = True
                elif ok and isinstance(_tgt, bpy.types.Object):
                    inst.dirty_modifiers.add(_tgt.as_pointer())
            self._send_write_ack(client, command, ok, error, target_uuid, result=result)
        elif event == "READ_IMAGE_PIXELS":
            ok, error, img_uuid, result = apply_read_image_pixels(command, self.control)
            self._send_write_ack(client, command, ok, error, img_uuid, result=result)
        elif event == "EXEC_PYTHON":
            stdout = ""
            result = None
            if not allow_exec_python():
                ok = False
                error = (
                    "EXEC_PYTHON is disabled. Enable 'Allow remote script execution' "
                    "in the ADLiveLink add-on preferences first."
                )
            else:
                ok, error, result, stdout = apply_exec_python(
                    command, self._incoming_shm, scene, client_key=client
                )
                did_write = True
                self._structure_dirty = True
                self._scene_sync.mark_all_dirty()
                inst.mark_all_dirty()
            self._send_write_ack(client, command, ok, error, "", result=result, stdout=stdout)
        return did_write

    def _handle_app_message(self, client, command: dict) -> None:
        channel = command.get("channel")
        if not isinstance(channel, str) or not channel:
            self._send_write_ack(client, command, False, "APP_MESSAGE requires a non-empty 'channel' string", "")
            return
        if isinstance(command.get("shared_memory"), dict):
            if not materialize_payload(command, self._incoming_shm, client, cache_mapping=False):
                self._send_write_ack(
                    client, command, False, f"Failed to read shared_memory payload for channel '{channel}'", channel
                )
                return
            raw_bytes = command.get("_payload_bytes") or b""
            try:
                payload = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else None
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_write_ack(
                    client, command, False, f"Invalid UTF-8 JSON payload for channel '{channel}': {exc}", channel
                )
                return
        else:
            payload = command.get("payload")
        client_id = command.get("_client_id")
        if not client_id and self.control is not None:
            client_id = self.control.get_client_id(client)
        try:
            cid = int(client_id or 0)
        except (TypeError, ValueError):
            cid = 0
        ok, error, result = app_bus.dispatch(channel, payload, cid)
        self._send_write_ack(client, command, ok, error, channel, result=result)

    def _handle_set_subscriptions(self, client, command: dict) -> None:
        topics = command.get("topics")
        if not isinstance(topics, list):
            self._send_write_ack(
                client,
                command,
                False,
                "SET_SUBSCRIPTIONS requires a 'topics' list of strings",
                "",
            )
            return
        prev_active = self.control.get_active_topics()
        try:
            normalized = self.control.set_client_subscriptions(client, topics)
        except ValueError as exc:
            self._send_write_ack(client, command, False, str(exc), "")
            return
        new_active = self.control.get_active_topics()
        newly_activated = (new_active - prev_active) & SCENE_TOPICS
        if newly_activated:
            self._pending_snapshot_topics.update(newly_activated)
            self._snapshot_pending = True
        self._send_write_ack(client, command, True, "", "", result={"topics": normalized})

    def timer_tick(self):
        if not self._registered or self.control is None:
            self._timer_registered = False
            return None
        client_events = self.control.pop_client_events()
        for ev, cid in client_events:
            if ev == "connected":
                app_bus.dispatch_client_event(ev, cid)
        client_version = self.control.client_version
        if client_version != self._last_client_version:
            self._last_client_version = client_version
            _tag_view3d_redraw()
        client, command = self.control.next_command_with_client()
        while command is not None:
            if isinstance(command, dict):
                try:
                    event = command.get("event")
                    if event == "REQUEST_SNAPSHOT":
                        if client is not None:
                            self.control.mark_client_handshake_complete(client)
                        client_topics = self.control.get_client_topics(client) if client is not None else ALL_TOPICS
                        requested = frozenset(client_topics & SCENE_TOPICS)
                        if client is not None:
                            if requested:
                                self._snapshot_waiters[client] = (
                                    self._snapshot_waiters.get(client, frozenset()) | requested
                                )
                            else:
                                self._snapshot_waiters.pop(client, None)
                                self.control.publish(
                                    {"event": "SCENE_SNAPSHOT_COMPLETE", "topics": []},
                                    target_client=client,
                                )
                        if requested:
                            self._pending_snapshot_topics.update(requested)
                            self._snapshot_pending = True
                    elif event == "SET_SUBSCRIPTIONS":
                        self._handle_set_subscriptions(client, command)
                    elif event == "APP_MESSAGE":
                        self._handle_app_message(client, command)
                    elif event in _WRITE_COMMAND_EVENTS:
                        self._deferred_commands.append((client, command))
                except Exception as exc:
                    import traceback

                    traceback.print_exc()
                    self._send_write_ack(client, command, False, f"{type(exc).__name__}: {exc}", "")
            client, command = self.control.next_command_with_client()
        for ev, cid in client_events:
            if ev != "connected":
                app_bus.dispatch_client_event(ev, cid)
        for disconnected in self.control.pop_disconnected_clients():
            self._incoming_shm.release_owner(disconnected)
            self._snapshot_waiters.pop(disconnected, None)
        if self._history_transition:
            self._materialize_deferred_payloads()
            return 0.02
        # Defer depsgraph evaluation, IDProperty writes, and UI inspection while a text box / IME session is active.
        if _is_text_input_active():
            self._materialize_deferred_payloads()
            return 0.05
        scene = getattr(bpy.context, "scene", None)
        if scene is None:
            self._materialize_deferred_payloads()
            return 0.02
        did_write = self._process_write_commands(scene)
        if did_write:
            self._last_activity_time = perf_counter()
        active_topics = self._active_topics()
        want_meta = TOPIC_SCENE_META in active_topics
        want_instances = TOPIC_RENDER_INSTANCES in active_topics
        want_geometry = TOPIC_RENDER_GEOMETRY in active_topics
        want_viewport = TOPIC_VIEWPORT in active_topics

        scene_pointer = scene.as_pointer()
        if self._last_scene_pointer is not None and scene_pointer != self._last_scene_pointer:
            self._last_scene_pointer = scene_pointer
            self._geometry_sync.clear_caches()
            if self.control is not None:
                self.control.mailboxes.release_prefix("image:")
            active_scene_topics = active_topics & SCENE_TOPICS
            if active_scene_topics:
                self._pending_snapshot_topics.update(active_scene_topics)
                self._snapshot_pending = True
            self._update_session_file(scene)
        if self.control is not None and self.control.consume_publish_overflow():
            now = perf_counter()
            if (
                self._last_overflow_snapshot_time == 0.0
                or now - self._last_overflow_snapshot_time >= 0.25
            ):
                self._last_overflow_snapshot_time = now
                active_scene_topics = self._active_topics() & SCENE_TOPICS
                if active_scene_topics:
                    self._pending_snapshot_topics.update(active_scene_topics)
                    self._snapshot_pending = True
        if self._snapshot_pending or self._pending_snapshot_topics:
            pending_topics = (
                frozenset(self._pending_snapshot_topics)
                if self._pending_snapshot_topics
                else (active_topics & SCENE_TOPICS)
            )
            self._pending_snapshot_topics.clear()
            self._snapshot_pending = False
            if pending_topics >= (active_topics & SCENE_TOPICS):
                self._undo_diff_pending = False
            if pending_topics & active_topics:
                self.publish_scene_snapshot(topics=pending_topics, full_snapshot=True)
                if TOPIC_VIEWPORT in pending_topics:
                    self.publish_view_update()
                now = perf_counter()
                self._last_consistency_check = now
                self._last_activity_time = now
                self._last_edit_flush = now
                return 0.016
            self._complete_snapshot_waiters(frozenset(), active_topics & SCENE_TOPICS)

        if self._undo_diff_pending:
            now = perf_counter()
            if now < self._undo_diff_due_at:
                return min(0.016, max(0.004, self._undo_diff_due_at - now))
            self._undo_diff_pending = False
            diff_topics = active_topics & SCENE_TOPICS
            if diff_topics:
                self.publish_scene_snapshot(
                    topics=diff_topics,
                    full_snapshot=False,
                    check_mesh_hashes=True,
                )
                if TOPIC_VIEWPORT in diff_topics:
                    self.publish_view_update()
                now = perf_counter()
                self._last_consistency_check = now
                self._last_activity_time = now
                self._last_edit_flush = now
                return 0.016

        now = perf_counter()
        did_flush = False
        if want_instances or want_geometry:
            if len(scene.objects) != self._last_scene_object_count:
                self._structure_dirty = True

            mode_category = self._mode_category(getattr(bpy.context, "mode", None))
            in_non_object_mode = mode_category != "OBJECT"
            if self._was_non_object_mode and not in_non_object_mode:
                # Exiting non-Object mode: ensure any same-count topology edits are synced cleanly.
                self._geometry_sync.clear_caches()
                self._was_non_object_mode = False
                self.publish_scene_snapshot(topics=active_topics & SCENE_TOPICS)
                if want_viewport:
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
                    if want_geometry and mode_category in {"SCULPT", "PAINT"} and not self._pending_source_updates:
                        active_obj = getattr(bpy.context, "active_object", None)
                        if active_obj is not None and active_obj.type == "MESH":
                            active_uuid = self._object_uuids.get(active_obj.as_pointer())
                            if active_uuid:
                                self._record_pending_source(active_uuid, geometry=True)
                    if self._pending_source_updates:
                        did_flush = self.flush_dirty_objects()
                        self._last_edit_flush = now
            else:
                did_flush = self.flush_dirty_objects()
        else:
            in_non_object_mode = False

        if (want_meta or want_instances) and self._flush_auxiliary_updates(scene):
            did_flush = True
        if want_meta and now - self._scene_sync.last_scene_info_poll >= 0.1:
            self._scene_sync.last_scene_info_poll = now
            if self._scene_sync.sync_scene_info(self.control, self._uuid_owners, scene, full_snapshot=False):
                did_flush = True
        if want_instances and self._poll_outliner_visibility(scene, now):
            did_flush = True
        if want_instances and self._instances_sync.poll_modifiers(self.control, self._uuid_owners, scene, now):
            did_flush = True
        if TOPIC_UI_CONTEXT in active_topics and self._ui_context_sync.poll(self.control, now):
            did_flush = True
        did_view = self.publish_view_update() if want_viewport else False
        consistency_interval = 0.25 if in_non_object_mode else 0.15
        if (
            (want_meta or want_instances or want_geometry)
            and self._structure_dirty
            and now - self._last_consistency_check >= consistency_interval
        ):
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
            self._stats = {
                "depsgraph": 0,
                "marked_coalesced": 0,
                "batches": 0,
                "mesh_updates": 0,
                "payload_bytes": 0,
                "extract_ms": 0.0,
            }
            self._stats_interval_start = now
        if now - self._last_activity_time < 0.25:
            return 0.004
        return 0.02


def _remove_handler(handler_list, callback):
    while callback in handler_list:
        handler_list.remove(callback)


def _tag_view3d_redraw() -> None:
    wm = getattr(bpy.context, "window_manager", None)
    if wm is None:
        return
    for window in wm.windows:
        screen = getattr(window, "screen", None)
        if screen is None:
            continue
        for area in screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def _timer_tick():
    try:
        return runtime.timer_tick()
    except Exception:
        import traceback

        traceback.print_exc()
        return 0.05 if runtime._registered and runtime.control is not None else None


def _on_view3d_draw():
    runtime.on_view3d_draw()


@persistent
def on_depsgraph_update(scene, depsgraph):
    if runtime.control is not None:
        runtime.publish_scene_updates(depsgraph)


@persistent
def on_frame_change(scene, depsgraph):
    if runtime.control is not None and not _is_text_input_active():
        active = runtime._active_topics()
        if active & {TOPIC_SCENE_META, TOPIC_RENDER_INSTANCES, TOPIC_RENDER_GEOMETRY}:
            runtime.publish_scene_updates(depsgraph)
        if TOPIC_RENDER_INSTANCES in active and runtime._instances_sync.known_armatures:
            runtime._instances_sync.dirty_armatures_full = True
        if TOPIC_VIEWPORT in active:
            runtime.publish_view_update()
        if TOPIC_SCENE_META in active:
            runtime.control.publish(
                {
                    "event": "FRAME_CHANGE",
                    "frame": int(scene.frame_current),
                    "frame_subframe": float(getattr(scene, "frame_subframe", 0.0)),
                }
            )


@persistent
def on_load_post(_dummy):
    runtime._history_transition = False
    runtime._undo_diff_pending = False
    runtime._uuid_owners, uuid_index = ensure_all_uuids_and_owners()
    set_uuid_index(uuid_index)
    runtime._pending_source_updates.clear()
    runtime._object_uuids.clear()
    runtime._uuid_to_obj_ref.clear()
    runtime._instances_sync.reset()
    runtime._geometry_sync.reset()
    runtime._scene_sync.reset()
    runtime._viewport_sync.reset()
    runtime._ui_context_sync.reset()
    runtime._last_scene_pointer = None
    if runtime._registered and not bpy.app.timers.is_registered(_timer_tick):
        bpy.app.timers.register(_timer_tick, first_interval=0.05, persistent=True)
        runtime._timer_registered = True
    if runtime.control is not None:
        runtime._update_session_file()
        runtime.control.purge_events({"MESH_DELETE"})
        runtime.control.mailboxes.clear()
        if runtime._active_topics() & SCENE_TOPICS:
            runtime.control.publish({"event": "SCENE_LOADED"})
        runtime.publish_scene_snapshot(broadcast_complete=True)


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
    runtime._uuid_to_obj_ref.clear()


@persistent
def on_undo_redo_post(_dummy=None):
    runtime._history_transition = False
    runtime._pending_source_updates.clear()
    runtime._mesh_users.clear()
    runtime._dependency_users.clear()
    runtime._object_uuids.clear()
    runtime._uuid_to_obj_ref.clear()
    runtime._uuid_owners.clear()
    clear_uuid_index()
    # Keep UUID-keyed signatures and mesh payload hashes so unchanged assets aren't re-uploaded.
    runtime._instances_sync.prepare_for_history_transition()
    runtime._geometry_sync.prepare_for_history_transition()
    runtime._last_scene_pointer = None
    active_scene_topics = runtime._active_topics() & SCENE_TOPICS
    if active_scene_topics:
        runtime._undo_diff_pending = True
        runtime._undo_diff_due_at = perf_counter() + UNDO_DIFF_DEBOUNCE_SECONDS


runtime = LiveLinkRuntime()
