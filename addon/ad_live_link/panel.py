"""3D Viewport sidebar panel showing ADLiveLink status, connected clients, and reconnect action."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import socket
import struct
import sys

import bpy

from .config import CONTROL_HOST
from .runtime import runtime

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TCP_TABLE_OWNER_PID_ALL = 5

_peer_process_cache: dict[tuple[str, int, str, int, float], tuple[int | None, str | None]] = {}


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
            self.report({"INFO"}, f"已请求重连: {label}")
            return {"FINISHED"}
        self.report({"WARNING"}, f"未找到连接: {label}")
        return {"CANCELLED"}


class ADLIVELINK_OT_reconnect(bpy.types.Operator):
    bl_idname = "ad_live_link.reconnect"
    bl_label = "重启服务"
    bl_description = "重启 ADLiveLink 服务并重新建立共享内存与监听端口，通知所有客户端重连"

    def execute(self, _context):
        _peer_process_cache.clear()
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

    def draw(self, _context):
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
        active_keys = {
            (c["peer_ip"], c["peer_port"], c["local_ip"], c["local_port"], c["connected_at"])
            for c in clients
        }
        for stale_key in list(_peer_process_cache.keys()):
            if stale_key not in active_keys:
                _peer_process_cache.pop(stale_key, None)

        clients_box.label(text=f"已连接进程 ({len(clients)})", icon="SYSTEM")
        if not clients:
            clients_box.label(text="暂无已连接的进程", icon="INFO")
        else:
            for info in clients:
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
                btn.client_id = int(info.get("client_id", -1))
                btn.process_name = title
                sub = item.column(align=True)
                if pid is not None:
                    sub.label(text=f"PID: {pid}")
                sub.label(text=f"地址: {info['peer_ip']}:{info['peer_port']}")
                topics = info.get("topics")
                if topics is not None:
                    topics_label = "all" if len(topics) >= 5 else (", ".join(topics) if topics else "none")
                    sub.label(text=f"订阅: {topics_label}")

        layout.separator()
        row = layout.row(align=True)
        row.scale_y = 1.3
        row.operator(ADLIVELINK_OT_reconnect.bl_idname, text="重启服务", icon="FILE_REFRESH")


_CLASSES = (
    ADLIVELINK_OT_reconnect_client,
    ADLIVELINK_OT_reconnect,
    ADLIVELINK_PT_panel,
)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    _peer_process_cache.clear()
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
