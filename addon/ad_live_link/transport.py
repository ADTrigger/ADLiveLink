"""Loopback control channel and shared-memory ring buffer."""

from __future__ import annotations

import json
import queue
import socket
import threading
from multiprocessing import shared_memory


class SharedMemoryRingBuffer:
    """Byte-level circular ring buffer backed by shared memory (16-byte aligned writes)."""

    ALIGNMENT = 16

    def __init__(self, total_size: int, name: str):
        self.total_size = int(total_size)
        self._memory = shared_memory.SharedMemory(name=name, create=True, size=self.total_size)
        self._write_offset = 0
        self._sequence = 0
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return self._memory.name

    def write(self, payload: bytes | bytearray | memoryview) -> dict:
        size = len(payload)
        if size > self.total_size:
            raise ValueError(f"Payload is larger than shared-memory buffer: {size} > {self.total_size}")
        aligned_size = (size + self.ALIGNMENT - 1) & ~(self.ALIGNMENT - 1)
        with self._lock:
            if self._write_offset + aligned_size > self.total_size:
                self._write_offset = 0
            offset = self._write_offset
            self._write_offset = offset + aligned_size
            slot = self._sequence
            self._sequence += 1
            self._memory.buf[offset:offset + size] = payload
        return {"slot": slot, "offset": offset, "size": size}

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
        self.port = None
        self._server = None
        self._clients = set()
        self._client_buffers = {}
        self._messages = queue.Queue()
        self._coalesced_messages = {}
        self._coalesced_pending = set()
        self._commands = queue.Queue(maxsize=128)
        self._latest_ready = None
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()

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
        self._thread = threading.Thread(target=self._run, name="live-link-control", daemon=True)
        self._thread.start()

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

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._accept_clients()
                self._read_commands()
                self._send_pending()
            except Exception as exc:
                print(f"Live Link control thread error: {exc}")

    def _accept_clients(self) -> None:
        if self._server is None:
            return
        try:
            client, _ = self._server.accept()
        except BlockingIOError:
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
            client.sendall(data)
            return True
        except (ConnectionError, OSError):
            self._remove_client(client)
            return False

    def _remove_client(self, client):
        with self._lock:
            self._clients.discard(client)
            self._client_buffers.pop(client, None)
        client.close()

    def _read_commands(self):
        with self._lock:
            clients = tuple(self._clients)
        for client in clients:
            try:
                chunk = client.recv(4096)
            except BlockingIOError:
                continue
            except OSError:
                self._remove_client(client)
                continue
            if not chunk:
                self._remove_client(client)
                continue
            with self._lock:
                buffer = self._client_buffers.get(client, "") + chunk.decode("utf-8", errors="replace")
                lines = buffer.split("\n")
                self._client_buffers[client] = lines.pop()
            for line in lines:
                try:
                    command = json.loads(line)
                    self._commands.put_nowait(command)
                except (json.JSONDecodeError, queue.Full):
                    continue

    def next_command(self):
        try:
            return self._commands.get_nowait()
        except queue.Empty:
            return None

    def _send_pending(self) -> None:
        try:
            first_item = self._messages.get(timeout=0.01)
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
        with self._lock:
            clients = tuple(self._clients)
            self._clients.clear()
        for client in clients:
            client.close()
        if self._server is not None:
            self._server.close()
            self._server = None
