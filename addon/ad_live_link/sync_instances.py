"""L2 syncer for instances, transforms, materials, lights, non-mesh objects, and modifiers (topic: render_instances)."""

from __future__ import annotations

import json

import bpy

from .extractor import (
    MESH_CONVERTIBLE_TYPES,
    collect_armature_update,
    collect_image_update,
    collect_light_update,
    collect_material_tree_update,
    collect_material_update,
    collect_object_modifiers_update,
    collect_render_visible_collection_pointers,
    collect_scene_object_update,
    fast_value_signature,
)
from .uuid_registry import ensure_unique_uuid

MODIFIER_DEEP_POLL_INTERVAL = 2.5


class RenderInstancesSyncer:
    """Tracks and publishes instance bindings, transforms, materials, images, lights, armatures, scene objects, and modifiers."""

    def __init__(self) -> None:
        self.known_instances: dict[int, set[str]] = {}
        self.instance_meshes: dict[str, str] = {}
        self.instance_materials: dict[str, tuple] = {}
        self.instance_names: dict[str, str] = {}
        self.instance_visibility: dict[str, tuple] = {}
        self.object_matrices: dict[str, tuple] = {}
        self.known_materials: dict[str, tuple] = {}
        self.known_material_trees: dict[str, str] = {}
        self.known_images: dict[str, tuple] = {}
        self.known_lights: dict[str, tuple] = {}
        self.known_armatures: dict[str, str] = {}
        self.known_scene_objects: dict[str, tuple] = {}
        self.scene_object_matrices: dict[str, tuple] = {}
        self.known_modifiers: dict[str, str] = {}
        self.modifier_quick: dict[int, tuple] = {}
        self.dirty_materials: set[int] = set()
        self.dirty_materials_full = False
        self.dirty_images: set[int] = set()
        self.dirty_images_full = False
        self.dirty_lights: set[int] = set()
        self.dirty_lights_full = False
        self.dirty_armatures: set[int] = set()
        self.dirty_armatures_full = False
        self.dirty_modifiers: set[int] = set()
        self.dirty_modifiers_full = False
        self.dirty_scene_objects: set[int] = set()
        self.dirty_scene_objects_full = False
        self.last_material_count = -1
        self.last_image_count = -1
        self.last_light_count = -1
        self.last_armature_count = -1
        self.last_material_pointers: set[int] | None = None
        self.last_image_pointers: set[int] | None = None
        self.last_light_pointers: set[int] | None = None
        self.last_armature_pointers: set[int] | None = None
        self.last_modifiers_poll = 0.0
        self.last_modifiers_deep_poll = 0.0

    def reset(self) -> None:
        self.known_instances.clear()
        self.instance_meshes.clear()
        self.instance_materials.clear()
        self.instance_names.clear()
        self.instance_visibility.clear()
        self.object_matrices.clear()
        self.known_materials.clear()
        self.known_material_trees.clear()
        self.known_images.clear()
        self.known_lights.clear()
        self.known_armatures.clear()
        self.known_scene_objects.clear()
        self.scene_object_matrices.clear()
        self.known_modifiers.clear()
        self.modifier_quick.clear()
        self.clear_dirty()
        self.last_material_count = -1
        self.last_image_count = -1
        self.last_light_count = -1
        self.last_armature_count = -1
        self.last_material_pointers = None
        self.last_image_pointers = None
        self.last_light_pointers = None
        self.last_armature_pointers = None
        self.last_modifiers_poll = 0.0
        self.last_modifiers_deep_poll = 0.0

    def prepare_for_history_transition(self) -> None:
        """Drop pointer-keyed caches invalidated by Undo/Redo while keeping UUID-keyed signatures."""
        self.known_instances.clear()
        self.modifier_quick.clear()
        self.clear_dirty()

    def clear_dirty(self) -> None:
        self.dirty_materials.clear()
        self.dirty_materials_full = False
        self.dirty_images.clear()
        self.dirty_images_full = False
        self.dirty_lights.clear()
        self.dirty_lights_full = False
        self.dirty_armatures.clear()
        self.dirty_armatures_full = False
        self.dirty_modifiers.clear()
        self.dirty_modifiers_full = False
        self.dirty_scene_objects.clear()
        self.dirty_scene_objects_full = False

    def mark_all_dirty(self) -> None:
        self.dirty_materials_full = True
        self.dirty_images_full = True
        self.dirty_lights_full = True
        self.dirty_armatures_full = True
        self.dirty_modifiers_full = True
        self.dirty_scene_objects_full = True

    def has_dirty(self) -> bool:
        return bool(
            self.dirty_materials
            or self.dirty_materials_full
            or self.dirty_images
            or self.dirty_images_full
            or self.dirty_lights
            or self.dirty_lights_full
            or self.dirty_armatures
            or self.dirty_armatures_full
            or self.dirty_modifiers
            or self.dirty_modifiers_full
            or self.dirty_scene_objects
            or self.dirty_scene_objects_full
        )

    @staticmethod
    def matrix_signature(obj) -> tuple:
        return tuple(float(value) for row in obj.matrix_world for value in row)

    @staticmethod
    def material_signature(payload: dict) -> tuple:
        custom_props = payload.get("custom_properties") or {}
        custom_sig = fast_value_signature(custom_props) if custom_props else ()
        textures = payload.get("textures") or []
        tex_sig = fast_value_signature(textures) if textures else ()
        return (
            payload["name"],
            tuple(payload["base_color"]),
            payload["metallic"],
            payload["roughness"],
            payload["use_nodes"],
            payload.get("surface_render_method", "DITHERED"),
            payload.get("use_backface_culling", False),
            payload.get("displacement_method", "BUMP"),
            payload.get("pass_index", 0),
            tex_sig,
            custom_sig,
        )

    @staticmethod
    def image_signature(payload: dict) -> tuple:
        return (
            payload["name"],
            payload["filepath"],
            payload["filepath_raw"],
            payload["source"],
            payload["file_format"],
            payload["width"],
            payload["height"],
            payload["channels"],
            payload["is_float"],
            payload["packed"],
            payload["colorspace"],
            payload["alpha_mode"],
        )

    @staticmethod
    def armature_signature(payload: dict) -> tuple:
        return (
            payload["name"],
            payload["data_uuid"],
            tuple(payload["matrix_world"]),
            fast_value_signature(payload["bones"]),
        )

    @staticmethod
    def light_signature(payload: dict) -> tuple:
        return (
            payload["name"],
            payload["data_uuid"],
            payload["light_type"],
            tuple(payload["color"]),
            payload["energy"],
            payload.get("exposure", 0.0),
            payload.get("normalize", True),
            payload.get("use_shadow", True),
            payload.get("use_custom_distance", False),
            payload.get("cutoff_distance", 40.0),
            payload.get("use_soft_falloff"),
            payload.get("diffuse_factor", 1.0),
            payload.get("specular_factor", 1.0),
            payload.get("transmission_factor", 1.0),
            payload.get("volume_factor", 1.0),
            tuple(payload["matrix_world"]),
            payload.get("shadow_soft_size"),
            payload.get("angle"),
            payload.get("spot_size"),
            payload.get("spot_blend"),
            payload.get("shape"),
            payload.get("size"),
            payload.get("size_y"),
            payload.get("spread"),
            payload.get("is_portal"),
            payload.get("light_link_mode"),
            tuple(payload.get("light_link_uuids") or ()),
            payload.get("shadow_link_mode"),
            tuple(payload.get("shadow_link_uuids") or ()),
            bool(payload.get("visible_viewport", True)),
            bool(payload.get("visible_render", True)),
        )

    @staticmethod
    def modifiers_signature(payload: dict) -> tuple:
        return fast_value_signature(payload.get("modifiers") or [])

    @staticmethod
    def modifier_quick_signature(obj) -> tuple:
        """Cheap stack fingerprint (order, names, types, visibility flags) without RNA reflection."""
        return tuple(
            (
                mod.name,
                mod.type,
                bool(getattr(mod, "show_viewport", True)),
                bool(getattr(mod, "show_render", True)),
                bool(getattr(mod, "show_in_editmode", True)),
                bool(getattr(mod, "show_on_cage", False)),
                bool(getattr(mod, "is_active", False)),
            )
            for mod in getattr(obj, "modifiers", ())
        )

    def modifiers_quick_delta(self, scene) -> set[int] | None:
        """Return pointers whose cheap stack fingerprint changed; None means rescan all."""
        current = {}
        for obj in scene.objects:
            quick = self.modifier_quick_signature(obj)
            if not quick:
                continue
            current[obj.as_pointer()] = quick
        if current.keys() != self.modifier_quick.keys():
            return None
        return {pointer for pointer, quick in current.items() if self.modifier_quick.get(pointer) != quick}

    def sync_materials(self, control, uuid_owners, *, full_snapshot: bool = False, dirty_pointers=None) -> bool:
        published = False
        if dirty_pointers is not None and not full_snapshot:
            for material in bpy.data.materials:
                if material.as_pointer() not in dirty_pointers:
                    continue
                ensure_unique_uuid(material, uuid_owners)
                payload = collect_material_update(material)
                mat_uuid = payload["material_uuid"]
                sig = self.material_signature(payload)
                if self.known_materials.get(mat_uuid) != sig:
                    control.publish(payload)
                    published = True
                self.known_materials[mat_uuid] = sig
            self.last_material_count = len(bpy.data.materials)
            self.last_material_pointers = {m.as_pointer() for m in bpy.data.materials}
            return published
        current = {}
        for material in bpy.data.materials:
            ensure_unique_uuid(material, uuid_owners)
            payload = collect_material_update(material)
            mat_uuid = payload["material_uuid"]
            sig = self.material_signature(payload)
            current[mat_uuid] = sig
            if full_snapshot or self.known_materials.get(mat_uuid) != sig:
                control.publish(payload)
                published = True
        for stale_uuid in set(self.known_materials) - set(current):
            control.publish({"event": "MATERIAL_DELETE", "material_uuid": stale_uuid})
            published = True
        self.known_materials = current
        self.last_material_count = len(bpy.data.materials)
        self.last_material_pointers = {m.as_pointer() for m in bpy.data.materials}
        return published

    def sync_material_trees(self, control, uuid_owners, *, full_snapshot: bool = False, dirty_pointers=None) -> bool:
        published = False
        if dirty_pointers is not None and not full_snapshot:
            for material in bpy.data.materials:
                if material.as_pointer() not in dirty_pointers:
                    continue
                ensure_unique_uuid(material, uuid_owners)
                payload = collect_material_tree_update(material)
                mat_uuid = payload["material_uuid"]
                sig = json.dumps(payload, sort_keys=True, separators=(",", ":"))
                if self.known_material_trees.get(mat_uuid) != sig:
                    control.publish(payload)
                    published = True
                self.known_material_trees[mat_uuid] = sig
            return published
        current = {}
        for material in bpy.data.materials:
            ensure_unique_uuid(material, uuid_owners)
            payload = collect_material_tree_update(material)
            mat_uuid = payload["material_uuid"]
            sig = json.dumps(payload, sort_keys=True, separators=(",", ":"))
            current[mat_uuid] = sig
            if full_snapshot or self.known_material_trees.get(mat_uuid) != sig:
                control.publish(payload)
                published = True
        self.known_material_trees = current
        return published

    def sync_modifiers(self, control, uuid_owners, scene, *, full_snapshot: bool = False, dirty_pointers=None) -> bool:
        if scene is None:
            return False
        published = False
        targeted = dirty_pointers is not None and not full_snapshot
        if targeted:
            current = dict(self.known_modifiers)
            quick_current = dict(self.modifier_quick)
        else:
            current = {}
            quick_current = {}
        for obj in scene.objects:
            if targeted and obj.as_pointer() not in dirty_pointers:
                continue
            mods = getattr(obj, "modifiers", None)
            obj_uuid = ensure_unique_uuid(obj, uuid_owners)
            has_mods = bool(mods)
            if not has_mods and obj_uuid not in self.known_modifiers:
                continue
            if has_mods:
                quick_current[obj.as_pointer()] = self.modifier_quick_signature(obj)
            payload = collect_object_modifiers_update(obj)
            sig = self.modifiers_signature(payload)
            if has_mods:
                current[obj_uuid] = sig
            else:
                current.pop(obj_uuid, None)
                quick_current.pop(obj.as_pointer(), None)
            if full_snapshot or self.known_modifiers.get(obj_uuid) != sig:
                control.publish(payload)
                published = True
        self.known_modifiers = current
        self.modifier_quick = quick_current
        return published

    def sync_lights(
        self, control, uuid_owners, depsgraph, scene, *, full_snapshot: bool = False, dirty_pointers=None
    ) -> bool:
        published = False
        view_layer = getattr(depsgraph, "view_layer", None) or getattr(bpy.context, "view_layer", None)
        render_vis_cols = collect_render_visible_collection_pointers(view_layer)
        if dirty_pointers is not None and not full_snapshot:
            for obj in scene.objects:
                if obj.type != "LIGHT" or obj.data is None:
                    continue
                if obj.as_pointer() not in dirty_pointers and obj.data.as_pointer() not in dirty_pointers:
                    continue
                ensure_unique_uuid(obj, uuid_owners)
                ensure_unique_uuid(obj.data, uuid_owners)
                payload = collect_light_update(
                    obj, depsgraph, view_layer=view_layer, render_visible_collections=render_vis_cols
                )
                light_uuid = payload["object_uuid"]
                sig = self.light_signature(payload)
                if self.known_lights.get(light_uuid) != sig:
                    control.publish(payload)
                    published = True
                self.known_lights[light_uuid] = sig
            self.last_light_count = len(bpy.data.lights)
            self.last_light_pointers = {d.as_pointer() for d in bpy.data.lights}
            return published
        current = {}
        for obj in scene.objects:
            if obj.type != "LIGHT" or obj.data is None:
                continue
            ensure_unique_uuid(obj, uuid_owners)
            ensure_unique_uuid(obj.data, uuid_owners)
            payload = collect_light_update(
                obj, depsgraph, view_layer=view_layer, render_visible_collections=render_vis_cols
            )
            light_uuid = payload["object_uuid"]
            sig = self.light_signature(payload)
            current[light_uuid] = sig
            if full_snapshot or self.known_lights.get(light_uuid) != sig:
                control.publish(payload)
                published = True
        for stale_uuid in set(self.known_lights) - set(current):
            control.publish({"event": "LIGHT_DELETE", "object_uuid": stale_uuid})
            published = True
        self.known_lights = current
        self.last_light_count = len(bpy.data.lights)
        self.last_light_pointers = {d.as_pointer() for d in bpy.data.lights}
        return published

    def sync_non_mesh_objects(
        self, control, uuid_owners, depsgraph, scene, *, full_snapshot: bool = False, dirty_pointers=None
    ) -> bool:
        published = False
        selective = dirty_pointers is not None and not full_snapshot
        rendered_pointers = set(self.known_instances.keys())
        current_meta = {}
        current_matrices = {}
        for obj in scene.objects:
            if obj.type == "LIGHT":
                continue
            if obj.type in MESH_CONVERTIBLE_TYPES and obj.as_pointer() in rendered_pointers:
                continue
            if selective and obj.as_pointer() not in dirty_pointers and (
                obj.data is None or obj.data.as_pointer() not in dirty_pointers
            ):
                continue
            ensure_unique_uuid(obj, uuid_owners)
            if obj.data is not None:
                ensure_unique_uuid(obj.data, uuid_owners)
            payload = collect_scene_object_update(obj, depsgraph)
            obj_uuid = payload["object_uuid"]
            cam_info = payload.get("camera")
            meta_sig = (
                payload["object_type"],
                payload["name"],
                payload["data_uuid"],
                fast_value_signature(cam_info) if cam_info is not None else None,
            )
            mat_sig = tuple(payload["matrix_world"])
            if not selective:
                current_meta[obj_uuid] = meta_sig
                current_matrices[obj_uuid] = mat_sig
            if full_snapshot or self.known_scene_objects.get(obj_uuid) != meta_sig:
                control.publish(payload)
                published = True
            elif self.scene_object_matrices.get(obj_uuid) != mat_sig:
                control.publish(
                    {
                        "event": "OBJECT_TRANSFORM",
                        "object_uuid": obj_uuid,
                        "matrix_world": payload["matrix_world"],
                    }
                )
                published = True
            if selective:
                self.known_scene_objects[obj_uuid] = meta_sig
                self.scene_object_matrices[obj_uuid] = mat_sig
        if selective:
            return published
        for stale_uuid in set(self.known_scene_objects) - set(current_meta):
            if stale_uuid not in self.object_matrices:
                control.publish({"event": "OBJECT_DELETE", "object_uuid": stale_uuid})
                published = True
        self.known_scene_objects = current_meta
        self.scene_object_matrices = current_matrices
        return published

    def poll_modifiers(self, control, uuid_owners, scene, now: float) -> bool:
        if now - self.last_modifiers_poll < 0.15:
            return False
        self.last_modifiers_poll = now
        # Cheap structural fingerprint first; the expensive RNA reflection only runs for the
        # objects whose fingerprint changed, or periodically to catch property edits that do
        # not trigger the depsgraph.
        changed_pointers = self.modifiers_quick_delta(scene)
        if changed_pointers is None:
            self.last_modifiers_deep_poll = now
            return self.sync_modifiers(control, uuid_owners, scene, full_snapshot=False)
        if changed_pointers:
            self.last_modifiers_deep_poll = now
            return self.sync_modifiers(
                control, uuid_owners, scene, full_snapshot=False, dirty_pointers=changed_pointers
            )
        if now - self.last_modifiers_deep_poll >= MODIFIER_DEEP_POLL_INTERVAL:
            self.last_modifiers_deep_poll = now
            return self.sync_modifiers(control, uuid_owners, scene, full_snapshot=False)
        return False

    def sync_images(self, control, uuid_owners, *, full_snapshot: bool = False, dirty_pointers=None) -> bool:
        published = False
        if dirty_pointers is not None and not full_snapshot:
            for image in bpy.data.images:
                if image.as_pointer() not in dirty_pointers:
                    continue
                if getattr(image, "type", "") in {"RENDER_RESULT", "COMPOSITING"}:
                    continue
                ensure_unique_uuid(image, uuid_owners)
                payload = collect_image_update(image)
                img_uuid = payload["image_uuid"]
                sig = self.image_signature(payload)
                if self.known_images.get(img_uuid) != sig:
                    control.publish(payload)
                    published = True
                self.known_images[img_uuid] = sig
            self.last_image_count = len(bpy.data.images)
            self.last_image_pointers = {d.as_pointer() for d in bpy.data.images}
            return published
        current = {}
        for image in bpy.data.images:
            if getattr(image, "type", "") in {"RENDER_RESULT", "COMPOSITING"}:
                continue
            ensure_unique_uuid(image, uuid_owners)
            payload = collect_image_update(image)
            img_uuid = payload["image_uuid"]
            sig = self.image_signature(payload)
            current[img_uuid] = sig
            if full_snapshot or self.known_images.get(img_uuid) != sig:
                control.publish(payload)
                published = True
        for stale_uuid in set(self.known_images) - set(current):
            control.publish({"event": "IMAGE_DELETE", "image_uuid": stale_uuid})
            published = True
        self.known_images = current
        self.last_image_count = len(bpy.data.images)
        self.last_image_pointers = {d.as_pointer() for d in bpy.data.images}
        return published

    def sync_armatures(
        self, control, uuid_owners, depsgraph, scene, *, full_snapshot: bool = False, dirty_pointers=None
    ) -> bool:
        if scene is None:
            return False
        published = False
        if dirty_pointers is not None and not full_snapshot:
            for obj in scene.objects:
                if obj.type != "ARMATURE" or obj.data is None:
                    continue
                if obj.as_pointer() not in dirty_pointers and obj.data.as_pointer() not in dirty_pointers:
                    continue
                ensure_unique_uuid(obj, uuid_owners)
                ensure_unique_uuid(obj.data, uuid_owners)
                payload = collect_armature_update(obj, depsgraph)
                arm_uuid = payload["object_uuid"]
                sig = self.armature_signature(payload)
                if self.known_armatures.get(arm_uuid) != sig:
                    control.publish(payload)
                    published = True
                self.known_armatures[arm_uuid] = sig
            self.last_armature_count = len(bpy.data.armatures)
            self.last_armature_pointers = {d.as_pointer() for d in bpy.data.armatures}
            return published
        current = {}
        for obj in scene.objects:
            if obj.type != "ARMATURE" or obj.data is None:
                continue
            ensure_unique_uuid(obj, uuid_owners)
            ensure_unique_uuid(obj.data, uuid_owners)
            payload = collect_armature_update(obj, depsgraph)
            arm_uuid = payload["object_uuid"]
            sig = self.armature_signature(payload)
            current[arm_uuid] = sig
            if full_snapshot or self.known_armatures.get(arm_uuid) != sig:
                control.publish(payload)
                published = True
        for stale_uuid in set(self.known_armatures) - set(current):
            control.publish({"event": "ARMATURE_DELETE", "object_uuid": stale_uuid})
            published = True
        self.known_armatures = current
        self.last_armature_count = len(bpy.data.armatures)
        self.last_armature_pointers = {d.as_pointer() for d in bpy.data.armatures}
        return published

    def detect_collection_size_changes(self, scene, last_scene_object_count: int) -> None:
        # Compare member pointers as well as len(): deleting one datablock while creating
        # another in the same window keeps len() unchanged and would otherwise never
        # mark dirty_*_full, leaking a ghost datablock on the client.
        material_ptrs = {d.as_pointer() for d in bpy.data.materials}
        if len(bpy.data.materials) != self.last_material_count or (
            self.last_material_pointers is not None and material_ptrs != self.last_material_pointers
        ):
            self.dirty_materials_full = True
        self.last_material_pointers = material_ptrs
        image_ptrs = {d.as_pointer() for d in bpy.data.images}
        if len(bpy.data.images) != self.last_image_count or (
            self.last_image_pointers is not None and image_ptrs != self.last_image_pointers
        ):
            self.dirty_images_full = True
        self.last_image_pointers = image_ptrs
        light_ptrs = {d.as_pointer() for d in bpy.data.lights}
        if len(bpy.data.lights) != self.last_light_count or (
            self.last_light_pointers is not None and light_ptrs != self.last_light_pointers
        ):
            self.dirty_lights_full = True
        self.last_light_pointers = light_ptrs
        armature_ptrs = {d.as_pointer() for d in bpy.data.armatures}
        if len(bpy.data.armatures) != self.last_armature_count or (
            self.last_armature_pointers is not None and armature_ptrs != self.last_armature_pointers
        ):
            self.dirty_armatures_full = True
        self.last_armature_pointers = armature_ptrs
        if len(scene.objects) != last_scene_object_count:
            self.dirty_scene_objects_full = True

    def flush_materials(self, control, uuid_owners, *, include_trees: bool = False) -> bool:
        if not (self.dirty_materials or self.dirty_materials_full):
            return False
        dirty_pointers = self.dirty_materials
        full = self.dirty_materials_full
        self.dirty_materials = set()
        self.dirty_materials_full = False
        if full:
            published = self.sync_materials(control, uuid_owners, full_snapshot=False)
            if include_trees:
                published = self.sync_material_trees(control, uuid_owners, full_snapshot=False) or published
            return published
        published = self.sync_materials(control, uuid_owners, dirty_pointers=dirty_pointers)
        if include_trees:
            published = self.sync_material_trees(control, uuid_owners, dirty_pointers=dirty_pointers) or published
        return published

    def flush_rest(self, control, uuid_owners, depsgraph, scene) -> tuple[bool, object]:
        published = False
        if self.dirty_images or self.dirty_images_full:
            dirty_pointers = self.dirty_images
            full = self.dirty_images_full
            self.dirty_images = set()
            self.dirty_images_full = False
            if full:
                published = self.sync_images(control, uuid_owners, full_snapshot=False) or published
            else:
                published = self.sync_images(control, uuid_owners, dirty_pointers=dirty_pointers) or published
        if self.dirty_lights or self.dirty_lights_full:
            dirty_pointers = self.dirty_lights
            full = self.dirty_lights_full
            self.dirty_lights = set()
            self.dirty_lights_full = False
            depsgraph = depsgraph or bpy.context.evaluated_depsgraph_get()
            if full:
                published = self.sync_lights(control, uuid_owners, depsgraph, scene, full_snapshot=False) or published
            else:
                published = (
                    self.sync_lights(control, uuid_owners, depsgraph, scene, dirty_pointers=dirty_pointers)
                    or published
                )
        if self.dirty_armatures or self.dirty_armatures_full:
            dirty_pointers = self.dirty_armatures
            full = self.dirty_armatures_full
            self.dirty_armatures = set()
            self.dirty_armatures_full = False
            depsgraph = depsgraph or bpy.context.evaluated_depsgraph_get()
            if full:
                published = self.sync_armatures(control, uuid_owners, depsgraph, scene, full_snapshot=False) or published
            else:
                published = (
                    self.sync_armatures(control, uuid_owners, depsgraph, scene, dirty_pointers=dirty_pointers)
                    or published
                )
        if self.dirty_scene_objects or self.dirty_scene_objects_full:
            dirty_pointers = self.dirty_scene_objects
            full = self.dirty_scene_objects_full
            self.dirty_scene_objects = set()
            self.dirty_scene_objects_full = False
            depsgraph = depsgraph or bpy.context.evaluated_depsgraph_get()
            if full:
                published = (
                    self.sync_non_mesh_objects(control, uuid_owners, depsgraph, scene, full_snapshot=False)
                    or published
                )
            else:
                published = (
                    self.sync_non_mesh_objects(
                        control, uuid_owners, depsgraph, scene, dirty_pointers=dirty_pointers
                    )
                    or published
                )
        if self.dirty_modifiers or self.dirty_modifiers_full:
            dirty_pointers = self.dirty_modifiers
            full = self.dirty_modifiers_full
            self.dirty_modifiers = set()
            self.dirty_modifiers_full = False
            if full:
                published = self.sync_modifiers(control, uuid_owners, scene, full_snapshot=False) or published
            else:
                published = (
                    self.sync_modifiers(
                        control, uuid_owners, scene, full_snapshot=False, dirty_pointers=dirty_pointers
                    )
                    or published
                )
        return published, depsgraph

    def record_scene_object(self, obj, obj_uuid: str) -> None:
        payload = collect_scene_object_update(obj)
        cam_info = payload.get("camera")
        self.known_scene_objects[obj_uuid] = (
            payload["object_type"],
            payload["name"],
            payload["data_uuid"],
            fast_value_signature(cam_info) if cam_info is not None else None,
        )
        self.scene_object_matrices[obj_uuid] = tuple(payload["matrix_world"])
