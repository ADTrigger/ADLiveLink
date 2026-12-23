"""L2 syncer for Blender UI / selection / active sub-context state (topic: ui_context)."""

from __future__ import annotations

import json

import bpy

from .uuid_registry import ensure_uuid


def collect_ui_context() -> dict:
    """Collect lightweight, modal-free Blender UI and selection context."""
    ctx = bpy.context
    mode = str(getattr(ctx, "mode", "OBJECT") or "OBJECT")
    workspace_obj = getattr(ctx, "workspace", None)
    workspace = str(workspace_obj.name) if workspace_obj is not None else ""

    active_obj = getattr(ctx, "active_object", None)
    if active_obj is None:
        view_layer = getattr(ctx, "view_layer", None)
        if view_layer is not None:
            active_obj = getattr(view_layer.objects, "active", None)

    active_object_uuid = ensure_uuid(active_obj) if active_obj is not None else None
    active_object_name = str(active_obj.name) if active_obj is not None else ""

    selected_uuids: list[str] = []
    selected_objs = getattr(ctx, "selected_objects", None)
    if selected_objs is None:
        view_layer = getattr(ctx, "view_layer", None)
        if view_layer is not None:
            selected_objs = [o for o in view_layer.objects if o.select_get()]
    if selected_objs:
        for obj in selected_objs:
            try:
                selected_uuids.append(ensure_uuid(obj))
            except Exception:
                continue

    active_material_index = -1
    active_material_uuid = None
    active_modifier = ""
    active_shape_key = ""
    active_vertex_group = ""
    active_uv_layer = ""
    active_color_attribute = ""
    active_bone = ""
    selected_bones: list[str] = []

    if active_obj is not None:
        mat_slots = getattr(active_obj, "material_slots", None)
        if mat_slots and len(mat_slots) > 0:
            idx = int(getattr(active_obj, "active_material_index", -1))
            if 0 <= idx < len(mat_slots):
                active_material_index = idx
                mat = mat_slots[idx].material
                if mat is not None:
                    active_material_uuid = ensure_uuid(mat)

        mods = getattr(active_obj, "modifiers", None)
        if mods is not None:
            active_mod = getattr(mods, "active", None)
            if active_mod is not None:
                active_modifier = str(active_mod.name)

        vgroups = getattr(active_obj, "vertex_groups", None)
        if vgroups is not None and vgroups.active is not None:
            active_vertex_group = str(vgroups.active.name)

        data = getattr(active_obj, "data", None)
        if data is not None:
            sk = getattr(data, "shape_keys", None)
            if sk is not None and getattr(sk, "key_blocks", None):
                sk_idx = int(getattr(active_obj, "active_shape_key_index", -1))
                if 0 <= sk_idx < len(sk.key_blocks):
                    active_shape_key = str(sk.key_blocks[sk_idx].name)
            uv_layers = getattr(data, "uv_layers", None)
            if uv_layers is not None and uv_layers.active is not None:
                active_uv_layer = str(uv_layers.active.name)
            color_attrs = getattr(data, "color_attributes", None)
            if color_attrs is not None:
                active_col = getattr(color_attrs, "active_color", None)
                if active_col is not None:
                    active_color_attribute = str(active_col.name)

        if active_obj.type == "ARMATURE":
            if mode == "POSE":
                p_bone = getattr(ctx, "active_pose_bone", None)
                if p_bone is not None:
                    active_bone = str(p_bone.name)
                sel_p_bones = getattr(ctx, "selected_pose_bones", None) or ()
                selected_bones = [str(b.name) for b in sel_p_bones]
            elif mode == "EDIT_ARMATURE":
                e_bone = getattr(ctx, "active_bone", None)
                if e_bone is not None:
                    active_bone = str(e_bone.name)
                sel_e_bones = getattr(ctx, "selected_editable_bones", None) or ()
                selected_bones = [str(b.name) for b in sel_e_bones]
            elif data is not None and getattr(data, "bones", None) is not None:
                b_active = data.bones.active
                if b_active is not None:
                    active_bone = str(b_active.name)

    properties_tabs: list[str] = []
    node_editor: dict | None = None
    wm = getattr(ctx, "window_manager", None)
    if wm is not None:
        for window in getattr(wm, "windows", ()):
            screen = getattr(window, "screen", None)
            if screen is None:
                continue
            for area in getattr(screen, "areas", ()):
                area_type = getattr(area, "type", "")
                if area_type == "PROPERTIES":
                    for space in getattr(area, "spaces", ()):
                        tab = str(getattr(space, "context", "") or "")
                        if tab and tab not in properties_tabs:
                            properties_tabs.append(tab)
                elif area_type == "NODE_EDITOR" and node_editor is None:
                    for space in getattr(area, "spaces", ()):
                        tree = getattr(space, "edit_tree", None) or getattr(space, "node_tree", None)
                        if tree is None:
                            continue
                        active_node = getattr(tree.nodes, "active", None)
                        sel_nodes = [str(n.name) for n in tree.nodes if getattr(n, "select", False)]
                        node_editor = {
                            "tree_type": str(getattr(space, "tree_type", "") or getattr(tree, "bl_idname", "")),
                            "tree_name": str(tree.name),
                            "active_node": str(active_node.name) if active_node is not None else "",
                            "selected_nodes": sel_nodes,
                        }
                        break

    return {
        "event": "UI_CONTEXT_UPDATE",
        "mode": mode,
        "workspace": workspace,
        "active_object_uuid": active_object_uuid,
        "active_object_name": active_object_name,
        "selected_object_uuids": selected_uuids,
        "active_material_index": active_material_index,
        "active_material_uuid": active_material_uuid,
        "active_modifier": active_modifier,
        "active_shape_key": active_shape_key,
        "active_vertex_group": active_vertex_group,
        "active_uv_layer": active_uv_layer,
        "active_color_attribute": active_color_attribute,
        "active_bone": active_bone,
        "selected_bones": selected_bones,
        "properties_tabs": properties_tabs,
        "node_editor": node_editor,
    }


class UIContextSyncer:
    """Tracks and publishes UI_CONTEXT_UPDATE events when selection or editor focus changes."""

    def __init__(self) -> None:
        self.last_signature: str | None = None
        self.last_poll: float = 0.0

    def reset(self) -> None:
        self.last_signature = None
        self.last_poll = 0.0

    def publish_if_changed(self, control, *, force: bool = False) -> bool:
        payload = collect_ui_context()
        sig = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        if force or sig != self.last_signature:
            self.last_signature = sig
            control.publish(payload)
            return True
        return False

    def poll(self, control, now: float, interval: float = 0.1) -> bool:
        if now - self.last_poll < interval:
            return False
        self.last_poll = now
        return self.publish_if_changed(control, force=False)
