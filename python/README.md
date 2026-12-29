# adlivelink

ADLiveLink Python SDK for live bidirectional Blender streaming and offline `.blend` scene loading.

See the repository root `README.md` and `protocol/PROTOCOL.md` for full documentation.

Key behaviors of `LiveLinkClient` and `load_blend`:

- `wait_for_snapshot()` waits for the server's `SCENE_SNAPSHOT_COMPLETE` batch barrier after `READY`, not for an arbitrary first event. Explicit `request_snapshot()` barriers are delivered to the requesting client in batch FIFO order; removing subscriptions keeps the current snapshot-ready flag.
- `MeshData` decodes all 12 binary mesh sections, including `prim_quads` (`uint32 (T, 4)`), `has_tangents`/`tangents` (`float32 (L, 4)`), and `generic_attributes` (`dict[str, GenericAttributeData]`).
- User callbacks run serially on a dedicated callback thread, so `read_image_pixels()` / `wait_for_ack()` / `stop()` are safe to call inside callbacks.
- `read_rna_property(...)` returns its `request_id` string (auto-generated if omitted; `""` on send failure) for `wait_for_ack(request_id)`.
- `snapshot()` returns field-shallow copies with shared numpy arrays; pass `deep=True` to copy arrays. Positions-only mesh updates clear stale `normals` (shape `(0, 3)`), so recompute normals or wait for a full mesh update.
- Large `write_text_block()` payloads (>= 256 KiB UTF-8) are staged via shared memory automatically.
- Offline `load_blend()` uses deterministic UUID5 identifiers (written only to headless in-memory datablocks, never saving the `.blend`) and cleans up temporary memmap files on normal release and on interpreter exit. Optional fields such as `images`, armature bone tables, material texture lists, and multi-UV layer maps are not populated offline.
