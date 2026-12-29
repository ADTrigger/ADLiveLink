"""Tests for session stickiness, READY timeout, request IDs, large text, ACK cleanup."""

from __future__ import annotations

from multiprocessing import shared_memory
from pathlib import Path
import json
import socket
import sys
import threading
import time
import unittest
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "python") not in sys.path:
    sys.path.insert(0, str(ROOT / "python"))

from adlivelink import LiveLinkClient, SessionInfo  # noqa: E402
from adlivelink import client as client_mod  # noqa: E402
from _fake_server import FakeServer, recv_lines, send_json  # noqa: E402


class SessionStickinessAndReadyTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.servers: list[FakeServer] = []
        self.clients: list[LiveLinkClient] = []

    def tearDown(self) -> None:
        for c in self.clients:
            c.stop()
        for s in self.servers:
            s.close()

    def test_reconnect_sticks_to_switched_session_b(self):
        socks_a: list[socket.socket] = []
        socks_b: list[socket.socket] = []
        server_a = FakeServer(lambda _s, sock: (socks_a.append(sock), recv_lines(sock, lambda: False, lambda c: None)))
        server_b = FakeServer(lambda _s, sock: (socks_b.append(sock), recv_lines(sock, lambda: False, lambda c: None)))
        self.servers.extend([server_a, server_b])
        sess_a = SessionInfo(pid=11101, host="127.0.0.1", port=server_a.port, started_at=1.0)
        sess_b = SessionInfo(pid=22202, host="127.0.0.1", port=server_b.port, started_at=2.0)

        with mock.patch.object(client_mod, "discover_sessions", return_value=[sess_a, sess_b]):
            client = LiveLinkClient()
            self.clients.append(client)
            client.start()
            self.assertTrue(client.wait_for_ready(2.0))
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if client.active_session and client.active_session.port == server_a.port:
                    break
                time.sleep(0.02)
            self.assertEqual(client.active_session.port, server_a.port)

            # Switch to B (index 1)
            client.switch_to(1)
            self.assertTrue(server_b.wait_for_connections(1, timeout=3.0))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and len(socks_b) < 1:
                time.sleep(0.02)
            time.sleep(0.3)
            self.assertEqual(client.active_session.port, server_b.port)
            b_accepts_before_drop = server_b.accepted_count
            a_accepts_before_drop = server_a.accepted_count

            # Non-switching disconnect from B: client must prefer reconnecting to B, not A.
            socks_b[-1].close()
            self.assertTrue(server_b.wait_for_connections(b_accepts_before_drop + 1, timeout=3.0))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and len(socks_b) < 2:
                time.sleep(0.02)
            time.sleep(0.3)
            self.assertEqual(client.active_session.port, server_b.port)
            self.assertEqual(server_a.accepted_count, a_accepts_before_drop)

    def test_ready_handshake_timeout_fails_over_to_other_session(self):
        silent_conns: list[socket.socket] = []

        def silent_handle(_srv, sock):
            silent_conns.append(sock)
            # Never send READY; just drain until client disconnects.
            sock.settimeout(0.2)
            try:
                while True:
                    try:
                        data = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not data:
                        return
            except OSError:
                return

        silent_server = FakeServer(silent_handle, send_ready=False)
        healthy_server = FakeServer(lambda _s, sock: recv_lines(sock, lambda: False, lambda c: None))
        self.servers.extend([silent_server, healthy_server])
        sess_silent = SessionInfo(pid=33301, host="127.0.0.1", port=silent_server.port, started_at=1.0)
        sess_ok = SessionInfo(pid=33302, host="127.0.0.1", port=healthy_server.port, started_at=2.0)

        with mock.patch.object(client_mod, "discover_sessions", return_value=[sess_silent, sess_ok]):
            client = LiveLinkClient(ready_timeout=0.4)
            self.clients.append(client)
            client.start()
            # Initially TCP-connects to silent server (connected=True at TCP level, but not ready).
            self.assertTrue(silent_server.wait_for_connections(1, timeout=2.0))
            self.assertFalse(client.wait_for_ready(0.3))
            # Within ready_timeout + slack it must drop the silent socket and fail over to healthy server.
            self.assertTrue(client.wait_for_ready(2.5))
            self.assertTrue(client.connected)
            self.assertEqual(client.active_session.port, healthy_server.port)
            self.assertGreaterEqual(healthy_server.accepted_count, 1)


class CommandAndAckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.servers: list[FakeServer] = []
        self.clients: list[LiveLinkClient] = []

    def tearDown(self) -> None:
        for c in self.clients:
            c.stop()
        for s in self.servers:
            s.close()

    def _connect_pair(self, on_cmd=None):
        cmds: list[dict] = []
        cv = threading.Condition()

        def handle(_srv, sock):
            def cb(cmd):
                with cv:
                    cmds.append(cmd)
                    cv.notify_all()
                if on_cmd is not None:
                    on_cmd(sock, cmd)

            recv_lines(sock, lambda: False, cb)

        server = FakeServer(handle)
        self.servers.append(server)
        client = LiveLinkClient(host="127.0.0.1", port=server.port)
        self.clients.append(client)
        client.start()
        self.assertTrue(client.wait_for_ready(2.0))
        return client, cmds, cv

    def _wait_cmd(self, cmds, cv, event: str, timeout: float = 2.0) -> dict:
        deadline = time.monotonic() + timeout
        with cv:
            while True:
                for c in cmds:
                    if c.get("event") == event:
                        return c
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.fail(f"Timed out waiting for command {event}; got {[x.get('event') for x in cmds]}")
                cv.wait(timeout=remaining)

    def test_read_rna_property_returns_request_id_str(self):
        def on_cmd(sock, cmd):
            if cmd.get("event") == "READ_RNA_PROPERTY":
                send_json(sock, {
                    "event": "WRITE_ACK",
                    "command": "READ_RNA_PROPERTY",
                    "ok": True,
                    "request_id": cmd["request_id"],
                    "result": [1.0, 2.0, 3.0],
                })

        client, _cmds, _cv = self._connect_pair(on_cmd)
        rid = client.read_rna_property("OBJECT", "obj-1", "location")
        self.assertIsInstance(rid, str)
        self.assertTrue(rid)
        if client.read_rna_property("OBJECT", "obj-1", "location"):
            pass
        else:
            self.fail("truthy check failed")
        ack = client.wait_for_ack(rid, timeout=2.0)
        self.assertIsNotNone(ack)
        self.assertEqual(ack.result, [1.0, 2.0, 3.0])

        offline = LiveLinkClient(host="127.0.0.1", port=1)
        failed = offline.read_rna_property("OBJECT", "obj-1", "location")
        self.assertEqual(failed, "")
        self.assertFalse(failed)

    def test_write_text_block_large_uses_shared_memory_small_inline(self):
        held_acks: list[tuple] = []

        def on_cmd(sock, cmd):
            # Like real Blender, do NOT send ACK until the server has consumed the
            # shared-memory payload: ACK triggers client-side block release.
            if cmd.get("event") == "WRITE_TEXT_BLOCK" and cmd.get("request_id"):
                held_acks.append((sock, cmd.get("request_id", "")))

        client, cmds, cv = self._connect_pair(on_cmd)
        small_ok = client.write_text_block("small.txt", "hello world")
        self.assertTrue(small_ok)
        small_cmd = self._wait_cmd(cmds, cv, "WRITE_TEXT_BLOCK")
        self.assertEqual(small_cmd["text"], "hello world")
        self.assertNotIn("shared_memory", small_cmd)

        big_text = "汉字测试 abcdefghij \"\\\n" * 40000  # UTF-8 > 500 KiB
        self.assertGreater(len(big_text.encode("utf-8")), client_mod.LARGE_WRITE_THRESHOLD)
        with cv:
            cmds.clear()
        self.assertTrue(client.write_text_block("big.txt", big_text, request_id="req-big-1"))
        big_cmd = self._wait_cmd(cmds, cv, "WRITE_TEXT_BLOCK")
        self.assertNotIn("text", big_cmd)
        self.assertEqual(big_cmd["request_id"], "req-big-1")
        self.assertIn("shared_memory", big_cmd)
        line_bytes = (json.dumps(big_cmd, separators=(",", ":")) + "\n").encode("utf-8")
        self.assertLess(len(line_bytes), 1024 * 1024)

        # Read staged payload back via descriptor before ACK releases it.
        desc = big_cmd["shared_memory"]
        reader = shared_memory.SharedMemory(name=desc["name"], create=False)
        try:
            got = bytes(reader.buf[desc["offset"]:desc["offset"] + desc["size"]])
        finally:
            reader.close()
        self.assertEqual(got.decode("utf-8"), big_text)

        def pop_held():
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if held_acks:
                    return held_acks.pop(0)
                time.sleep(0.005)
            self.fail("Timed out waiting for server-side held ACK entry")

        # Now simulate server finishing consumption and sending ACK.
        ack_sock, ack_rid = pop_held()
        self.assertEqual(ack_rid, "req-big-1")
        send_json(ack_sock, {
            "event": "WRITE_ACK",
            "command": "WRITE_TEXT_BLOCK",
            "ok": True,
            "request_id": ack_rid,
        })
        ack = client.wait_for_ack("req-big-1", timeout=2.0)
        self.assertIsNotNone(ack)
        self.assertTrue(ack.ok)
        # Block should be released client-side after ACK consumption.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and "req-big-1" in client._write_blobs:
            time.sleep(0.01)
        self.assertNotIn("req-big-1", client._write_blobs)

        # Auto-generated request_id when caller omits one
        with cv:
            cmds.clear()
        self.assertTrue(client.write_text_block("big2.txt", big_text))
        big2 = self._wait_cmd(cmds, cv, "WRITE_TEXT_BLOCK")
        self.assertTrue(big2.get("request_id"))
        self.assertIn("shared_memory", big2)
        ack_sock2, ack_rid2 = pop_held()
        send_json(ack_sock2, {
            "event": "WRITE_ACK",
            "command": "WRITE_TEXT_BLOCK",
            "ok": True,
            "request_id": ack_rid2,
        })
        client.wait_for_ack(big2["request_id"], timeout=2.0)

    def test_duplicate_inflight_request_id_rejected_but_reusable_after_ack(self):
        def on_cmd(sock, cmd):
            # Deliberately do not ACK until instructed (we manually send ACK later).
            pass

        client, _cmds, _cv = self._connect_pair(on_cmd)
        big = b"x" * (client_mod.LARGE_WRITE_THRESHOLD + 10)
        cmd1 = {"request_id": "dup-rid"}
        client._stage_payload(cmd1, big)
        self.assertIn("shared_memory", cmd1)
        # First blob still tracked; second attempt with same rid must fail without closing first.
        with self.assertRaises(ValueError):
            client._stage_payload({"request_id": "dup-rid"}, big)

        # Ring path duplicate check too
        small_cmd = {"request_id": "dup-ring"}
        client._stage_payload(small_cmd, b"small-payload")
        with self.assertRaises(ValueError):
            client._stage_payload({"request_id": "dup-ring"}, b"other-payload")

        # Simulate ACKs arriving -> releases both -> rid can be reused.
        with client._ack_cond:
            from adlivelink.types import WriteAck
            client._acks["dup-rid"] = WriteAck(command="WRITE_TEXT_BLOCK", ok=True, request_id="dup-rid")
            client._release_write_blob("dup-rid")
            client._release_write_blob("dup-ring")
            client._ack_cond.notify_all()
        reused = {"request_id": "dup-rid"}
        client._stage_payload(reused, big)
        self.assertIn("shared_memory", reused)
        client._release_write_blob("dup-rid")

    def test_acks_cleared_on_disconnect(self):
        def on_cmd(sock, cmd):
            if cmd.get("event") == "PING_TEST":
                send_json(sock, {"event": "WRITE_ACK", "command": "X", "ok": True, "request_id": "old-ack"})

        client, _cmds, _cv = self._connect_pair(on_cmd)
        client._send_command({"event": "PING_TEST"})
        deadline = time.monotonic() + 2.0
        while "old-ack" not in client._acks and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIn("old-ack", client._acks)

        # Drop connection without stop(); reconnect occurs and stale ACK is wiped.
        for s in self.servers:
            s.drop_all_clients()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (client._ready_event.is_set() or client.connected):
            time.sleep(0.01)
        self.assertTrue(client.wait_for_ready(2.0))
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and client._acks:
            time.sleep(0.02)
        self.assertNotIn("old-ack", client._acks)
        self.assertIsNone(client.wait_for_ack("old-ack", timeout=0.1))


if __name__ == "__main__":
    unittest.main()
