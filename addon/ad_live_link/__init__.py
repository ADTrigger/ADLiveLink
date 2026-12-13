"""ADLiveLink bridge add-on for the Blender scene and external applications."""

import bpy

from .config import __addon_name__
from .runtime import runtime
from .ui import register_ui, unregister_ui

bl_info = {
    "name": "ADLiveLink",
    "author": "ADEV",
    "blender": (5, 3, 0),
    "version": (2, 0, 0),
    "description": "Streams Blender scene changes to ADLiveLink clients.",
    "support": "COMMUNITY",
    "category": "System",
}


def register():
    register_ui()
    # Blender exposes restricted data while importing an add-on during startup.
    # Defer access to bpy.data until the first timer tick.
    bpy.app.timers.register(runtime.start_deferred, first_interval=0.0)
    print(f"{__addon_name__} ADLiveLink started")


def unregister():
    if bpy.app.timers.is_registered(runtime.start_deferred):
        bpy.app.timers.unregister(runtime.start_deferred)
    runtime.stop()
    unregister_ui()
    print(f"{__addon_name__} ADLiveLink stopped")
