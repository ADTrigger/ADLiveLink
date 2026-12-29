"""Loopback control channel and shared-memory ring buffer."""

from __future__ import annotations

from collections import deque
import ctypes
import json
import mmap
import queue
import selectors
import socket
import struct
import sys
import threading
import time
from multiprocessing import shared_memory
from typing import Iterable


if sys.platform == "win32":
    from ctypes import wintypes

    _FILE_MAP_READ = 0x0004
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _OpenFileMappingW = _kernel32.OpenFileMappingW
    _OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _OpenFileMappingW.restype = wintypes.HANDLE
    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL


def open_existing_readonly_shm(name: str, target_size: int) -> mmap.mmap:
    """Open an already-existing named shared memory section read-only.

    On Windows, ``mmap.mmap(-1, size, tagname=name)`` calls ``CreateFileMapping``,
    which silently creates a brand-new all-zero section if the client already closed
    and destroyed the original block. Opening with ``OpenFileMappingW`` first ensures
    missing/expired blocks fail loudly with ``FileNotFoundError`` instead of yielding
    all-zero payload bytes.
    """
    if not name or target_size <= 0:
        raise ValueError(f"Invalid shared memory descriptor: name={name!r}, size={target_size}")
    if sys.platform == "win32":
        handle = _OpenFileMappingW(_FILE_MAP_READ, False, name)
        if not handle:
            err = ctypes.get_last_error()
            raise FileNotFoundError(f"Shared memory section not found: {name} (winerr={err})")
        try:
            return mmap.mmap(-1, target_size, tagname=name, access=mmap.ACCESS_READ)
        finally:
            _CloseHandle(handle)
    return mmap.mmap(-1, target_size, tagname=name, access=mmap.ACCESS_READ)

# Mesh payloads always travel in a per-mesh mailbox block protected by a seqlock, so
# a snapshot can never overwrite itself and a slow reader retries the latest revision
# instead of losing data to ref-counting or slot recycling.
MAILBOX_HEADER_SIZE = 64
# Reallocated (grown) blocks stay mapped for a while so in-flight readers can finish.
MAILBOX_RETAIN_TIMEOUT = 10.0
# Slow-client protection for the control channel: buffers above this size drop the client.
MAX_OUTGOING_BYTES = 4 * 1024 * 1024
# Maximum single JSONL line / unterminated incoming buffer size per client.
MAX_INCOMING_LINE_BYTES = 4 * 1024 * 1024
# Maximum buffered incoming bytes kept per client while command queue backpressure is active.
MAX_BACKPRESSURE_BUFFER_BYTES = 256 * 1024
# Maximum pending entries in the outbound publish queue before dropping transient events.
MAX_PUBLISH_QUEUE_SIZE = 4096
# Lifecycle and delete events preserved over transient events when the publish queue is full.
CRITICAL_PUBLISH_EVENTS: frozenset[str] = frozenset(
    {
        "READY",
        "SCENE_LOADED",
        "OBJECT_DELETE",
        "MESH_DELETE",
        "MATERIAL_DELETE",
        "LIGHT_DELETE",
        "ARMATURE_DELETE",
        "IMAGE_DELETE",
        "WORLD_CLEARED",
        "SCENE_SNAPSHOT_COMPLETE",
        "WRITE_ACK",
        "SUBSCRIPTIONS_ACK",
    }
)
# Brief grace window after TCP accept so clients that immediately send SET_SUBSCRIPTIONS
# after READY do not trigger a spurious full-scene extraction before their topics arrive.
HANDSHAKE_GRACE_SECONDS = 0.15

TOPIC_APP_MESSAGE = "app_message"
TOPIC_SCENE_META = "scene_meta"
TOPIC_RENDER_INSTANCES = "render_instances"
TOPIC_RENDER_GEOMETRY = "render_geometry"
TOPIC_VIEWPORT = "viewport"
TOPIC_UI_CONTEXT = "ui_context"
TOPIC_NATIVE_SHADER_TREES = "native_shader_trees"
TOPIC_ALL = "all"

ALL_TOPICS: frozenset[str] = frozenset(
    {
        TOPIC_APP_MESSAGE,
        TOPIC_SCENE_META,
        TOPIC_RENDER_INSTANCES,
        TOPIC_RENDER_GEOMETRY,
        TOPIC_VIEWPORT,
        TOPIC_UI_CONTEXT,
    }
)

OPT_IN_TOPICS: frozenset[str] = frozenset({TOPIC_NATIVE_SHADER_TREES})
VALID_TOPICS: frozenset[str] = ALL_TOPICS | OPT_IN_TOPICS

SCENE_TOPICS: frozenset[str] = frozenset(
    {
        TOPIC_SCENE_META,
        TOPIC_RENDER_INSTANCES,
        TOPIC_RENDER_GEOMETRY,
        TOPIC_VIEWPORT,
        TOPIC_UI_CONTEXT,
        TOPIC_NATIVE_SHADER_TREES,
    }
)

EVENT_TOPIC: dict[str, str] = {
    "APP_MESSAGE": TOPIC_APP_MESSAGE,
    "SCENE_UPDATE": TOPIC_SCENE_META,
    "FRAME_CHANGE": TOPIC_SCENE_META,
    "WORLD_UPDATE": TOPIC_SCENE_META,
    "WORLD_CLEARED": TOPIC_SCENE_META,
    "SCENE_LOADED": TOPIC_SCENE_META,
    "INSTANCE_UPDATE": TOPIC_RENDER_INSTANCES,
    "OBJECT_TRANSFORM": TOPIC_RENDER_INSTANCES,
    "OBJECT_MODIFIERS_UPDATE": TOPIC_RENDER_INSTANCES,
    "OBJECT_DELETE": TOPIC_RENDER_INSTANCES,
    "SCENE_OBJECT_UPDATE": TOPIC_RENDER_INSTANCES,
    "MATERIAL_UPDATE": TOPIC_RENDER_INSTANCES,
    "MATERIAL_DELETE": TOPIC_RENDER_INSTANCES,
    "MATERIAL_TREE_UPDATE": TOPIC_NATIVE_SHADER_TREES,
    "LIGHT_UPDATE": TOPIC_RENDER_INSTANCES,
    "LIGHT_DELETE": TOPIC_RENDER_INSTANCES,
    "ARMATURE_UPDATE": TOPIC_RENDER_INSTANCES,
    "ARMATURE_DELETE": TOPIC_RENDER_INSTANCES,
    "IMAGE_UPDATE": TOPIC_RENDER_INSTANCES,
    "IMAGE_DELETE": TOPIC_RENDER_INSTANCES,
    "MESH_UPDATE": TOPIC_RENDER_GEOMETRY,
    "MESH_VERTICES_UPDATE": TOPIC_RENDER_GEOMETRY,
    "MESH_DELETE": TOPIC_RENDER_GEOMETRY,
    "VIEW_UPDATE": TOPIC_VIEWPORT,
    "UI_CONTEXT_UPDATE": TOPIC_UI_CONTEXT,
}


def normalize_topics(topics: Iterable[str]) -> frozenset[str]:
    """Validate and expand a subscription topic list (expanding 'all' to ALL_TOPICS)."""
    if isinstance(topics, (str, bytes)) or not isinstance(topics, Iterable):
        raise ValueError("topics must be a list or iterable of topic name strings")
    result: set[str] = set()
    unknown: list[str] = []
    for item in topics:
        if not isinstance(item, str):
            raise ValueError(f"topic name must be a string, got {type(item).__name__}")
        if item == TOPIC_ALL:
            result.update(ALL_TOPICS)
        elif item in VALID_TOPICS:
            result.add(item)
        else:
            unknown.append(item)
    if unknown:
        raise ValueError(
            f"Unknown subscription topic(s): {', '.join(sorted(set(unknown)))}. "
            f"Valid topics: {', '.join(sorted(VALID_TOPICS | {TOPIC_ALL}))}"
        )
    return frozenset(result)


class IncomingSharedMemoryCache:
    """Caches read-only views of client-owned Windows named shared memory."""

    def __init__(self):
        self._mappings: dict[str, tuple[mmap.mmap, int]] = {}
        self._owners: dict[object, set[str]] = {}
        self._lock = threading.Lock()

    def get_mapping(self, name: str, required_size: int, *, total_size: int = 0, owner=None) -> mmap.mmap:
        target_size = max(int(total_size), int(required_size))
        with self._lock:
            existing = self._mappings.get(name)
            if existing is not None:
                mapping, mapped_size = existing
                if mapped_size >= required_size:
                    if owner is not None:
                        self._owners.setdefault(owner, set()).add(name)
                    return mapping
                try:
                    mapping.close()
                except (OSError, BufferError, ValueError):
                    pass
                self._mappings.pop(name, None)

            mapping = open_existing_readonly_shm(name, target_size)
            self._mappings[name] = (mapping, target_size)
            if owner is not None:
                self._owners.setdefault(owner, set()).add(name)
            return mapping

    def release_owner(self, owner) -> None:
        with self._lock:
            names = self._owners.pop(owner, None)
            if not names:
                return
            still_referenced = set()
            for other_names in self._owners.values():
                still_referenced.update(other_names)
            for name in names - still_referenced:
                entry = self._mappings.pop(name, None)
                if entry is not None:
                    try:
                        entry[0].close()
                    except (OSError, BufferError, ValueError):
                        pass

    def close_all(self) -> None:
        with self._lock:
            for mapping, _size in self._mappings.values():
                try:
                    mapping.close()
                except (OSError, BufferError, ValueError):
                    pass
            self._mappings.clear()
            self._owners.clear()


class _Mailbox:
    """One long-lived shared memory block owned by a single key (mesh UUID)."""

    __slots__ = ("memory", "capacity", "revision")

    def __init__(self, memory: shared_memory.SharedMemory, capacity: int):
        self.memory = memory
        self.capacity = capacity
        self.revision = 0  # last completed (even) seqlock revision


class _MailboxWrite:
    """Handle for a mailbox write whose payload window is filled directly by the caller."""

    __slots__ = ("_store", "_mailbox", "_size", "_view", "_in_progress", "_done")

    def __init__(self, store, mailbox: _Mailbox, size: int):
        self._store = store
        self._mailbox = mailbox
        self._size = size
        self._in_progress = mailbox.revision + 1
        self._view = memoryview(mailbox.memory.buf)[store.HEADER_SIZE:store.HEADER_SIZE + size]
        self._done = False

    @property
    def view(self) -> memoryview:
        return self._view

    def commit(self) -> dict:
        if self._done:
            raise RuntimeError("mailbox write already finished")
        self._done = True
        mailbox = self._mailbox
        with self._store._lock:
            mailbox.revision = self._in_progress + 1
            struct.pack_into("<QQ", mailbox.memory.buf, 0, mailbox.revision, self._size)
            return {
                "name": mailbox.memory.name,
                "offset": self._store.HEADER_SIZE,
                "size": self._size,
                "total_size": mailbox.capacity,
                "mailbox": True,
                "revision": mailbox.revision,
            }

    def abort(self) -> None:
        if self._done:
            return
        self._done = True
        # Invalidate the sequence number: readers holding the previous revision will
        # treat this block as superseded instead of reading partially written bytes.
        struct.pack_into("<QQ", self._mailbox.memory.buf, 0, 0, 0)


class SharedMemoryMailboxStore:
    """One retained shared memory block per key, written through a seqlock.

    Layout of every block:
      [0..8)   uint64 sequence: odd = write in progress, even = completed revision
      [8..16)  uint64 payload size of the last completed revision
      [16..64) reserved (data therefore starts 16-byte aligned)
      [64..)   payload bytes

    A reader copies the slice between two sequence reads and only accepts it when both
    match, so the writer may overwrite a block at any time without ever producing a torn
    read. Blocks are reused across updates (no create/unlink churn) and only reallocated
    when a payload outgrows its capacity; replaced blocks stay mapped briefly so in-flight
    readers can finish.
    """

    ALIGNMENT = 16
    HEADER_SIZE = MAILBOX_HEADER_SIZE

    def __init__(self, name_prefix: str):
        self._prefix = name_prefix
        self._mailboxes: dict[str, _Mailbox] = {}
        self._retired: list[tuple[shared_memory.SharedMemory, float]] = []
        self._next_id = 0
        self._lock = threading.Lock()

    def _create(self, required: int) -> _Mailbox:
        aligned = (required + self.ALIGNMENT - 1) & ~(self.ALIGNMENT - 1)
        capacity = max(aligned, self.HEADER_SIZE + self.ALIGNMENT)
        self._next_id += 1
        memory = shared_memory.SharedMemory(name=f"{self._prefix}-mb-{self._next_id}", create=True, size=capacity)
        struct.pack_into("<QQ", memory.buf, 0, 0, 0)
        return _Mailbox(memory, capacity)

    def _release_memory(self, memory: shared_memory.SharedMemory) -> None:
        try:
            memory.close()
        except (OSError, BufferError, ValueError):
            pass
        try:
            memory.unlink()
        except (FileNotFoundError, OSError):
            pass

    def _retire(self, mailbox: _Mailbox) -> None:
        # Retain even blocks with revision == 0 (begin_write started but not yet
        # committed): the writer holds a live memoryview into the block and must be
        # able to commit or abort it without writing into unmapped memory.
        self._retired.append((mailbox.memory, time.monotonic() + MAILBOX_RETAIN_TIMEOUT))

    def _trim(self) -> None:
        """Free replaced blocks whose grace period elapsed; callers hold ``_lock``."""

        now = time.monotonic()
        for entry in list(self._retired):
            if entry[1] <= now:
                self._retired.remove(entry)
                self._release_memory(entry[0])

    def write(self, key: str, payload: bytes | bytearray | memoryview) -> dict:
        size = len(payload)
        required = self.HEADER_SIZE + size
        with self._lock:
            self._trim()
            mailbox = self._mailboxes.get(key)
            if mailbox is None or mailbox.capacity < required:
                if mailbox is not None:
                    self._retire(mailbox)
                mailbox = self._create(required)
                self._mailboxes[key] = mailbox
            in_progress = mailbox.revision + 1  # odd: readers retry until it completes
            buf = mailbox.memory.buf
            struct.pack_into("<Q", buf, 0, in_progress)
            buf[self.HEADER_SIZE:self.HEADER_SIZE + size] = payload
            mailbox.revision = in_progress + 1  # even: revision complete
            struct.pack_into("<QQ", buf, 0, mailbox.revision, size)
            return {
                "name": mailbox.memory.name,
                "offset": self.HEADER_SIZE,
                "size": size,
                "total_size": mailbox.capacity,
                "mailbox": True,
                "revision": mailbox.revision,
            }

    def begin_write(self, key: str, size: int) -> _MailboxWrite:
        """Reserve the mailbox block and return a writable view for a direct (zero-copy) fill."""

        size = int(size)
        required = self.HEADER_SIZE + size
        with self._lock:
            self._trim()
            mailbox = self._mailboxes.get(key)
            if mailbox is None or mailbox.capacity < required:
                if mailbox is not None:
                    self._retire(mailbox)
                mailbox = self._create(required)
                self._mailboxes[key] = mailbox
            struct.pack_into("<Q", mailbox.memory.buf, 0, mailbox.revision + 1)  # odd: write in progress
            return _MailboxWrite(self, mailbox, size)

    def release(self, key: str) -> None:
        with self._lock:
            mailbox = self._mailboxes.pop(str(key), None)
            if mailbox is not None:
                self._retire(mailbox)
            self._trim()

    def release_prefix(self, prefix: str) -> int:
        with self._lock:
            keys = [key for key in self._mailboxes if key.startswith(prefix)]
            for key in keys:
                mailbox = self._mailboxes.pop(key, None)
                if mailbox is not None:
                    self._retire(mailbox)
            self._trim()
            return len(keys)

    def clear(self) -> None:
        with self._lock:
            for mailbox in self._mailboxes.values():
                self._retire(mailbox)
            self._mailboxes.clear()
            self._trim()

    def close(self) -> None:
        with self._lock:
            for mailbox in self._mailboxes.values():
                self._release_memory(mailbox.memory)
            self._mailboxes.clear()
            for memory, _deadline in self._retired:
                self._release_memory(memory)
            self._retired.clear()


class SharedMemoryRingBuffer:
    """Byte-level circular ring buffer backed by shared memory (16-byte aligned writes).

    Layout:
      [0..8)   Magic b"ADLLRING"
      [8..16)  uint64 little-endian state = (generation << 32) | write_end
      [16..24) uint64 little-endian seqlock (odd while writing, even when idle)
      [24..64) Reserved (16-byte aligned header total = 64 bytes)
      [64..)   Circular payload data region

    Mesh payloads never use the ring (they travel in per-mesh mailboxes, see
    :class:`SharedMemoryMailboxStore`); the ring only carries small one-off payloads.
    """

    ALIGNMENT = 16
    HEADER_MAGIC = b"ADLLRING"
    HEADER_SIZE = 64

    def __init__(self, total_size: int, name: str):
        self.total_size = max(int(total_size), self.HEADER_SIZE + self.ALIGNMENT)
        self._memory = shared_memory.SharedMemory(name=name, create=True, size=self.total_size)
        self._write_offset = self.HEADER_SIZE
        self._generation = 1
        self._sequence = 0
        self._write_seq = 0
        self._lock = threading.Lock()
        struct.pack_into(
            "<8sQQ",
            self._memory.buf,
            0,
            self.HEADER_MAGIC,
            (self._generation << 32) | self._write_offset,
            0,
        )

    @property
    def name(self) -> str:
        return self._memory.name

    def write(self, payload: bytes | bytearray | memoryview) -> dict:
        size = len(payload)
        aligned_size = (size + self.ALIGNMENT - 1) & ~(self.ALIGNMENT - 1)
        with self._lock:
            slot = self._sequence
            self._sequence += 1
            if (self.HEADER_SIZE + aligned_size) > self.total_size:
                raise ValueError(f"payload of {size} bytes does not fit the shared memory ring")
            if self._write_offset + aligned_size > self.total_size:
                self._write_offset = self.HEADER_SIZE
                self._generation += 1
            offset = self._write_offset
            new_end = offset + aligned_size
            self._write_offset = new_end
            gen = self._generation
            state = ((gen & 0xFFFFFFFF) << 32) | (new_end & 0xFFFFFFFF)
            # Seqlock write: publish odd sequence before updating state/payload,
            # then publish even sequence once payload bytes are committed.
            odd_seq = (self._write_seq + 1) & 0xFFFFFFFFFFFFFFFF
            struct.pack_into("<Q", self._memory.buf, 16, odd_seq)
            struct.pack_into("<Q", self._memory.buf, 8, state)
            self._memory.buf[offset:offset + size] = payload
            even_seq = (odd_seq + 1) & 0xFFFFFFFFFFFFFFFF
            self._write_seq = even_seq
            struct.pack_into("<Q", self._memory.buf, 16, even_seq)
        return {"slot": slot, "offset": offset, "size": size, "generation": gen}

    def close(self) -> None:
        self._memory.close()
        try:
            self._memory.unlink()
        except FileNotFoundError:
            pass


class ControlChannel:
    def __init__(self, host: str, port: int, ring: SharedMemoryRingBuffer):
        self.host = host
        self.requested_port = port
        self.ring = ring
        self.mailboxes = SharedMemoryMailboxStore(f"{ring.name}-mb")
        self.port = None
        self._server = None
        self._clients = set()
        self._client_buffers = {}
        self._client_info: dict[socket.socket, dict] = {}
        self._client_topics: dict[socket.socket, frozenset[str]] = {}
        self._client_handshake_deadline: dict[socket.socket, float] = {}
        self._active_topics: frozenset[str] = frozenset()
        self._client_version = 0
        self._next_client_id = 1
        self._messages: deque = deque()
        self._coalesced_messages: dict[tuple, tuple[int, dict]] = {}
        self._coalesce_seq = 0
        self._dropped_messages = 0
        self._publish_overflowed = False
        self._last_publish_drop_log_time = 0.0
        self._commands = queue.Queue(maxsize=512)
        self._commands_backpressured = False
        self._dropped_commands = 0
        self._last_drop_log_time = 0.0
        self._disconnected_clients = queue.Queue()
        self._client_events = queue.Queue()
        self._latest_ready = None
        self._stop = threading.Event()
        self._stop_timed_out = False
        self._resources_closed = False
        self._close_ring_on_cleanup = False
        self._thread = None
        self._lock = threading.Lock()
        self._selector = selectors.DefaultSelector()
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        self._outgoing: dict[socket.socket, bytearray] = {}
        self._overloaded: set[socket.socket] = set()

    @staticmethod
    def _new_server_socket() -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return sock

    def start(self) -> None:
        if self.requested_port == 0:
            sock = self._new_server_socket()
            sock.bind((self.host, 0))
            self._server = sock
        else:
            bound_sock = None
            for offset in range(64):
                candidate = self.requested_port + offset
                if candidate > 65535:
                    break
                sock = self._new_server_socket()
                try:
                    sock.bind((self.host, candidate))
                    bound_sock = sock
                    break
                except OSError:
                    sock.close()
            if bound_sock is None:
                bound_sock = self._new_server_socket()
                bound_sock.bind((self.host, 0))
            self._server = bound_sock
        self._server.listen()
        self._server.setblocking(False)
        self.port = self._server.getsockname()[1]
        self._selector.register(self._server, selectors.EVENT_READ, "accept")
        self._selector.register(self._wake_r, selectors.EVENT_READ, "wake")
        self._thread = threading.Thread(target=self._run, name="live-link-control", daemon=True)
        self._thread.start()

    def _record_dropped_message_locked(self, event_name: str) -> tuple[bool, int]:
        self._dropped_messages += 1
        dropped = self._dropped_messages
        now = time.monotonic()
        should_log = (now - self._last_publish_drop_log_time) >= 5.0
        if should_log:
            self._last_publish_drop_log_time = now
        return should_log, dropped

    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def _evict_non_critical_locked(self) -> str | None:
        # First sweep superseded coalesced placeholders so we don't evict live events unnecessarily.
        if self._messages:
            compacted = deque()
            evicted_stale = False
            for queued in self._messages:
                if isinstance(queued, tuple) and len(queued) == 2 and isinstance(queued[0], tuple):
                    ckey, cseq = queued
                    latest = self._coalesced_messages.get(ckey)
                    if latest is None or latest[0] != cseq:
                        evicted_stale = True
                        continue
                compacted.append(queued)
            if evicted_stale:
                self._messages = compacted
                if len(self._messages) < MAX_PUBLISH_QUEUE_SIZE:
                    return None
        for idx, queued in enumerate(self._messages):
            if isinstance(queued, tuple) and len(queued) == 2 and isinstance(queued[0], tuple):
                ckey, cseq = queued
                queued_event = str(ckey[0])
                if queued_event not in CRITICAL_PUBLISH_EVENTS:
                    del self._messages[idx]
                    self._publish_overflowed = True
                    latest = self._coalesced_messages.get(ckey)
                    if latest is not None and latest[0] == cseq:
                        self._coalesced_messages.pop(ckey, None)
                    return queued_event
            elif isinstance(queued, dict):
                queued_event = str(queued.get("event") or "")
                if queued_event not in CRITICAL_PUBLISH_EVENTS:
                    del self._messages[idx]
                    self._publish_overflowed = True
                    return queued_event
            else:
                del self._messages[idx]
                self._publish_overflowed = True
                return ""
        return None

    def purge_events(self, events: set[str]) -> int:
        """Remove queued messages whose event name is in ``events``; return count removed."""
        if not events:
            return 0
        with self._lock:
            if not self._messages:
                return 0
            kept = deque()
            removed = 0
            for queued in self._messages:
                if isinstance(queued, tuple) and len(queued) == 2 and isinstance(queued[0], tuple):
                    ckey, cseq = queued
                    latest = self._coalesced_messages.get(ckey)
                    if latest is not None and str(latest[1].get("event") or "") in events:
                        removed += 1
                        if latest[0] == cseq:
                            self._coalesced_messages.pop(ckey, None)
                        continue
                    kept.append(queued)
                elif isinstance(queued, dict):
                    if str(queued.get("event") or "") in events:
                        removed += 1
                    else:
                        kept.append(queued)
                else:
                    kept.append(queued)
            self._messages = kept
            return removed

    def consume_publish_overflow(self) -> bool:
        """Return and clear the non-critical publish drop/eviction flag."""
        with self._lock:
            overflowed = self._publish_overflowed
            self._publish_overflowed = False
            return overflowed

    def publish(
        self,
        metadata: dict,
        payload: bytes = b"",
        *,
        coalesce_key: tuple | None = None,
        exclude_client=None,
        target_client=None,
    ) -> None:
        if self._stop.is_set():
            return
        message = dict(metadata)
        if payload:
            message["_payload"] = payload
        if exclude_client is not None:
            message["_exclude_client"] = exclude_client
        if target_client is not None:
            message["_target_client"] = target_client
        if message.get("event") == "READY":
            self._latest_ready = message
        event = str(message.get("event") or "")
        # Reclaim mailbox resources synchronously at publish time on the caller (main)
        # thread, rather than later on the control thread: (a) it must run even when no
        # clients are currently connected, and (b) a queued old MESH_DELETE must never
        # release a newly written mailbox that reused the same key after recreation.
        if event == "MESH_DELETE":
            mesh_uuid = str(message.get("mesh_uuid") or "")
            if mesh_uuid:
                self.mailboxes.release(mesh_uuid)
                self.mailboxes.release(f"{mesh_uuid}:verts")
        elif event == "IMAGE_DELETE":
            image_uuid = str(message.get("image_uuid") or message.get("uuid") or "")
            if image_uuid:
                self.mailboxes.release_prefix(f"image:{image_uuid}:")
                self.mailboxes.release(f"image:{image_uuid}")
        key = coalesce_key
        if key is None:
            coalesce_id = (
                message.get("object_uuid")
                or message.get("mesh_uuid")
                or message.get("material_uuid")
                or message.get("world_uuid")
                or message.get("scene_uuid")
            )
            if event in {
                "OBJECT_TRANSFORM",
                "OBJECT_MODIFIERS_UPDATE",
                "INSTANCE_UPDATE",
                "MESH_UPDATE",
                "MESH_VERTICES_UPDATE",
                "MATERIAL_UPDATE",
                "LIGHT_UPDATE",
                "WORLD_UPDATE",
                "SCENE_UPDATE",
                "SCENE_OBJECT_UPDATE",
                "VIEW_UPDATE",
            } and (coalesce_id or event in {"VIEW_UPDATE", "SCENE_UPDATE"}):
                key = (event, coalesce_id or "")
        log_drop: tuple[str, int] | None = None
        should_wake = False
        with self._lock:
            if key is not None:
                self._coalesce_seq += 1
                seq = self._coalesce_seq
                if len(self._messages) >= MAX_PUBLISH_QUEUE_SIZE:
                    evicted = self._evict_non_critical_locked()
                    if len(self._messages) >= MAX_PUBLISH_QUEUE_SIZE:
                        if event in CRITICAL_PUBLISH_EVENTS:
                            if evicted is not None:
                                should_log, dropped = self._record_dropped_message_locked(evicted)
                                if should_log:
                                    log_drop = (evicted, dropped)
                            self._coalesced_messages[key] = (seq, message)
                            self._messages.append((key, seq))
                            should_wake = True
                        else:
                            should_log, dropped = self._record_dropped_message_locked(event)
                            self._publish_overflowed = True
                            if should_log:
                                log_drop = (event, dropped)
                    else:
                        if evicted is not None:
                            should_log, dropped = self._record_dropped_message_locked(evicted)
                            if should_log:
                                log_drop = (evicted, dropped)
                        self._coalesced_messages[key] = (seq, message)
                        self._messages.append((key, seq))
                        should_wake = True
                else:
                    self._coalesced_messages[key] = (seq, message)
                    self._messages.append((key, seq))
                    should_wake = True
            else:
                if len(self._messages) >= MAX_PUBLISH_QUEUE_SIZE:
                    if event in CRITICAL_PUBLISH_EVENTS:
                        evicted = self._evict_non_critical_locked()
                        if evicted is not None:
                            should_log, dropped = self._record_dropped_message_locked(evicted)
                            if should_log:
                                log_drop = (evicted, dropped)
                        self._messages.append(message)
                        should_wake = True
                    else:
                        should_log, dropped = self._record_dropped_message_locked(event)
                        self._publish_overflowed = True
                        if should_log:
                            log_drop = (event, dropped)
                else:
                    self._messages.append(message)
                    should_wake = True
        if log_drop is not None:
            dropped_event, total_dropped = log_drop
            print(
                f"Live Link publish queue overflow: dropped transient event '{dropped_event}' "
                f"(total dropped: {total_dropped})"
            )
        if should_wake:
            self._wake()

    def broadcast(self, message: dict, payload: bytes = b"", *, coalesce_key: tuple | None = None) -> None:
        """Broadcast a control event to all connected clients, with an optional coalescing key."""
        self.publish(message, payload=payload, coalesce_key=coalesce_key)

    def _wake(self) -> None:
        """Nudge the control loop from any thread after queueing work."""

        try:
            self._wake_w.send(b"\x00")
        except (BlockingIOError, OSError):
            pass

    def _drain_wake(self) -> None:
        for _ in range(64):
            try:
                if not self._wake_r.recv(4096):
                    return
            except (BlockingIOError, OSError):
                return

    def _run(self) -> None:
        """Single-threaded selector loop: accept, read commands, flush outbound buffers."""

        try:
            while not self._stop.is_set():
                try:
                    events = self._selector.select(timeout=0.05)
                except (OSError, ValueError):
                    # A socket may have been closed while selecting; prune and continue.
                    self._prune_closed_clients()
                    continue
                try:
                    with self._lock:
                        overloaded = tuple(self._overloaded)
                    for client in overloaded:
                        self._remove_client(client)
                    if self._commands_backpressured and not self._commands.full():
                        self._drain_backpressured_commands()
                        self._refresh_client_interests()
                    for key, mask in events:
                        kind = key.data
                        if kind == "wake":
                            self._drain_wake()
                            if self._commands_backpressured and not self._commands.full():
                                self._drain_backpressured_commands()
                            self._send_pending()
                            self._refresh_client_interests()
                        elif kind == "accept":
                            self._accept_clients()
                            self._refresh_client_interests()
                        else:
                            if mask & selectors.EVENT_READ:
                                self._read_client_commands(key.fileobj)
                            if mask & selectors.EVENT_WRITE:
                                self._pump_client(key.fileobj)
                except Exception as exc:
                    print(f"Live Link control loop error: {exc}")
        finally:
            self._cleanup_resources()

    def _process_overloaded(self) -> None:
        for client in tuple(self._overloaded):
            self._remove_client(client)

    def _prune_closed_clients(self) -> None:
        with self._lock:
            clients = tuple(self._clients)
        for client in clients:
            if client.fileno() < 0 or client not in self._clients:
                self._remove_client(client)

    def _accept_clients(self) -> None:
        if self._server is None:
            return
        while True:
            try:
                client, peer_addr = self._server.accept()
            except BlockingIOError:
                return
            except OSError:
                return
            client.setblocking(False)
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            peer_ip, peer_port = peer_addr[0], peer_addr[1]
            try:
                local_ip, local_port = client.getsockname()[:2]
            except OSError:
                local_ip, local_port = self.host, self.port or 0
            with self._lock:
                client_id = self._next_client_id
                self._next_client_id += 1
                self._clients.add(client)
                self._client_buffers[client] = b""
                self._client_info[client] = {
                    "client_id": client_id,
                    "peer_ip": peer_ip,
                    "peer_port": int(peer_port),
                    "local_ip": local_ip,
                    "local_port": int(local_port),
                    "connected_at": time.time(),
                    "topics": sorted(ALL_TOPICS),
                }
                self._client_topics[client] = ALL_TOPICS
                self._client_handshake_deadline[client] = time.monotonic() + HANDSHAKE_GRACE_SECONDS
                self._recompute_active_topics_locked()
                self._client_version += 1
                latest_ready = self._latest_ready
            try:
                self._selector.register(client, selectors.EVENT_READ, "client")
            except (KeyError, ValueError, OSError):
                self._remove_client(client)
                continue
            # Queue READY before any batch can be appended for this client: both paths run
            # on the loop thread, so a fresh client always sees READY first.
            if latest_ready is not None:
                self._queue_to_client(client, self._encode_message(latest_ready))
            self._client_events.put_nowait(("connected", client_id))

    @staticmethod
    def _encode_message(message: dict) -> bytes:
        return (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")

    def _queue_to_client(self, client, data: bytes) -> bool:
        """Append to a client's outbound buffer; no socket I/O happens off the loop thread."""

        overflow = False
        with self._lock:
            if client not in self._clients:
                return False
            buffer = self._outgoing.get(client)
            if buffer is None:
                buffer = bytearray()
                self._outgoing[client] = buffer
            if len(buffer) + len(data) > MAX_OUTGOING_BYTES:
                self._overloaded.add(client)
                overflow = True
            else:
                buffer += data
        if overflow:
            # The client stopped reading; drop it instead of growing without bound.
            self._wake()
            return False
        return True

    def _sync_client_interest(self, client) -> None:
        with self._lock:
            if client not in self._clients:
                return
            has_data = bool(self._outgoing.get(client))
            paused = self._commands_backpressured
        wanted = (0 if paused else selectors.EVENT_READ) | (selectors.EVENT_WRITE if has_data else 0)
        try:
            key = self._selector.get_key(client)
        except (KeyError, ValueError):
            key = None
        if wanted == 0:
            if key is not None:
                try:
                    self._selector.unregister(client)
                except (KeyError, ValueError, OSError):
                    pass
            return
        if key is None:
            try:
                self._selector.register(client, wanted, "client")
            except (KeyError, ValueError, OSError):
                pass
            return
        if key.events == wanted:
            return
        try:
            self._selector.modify(client, wanted, key.data)
        except (KeyError, ValueError, OSError):
            pass

    def _refresh_client_interests(self) -> None:
        with self._lock:
            clients = tuple(self._clients)
        for client in clients:
            self._sync_client_interest(client)

    def _refresh_write_interests(self) -> None:
        self._refresh_client_interests()

    def _pump_client(self, client) -> None:
        with self._lock:
            buffer = self._outgoing.get(client)
            if not buffer:
                self._outgoing.pop(client, None)
                chunk = b""
            else:
                chunk = bytes(buffer[:262144])
        if not chunk:
            self._sync_client_interest(client)
            return
        try:
            sent = client.send(chunk)
        except BlockingIOError:
            return
        except (ConnectionError, OSError):
            self._remove_client(client)
            return
        empty = False
        if sent:
            with self._lock:
                buffer = self._outgoing.get(client)
                if buffer is not None:
                    del buffer[:sent]
                    if not buffer:
                        self._outgoing.pop(client, None)
                        empty = True
                else:
                    empty = True
        if empty:
            self._sync_client_interest(client)

    def _remove_client(self, client):
        removed = False
        removed_client_id = None
        with self._lock:
            if client in self._clients:
                self._clients.discard(client)
                removed = True
            self._client_buffers.pop(client, None)
            info = self._client_info.pop(client, None)
            if info is not None:
                removed_client_id = info.get("client_id")
            self._client_topics.pop(client, None)
            self._client_handshake_deadline.pop(client, None)
            self._recompute_active_topics_locked()
            self._outgoing.pop(client, None)
            self._overloaded.discard(client)
            if removed:
                self._client_version += 1
        if removed:
            try:
                self._selector.unregister(client)
            except (KeyError, ValueError, OSError):
                pass
            self._disconnected_clients.put_nowait(client)
            if removed_client_id is not None:
                self._client_events.put_nowait(("disconnected", int(removed_client_id)))
            try:
                client.close()
            except OSError:
                pass

    @property
    def client_version(self) -> int:
        with self._lock:
            return self._client_version

    def get_clients_snapshot(self) -> list[dict]:
        with self._lock:
            return sorted(
                (dict(info) for info in self._client_info.values()),
                key=lambda info: info.get("client_id", 0),
            )

    def disconnect_client(self, client_id: int) -> bool:
        """Schedule a single client socket to be closed by the control loop thread."""
        target = None
        with self._lock:
            for client, info in self._client_info.items():
                if info.get("client_id") == client_id:
                    target = client
                    self._overloaded.add(client)
                    break
        if target is None:
            return False
        self._wake()
        return True

    def get_client_id(self, client) -> int | None:
        if client is None:
            return None
        with self._lock:
            info = self._client_info.get(client)
            if info is None:
                return None
            cid = info.get("client_id")
            return int(cid) if cid is not None else None

    def _recompute_active_topics_locked(self, now: float | None = None) -> None:
        if now is None:
            now = time.monotonic()
        union: set[str] = set()
        expired: list[socket.socket] = []
        for client, topics in self._client_topics.items():
            deadline = self._client_handshake_deadline.get(client)
            if deadline is not None:
                if now < deadline:
                    continue
                expired.append(client)
            union.update(topics)
        for client in expired:
            self._client_handshake_deadline.pop(client, None)
        self._active_topics = frozenset(union)

    def mark_client_handshake_complete(self, client) -> None:
        """End a client's post-accept handshake grace window immediately (e.g. on REQUEST_SNAPSHOT)."""
        if client is None:
            return
        with self._lock:
            if self._client_handshake_deadline.pop(client, None) is not None:
                self._recompute_active_topics_locked()

    def set_client_subscriptions(self, client, topics: Iterable[str]) -> list[str]:
        """Validate and update a client's subscribed topic set; returns sorted topic names."""
        normalized = normalize_topics(topics)
        sorted_topics = sorted(normalized)
        with self._lock:
            target = client
            if isinstance(client, int):
                target = None
                for sock, info in self._client_info.items():
                    if info.get("client_id") == client:
                        target = sock
                        break
            if target is None or target not in self._clients:
                return sorted_topics
            self._client_topics[target] = normalized
            self._client_handshake_deadline.pop(target, None)
            info = self._client_info.get(target)
            if info is not None:
                info["topics"] = sorted_topics
            self._recompute_active_topics_locked()
            self._client_version += 1
        return sorted_topics

    def get_client_topics(self, client) -> frozenset[str]:
        if client is None:
            return frozenset()
        with self._lock:
            target = client
            if isinstance(client, int):
                target = None
                for sock, info in self._client_info.items():
                    if info.get("client_id") == client:
                        target = sock
                        break
            if target is None:
                return frozenset()
            return self._client_topics.get(target, frozenset())

    def get_active_topics(self) -> frozenset[str]:
        """Return the union of all currently connected clients' subscribed topics."""
        with self._lock:
            if self._client_handshake_deadline:
                self._recompute_active_topics_locked()
            return self._active_topics

    def get_client_ids(self, *, topic: str | None = None) -> list[int]:
        with self._lock:
            if topic is None:
                return sorted(int(info["client_id"]) for info in self._client_info.values() if "client_id" in info)
            return sorted(
                int(info["client_id"])
                for sock, info in self._client_info.items()
                if "client_id" in info and topic in self._client_topics.get(sock, ALL_TOPICS)
            )

    def send_to_client(self, client, message: dict, payload: bytes = b"") -> bool:
        if client is None or self._stop.is_set():
            return False
        if isinstance(client, int):
            target_id = client
            client = None
            with self._lock:
                for sock, info in self._client_info.items():
                    if info.get("client_id") == target_id:
                        client = sock
                        break
            if client is None:
                return False
        else:
            with self._lock:
                if client not in self._clients:
                    return False
        out_message = dict(message)
        if payload:
            try:
                out_message["shared_memory"] = self.ring.write(payload)
            except ValueError as exc:
                print(f"Live Link skipped oversized payload: {exc}")
                return False
        if not self._queue_to_client(client, self._encode_message(out_message)):
            return False
        self._wake()
        return True

    def pop_client_events(self) -> list[tuple[str, int]]:
        events: list[tuple[str, int]] = []
        while True:
            try:
                events.append(self._client_events.get_nowait())
            except queue.Empty:
                break
        return events

    def pop_disconnected_clients(self) -> list:
        disconnected = []
        while True:
            try:
                disconnected.append(self._disconnected_clients.get_nowait())
            except queue.Empty:
                break
        return disconnected

    @property
    def dropped_commands(self) -> int:
        with self._lock:
            return self._dropped_commands

    @property
    def dropped_messages(self) -> int:
        with self._lock:
            return self._dropped_messages

    @property
    def stop_timed_out(self) -> bool:
        with self._lock:
            return self._stop_timed_out

    def _reject_overflow_command(self, client, command) -> None:
        with self._lock:
            self._dropped_commands += 1
            dropped = self._dropped_commands
            now = time.monotonic()
            should_log = (now - self._last_drop_log_time) >= 5.0
            if should_log:
                self._last_drop_log_time = now
        if should_log:
            event_name = command.get("event", "") if isinstance(command, dict) else ""
            print(
                f"Live Link control command queue overflow: rejected command '{event_name}' "
                f"(total dropped: {dropped})"
            )
        if isinstance(command, dict):
            ack = {
                "event": "WRITE_ACK",
                "command": str(command.get("event") or ""),
                "ok": False,
                "uuid": "",
                "error": "Live Link control command queue is full",
            }
            if command.get("request_id") is not None:
                ack["request_id"] = str(command["request_id"])
            self.send_to_client(client, ack)

    def _reject_oversized_client(self, client, size: int) -> None:
        print(
            f"Live Link disconnecting client: incoming JSONL line exceeded "
            f"{MAX_INCOMING_LINE_BYTES} bytes ({size} bytes)"
        )
        error_payload = self._encode_message(
            {
                "event": "WRITE_ACK",
                "command": "",
                "ok": False,
                "uuid": "",
                "error": f"Incoming JSONL line exceeded maximum length ({MAX_INCOMING_LINE_BYTES} bytes)",
            }
        )
        try:
            client.sendall(error_payload)
        except OSError:
            pass
        self._remove_client(client)

    def _process_client_buffer(self, client) -> None:
        with self._lock:
            if client not in self._client_buffers:
                return
            buffer = self._client_buffers.get(client, b"")
            if b"\n" not in buffer:
                if len(buffer) > MAX_INCOMING_LINE_BYTES:
                    oversized = len(buffer)
                else:
                    return
            else:
                oversized = 0
                info = self._client_info.get(client)
                client_id = int(info["client_id"]) if info and "client_id" in info else 0
                raw_lines = buffer.split(b"\n")
                tail = raw_lines.pop()
                self._client_buffers[client] = tail
        if oversized:
            self._reject_oversized_client(client, oversized)
            return
        if len(tail) > MAX_INCOMING_LINE_BYTES:
            self._reject_oversized_client(client, len(tail))
            return
        for idx, raw_line in enumerate(raw_lines):
            if len(raw_line) > MAX_INCOMING_LINE_BYTES:
                self._reject_oversized_client(client, len(raw_line))
                return
            if not raw_line.strip():
                continue
            try:
                line = raw_line.decode("utf-8")
                command = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(command, dict):
                continue
            if client_id:
                command["_client_id"] = client_id
            try:
                self._commands.put_nowait((client, command))
            except queue.Full:
                remaining_lines = raw_lines[idx:]
                remaining_bytes = b"\n".join(remaining_lines) + b"\n" + tail
                if len(remaining_bytes) <= MAX_BACKPRESSURE_BUFFER_BYTES:
                    with self._lock:
                        if client in self._client_buffers:
                            self._client_buffers[client] = remaining_bytes
                        self._commands_backpressured = True
                    self._refresh_client_interests()
                    return
                self._reject_overflow_command(client, command)
                for overflow_line in remaining_lines[1:]:
                    if not overflow_line.strip():
                        continue
                    try:
                        overflow_cmd = json.loads(overflow_line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    self._reject_overflow_command(client, overflow_cmd)
                return

    def _drain_backpressured_commands(self) -> None:
        with self._lock:
            clients = tuple(self._clients)
        for client in clients:
            if self._commands.full():
                return
            self._process_client_buffer(client)
        if not self._commands.full():
            with self._lock:
                still_buffered = any(b"\n" in buf for buf in self._client_buffers.values())
                if not still_buffered:
                    self._commands_backpressured = False

    def _read_client_commands(self, client) -> None:
        if self._commands.full():
            with self._lock:
                self._commands_backpressured = True
            self._refresh_client_interests()
            return
        try:
            chunk = client.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            self._remove_client(client)
            return
        if not chunk:
            self._remove_client(client)
            return
        oversized = 0
        with self._lock:
            if client not in self._client_buffers:
                return
            updated = self._client_buffers.get(client, b"") + chunk
            if b"\n" not in updated and len(updated) > MAX_INCOMING_LINE_BYTES:
                oversized = len(updated)
            else:
                self._client_buffers[client] = updated
        if oversized:
            self._reject_oversized_client(client, oversized)
            return
        self._process_client_buffer(client)

    def next_command(self):
        _client, command = self.next_command_with_client()
        return command

    def next_command_with_client(self):
        try:
            item = self._commands.get_nowait()
        except queue.Empty:
            return None, None
        if self._commands_backpressured and not self._commands.full():
            self._wake()
        return item

    def _send_pending(self) -> None:
        pending = []
        with self._lock:
            while len(pending) < 256 and self._messages:
                pending.append(self._messages.popleft())
            if not pending:
                return
            client_entries = tuple(
                (client, self._client_topics.get(client, ALL_TOPICS))
                for client in self._clients
            )
            # Refresh expired handshake grace deadlines locally; do not rely on another
            # thread calling get_active_topics() before _send_pending, otherwise topic
            # events are silently filtered while topic-less events still get through.
            if self._client_handshake_deadline:
                self._recompute_active_topics_locked()
            active_topics = self._active_topics
            if not client_entries:
                for item in pending:
                    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], tuple):
                        ckey, cseq = item
                        latest = self._coalesced_messages.get(ckey)
                        if latest is not None and latest[0] == cseq:
                            self._coalesced_messages.pop(ckey, None)
                return

        tagged_chunks: list[tuple[str | None, str | None, object, object, bytes]] = []
        for item in pending:
            if self._stop.is_set():
                break
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], tuple):
                ckey, cseq = item
                with self._lock:
                    latest = self._coalesced_messages.get(ckey)
                    if latest is None or latest[0] != cseq:
                        continue
                    message = self._coalesced_messages.pop(ckey)[1]
            else:
                message = item
            event = message.get("event")
            exclude_client = message.pop("_exclude_client", None)
            target_client = message.pop("_target_client", None)
            topic = EVENT_TOPIC.get(event)
            if event == "SCENE_LOADED":
                if not (active_topics & SCENE_TOPICS):
                    message.pop("_payload", None)
                    continue
            elif topic is not None and topic not in active_topics:
                message.pop("_payload", None)
                continue
            payload = message.pop("_payload", None)
            if payload:
                key = message.get("mesh_uuid") or message.get("object_uuid")
                try:
                    if key:
                        # Per-mesh mailbox: the block is reused for every revision and the
                        # client reads it through a seqlock, so nothing is ever lost to
                        # ring wrap-around or block recycling.
                        message["shared_memory"] = self.mailboxes.write(str(key), payload)
                    else:
                        message["shared_memory"] = self.ring.write(payload)
                except ValueError as exc:
                    print(f"Live Link skipped oversized payload: {exc}")
                    continue
            tagged_chunks.append((event, topic, exclude_client, target_client, self._encode_message(message)))
        self._flush_batch(tagged_chunks, client_entries)
        with self._lock:
            has_more = bool(self._messages)
        if has_more:
            self._wake()

    def _flush_batch(self, tagged_chunks, client_entries) -> None:
        if not tagged_chunks:
            return
        has_filters = any(exc is not None or tgt is not None for _ev, _t, exc, tgt, _chunk in tagged_chunks)
        if not has_filters:
            groups: dict[frozenset[str], list] = {}
            for client, topics in client_entries:
                groups.setdefault(topics, []).append(client)
            for topics, group_clients in groups.items():
                batch = b"".join(
                    chunk
                    for ev, topic, _exc, _tgt, chunk in tagged_chunks
                    if (ev == "SCENE_LOADED" and bool(topics & SCENE_TOPICS))
                    or (ev == "SCENE_SNAPSHOT_COMPLETE" and bool(topics & SCENE_TOPICS))
                    or (ev not in ("SCENE_LOADED", "SCENE_SNAPSHOT_COMPLETE") and (topic is None or topic in topics))
                )
                if not batch:
                    continue
                for client in group_clients:
                    self._queue_to_client(client, batch)
            return
        for client, topics in client_entries:
            batch = b"".join(
                chunk
                for ev, topic, exc, tgt, chunk in tagged_chunks
                if exc is not client
                and (tgt is None or tgt == client)
                and (
                    (ev == "SCENE_LOADED" and bool(topics & SCENE_TOPICS))
                    or (ev == "SCENE_SNAPSHOT_COMPLETE" and (tgt is not None or bool(topics & SCENE_TOPICS)))
                    or (ev not in ("SCENE_LOADED", "SCENE_SNAPSHOT_COMPLETE") and (topic is None or topic in topics))
                )
            )
            if batch:
                self._queue_to_client(client, batch)

    def _cleanup_resources(self) -> None:
        with self._lock:
            if self._resources_closed:
                return
            self._resources_closed = True
            clients = tuple(self._clients)
            self._clients.clear()
            self._client_buffers.clear()
            self._client_info.clear()
            self._client_topics.clear()
            self._client_handshake_deadline.clear()
            self._active_topics = frozenset()
            self._outgoing.clear()
            self._overloaded.clear()
            self._commands_backpressured = False
            self._client_version += 1
            server = self._server
            self._server = None
            close_ring = self._close_ring_on_cleanup
        for client in clients:
            try:
                self._selector.unregister(client)
            except (KeyError, ValueError, OSError):
                pass
            try:
                client.close()
            except OSError:
                pass
        if server is not None:
            try:
                self._selector.unregister(server)
            except (KeyError, ValueError, OSError):
                pass
            try:
                server.close()
            except OSError:
                pass
        for sock in (self._wake_r, self._wake_w):
            try:
                self._selector.unregister(sock)
            except (KeyError, ValueError, OSError):
                pass
            try:
                sock.close()
            except OSError:
                pass
        try:
            self._selector.close()
        except OSError:
            pass
        self.mailboxes.close()
        if close_ring:
            try:
                self.ring.close()
            except OSError:
                pass

    def defer_ring_close(self) -> None:
        """Close the shared memory ring once the control thread has finished cleanup."""
        close_now = False
        with self._lock:
            if self._resources_closed:
                close_now = True
            else:
                self._close_ring_on_cleanup = True
        if close_now:
            try:
                self.ring.close()
            except OSError:
                pass

    def stop(self, timeout: float = 2.0) -> bool:
        self._stop.set()
        self._wake()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        thread_stopped = (thread is None) or (not thread.is_alive())
        if not thread_stopped:
            with self._lock:
                self._stop_timed_out = True
            print(
                f"Live Link warning: control thread did not stop within {timeout:.1f}s; "
                "deferring socket, selector, and mailbox cleanup until thread exit."
            )
            return False
        self._thread = None
        with self._lock:
            self._stop_timed_out = False
        self._cleanup_resources()
        return True
