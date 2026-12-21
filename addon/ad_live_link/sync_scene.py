"""L2 syncer for scene metadata and world environment (topic: scene_meta)."""

from __future__ import annotations

import json

from .extractor import collect_scene_update, collect_world_update
from .uuid_registry import ensure_unique_uuid


class SceneMetaSyncer:
    """Tracks and publishes SCENE_UPDATE and WORLD_UPDATE / WORLD_CLEARED events."""

    def __init__(self) -> None:
        self.last_world_signature = None
        self.last_scene_info_signature = None
        self.dirty_world = False
        self.dirty_scene_info = False
        self.last_scene_info_poll = 0.0

    def reset(self, *, clear_poll: bool = False) -> None:
        self.last_world_signature = None
        self.last_scene_info_signature = None
        self.dirty_world = False
        self.dirty_scene_info = False
        if clear_poll:
            self.last_scene_info_poll = 0.0

    def mark_all_dirty(self) -> None:
        self.dirty_world = True
        self.dirty_scene_info = True

    def clear_dirty(self) -> None:
        self.dirty_world = False
        self.dirty_scene_info = False

    def has_dirty(self) -> bool:
        return self.dirty_world or self.dirty_scene_info

    @staticmethod
    def world_signature(payload: dict) -> tuple:
        return (
            payload["world_uuid"],
            payload["name"],
            tuple(payload["color"]),
            payload["strength"],
            payload["environment_texture"],
        )

    @staticmethod
    def scene_info_signature(payload: dict) -> tuple:
        custom_props = payload.get("custom_properties") or {}
        custom_json = json.dumps(custom_props, sort_keys=True, separators=(",", ":")) if custom_props else ""
        return (
            payload["scene_uuid"],
            payload["name"],
            payload["fps"],
            payload["fps_base"],
            payload["frame_start"],
            payload["frame_end"],
            payload["frame_step"],
            payload["use_preview_range"],
            payload["frame_preview_start"],
            payload["frame_preview_end"],
            payload["resolution_x"],
            payload["resolution_y"],
            payload["resolution_percentage"],
            payload["pixel_aspect_x"],
            payload["pixel_aspect_y"],
            payload["render_engine"],
            payload["active_camera_uuid"],
            payload["unit_system"],
            payload["unit_scale_length"],
            payload["view_transform"],
            payload["look"],
            payload["exposure"],
            payload["gamma"],
            custom_json,
        )

    def sync_world(self, control, uuid_owners, scene, *, full_snapshot: bool = False) -> bool:
        world = getattr(scene, "world", None)
        if world is None:
            # Publish an explicit clear so clients stop showing the previous environment.
            if self.last_world_signature is not None:
                control.publish({"event": "WORLD_CLEARED"})
                self.last_world_signature = None
                return True
            return False
        ensure_unique_uuid(world, uuid_owners)
        payload = collect_world_update(world)
        sig = self.world_signature(payload)
        if full_snapshot or self.last_world_signature != sig:
            control.publish(payload)
            self.last_world_signature = sig
            return True
        return False

    def sync_scene_info(self, control, uuid_owners, scene, *, full_snapshot: bool = False) -> bool:
        if scene is None:
            return False
        ensure_unique_uuid(scene, uuid_owners)
        payload = collect_scene_update(scene)
        sig = self.scene_info_signature(payload)
        if full_snapshot or self.last_scene_info_signature != sig:
            control.publish(payload)
            self.last_scene_info_signature = sig
            return True
        return False

    def sync_all(self, control, uuid_owners, scene, *, full_snapshot: bool = False) -> bool:
        published = self.sync_scene_info(control, uuid_owners, scene, full_snapshot=full_snapshot)
        published = self.sync_world(control, uuid_owners, scene, full_snapshot=full_snapshot) or published
        self.clear_dirty()
        return published

    def flush_dirty(self, control, uuid_owners, scene) -> bool:
        published = False
        if self.dirty_scene_info:
            self.dirty_scene_info = False
            published = self.sync_scene_info(control, uuid_owners, scene, full_snapshot=False) or published
        if self.dirty_world:
            self.dirty_world = False
            published = self.sync_world(control, uuid_owners, scene, full_snapshot=False) or published
        return published
