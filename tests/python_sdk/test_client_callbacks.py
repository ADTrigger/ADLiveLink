"""Tests for dedicated serial callback thread and callback self-deadlock elimination."""

from __future__ import annotations

from multiprocessing import shared_memory
from pathlib import Path
import queue
import struct
import sys
import threading
import time
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "python") not in sys.path:
    sys.path.insert(0, str(ROOT / "python"))

from adlivelink import LiveLinkClient  # noqa: E402
from _fake_server import FakeServer, recv_lines, send_json  # noqa: E402


class CallbackThreadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.servers: list[FakeServer] = []
        self.clients: list[LiveLinkClient] = []
        self.shms: list[shared_memory.SharedMemory] = []

    def tearDown(self) -> None:
        for c in self.clients:
            c.stop()
        for s in self.servers:
            s.close()
        for shm in self.shms:
            try:
                shm.close()
            except Exception:
                pass
            try:
                shm.unlink()
            except Exception:
                pass

    def _make_mailbox_shm(self, payload: bytes) -> dict:
        header = 64
        cap = header + len(payload)
        shm = shared_memory.SharedMemory(create=True, size=cap)
        self.shms.append(shm)
        shm.buf[header:header + len(payload)] = payload
        struct.pack_into("<QQ", shm.buf, 0, 2, len(payload))
        return {
            "name": shm.name,
            "offset": header,
            "size": len(payload),
            "total_size": cap,
            "mailbox": True,
            "revision": 2,
        }

    def test_read_image_pixels_inside_on_update_callback(self):
        pixels = np.arange(2 * 3 * 4, dtype=np.uint8).reshape(2, 3, 4)
        shm_desc = self._make_mailbox_shm(pixels.tobytes())
        result_q: queue.Queue = queue.Queue()
        cb_tid: list[int] = []

        def on_update(_rev):
            cb_tid.append(threading.get_ident())
            arr, meta = client.read_image_pixels("img-uuid", mode="rgba8", timeout=2.0)
            result_q.put((arr, meta))

        def handle(_srv, sock):
            def on_cmd(cmd):
                if cmd.get("event") == "READ_IMAGE_PIXELS":
                    send_json(sock, {
                        "event": "WRITE_ACK",
                        "command": "READ_IMAGE_PIXELS",
                        "ok": True,
                        "request_id": cmd.get("request_id"),
                        "result": {
                            "width": 3,
                            "height": 2,
                            "size": shm_desc["size"],
                            "shared_memory": shm_desc,
                        },
                    })

            recv_lines(sock, lambda: False, on_cmd)

        server = FakeServer(handle)
        self.servers.append(server)
        client = LiveLinkClient(host="127.0.0.1", port=server.port, on_update=on_update)
        self.clients.append(client)
        client.start()
        self.assertTrue(client.wait_for_ready(2.0))

        server.broadcast({"event": "VIEW_UPDATE", "projection": "PERSP"})
        arr, meta = result_q.get(timeout=3.0)
        self.assertIsNotNone(arr, meta)
        self.assertEqual(arr.shape, (2, 3, 4))
        np.testing.assert_array_equal(arr, pixels)
        # Callback ran on the dedicated worker thread (neither main nor receive thread).
        self.assertEqual(len(cb_tid), 1)
        self.assertNotEqual(cb_tid[0], threading.get_ident())
        self.assertIsNotNone(client._thread)
        # Worker thread id differs from receive thread (callback blocked on read_image_pixels
        # completed without receive thread self-deadlock, which already proves separation).

        client.stop()

    def test_stop_inside_callback_no_deadlock_and_threads_exit(self):
        errors: list[BaseException] = []
        called = threading.Event()

        def on_update(_rev):
            try:
                client.stop()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                called.set()

        server = FakeServer(lambda _s, sock: recv_lines(sock, lambda: False, lambda c: None))
        self.servers.append(server)
        client = LiveLinkClient(host="127.0.0.1", port=server.port, on_update=on_update)
        self.clients.append(client)
        # Pre-create write shared memory so we can verify it gets closed.
        with client._send_lock:
            client._ensure_write_shm(1024)
        self.assertIsNotNone(client._write_shm)

        client.start()
        self.assertTrue(client.wait_for_ready(2.0))
        server.broadcast({"event": "VIEW_UPDATE", "projection": "PERSP"})
        self.assertTrue(called.wait(3.0))

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            recv_th = client._thread
            cb_th = client._callback_thread
            if (recv_th is None or not recv_th.is_alive()) and (cb_th is None or not cb_th.is_alive()):
                break
            time.sleep(0.05)

        self.assertEqual(errors, [])
        self.assertTrue(client._thread is None or not client._thread.is_alive())
        self.assertTrue(client._callback_thread is None or not client._callback_thread.is_alive())
        self.assertIsNone(client._write_shm)

    def test_callback_exception_does_not_break_dispatch(self):
        seen: list[tuple[int, int]] = []
        first_started = threading.Event()
        done = threading.Event()

        def on_update(rev):
            seen.append((rev, threading.get_ident()))
            if len(seen) == 1:
                # Signal before raising: the first task has already been dequeued by
                # the callback worker, so a second notification cannot merge into it
                # inside the same recv batch or queue item.
                first_started.set()
                raise RuntimeError("boom in user callback")
            done.set()

        server = FakeServer(lambda _s, sock: recv_lines(sock, lambda: False, lambda c: None))
        self.servers.append(server)
        client = LiveLinkClient(host="127.0.0.1", port=server.port, on_update=on_update)
        self.clients.append(client)
        client.start()
        self.assertTrue(client.wait_for_ready(2.0))

        server.broadcast({"event": "VIEW_UPDATE", "projection": "PERSP"})
        self.assertTrue(first_started.wait(3.0))
        server.broadcast({"event": "VIEW_UPDATE", "projection": "ORTHO"})
        self.assertTrue(done.wait(3.0))
        self.assertEqual(len(seen), 2)
        # Serial order preserved on the single dedicated callback thread.
        self.assertEqual(seen[0][1], seen[1][1])
        self.assertNotEqual(seen[0][1], threading.get_ident())

    def test_restart_after_stop(self):
        revs: list[int] = []
        cv = threading.Condition()

        def on_update(rev):
            with cv:
                revs.append(rev)
                cv.notify_all()

        def handle(_srv, sock):
            recv_lines(sock, lambda: False, lambda c: None)

        server = FakeServer(handle)
        self.servers.append(server)
        client = LiveLinkClient(host="127.0.0.1", port=server.port, on_update=on_update)
        self.clients.append(client)

        for cycle in range(2):
            client.start()
            self.assertTrue(client.wait_for_ready(2.0))
            with cv:
                start_len = len(revs)
            server.broadcast({"event": "VIEW_UPDATE", "projection": "PERSP"})
            deadline = time.monotonic() + 2.0
            with cv:
                while len(revs) <= start_len and time.monotonic() < deadline:
                    cv.wait(timeout=0.05)
            self.assertGreater(len(revs), start_len, f"cycle {cycle} received no callback")
            client.stop()

    def test_write_ack_and_app_message_callbacks_on_worker_thread(self):
        ack_q: queue.Queue = queue.Queue()
        app_q: queue.Queue = queue.Queue()
        main_tid = threading.get_ident()

        def on_ack(ack):
            ack_q.put((ack.request_id, threading.get_ident()))

        def on_app(msg):
            app_q.put((msg.channel, msg.payload, threading.get_ident()))

        def handle(_srv, sock):
            send_json(sock, {"event": "WRITE_ACK", "command": "X", "ok": True, "request_id": "r-ack-1"})
            send_json(sock, {"event": "APP_MESSAGE", "channel": "ch", "payload": {"x": 1}, "request_id": "r-app-1"})
            recv_lines(sock, lambda: False, lambda c: None)

        server = FakeServer(handle)
        self.servers.append(server)
        client = LiveLinkClient(
            host="127.0.0.1",
            port=server.port,
            on_write_ack=on_ack,
            on_app_message=on_app,
        )
        self.clients.append(client)
        client.start()
        rid, tid_ack = ack_q.get(timeout=2.0)
        ch, payload, tid_app = app_q.get(timeout=2.0)
        self.assertEqual(rid, "r-ack-1")
        self.assertEqual(ch, "ch")
        self.assertEqual(payload, {"x": 1})
        self.assertNotEqual(tid_ack, main_tid)
        self.assertEqual(tid_ack, tid_app)
        # write_ack still stored in _acks for wait_for_ack compatibility
        self.assertIsNotNone(client.wait_for_ack("r-ack-1", timeout=0.5))


if __name__ == "__main__":
    unittest.main()
