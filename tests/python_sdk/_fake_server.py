"""Local fake TCP server for ADLiveLink Python SDK tests (no external deps)."""

from __future__ import annotations

import json
import socket
import threading
import time


class FakeServer:
    """Threaded JSONL TCP server. Each accepted socket is handled by ``handle_conn(server, conn, sock)``."""

    def __init__(self, handle_conn, *, send_ready: bool = True, ready_payload: dict | None = None):
        self.handle_conn = handle_conn
        self.send_ready = send_ready
        self.ready_payload = ready_payload or {}
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._running = True
        self._threads: list[threading.Thread] = []
        self._conns: list[socket.socket] = []
        self.accepted_count = 0
        self._lock = threading.Lock()
        self.accept_cv = threading.Condition(self._lock)
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()

    def _accept_loop(self) -> None:
        while self._running:
            try:
                sock, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                if not self._running:
                    sock.close()
                    break
                self._conns.append(sock)
                self.accepted_count += 1
                self.accept_cv.notify_all()
            t = threading.Thread(target=self._serve_one, args=(sock,), daemon=True)
            self._threads.append(t)
            t.start()

    def _serve_one(self, sock: socket.socket) -> None:
        try:
            if self.send_ready:
                payload = {"event": "READY", "protocol_version": 2}
                payload.update(self.ready_payload)
                send_json(sock, payload)
            self.handle_conn(self, sock)
        except Exception:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def current_clients(self) -> list[socket.socket]:
        with self._lock:
            return list(self._conns)

    def broadcast(self, msg: dict) -> None:
        for s in self.current_clients():
            try:
                send_json(s, msg)
            except OSError:
                pass

    def drop_all_clients(self) -> None:
        for s in self.current_clients():
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass

    def wait_for_connections(self, count: int, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        with self.accept_cv:
            while self.accepted_count < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self.accept_cv.wait(timeout=remaining)
            return True

    def close(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except OSError:
            pass
        self.drop_all_clients()
        self.thread.join(timeout=2.0)


def send_json(sock: socket.socket, msg: dict) -> None:
    data = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
    sock.sendall(data)


def recv_lines(sock: socket.socket, stop_flag, on_command, timeout: float = 0.2) -> None:
    """Read JSONL commands from client until socket closes or stop_flag() is True."""
    sock.settimeout(timeout)
    buf = b""
    while not stop_flag():
        try:
            chunk = sock.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            return
        if not chunk:
            return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if not line.strip():
                continue
            try:
                cmd = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            on_command(cmd)
