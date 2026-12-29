# ADLiveLink Protocol v2 Specification

ADLiveLink uses a dual-channel local IPC architecture:
- **Control Channel**: Loopback TCP (`127.0.0.1`, default port `8765`, sequential fallback `8766`, `8767`, ... for additional Blender instances), newline-delimited JSON (`JSONL`, UTF-8, `TCP_NODELAY`).
- **Data Channel**: Windows Named Shared Memory. Mesh payloads travel in per-mesh mailbox blocks guarded by a seqlock; other payloads use a ring buffer (size advertised in `READY.shared_memory_size`, 64 MiB by default, configurable in the add-on preferences, 16-byte aligned writes, read-only multi-reader). See §5.
- **Session Discovery**: `%TEMP%\adev-live-link\sessions\<pid>.json`.

## 1. Session File Format
Each active Blender instance writes `<pid>.json`:
```json
{
  "pid": 12345,
  "host": "127.0.0.1",
  "port": 8765,
  "shared_memory": "ad-live-link-<uuid>",
  "blend_file": "D:\\path\\to\\project.blend",
  "blend_name": "project.blend",
  "scene_name": "Scene",
  "started_at": 1797139307.43,
  "updated_at": 1797139307.43
}
```

## 2. Control Events (Blender -> Client)
| Event | Key Fields | Shared Memory Payload |
|---|---|---|
| `READY` | `protocol_version` (2), `control_host`, `control_port`, `shared_memory`, `shared_memory_size` (bytes; clients must map exactly this size), optional `capabilities` (e.g. `["app_message", "subscriptions", "extended_lights", "camera_dof", "instance_visibility", "native_shader_trees"]`) | None |
| `SCENE_LOADED` | — (delivered to any client subscribed to at least one scene topic, including opt-in `native_shader_trees`; client should clear prior scene state) | None |
| `VIEW_UPDATE` | `source`, `projection` (`PERSP`/`ORTHO`), `matrix_world` (`float[16]` row-major), optional `projection_matrix` (`float[16]` row-major OpenGL NDC), `fov_degrees`, `lens_mm`, `sensor_width_mm`, `sensor_height_mm`, `sensor_fit`, `shift_x`, `shift_y`, `ortho_scale`, `clip_start`, `clip_end`, optional `dof` (`{use_dof, focus_distance, aperture_fstop, aperture_blades, aperture_rotation, aperture_ratio}`) | None |
| `MESH_UPDATE` | `mesh_uuid`, `mesh` (`vertex_count`, `index_count`, `triangle_count`, `loop_count`, `has_uv`, `per_corner_normals`, `*_bytes`), `shared_memory` (`name`, `offset`, `size`, `total_size`, `mailbox`, `revision`) | Contiguous little-endian binary layout (up to 12 sections, see §4). Mailbox key is `<mesh_uuid>`. |
| `MESH_VERTICES_UPDATE` | `mesh_uuid`, `vertex_count`, `coordinates_bytes`, `shared_memory` (`name`, `offset`, `size`, `total_size`, `mailbox`, `revision`) | `float32[V*3]` positions only. Uses a **separate** mailbox key `<mesh_uuid>:verts`; clients invalidate cached normals (treat normals as unavailable / recompute) and request snapshot recovery if the mesh is unknown or its vertex count differs. |
| `MESH_DELETE` | `mesh_uuid` | None |
| `INSTANCE_UPDATE` | `object_uuid`, `source_uuid`, `mesh_uuid`, `is_instance`, `object_type`, `name`, `material_uuids`, `collections`, `visibility_flags` (6-bit mask: CAM/DIFF/GLOSSY/TRANS/VOL/SHADOW), `is_shadow_catcher`, `is_holdout`, `visible_viewport`, `visible_render`, `matrix_world` | None |
| `OBJECT_TRANSFORM` | `object_uuid`, `matrix_world` | None |
| `OBJECT_MODIFIERS_UPDATE` | `object_uuid`, `object_name`, `modifiers` (`[{index, name, type, show_viewport, show_render, show_in_editmode, show_on_cage, is_active, properties, optional node_group_uuid/node_group_name/node_inputs}]`) | None |
| `OBJECT_DELETE` | `object_uuid` | None |
| `MATERIAL_UPDATE` | `material_uuid`, `name`, `base_color` (`float[4]`), `metallic`, `roughness`, `use_nodes`, `surface_render_method`, `use_backface_culling`, `displacement_method`, `pass_index`, `textures` (`[{node_name, image_uuid, image_name, colorspace, projection, extension}]`), `custom_properties` (`dict`) | None |
| `MATERIAL_TREE_UPDATE` | (opt-in topic `native_shader_trees`) `material_uuid`, `name`, `use_nodes`, `surface_render_method`, `use_backface_culling`, `displacement_method`, `nodes` (flattened DAG nodes), `links` (flattened DAG links) | None |
| `MATERIAL_DELETE` | `material_uuid` | None |
| `IMAGE_UPDATE` | `image_uuid`, `name`, `filepath`, `filepath_raw`, `source`, `file_format`, `width`, `height`, `channels`, `is_float`, `packed`, `colorspace`, `alpha_mode` | None (index metadata only; use `READ_IMAGE_PIXELS` for pixels) |
| `IMAGE_DELETE` | `image_uuid` | None |
| `ARMATURE_UPDATE` | `object_uuid`, `data_uuid`, `name`, `matrix_world` (`float[16]`), `bones` (`[{name, parent, use_deform, head[3], tail[3], rest_matrix[16], pose_matrix[16]}]`) | None |
| `ARMATURE_DELETE` | `object_uuid` | None |
| `UI_CONTEXT_UPDATE` | `mode`, `workspace`, `active_object_uuid`, `active_object_name`, `selected_object_uuids`, `active_material_index`, `active_material_uuid`, `active_modifier`, `active_shape_key`, `active_vertex_group`, `active_uv_layer`, `active_color_attribute`, `active_bone`, `selected_bones`, `properties_tabs`, `node_editor` (`{tree_type, tree_name, active_node, selected_nodes}` or `null`) | None |
| `WRITE_ACK` | `command`, `ok` (`bool`), `uuid`, optional `request_id`, optional `error`, optional `result` (any JSON), optional `stdout` (sent only to requesting client) | None |
| `WORLD_CLEARED` | — | None (the active scene no longer has a World; clients should drop their environment instead of keeping the previous one) |
| `LIGHT_UPDATE` | `object_uuid`, `data_uuid`, `name`, `light_type`, `color` (`float[3]`), `energy`, `exposure`, `normalize`, `use_shadow`, `use_custom_distance`, `cutoff_distance`, `diffuse_factor`, `specular_factor`, `transmission_factor`, `volume_factor`, `visible_viewport`, `visible_render`, `matrix_world`, type-specific params (`shadow_soft_size`, `use_soft_falloff`, `angle`, `spot_size`, `spot_blend`, `shape`, `size`, `size_y`, `spread`, `is_portal`), optional light linking (`light_link_mode`, `light_link_uuids`, `shadow_link_mode`, `shadow_link_uuids`) | None |
| `LIGHT_DELETE` | `object_uuid` | None |
| `WORLD_UPDATE` | `world_uuid`, `name`, `color` (`float[3]`), `strength`, `environment_texture`, `environment_image_uuid`, `environment_projection`, `environment_rotation` (`float[3]`), `environment_scale` (`float[3]`), optional `camera_bg_color` (`float[3]`), `camera_bg_strength` | None |
| `SCENE_UPDATE` | `scene_uuid`, `name`, `fps`, `fps_base`, `effective_fps`, `frame_current`, `frame_subframe`, `frame_start`, `frame_end`, `frame_step`, `frame_count`, `duration_seconds`, `use_preview_range`, `frame_preview_start`, `frame_preview_end`, `resolution_x`, `resolution_y`, `resolution_percentage`, `pixel_aspect_x`, `pixel_aspect_y`, `render_engine`, `active_camera_uuid`, `unit_system`, `unit_scale_length`, `view_transform`, `look`, `exposure`, `gamma`, `use_motion_blur`, `motion_blur_shutter`, `motion_blur_position`, `custom_properties` (`dict`) | None |
| `SCENE_OBJECT_UPDATE` | `object_uuid`, `object_type`, `name`, `data_uuid`, `matrix_world`, optional `camera` (includes `sensor_height_mm`, `sensor_fit`, `shift_x`, `shift_y`, `dof`) | None |
| `FRAME_CHANGE` | `frame`, optional `frame_subframe` | None |
| `SCENE_SNAPSHOT_COMPLETE` | `topics` (`string[]`, topics covered by the snapshot batch just emitted for the recipient; empty list if none of the requested topics are active) | None — snapshot batch completion barrier. Sent uncoalesced in FIFO order after the batch's messages. Explicit `REQUEST_SNAPSHOT` completions are delivered **only to each requesting client whose requested active scene topics were covered** (server-internal `target_client` routing, not a wire field); untargeted broadcast to all scene subscribers is used only after full-scene resets such as `SCENE_LOADED` (`on_load_post`). |
| `APP_MESSAGE` | `channel` (`string`, recommended `<app>.<topic>`), `payload` (any JSON, omitted when carried in `shared_memory`) | Optional UTF-8 JSON bytes when payload ≥ 256 KiB |

## 3. Client Commands (Client -> Blender)
- `{"event":"SET_SUBSCRIPTIONS","topics":["app_message"],"request_id":"sub-1"}\n`: Configure which event topics this client receives (requires `"subscriptions"` in `READY.capabilities`).
  - Supported topics:
    - `app_message`: `APP_MESSAGE` (directed `WRITE_ACK` and `READY` are always delivered regardless of subscriptions).
    - `scene_meta`: `SCENE_UPDATE`, `FRAME_CHANGE`, `WORLD_UPDATE`, `WORLD_CLEARED`, `SCENE_LOADED` (`SCENE_LOADED` is specially delivered to subscribers of **any** scene topic — `scene_meta`, `render_instances`, `render_geometry`, `viewport`, `ui_context`, or `native_shader_trees` — not only `scene_meta`).
    - `render_instances`: `INSTANCE_UPDATE`, `OBJECT_TRANSFORM`, `OBJECT_MODIFIERS_UPDATE`, `OBJECT_DELETE`, `SCENE_OBJECT_UPDATE`, `MATERIAL_UPDATE`, `MATERIAL_DELETE`, `IMAGE_UPDATE`, `IMAGE_DELETE`, `LIGHT_UPDATE`, `LIGHT_DELETE`, `ARMATURE_UPDATE`, `ARMATURE_DELETE`.
    - `render_geometry`: `MESH_UPDATE`, `MESH_VERTICES_UPDATE`, `MESH_DELETE` (triggers evaluated mesh extraction and shared-memory mailbox writes).
    - `viewport`: `VIEW_UPDATE` (60Hz 3D viewport camera tracking).
    - `ui_context`: `UI_CONTEXT_UPDATE` (active/selected objects, mode, active modifier/material/shape key/vertex group/UV/color/bone, Properties tabs, active Node Editor tree & nodes).
    - `native_shader_trees` (opt-in): `MATERIAL_TREE_UPDATE` (flattened Blender native `ShaderNodeTree` DAGs; not included in `all` by default so non-renderer clients incur zero overhead). Currently decoded by the C++ SDK; the Python SDK has no `MATERIAL_TREE_UPDATE` decoder yet and raises `ValueError` in `set_subscriptions()` for this topic.
    - `all`: Shorthand expanding to the 6 core topics above. Newly connected clients default to `all` for full backward compatibility.
  - Recommended immediately after `READY` and before `REQUEST_SNAPSHOT`.
  - When `request_id` is present, Blender replies with a directed `WRITE_ACK` (`command: "SET_SUBSCRIPTIONS"`, `ok: true`, `result: {"topics": [...]}`). Unknown topic names return `ok: false` with an explanatory `error`.
  - Blender lazily gates depsgraph extraction, `to_mesh()`, and viewport draw hooks by the union of all connected clients' active topics.
- `{"event":"REQUEST_SNAPSHOT"}\n`: Request a scene snapshot for the requesting client's subscribed scene topics. If a client subscribes to no scene topics (e.g. only `["app_message"]`), no mesh or instance extraction is triggered and Blender immediately sends a directed `SCENE_SNAPSHOT_COMPLETE` (`topics: []`) to that client. Otherwise, once a snapshot batch covering the client's requested active scene topics has been emitted, Blender sends that client a directed `SCENE_SNAPSHOT_COMPLETE` in the same FIFO stream (partial batches that do not cover a client's requested topics never release its barrier). The Python SDK's `wait_for_snapshot()` clears its completion flag on `request_snapshot()` and on adding scene topics in `set_subscriptions()` (removing topics only prunes local unsubscribed state and keeps it), returning only after this barrier arrives (not on the first `VIEW_UPDATE`). Snapshot payloads are still published via shared topic queues, so other matching subscribers receive them too.
- `{"event":"WRITE_MATERIAL_DATA","material_uuid":"...", ...}\n`: Write material properties and/or custom `IDProperty` entries back to a Blender `bpy.data.materials` datablock.
  - Optional fields: `name`, `base_color` (`float[3..4]`), `metallic`, `roughness`, `use_nodes`, `custom_properties` (`dict`, set key to `null` to delete), `create_if_missing` (`bool`, default `false`), `echo` (`bool`, default `false`: with a single client suppresses the echo back to the writer; with multiple clients broadcasts the change to other clients while excluding the writer. Note the Python SDK does not apply its own write ACK into local `_scene`, so `snapshot()` immediately after a write reflects the last received sync unless refreshed via `request_snapshot()` + `wait_for_snapshot()`), `request_id` (`str`, requests `WRITE_ACK`). Field values and custom properties are validated/applied atomically with rollback on failure.
- `{"event":"WRITE_MESH_VERTICES","mesh_uuid":"...","vertex_count":V,"coordinates_bytes":V*12,"shared_memory":{"name":"...","offset":0,"size":V*12,"total_size":...}}\n`: Write contiguous `float32[V * 3]` vertex positions from a client-owned Windows named shared memory buffer via `mesh.vertices.foreach_set("co", ...)`, which triggers Blender's position dirty tags (bounds, triangulation, BVH, normals).
  - Optional fields: `update_normals` (`bool`, default `true`), `echo` (`bool`, default `false` suppresses self-echo `MESH_UPDATE`), `request_id` (`str`, requests `WRITE_ACK`).
  - Rejected safely if the target mesh is currently in Edit Mode, `vertex_count` mismatches, or the shared-memory descriptor has a negative `offset` or refers to a non-existent/released section (the server probes with `OpenFileMappingW` before mapping and never creates a zero-filled section on open).
  - `:eval` meshes (evaluated geometry of objects with modifiers/shape keys): if the resolved object has Shape Keys or modifiers, the write is rejected by default with an explanatory error so evaluated vertices never silently overwrite the base rest mesh. Pass `"allow_base_mesh_write": true` only when intentionally overwriting base-mesh vertices. Non-MESH `:eval` targets return `Mesh not found`.
- `{"event":"WRITE_MESH_DATA","mesh_uuid":"...","vertex_count":V,"index_count":T*3,"shared_memory":{...}}\n`: Replace full mesh topology or create a new triangulated mesh (and optionally link a new Object via `create_if_missing`, `create_object`, `object_uuid`, `matrix_world`).
  - Shared memory binary layout: `positions` (`float32[V*3]`), `indices` (`uint32[T*3]`), optional `material_indices` (`int32[T]`), optional `uvs` (`float32[T*3*2]`).
- Validation contract: `coordinates_bytes == V*12`, `indices_bytes == T*3*4`, `material_indices_bytes ∈ {0, T*4}`, `uvs_bytes ∈ {0, T*3*8}`, and every index must be `< V`. The receiver validates all parameters and the shared-memory payload **before** creating a mesh or binding `uuid_owners`, so validation failures never leave orphan meshes or stale UUID claims. For newly created meshes, any later write failure removes the newly created datablock (and its UUID claim). For pre-existing meshes, rollback restores vertex/loop/index/material/UV arrays plus best-effort custom normals and color attributes; vertex-group weights and other custom layers are not guaranteed to roll back.
- Payload staging (client side): payloads ≥ 256 KiB go to a dedicated block that stays mapped until the matching `WRITE_ACK` (or a 10 s timeout) releases it; smaller payloads reuse a 32 MiB write ring with unacknowledged in-flight interval protection (overlapping ring wraps fall back to a dedicated block; after 10 s without ACK the in-flight guard entry expires). Both Python and C++ clients auto-generate a `request_id` when missing so ACKs can release the buffer. The Python SDK also rejects reusing a `request_id` that still has an unacknowledged in-flight write (`ValueError`) instead of silently closing the previous block.
  - Deferred commands (undo transition, active text input, missing scene) are copied out of shared memory on receipt, so the client's shared-memory window never exceeds one timer tick. A retry with a freshly staged payload is safe for write-back commands, which replace state rather than append to it.
- `{"event":"WRITE_OBJECT_TRANSFORM","object_uuid":"...","matrix_world":[16 floats]}\n`: Update an object's world transform, `name`, `material_uuids` slot bindings, and/or `custom_properties`. Material slots are set per object (`material_slots[i].link = 'OBJECT'`) without clearing/resizing the shared mesh material slots, so linked/Alt+D objects sharing the mesh datablock are unaffected and shorter lists do not shrink slot counts. With multiple clients and `echo=false`, a command containing `material_uuids` or `name` broadcasts a full `INSTANCE_UPDATE` (excluding the writer) rather than only a matrix event.
- `{"event":"WRITE_MODIFIER","object_uuid":"...","action":"ADD|REMOVE|MOVE|UPDATE", ...}\n`: Add, remove, reorder (`from_index`/`to_index`), or update modifiers (common visibility flags, RNA `properties` with `{"$ref": ...}` support, and Geometry Nodes `node_inputs`).
- `{"event":"WRITE_LIGHT_DATA","object_uuid":"...", ...}\n`: Update or create (`create_if_missing`) a Light object (`light_type`, `color`, `energy`, `matrix_world`, `shadow_soft_size`, `angle`, `spot_size`, `spot_blend`, `shape`, `size`, `size_y`, `custom_properties`).
- `{"event":"WRITE_WORLD_DATA", ...}\n`: Update active or UUID-targeted World (`name`, `color`, `strength`, `environment_texture` file path or `null` to unlink, `use_nodes`, `custom_properties`). `strength`/`environment_texture` are node-based: if `use_nodes` remains false, the write returns `ok=false` with an explanatory error rather than silently ignoring them. Modifier ADD/UPDATE and material writes roll back on failure.
- `{"event":"WRITE_CAMERA_DATA","object_uuid":"...", ...}\n`: Update or create (`create_if_missing`) a Camera object (`matrix_world`, `camera_type`, `lens_mm`, `sensor_width_mm`, `ortho_scale`, `clip_start`, `clip_end`, `set_active`, `custom_properties`).
- `{"event":"WRITE_FRAME","frame":N}\n`: Set Blender's current timeline frame (`scene.frame_set`).
- `{"event":"WRITE_CUSTOM_PROPERTIES","target_type":"OBJECT|MESH|MATERIAL|LIGHT|WORLD|CAMERA|SCENE","uuid":"...","custom_properties":{...}}\n`: Write/delete arbitrary JSON-compatible `IDProperty` entries on any Blender datablock. For `target_type:"SCENE"`, a non-empty `uuid` resolves the scene carrying that `_live_link_uuid` and fails if not found (only empty `uuid` writes the active scene). `texts` and `collections` also receive automatic `_live_link_uuid` assignment from the server.
- `{"event":"DELETE_DATABLOCK","target_type":"OBJECT|MATERIAL|MESH|LIGHT|CAMERA","uuid":"..."}\n`: Remove a datablock by type and UUID.

### Generic "write anything" commands
`target_type` for the commands below: `OBJECT`, `MESH`, `MATERIAL`, `LIGHT`, `WORLD`, `CAMERA`, `SCENE`, `TEXT`, `IMAGE`, `NODE_TREE`, `COLLECTION`, `CURVE`, `ARMATURE`. The datablock is located by `uuid` (or `target_name` as fallback; `SCENE`/`WORLD` with empty `uuid` address the active scene/world).
- `{"event":"WRITE_TEXT_BLOCK","name":"...","text":"..."}\n`: Create/update a `bpy.data.texts` block (arbitrary text/JSON/shader source). Optional: `text_uuid`, `append`, `fake_user` (default `true`, keeps it in the `.blend`), `create_if_missing` (default `true`), `custom_properties`, or `shared_memory` + `size` (UTF-8 bytes) instead of inline `text`. Ack `result`: `{name,length}`. The Python SDK `write_text_block()` automatically stages UTF-8 text ≥ 256 KiB via `shared_memory` instead of risking the 4 MiB JSONL line limit. On the server, an explicit non-empty `text_uuid` that does not exist creates a new Text datablock bound to that UUID rather than overwriting a same-named Text with a different UUID.
- `{"event":"WRITE_BINARY_BLOB","target_type":"...","uuid":"...","key":"...","size":N,"shared_memory":{...}}\n`: Store raw bytes as an ID property (persisted in the `.blend`; falls back to base64 string `<key>__b64` if bytes IDProperties are unavailable). `"delete":true` removes it. Ack `result`: `{storage,size}`.
- `{"event":"WRITE_RNA_PROPERTY","target_type":"...","uuid":"...","data_path":"modifiers['Sub'].levels","value":3}\n`: Set any RNA / ID property through a Python-style path (`attr`, `['key']`, `[index]` steps; e.g. `location[2]`, `["my_prop"]`, `node_tree.nodes['Principled BSDF'].inputs['Roughness'].default_value`). `value` may be `{"$ref":{"target_type":...,"uuid":...}}` to assign a datablock pointer. Reserved UUID/UI keys (`_live_link_uuid`, `_RNA_UI`) are rejected (`ok=false`). Ack `result`: the value read back.
- `{"event":"READ_RNA_PROPERTY", ... "data_path":"..."}\n`: Same addressing, returns the current value in ack `result`. The Python SDK `read_rna_property()` auto-generates a `request_id` when omitted and returns the `request_id` string (`""` on send failure) so callers can pass it to `wait_for_ack(request_id)`.
- `{"event":"READ_IMAGE_PIXELS","image_uuid":"...","mode":"rgba8|rgba32f|packed","request_id":"..."}\n`: On-demand read of an image's pixel buffer (`rgba8` = `uint8[H*W*4]`, `rgba32f` = `float32[H*W*4]`) or raw `packed` file bytes. Optional `image_name` fallback and `inline_base64: true`. Ack `result` carries `{image_uuid, name, width, height, channels, format, colorspace, file_format, size}` plus a `shared_memory` mailbox descriptor (or `data_b64` when `inline_base64: true`). Image pixels use a per-image **and per-mode** mailbox key `image:<image_uuid>:<mode>` and are released on `IMAGE_DELETE`, file/scene switches, or server stop. The Python reader accepts a newer committed revision from that same image+mode mailbox (`allow_newer=True`) to avoid false failures under concurrent reads, and validates byte counts/`reshape` before returning. Both Python and C++ clients auto-generate a `request_id` when omitted (the C++ client previously omitted it by default so no ACK was sent).
- `{"event":"EXEC_PYTHON","code":"...","args":<json>}\n`: Execute a script on Blender's main thread with `bpy`, `args`, `scene`, `payload` (bytes from optional `shared_memory`) in scope; assign `result` to return JSON-able data. Ack carries `result` and captured `stdout`. **Disabled by default**: enable *Allow remote script execution* in the ADLiveLink add-on preferences, otherwise the ack is `ok:false` with an explanatory `error`.

### Transient application messaging (`APP_MESSAGE`)
Strictly transient (never modifies `bpy.data`, never enters the Undo stack, never increments `SceneState.revision`):
- `{"event":"APP_MESSAGE","channel":"<app>.<topic>","payload":<json>,"request_id":"..."}\n`: Deliver an application-level message to in-process Blender add-ons subscribed via `ad_live_link.subscribe(channel, cb)`.
  - Large payloads (≥ 256 KiB) may be staged via the client-owned `shared_memory` descriptor carrying UTF-8 JSON bytes instead of inline `payload`.
  - When `request_id` is present, Blender replies to the sending client with `WRITE_ACK` (`command: "APP_MESSAGE"`, `ok`, `uuid: channel`, `result`, `error`). If no subscriber matches, `ok` is `false` with an explanatory `error`.
  - In the reverse direction (Blender → Client), add-ons call `ad_live_link.publish(channel, payload, client_id=None, coalesce_key=None)` to send `APP_MESSAGE` events to one or all connected clients.

## 4. `MESH_UPDATE` Shared Memory Binary Layout
Starting at `shared_memory.offset`, all sections are packed contiguously in little-endian order:
1. `coordinates`: `float32[vertex_count * 3]` (`coordinates_bytes = V * 12`)
2. `normals`: `float32[vertex_count * 3]` (`normals_bytes = V * 12`) when `per_corner_normals == false`;
   `float32[index_count * 3]` (`normals_bytes = I * 12`) when `per_corner_normals == true` — one normal per
   triangle corner, ordered by `indices` (i.e. `normals[3 * t + k]` belongs to `indices[3 * t + k]`).
   Per-corner normals preserve split/hard-edge shading; consumers must branch on the flag instead of
   assuming `vertex_count` rows.
3. `indices`: `uint32[index_count]` (`indices_bytes = T * 3 * 4`, pre-triangulated)
4. `material_indices`: `int32[triangle_count]` (`material_indices_bytes = T * 4`)
5. `uvs` (when `has_uv == true`): `float32[loop_count * 2]` (`uvs_bytes = L * 8`), storing the active UV layer (`active_uv_layer`).
6. `triangle_loops` (when `has_uv == true` or any `CORNER`-domain color attribute or `CORNER`-domain generic attribute is present): `uint32[index_count]` (`triangle_loops_bytes = T * 3 * 4`).
7. `extra_uvs` (optional, `extra_uvs_bytes = (len(uv_layers) - (1 if has_uv else 0)) * L * 8`): contiguous `float32[loop_count * 2]` buffers for each non-active UV layer listed in `mesh.uv_layers` (`[{"name", "active", "active_render"}, ...]`), in order.
8. `color_attributes` (optional, `color_attributes_bytes = sum(attr.bytes)`): contiguous `float32[count * 4]` RGBA buffers for each layer listed in `mesh.color_attributes` (`[{"name", "domain", "data_type", "bytes", "active", "active_render"}, ...]`), where `count = vertex_count` for `domain == "POINT"` and `count = loop_count` for `domain == "CORNER"`. Both `FLOAT_COLOR` and `BYTE_COLOR` layers are unpacked to `float32` RGBA in `[0, 1]`. Active attribute name is reported in `mesh.active_color_attribute`.
9. `vertex_weights` (optional, `vertex_weights_bytes = (V + 1) * 4 + N * 4 + N * 2` when `vertex_weight_count == N > 0`, else `0`): sparse CSR layout for vertex group weights (`mesh.vertex_group_names` maps group indices to names):
   - `offsets`: `uint32[vertex_count + 1]` — vertex `v` owns entries `[offsets[v], offsets[v + 1])`.
   - `weights`: `float32[N]` — non-zero weights (4-byte aligned right after `offsets`).
   - `group_indices`: `uint16[N]` — index into `mesh.vertex_group_names` (supports up to 65,535 groups).
10. `prim_quads` (optional, `prim_quads_bytes = T * 16`): `uint32[triangle_count * 4]` CCW quad vertex indices `(v0, v1, v2, v3)` per triangle; non-quad triangles (3-gons and N-gons) store sentinel `v3 = 0xFFFFFFFF`.
11. `tangents` (`tangents_bytes = L * 16` whenever reserved in layout, `has_tangents` indicates validity): MikkTSpace per-loop tangent vectors packed as `float32[loop_count * 4]` `(tx, ty, tz, bitangent_sign)` indexed via `triangle_loops` (computed when `has_uv == true` and all polygons have `<= 4` corners). **Layout compatibility rule**: if `calc_tangents` raises `RuntimeError`, `has_tangents` is `false` but the writer still writes `L * 16` bytes of deterministic fallback tangents and advances the section offset by `tangents_bytes`. Readers must therefore **always advance the cursor by `tangents_bytes`** (never skip section 11 based on `has_tangents`) and use `has_tangents` only to decide whether the tangent values are valid. Both the C++ and Python SDKs advance unconditionally.
12. `generic_attributes` (optional, `generic_attributes_bytes = sum(attr.bytes)`): contiguous buffers for each user `mesh.attributes` entry listed in `mesh.generic_attributes` (`[{"name", "domain", "data_type", "components", "count", "bytes"}, ...]`), excluding built-ins (`position`, `material_index`, dot-prefixed internals, UV layers, and color attributes). Supports domains `POINT` (`count = V`), `CORNER` (`count = L`), and `FACE` (remapped to `count = T` triangles), and source types `FLOAT`, `FLOAT2`, `FLOAT_VECTOR`, `QUATERNION` (packed as `float32`), `INT`, and `INT8` (source `INT8` is converted to `int32` and reported in metadata `data_type` as `"INT"`) as well as `BOOLEAN` (packed as `int32`).

**Section alignment note**: sections are packed contiguously without padding. Section `vertex_weights` has size `(V+1)*4 + 6*N`, which is `2 mod 4` when `N` (non-zero weight entries) is odd, so the start offsets of subsequent sections (`prim_quads`, `tangents`, `generic_attributes`) are then only 2-byte aligned rather than 4-byte aligned relative to the block base. Readers must use unaligned-safe copies (`memcpy` / `np.frombuffer`) and must not assume 4-byte natural alignment for pointer casts. Both the C++ SDK and the official Python SDK decode all 12 sections (Python `MeshData` exposes `prim_quads` as `uint32 (T, 4)` with `0xFFFFFFFF` in `v3` for non-quads, `has_tangents` + `tangents` as `float32 (L, 4)` or `None`, and `generic_attributes` as `dict[str, GenericAttributeData]` with `(count, components)` `float32`/`int32` arrays).

Sections 7–12 are strictly trailing and backward-compatible: older clients that only read earlier sections continue to work unchanged, and `READY.capabilities` advertises `"mesh_attributes"` when supported.

## 5. Shared Memory Payload Transport

Every event that carries a payload (mesh data, ...) includes a `shared_memory` descriptor:

```json
{"name": "ad-live-link-<uuid>-mb-7", "offset": 64, "size": 9830400, "total_size": 9830464,
 "mailbox": true, "revision": 12}
```

- **Mesh mailbox path** (`mailbox: true`): `name` is a
  per-key block that is **reused across updates**; `offset` is the payload start (64). Full topology
  `MESH_UPDATE` messages use key `<mesh_uuid>`, whereas positions-only `MESH_VERTICES_UPDATE` uses
  `<mesh_uuid>:verts`, so the position fast path never advances the topology mailbox's sequence.
  Image pixel mailboxes use `image:<image_uuid>:<mode>`. The block
  header is a seqlock: `uint64 sequence` (odd = write in progress, even = completed revision) followed
  by `uint64 payload_size`. Readers must copy the slice and accept it only when the sequence is even
  and unchanged before and after the copy; a slice superseded by a newer revision is skipped because
  the newer revision's message normally follows on the control channel. Because queue overflow can
  still evict non-critical `MESH_UPDATE` messages, the server marks publish overflows and triggers a
  throttled recovery snapshot to heal dropped updates. On mailbox read failure (missing mapping,
  `seq == 0`, `seq < revision` with non-zero revision, short payload, unpack error, or retry
  exhaustion), both Python and C++ clients request snapshot recovery; `seq > revision` itself is
  treated as normal same-key supersede without immediate recovery (for image reads only, Python
  `allow_newer=True` reads the latest consistent revision directly).
- **Ring path** (payloads without `mesh_uuid`): `name` is the ring buffer, `offset`/`size` locate the
  slice, `generation` lets readers detect a wrap-around overwrite after `memcpy` (the slice is only
  valid if the ring generation still matches, or the ring wrapped exactly once and stopped before this
  slice); otherwise the client must request a snapshot.
- **Block lifetime**: a mailbox block lives for as long as its key (or the session); it is released on
  `MESH_DELETE`/`IMAGE_DELETE` (reclaimed at publish time on the main thread, even when no clients are
  connected), on file or scene switches, and when the session stops. Retired blocks — including
  uncommitted blocks retired during concurrent writes — stay mapped for up to 10 s retention so
  in-flight readers finish (reclamation is performed lazily during store operations, not on a
  wall-clock timer). When a payload outgrows a block the block is reallocated with a new name, and the
  replaced block likewise stays mapped for 10 s. On `.blend` load, queued stale `MESH_DELETE` events
  are purged before clearing mailboxes and publishing the new snapshot to avoid deleting newly
  published scene objects or releasing reused mailbox keys.
- The ring buffer size is per-session and published in `READY.shared_memory_size`; clients must map
  exactly that many bytes and must not assume 64 MiB.
