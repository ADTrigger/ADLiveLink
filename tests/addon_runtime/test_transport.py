"""Offline tests for transport queue, mailbox retention, and overflow recovery flags."""

from __future__ import annotations

import json
import time
import unittest
from unittest import mock
from uuid import uuid4

import _bootstrap  # noqa: F401  (installs bpy mock and package stubs)
from _bootstrap import load_module

transport = load_module("transport")


class MailboxStoreTests(unittest.TestCase):
    def make_store(self):
        store = transport.SharedMemoryMailboxStore(f"adll-test-{uuid4().hex}")
        self.addCleanup(store.close)
        return store

    def test_uncommitted_mailbox_retained_on_release_until_timeout(self):
        store = self.make_store()
        handle = store.begin_write("mesh-1", 16)
        # revision == 0: begin_write started, not committed yet.
        self.assertEqual(handle._mailbox.revision, 0)
        store.release("mesh-1")

        self.assertNotIn("mesh-1", store._mailboxes)
        self.assertEqual(len(store._retired), 1)
        memory, _deadline = store._retired[0]
        self.assertIsNotNone(memory._mmap, "uncommitted block must NOT be closed on release")

        # Writer can still fill and commit inside the retention window.
        handle.view[:] = b"0123456789abcdef"
        desc = handle.commit()
        self.assertEqual(desc["size"], 16)
        self.assertEqual(desc["revision"], 2)

        reader = transport.open_existing_readonly_shm(desc["name"], desc["total_size"])
        try:
            self.assertEqual(bytes(reader[transport.MAILBOX_HEADER_SIZE:transport.MAILBOX_HEADER_SIZE + 16]), b"0123456789abcdef")
        finally:
            reader.close()

        # Once the retention deadline passes (and views are released), _trim frees it.
        handle.view.release()
        mem_ref = store._retired[0][0]
        store._retired[0] = (mem_ref, time.monotonic() - 1.0)
        store._trim()
        self.assertEqual(store._retired, [])
        self.assertIsNone(mem_ref._mmap, "expired retired block must be closed after trim")

    def test_release_prefix_retires_only_matching_prefix(self):
        store = self.make_store()
        for key in ("image:u1:rgba8", "image:u1:rgba32f", "image:u1", "image:u2:rgba8", "mesh:m1"):
            store.write(key, b"payload")

        count = store.release_prefix("image:u1:")
        self.assertEqual(count, 2)
        self.assertEqual(
            set(store._mailboxes.keys()),
            {"image:u1", "image:u2:rgba8", "mesh:m1"},
        )
        self.assertEqual(len(store._retired), 2)
        self.assertEqual(store.release_prefix("image:missing:"), 0)
        self.assertEqual(store.release_prefix("image:"), 2)
        self.assertEqual(set(store._mailboxes), {"mesh:m1"})


class ControlChannelTests(unittest.TestCase):
    class _FakeClient:
        def close(self):
            pass

    def make_channel(self):
        ring = transport.SharedMemoryRingBuffer(4096, f"adll-ring-{uuid4().hex}")
        channel = transport.ControlChannel("127.0.0.1", 0, ring)
        self.addCleanup(lambda: channel.ring.close())
        self.addCleanup(channel.stop)
        return channel

    @staticmethod
    def decode_outgoing(channel, client) -> list[dict]:
        buf = bytes(channel._outgoing.get(client, b""))
        return [json.loads(line.decode("utf-8")) for line in buf.splitlines() if line]

    def test_snapshot_complete_broadcasts_after_batch_and_not_coalesced(self):
        channel = self.make_channel()
        self.assertNotIn("SCENE_SNAPSHOT_COMPLETE", transport.EVENT_TOPIC)

        client_geo = self._FakeClient()
        client_other = self._FakeClient()
        channel._clients.update({client_geo, client_other})
        channel._client_topics[client_geo] = frozenset({transport.TOPIC_RENDER_GEOMETRY})
        channel._client_topics[client_other] = frozenset({transport.TOPIC_UI_CONTEXT})
        channel._recompute_active_topics_locked()

        channel.publish({"event": "MESH_UPDATE", "mesh_uuid": "m1"}, b"abc")
        channel.publish({"event": "SCENE_SNAPSHOT_COMPLETE", "topics": ["render_geometry"]})

        with channel._lock:
            queued = list(channel._messages)
        # Non-coalesced dict appended at the tail (FIFO after MESH_UPDATE), not a (key, seq) token.
        self.assertEqual(len(queued), 2)
        self.assertIsInstance(queued[-1], dict)
        self.assertEqual(queued[-1]["event"], "SCENE_SNAPSHOT_COMPLETE")
        self.assertEqual(len(channel._coalesced_messages), 1)
        self.assertEqual(list(channel._coalesced_messages)[0][0], "MESH_UPDATE")

        channel._send_pending()
        geo_msgs = self.decode_outgoing(channel, client_geo)
        other_msgs = self.decode_outgoing(channel, client_other)

        # Untargeted COMPLETE is delivered to scene-topic subscribers (ui_context is one).
        self.assertEqual([m["event"] for m in other_msgs], ["SCENE_SNAPSHOT_COMPLETE"])
        self.assertEqual([m["event"] for m in geo_msgs], ["MESH_UPDATE", "SCENE_SNAPSHOT_COMPLETE"])
        # MESH_UPDATE payload went to its mailbox; client receipt can read it back.
        self.assertIn("shared_memory", geo_msgs[0])
        self.assertTrue(geo_msgs[0]["shared_memory"]["mailbox"])
        # topic None is not filtered out in _send_pending even with empty active topics.
        self.assertFalse(channel._messages)

    def test_target_client_delivery_is_fifo_and_private(self):
        channel = self.make_channel()
        target = self._FakeClient()
        other = self._FakeClient()
        non_scene = self._FakeClient()
        channel._clients.update({target, other, non_scene})
        channel._client_topics[target] = frozenset({transport.TOPIC_RENDER_GEOMETRY})
        channel._client_topics[other] = frozenset({transport.TOPIC_RENDER_GEOMETRY})
        channel._client_topics[non_scene] = frozenset({transport.TOPIC_APP_MESSAGE})
        channel._recompute_active_topics_locked()

        channel.publish({"event": "MESH_UPDATE", "mesh_uuid": "m1"}, b"abc")
        channel.publish({"event": "SCENE_SNAPSHOT_COMPLETE", "topics": ["render_geometry"]})
        channel.publish(
            {"event": "SCENE_SNAPSHOT_COMPLETE", "topics": ["render_geometry"]},
            target_client=target,
        )
        channel.publish(
            {"event": "SCENE_SNAPSHOT_COMPLETE", "topics": []},
            target_client=non_scene,
        )
        channel._send_pending()

        target_msgs = self.decode_outgoing(channel, target)
        other_msgs = self.decode_outgoing(channel, other)
        non_scene_msgs = self.decode_outgoing(channel, non_scene)
        self.assertEqual(
            [m["event"] for m in target_msgs],
            ["MESH_UPDATE", "SCENE_SNAPSHOT_COMPLETE", "SCENE_SNAPSHOT_COMPLETE"],
        )
        self.assertEqual([m["event"] for m in other_msgs], ["MESH_UPDATE", "SCENE_SNAPSHOT_COMPLETE"])
        self.assertEqual(len(non_scene_msgs), 1)
        self.assertEqual(non_scene_msgs[0]["event"], "SCENE_SNAPSHOT_COMPLETE")
        self.assertEqual(non_scene_msgs[0]["topics"], [])
        for m in target_msgs:
            self.assertNotIn("_target_client", m)

    def test_purge_events_removes_dict_and_coalesced_tokens(self):
        channel = self.make_channel()
        channel.publish({"event": "MESH_DELETE", "mesh_uuid": "a"})
        channel.publish({"event": "MESH_UPDATE", "mesh_uuid": "m1"}, coalesce_key=("MESH_UPDATE", "m1"))
        channel.publish({"event": "MESH_DELETE", "mesh_uuid": "b"}, coalesce_key=("MESH_DELETE", "b"))
        channel.publish({"event": "MESH_UPDATE", "mesh_uuid": "m1"}, coalesce_key=("MESH_UPDATE", "m1"))
        channel.publish({"event": "OBJECT_TRANSFORM", "object_uuid": "o1"})

        removed = channel.purge_events({"MESH_DELETE"})
        self.assertEqual(removed, 2)
        remaining = []
        with channel._lock:
            for item in channel._messages:
                if isinstance(item, tuple):
                    remaining.append(channel._coalesced_messages[item[0]][1]["event"])
                else:
                    remaining.append(item["event"])
        # Two tokens for MESH_UPDATE remain in the deque (one superseded placeholder, one live).
        self.assertEqual(remaining, ["MESH_UPDATE", "MESH_UPDATE", "OBJECT_TRANSFORM"])
        self.assertFalse(any(k[0] == "MESH_DELETE" for k in channel._coalesced_messages))
        self.assertIn(("MESH_UPDATE", "m1"), channel._coalesced_messages)
        self.assertEqual(channel.purge_events({"MESH_DELETE"}), 0)
        self.assertEqual(channel.purge_events(set()), 0)

    def test_publish_overflow_flag_on_drop_and_evict(self):
        channel = self.make_channel()
        # Avoid noisy drop logs and wake sockets; patch small queue limit.
        with mock.patch.object(transport, "MAX_PUBLISH_QUEUE_SIZE", 3):
            # Fill with 3 critical messages -> non-critical coalesced drop.
            for _ in range(3):
                channel.publish({"event": "OBJECT_DELETE", "object_uuid": "c"})
            self.assertFalse(channel.consume_publish_overflow())

            channel.publish({"event": "MESH_UPDATE", "mesh_uuid": "m1"})
            self.assertTrue(channel.consume_publish_overflow())
            self.assertFalse(channel.consume_publish_overflow())

            # Queue with 2 critical + 1 non-critical mesh update -> eviction of non-critical.
            channel._messages.clear()
            channel._coalesced_messages.clear()
            channel.publish({"event": "OBJECT_DELETE", "object_uuid": "c1"})
            channel.publish({"event": "OBJECT_DELETE", "object_uuid": "c2"})
            channel.publish({"event": "MESH_UPDATE", "mesh_uuid": "m2"})  # coalesced token
            self.assertFalse(channel.consume_publish_overflow())

            channel.publish({"event": "MATERIAL_DELETE", "material_uuid": "mat1"})
            self.assertTrue(channel.consume_publish_overflow())
            with channel._lock:
                self.assertFalse(any(k[0] == "MESH_UPDATE" for k in channel._coalesced_messages))

            # Non-full queue normal publish does not set overflow.
            channel._messages.clear()
            channel.consume_publish_overflow()
            channel.publish({"event": "MESH_UPDATE", "mesh_uuid": "m3"})
            self.assertFalse(channel.consume_publish_overflow())

    def test_image_delete_releases_mailboxes_before_topic_filter(self):
        channel = self.make_channel()
        channel.mailboxes.write("image:img1:rgba8", b"1234")
        channel.mailboxes.write("image:img1:rgba32f", b"12345678")
        channel.mailboxes.write("image:img1", b"legacy")
        channel.mailboxes.write("image:img2:rgba8", b"other")

        client = self._FakeClient()
        channel._clients.add(client)
        # Client only subscribes to ui_context; IMAGE_DELETE (render_instances) is filtered for them,
        # but local mailbox cleanup must still run.
        channel._client_topics[client] = frozenset({transport.TOPIC_UI_CONTEXT})
        channel._recompute_active_topics_locked()

        channel.publish({"event": "IMAGE_DELETE", "uuid": "img1"})  # also accepts legacy 'uuid' field
        channel._send_pending()
        self.assertEqual(set(channel.mailboxes._mailboxes), {"image:img2:rgba8"})
        self.assertEqual(bytes(channel._outgoing.get(client, b"")), b"")


if __name__ == "__main__":
    unittest.main()
