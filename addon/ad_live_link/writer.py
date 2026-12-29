"""Main-thread write-back primitives for ADLiveLink."""

from __future__ import annotations

from array import array
import base64
import contextlib
import copy
import ctypes
import io
import mmap
import traceback
from uuid import uuid4

import bpy
from mathutils import Matrix
try:
    import numpy as np
except ImportError:
    np = None

from .transport import IncomingSharedMemoryCache, open_existing_readonly_shm
from .uuid_registry import UUID_PROPERTY, ensure_uuid

_RESERVED_PROP_KEYS = frozenset({UUID_PROPERTY, "_RNA_UI"})
_UUID_INDEX: dict[str, object] = {}


def _apply_custom_properties(data_block, custom_props) -> tuple[bool, str]:
    if not isinstance(custom_props, dict):
        return True, ""
    for key, value in custom_props.items():
        if not isinstance(key, str) or not key or key in _RESERVED_PROP_KEYS or key.startswith("_"):
            continue
        if value is None:
            if key in data_block:
                del data_block[key]
        else:
            try:
                data_block[key] = value
            except (TypeError, ValueError, OverflowError) as exc:
                return False, f"Invalid custom property '{key}': {exc}"
    return True, ""


def _copy_value(value):
    try:
        return copy.deepcopy(value)
    except Exception:
        return value


def _snapshot_id_properties(data_block) -> dict:
    """Snapshot mutable non-reserved ID properties so a failed write can roll back."""

    snap: dict = {}
    try:
        keys = list(data_block.keys())
    except Exception:
        return snap
    for key in keys:
        if not isinstance(key, str) or key in _RESERVED_PROP_KEYS or key.startswith("_"):
            continue
        try:
            snap[key] = _copy_value(data_block[key])
        except Exception:
            pass
    return snap


def _restore_id_properties(data_block, snapshot: dict) -> None:
    try:
        current_keys = list(data_block.keys())
    except Exception:
        current_keys = []
    for key in current_keys:
        if not isinstance(key, str) or key in _RESERVED_PROP_KEYS or key.startswith("_"):
            continue
        if key not in snapshot:
            try:
                del data_block[key]
            except Exception:
                pass
    for key, value in snapshot.items():
        try:
            data_block[key] = _copy_value(value)
        except Exception:
            pass


def _discard_created_datablock(collection, datablock, uuid_value: str, uuid_owners=None) -> None:
    """Remove a datablock (and its UUID bookkeeping) created by a write that later failed."""

    if uuid_owners is not None:
        try:
            uuid_owners.pop(uuid_value, None)
        except Exception:
            pass
    if _UUID_INDEX.get(uuid_value) is datablock:
        _UUID_INDEX.pop(uuid_value, None)
    try:
        collection.remove(datablock)
    except Exception:
        try:
            collection.remove(datablock, do_unlink=True)
        except Exception:
            pass


def _parse_matrix(raw) -> Matrix | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 16:
        return None
    try:
        vals = [float(v) for v in raw]
    except (TypeError, ValueError):
        return None
    return Matrix((vals[0:4], vals[4:8], vals[8:12], vals[12:16]))


def _find_in_collection(collection, target_uuid: str):
    if not target_uuid:
        return None
    indexed = _UUID_INDEX.get(target_uuid)
    if indexed is not None:
        try:
            indexed.as_pointer()
            if indexed.get(UUID_PROPERTY) == target_uuid:
                name = getattr(indexed, "name", None)
                if name is not None and collection.get(name) == indexed:
                    return indexed
            else:
                _UUID_INDEX.pop(target_uuid, None)
        except ReferenceError:
            _UUID_INDEX.pop(target_uuid, None)
    for item in collection:
        if item.get(UUID_PROPERTY) == target_uuid:
            _UUID_INDEX[target_uuid] = item
            return item
    return None


def _index_uuid(item) -> None:
    uuid_value = item.get(UUID_PROPERTY)
    if uuid_value:
        _UUID_INDEX[str(uuid_value)] = item


def rebuild_uuid_index() -> int:
    """Rebuild the uuid -> ID index from the current bpy.data collections."""

    _UUID_INDEX.clear()
    for collection_name in dict.fromkeys(_TARGET_COLLECTIONS.values()):
        collection = getattr(bpy.data, collection_name, None)
        if collection is None:
            continue
        for item in collection:
            _index_uuid(item)
    return len(_UUID_INDEX)


def set_uuid_index(index: dict[str, object]) -> int:
    """Replace the uuid -> ID index with a prebuilt map from a single-pass scan."""

    _UUID_INDEX.clear()
    _UUID_INDEX.update(index)
    return len(_UUID_INDEX)


def clear_uuid_index() -> None:
    _UUID_INDEX.clear()


def _find_material_by_uuid(material_uuid: str):
    return _find_in_collection(bpy.data.materials, material_uuid)


def _find_object_by_uuid(object_uuid: str):
    return _find_in_collection(bpy.data.objects, object_uuid)


def _find_mesh_by_uuid(mesh_uuid: str):
    mesh = _find_in_collection(bpy.data.meshes, mesh_uuid)
    if mesh is not None:
        return mesh
    if mesh_uuid.endswith(":eval"):
        obj = _find_object_by_uuid(mesh_uuid[:-5])
        if obj is not None and obj.type == "MESH" and obj.data is not None:
            return obj.data
    return None


def _find_principled_bsdf(material):
    if not getattr(material, "use_nodes", False):
        return None
    node_tree = getattr(material, "node_tree", None)
    if node_tree is None:
        return None
    for node in node_tree.nodes:
        if node.type == "BSDF_PRINCIPLED":
            return node
    return None


def apply_material_write(command: dict, uuid_owners: dict[str, int]) -> tuple[bool, str, object | None, str]:
    """Apply a WRITE_MATERIAL_DATA command to a Blender material datablock."""

    material_uuid = str(command.get("material_uuid") or "")
    material = _find_material_by_uuid(material_uuid)

    # Parse and validate all simple value fields before touching the material.
    new_name = None
    if "name" in command and command["name"] is not None:
        candidate = str(command["name"])
        new_name = candidate if candidate else None
    use_nodes = None
    if "use_nodes" in command and command["use_nodes"] is not None:
        use_nodes = bool(command["use_nodes"])
    rgba = None
    if "base_color" in command and command["base_color"] is not None:
        raw_color = command["base_color"]
        if not isinstance(raw_color, (list, tuple)) or len(raw_color) < 3:
            return False, "base_color must be a 3- or 4-element float array", None, material_uuid
        try:
            rgba = (
                float(raw_color[0]),
                float(raw_color[1]),
                float(raw_color[2]),
                float(raw_color[3]) if len(raw_color) >= 4 else 1.0,
            )
        except (TypeError, ValueError) as exc:
            return False, f"Invalid base_color: {exc}", None, material_uuid
    metallic = None
    if "metallic" in command and command["metallic"] is not None:
        try:
            metallic = float(command["metallic"])
        except (TypeError, ValueError) as exc:
            return False, f"Invalid metallic: {exc}", None, material_uuid
    roughness = None
    if "roughness" in command and command["roughness"] is not None:
        try:
            roughness = float(command["roughness"])
        except (TypeError, ValueError) as exc:
            return False, f"Invalid roughness: {exc}", None, material_uuid

    created_material = False
    if material is None:
        if command.get("create_if_missing", False):
            name = str(command.get("name") or "Material")
            material = bpy.data.materials.new(name=name)
            if material_uuid:
                material[UUID_PROPERTY] = material_uuid
            else:
                material_uuid = str(uuid4())
                material[UUID_PROPERTY] = material_uuid
            uuid_owners[material_uuid] = material.as_pointer()
            _index_uuid(material)
            created_material = True
        else:
            return False, f"Material not found: {material_uuid}", None, material_uuid

    # Snapshot fields (and Principled BSDF sockets) modified below for rollback.
    field_names = ("name", "use_nodes", "diffuse_color", "metallic", "roughness")
    old_fields = {}
    for attr in field_names:
        if hasattr(material, attr):
            value = getattr(material, attr)
            if attr == "diffuse_color" and not isinstance(value, tuple):
                try:
                    value = tuple(float(v) for v in value)
                except TypeError:
                    pass
            old_fields[attr] = _copy_value(value)
    props_snapshot = _snapshot_id_properties(material)
    bsdf_input_snapshot = []
    initial_principled = _find_principled_bsdf(material)
    if initial_principled is not None:
        for socket_name in ("Base Color", "Metallic", "Roughness"):
            sock = initial_principled.inputs.get(socket_name)
            if sock is not None and hasattr(sock, "default_value"):
                default_val = sock.default_value
                if not isinstance(default_val, (int, float, tuple)):
                    try:
                        default_val = tuple(float(v) for v in default_val)
                    except TypeError:
                        pass
                bsdf_input_snapshot.append((sock, _copy_value(default_val)))

    def _rollback() -> None:
        if created_material:
            _discard_created_datablock(bpy.data.materials, material, material_uuid, uuid_owners)
            return
        for attr, value in old_fields.items():
            try:
                setattr(material, attr, _copy_value(value))
            except Exception:
                pass
        for sock, value in bsdf_input_snapshot:
            try:
                sock.default_value = _copy_value(value)
            except Exception:
                pass
        _restore_id_properties(material, props_snapshot)
        try:
            material.update_tag()
        except Exception:
            pass

    try:
        if new_name and material.name != new_name:
            material.name = new_name

        if use_nodes is not None:
            material.use_nodes = use_nodes

        principled = _find_principled_bsdf(material)

        if rgba is not None:
            material.diffuse_color = rgba
            if principled is not None:
                bc_input = principled.inputs.get("Base Color")
                if bc_input is not None and hasattr(bc_input, "default_value"):
                    bc_input.default_value = rgba

        if metallic is not None:
            if hasattr(material, "metallic"):
                material.metallic = metallic
            if principled is not None:
                met_input = principled.inputs.get("Metallic")
                if met_input is not None and hasattr(met_input, "default_value"):
                    met_input.default_value = metallic

        if roughness is not None:
            if hasattr(material, "roughness"):
                material.roughness = roughness
            if principled is not None:
                rgh_input = principled.inputs.get("Roughness")
                if rgh_input is not None and hasattr(rgh_input, "default_value"):
                    rgh_input.default_value = roughness

        ok_props, err_props = _apply_custom_properties(material, command.get("custom_properties"))
        if not ok_props:
            _rollback()
            return False, err_props, None if created_material else material, material_uuid
    except Exception as exc:
        _rollback()
        return False, f"{type(exc).__name__}: {exc}", None if created_material else material, material_uuid

    material.update_tag()
    return True, "", material, material_uuid


def apply_mesh_vertices_write(
    command: dict,
    shm_cache: IncomingSharedMemoryCache,
    client_key=None,
) -> tuple[bool, str, object | None, str]:
    """Apply a WRITE_MESH_VERTICES command directly into a Blender mesh's position buffer."""

    mesh_uuid = str(command.get("mesh_uuid") or "")
    mesh = _find_mesh_by_uuid(mesh_uuid)
    if mesh is None:
        return False, f"Mesh not found: {mesh_uuid}", None, mesh_uuid
    if mesh_uuid.endswith(":eval") and not command.get("allow_base_mesh_write", False):
        obj = _find_object_by_uuid(mesh_uuid[:-5])
        has_shape_keys = False
        try:
            shape_keys = getattr(mesh, "shape_keys", None)
            key_blocks = getattr(shape_keys, "key_blocks", None) if shape_keys is not None else None
            has_shape_keys = key_blocks is not None and len(key_blocks) > 0
        except Exception:
            has_shape_keys = False
        try:
            has_modifiers = len(getattr(obj, "modifiers", ()) or ()) > 0
        except Exception:
            has_modifiers = False
        if has_shape_keys or has_modifiers:
            cause = "Shape Keys" if has_shape_keys else "modifiers"
            return (
                False,
                f"Cannot write evaluated (:eval) vertices back to a base mesh with {cause}: "
                "this would overwrite and pollute the rest mesh (pass allow_base_mesh_write=True "
                "to confirm overwriting the base mesh)",
                mesh,
                mesh_uuid,
            )
    if getattr(mesh, "is_editmode", False):
        return False, "Mesh is currently in Edit Mode", mesh, mesh_uuid

    vertex_count = int(command.get("vertex_count", -1))
    coordinates_bytes = int(command.get("coordinates_bytes", vertex_count * 12 if vertex_count >= 0 else -1))
    expected_vertices = len(mesh.vertices)
    if vertex_count != expected_vertices:
        return (
            False,
            f"Vertex count mismatch: got {vertex_count}, expected {expected_vertices}",
            mesh,
            mesh_uuid,
        )
    if coordinates_bytes != vertex_count * 12:
        return (
            False,
            f"coordinates_bytes mismatch: got {coordinates_bytes}, expected {vertex_count * 12}",
            mesh,
            mesh_uuid,
        )
    if vertex_count == 0:
        return True, "", mesh, mesh_uuid

    try:
        buffer, base = _payload_buffer(command, shm_cache, coordinates_bytes, client_key)
    except (OSError, ValueError) as exc:
        return False, f"Failed to read shared memory payload: {exc}", mesh, mesh_uuid

    if np is not None:
        coords = np.frombuffer(buffer, dtype=np.float32, count=vertex_count * 3, offset=base)
        mesh.vertices.foreach_set("co", coords)
    else:
        coords = array("f")
        coords.frombytes(buffer[base:base + coordinates_bytes])
        mesh.vertices.foreach_set("co", coords)

    if command.get("update_normals", True):
        mesh.update()
    else:
        mesh.update_tag()
    return True, "", mesh, mesh_uuid


def _snapshot_mesh_arrays(mesh) -> dict | None:
    """Capture the geometry arrays needed to restore a mesh if a replacement write fails."""

    vertex_count = len(mesh.vertices)
    loop_count = len(mesh.loops)
    polygon_count = len(mesh.polygons)
    if vertex_count == 0 and polygon_count == 0:
        return None
    co = array("f", bytes(vertex_count * 12))
    mesh.vertices.foreach_get("co", co)
    loops = array("I", bytes(loop_count * 4))
    mesh.loops.foreach_get("vertex_index", loops)
    loop_start = array("I", bytes(polygon_count * 4))
    loop_total = array("I", bytes(polygon_count * 4))
    material_index = array("I", bytes(polygon_count * 4))
    mesh.polygons.foreach_get("loop_start", loop_start)
    mesh.polygons.foreach_get("loop_total", loop_total)
    mesh.polygons.foreach_get("material_index", material_index)
    uvs = []
    for layer in mesh.uv_layers:
        data = array("f", bytes(loop_count * 8))
        layer.uv.foreach_get("vector", data)
        uvs.append((layer.name, data))
    # Best-effort extras: real Blender exposes corner_normals (sequence of Vectors or
    # float3-like items) and color_attributes (FLOAT_COLOR/BYTE_COLOR per POINT/CORNER).
    # Mock environments without these attributes simply skip them via AttributeError.
    custom_normals = None
    try:
        corner_normals = getattr(mesh, "corner_normals", None)
        if corner_normals is not None and len(corner_normals) == loop_count and loop_count > 0:
            extracted = []
            for cn in corner_normals:
                vec = getattr(cn, "vector", cn)
                extracted.append((float(vec[0]), float(vec[1]), float(vec[2])))
            custom_normals = extracted
    except Exception:
        custom_normals = None
    color_attrs = []
    try:
        color_attributes = getattr(mesh, "color_attributes", None)
        if color_attributes is not None:
            for attr in color_attributes:
                try:
                    data_type = str(getattr(attr, "data_type", "FLOAT_COLOR"))
                    domain = str(getattr(attr, "domain", "POINT"))
                    if data_type in ("FLOAT_COLOR", "BYTE_COLOR"):
                        prop = "color"
                        comps = 4
                    elif data_type == "FLOAT":
                        prop = "value"
                        comps = 1
                    else:
                        continue
                    count = len(attr.data)
                    if count <= 0:
                        continue
                    values = array("f", bytes(count * comps * 4))
                    attr.data.foreach_get(prop, values)
                    color_attrs.append({
                        "name": str(attr.name),
                        "data_type": data_type,
                        "domain": domain,
                        "prop": prop,
                        "values": values,
                    })
                except Exception:
                    continue
    except Exception:
        color_attrs = []
    return {
        "vertex_count": vertex_count,
        "loop_count": loop_count,
        "polygon_count": polygon_count,
        "co": co,
        "loops": loops,
        "loop_start": loop_start,
        "loop_total": loop_total,
        "material_index": material_index,
        "uvs": uvs,
        "custom_normals": custom_normals,
        "color_attributes": color_attrs,
    }


def _restore_mesh_arrays(mesh, snapshot: dict) -> None:
    mesh.clear_geometry()
    if snapshot["vertex_count"]:
        mesh.vertices.add(snapshot["vertex_count"])
    if snapshot["loop_count"]:
        mesh.loops.add(snapshot["loop_count"])
    if snapshot["polygon_count"]:
        mesh.polygons.add(snapshot["polygon_count"])
    mesh.vertices.foreach_set("co", snapshot["co"])
    mesh.loops.foreach_set("vertex_index", snapshot["loops"])
    mesh.polygons.foreach_set("loop_start", snapshot["loop_start"])
    mesh.polygons.foreach_set("loop_total", snapshot["loop_total"])
    mesh.polygons.foreach_set("material_index", snapshot["material_index"])
    for name, data in snapshot["uvs"]:
        layer = mesh.uv_layers.get(name) or mesh.uv_layers.new(name=name)
        layer.uv.foreach_set("vector", data)
    mesh.update()
    for spec in snapshot.get("color_attributes", ()) or ():
        try:
            color_attributes = getattr(mesh, "color_attributes", None)
            if color_attributes is None:
                break
            attr = color_attributes.get(spec["name"])
            if attr is None:
                attr = color_attributes.new(name=spec["name"], type=spec["data_type"], domain=spec["domain"])
            attr.data.foreach_set(spec["prop"], spec["values"])
        except Exception:
            # Custom color layer restoration is best-effort; geometry is already restored.
            pass
    custom_normals = snapshot.get("custom_normals")
    if custom_normals:
        try:
            normals_setter = getattr(mesh, "normals_split_custom_set", None)
            if callable(normals_setter):
                normals_setter(custom_normals)
                mesh.update()
        except Exception:
            # Older/newer Blender builds may restrict custom normal setting on some meshes.
            pass


def apply_mesh_data_write(
    command: dict,
    shm_cache: IncomingSharedMemoryCache,
    uuid_owners: dict[str, int],
    scene,
    client_key=None,
) -> tuple[bool, str, object | None, str]:
    """Replace or create a full triangulated Blender mesh from shared memory."""

    mesh_uuid = str(command.get("mesh_uuid") or "")
    mesh = _find_mesh_by_uuid(mesh_uuid)
    if mesh is None:
        if not command.get("create_if_missing", False):
            return False, f"Mesh not found: {mesh_uuid}", None, mesh_uuid
    elif getattr(mesh, "is_editmode", False):
        return False, "Mesh is currently in Edit Mode", mesh, mesh_uuid

    # Validate all payload parameters and bounds BEFORE creating any mesh so a bad
    # command never leaves an orphan datablock or uuid_owners entry behind.
    try:
        vertex_count = int(command.get("vertex_count", 0))
        index_count = int(command.get("index_count", 0))
        co_bytes = int(command.get("coordinates_bytes", vertex_count * 12))
        idx_bytes = int(command.get("indices_bytes", index_count * 4))
        mat_idx_bytes = int(command.get("material_indices_bytes", 0))
        uv_bytes = int(command.get("uvs_bytes", 0))
        tri_loop_bytes = int(command.get("triangle_loops_bytes", 0))
    except (TypeError, ValueError) as exc:
        return False, f"Invalid integer field in mesh write: {exc}", mesh, mesh_uuid
    if vertex_count < 0 or index_count < 0 or (index_count % 3) != 0:
        return False, "Invalid vertex_count or index_count (must be multiple of 3)", mesh, mesh_uuid
    triangle_count = index_count // 3
    if index_count > 0 and vertex_count == 0:
        return False, "index_count requires vertex_count > 0", mesh, mesh_uuid

    if co_bytes != vertex_count * 12:
        return False, f"coordinates_bytes must equal vertex_count * 12 ({vertex_count * 12})", mesh, mesh_uuid
    if idx_bytes != index_count * 4:
        return False, f"indices_bytes must equal index_count * 4 ({index_count * 4})", mesh, mesh_uuid
    if mat_idx_bytes not in (0, triangle_count * 4):
        return False, "material_indices_bytes must be 0 or triangle_count * 4", mesh, mesh_uuid
    if uv_bytes not in (0, index_count * 8):
        return False, "uvs_bytes must be 0 or index_count * 8", mesh, mesh_uuid
    if tri_loop_bytes not in (0, index_count * 4):
        return False, "triangle_loops_bytes must be 0 or index_count * 4", mesh, mesh_uuid
    total_payload = co_bytes + idx_bytes + mat_idx_bytes + uv_bytes + tri_loop_bytes

    buffer = None
    base = 0
    if total_payload > 0:
        try:
            buffer, base = _payload_buffer(command, shm_cache, total_payload, client_key)
        except (OSError, ValueError) as exc:
            return False, f"Failed to read shared memory payload: {exc}", mesh, mesh_uuid

    # Everything that can be validated is checked before the mesh is touched.
    if index_count > 0:
        idx_offset = base + co_bytes
        try:
            if np is not None:
                max_index = int(np.frombuffer(buffer, dtype=np.uint32, count=index_count, offset=idx_offset).max())
            else:
                tmp_indices = array("I")
                tmp_indices.frombytes(buffer[idx_offset:idx_offset + idx_bytes])
                max_index = max(tmp_indices)
        except (ValueError, IndexError) as exc:
            return False, f"Invalid index buffer: {exc}", mesh, mesh_uuid
        if max_index >= vertex_count:
            return False, f"Index {max_index} out of range for {vertex_count} vertices", mesh, mesh_uuid

    created_here = mesh is None
    created_obj = None
    created_obj_uuid = ""
    if created_here:
        name = str(command.get("name") or "Mesh")
        mesh = bpy.data.meshes.new(name=name)
        mesh_uuid = mesh_uuid or str(uuid4())
        mesh[UUID_PROPERTY] = mesh_uuid
        uuid_owners[mesh_uuid] = mesh.as_pointer()
        _index_uuid(mesh)

    def _cleanup_created_here() -> None:
        nonlocal created_obj, created_obj_uuid
        if created_obj is not None:
            try:
                bpy.data.objects.remove(created_obj, do_unlink=True)
            except Exception:
                pass
            if created_obj_uuid:
                uuid_owners.pop(created_obj_uuid, None)
                if _UUID_INDEX.get(created_obj_uuid) is created_obj:
                    _UUID_INDEX.pop(created_obj_uuid, None)
            created_obj = None
        _discard_created_datablock(bpy.data.meshes, mesh, mesh_uuid, uuid_owners)

    backup = None if created_here else _snapshot_mesh_arrays(mesh)
    try:
        mesh.clear_geometry()
        if vertex_count > 0:
            mesh.vertices.add(vertex_count)
        if index_count > 0:
            mesh.loops.add(index_count)
        if triangle_count > 0:
            mesh.polygons.add(triangle_count)

        pos = base
        if vertex_count > 0 and buffer is not None:
            if np is not None:
                coords = np.frombuffer(buffer, dtype=np.float32, count=vertex_count * 3, offset=pos)
                mesh.vertices.foreach_set("co", coords)
            else:
                coords = array("f")
                coords.frombytes(buffer[pos:pos + co_bytes])
                mesh.vertices.foreach_set("co", coords)
        pos += co_bytes

        if index_count > 0 and buffer is not None:
            if np is not None:
                indices = np.frombuffer(buffer, dtype=np.uint32, count=index_count, offset=pos)
                mesh.loops.foreach_set("vertex_index", indices)
                # PROP_UNSIGNED fields require an unsigned buffer format ('I') to avoid
                # Blender's slow per-element Python conversion fallback in foreach_set.
                loop_starts = np.arange(0, index_count, 3, dtype=np.uint32)
                loop_totals = np.full(triangle_count, 3, dtype=np.uint32)
                mesh.polygons.foreach_set("loop_start", loop_starts)
                mesh.polygons.foreach_set("loop_total", loop_totals)
            else:
                indices = array("I")
                indices.frombytes(buffer[pos:pos + idx_bytes])
                mesh.loops.foreach_set("vertex_index", indices)
                mesh.polygons.foreach_set("loop_start", array("I", range(0, index_count, 3)))
                mesh.polygons.foreach_set("loop_total", array("I", [3] * triangle_count))
        pos += idx_bytes

        if mat_idx_bytes >= triangle_count * 4 and triangle_count > 0 and buffer is not None:
            if np is not None:
                mat_indices = np.frombuffer(buffer, dtype=np.uint32, count=triangle_count, offset=pos)
                mesh.polygons.foreach_set("material_index", mat_indices)
            else:
                mat_indices = array("I")
                mat_indices.frombytes(buffer[pos:pos + triangle_count * 4])
                mesh.polygons.foreach_set("material_index", mat_indices)
        pos += mat_idx_bytes

        if uv_bytes >= index_count * 8 and index_count > 0 and buffer is not None:
            uv_layer = mesh.uv_layers.active or mesh.uv_layers.new(name="UVMap")
            if np is not None:
                uvs = np.frombuffer(buffer, dtype=np.float32, count=index_count * 2, offset=pos)
                uv_layer.uv.foreach_set("vector", uvs)
            else:
                uvs = array("f")
                uvs.frombytes(buffer[pos:pos + index_count * 8])
                uv_layer.uv.foreach_set("vector", uvs)

        mesh.update(calc_edges=True)

        ok_props, err_props = _apply_custom_properties(mesh, command.get("custom_properties"))
        if not ok_props:
            raise ValueError(err_props)

        if created_here and command.get("create_object", False) and scene is not None:
            obj_name = str(command.get("object_name") or command.get("name") or mesh.name)
            created_obj = bpy.data.objects.new(obj_name, mesh)
            created_obj_uuid = str(command.get("object_uuid") or str(uuid4()))
            created_obj[UUID_PROPERTY] = created_obj_uuid
            uuid_owners[created_obj_uuid] = created_obj.as_pointer()
            _index_uuid(created_obj)
            mat = _parse_matrix(command.get("matrix_world"))
            if mat is not None:
                created_obj.matrix_world = mat
            scene.collection.objects.link(created_obj)
    except Exception as exc:
        if created_here:
            _cleanup_created_here()
            return False, f"{exc} (newly created mesh removed)", None, mesh_uuid
        if backup is not None:
            try:
                _restore_mesh_arrays(mesh, backup)
                return False, f"{exc} (previous geometry restored)", mesh, mesh_uuid
            except Exception as restore_exc:
                return False, f"{exc} (restore failed: {restore_exc})", mesh, mesh_uuid
        try:
            mesh.clear_geometry()
        except Exception:
            pass
        return False, str(exc), mesh, mesh_uuid

    return True, "", mesh, mesh_uuid


def apply_object_transform_write(command: dict) -> tuple[bool, str, object | None, str]:
    """Apply WRITE_OBJECT_TRANSFORM (matrix_world, name, material_uuids, custom_properties)."""

    object_uuid = str(command.get("object_uuid") or "")
    obj = _find_object_by_uuid(object_uuid)
    if obj is None:
        return False, f"Object not found: {object_uuid}", None, object_uuid

    new_name = None
    if "name" in command and command["name"] is not None:
        candidate = str(command["name"])
        new_name = candidate if candidate else None

    mat_world = None
    if "matrix_world" in command and command["matrix_world"] is not None:
        mat_world = _parse_matrix(command["matrix_world"])
        if mat_world is None:
            return False, "matrix_world must be a 16-element float array", obj, object_uuid

    # Resolve material references before mutating the object, and write through
    # object-level material_slots (slot.link='OBJECT') so shared mesh datablocks
    # used by other objects are never modified.
    resolved_slots: list = []
    slots = getattr(obj, "material_slots", None)
    if "material_uuids" in command and isinstance(command["material_uuids"], list) and slots is not None:
        mat_list = command["material_uuids"]
        for idx, mat_uuid in enumerate(mat_list):
            if idx >= len(slots):
                break
            mat = _find_material_by_uuid(str(mat_uuid)) if mat_uuid else None
            resolved_slots.append((idx, mat))

    old_name = obj.name
    try:
        old_matrix = Matrix(obj.matrix_world)
    except Exception:
        old_matrix = _copy_value(obj.matrix_world)
    old_slot_states = [
        (idx, getattr(slots[idx], "link", "OBJECT"), slots[idx].material)
        for idx, _mat in resolved_slots
    ]
    props_snapshot = _snapshot_id_properties(obj)

    def _rollback() -> None:
        try:
            obj.name = old_name
        except Exception:
            pass
        try:
            obj.matrix_world = old_matrix
        except Exception:
            pass
        for idx, link, mat in old_slot_states:
            try:
                slot = slots[idx]
                slot.link = link
                # A DATA-linked slot already points back at the untouched mesh material.
                if link == "OBJECT":
                    slot.material = mat
            except Exception:
                pass
        _restore_id_properties(obj, props_snapshot)
        try:
            obj.update_tag()
        except Exception:
            pass

    try:
        if new_name and obj.name != new_name:
            obj.name = new_name

        if mat_world is not None:
            obj.matrix_world = mat_world

        for idx, mat in resolved_slots:
            slot = slots[idx]
            try:
                if getattr(slot, "link", "OBJECT") != "OBJECT":
                    slot.link = "OBJECT"
            except Exception:
                # Some non-mesh objects do not allow changing slot.link.
                pass
            slot.material = mat

        ok_props, err_props = _apply_custom_properties(obj, command.get("custom_properties"))
        if not ok_props:
            _rollback()
            return False, err_props, obj, object_uuid
    except Exception as exc:
        _rollback()
        return False, f"{type(exc).__name__}: {exc}", obj, object_uuid

    obj.update_tag()
    return True, "", obj, object_uuid


def apply_light_write(
    command: dict,
    uuid_owners: dict[str, int],
    scene,
) -> tuple[bool, str, object | None, str]:
    """Apply WRITE_LIGHT_DATA to update or create a Blender Light object."""

    object_uuid = str(command.get("object_uuid") or "")
    obj = _find_object_by_uuid(object_uuid)
    if obj is not None and obj.type != "LIGHT":
        return False, f"Object {object_uuid} is not a LIGHT (got {obj.type})", obj, object_uuid

    if obj is None:
        if not command.get("create_if_missing", False):
            return False, f"Light object not found: {object_uuid}", None, object_uuid
        if scene is None:
            return False, "No active scene to link new light", None, object_uuid
        name = str(command.get("name") or "Light")
        light_type = str(command.get("light_type") or "POINT").upper()
        if light_type not in {"POINT", "SUN", "SPOT", "AREA"}:
            light_type = "POINT"
        light_data = bpy.data.lights.new(name=name, type=light_type)
        data_uuid = str(command.get("data_uuid") or str(uuid4()))
        light_data[UUID_PROPERTY] = data_uuid
        uuid_owners[data_uuid] = light_data.as_pointer()
        obj = bpy.data.objects.new(name=name, object_data=light_data)
        object_uuid = object_uuid or str(uuid4())
        obj[UUID_PROPERTY] = object_uuid
        uuid_owners[object_uuid] = obj.as_pointer()
        scene.collection.objects.link(obj)

    light = obj.data
    if "name" in command and command["name"] is not None:
        new_name = str(command["name"])
        if new_name and obj.name != new_name:
            obj.name = new_name

    if "light_type" in command and command["light_type"] is not None:
        lt = str(command["light_type"]).upper()
        if lt in {"POINT", "SUN", "SPOT", "AREA"} and light.type != lt:
            light.type = lt

    if "color" in command and command["color"] is not None:
        col = command["color"]
        if not isinstance(col, (list, tuple)) or len(col) < 3:
            return False, "color must be a 3-element float array", obj, object_uuid
        light.color = (float(col[0]), float(col[1]), float(col[2]))

    if "energy" in command and command["energy"] is not None:
        light.energy = float(command["energy"])

    if "matrix_world" in command and command["matrix_world"] is not None:
        mat = _parse_matrix(command["matrix_world"])
        if mat is None:
            return False, "matrix_world must be a 16-element float array", obj, object_uuid
        obj.matrix_world = mat

    if "exposure" in command and command["exposure"] is not None and hasattr(light, "exposure"):
        light.exposure = float(command["exposure"])
    if "normalize" in command and command["normalize"] is not None and hasattr(light, "normalize"):
        light.normalize = bool(command["normalize"])
    if "use_shadow" in command and command["use_shadow"] is not None and hasattr(light, "use_shadow"):
        light.use_shadow = bool(command["use_shadow"])
    if "use_custom_distance" in command and command["use_custom_distance"] is not None and hasattr(light, "use_custom_distance"):
        light.use_custom_distance = bool(command["use_custom_distance"])
    if "cutoff_distance" in command and command["cutoff_distance"] is not None and hasattr(light, "cutoff_distance"):
        light.cutoff_distance = float(command["cutoff_distance"])
    if "use_soft_falloff" in command and command["use_soft_falloff"] is not None and hasattr(light, "use_soft_falloff"):
        light.use_soft_falloff = bool(command["use_soft_falloff"])
    if "diffuse_factor" in command and command["diffuse_factor"] is not None and hasattr(light, "diffuse_factor"):
        light.diffuse_factor = float(command["diffuse_factor"])
    if "specular_factor" in command and command["specular_factor"] is not None and hasattr(light, "specular_factor"):
        light.specular_factor = float(command["specular_factor"])
    if "transmission_factor" in command and command["transmission_factor"] is not None and hasattr(light, "transmission_factor"):
        light.transmission_factor = float(command["transmission_factor"])
    if "volume_factor" in command and command["volume_factor"] is not None and hasattr(light, "volume_factor"):
        light.volume_factor = float(command["volume_factor"])
    if "shadow_soft_size" in command and command["shadow_soft_size"] is not None and hasattr(light, "shadow_soft_size"):
        light.shadow_soft_size = float(command["shadow_soft_size"])
    if "angle" in command and command["angle"] is not None and hasattr(light, "angle"):
        light.angle = float(command["angle"])
    if "spot_size" in command and command["spot_size"] is not None and hasattr(light, "spot_size"):
        light.spot_size = float(command["spot_size"])
    if "spot_blend" in command and command["spot_blend"] is not None and hasattr(light, "spot_blend"):
        light.spot_blend = float(command["spot_blend"])
    if "shape" in command and command["shape"] is not None and hasattr(light, "shape"):
        shape = str(command["shape"]).upper()
        if shape in {"SQUARE", "RECTANGLE", "DISK", "ELLIPSE"}:
            light.shape = shape
    if "size" in command and command["size"] is not None and hasattr(light, "size"):
        light.size = float(command["size"])
    if "size_y" in command and command["size_y"] is not None and hasattr(light, "size_y"):
        light.size_y = float(command["size_y"])
    if "spread" in command and command["spread"] is not None and hasattr(light, "spread"):
        light.spread = float(command["spread"])
    if "is_portal" in command and command["is_portal"] is not None and hasattr(light, "is_portal"):
        light.is_portal = bool(command["is_portal"])

    ok_props, err_props = _apply_custom_properties(obj, command.get("custom_properties"))
    if not ok_props:
        return False, err_props, obj, object_uuid

    light.update_tag()
    obj.update_tag()
    return True, "", obj, object_uuid


def apply_world_write(command: dict, scene) -> tuple[bool, str, object | None, str]:
    """Apply WRITE_WORLD_DATA to the target or active scene World."""

    world_uuid = str(command.get("world_uuid") or "")
    world = _find_in_collection(bpy.data.worlds, world_uuid) if world_uuid else getattr(scene, "world", None)
    if world is None:
        if scene is None:
            return False, "No active scene for world write", None, world_uuid
        world = bpy.data.worlds.new(str(command.get("name") or "World"))
        if world_uuid:
            world[UUID_PROPERTY] = world_uuid
        else:
            world_uuid = ensure_uuid(world)
        scene.world = world
    else:
        world_uuid = ensure_uuid(world)

    if "name" in command and command["name"] is not None:
        new_name = str(command["name"])
        if new_name and world.name != new_name:
            world.name = new_name

    # Handle the node toggle before resolving the node tree / Background node so
    # `use_nodes=True` in the same command takes effect immediately.
    if "use_nodes" in command and command["use_nodes"] is not None:
        world.use_nodes = bool(command["use_nodes"])

    wants_strength = command.get("strength") is not None
    wants_env = "environment_texture" in command and command["environment_texture"] is not None
    if (wants_strength or wants_env) and not getattr(world, "use_nodes", False):
        return (
            False,
            "World use_nodes is False; enable nodes or set use_nodes=True to apply strength/environment_texture",
            world,
            world_uuid,
        )

    bg_node = None
    node_tree = getattr(world, "node_tree", None)
    if getattr(world, "use_nodes", False) and node_tree is not None:
        for node in node_tree.nodes:
            if node.type == "BACKGROUND":
                bg_node = node
                break

    if "color" in command and command["color"] is not None:
        col = command["color"]
        if not isinstance(col, (list, tuple)) or len(col) < 3:
            return False, "color must be a 3-element float array", world, world_uuid
        rgb = (float(col[0]), float(col[1]), float(col[2]))
        if hasattr(world, "color"):
            world.color = rgb
        if bg_node is not None:
            col_in = bg_node.inputs.get("Color")
            if col_in is not None and hasattr(col_in, "default_value"):
                col_in.default_value = (rgb[0], rgb[1], rgb[2], 1.0)

    if "strength" in command and command["strength"] is not None and bg_node is not None:
        str_in = bg_node.inputs.get("Strength")
        if str_in is not None and hasattr(str_in, "default_value"):
            str_in.default_value = float(command["strength"])

    if "environment_texture" in command and node_tree is not None and bg_node is not None:
        env_path = command["environment_texture"]
        col_in = bg_node.inputs.get("Color")
        if col_in is not None:
            if not env_path:
                for link in list(col_in.links):
                    node_tree.links.remove(link)
            else:
                try:
                    image = bpy.data.images.load(str(env_path), check_existing=True)
                except RuntimeError as exc:
                    return False, f"Failed to load environment texture '{env_path}': {exc}", world, world_uuid
                env_node = None
                if col_in.is_linked and col_in.links and col_in.links[0].from_node.type == "TEX_ENVIRONMENT":
                    env_node = col_in.links[0].from_node
                else:
                    env_node = node_tree.nodes.new(type="ShaderNodeTexEnvironment")
                    node_tree.links.new(env_node.outputs["Color"], col_in)
                env_node.image = image

    ok_props, err_props = _apply_custom_properties(world, command.get("custom_properties"))
    if not ok_props:
        return False, err_props, world, world_uuid

    world.update_tag()
    return True, "", world, world_uuid


def apply_camera_write(
    command: dict,
    uuid_owners: dict[str, int],
    scene,
) -> tuple[bool, str, object | None, str]:
    """Apply WRITE_CAMERA_DATA to update or create a Blender Camera object."""

    object_uuid = str(command.get("object_uuid") or "")
    obj = _find_object_by_uuid(object_uuid)
    if obj is not None and obj.type != "CAMERA":
        return False, f"Object {object_uuid} is not a CAMERA (got {obj.type})", obj, object_uuid

    if obj is None:
        if not command.get("create_if_missing", False):
            return False, f"Camera object not found: {object_uuid}", None, object_uuid
        if scene is None:
            return False, "No active scene to link new camera", None, object_uuid
        name = str(command.get("name") or "Camera")
        cam_data = bpy.data.cameras.new(name=name)
        data_uuid = str(command.get("data_uuid") or str(uuid4()))
        cam_data[UUID_PROPERTY] = data_uuid
        uuid_owners[data_uuid] = cam_data.as_pointer()
        obj = bpy.data.objects.new(name=name, object_data=cam_data)
        object_uuid = object_uuid or str(uuid4())
        obj[UUID_PROPERTY] = object_uuid
        uuid_owners[object_uuid] = obj.as_pointer()
        scene.collection.objects.link(obj)

    cam = obj.data
    if "name" in command and command["name"] is not None:
        new_name = str(command["name"])
        if new_name and obj.name != new_name:
            obj.name = new_name

    if "matrix_world" in command and command["matrix_world"] is not None:
        mat = _parse_matrix(command["matrix_world"])
        if mat is None:
            return False, "matrix_world must be a 16-element float array", obj, object_uuid
        obj.matrix_world = mat

    if "camera_type" in command and command["camera_type"] is not None:
        ct = str(command["camera_type"]).upper()
        if ct in {"PERSP", "ORTHO", "PANO"}:
            cam.type = ct
    if "lens_mm" in command and command["lens_mm"] is not None:
        cam.lens = float(command["lens_mm"])
    if "sensor_width_mm" in command and command["sensor_width_mm"] is not None:
        cam.sensor_width = float(command["sensor_width_mm"])
    if "sensor_height_mm" in command and command["sensor_height_mm"] is not None:
        cam.sensor_height = float(command["sensor_height_mm"])
    if "sensor_fit" in command and command["sensor_fit"] is not None:
        sf = str(command["sensor_fit"]).upper()
        if sf in {"AUTO", "HORIZONTAL", "VERTICAL"}:
            cam.sensor_fit = sf
    if "shift_x" in command and command["shift_x"] is not None:
        cam.shift_x = float(command["shift_x"])
    if "shift_y" in command and command["shift_y"] is not None:
        cam.shift_y = float(command["shift_y"])
    if "ortho_scale" in command and command["ortho_scale"] is not None:
        cam.ortho_scale = float(command["ortho_scale"])
    if "clip_start" in command and command["clip_start"] is not None:
        cam.clip_start = float(command["clip_start"])
    if "clip_end" in command and command["clip_end"] is not None:
        cam.clip_end = float(command["clip_end"])
    dof_cmd = command.get("dof")
    if isinstance(dof_cmd, dict) and getattr(cam, "dof", None) is not None:
        dof = cam.dof
        if "use_dof" in dof_cmd and dof_cmd["use_dof"] is not None:
            dof.use_dof = bool(dof_cmd["use_dof"])
        if "focus_distance" in dof_cmd and dof_cmd["focus_distance"] is not None:
            dof.focus_distance = max(0.001, float(dof_cmd["focus_distance"]))
        if "aperture_fstop" in dof_cmd and dof_cmd["aperture_fstop"] is not None:
            dof.aperture_fstop = max(0.1, float(dof_cmd["aperture_fstop"]))
        if "aperture_blades" in dof_cmd and dof_cmd["aperture_blades"] is not None:
            dof.aperture_blades = int(dof_cmd["aperture_blades"])
        if "aperture_rotation" in dof_cmd and dof_cmd["aperture_rotation"] is not None:
            dof.aperture_rotation = float(dof_cmd["aperture_rotation"])
        if "aperture_ratio" in dof_cmd and dof_cmd["aperture_ratio"] is not None:
            dof.aperture_ratio = max(0.01, float(dof_cmd["aperture_ratio"]))
    if command.get("set_active", False) and scene is not None:
        scene.camera = obj

    ok_props, err_props = _apply_custom_properties(obj, command.get("custom_properties"))
    if not ok_props:
        return False, err_props, obj, object_uuid

    cam.update_tag()
    obj.update_tag()
    return True, "", obj, object_uuid


def apply_frame_write(command: dict, scene) -> tuple[bool, str, int]:
    """Apply WRITE_FRAME to set Blender's current scene frame."""

    if scene is None:
        return False, "No active scene", 0
    if "frame" not in command or command["frame"] is None:
        return False, "Missing frame field", int(scene.frame_current)
    frame = int(command["frame"])
    scene.frame_set(frame)
    return True, "", frame


def apply_custom_properties_write(command: dict, scene) -> tuple[bool, str, object | None, str]:
    """Apply WRITE_CUSTOM_PROPERTIES to any Blender datablock."""

    target_type = str(command.get("target_type") or "").upper()
    target_uuid = str(command.get("uuid") or "")
    target = None
    if target_type == "SCENE":
        if target_uuid:
            scenes = getattr(bpy.data, "scenes", None)
            target = _find_in_collection(scenes, target_uuid) if scenes is not None else None
            if target is None:
                return False, f"Scene not found for uuid: {target_uuid}", None, target_uuid
        else:
            target = scene
    elif target_type == "OBJECT":
        target = _find_object_by_uuid(target_uuid)
    elif target_type == "MESH":
        target = _find_mesh_by_uuid(target_uuid)
    elif target_type == "MATERIAL":
        target = _find_material_by_uuid(target_uuid)
    elif target_type == "LIGHT":
        target = _find_in_collection(bpy.data.lights, target_uuid)
        if target is None:
            obj = _find_object_by_uuid(target_uuid)
            if obj is not None and obj.type == "LIGHT":
                target = obj.data
    elif target_type == "WORLD":
        target = _find_in_collection(bpy.data.worlds, target_uuid) if target_uuid else getattr(scene, "world", None)
    elif target_type == "CAMERA":
        target = _find_in_collection(bpy.data.cameras, target_uuid)
        if target is None:
            obj = _find_object_by_uuid(target_uuid)
            if obj is not None and obj.type == "CAMERA":
                target = obj.data
    else:
        return False, f"Unsupported target_type: {target_type}", None, target_uuid

    if target is None:
        return False, f"{target_type} not found: {target_uuid}", None, target_uuid

    ok_props, err_props = _apply_custom_properties(target, command.get("custom_properties"))
    if not ok_props:
        return False, err_props, target, target_uuid

    if hasattr(target, "update_tag"):
        target.update_tag()
    return True, "", target, target_uuid


def apply_delete_datablock(command: dict) -> tuple[bool, str, str]:
    """Apply DELETE_DATABLOCK to remove an OBJECT, MATERIAL, LIGHT, MESH, or CAMERA by UUID."""

    target_type = str(command.get("target_type") or "").upper()
    target_uuid = str(command.get("uuid") or "")
    if not target_uuid:
        return False, "Missing uuid", target_uuid

    if target_type == "OBJECT":
        obj = _find_object_by_uuid(target_uuid)
        if obj is None:
            return False, f"Object not found: {target_uuid}", target_uuid
        bpy.data.objects.remove(obj, do_unlink=True)
        return True, "", target_uuid
    if target_type == "MATERIAL":
        mat = _find_material_by_uuid(target_uuid)
        if mat is None:
            return False, f"Material not found: {target_uuid}", target_uuid
        bpy.data.materials.remove(mat, do_unlink=True)
        return True, "", target_uuid
    if target_type == "MESH":
        mesh = _find_mesh_by_uuid(target_uuid)
        if mesh is None:
            return False, f"Mesh not found: {target_uuid}", target_uuid
        bpy.data.meshes.remove(mesh, do_unlink=True)
        return True, "", target_uuid
    if target_type == "LIGHT":
        light = _find_in_collection(bpy.data.lights, target_uuid)
        if light is None:
            obj = _find_object_by_uuid(target_uuid)
            if obj is not None and obj.type == "LIGHT":
                bpy.data.objects.remove(obj, do_unlink=True)
                return True, "", target_uuid
            return False, f"Light not found: {target_uuid}", target_uuid
        bpy.data.lights.remove(light, do_unlink=True)
        return True, "", target_uuid
    if target_type == "CAMERA":
        cam = _find_in_collection(bpy.data.cameras, target_uuid)
        if cam is None:
            obj = _find_object_by_uuid(target_uuid)
            if obj is not None and obj.type == "CAMERA":
                bpy.data.objects.remove(obj, do_unlink=True)
                return True, "", target_uuid
            return False, f"Camera not found: {target_uuid}", target_uuid
        bpy.data.cameras.remove(cam, do_unlink=True)
        return True, "", target_uuid

    return False, f"Unsupported target_type: {target_type}", target_uuid


# ---------------------------------------------------------------------------
# Generic "write anything" primitives
# ---------------------------------------------------------------------------

_TARGET_COLLECTIONS = {
    "OBJECT": "objects",
    "MESH": "meshes",
    "MATERIAL": "materials",
    "LIGHT": "lights",
    "WORLD": "worlds",
    "CAMERA": "cameras",
    "SCENE": "scenes",
    "TEXT": "texts",
    "IMAGE": "images",
    "NODE_TREE": "node_groups",
    "COLLECTION": "collections",
    "CURVE": "curves",
    "ARMATURE": "armatures",
}


def _jsonable(value, _depth=0):
    """Best-effort conversion of arbitrary Blender/Python/numpy values to JSON-compatible data."""

    if _depth > 8:
        return repr(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, dict):
        return {str(k): _jsonable(v, _depth + 1) for k, v in value.items()}
    if hasattr(value, "to_dict"):
        try:
            return _jsonable(value.to_dict(), _depth + 1)
        except Exception:
            pass
    if hasattr(value, "tolist"):
        try:
            return _jsonable(value.tolist(), _depth + 1)
        except Exception:
            pass
    if isinstance(value, bpy.types.ID):
        return value.name
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v, _depth + 1) for v in value]
    try:
        return [_jsonable(v, _depth + 1) for v in value]  # mathutils types, bpy_prop_array, ...
    except TypeError:
        return repr(value)


def _resolve_target(command: dict, scene) -> tuple[object | None, str]:
    """Resolve a datablock from target_type + uuid (or target_name)."""

    target_type = str(command.get("target_type") or "").upper()
    ident = str(command.get("uuid") or "")
    name = command.get("target_name")
    if target_type == "SCENE" and not ident and not name:
        return (scene, "") if scene is not None else (None, "No active scene")
    if target_type == "WORLD" and not ident and not name:
        world = getattr(scene, "world", None)
        return (world, "") if world is not None else (None, "Scene has no world")
    collection_name = _TARGET_COLLECTIONS.get(target_type)
    if collection_name is None:
        return None, f"Unsupported target_type: {target_type}"
    collection = getattr(bpy.data, collection_name)
    target = _find_in_collection(collection, ident) if ident else None
    if target is None and name:
        target = collection.get(str(name))
    if target is None and ident and target_type in {"LIGHT", "CAMERA"}:
        obj = _find_object_by_uuid(ident)
        if obj is not None and obj.data is not None:
            target = obj.data
    if target is None:
        return None, f"{target_type} not found: {ident or name}"
    return target, ""


def _parse_rna_path(path: str) -> list[tuple[str, object]]:
    """Tokenize a path like modifiers['Sub'].levels / location[2] / ["key"] into attr/item steps."""

    tokens: list[tuple[str, object]] = []
    i, n = 0, len(path)
    while i < n:
        c = path[i]
        if c == ".":
            i += 1
        elif c == "[":
            i += 1
            if i < n and path[i] in "\"'":
                quote = path[i]
                i += 1
                chars = []
                while i < n and path[i] != quote:
                    if path[i] == "\\" and i + 1 < n:
                        i += 1
                    chars.append(path[i])
                    i += 1
                i += 1
                if i >= n or path[i] != "]":
                    raise ValueError(f"Malformed data_path: {path}")
                i += 1
                tokens.append(("item", "".join(chars)))
            else:
                end = path.find("]", i)
                if end < 0:
                    raise ValueError(f"Malformed data_path: {path}")
                tokens.append(("item", int(path[i:end])))
                i = end + 1
        else:
            start = i
            while i < n and (path[i].isalnum() or path[i] == "_"):
                i += 1
            if start == i:
                raise ValueError(f"Malformed data_path: {path}")
            tokens.append(("attr", path[start:i]))
    if not tokens:
        raise ValueError("Empty data_path")
    return tokens


def _walk_tokens(root, tokens):
    current = root
    for kind, key in tokens:
        current = getattr(current, key) if kind == "attr" else current[key]
    return current


def _resolve_rna_value(value, scene):
    if isinstance(value, dict) and "$ref" in value:
        ref = value["$ref"]
        if not isinstance(ref, dict):
            raise ValueError("$ref must be an object with target_type and uuid")
        target, error = _resolve_target(ref, scene)
        if target is None:
            raise ValueError(error)
        return target
    return value


def apply_rna_property(command: dict, scene, read: bool = False):
    """Set (or read) an arbitrary RNA / ID property by data_path on any supported datablock."""

    target, error = _resolve_target(command, scene)
    target_uuid = str(command.get("uuid") or "")
    if target is None:
        return False, error, None, target_uuid, None
    data_path = str(command.get("data_path") or "")
    try:
        tokens = _parse_rna_path(data_path)
        if read:
            return True, "", target, target_uuid, _jsonable(_walk_tokens(target, tokens))
        if "value" not in command:
            return False, "Missing value", target, target_uuid, None
        value = _resolve_rna_value(command["value"], scene)
        container = _walk_tokens(target, tokens[:-1])
        kind, key = tokens[-1]
        if isinstance(key, str) and (key == UUID_PROPERTY or key in _RESERVED_PROP_KEYS):
            return False, f"Cannot modify reserved property '{key}' via WRITE_RNA_PROPERTY", target, target_uuid, None
        if kind == "attr":
            setattr(container, key, value)
        else:
            container[key] = value
        if hasattr(target, "update_tag"):
            target.update_tag()
        return True, "", target, target_uuid, _jsonable(_walk_tokens(target, tokens))
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}", target, target_uuid, None


def materialize_payload(
    command: dict,
    shm_cache: IncomingSharedMemoryCache,
    client_key=None,
    *,
    cache_mapping: bool = True,
) -> bool:
    """Copy a write-back payload into ``command["_payload_bytes"]``.

    Used when a write command cannot run yet (undo transition, text input, missing scene),
    so the client's shared memory window stays bounded by one timer tick instead of the
    whole deferral period, and the client may reuse its buffer immediately.

    One-off dedicated blocks (``offset == 0`` and ``total_size == size``) and callers with
    ``cache_mapping=False`` are mapped transiently and closed immediately after copying so
    Windows named shared-memory handles are never retained until client disconnect.
    """

    if command.get("_payload_bytes") is not None:
        return True
    shm_info = command.get("shared_memory")
    if not isinstance(shm_info, dict):
        return False
    name = str(shm_info.get("name") or "")
    offset = int(shm_info.get("offset", 0))
    size = int(shm_info.get("size", 0))
    total_size = int(shm_info.get("total_size", 0))
    if not name or offset < 0 or size < 0 or total_size < 0:
        return False
    if size == 0:
        command["_payload_bytes"] = b""
        return True
    is_one_off = (offset == 0 and total_size == size)
    try:
        if not cache_mapping or is_one_off:
            target_size = max(total_size, offset + size)
            mapping = open_existing_readonly_shm(name, target_size)
            try:
                command["_payload_bytes"] = bytes(mapping[offset:offset + size])
            finally:
                mapping.close()
        else:
            mapping = shm_cache.get_mapping(name, offset + size, total_size=total_size, owner=client_key)
            command["_payload_bytes"] = bytes(mapping[offset:offset + size])
    except (OSError, ValueError):
        return False
    return True


def _payload_buffer(command: dict, shm_cache: IncomingSharedMemoryCache, needed: int, client_key=None):
    """Return ``(buffer, base_offset)`` for a command payload, preferring a materialised copy."""

    if needed < 0:
        raise ValueError("Invalid negative payload size")
    data = command.get("_payload_bytes")
    if data is not None:
        if len(data) < needed:
            raise ValueError("Materialized payload shorter than required size")
        return data, 0
    shm_info = command.get("shared_memory")
    if not isinstance(shm_info, dict):
        raise ValueError("Missing shared_memory descriptor")
    name = str(shm_info.get("name") or "")
    offset = int(shm_info.get("offset", 0))
    size = int(shm_info.get("size", needed))
    total_size = int(shm_info.get("total_size", 0))
    if not name or offset < 0 or size < needed or total_size < 0:
        raise ValueError("Invalid shared_memory descriptor")
    is_one_off = (offset == 0 and total_size == size)
    if is_one_off:
        target_size = max(total_size, offset + size)
        mapping = open_existing_readonly_shm(name, target_size)
        try:
            raw = bytes(mapping[offset:offset + size])
        finally:
            mapping.close()
        command["_payload_bytes"] = raw
        return raw, 0
    mapping = shm_cache.get_mapping(name, offset + needed, total_size=total_size, owner=client_key)
    return mapping, offset


def _read_shm_bytes(command: dict, shm_cache: IncomingSharedMemoryCache, client_key=None) -> bytes:
    materialized = command.get("_payload_bytes")
    if materialized is not None:
        return bytes(materialized)
    shm_info = command.get("shared_memory")
    if not isinstance(shm_info, dict):
        raise ValueError("Missing shared_memory descriptor")
    name = str(shm_info.get("name") or "")
    offset = int(shm_info.get("offset", 0))
    size = int(shm_info.get("size", 0))
    total_size = int(shm_info.get("total_size", 0))
    if not name or offset < 0 or size < 0 or total_size < 0:
        raise ValueError("Invalid shared_memory descriptor")
    if size == 0:
        return b""
    is_one_off = (offset == 0 and total_size == size)
    if is_one_off:
        target_size = max(total_size, offset + size)
        mapping = open_existing_readonly_shm(name, target_size)
        try:
            raw = bytes(mapping[offset:offset + size])
        finally:
            mapping.close()
        command["_payload_bytes"] = raw
        return raw
    mapping = shm_cache.get_mapping(name, offset + size, total_size=total_size, owner=client_key)
    return bytes(mapping[offset:offset + size])


def apply_text_block_write(command: dict, shm_cache: IncomingSharedMemoryCache, uuid_owners: dict[str, int], client_key=None):
    """Create/update a bpy.data.texts block (arbitrary text, JSON, shader source...)."""

    text_uuid = str(command.get("text_uuid") or "")
    name = command.get("name")
    text_block = _find_in_collection(bpy.data.texts, text_uuid) if text_uuid else None
    if text_block is None and not text_uuid and name:
        text_block = bpy.data.texts.get(str(name))
    if text_block is None:
        if not command.get("create_if_missing", True):
            return False, f"Text block not found: {text_uuid or name}", None, text_uuid, None
        text_block = bpy.data.texts.new(str(name or "ADLiveLink.txt"))
        if text_uuid:
            text_block[UUID_PROPERTY] = text_uuid
        uuid_owners[ensure_uuid(text_block)] = text_block.as_pointer()
    elif name and text_block.name != str(name):
        text_block.name = str(name)

    try:
        content = None
        if isinstance(command.get("text"), str):
            content = command["text"]
        elif isinstance(command.get("shared_memory"), dict):
            content = _read_shm_bytes(command, shm_cache, client_key).decode("utf-8")
        if content is not None:
            if command.get("append", False):
                text_block.write(content)
            else:
                text_block.clear()
                text_block.write(content)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}", text_block, ensure_uuid(text_block), None

    if command.get("fake_user", True):
        text_block.use_fake_user = True
    ok_props, err_props = _apply_custom_properties(text_block, command.get("custom_properties"))
    if not ok_props:
        return False, err_props, text_block, ensure_uuid(text_block), None
    return True, "", text_block, ensure_uuid(text_block), {
        "name": text_block.name,
        "length": len(text_block.as_string()),
    }


def apply_binary_blob_write(command: dict, shm_cache: IncomingSharedMemoryCache, scene, client_key=None):
    """Store raw bytes as an ID property (persisted inside the .blend) on any datablock."""

    target, error = _resolve_target(command, scene)
    target_uuid = str(command.get("uuid") or "")
    if target is None:
        return False, error, None, target_uuid, None
    key = str(command.get("key") or "")
    if not key or key.startswith("_"):
        return False, "key must be a non-empty string not starting with '_'", target, target_uuid, None

    b64_key = f"{key}__b64"
    if command.get("delete", False):
        for k in (key, b64_key):
            if k in target:
                del target[k]
        return True, "", target, target_uuid, {"deleted": True}

    try:
        data = _read_shm_bytes(command, shm_cache, client_key) if command.get("size", 0) else b""
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}", target, target_uuid, None

    storage = "bytes"
    try:
        target[key] = data
        if b64_key in target:
            del target[b64_key]
        if not isinstance(target[key], (bytes, bytearray)):
            raise TypeError("bytes ID property not supported")
    except (TypeError, ValueError):
        storage = "base64"
        if key in target:
            del target[key]
        target[b64_key] = base64.b64encode(data).decode("ascii")
    return True, "", target, target_uuid, {"storage": storage, "size": len(data)}


def apply_exec_python(command: dict, shm_cache: IncomingSharedMemoryCache, scene, client_key=None):
    """Run a script on Blender's main thread. Caller MUST enforce the user opt-in gate."""

    code = command.get("code")
    if not isinstance(code, str) or not code.strip():
        return False, "Missing code", None, ""
    payload = None
    if isinstance(command.get("shared_memory"), dict):
        try:
            payload = _read_shm_bytes(command, shm_cache, client_key)
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}", None, ""
    env = {
        "__name__": "__adlivelink_exec__",
        "bpy": bpy,
        "args": command.get("args"),
        "scene": scene,
        "payload": payload,
        "result": None,
    }
    out = io.StringIO()
    try:
        compiled = compile(code, "<adlivelink-exec>", "exec")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            exec(compiled, env)
    except Exception as exc:
        tb = traceback.format_exc(limit=-3)
        return False, f"{type(exc).__name__}: {exc}\n{tb}", None, out.getvalue()
    return True, "", _jsonable(env.get("result")), out.getvalue()


def apply_read_image_pixels(command: dict, control) -> tuple[bool, str, str, dict | None]:
    """Read image pixels (rgba8 / rgba32f) or packed raw file bytes on demand."""

    image_uuid = str(command.get("image_uuid") or command.get("uuid") or "")
    image_name = command.get("image_name") or command.get("target_name")
    image = _find_in_collection(bpy.data.images, image_uuid) if image_uuid else None
    if image is None and image_name:
        image = bpy.data.images.get(str(image_name))
    if image is None:
        return False, f"Image not found: {image_uuid or image_name}", image_uuid, None

    image_uuid = ensure_uuid(image)
    mode = str(command.get("mode") or command.get("format") or "rgba8").lower()
    inline_b64 = bool(command.get("inline_base64", False))
    size = getattr(image, "size", (0, 0))
    width = int(size[0]) if len(size) >= 1 else 0
    height = int(size[1]) if len(size) >= 2 else 0
    channels = int(getattr(image, "channels", 4) or 4)
    cs = getattr(image, "colorspace_settings", None)
    colorspace = str(getattr(cs, "name", "") or "") if cs is not None else ""

    try:
        if mode == "packed":
            packed = getattr(image, "packed_file", None)
            if packed is None:
                return False, f"Image '{image.name}' is not packed", image_uuid, None
            raw_bytes = bytes(packed.data)
        elif mode in {"rgba8", "rgba32f"}:
            pixel_count = width * height * 4
            if pixel_count <= 0:
                raw_bytes = b""
            elif np is not None:
                buf = np.empty(pixel_count, dtype=np.float32)
                image.pixels.foreach_get(buf)
                if mode == "rgba8":
                    raw_bytes = np.clip(buf * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8).tobytes()
                else:
                    raw_bytes = buf.tobytes()
            else:
                buf = array("f", [0.0]) * pixel_count
                image.pixels.foreach_get(buf)
                if mode == "rgba8":
                    raw_bytes = bytes(max(0, min(255, int(v * 255.0 + 0.5))) for v in buf)
                else:
                    raw_bytes = buf.tobytes()
        else:
            return False, f"Unsupported READ_IMAGE_PIXELS mode: {mode} (use rgba8, rgba32f, or packed)", image_uuid, None
    except Exception as exc:
        return False, f"Failed to read image '{image.name}': {type(exc).__name__}: {exc}", image_uuid, None

    result: dict = {
        "image_uuid": image_uuid,
        "name": str(image.name),
        "width": width,
        "height": height,
        "channels": 4 if mode in {"rgba8", "rgba32f"} else channels,
        "format": mode,
        "colorspace": colorspace,
        "file_format": str(getattr(image, "file_format", "") or ""),
        "size": len(raw_bytes),
    }
    if inline_b64:
        result["data_b64"] = base64.b64encode(raw_bytes).decode("ascii")
    elif raw_bytes and control is not None:
        result["shared_memory"] = control.mailboxes.write(f"image:{image_uuid}:{mode}", raw_bytes)
    return True, "", image_uuid, result


def _find_modifier(obj, command: dict):
    modifiers = getattr(obj, "modifiers", None)
    if modifiers is None:
        return None, -1, "Object does not support modifiers"
    name = command.get("name")
    if name is not None and str(name) != "":
        name_str = str(name)
        for idx, mod in enumerate(modifiers):
            if mod.name == name_str:
                return mod, idx, ""
        return None, -1, f"Modifier not found: {name_str}"
    if "index" in command and command["index"] is not None:
        idx = int(command["index"])
        if 0 <= idx < len(modifiers):
            return modifiers[idx], idx, ""
        return None, -1, f"Modifier index out of range: {idx}"
    if "from_index" in command and command["from_index"] is not None:
        idx = int(command["from_index"])
        if 0 <= idx < len(modifiers):
            return modifiers[idx], idx, ""
        return None, -1, f"Modifier from_index out of range: {idx}"
    return None, -1, "Missing modifier name or index"


def _apply_modifier_fields(mod, command: dict, scene) -> None:
    if command.get("new_name"):
        mod.name = str(command["new_name"])
    for flag in ("show_viewport", "show_render", "show_in_editmode", "show_on_cage", "is_active"):
        if flag in command and command[flag] is not None and hasattr(mod, flag):
            setattr(mod, flag, bool(command[flag]))

    props = command.get("properties")
    if isinstance(props, dict):
        for key, raw_val in props.items():
            if not isinstance(key, str) or not hasattr(mod, key):
                raise ValueError(f"Unknown modifier property: {key}")
            val = _resolve_rna_value(raw_val, scene)
            rna_prop = mod.bl_rna.properties.get(key)
            if rna_prop is not None and rna_prop.type == "ENUM" and getattr(rna_prop, "is_enum_flag", False):
                if isinstance(val, (list, tuple, set)):
                    val = set(str(item) for item in val)
            setattr(mod, key, val)

    node_inputs = command.get("node_inputs")
    if mod.type == "NODES" and node_inputs is not None:
        name_to_ident: dict[str, str] = {}
        ng = getattr(mod, "node_group", None)
        interface = getattr(ng, "interface", None) if ng is not None else None
        items_tree = getattr(interface, "items_tree", None) if interface is not None else None
        if items_tree is not None:
            for item in items_tree:
                if getattr(item, "item_type", "") == "SOCKET" and getattr(item, "in_out", "") == "INPUT":
                    ident = str(getattr(item, "identifier", ""))
                    if ident:
                        name_to_ident[str(getattr(item, "name", ident))] = ident
                        name_to_ident[ident] = ident

        if isinstance(node_inputs, dict):
            entries = [{"identifier": k, "value": v} for k, v in node_inputs.items()]
        elif isinstance(node_inputs, list):
            entries = [e for e in node_inputs if isinstance(e, dict)]
        else:
            raise ValueError("node_inputs must be a dict or list of objects")

        props = getattr(mod, "properties", None)
        sockets = getattr(props, "inputs", None) if props is not None else None
        if sockets is None:
            raise ValueError("Modifier does not expose Geometry Nodes inputs")

        for entry in entries:
            key = str(entry.get("identifier") or entry.get("name") or "")
            ident = name_to_ident.get(key, key)
            if not ident:
                continue
            socket = getattr(sockets, ident, None)
            if socket is None:
                raise ValueError(f"Unknown Geometry Nodes input: {key}")
            if "value" in entry:
                socket.value = _resolve_rna_value(entry["value"], scene)
            if "use_attribute" in entry and entry["use_attribute"] is not None:
                socket.type = "ATTRIBUTE" if bool(entry["use_attribute"]) else "VALUE"
            if "attribute_name" in entry and entry["attribute_name"] is not None:
                socket.attribute_name = str(entry["attribute_name"])


def apply_modifier_write(command: dict, uuid_owners: dict[str, int], scene):
    """Add, remove, reorder, or update modifiers (including Geometry Nodes inputs) on an object."""

    object_uuid = str(command.get("object_uuid") or "")
    obj = _find_object_by_uuid(object_uuid) if object_uuid else None
    if obj is None and command.get("object_name"):
        obj = bpy.data.objects.get(str(command["object_name"]))
    if obj is None:
        return False, f"Object not found: {object_uuid or command.get('object_name', '')}", None, object_uuid, None

    actual_uuid = ensure_uuid(obj)
    action = str(command.get("action") or "UPDATE").upper()
    modifiers = getattr(obj, "modifiers", None)
    if modifiers is None:
        return False, f"Object '{obj.name}' does not support modifiers", obj, actual_uuid, None

    def _modifier_sockets_for_inputs(mod, node_inputs):
        """Yield target input sockets touched by a node_inputs command (best effort)."""

        ng = getattr(mod, "node_group", None)
        interface = getattr(ng, "interface", None) if ng is not None else None
        items_tree = getattr(interface, "items_tree", None) if interface is not None else None
        name_to_ident: dict[str, str] = {}
        if items_tree is not None:
            for item in items_tree:
                if getattr(item, "item_type", "") == "SOCKET" and getattr(item, "in_out", "") == "INPUT":
                    ident = str(getattr(item, "identifier", ""))
                    if ident:
                        name_to_ident[str(getattr(item, "name", ident))] = ident
                        name_to_ident[ident] = ident
        if isinstance(node_inputs, dict):
            entries = [{"identifier": k, "value": v} for k, v in node_inputs.items()]
        elif isinstance(node_inputs, list):
            entries = [e for e in node_inputs if isinstance(e, dict)]
        else:
            return
        props = getattr(mod, "properties", None)
        sockets = getattr(props, "inputs", None) if props is not None else None
        if sockets is None:
            return
        for entry in entries:
            key = str(entry.get("identifier") or entry.get("name") or "")
            ident = name_to_ident.get(key, key)
            socket = getattr(sockets, ident, None) if ident else None
            if socket is not None:
                yield socket, entry

    def _snapshot_modifier_state(mod, cmd):
        attrs = {"name": mod.name}
        for flag in ("show_viewport", "show_render", "show_in_editmode", "show_on_cage", "is_active"):
            if flag in cmd and cmd[flag] is not None and hasattr(mod, flag):
                attrs[flag] = getattr(mod, flag)
        props = cmd.get("properties")
        if isinstance(props, dict):
            for key in props:
                if isinstance(key, str) and hasattr(mod, key):
                    try:
                        attrs[key] = _copy_value(getattr(mod, key))
                    except Exception:
                        pass
        sockets = []
        if getattr(mod, "type", "") == "NODES" and cmd.get("node_inputs") is not None:
            try:
                for socket, entry in _modifier_sockets_for_inputs(mod, cmd.get("node_inputs")):
                    state = {}
                    if "value" in entry and hasattr(socket, "value"):
                        state["value"] = _copy_value(socket.value)
                    if entry.get("use_attribute") is not None and hasattr(socket, "type"):
                        state["type"] = socket.type
                    if entry.get("attribute_name") is not None and hasattr(socket, "attribute_name"):
                        state["attribute_name"] = socket.attribute_name
                    sockets.append((socket, state))
            except Exception:
                sockets = []
        return attrs, sockets

    def _restore_modifier_state(mod, snapshot) -> None:
        attrs, sockets = snapshot
        for key, value in attrs.items():
            try:
                setattr(mod, key, _copy_value(value))
            except Exception:
                pass
        for socket, state in sockets:
            for attr, value in state.items():
                try:
                    setattr(socket, attr, _copy_value(value))
                except Exception:
                    pass

    added_mod = None
    try:
        if action == "ADD":
            mod_type = str(command.get("modifier_type") or command.get("type") or "").upper()
            if not mod_type:
                return False, "Missing modifier_type for ADD", obj, actual_uuid, None
            mod_name = str(command.get("name") or mod_type.title())
            mod = modifiers.new(name=mod_name, type=mod_type)
            added_mod = mod
            target_idx = command.get("index")
            if target_idx is not None:
                cur_idx = len(modifiers) - 1
                dst_idx = max(0, min(cur_idx, int(target_idx)))
                if dst_idx != cur_idx:
                    modifiers.move(cur_idx, dst_idx)
            _apply_modifier_fields(mod, command, scene)
            obj.update_tag()
            final_idx = list(modifiers).index(mod)
            return True, "", obj, actual_uuid, {"action": "ADD", "name": mod.name, "type": mod.type, "index": final_idx}

        if action == "REMOVE":
            mod, idx, err = _find_modifier(obj, command)
            if mod is None:
                return False, err, obj, actual_uuid, None
            removed_name = mod.name
            modifiers.remove(mod)
            obj.update_tag()
            return True, "", obj, actual_uuid, {"action": "REMOVE", "name": removed_name, "index": idx}

        if action == "MOVE":
            mod, from_idx, err = _find_modifier(obj, command)
            if mod is None:
                return False, err, obj, actual_uuid, None
            if "to_index" not in command or command["to_index"] is None:
                return False, "Missing to_index for MOVE", obj, actual_uuid, None
            to_idx = max(0, min(len(modifiers) - 1, int(command["to_index"])))
            if from_idx != to_idx:
                modifiers.move(from_idx, to_idx)
            obj.update_tag()
            return True, "", obj, actual_uuid, {"action": "MOVE", "name": mod.name, "from_index": from_idx, "to_index": to_idx}

        if action == "UPDATE":
            mod, idx, err = _find_modifier(obj, command)
            if mod is None:
                return False, err, obj, actual_uuid, None
            mod_snapshot = _snapshot_modifier_state(mod, command)
            try:
                _apply_modifier_fields(mod, command, scene)
            except Exception as exc:
                _restore_modifier_state(mod, mod_snapshot)
                try:
                    obj.update_tag()
                except Exception:
                    pass
                return False, f"{type(exc).__name__}: {exc}", obj, actual_uuid, None
            obj.update_tag()
            return True, "", obj, actual_uuid, {"action": "UPDATE", "name": mod.name, "type": mod.type, "index": idx}

        return False, f"Unsupported WRITE_MODIFIER action: {action}", obj, actual_uuid, None
    except Exception as exc:
        if added_mod is not None:
            try:
                modifiers.remove(added_mod)
            except Exception:
                try:
                    obj.modifiers.remove(added_mod)
                except Exception:
                    pass
            try:
                obj.update_tag()
            except Exception:
                pass
        return False, f"{type(exc).__name__}: {exc}", obj, actual_uuid, None
