"""Loopback control channel and shared-memory ring buffer."""

from __future__ import annotations

import json
import mmap
import queue
import select
import socket
import struct
import threading
from multiprocessing import shared_memory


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
                except OSError:
                    pass
                self._mappings.pop(name, None)

            mapping = mmap.mmap(-1, target_size, tagname=name, access=mmap.ACCESS_READ)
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
                    except OSError:
                        pass

    def close_all(self) -> None:
        with self._lock:
            for mapping, _size in self._mappings.values():
                try:
                    mapping.close()
                except OSError:
                    pass
            self._mappings.clear()
            self._owners.clear()


class SharedMemoryRingBuffer:
    """Byte-level circular ring buffer backed by shared memory (16-byte aligned writes).

    Layout:
      [0..8)   Magic b"ADLLRING"
      [8..16)  uint64 little-endian state = (generation << 32) | write_end
               Updated BEFORE copying payload bytes so readers can verify after memcpy
               that the writer has not wrapped around and overwritten their slice.
      [16..64) Reserved (16-byte aligned header total = 64 bytes)
      [64..)   Circular payload data region

    Payloads larger than `blob_threshold` are placed in dedicated on-demand named shared
    memory blocks so large meshes never fail or evict the main ring buffer.
    """

    ALIGNMENT = 16
    HEADER_MAGIC = b"ADLLRING"
    HEADER_SIZE = 64
    MAX_DEDICATED_BLOBS = 4

    def __init__(self, total_size: int, name: str):
        self.total_size = max(int(total_size), self.HEADER_SIZE + self.ALIGNMENT)
        self._memory = shared_memory.SharedMemory(name=name, create=True, size=self.total_size)
        self._write_offset = self.HEADER_SIZE
        self._generation = 1
        self._sequence = 0
        self._lock = threading.Lock()
        self._dedicated_blobs: list[shared_memory.SharedMemory] = []
        self._blob_threshold = max(self.ALIGNMENT, (self.total_size - self.HEADER_SIZE) // 2)
        struct.pack_into("<8sQ", self._memory.buf, 0, self.HEADER_MAGIC, (self._generation << 32) | self._write_offset)

    @property
    def name(self) -> str:
        return self._memory.name

    def _write_dedicated_blob(self, payload: bytes | bytearray | memoryview, slot: int) -> dict:
        size = len(payload)
        alloc_size = max((size + self.ALIGNMENT - 1) & ~(self.ALIGNMENT - 1), self.ALIGNMENT)
        blob_name = f"{self.name}-blob-{slot}"
        blob = shared_memory.SharedMemory(name=blob_name, create=True, size=alloc_size)
        blob.buf[:size] = payload
        self._dedicated_blobs.append(blob)
        while len(self._dedicated_blobs) > self.MAX_DEDICATED_BLOBS:
            old = self._dedicated_blobs.pop(0)
            try:
                old.close()
            except OSError:
                pass
            try:
                old.unlink()
            except (FileNotFoundError, OSError):
                pass
        return {
            "name": blob.name,
            "slot": slot,
            "offset": 0,
            "size": size,
            "total_size": alloc_size,
            "dedicated": True,
        }

    def write(self, payload: bytes | bytearray | memoryview) -> dict:
        size = len(payload)
        aligned_size = (size + self.ALIGNMENT - 1) & ~(self.ALIGNMENT - 1)
        with self._lock:
            slot = self._sequence
            self._sequence += 1
            if size > self._blob_threshold or (self.HEADER_SIZE + aligned_size) > self.total_size:
                return self._write_dedicated_blob(payload, slot)
            if self._write_offset + aligned_size > self.total_size:
                self._write_offset = self.HEADER_SIZE
                self._generation += 1
            offset = self._write_offset
            new_end = offset + aligned_size
            self._write_offset = new_end
            gen = self._generation
            # Publish (generation, write_end) BEFORE writing payload bytes so concurrent
            # readers checking the header AFTER memcpy always detect any wrap-around overwrite.
            state = ((gen & 0xFFFFFFFF) << 32) | (new_end & 0xFFFFFFFF)
            struct.pack_into("<Q", self._memory.buf, 8, state)
            self._memory.buf[offset:offset + size] = payload
        return {"slot": slot, "offset": offset, "size": size, "generation": gen}

    def close(self) -> None:
        with self._lock:
            for blob in self._dedicated_blobs:
                try:
                    blob.close()
                except OSError:
                    pass
                try:
                    blob.unlink()
                except (FileNotFoundError, OSError):
                    pass
            self._dedicated_blobs.clear()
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
        self.port = None
        self._server = None
        self._clients = set()
        self._client_buffers = {}
        self._messages = queue.Queue()
        self._coalesced_messages = {}
        self._coalesced_pending = set()
        self._commands = queue.Queue(maxsize=512)
        self._disconnected_clients = queue.Queue()
        self._latest_ready = None
        self._stop = threading.Event()
        self._thread = None
        self._recv_thread = None
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()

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
        self._thread = threading.Thread(target=self._run_send, name="live-link-control-send", daemon=True)
        self._recv_thread = threading.Thread(target=self._run_recv, name="live-link-control-recv", daemon=True)
        self._thread.start()
        self._recv_thread.start()

    def publish(self, metadata: dict, payload: bytes = b"") -> None:
        message = dict(metadata)
        if payload:
            message["_payload"] = payload
        if message.get("event") == "READY":
            self._latest_ready = message
        event = message.get("event")
        coalesce_id = (
            message.get("object_uuid")
            or message.get("mesh_uuid")
            or message.get("material_uuid")
            or message.get("world_uuid")
        )
        if event in {
            "OBJECT_TRANSFORM",
            "INSTANCE_UPDATE",
            "MESH_UPDATE",
            "MESH_VERTICES_UPDATE",
            "MATERIAL_UPDATE",
            "LIGHT_UPDATE",
            "WORLD_UPDATE",
            "SCENE_OBJECT_UPDATE",
            "VIEW_UPDATE",
        } and (coalesce_id or event == "VIEW_UPDATE"):
            key = (event, coalesce_id or "")
            with self._lock:
                self._coalesced_messages[key] = message
                if key in self._coalesced_pending:
                    return
                self._coalesced_pending.add(key)
            try:
                self._messages.put_nowait(key)
            except queue.Full:
                with self._lock:
                    self._coalesced_pending.discard(key)
                raise RuntimeError("Live Link control queue is full")
            return
        try:
            self._messages.put_nowait(message)
        except queue.Full:
            raise RuntimeError("Live Link control queue is full")

    def _run_send(self) -> None:
        while not self._stop.is_set():
            try:
                self._send_pending()
            except Exception as exc:
                print(f"Live Link control send thread error: {exc}")

    def _run_recv(self) -> None:
        while not self._stop.is_set():
            try:
                with self._lock:
                    server = self._server
                    clients = list(self._clients)
                rlist = []
                if server is not None:
                    rlist.append(server)
                rlist.extend(clients)
                if not rlist:
                    self._stop.wait(0.02)
                    continue
                try:
                    readable, _, _ = select.select(rlist, [], [], 0.05)
                except (OSError, ValueError):
                    # A socket may have been closed concurrently; drop invalid ones on next pass.
                    self._prune_closed_clients()
                    continue
                for sock in readable:
                    if sock is server:
                        self._accept_clients()
                    else:
                        self._read_client_commands(sock)
            except Exception as exc:
                print(f"Live Link control recv thread error: {exc}")

    def _prune_closed_clients(self) -> None:
        with self._lock:
            clients = tuple(self._clients)
        for client in clients:
            if client.fileno() < 0:
                self._remove_client(client)

    def _accept_clients(self) -> None:
        if self._server is None:
            return
        while True:
            try:
                client, _ = self._server.accept()
            except BlockingIOError:
                return
            except OSError:
                return
            client.setblocking(False)
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._lock:
                self._clients.add(client)
                self._client_buffers[client] = ""
                latest_ready = self._latest_ready
            if latest_ready is not None:
                self._send_raw_to_client(client, self._encode_message(latest_ready))

    @staticmethod
    def _encode_message(message: dict) -> bytes:
        return (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")

    def _send_raw_to_client(self, client, data: bytes) -> bool:
        try:
            with self._send_lock:
                client.sendall(data)
            return True
        except (ConnectionError, OSError):
            self._remove_client(client)
            return False

    def _remove_client(self, client):
        removed = False
        with self._lock:
            if client in self._clients:
                self._clients.discard(client)
                removed = True
            self._client_buffers.pop(client, None)
        if removed:
            self._disconnected_clients.put_nowait(client)
            try:
                client.close()
            except OSError:
                pass

    def send_to_client(self, client, message: dict) -> bool:
        if client is None:
            return False
        with self._lock:
            if client not in self._clients:
                return False
        return self._send_raw_to_client(client, self._encode_message(message))

    def pop_disconnected_clients(self) -> list:
        disconnected = []
        while True:
            try:
                disconnected.append(self._disconnected_clients.get_nowait())
            except queue.Empty:
                break
        return disconnected

    def _read_client_commands(self, client) -> None:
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
        with self._lock:
            if client not in self._client_buffers:
                return
            buffer = self._client_buffers.get(client, "") + chunk.decode("utf-8", errors="replace")
            lines = buffer.split("\n")
            self._client_buffers[client] = lines.pop()
        for line in lines:
            if not line.strip():
                continue
            try:
                command = json.loads(line)
                self._commands.put_nowait((client, command))
            except (json.JSONDecodeError, queue.Full):
                continue

    def next_command(self):
        _client, command = self.next_command_with_client()
        return command

    def next_command_with_client(self):
        try:
            return self._commands.get_nowait()
        except queue.Empty:
            return None, None

    def _send_pending(self) -> None:
        try:
            first_item = self._messages.get(timeout=0.05)
        except queue.Empty:
            return
        pending = [first_item]
        for _ in range(255):
            try:
                pending.append(self._messages.get_nowait())
            except queue.Empty:
                break

        with self._lock:
            clients = tuple(self._clients)
        if not clients:
            for item in pending:
                if isinstance(item, tuple):
                    with self._lock:
                        self._coalesced_messages.pop(item, None)
                        self._coalesced_pending.discard(item)
            return

        encoded_chunks = []
        for item in pending:
            if isinstance(item, tuple):
                with self._lock:
                    message = self._coalesced_messages.pop(item, None)
                    self._coalesced_pending.discard(item)
                if message is None:
                    continue
            else:
                message = item
            payload = message.pop("_payload", None)
            if payload:
                try:
                    message["shared_memory"] = self.ring.write(payload)
                except ValueError as exc:
                    print(f"Live Link skipped oversized payload: {exc}")
                    continue
            encoded_chunks.append(self._encode_message(message))
        if not encoded_chunks:
            return
        batch = b"".join(encoded_chunks)
        for client in clients:
            self._send_raw_to_client(client, batch)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        if self._recv_thread is not None:
            self._recv_thread.join(timeout=1.0)
        with self._lock:
            clients = tuple(self._clients)
            self._clients.clear()
        for client in clients:
            try:
                client.close()
            except OSError:
                pass
        if self._server is not None:
            self._server.close()
            self._server = None
