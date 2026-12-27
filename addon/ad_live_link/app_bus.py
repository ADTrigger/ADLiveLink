"""In-process Pub/Sub bus for transient APP_MESSAGE events between ADLiveLink and peer Blender add-ons."""

from __future__ import annotations

import json
import threading
import time
import traceback
import uuid
from typing import Any, Callable

# Payloads at or above this size (UTF-8 JSON bytes) travel through the shared-memory ring buffer
# instead of being inlined directly into the JSONL control line.
LARGE_APP_MESSAGE_THRESHOLD = 256 * 1024

_lock = threading.RLock()
_exact_subscribers: dict[str, list[Callable[[Any, int], Any]]] = {}
_prefix_subscribers: dict[str, list[Callable[[Any, int], Any]]] = {}
_client_event_subscribers: list[Callable[[str, int], None]] = []
_control = None


def attach_runtime(control) -> None:
    """Bind the active ControlChannel instance used by publish() and get_connected_clients()."""
    global _control
    with _lock:
        _control = control


def detach_runtime(control=None) -> None:
    """Unbind the active ControlChannel instance."""
    global _control
    with _lock:
        if control is None or _control is control:
            _control = None


def _is_prefix_wildcard(channel: str) -> bool:
    return channel.endswith(".*") and len(channel) > 2


def subscribe(channel: str, callback: Callable[[Any, int], Any]) -> Callable[[], None]:
    """Subscribe a main-thread callback to an exact channel or a single-level prefix wildcard (e.g. 'adev.*').

    Re-registering the same (channel, callback) pair is idempotent (deduplicated).
    Returns an unsubscribe callable.
    """
    if not isinstance(channel, str) or not channel:
        raise ValueError("channel must be a non-empty string")
    if not callable(callback):
        raise TypeError("callback must be callable")
    with _lock:
        if _is_prefix_wildcard(channel):
            prefix = channel[:-1]  # keep trailing dot, e.g. "adev."
            bucket = _prefix_subscribers.setdefault(prefix, [])
        else:
            bucket = _exact_subscribers.setdefault(channel, [])
        if callback not in bucket:
            bucket.append(callback)

    def _unsub() -> None:
        unsubscribe(channel, callback)

    return _unsub


def unsubscribe(channel: str, callback: Callable[[Any, int], Any]) -> None:
    """Remove a previously registered channel callback (no-op if not present)."""
    if not isinstance(channel, str) or not channel:
        return
    with _lock:
        if _is_prefix_wildcard(channel):
            prefix = channel[:-1]
            bucket = _prefix_subscribers.get(prefix)
            if bucket is not None:
                try:
                    bucket.remove(callback)
                except ValueError:
                    pass
                if not bucket:
                    _prefix_subscribers.pop(prefix, None)
        else:
            bucket = _exact_subscribers.get(channel)
            if bucket is not None:
                try:
                    bucket.remove(callback)
                except ValueError:
                    pass
                if not bucket:
                    _exact_subscribers.pop(channel, None)


def on_client_event(callback: Callable[[str, int], None]) -> Callable[[], None]:
    """Subscribe to client lifecycle events: callback(event, client_id) where event is 'connected' or 'disconnected'.

    Re-registering the same callback is idempotent. Returns an unsubscribe callable.
    """
    if not callable(callback):
        raise TypeError("callback must be callable")
    with _lock:
        if callback not in _client_event_subscribers:
            _client_event_subscribers.append(callback)

    def _unsub() -> None:
        off_client_event(callback)

    return _unsub


def off_client_event(callback: Callable[[str, int], None]) -> None:
    """Remove a previously registered client lifecycle callback."""
    with _lock:
        try:
            _client_event_subscribers.remove(callback)
        except ValueError:
            pass


def get_connected_clients() -> list[int]:
    """Return sorted client_ids of currently connected external clients."""
    with _lock:
        control = _control
    if control is None:
        return []
    return control.get_client_ids()


def _match_subscribers(channel: str) -> list[Callable[[Any, int], Any]]:
    matched: list[Callable[[Any, int], Any]] = []
    seen: set[int] = set()
    with _lock:
        for cb in _exact_subscribers.get(channel, ()):
            cb_id = id(cb)
            if cb_id not in seen:
                seen.add(cb_id)
                matched.append(cb)
        for prefix, callbacks in _prefix_subscribers.items():
            if channel.startswith(prefix):
                suffix = channel[len(prefix):]
                if suffix and "." not in suffix:
                    for cb in callbacks:
                        cb_id = id(cb)
                        if cb_id not in seen:
                            seen.add(cb_id)
                            matched.append(cb)
    return matched


def dispatch(channel: str, payload: Any, client_id: int) -> tuple[bool, str, Any]:
    """Deliver an incoming APP_MESSAGE to all matching subscribers on the Blender main thread.

    Returns (ok, error, result).
    """
    subscribers = _match_subscribers(channel)
    if not subscribers:
        return False, f"no subscriber for channel '{channel}'", None

    result: Any = None
    has_result = False
    errors: list[str] = []
    for cb in subscribers:
        try:
            ret = cb(payload, client_id)
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            errors.append(err_msg)
            print(f"[ADLiveLink app_bus] Error in subscriber for channel '{channel}': {err_msg}")
            traceback.print_exc()
            continue
        if ret is not None and not has_result:
            try:
                json.dumps(ret, allow_nan=False)
            except (TypeError, ValueError) as exc:
                err_msg = f"non-JSON-serializable result: {exc}"
                errors.append(err_msg)
                print(f"[ADLiveLink app_bus] {err_msg} for channel '{channel}'")
            else:
                result = ret
                has_result = True

    if errors:
        return False, "; ".join(errors), result
    return True, "", result


def dispatch_client_event(event: str, client_id: int) -> None:
    """Deliver a client lifecycle event ('connected' / 'disconnected') to registered listeners."""
    if event == "disconnected":
        clear_remote_describe_cache(client_id)
    with _lock:
        callbacks = list(_client_event_subscribers)
    for cb in callbacks:
        try:
            cb(event, client_id)
        except Exception as exc:
            print(f"[ADLiveLink app_bus] Error in client event listener ({event}, client={client_id}): {exc}")
            traceback.print_exc()


def publish(
    channel: str,
    payload: Any,
    *,
    client_id: int | None = None,
    coalesce_key: str | None = None,
) -> int:
    """Send a transient APP_MESSAGE from Blender to one or all connected external clients.

    ``coalesce_key`` applies to broadcast sends (``client_id=None``).
    Returns the number of clients targeted (0 if not running or no matching connected client).
    """
    if not isinstance(channel, str) or not channel:
        raise ValueError("channel must be a non-empty string")
    with _lock:
        control = _control
    if control is None:
        return 0

    raw_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    use_shm = len(raw_bytes) >= LARGE_APP_MESSAGE_THRESHOLD
    message: dict[str, Any] = {
        "event": "APP_MESSAGE",
        "channel": channel,
    }

    if client_id is not None:
        if use_shm:
            return 1 if control.send_to_client(int(client_id), message, payload=raw_bytes) else 0
        message["payload"] = payload
        return 1 if control.send_to_client(int(client_id), message) else 0

    client_ids = control.get_client_ids(topic="app_message")
    if not client_ids:
        return 0

    full_coalesce_key = ("APP_MESSAGE", channel, coalesce_key) if coalesce_key is not None else None
    if use_shm:
        control.broadcast(message, payload=raw_bytes, coalesce_key=full_coalesce_key)
    else:
        message["payload"] = payload
        control.broadcast(message, coalesce_key=full_coalesce_key)
    return len(client_ids)


def publish_binary(
    channel: str,
    raw_bytes: bytes | bytearray | memoryview,
    *,
    client_id: int | None = None,
    coalesce_key: str | None = None,
) -> int:
    """Send a raw binary transient APP_MESSAGE directly through the SHM ring buffer (zero JSON encoding)."""
    if not isinstance(channel, str) or not channel:
        raise ValueError("channel must be a non-empty string")
    with _lock:
        control = _control
    if control is None:
        return 0

    data = raw_bytes if isinstance(raw_bytes, (bytes, bytearray)) else bytes(raw_bytes)
    message: dict[str, Any] = {
        "event": "APP_MESSAGE",
        "channel": channel,
    }
    if client_id is not None:
        return 1 if control.send_to_client(int(client_id), message, payload=data) else 0

    client_ids = control.get_client_ids(topic="app_message")
    if not client_ids:
        return 0
    full_coalesce_key = ("APP_MESSAGE", channel, coalesce_key) if coalesce_key is not None else None
    control.broadcast(message, payload=data, coalesce_key=full_coalesce_key)
    return len(client_ids)


# ---------------------------------------------------------------------------
# Capability Introspection (`sys.describe`) — Online-Only Plugin Registry
# ---------------------------------------------------------------------------

CAPABILITY_SCHEMA_VERSION = 1
_plugin_descriptors: dict[str, Callable[..., dict[str, Any]]] = {}


def _invoke_descriptor(describe_fn: Callable[..., dict[str, Any]], scope: str, request_id: str | None) -> dict[str, Any]:
    try:
        return describe_fn(scope=scope, request_id=request_id)
    except TypeError:
        try:
            return describe_fn(scope)
        except TypeError:
            return describe_fn()


def _format_descriptor_text(entries: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for entry in entries:
        plugin = entry.get("plugin") if isinstance(entry.get("plugin"), dict) else {}
        pid = plugin.get("id", "unknown")
        ver = plugin.get("version", "")
        name = plugin.get("name", pid)
        mhash = plugin.get("manifest_hash", "")
        lines.append(f"[{pid}] {name} {ver}".strip() + (f" ({mhash})" if mhash else ""))
        tools = entry.get("tools") or []
        if tools:
            lines.append("  Tools:")
            for t in tools:
                if isinstance(t, dict):
                    ro = " [read-only]" if t.get("read_only") else ""
                    lines.append(f"    - {t.get('name', '?')}{ro}: {t.get('description', '')}")
        resources = entry.get("resources") or []
        if resources:
            lines.append("  Resources:")
            for r in resources:
                if isinstance(r, dict):
                    vol = " [volatile]" if r.get("volatile") else ""
                    lines.append(f"    - {r.get('uri', '?')}{vol}: {r.get('description', '')}")
        conventions = entry.get("conventions") or []
        if conventions:
            lines.append("  Conventions:")
            for c in conventions:
                lines.append(f"    * {c}")
        lines.append("")
    return "\n".join(lines).rstrip()


def _on_sys_describe(payload: Any, _client_id: int) -> dict[str, Any]:
    req = payload if isinstance(payload, dict) else {}
    target = str(req.get("target") or "*").strip() or "*"
    scope = str(req.get("scope") or "summary").strip().lower()
    if scope not in {"summary", "full", "text"}:
        scope = "summary"
    request_id = req.get("request_id")

    with _lock:
        snapshot = dict(_plugin_descriptors)

    if target != "*":
        fn = snapshot.get(target)
        if fn is None:
            return {
                "schema_version": CAPABILITY_SCHEMA_VERSION,
                "request_id": request_id,
                "ok": False,
                "error": {
                    "code": "NOT_FOUND",
                    "message": f"Plugin descriptor '{target}' is not registered",
                    "retryable": False,
                },
            }
        try:
            doc = _invoke_descriptor(fn, scope, request_id)
        except Exception as exc:
            return {
                "schema_version": CAPABILITY_SCHEMA_VERSION,
                "request_id": request_id,
                "ok": False,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": f"{type(exc).__name__}: {exc}",
                    "retryable": False,
                },
            }
        if not isinstance(doc, dict):
            return {
                "schema_version": CAPABILITY_SCHEMA_VERSION,
                "request_id": request_id,
                "ok": False,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": f"Plugin descriptor '{target}' returned non-dict payload",
                    "retryable": False,
                },
            }
        out = dict(doc)
        out.setdefault("schema_version", CAPABILITY_SCHEMA_VERSION)
        if request_id is not None:
            out.setdefault("request_id", request_id)
        out.setdefault("ok", True)
        if scope == "text" and "text" not in out:
            out["text"] = _format_descriptor_text([out])
        return out

    plugins: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for pid in sorted(snapshot.keys()):
        try:
            doc = _invoke_descriptor(snapshot[pid], scope, request_id)
            if isinstance(doc, dict):
                plugins.append(doc)
            else:
                errors.append({"plugin_id": pid, "code": "INTERNAL_ERROR", "message": "non-dict descriptor"})
        except Exception as exc:
            errors.append({"plugin_id": pid, "code": "INTERNAL_ERROR", "message": f"{type(exc).__name__}: {exc}"})

    resp: dict[str, Any] = {
        "schema_version": CAPABILITY_SCHEMA_VERSION,
        "request_id": request_id,
        "ok": True,
        "plugins": plugins,
    }
    if errors:
        resp["errors"] = errors
    if scope == "text":
        resp["text"] = _format_descriptor_text(plugins)
    return resp


def register_plugin_descriptor(
    plugin_id: str,
    describe_fn: Callable[..., dict[str, Any]],
) -> Callable[[], None]:
    """Register an online capability descriptor exposed via `sys.describe`.

    Returns an idempotent unregister callable.
    """
    if not isinstance(plugin_id, str) or not plugin_id.strip():
        raise ValueError("plugin_id must be a non-empty string")
    if not callable(describe_fn):
        raise TypeError("describe_fn must be callable")
    pid = plugin_id.strip()
    with _lock:
        _plugin_descriptors[pid] = describe_fn
    subscribe("sys.describe", _on_sys_describe)

    def _unreg() -> None:
        unregister_plugin_descriptor(pid, describe_fn)

    return _unreg


def unregister_plugin_descriptor(
    plugin_id: str,
    describe_fn: Callable[..., dict[str, Any]] | None = None,
) -> None:
    """Remove a previously registered plugin capability descriptor."""
    if not isinstance(plugin_id, str) or not plugin_id.strip():
        return
    pid = plugin_id.strip()
    with _lock:
        cur = _plugin_descriptors.get(pid)
        if cur is None:
            return
        if describe_fn is not None and cur is not describe_fn:
            return
        _plugin_descriptors.pop(pid, None)
        empty = not _plugin_descriptors
    if empty:
        unsubscribe("sys.describe", _on_sys_describe)


def list_plugin_descriptors() -> list[str]:
    """Return sorted plugin_ids currently registered for `sys.describe`."""
    with _lock:
        return sorted(_plugin_descriptors.keys())


def describe_plugin(plugin_id: str, scope: str = "summary") -> dict[str, Any]:
    """Synchronously invoke a locally registered plugin descriptor by plugin_id."""
    return _on_sys_describe({"target": plugin_id, "scope": scope}, -1)


_remote_describe_cache: dict[int, dict[str, Any]] = {}


def _tag_view3d_redraw() -> None:
    try:
        import bpy

        wm = getattr(bpy.context, "window_manager", None)
        if wm is None:
            return
        for win in wm.windows:
            scr = getattr(win, "screen", None)
            if scr is None:
                continue
            for area in scr.areas:
                if area.type == "VIEW_3D":
                    area.tag_redraw()
    except Exception:
        pass


def _on_sys_describe_reply(payload: Any, client_id: int) -> None:
    if not isinstance(client_id, int) or client_id < 0:
        return
    req_id = payload.get("request_id") if isinstance(payload, dict) else None
    with _lock:
        prev = _remote_describe_cache.get(client_id) or {}
        _remote_describe_cache[client_id] = {
            "status": "ready",
            "request_id": req_id or prev.get("request_id"),
            "scope": prev.get("scope", "summary"),
            "payload": payload,
            "updated_at": time.time(),
        }
    _tag_view3d_redraw()


def request_client_describe(client_id: int, scope: str = "summary") -> str | None:
    """Send an async `sys.describe` request to a connected remote client and cache its reply."""
    norm_scope = str(scope or "summary").strip().lower()
    if norm_scope not in {"summary", "full", "text"}:
        norm_scope = "summary"
    req_id = f"ui-{uuid.uuid4().hex[:8]}"
    subscribe("sys.describe.reply", _on_sys_describe_reply)
    sent = publish(
        "sys.describe",
        {
            "schema_version": CAPABILITY_SCHEMA_VERSION,
            "request_id": req_id,
            "scope": norm_scope,
        },
        client_id=int(client_id),
    )
    if sent <= 0:
        return None
    with _lock:
        prev = _remote_describe_cache.get(int(client_id))
        _remote_describe_cache[int(client_id)] = {
            "status": "pending",
            "request_id": req_id,
            "scope": norm_scope,
            "payload": prev.get("payload") if isinstance(prev, dict) else None,
            "updated_at": time.time(),
        }
    return req_id


def get_client_describe_state(client_id: int) -> dict[str, Any] | None:
    """Return cached describe status/payload for a connected remote client."""
    with _lock:
        state = _remote_describe_cache.get(int(client_id))
        return dict(state) if isinstance(state, dict) else None


def clear_remote_describe_cache(client_id: int | None = None) -> None:
    """Clear cached remote describe replies for one client or all clients."""
    with _lock:
        if client_id is None:
            _remote_describe_cache.clear()
        else:
            _remote_describe_cache.pop(int(client_id), None)
