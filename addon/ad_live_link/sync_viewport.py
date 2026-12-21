"""L2 syncer for 3D viewport / active camera state (topic: viewport)."""

from __future__ import annotations

import bpy

from .view_state import collect_view_state_if_changed


class ViewportSyncer:
    """Tracks and publishes VIEW_UPDATE events on change."""

    def __init__(self) -> None:
        self.last_view_signature = None

    def reset(self) -> None:
        self.last_view_signature = None

    def invalidate(self) -> None:
        self.last_view_signature = None

    def publish_if_changed(self, control, *, force: bool = False) -> bool:
        scene = getattr(bpy.context, "scene", None)
        if scene is None:
            return False
        prev_sig = None if force else self.last_view_signature
        signature, state = collect_view_state_if_changed(scene, prev_sig)
        if state is None:
            return False
        control.publish(state)
        self.last_view_signature = signature
        return True
