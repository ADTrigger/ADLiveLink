"""Local session discovery registry for multiple concurrent Blender instances."""

from __future__ import annotations

import atexit
import ctypes
import json
import os
from pathlib import Path
import sys
import tempfile
import time

import bpy

SESSIONS_DIR = Path(tempfile.gettempdir()) / "adev-live-link" / "sessions"
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_registered_atexit = False
_started_at = 0.0


if sys.platform == "win32":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _OpenProcess = _kernel32.OpenProcess
    _OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _OpenProcess.restype = wintypes.HANDLE
    _GetExitCodeProcess = _kernel32.GetExitCodeProcess
    _GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _GetExitCodeProcess.restype = wintypes.BOOL
    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        handle = _OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            # Error 5 (ACCESS_DENIED) means process exists but belongs to another privilege level.
            return ctypes.get_last_error() == 5
        try:
            exit_code = wintypes.DWORD()
            if _GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == _STILL_ACTIVE
            return False
        finally:
            _CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _session_path(pid: int | None = None) -> Path:
    return SESSIONS_DIR / f"{pid or os.getpid()}.json"


def prune_stale_sessions() -> None:
    if not SESSIONS_DIR.exists():
        return
    for entry in SESSIONS_DIR.glob("*.json"):
        try:
            pid = int(entry.stem)
        except ValueError:
            continue
        if not _is_pid_alive(pid):
            try:
                entry.unlink()
            except OSError:
                pass


def write_session(host: str, port: int, shared_memory: str, scene=None) -> Path | None:
    """Register or update the current Blender process in the local sessions directory."""

    global _registered_atexit, _started_at
    if not port or not shared_memory:
        return None
    try:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

    prune_stale_sessions()

    now = time.time()
    if _started_at <= 0.0:
        _started_at = now
    filepath = getattr(bpy.data, "filepath", "") or ""
    blend_name = Path(filepath).name if filepath else "Untitled.blend"
    active_scene = scene or getattr(bpy.context, "scene", None)
    scene_name = getattr(active_scene, "name", "") if active_scene is not None else ""

    payload = {
        "pid": os.getpid(),
        "host": host,
        "port": int(port),
        "shared_memory": shared_memory,
        "blend_file": filepath,
        "blend_name": blend_name,
        "scene_name": scene_name,
        "started_at": _started_at,
        "updated_at": now,
    }
    target = _session_path()
    tmp = target.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return None

    if not _registered_atexit:
        atexit.register(remove_session)
        _registered_atexit = True
    return target


def remove_session(pid: int | None = None) -> None:
    global _registered_atexit, _started_at
    if pid is None or pid == os.getpid():
        _started_at = 0.0
        if _registered_atexit:
            atexit.unregister(remove_session)
            _registered_atexit = False
    path = _session_path(pid)
    try:
        path.unlink()
    except OSError:
        pass
