"""ADLiveLink bridge add-on for the Blender scene and external applications."""

import bpy

from . import panel
from .app_bus import (
    get_connected_clients,
    list_plugin_descriptors,
    on_client_event,
    publish,
    publish_binary,
    register_plugin_descriptor,
    subscribe,
    unregister_plugin_descriptor,
    unsubscribe,
)
from .config import __addon_name__
from .preferences import ADLiveLinkPreferences
from .runtime import runtime

__all__ = [
    "ADLiveLinkPreferences",
    "bl_info",
    "get_connected_clients",
    "list_plugin_descriptors",
    "on_client_event",
    "publish",
    "publish_binary",
    "register",
    "register_plugin_descriptor",
    "runtime",
    "subscribe",
    "unregister_plugin_descriptor",
    "unsubscribe",
]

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
    bpy.utils.register_class(ADLiveLinkPreferences)
    panel.register()
    # Blender exposes restricted data while importing an add-on during startup.
    # Defer access to bpy.data until the first timer tick.
    bpy.app.timers.register(runtime.start_deferred, first_interval=0.0)
    print(f"{__addon_name__} ADLiveLink started")


def unregister():
    if bpy.app.timers.is_registered(runtime.start_deferred):
        bpy.app.timers.unregister(runtime.start_deferred)
    runtime.stop()
    panel.unregister()
    bpy.utils.unregister_class(ADLiveLinkPreferences)
    print(f"{__addon_name__} ADLiveLink stopped")
