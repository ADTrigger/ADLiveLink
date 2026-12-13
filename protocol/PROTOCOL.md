# ADLiveLink Protocol v2 Specification

ADLiveLink uses a dual-channel local IPC architecture:
- **Control Channel**: Loopback TCP (`127.0.0.1`, default port `8765`, sequential fallback `8766`, `8767`, ... for additional Blender instances), newline-delimited JSON (`JSONL`, UTF-8, `TCP_NODELAY`).
- **Data Channel**: Windows Named Shared Memory Ring Buffer (64 MiB, 16-byte aligned writes, read-only multi-reader).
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
| `READY` | `protocol_version` (2), `control_host`, `control_port`, `shared_memory` | None |
| `SCENE_LOADED` | — | None (client should clear prior scene state) |
| `VIEW_UPDATE` | `source`, `projection` (`PERSP`/`ORTHO`), `matrix_world` (`float[16]` row-major), `fov_degrees`, `lens_mm`, `sensor_width_mm`, `ortho_scale`, `clip_start`, `clip_end` | None |
| `MESH_UPDATE` | `mesh_uuid`, `mesh` (`vertex_count`, `index_count`, `triangle_count`, `loop_count`, `has_uv`, `*_bytes`), `shared_memory` (`offset`, `size`, `slot`) | 6-section contiguous binary layout (see below) |
| `MESH_VERTICES_UPDATE` | `mesh_uuid`, `vertex_count`, `coordinates_bytes`, `shared_memory` (`offset`, `size`, `slot`) | `float32[V*3]` positions only |
| `MESH_DELETE` | `mesh_uuid` | None |
| `INSTANCE_UPDATE` | `object_uuid`, `source_uuid`, `mesh_uuid`, `is_instance`, `object_type`, `name`, `material_uuids`, `matrix_world` | None |
| `OBJECT_TRANSFORM` | `object_uuid`, `matrix_world` | None |
| `OBJECT_DELETE` | `object_uuid` | None |
| `MATERIAL_UPDATE` | `material_uuid`, `name`, `base_color` (`float[4]`), `metallic`, `roughness`, `use_nodes`, `custom_properties` (`dict`) | None |
| `MATERIAL_DELETE` | `material_uuid` | None |
| `WRITE_ACK` | `command`, `ok` (`bool`), `uuid`, optional `request_id`, optional `error`, optional `result` (any JSON), optional `stdout` (sent only to requesting client) | None |
| `LIGHT_UPDATE` | `object_uuid`, `data_uuid`, `name`, `light_type`, `color` (`float[3]`), `energy`, `matrix_world`, type-specific params | None |
| `LIGHT_DELETE` | `object_uuid` | None |
| `WORLD_UPDATE` | `world_uuid`, `name`, `color` (`float[3]`), `strength`, `environment_texture` | None |
| `SCENE_OBJECT_UPDATE` | `object_uuid`, `object_type`, `name`, `data_uuid`, `matrix_world`, optional `camera` | None |
| `FRAME_CHANGE` | `frame` | None |

## 3. Client Commands (Client -> Blender)
- `{"event":"REQUEST_SNAPSHOT"}\n`: Request a full scene snapshot.
- `{"event":"WRITE_MATERIAL_DATA","material_uuid":"...", ...}\n`: Write material properties and/or custom `IDProperty` entries back to a Blender `bpy.data.materials` datablock.
  - Optional fields: `name`, `base_color` (`float[3..4]`), `metallic`, `roughness`, `use_nodes`, `custom_properties` (`dict`, set key to `null` to delete), `create_if_missing` (`bool`, default `false`), `echo` (`bool`, default `false` suppresses self-echo `MATERIAL_UPDATE`), `request_id` (`str`, requests `WRITE_ACK`).
- `{"event":"WRITE_MESH_VERTICES","mesh_uuid":"...","vertex_count":V,"coordinates_bytes":V*12,"shared_memory":{"name":"...","offset":0,"size":V*12,"total_size":...}}\n`: Write contiguous `float32[V * 3]` vertex positions from a client-owned Windows named shared memory buffer directly into Blender's mesh `position` attribute buffer (`as_pointer()` + `memmove`, with `foreach_set` fallback).
  - Optional fields: `update_normals` (`bool`, default `true`), `echo` (`bool`, default `false` suppresses self-echo `MESH_UPDATE`), `request_id` (`str`, requests `WRITE_ACK`).
  - Rejected safely if the target mesh is currently in Edit Mode or if `vertex_count` mismatches.
- `{"event":"WRITE_MESH_DATA","mesh_uuid":"...","vertex_count":V,"index_count":T*3,"shared_memory":{...}}\n`: Replace full mesh topology or create a new triangulated mesh (and optionally link a new Object via `create_if_missing`, `create_object`, `object_uuid`, `matrix_world`).
  - Shared memory binary layout: `positions` (`float32[V*3]`), `indices` (`uint32[T*3]`), optional `material_indices` (`int32[T]`), optional `uvs` (`float32[T*3*2]`).
- `{"event":"WRITE_OBJECT_TRANSFORM","object_uuid":"...","matrix_world":[16 floats]}\n`: Update an object's world transform, `name`, `material_uuids` slot bindings, and/or `custom_properties`.
- `{"event":"WRITE_LIGHT_DATA","object_uuid":"...", ...}\n`: Update or create (`create_if_missing`) a Light object (`light_type`, `color`, `energy`, `matrix_world`, `shadow_soft_size`, `angle`, `spot_size`, `spot_blend`, `shape`, `size`, `size_y`, `custom_properties`).
- `{"event":"WRITE_WORLD_DATA", ...}\n`: Update active or UUID-targeted World (`name`, `color`, `strength`, `environment_texture` file path or `null` to unlink, `custom_properties`).
- `{"event":"WRITE_CAMERA_DATA","object_uuid":"...", ...}\n`: Update or create (`create_if_missing`) a Camera object (`matrix_world`, `camera_type`, `lens_mm`, `sensor_width_mm`, `ortho_scale`, `clip_start`, `clip_end`, `set_active`, `custom_properties`).
- `{"event":"WRITE_FRAME","frame":N}\n`: Set Blender's current timeline frame (`scene.frame_set`).
- `{"event":"WRITE_CUSTOM_PROPERTIES","target_type":"OBJECT|MESH|MATERIAL|LIGHT|WORLD|CAMERA|SCENE","uuid":"...","custom_properties":{...}}\n`: Write/delete arbitrary JSON-compatible `IDProperty` entries on any Blender datablock.
- `{"event":"DELETE_DATABLOCK","target_type":"OBJECT|MATERIAL|MESH|LIGHT|CAMERA","uuid":"..."}\n`: Remove a datablock by type and UUID.

### Generic "write anything" commands
`target_type` for the commands below: `OBJECT`, `MESH`, `MATERIAL`, `LIGHT`, `WORLD`, `CAMERA`, `SCENE`, `TEXT`, `IMAGE`, `NODE_TREE`, `COLLECTION`, `CURVE`, `ARMATURE`. The datablock is located by `uuid` (or `target_name` as fallback; `SCENE`/`WORLD` with empty `uuid` address the active scene/world).
- `{"event":"WRITE_TEXT_BLOCK","name":"...","text":"..."}\n`: Create/update a `bpy.data.texts` block (arbitrary text/JSON/shader source). Optional: `text_uuid`, `append`, `fake_user` (default `true`, keeps it in the `.blend`), `create_if_missing` (default `true`), `custom_properties`, or `shared_memory` + `size` (UTF-8 bytes) instead of inline `text`. Ack `result`: `{name,length}`.
- `{"event":"WRITE_BINARY_BLOB","target_type":"...","uuid":"...","key":"...","size":N,"shared_memory":{...}}\n`: Store raw bytes as an ID property (persisted in the `.blend`; falls back to base64 string `<key>__b64` if bytes IDProperties are unavailable). `"delete":true` removes it. Ack `result`: `{storage,size}`.
- `{"event":"WRITE_RNA_PROPERTY","target_type":"...","uuid":"...","data_path":"modifiers['Sub'].levels","value":3}\n`: Set any RNA / ID property through a Python-style path (`attr`, `['key']`, `[index]` steps; e.g. `location[2]`, `["my_prop"]`, `node_tree.nodes['Principled BSDF'].inputs['Roughness'].default_value`). `value` may be `{"$ref":{"target_type":...,"uuid":...}}` to assign a datablock pointer. Ack `result`: the value read back.
- `{"event":"READ_RNA_PROPERTY", ... "data_path":"..."}\n`: Same addressing, returns the current value in ack `result`.
- `{"event":"EXEC_PYTHON","code":"...","args":<json>}\n`: Execute a script on Blender's main thread with `bpy`, `args`, `scene`, `payload` (bytes from optional `shared_memory`) in scope; assign `result` to return JSON-able data. Ack carries `result` and captured `stdout`. **Disabled by default**: the user must tick *Allow remote script execution* in the Blender ADLiveLink panel, otherwise the ack is `ok:false` with an explanatory `error`.

## 4. `MESH_UPDATE` Shared Memory Binary Layout
Starting at `shared_memory.offset`, all sections are packed contiguously in little-endian order:
1. `coordinates`: `float32[vertex_count * 3]` (`coordinates_bytes = V * 12`)
2. `normals`: `float32[vertex_count * 3]` (`normals_bytes = V * 12`)
3. `indices`: `uint32[index_count]` (`indices_bytes = T * 3 * 4`, pre-triangulated)
4. `material_indices`: `int32[triangle_count]` (`material_indices_bytes = T * 4`)
5. `uvs` (when `has_uv == true`): `float32[loop_count * 2]` (`uvs_bytes = L * 8`)
6. `triangle_loops` (when `has_uv == true`): `uint32[index_count]` (`triangle_loops_bytes = T * 3 * 4`)
