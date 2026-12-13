"""3D Viewport sidebar UI for Live Link settings."""

from __future__ import annotations

import bpy

from .runtime import runtime

SYNC_EDIT_MODE_PROP = "live_link_sync_edit_mode"
SYNC_SCULPT_MODE_PROP = "live_link_sync_sculpt_mode"
SYNC_POSE_MODE_PROP = "live_link_sync_pose_mode"
SYNC_OTHER_MODES_PROP = "live_link_sync_other_modes"

_MODE_PROPS = (
    (
        SYNC_EDIT_MODE_PROP,
        "编辑模式同步",
        "勾选后在编辑模式（Edit Mode）下实时同步网格与视角数据",
    ),
    (
        SYNC_SCULPT_MODE_PROP,
        "雕刻模式同步",
        "勾选后在雕刻模式（Sculpt Mode）下实时同步网格与视角数据",
    ),
    (
        SYNC_POSE_MODE_PROP,
        "姿态模式同步",
        "勾选后在姿态模式（Pose Mode）下实时同步骨骼变形网格与视角数据",
    ),
    (
        SYNC_OTHER_MODES_PROP,
        "其他模式同步",
        "勾选后在权重/顶点/纹理绘制、粒子编辑等其余模式下实时同步数据",
    ),
)


def _sync_runtime_flags_from_wm(wm) -> None:
    if wm is None:
        return
    runtime.set_sync_mode_flags(
        edit=bool(getattr(wm, SYNC_EDIT_MODE_PROP, False)),
        sculpt=bool(getattr(wm, SYNC_SCULPT_MODE_PROP, False)),
        pose=bool(getattr(wm, SYNC_POSE_MODE_PROP, False)),
        other=bool(getattr(wm, SYNC_OTHER_MODES_PROP, False)),
    )


def _on_sync_mode_update(self, _context):
    _sync_runtime_flags_from_wm(self)


class VIEW3D_PT_live_link(bpy.types.Panel):
    bl_idname = "VIEW3D_PT_live_link"
    bl_label = "ADLiveLink"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "ADLiveLink"

    def draw(self, context):
        layout = self.layout
        wm = context.window_manager
        port = runtime.control.port if runtime.control is not None else None
        status_row = layout.row()
        status_row.label(text=f"端口: {port}" if port else "状态: 未启动")
        col = layout.column(align=True)
        for prop_name, label, _desc in _MODE_PROPS:
            col.prop(wm, prop_name, text=label)


def register_ui():
    for prop_name, label, description in _MODE_PROPS:
        setattr(
            bpy.types.WindowManager,
            prop_name,
            bpy.props.BoolProperty(
                name=label,
                description=description,
                default=False,
                update=_on_sync_mode_update,
            ),
        )
    bpy.utils.register_class(VIEW3D_PT_live_link)
    _sync_runtime_flags_from_wm(getattr(bpy.context, "window_manager", None))


def unregister_ui():
    try:
        bpy.utils.unregister_class(VIEW3D_PT_live_link)
    except RuntimeError:
        pass
    for prop_name, _label, _desc in _MODE_PROPS:
        if hasattr(bpy.types.WindowManager, prop_name):
            delattr(bpy.types.WindowManager, prop_name)
