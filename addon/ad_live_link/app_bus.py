"""In-process Pub/Sub bus for transient APP_MESSAGE events between ADLiveLink and peer Blender add-ons."""

from __future__ import annotations

import json
import threading
import traceback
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
