"""Main-thread write-back primitives for ADLiveLink."""

from __future__ import annotations

from array import array
import base64
import contextlib
import ctypes
import io
import traceback
from uuid import uuid4

import bpy
from mathutils import Matrix
try:
    import numpy as np
except ImportError:
    np = None

from .transport import IncomingSharedMemoryCache
from .uuid_registry import UUID_PROPERTY, ensure_uuid

_RESERVED_PROP_KEYS = frozenset({UUID_PROPERTY, "_RNA_UI"})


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
            except (TypeError, ValueError) as exc:
                return False, f"Invalid custom property '{key}': {exc}"
    return True, ""


def _parse_matrix(raw) -> Matrix | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 16:
        return None
    vals = [float(v) for v in raw]
    return Matrix((vals[0:4], vals[4:8], vals[8:12], vals[12:16]))


def _find_in_collection(collection, target_uuid: str):
    if not target_uuid:
        return None
    for item in collection:
        if item.get(UUID_PROPERTY) == target_uuid or ensure_uuid(item) == target_uuid:
            return item
    return None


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

    ok_props, err_props = _apply_custom_properties(material, command.get("custom_properties"))
    if not ok_props:
        return False, err_props, material, material_uuid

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
            coords = array("f")
            coords.frombytes(mapping[offset:offset + coordinates_bytes])
            mesh.vertices.foreach_set("co", coords)

    if command.get("update_normals", True):
        mesh.update()
    else:
        mesh.update_tag()
    return True, "", mesh, mesh_uuid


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
    created = False
    if mesh is None:
        if not command.get("create_if_missing", False):
            return False, f"Mesh not found: {mesh_uuid}", None, mesh_uuid
        name = str(command.get("name") or "Mesh")
        mesh = bpy.data.meshes.new(name=name)
        mesh_uuid = mesh_uuid or str(uuid4())
        mesh[UUID_PROPERTY] = mesh_uuid
        uuid_owners[mesh_uuid] = mesh.as_pointer()
        created = True
    elif getattr(mesh, "is_editmode", False):
        return False, "Mesh is currently in Edit Mode", mesh, mesh_uuid

    vertex_count = int(command.get("vertex_count", 0))
    index_count = int(command.get("index_count", 0))
    if vertex_count < 0 or index_count < 0 or (index_count % 3) != 0:
        return False, "Invalid vertex_count or index_count (must be multiple of 3)", mesh, mesh_uuid
    triangle_count = index_count // 3

    co_bytes = int(command.get("coordinates_bytes", vertex_count * 12))
    idx_bytes = int(command.get("indices_bytes", index_count * 4))
    mat_idx_bytes = int(command.get("material_indices_bytes", 0))
    uv_bytes = int(command.get("uvs_bytes", 0))
    total_payload = co_bytes + idx_bytes + mat_idx_bytes + uv_bytes

    mapping = None
    offset = 0
    if total_payload > 0:
        shm_info = command.get("shared_memory")
        if not isinstance(shm_info, dict):
            return False, "Missing shared_memory descriptor", mesh, mesh_uuid
        shm_name = str(shm_info.get("name") or "")
        offset = int(shm_info.get("offset", 0))
        size = int(shm_info.get("size", total_payload))
        total_size = int(shm_info.get("total_size", 0))
        if not shm_name or size < total_payload:
            return False, "Invalid shared_memory descriptor", mesh, mesh_uuid
        try:
            mapping = shm_cache.get_mapping(shm_name, offset + total_payload, total_size=total_size, owner=client_key)
        except OSError as exc:
            return False, f"Failed to open shared memory '{shm_name}': {exc}", mesh, mesh_uuid

    mesh.clear_geometry()
    if vertex_count > 0:
        mesh.vertices.add(vertex_count)
    if index_count > 0:
        mesh.loops.add(index_count)
    if triangle_count > 0:
        mesh.polygons.add(triangle_count)

    pos = offset
    if vertex_count > 0 and mapping is not None:
        if np is not None:
            coords = np.frombuffer(mapping, dtype=np.float32, count=vertex_count * 3, offset=pos)
            mesh.vertices.foreach_set("co", coords)
        else:
            coords = array("f")
            coords.frombytes(mapping[pos:pos + co_bytes])
            mesh.vertices.foreach_set("co", coords)
    pos += co_bytes

    if index_count > 0 and mapping is not None:
        if np is not None:
            indices = np.frombuffer(mapping, dtype=np.uint32, count=index_count, offset=pos)
            mesh.loops.foreach_set("vertex_index", indices)
            loop_starts = np.arange(0, index_count, 3, dtype=np.int32)
            loop_totals = np.full(triangle_count, 3, dtype=np.int32)
            mesh.polygons.foreach_set("loop_start", loop_starts)
            mesh.polygons.foreach_set("loop_total", loop_totals)
        else:
            indices = array("I")
            indices.frombytes(mapping[pos:pos + idx_bytes])
            mesh.loops.foreach_set("vertex_index", indices)
            mesh.polygons.foreach_set("loop_start", array("i", range(0, index_count, 3)))
            mesh.polygons.foreach_set("loop_total", array("i", [3] * triangle_count))
    pos += idx_bytes

    if mat_idx_bytes >= triangle_count * 4 and triangle_count > 0 and mapping is not None:
        if np is not None:
            mat_indices = np.frombuffer(mapping, dtype=np.int32, count=triangle_count, offset=pos)
            mesh.polygons.foreach_set("material_index", mat_indices)
        else:
            mat_indices = array("i")
            mat_indices.frombytes(mapping[pos:pos + triangle_count * 4])
            mesh.polygons.foreach_set("material_index", mat_indices)
    pos += mat_idx_bytes

    if uv_bytes >= index_count * 8 and index_count > 0 and mapping is not None:
        uv_layer = mesh.uv_layers.active or mesh.uv_layers.new(name="UVMap")
        if np is not None:
            uvs = np.frombuffer(mapping, dtype=np.float32, count=index_count * 2, offset=pos)
            uv_layer.uv.foreach_set("vector", uvs)
        else:
            uvs = array("f")
            uvs.frombytes(mapping[pos:pos + index_count * 8])
            uv_layer.uv.foreach_set("vector", uvs)

    mesh.update(calc_edges=True)

    ok_props, err_props = _apply_custom_properties(mesh, command.get("custom_properties"))
    if not ok_props:
        return False, err_props, mesh, mesh_uuid

    if created and command.get("create_object", False) and scene is not None:
        obj_name = str(command.get("object_name") or command.get("name") or mesh.name)
        obj = bpy.data.objects.new(obj_name, mesh)
        obj_uuid = str(command.get("object_uuid") or str(uuid4()))
        obj[UUID_PROPERTY] = obj_uuid
        uuid_owners[obj_uuid] = obj.as_pointer()
        mat = _parse_matrix(command.get("matrix_world"))
        if mat is not None:
            obj.matrix_world = mat
        scene.collection.objects.link(obj)

    return True, "", mesh, mesh_uuid


def apply_object_transform_write(command: dict) -> tuple[bool, str, object | None, str]:
    """Apply WRITE_OBJECT_TRANSFORM (matrix_world, name, material_uuids, custom_properties)."""

    object_uuid = str(command.get("object_uuid") or "")
    obj = _find_object_by_uuid(object_uuid)
    if obj is None:
        return False, f"Object not found: {object_uuid}", None, object_uuid

    if "name" in command and command["name"] is not None:
        new_name = str(command["name"])
        if new_name and obj.name != new_name:
            obj.name = new_name

    if "matrix_world" in command and command["matrix_world"] is not None:
        mat = _parse_matrix(command["matrix_world"])
        if mat is None:
            return False, "matrix_world must be a 16-element float array", obj, object_uuid
        obj.matrix_world = mat

    if "material_uuids" in command and isinstance(command["material_uuids"], list):
        if hasattr(obj.data, "materials"):
            mat_list = command["material_uuids"]
            obj.data.materials.clear()
            for mat_uuid in mat_list:
                if not mat_uuid:
                    obj.data.materials.append(None)
                else:
                    mat = _find_material_by_uuid(str(mat_uuid))
                    obj.data.materials.append(mat)

    ok_props, err_props = _apply_custom_properties(obj, command.get("custom_properties"))
    if not ok_props:
        return False, err_props, obj, object_uuid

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
    if "ortho_scale" in command and command["ortho_scale"] is not None:
        cam.ortho_scale = float(command["ortho_scale"])
    if "clip_start" in command and command["clip_start"] is not None:
        cam.clip_start = float(command["clip_start"])
    if "clip_end" in command and command["clip_end"] is not None:
        cam.clip_end = float(command["clip_end"])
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
        if kind == "attr":
            setattr(container, key, value)
        else:
            container[key] = value
        if hasattr(target, "update_tag"):
            target.update_tag()
        return True, "", target, target_uuid, _jsonable(_walk_tokens(target, tokens))
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}", target, target_uuid, None


def _read_shm_bytes(command: dict, shm_cache: IncomingSharedMemoryCache, client_key=None) -> bytes:
    shm_info = command.get("shared_memory")
    if not isinstance(shm_info, dict):
        raise ValueError("Missing shared_memory descriptor")
    name = str(shm_info.get("name") or "")
    offset = int(shm_info.get("offset", 0))
    size = int(shm_info.get("size", 0))
    total_size = int(shm_info.get("total_size", 0))
    if not name or size < 0:
        raise ValueError("Invalid shared_memory descriptor")
    if size == 0:
        return b""
    mapping = shm_cache.get_mapping(name, offset + size, total_size=total_size, owner=client_key)
    return bytes(mapping[offset:offset + size])


def apply_text_block_write(command: dict, shm_cache: IncomingSharedMemoryCache, uuid_owners: dict[str, int], client_key=None):
    """Create/update a bpy.data.texts block (arbitrary text, JSON, shader source...)."""

    text_uuid = str(command.get("text_uuid") or "")
    name = command.get("name")
    text_block = _find_in_collection(bpy.data.texts, text_uuid) if text_uuid else None
    if text_block is None and name:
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
