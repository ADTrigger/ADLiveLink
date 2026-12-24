"""Local session discovery for running Blender Live Link instances."""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import sys
import tempfile

from .types import SessionInfo

SESSIONS_DIR = Path(tempfile.gettempdir()) / "adev-live-link" / "sessions"
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ctypes.GetLastError() == 5
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == _STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def discover_sessions() -> list[SessionInfo]:
    """Return all currently alive Blender Live Link sessions sorted by start time."""

    if not SESSIONS_DIR.exists():
        return []
    sessions: list[SessionInfo] = []
    for entry in SESSIONS_DIR.glob("*.json"):
        try:
            raw = json.loads(entry.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                continue
            pid = int(raw.get("pid", 0))
            port = int(raw.get("port", 0))
            if pid <= 0 or port <= 0 or not _is_pid_alive(pid):
                continue
            session = SessionInfo(
                pid=pid,
                host=str(raw.get("host") or "127.0.0.1"),
                port=port,
                shared_memory=str(raw.get("shared_memory") or ""),
                blend_file=str(raw.get("blend_file") or ""),
                blend_name=str(raw.get("blend_name") or ""),
                scene_name=str(raw.get("scene_name") or ""),
                started_at=float(raw.get("started_at") or 0.0),
                updated_at=float(raw.get("updated_at") or 0.0),
            )
        except (OSError, ValueError, TypeError):
            continue
        sessions.append(session)
    sessions.sort(key=lambda s: (s.started_at, s.pid))
    return sessions
