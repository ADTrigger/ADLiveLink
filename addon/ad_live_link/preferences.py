"""ADLiveLink add-on preferences."""

import bpy

from .config import (
    SHARED_MEMORY_DEFAULT_MB,
    SHARED_MEMORY_MAX_MB,
    SHARED_MEMORY_MIN_MB,
    __addon_name__,
)


class ADLiveLinkPreferences(bpy.types.AddonPreferences):
    bl_idname = __addon_name__

    allow_exec_python: bpy.props.BoolProperty(
        name="允许远程执行脚本",
        description="允许本地 ADLiveLink 客户端在 Blender 内运行任意 Python 脚本（仅在信任环境开启）",
        default=False,
    )

    shared_memory_mb: bpy.props.IntProperty(
        name="共享内存缓存 (MB)",
        description="Live Link 会话使用的共享内存大小，修改后需重启会话（停止并重新启动）才生效",
        default=SHARED_MEMORY_DEFAULT_MB,
        min=SHARED_MEMORY_MIN_MB,
        max=SHARED_MEMORY_MAX_MB,
    )

    def draw(self, _context):
        self.layout.prop(self, "allow_exec_python")
        self.layout.prop(self, "shared_memory_mb")


def allow_exec_python() -> bool:
    preferences = getattr(bpy.context, "preferences", None)
    addon = preferences.addons.get(__addon_name__) if preferences else None
    return bool(addon and getattr(addon.preferences, "allow_exec_python", False))


def shared_memory_total_size() -> int:
    """Ring buffer size for the next session, clamped to the supported range."""

    preferences = getattr(bpy.context, "preferences", None)
    addon = preferences.addons.get(__addon_name__) if preferences else None
    megabytes = getattr(addon.preferences, "shared_memory_mb", SHARED_MEMORY_DEFAULT_MB) if addon else SHARED_MEMORY_DEFAULT_MB
    megabytes = max(SHARED_MEMORY_MIN_MB, min(SHARED_MEMORY_MAX_MB, int(megabytes)))
    return megabytes * 1024 * 1024
