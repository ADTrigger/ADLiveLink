"""Main-thread extraction of changed Blender data."""

from __future__ import annotations

from array import array
import ctypes

import bpy
try:
    import numpy as np
except ImportError:
    np = None

from .uuid_registry import UUID_PROPERTY, ensure_uuid

MESH_CONVERTIBLE_TYPES = frozenset({"MESH", "CURVE", "SURFACE", "FONT", "META"})
_IGNORED_CUSTOM_PROP_KEYS = frozenset({UUID_PROPERTY, "_RNA_UI"})


def _to_json_compatible(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "to_dict"):
        try:
            return _to_json_compatible(value.to_dict())
        except Exception:
            return None
    if hasattr(value, "to_list"):
        try:
            return [_to_json_compatible(item) for item in value.to_list()]
        except Exception:
            return None
    if isinstance(value, dict):
        result = {}
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            converted = _to_json_compatible(v)
            if converted is not None or v is None:
                result[k] = converted
        return result
    if isinstance(value, (list, tuple)):
        return [_to_json_compatible(item) for item in value]
    return None


def collect_custom_properties(data_block) -> dict:
    """Extract user-defined JSON-serializable IDProperties from a Blender datablock."""

    result = {}
    if not hasattr(data_block, "keys"):
        return result
    for key in data_block.keys():
        if not isinstance(key, str) or key in _IGNORED_CUSTOM_PROP_KEYS or key.startswith("_"):
            continue
        raw = data_block[key]
        converted = _to_json_compatible(raw)
        if converted is not None or raw is None:
            result[key] = converted
    return result


def _matrix_values(matrix) -> list[float]:
    return [float(value) for row in matrix for value in row]


def _mesh_binary(mesh) -> tuple[bytearray | bytes, dict]:
    """Extract vertex coords, normals, pre-triangulated indices, material indices, and active UVs."""

    mesh.calc_loop_triangles()
    vertex_count = len(mesh.vertices)
    triangle_count = len(mesh.loop_triangles)
    index_count = triangle_count * 3
    loop_count = len(mesh.loops)

    uv_layer = mesh.uv_layers.active if hasattr(mesh, "uv_layers") else None
    has_uv = uv_layer is not None and loop_count > 0 and triangle_count > 0
    per_corner_normals = hasattr(mesh, "corner_normals") and loop_count > 0 and triangle_count > 0

    coordinates_bytes = vertex_count * 12
    normals_bytes = (index_count * 12) if per_corner_normals else (vertex_count * 12)
    indices_bytes = index_count * 4
    material_indices_bytes = triangle_count * 4
    uvs_bytes = (loop_count * 8) if has_uv else 0
    triangle_loops_bytes = (index_count * 4) if has_uv else 0
    total_bytes = (
        coordinates_bytes
        + normals_bytes
        + indices_bytes
        + material_indices_bytes
        + uvs_bytes
        + triangle_loops_bytes
    )

    if np is not None:
        buffer = bytearray(total_bytes)
        view = memoryview(buffer)
        offset = 0
        if vertex_count:
            coords = np.frombuffer(view[offset:offset + coordinates_bytes], dtype=np.float32)
            mesh.vertices.foreach_get("co", coords)
        offset += coordinates_bytes
        if per_corner_normals:
            loop_normals = np.empty(loop_count * 3, dtype=np.float32)
            mesh.corner_normals.foreach_get("vector", loop_normals)
            tri_loops_arr = np.empty(index_count, dtype=np.uint32)
            mesh.loop_triangles.foreach_get("loops", tri_loops_arr)
            dst_normals = np.frombuffer(view[offset:offset + normals_bytes], dtype=np.float32).reshape(index_count, 3)
            dst_normals[:] = loop_normals.reshape(loop_count, 3)[tri_loops_arr]
        elif vertex_count:
            normals = np.frombuffer(view[offset:offset + normals_bytes], dtype=np.float32)
            mesh.vertices.foreach_get("normal", normals)
        offset += normals_bytes
        if index_count:
            indices = np.frombuffer(view[offset:offset + indices_bytes], dtype=np.uint32)
            mesh.loop_triangles.foreach_get("vertices", indices)
        offset += indices_bytes
        if triangle_count:
            mat_indices = np.frombuffer(view[offset:offset + material_indices_bytes], dtype=np.int32)
            mesh.loop_triangles.foreach_get("material_index", mat_indices)
        offset += material_indices_bytes
        if has_uv:
            uvs = np.frombuffer(view[offset:offset + uvs_bytes], dtype=np.float32)
            uv_layer.uv.foreach_get("vector", uvs)
            offset += uvs_bytes
            tri_loops = np.frombuffer(view[offset:offset + triangle_loops_bytes], dtype=np.uint32)
            mesh.loop_triangles.foreach_get("loops", tri_loops)
        payload: bytearray | bytes = buffer
    else:
        coordinates = array("f", [0.0]) * (vertex_count * 3)
        indices = array("I", [0]) * index_count
        mat_indices = array("i", [0]) * triangle_count
        if vertex_count:
            mesh.vertices.foreach_get("co", coordinates)
        if index_count:
            mesh.loop_triangles.foreach_get("vertices", indices)
        if triangle_count:
            mesh.loop_triangles.foreach_get("material_index", mat_indices)
        if per_corner_normals:
            loop_normals = array("f", [0.0]) * (loop_count * 3)
            tri_loops_arr = array("I", [0]) * index_count
            mesh.corner_normals.foreach_get("vector", loop_normals)
            mesh.loop_triangles.foreach_get("loops", tri_loops_arr)
            normals = array("f", [0.0]) * (index_count * 3)
            for idx_pos, lp in enumerate(tri_loops_arr):
                src_i = lp * 3
                dst_i = idx_pos * 3
                normals[dst_i] = loop_normals[src_i]
                normals[dst_i + 1] = loop_normals[src_i + 1]
                normals[dst_i + 2] = loop_normals[src_i + 2]
        else:
            normals = array("f", [0.0]) * (vertex_count * 3)
            if vertex_count:
                mesh.vertices.foreach_get("normal", normals)
        chunks = [coordinates.tobytes(), normals.tobytes(), indices.tobytes(), mat_indices.tobytes()]
        if has_uv:
            uvs = array("f", [0.0]) * (loop_count * 2)
            tri_loops = array("I", [0]) * index_count
            uv_layer.uv.foreach_get("vector", uvs)
            mesh.loop_triangles.foreach_get("loops", tri_loops)
            chunks.append(uvs.tobytes())
            chunks.append(tri_loops.tobytes())
        payload = b"".join(chunks)

    metadata = {
        "vertex_count": vertex_count,
        "index_count": index_count,
        "triangle_count": triangle_count,
        "loop_count": loop_count,
        "has_uv": has_uv,
        "per_corner_normals": per_corner_normals,
        "coordinates_bytes": coordinates_bytes,
        "normals_bytes": normals_bytes,
        "indices_bytes": indices_bytes,
        "material_indices_bytes": material_indices_bytes,
        "uvs_bytes": uvs_bytes,
        "triangle_loops_bytes": triangle_loops_bytes,
        "triangulated": True,
    }
    return payload, metadata


def _mesh_positions_binary(mesh) -> tuple[bytearray | bytes, int, int]:
    vertex_count = len(mesh.vertices)
    coordinates_bytes = vertex_count * 12
    if vertex_count == 0:
        return b"", 0, 0
    # Fast path: read the contiguous float32[V*3] position attribute buffer directly via C pointer (~25x faster than foreach_get).
    attributes = getattr(mesh, "attributes", None)
    if attributes is not None:
        pos_attr = attributes.get("position")
        if pos_attr is not None and pos_attr.data_type == "FLOAT_VECTOR" and len(pos_attr.data) == vertex_count:
            ptr = pos_attr.data[0].as_pointer()
            if ptr:
                return ctypes.string_at(ptr, coordinates_bytes), vertex_count, coordinates_bytes
    if np is not None:
        buffer = bytearray(coordinates_bytes)
        coords = np.frombuffer(memoryview(buffer), dtype=np.float32)
        mesh.vertices.foreach_get("co", coords)
        return buffer, vertex_count, coordinates_bytes
    coordinates = array("f", [0.0]) * (vertex_count * 3)
    mesh.vertices.foreach_get("co", coordinates)
    return coordinates.tobytes(), vertex_count, coordinates_bytes


def mesh_asset_uuid(original_obj) -> str:
    """Stable UUID for the shared mesh asset (shared across Alt+D / instances when unmodified)."""

    source_uuid = ensure_uuid(original_obj)
    if (
        original_obj.type == "MESH"
        and original_obj.data is not None
        and not original_obj.modifiers
        and original_obj.data.shape_keys is None
    ):
        return ensure_uuid(original_obj.data)
    return f"{source_uuid}:eval"


def instance_uuid(instance) -> tuple[str, str]:
    evaluated_obj = instance.object
    original_obj = evaluated_obj.original
    source_uuid = ensure_uuid(original_obj)
    if not instance.is_instance:
        return source_uuid, source_uuid
    parent = instance.parent
    parent_uuid = ensure_uuid(parent.original) if parent is not None else source_uuid
    persistent_id = ".".join(str(value) for value in instance.persistent_id)
    return source_uuid, f"{source_uuid}:instance:{parent_uuid}:{persistent_id}"


def object_material_uuids(obj) -> list[str | None]:
    return [ensure_uuid(slot.material) if slot.material is not None else None for slot in obj.material_slots]


def collect_mesh_update(mesh_uuid: str, evaluated_mesh) -> tuple[dict, bytearray | bytes]:
    """Extract a full triangulated mesh asset with normals, material indices, and UVs."""

    payload, mesh_meta = _mesh_binary(evaluated_mesh)
    metadata = {
        "event": "MESH_UPDATE",
        "mesh_uuid": mesh_uuid,
        "mesh": mesh_meta,
    }
    return metadata, payload


def collect_mesh_vertices_update(mesh_uuid: str, evaluated_mesh) -> tuple[dict, bytearray | bytes]:
    """Extract only vertex positions for topology-unchanged Edit/Sculpt/Pose updates."""

    payload, vertex_count, coordinates_bytes = _mesh_positions_binary(evaluated_mesh)
    metadata = {
        "event": "MESH_VERTICES_UPDATE",
        "mesh_uuid": mesh_uuid,
        "vertex_count": vertex_count,
        "coordinates_bytes": coordinates_bytes,
    }
    return metadata, payload


def collect_instance_binding(instance, mesh_uuid: str, material_uuids: list[str | None] | None = None) -> dict:
    """Create an INSTANCE_UPDATE binding an object instance to a shared mesh asset and material slots."""

    evaluated_obj = instance.object
    original_obj = evaluated_obj.original
    source_uuid, render_uuid = instance_uuid(instance)
    if material_uuids is None:
        material_uuids = object_material_uuids(original_obj)
    return {
        "event": "INSTANCE_UPDATE",
        "object_uuid": render_uuid,
        "source_uuid": source_uuid,
        "mesh_uuid": mesh_uuid,
        "is_instance": bool(instance.is_instance),
        "object_type": original_obj.type,
        "name": original_obj.name,
        "material_uuids": material_uuids,
        "matrix_world": _matrix_values(instance.matrix_world),
    }


def collect_instance_transform_update(instance) -> dict:
    _source_uuid, render_uuid = instance_uuid(instance)
    return {
        "event": "OBJECT_TRANSFORM",
        "object_uuid": render_uuid,
        "matrix_world": _matrix_values(instance.matrix_world),
    }


def collect_material_update(material) -> dict:
    """Extract placeholder material identity and basic PBR preview parameters."""

    base_color = [float(c) for c in material.diffuse_color[:4]]
    metallic = float(getattr(material, "metallic", 0.0))
    roughness = float(getattr(material, "roughness", 0.5))
    node_tree = getattr(material, "node_tree", None)
    if getattr(material, "use_nodes", False) and node_tree is not None:
        for node in node_tree.nodes:
            if node.type == "BSDF_PRINCIPLED":
                bc = node.inputs.get("Base Color")
                if bc is not None and hasattr(bc, "default_value"):
                    base_color = [float(c) for c in bc.default_value[:4]]
                met = node.inputs.get("Metallic")
                if met is not None and hasattr(met, "default_value"):
                    metallic = float(met.default_value)
                rgh = node.inputs.get("Roughness")
                if rgh is not None and hasattr(rgh, "default_value"):
                    roughness = float(rgh.default_value)
                break
    return {
        "event": "MATERIAL_UPDATE",
        "material_uuid": ensure_uuid(material),
        "name": material.name,
        "base_color": base_color,
        "metallic": metallic,
        "roughness": roughness,
        "use_nodes": bool(getattr(material, "use_nodes", False)),
        "custom_properties": collect_custom_properties(material),
    }


def collect_light_update(obj, depsgraph=None) -> dict:
    """Extract light object transform and photometric parameters."""

    evaluated_obj = obj.evaluated_get(depsgraph) if depsgraph is not None else obj
    light = obj.data
    data = {
        "event": "LIGHT_UPDATE",
        "object_uuid": ensure_uuid(obj),
        "data_uuid": ensure_uuid(light),
        "name": obj.name,
        "light_type": light.type,
        "color": [float(c) for c in light.color[:3]],
        "energy": float(light.energy),
        "matrix_world": _matrix_values(evaluated_obj.matrix_world),
    }
    if light.type in {"POINT", "SPOT"}:
        data["shadow_soft_size"] = float(getattr(light, "shadow_soft_size", 0.1))
    if light.type == "SUN":
        data["angle"] = float(getattr(light, "angle", 0.00918))
    if light.type == "SPOT":
        data["spot_size"] = float(getattr(light, "spot_size", 0.785398))
        data["spot_blend"] = float(getattr(light, "spot_blend", 0.15))
    if light.type == "AREA":
        data["shape"] = getattr(light, "shape", "SQUARE")
        data["size"] = float(getattr(light, "size", 1.0))
        data["size_y"] = float(getattr(light, "size_y", 1.0))
    return data


def collect_world_update(world) -> dict:
    """Extract world background color, strength, and linked environment texture path if any."""

    color = [float(c) for c in getattr(world, "color", (0.05, 0.05, 0.05))[:3]]
    strength = 1.0
    env_texture = None
    node_tree = getattr(world, "node_tree", None)
    if getattr(world, "use_nodes", False) and node_tree is not None:
        for node in node_tree.nodes:
            if node.type == "BACKGROUND":
                col_in = node.inputs.get("Color")
                if col_in is not None:
                    if hasattr(col_in, "default_value"):
                        color = [float(c) for c in col_in.default_value[:3]]
                    if col_in.is_linked and col_in.links:
                        from_node = col_in.links[0].from_node
                        if from_node.type == "TEX_ENVIRONMENT" and from_node.image is not None:
                            env_texture = bpy.path.abspath(from_node.image.filepath) or from_node.image.name
                str_in = node.inputs.get("Strength")
                if str_in is not None and hasattr(str_in, "default_value"):
                    strength = float(str_in.default_value)
                break
    return {
        "event": "WORLD_UPDATE",
        "world_uuid": ensure_uuid(world),
        "name": world.name,
        "color": color,
        "strength": strength,
        "environment_texture": env_texture,
    }


def collect_scene_object_update(obj, depsgraph=None) -> dict:
    """Extract non-mesh / auxiliary scene objects (Camera, Empty, Armature, Lattice, etc.)."""

    evaluated_obj = obj.evaluated_get(depsgraph) if depsgraph is not None else obj
    data = {
        "event": "SCENE_OBJECT_UPDATE",
        "object_uuid": ensure_uuid(obj),
        "object_type": obj.type,
        "name": obj.name,
        "data_uuid": ensure_uuid(obj.data) if obj.data is not None else None,
        "matrix_world": _matrix_values(evaluated_obj.matrix_world),
    }
    if obj.type == "CAMERA" and obj.data is not None:
        cam = obj.data
        data["camera"] = {
            "camera_type": cam.type,
            "lens_mm": float(cam.lens),
            "sensor_width_mm": float(cam.sensor_width),
            "ortho_scale": float(cam.ortho_scale),
            "clip_start": float(cam.clip_start),
            "clip_end": float(cam.clip_end),
        }
    return data
