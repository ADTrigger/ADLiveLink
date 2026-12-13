"""Main-thread write-back primitives for ADLiveLink."""

from __future__ import annotations

import ctypes
from uuid import uuid4

import bpy
try:
    import numpy as np
except ImportError:
    np = None

from .transport import IncomingSharedMemoryCache
from .uuid_registry import UUID_PROPERTY, ensure_uuid

_RESERVED_PROP_KEYS = frozenset({UUID_PROPERTY, "_RNA_UI"})


def _find_material_by_uuid(material_uuid: str):
    if not material_uuid:
        return None
    for mat in bpy.data.materials:
        if mat.get(UUID_PROPERTY) == material_uuid or ensure_uuid(mat) == material_uuid:
            return mat
    return None


def _find_mesh_by_uuid(mesh_uuid: str):
    if not mesh_uuid:
        return None
    for mesh in bpy.data.meshes:
        if mesh.get(UUID_PROPERTY) == mesh_uuid or ensure_uuid(mesh) == mesh_uuid:
            return mesh
    if mesh_uuid.endswith(":eval"):
        obj_uuid = mesh_uuid[:-5]
        for obj in bpy.data.objects:
            if obj.type == "MESH" and obj.data is not None:
                if obj.get(UUID_PROPERTY) == obj_uuid or ensure_uuid(obj) == obj_uuid:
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
        else:
            return False, f"Material not found: {material_uuid}", None, material_uuid

    if "name" in command and command["name"] is not None:
        new_name = str(command["name"])
        if new_name and material.name != new_name:
            material.name = new_name

    if "use_nodes" in command and command["use_nodes"] is not None:
        material.use_nodes = bool(command["use_nodes"])

    principled = _find_principled_bsdf(material)

    if "base_color" in command and command["base_color"] is not None:
        raw_color = command["base_color"]
        if not isinstance(raw_color, (list, tuple)) or len(raw_color) < 3:
            return False, "base_color must be a 3- or 4-element float array", material, material_uuid
        rgba = (
            float(raw_color[0]),
            float(raw_color[1]),
            float(raw_color[2]),
            float(raw_color[3]) if len(raw_color) >= 4 else 1.0,
        )
        material.diffuse_color = rgba
        if principled is not None:
            bc_input = principled.inputs.get("Base Color")
            if bc_input is not None and hasattr(bc_input, "default_value"):
                bc_input.default_value = rgba

    if "metallic" in command and command["metallic"] is not None:
        metallic = float(command["metallic"])
        if hasattr(material, "metallic"):
            material.metallic = metallic
        if principled is not None:
            met_input = principled.inputs.get("Metallic")
            if met_input is not None and hasattr(met_input, "default_value"):
                met_input.default_value = metallic

    if "roughness" in command and command["roughness"] is not None:
        roughness = float(command["roughness"])
        if hasattr(material, "roughness"):
            material.roughness = roughness
        if principled is not None:
            rgh_input = principled.inputs.get("Roughness")
            if rgh_input is not None and hasattr(rgh_input, "default_value"):
                rgh_input.default_value = roughness

    custom_props = command.get("custom_properties")
    if isinstance(custom_props, dict):
        for key, value in custom_props.items():
            if not isinstance(key, str) or not key or key in _RESERVED_PROP_KEYS or key.startswith("_"):
                continue
            if value is None:
                if key in material:
                    del material[key]
            else:
                try:
                    material[key] = value
                except (TypeError, ValueError) as exc:
                    return False, f"Invalid custom property '{key}': {exc}", material, material_uuid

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

    shm_info = command.get("shared_memory")
    if not isinstance(shm_info, dict):
        return False, "Missing shared_memory descriptor", mesh, mesh_uuid
    shm_name = str(shm_info.get("name") or "")
    offset = int(shm_info.get("offset", 0))
    size = int(shm_info.get("size", coordinates_bytes))
    total_size = int(shm_info.get("total_size", 0))
    if not shm_name or size < coordinates_bytes:
        return False, "Invalid shared_memory descriptor", mesh, mesh_uuid

    try:
        mapping = shm_cache.get_mapping(shm_name, offset + coordinates_bytes, total_size=total_size, owner=client_key)
    except OSError as exc:
        return False, f"Failed to open shared memory '{shm_name}': {exc}", mesh, mesh_uuid

    copied = False
    attributes = getattr(mesh, "attributes", None)
    if attributes is not None:
        pos_attr = attributes.get("position")
        if pos_attr is not None and pos_attr.data_type == "FLOAT_VECTOR" and len(pos_attr.data) == vertex_count:
            dst_ptr = pos_attr.data[0].as_pointer()
            if dst_ptr:
                if np is not None:
                    src_arr = np.frombuffer(mapping, dtype=np.float32, count=vertex_count * 3, offset=offset)
                    ctypes.memmove(dst_ptr, src_arr.ctypes.data, coordinates_bytes)
                else:
                    ctypes.memmove(dst_ptr, mapping[offset:offset + coordinates_bytes], coordinates_bytes)
                copied = True

    if not copied:
        if np is not None:
            coords = np.frombuffer(mapping, dtype=np.float32, count=vertex_count * 3, offset=offset)
            mesh.vertices.foreach_set("co", coords)
        else:
            from array import array

            coords = array("f")
            coords.frombytes(mapping[offset:offset + coordinates_bytes])
            mesh.vertices.foreach_set("co", coords)

    if command.get("update_normals", True):
        mesh.update()
    else:
        mesh.update_tag()
    return True, "", mesh, mesh_uuid
