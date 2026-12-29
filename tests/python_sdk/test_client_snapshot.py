"""Tests for wait_for_snapshot() complete-snapshot semantics."""

from __future__ import annotations

from pathlib import Path
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "python") not in sys.path:
    sys.path.insert(0, str(ROOT / "python"))

from adlivelink import LiveLinkClient  # noqa: E402
from _fake_server import FakeServer, recv_lines, send_json  # noqa: E402


class SnapshotSemanticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.servers: list[FakeServer] = []
        self.clients: list[LiveLinkClient] = []

    def tearDown(self) -> None:
        for c in self.clients:
            c.stop()
        for s in self.servers:
            s.close()

    def _make_server(self, socks: list | None = None, cmds: list | None = None, cv: threading.Condition | None = None):
        def handle(_srv, sock):
            if socks is not None:
                socks.append(sock)

            def on_cmd(cmd):
                if cmds is not None:
                    with cv:
                        cmds.append(cmd)
                        cv.notify_all()

            recv_lines(sock, lambda: False, on_cmd)

        server = FakeServer(handle)
        self.servers.append(server)
        return server

    def test_view_update_alone_does_not_complete_snapshot(self):
        socks: list = []
        server = self._make_server(socks=socks)
        client = LiveLinkClient(host="127.0.0.1", port=server.port)
        self.clients.append(client)
        client.start()
        self.assertTrue(client.wait_for_ready(2.0))
        deadline = time.monotonic() + 2.0
        while not socks and time.monotonic() < deadline:
            time.sleep(0.01)
        sock = socks[0]

        send_json(sock, {"event": "VIEW_UPDATE", "source": "test", "projection": "PERSP"})
        # Give the client enough time to consume and apply VIEW_UPDATE.
        time.sleep(0.1)
        self.assertFalse(client.wait_for_snapshot(0.2))
        rev_before = client.revision

        send_json(sock, {"event": "SCENE_SNAPSHOT_COMPLETE", "topics": ["viewport"]})
        self.assertTrue(client.wait_for_snapshot(1.0))
        self.assertEqual(client.revision, rev_before)  # complete marker does not bump revision

    def test_request_snapshot_resets_and_waits_for_next_complete(self):
        socks: list = []
        server = self._make_server(socks=socks)
        client = LiveLinkClient(host="127.0.0.1", port=server.port)
        self.clients.append(client)
        client.start()
        self.assertTrue(client.wait_for_ready(2.0))
        sock = socks[0]
        send_json(sock, {"event": "SCENE_SNAPSHOT_COMPLETE", "topics": []})
        self.assertTrue(client.wait_for_snapshot(1.0))

        client.request_snapshot()
        self.assertFalse(client.wait_for_snapshot(0.2))

        send_json(sock, {"event": "SCENE_SNAPSHOT_COMPLETE", "topics": []})
        self.assertTrue(client.wait_for_snapshot(1.0))

        # Also allowed when never connected: no error, flag stays cleared.
        offline_client = LiveLinkClient(host="127.0.0.1", port=server.port)
        offline_client.request_snapshot()
        self.assertFalse(offline_client.wait_for_snapshot(0.05))

    def test_set_subscriptions_clears_and_rearms_snapshot(self):
        cmds: list[dict] = []
        cv = threading.Condition()
        socks: list = []
        server = self._make_server(socks=socks, cmds=cmds, cv=cv)
        client = LiveLinkClient(
            host="127.0.0.1",
            port=server.port,
            subscriptions=["viewport", "scene_meta"],
        )
        self.clients.append(client)
        client.start()
        self.assertTrue(client.wait_for_ready(2.0))
        sock = socks[0]
        send_json(sock, {"event": "SCENE_UPDATE", "frame_current": 7, "scene_uuid": "s1"})
        send_json(sock, {"event": "SCENE_SNAPSHOT_COMPLETE", "topics": ["viewport", "scene_meta"]})
        self.assertTrue(client.wait_for_snapshot(1.0))
        self.assertEqual(client.snapshot().scene_info.scene_uuid, "s1")

        # Removing scene topics prunes local scene data, but remaining subscribed data
        # is still current, so snapshot-ready state stays valid without a new snapshot.
        with cv:
            cmds.clear()
        self.assertTrue(client.set_subscriptions(["viewport"]))
        self.assertTrue(client.wait_for_snapshot(0.2))
        self.assertIsNone(client.snapshot().scene_info)

        # Re-adding a scene topic triggers request_snapshot and waits for new COMPLETE.
        self.assertTrue(client.set_subscriptions(["viewport", "scene_meta"]))
        deadline = time.monotonic() + 2.0
        with cv:
            while not any(c.get("event") == "REQUEST_SNAPSHOT" for c in cmds):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                cv.wait(timeout=remaining)
        self.assertTrue(any(c.get("event") == "REQUEST_SNAPSHOT" for c in cmds))
        self.assertFalse(client.wait_for_snapshot(0.2))

        send_json(sock, {"event": "VIEW_UPDATE", "projection": "ORTHO"})
        time.sleep(0.05)
        self.assertFalse(client.wait_for_snapshot(0.2))
        send_json(sock, {"event": "SCENE_SNAPSHOT_COMPLETE", "topics": ["viewport", "scene_meta"]})
        self.assertTrue(client.wait_for_snapshot(1.0))


if __name__ == "__main__":
    unittest.main()
