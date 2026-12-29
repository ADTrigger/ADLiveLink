"""3D Viewport sidebar panel showing ADLiveLink status, connected clients, and reconnect action."""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import socket
import struct
import sys
import time

import bpy

from . import app_bus
from .config import CONTROL_HOST
from .runtime import runtime
from .transport import ALL_TOPICS

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TCP_TABLE_OWNER_PID_ALL = 5

_peer_process_cache: dict[tuple[str, int, str, int, float], tuple[int | None, str | None]] = {}
_local_describe_cache: dict[str, dict] = {}

_DESCRIBE_SCOPE_ITEMS = (
    ("summary", "Summary", "仅获取能力摘要、Tools/Resources 列表与 Conventions"),
    ("full", "Full", "包含完整节点、Socket 维度与预设目录"),
    ("text", "Text", "格式化为人类可读的 --help 文本"),
)


def _format_clipboard_text(payload, scope: str) -> str:
    if isinstance(payload, dict) and scope == "text" and isinstance(payload.get("text"), str):
        return payload["text"]
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _format_hhmmss(ts: float | None) -> str:
    if not ts:
        return ""
    return time.strftime("%H:%M:%S", time.localtime(ts))


def _format_topics_label(topics) -> str:
    if ALL_TOPICS.issubset(topics):
        return "all"
    return ", ".join(topics) if topics else "none"


def _get_process_name(pid: int) -> str | None:
    if sys.platform != "win32" or pid <= 0:
        return None
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        buf_len = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return Path(buf.value).name
        return None
    finally:
        kernel32.CloseHandle(handle)


def _resolve_win32_peer_pid(peer_ip: str, peer_port: int, local_ip: str, local_port: int) -> int | None:
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    try:
        peer_addr_num = struct.unpack("=I", socket.inet_aton(peer_ip))[0]
        local_addr_num = struct.unpack("=I", socket.inet_aton(local_ip))[0]
    except OSError:
        return None

    class _MibTcpRowOwnerPid(ctypes.Structure):
        _fields_ = [
            ("dwState", wintypes.DWORD),
            ("dwLocalAddr", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("dwRemoteAddr", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    try:
        iphlpapi = ctypes.windll.iphlpapi
    except (AttributeError, OSError):
        return None

    size = wintypes.DWORD(0)
    iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, socket.AF_INET, _TCP_TABLE_OWNER_PID_ALL, 0)
    if size.value == 0:
        return None

    buf = ctypes.create_string_buffer(size.value)
    ret = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, socket.AF_INET, _TCP_TABLE_OWNER_PID_ALL, 0)
    if ret != 0:
        return None

    num_entries = struct.unpack_from("<I", buf, 0)[0]
    row_size = ctypes.sizeof(_MibTcpRowOwnerPid)
    offset = 4
    for _ in range(num_entries):
        if offset + row_size > size.value:
            break
        row = _MibTcpRowOwnerPid.from_buffer_copy(buf, offset)
        offset += row_size
        row_local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
        row_remote_port = socket.ntohs(row.dwRemotePort & 0xFFFF)
        if (
            row.dwLocalAddr == peer_addr_num
            and row_local_port == peer_port
            and row.dwRemoteAddr == local_addr_num
            and row_remote_port == local_port
        ):
            return int(row.dwOwningPid)
    return None


def _get_peer_process_info(info: dict) -> tuple[int | None, str | None]:
    key = (
        info["peer_ip"],
        info["peer_port"],
        info["local_ip"],
        info["local_port"],
        info["connected_at"],
    )
    cached = _peer_process_cache.get(key)
    if cached is not None:
        return cached
    pid = _resolve_win32_peer_pid(info["peer_ip"], info["peer_port"], info["local_ip"], info["local_port"])
    name = _get_process_name(pid) if pid is not None else None
    result = (pid, name)
    _peer_process_cache[key] = result
    return result


class ADLIVELINK_OT_reconnect_client(bpy.types.Operator):
    bl_idname = "ad_live_link.reconnect_client"
    bl_label = "重连"
    bl_description = "断开该进程连接以触发其重新连接"

    client_id: bpy.props.IntProperty(name="Client ID", default=-1)
    process_name: bpy.props.StringProperty(name="Process Name", default="")

    def execute(self, _context):
        control = runtime.control
        if control is None or self.client_id < 0:
            self.report({"WARNING"}, "该进程连接已不存在")
            return {"CANCELLED"}
        label = self.process_name or f"连接 #{self.client_id}"
        if control.disconnect_client(self.client_id):
            app_bus.clear_remote_describe_cache(self.client_id)
            self.report({"INFO"}, f"已请求重连: {label}")
            return {"FINISHED"}
        self.report({"WARNING"}, f"未找到连接: {label}")
        return {"CANCELLED"}


class ADLIVELINK_OT_request_client_describe(bpy.types.Operator):
    bl_idname = "ad_live_link.request_client_describe"
    bl_label = "请求 Describe"
    bl_description = "向该进程发送在线 sys.describe 能力自检请求"

    client_id: bpy.props.IntProperty(name="Client ID", default=-1)
    process_name: bpy.props.StringProperty(name="Process Name", default="")

    def execute(self, context):
        if self.client_id < 0:
            self.report({"WARNING"}, "该进程连接已不存在")
            return {"CANCELLED"}
        scope = getattr(context.window_manager, "adll_describe_scope", "summary")
        req_id = app_bus.request_client_describe(self.client_id, scope=scope)
        label = self.process_name or f"连接 #{self.client_id}"
        if req_id is None:
            self.report({"WARNING"}, f"发送 Describe 失败: {label}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"已向 {label} 发送 Describe ({scope})")
        return {"FINISHED"}


class ADLIVELINK_OT_copy_client_describe(bpy.types.Operator):
    bl_idname = "ad_live_link.copy_client_describe"
    bl_label = "复制 Describe"
    bl_description = "将该进程最近收到的 Describe 结果复制到剪贴板"

    client_id: bpy.props.IntProperty(name="Client ID", default=-1)
    process_name: bpy.props.StringProperty(name="Process Name", default="")

    def execute(self, context):
        state = app_bus.get_client_describe_state(self.client_id)
        if not state or state.get("payload") is None:
            self.report({"WARNING"}, "尚未收到该进程的 Describe 回包")
            return {"CANCELLED"}
        text = _format_clipboard_text(state["payload"], state.get("scope", "summary"))
        context.window_manager.clipboard = text
        label = self.process_name or f"连接 #{self.client_id}"
        self.report({"INFO"}, f"已复制 {label} 的 Describe ({len(text)} 字符)")
        return {"FINISHED"}


class ADLIVELINK_OT_request_plugin_describe(bpy.types.Operator):
    bl_idname = "ad_live_link.request_plugin_describe"
    bl_label = "请求 Describe"
    bl_description = "拉取该本地插件的在线 sys.describe 能力清单"

    plugin_id: bpy.props.StringProperty(name="Plugin ID", default="")

    def execute(self, context):
        pid = self.plugin_id.strip()
        if not pid:
            return {"CANCELLED"}
        scope = getattr(context.window_manager, "adll_describe_scope", "summary")
        doc = app_bus.describe_plugin(pid, scope=scope)
        _local_describe_cache[pid] = {
            "scope": scope,
            "payload": doc,
            "updated_at": time.time(),
        }
        if not doc.get("ok", False):
            err = doc.get("error") or {}
            self.report({"WARNING"}, f"{pid} Describe 失败: {err.get('message', 'unknown')}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"已获取 {pid} 的 Describe ({scope})")
        return {"FINISHED"}


class ADLIVELINK_OT_copy_plugin_describe(bpy.types.Operator):
    bl_idname = "ad_live_link.copy_plugin_describe"
    bl_label = "复制 Describe"
    bl_description = "将该本地插件最近获取的 Describe 结果复制到剪贴板"

    plugin_id: bpy.props.StringProperty(name="Plugin ID", default="")

    def execute(self, context):
        pid = self.plugin_id.strip()
        state = _local_describe_cache.get(pid)
        if not state or state.get("payload") is None:
            self.report({"WARNING"}, f"请先请求 {pid} 的 Describe")
            return {"CANCELLED"}
        text = _format_clipboard_text(state["payload"], state.get("scope", "summary"))
        context.window_manager.clipboard = text
        self.report({"INFO"}, f"已复制 {pid} 的 Describe ({len(text)} 字符)")
        return {"FINISHED"}


class ADLIVELINK_OT_reconnect(bpy.types.Operator):
    bl_idname = "ad_live_link.reconnect"
    bl_label = "重启服务"
    bl_description = "重启 ADLiveLink 服务并重新建立共享内存与监听端口，通知所有客户端重连"

    def execute(self, _context):
        _peer_process_cache.clear()
        app_bus.clear_remote_describe_cache()
        try:
            runtime.restart()
        except Exception as exc:
            self.report({"ERROR"}, f"ADLiveLink 重连失败: {exc}")
            return {"CANCELLED"}
        port = runtime.control.port if runtime.control is not None else None
        self.report({"INFO"}, f"ADLiveLink 已重启 (端口 {port})")
        return {"FINISHED"}


class ADLIVELINK_PT_panel(bpy.types.Panel):
    bl_idname = "ADLIVELINK_PT_panel"
    bl_label = "ADLL"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "ADLL"

    def draw(self, context):
        layout = self.layout
        control = runtime.control
        is_running = bool(runtime._registered and control is not None and control.port)

        status_box = layout.box()
        row = status_box.row(align=True)
        if is_running:
            row.label(text="服务状态: 运行中", icon="LINKED")
        else:
            row.label(text="服务状态: 未启动", icon="UNLINKED")

        col = status_box.column(align=True)
        col.label(text=f"Blender PID: {os.getpid()}")
        if is_running:
            col.label(text=f"监听地址: {CONTROL_HOST}:{control.port}")
            if runtime.ring is not None:
                size_mb = runtime.ring.total_size // (1024 * 1024)
                col.label(text=f"共享内存: {size_mb} MB")

        clients_box = layout.box()
        clients = control.get_clients_snapshot() if is_running else []
        local_plugins = app_bus.list_plugin_descriptors()
        active_keys = {
            (c["peer_ip"], c["peer_port"], c["local_ip"], c["local_port"], c["connected_at"])
            for c in clients
        }
        for stale_key in list(_peer_process_cache.keys()):
            if stale_key not in active_keys:
                _peer_process_cache.pop(stale_key, None)

        clients_box.label(text=f"已连接进程 ({len(clients)})", icon="SYSTEM")
        if clients or local_plugins:
            scope_row = clients_box.row(align=True)
            scope_row.prop(context.window_manager, "adll_describe_scope", expand=True)

        if not clients:
            clients_box.label(text="暂无已连接的进程", icon="INFO")
        else:
            for info in clients:
                cid = int(info.get("client_id", -1))
                pid, name = _get_peer_process_info(info)
                title = name if name else "未知进程"
                item = clients_box.box()
                header = item.row(align=True)
                header.label(text=title, icon="WINDOW")
                btn = header.operator(
                    ADLIVELINK_OT_reconnect_client.bl_idname,
                    text="重连",
                    icon="FILE_REFRESH",
                )
                btn.client_id = cid
                btn.process_name = title
                sub = item.column(align=True)
                if pid is not None:
                    sub.label(text=f"PID: {pid}")
                sub.label(text=f"地址: {info['peer_ip']}:{info['peer_port']}")
                topics = info.get("topics")
                if topics is not None:
                    topics_label = _format_topics_label(topics)
                    sub.label(text=f"订阅: {topics_label}")

                desc_state = app_bus.get_client_describe_state(cid)
                has_payload = bool(desc_state and desc_state.get("payload") is not None)
                act_row = item.row(align=True)
                req_op = act_row.operator(
                    ADLIVELINK_OT_request_client_describe.bl_idname,
                    text="自检",
                    icon="INFO",
                )
                req_op.client_id = cid
                req_op.process_name = title

                copy_col = act_row.row(align=True)
                copy_col.enabled = has_payload
                copy_op = copy_col.operator(
                    ADLIVELINK_OT_copy_client_describe.bl_idname,
                    text="复制",
                    icon="COPYDOWN",
                )
                copy_op.client_id = cid
                copy_op.process_name = title

                if desc_state:
                    ts = _format_hhmmss(desc_state.get("updated_at"))
                    if desc_state.get("status") == "pending":
                        item.label(text=f"Describe: 等待回包... ({ts})", icon="TIME")
                    elif has_payload:
                        item.label(text=f"Describe: 已收到 ({ts})", icon="CHECKMARK")

        if local_plugins:
            plugins_box = layout.box()
            plugins_box.label(text=f"已注册插件 ({len(local_plugins)})", icon="PLUGIN")
            for pid in local_plugins:
                p_item = plugins_box.box()
                p_item.label(text=pid, icon="SCRIPTPLUGINS")
                p_state = _local_describe_cache.get(pid)
                p_has_payload = bool(p_state and p_state.get("payload") is not None)

                p_row = p_item.row(align=True)
                p_req = p_row.operator(
                    ADLIVELINK_OT_request_plugin_describe.bl_idname,
                    text="自检",
                    icon="INFO",
                )
                p_req.plugin_id = pid

                p_copy_wrap = p_row.row(align=True)
                p_copy_wrap.enabled = p_has_payload
                p_copy = p_copy_wrap.operator(
                    ADLIVELINK_OT_copy_plugin_describe.bl_idname,
                    text="复制",
                    icon="COPYDOWN",
                )
                p_copy.plugin_id = pid

                if p_has_payload:
                    ts = _format_hhmmss(p_state.get("updated_at"))
                    p_info = p_state["payload"].get("plugin") if isinstance(p_state["payload"], dict) else None
                    mhash = p_info.get("manifest_hash", "") if isinstance(p_info, dict) else ""
                    suffix = f" · {mhash}" if mhash else ""
                    p_item.label(text=f"Describe: 已就绪 ({ts}){suffix}", icon="CHECKMARK")

        layout.separator()
        row = layout.row(align=True)
        row.scale_y = 1.3
        row.operator(ADLIVELINK_OT_reconnect.bl_idname, text="重启服务", icon="FILE_REFRESH")


_CLASSES = (
    ADLIVELINK_OT_reconnect_client,
    ADLIVELINK_OT_request_client_describe,
    ADLIVELINK_OT_copy_client_describe,
    ADLIVELINK_OT_request_plugin_describe,
    ADLIVELINK_OT_copy_plugin_describe,
    ADLIVELINK_OT_reconnect,
    ADLIVELINK_PT_panel,
)


def register():
    bpy.types.WindowManager.adll_describe_scope = bpy.props.EnumProperty(
        name="Describe 范围",
        description="选择请求 sys.describe 时返回的数据粒度",
        items=_DESCRIBE_SCOPE_ITEMS,
        default="summary",
    )
    for cls in _CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    _peer_process_cache.clear()
    _local_describe_cache.clear()
    app_bus.clear_remote_describe_cache()
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
    if hasattr(bpy.types.WindowManager, "adll_describe_scope"):
        del bpy.types.WindowManager.adll_describe_scope
