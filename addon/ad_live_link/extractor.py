"""Main-thread extraction of changed Blender data."""

from __future__ import annotations

from array import array
import ctypes

import bpy
try:
    import numpy as np
except ImportError:
    np = None

from .uuid_registry import UUID_PROPERTY, data_block_kind, ensure_uuid

MESH_CONVERTIBLE_TYPES = frozenset({"MESH", "CURVE", "SURFACE", "FONT", "META"})
_IGNORED_CUSTOM_PROP_KEYS = frozenset({UUID_PROPERTY, "_RNA_UI"})
_MODIFIER_SKIP_PROPS = frozenset(
    {
        "rna_type",
        "name",
        "type",
        "show_viewport",
        "show_render",
        "show_in_editmode",
        "show_on_cage",
        "show_expanded",
        "is_active",
        "execution_time",
        "is_override_data",
        "persistent_uid",
    }
)
_UNSUPPORTED_RNA = object()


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


def fast_value_signature(value):
    """Build a compact hashable signature without JSON re-serialization or string escaping."""
    if value is None or isinstance(value, (bool, int, float)):
        return (type(value), value)
    if isinstance(value, str):
        if len(value) > 128:
            return ("s", len(value), hash(value))
        return value
    if isinstance(value, dict):
        return ("d", tuple((str(k), fast_value_signature(value[k])) for k in sorted(value.keys())))
    if isinstance(value, (list, tuple)):
        return ("l", tuple(fast_value_signature(item) for item in value))
    return ("o", str(value))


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


def _scratch_array(scratch, key: str, size: int, dtype):
    """Return a reusable per-mesh scratch array (avoids per-frame numpy allocations)."""
    if scratch is not None:
        existing = scratch.get(key)
        if isinstance(existing, np.ndarray) and existing.size == size and existing.dtype == dtype:
            return existing
        existing = np.empty(size, dtype=dtype)
        scratch[key] = existing
        return existing
    return np.empty(size, dtype=dtype)


def _iter_color_attributes(mesh, vertex_count: int, loop_count: int) -> list[tuple[object, str, str, int, bool, bool]]:
    """Return exportable (attr, name, domain, count, active, active_render) tuples."""
    color_attrs = getattr(mesh, "color_attributes", None)
    if not color_attrs:
        return []
    active_attr = getattr(color_attrs, "active_color", None)
    render_index = getattr(color_attrs, "render_color_index", -1)
    result = []
    for idx, attr in enumerate(color_attrs):
        name = getattr(attr, "name", "")
        if not name or name.startswith("."):
            continue
        domain = getattr(attr, "domain", "")
        data_type = getattr(attr, "data_type", "")
        if domain not in ("POINT", "CORNER") or data_type not in ("FLOAT_COLOR", "BYTE_COLOR"):
            continue
        count = vertex_count if domain == "POINT" else loop_count
        if count <= 0 or len(attr.data) != count:
            continue
        result.append((attr, name, domain, count, attr == active_attr, idx == render_index))
    return result


def _iter_uv_layers(mesh, loop_count: int, triangle_count: int):
    """Return (active_layer, all_layers_meta, extra_layers) when mesh has valid loops/triangles."""
    uv_layers = getattr(mesh, "uv_layers", None)
    if not uv_layers or loop_count <= 0 or triangle_count <= 0:
        return None, [], []
    active_layer = uv_layers.active
    all_meta = []
    extra_layers = []
    active_matched = False
    for layer in uv_layers:
        is_active = (layer == active_layer) and not active_matched
        if is_active:
            active_matched = True
        else:
            extra_layers.append(layer)
        all_meta.append(
            {
                "name": str(layer.name),
                "active": is_active,
                "active_render": bool(getattr(layer, "active_render", False)),
            }
        )
    if not active_matched:
        active_layer = None
    return active_layer, all_meta, extra_layers


def extract_vertex_weights(mesh, vertex_group_names: list[str] | None) -> tuple[list[str], bytes, int]:
    """Pack sparse vertex group weights into CSR bytes: offsets(u32[V+1]) + weights(f32[N]) + group_indices(u16[N])."""
    names = [str(n) for n in (vertex_group_names or ())]
    vertex_count = len(mesh.vertices)
    if not names or vertex_count == 0:
        return names, b"", 0
    max_groups = min(len(names), 65535)
    offsets = array("I", [0]) * (vertex_count + 1)
    weights = array("f")
    group_indices = array("H")
    total = 0
    for v_idx, v in enumerate(mesh.vertices):
        for g in v.groups:
            gi = g.group
            w = g.weight
            if 0 <= gi < max_groups and w > 0.0:
                weights.append(w)
                group_indices.append(gi)
                total += 1
        offsets[v_idx + 1] = total
    if total == 0:
        return names, b"", 0
    return names, offsets.tobytes() + weights.tobytes() + group_indices.tobytes(), total


def _read_uv_layer_into(uv_layer, dst) -> None:
    if hasattr(uv_layer, "uv"):
        uv_layer.uv.foreach_get("vector", dst)
    else:
        uv_layer.data.foreach_get("uv", dst)


_SKIP_GENERIC_ATTR_NAMES = frozenset({"position", "material_index"})

# data_type -> (components, is_int, foreach_prop_name)
_GENERIC_ATTR_SPECS = {
    "FLOAT": (1, False, "value"),
    "FLOAT2": (2, False, "vector"),
    "FLOAT_VECTOR": (3, False, "vector"),
    "QUATERNION": (4, False, "value"),
    "INT": (1, True, "value"),
    "INT8": (1, True, "value"),
    "BOOLEAN": (1, True, "value"),
}


def _can_compute_tangents(mesh, has_uv: bool, loop_count: int, triangle_count: int) -> bool:
    if not has_uv or loop_count <= 0 or triangle_count <= 0 or not hasattr(mesh, "calc_tangents"):
        return False
    poly_count = len(mesh.polygons)
    if poly_count <= 0:
        return False
    if np is not None:
        totals = np.empty(poly_count, dtype=np.uint32)
        mesh.polygons.foreach_get("loop_total", totals)
        return bool(np.all(totals <= 4))
    return all(p.loop_total <= 4 for p in mesh.polygons)


def _iter_generic_attributes(
    mesh,
    vertex_count: int,
    loop_count: int,
    poly_count: int,
    triangle_count: int,
    exclude_names: set[str],
) -> list[tuple[object, str, str, str, int, bool, str, int, int]]:
    """Return exportable generic mesh.attributes tuples:
    (attr, name, domain, out_data_type, components, is_int, prop_name, src_count, out_count).
    FACE-domain attributes are remapped to triangle_count on export.
    """
    attrs = getattr(mesh, "attributes", None)
    if not attrs:
        return []
    result = []
    for attr in attrs:
        name = str(getattr(attr, "name", "") or "")
        if not name or name.startswith(".") or name in _SKIP_GENERIC_ATTR_NAMES or name in exclude_names:
            continue
        domain = str(getattr(attr, "domain", "") or "")
        data_type = str(getattr(attr, "data_type", "") or "")
        spec = _GENERIC_ATTR_SPECS.get(data_type)
        if spec is None:
            continue
        components, is_int, prop_name = spec
        if domain == "POINT":
            src_count = vertex_count
            out_count = vertex_count
        elif domain == "CORNER":
            src_count = loop_count
            out_count = loop_count
        elif domain == "FACE":
            src_count = poly_count
            out_count = triangle_count
        else:
            continue
        if src_count <= 0 or out_count <= 0 or len(attr.data) != src_count:
            continue
        out_dtype = "INT" if data_type == "INT8" else data_type
        result.append((attr, name, domain, out_dtype, components, is_int, prop_name, src_count, out_count))
    return result


def _mesh_binary(
    mesh,
    target=None,
    scratch=None,
    vertex_weights: tuple[list[str], bytes, int] | None = None,
) -> tuple[bytearray | bytes | memoryview, dict]:
    """Extract vertex coords, normals, indices, material indices, multi-layer UVs, color attributes, vertex weights, prim_quads, tangents, and generic attributes."""

    mesh.calc_loop_triangles()
    vertex_count = len(mesh.vertices)
    triangle_count = len(mesh.loop_triangles)
    index_count = triangle_count * 3
    loop_count = len(mesh.loops)
    poly_count = len(mesh.polygons)

    uv_layer, uv_layers_meta, extra_uv_layers = _iter_uv_layers(mesh, loop_count, triangle_count)
    has_uv = uv_layer is not None
    per_corner_normals = hasattr(mesh, "corner_normals") and loop_count > 0 and triangle_count > 0

    color_attrs = _iter_color_attributes(mesh, vertex_count, loop_count)
    has_corner_color = any(domain == "CORNER" for _, _, domain, _, _, _ in color_attrs)

    exclude_attr_names = {m["name"] for m in uv_layers_meta} | {name for _, name, _, _, _, _ in color_attrs}
    generic_attrs = _iter_generic_attributes(
        mesh, vertex_count, loop_count, poly_count, triangle_count, exclude_attr_names
    )
    has_corner_generic = any(domain == "CORNER" for _, _, domain, _, _, _, _, _, _ in generic_attrs)
    need_triangle_loops = (has_uv or has_corner_color or has_corner_generic) and loop_count > 0 and triangle_count > 0

    vg_names, vw_bytes, vw_count = vertex_weights if vertex_weights is not None else ([], b"", 0)

    has_tangents = _can_compute_tangents(mesh, has_uv, loop_count, triangle_count)

    coordinates_bytes = vertex_count * 12
    normals_bytes = (index_count * 12) if per_corner_normals else (vertex_count * 12)
    indices_bytes = index_count * 4
    material_indices_bytes = triangle_count * 4
    uvs_bytes = (loop_count * 8) if has_uv else 0
    triangle_loops_bytes = (index_count * 4) if need_triangle_loops else 0
    extra_uvs_bytes = len(extra_uv_layers) * loop_count * 8
    color_attributes_bytes = sum(count * 16 for _, _, _, count, _, _ in color_attrs)
    vertex_weights_bytes = len(vw_bytes)
    prim_quads_bytes = (triangle_count * 16) if (triangle_count > 0 and poly_count > 0 and loop_count > 0) else 0
    tangents_bytes = (loop_count * 16) if has_tangents else 0
    generic_attributes_bytes = sum(out_count * components * 4 for _, _, _, _, components, _, _, _, out_count in generic_attrs)

    total_bytes = (
        coordinates_bytes
        + normals_bytes
        + indices_bytes
        + material_indices_bytes
        + uvs_bytes
        + triangle_loops_bytes
        + extra_uvs_bytes
        + color_attributes_bytes
        + vertex_weights_bytes
        + prim_quads_bytes
        + tangents_bytes
        + generic_attributes_bytes
    )

    if np is not None:
        if target is not None and len(target) >= total_bytes:
            buffer = target
        else:
            buffer = bytearray(total_bytes)
        view = memoryview(buffer)[:total_bytes]
        offset = 0
        if vertex_count:
            coords = np.frombuffer(view[offset:offset + coordinates_bytes], dtype=np.float32)
            mesh.vertices.foreach_get("co", coords)
        offset += coordinates_bytes
        if per_corner_normals:
            loop_normals = _scratch_array(scratch, "loop_normals", loop_count * 3, np.float32)
            mesh.corner_normals.foreach_get("vector", loop_normals)
            tri_loops_arr = _scratch_array(scratch, "tri_loops", index_count, np.uint32)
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
            mat_indices = np.frombuffer(view[offset:offset + material_indices_bytes], dtype=np.uint32)
            mesh.loop_triangles.foreach_get("material_index", mat_indices)
        offset += material_indices_bytes
        if has_uv:
            uvs = np.frombuffer(view[offset:offset + uvs_bytes], dtype=np.float32)
            _read_uv_layer_into(uv_layer, uvs)
        offset += uvs_bytes
        if need_triangle_loops:
            tri_loops = np.frombuffer(view[offset:offset + triangle_loops_bytes], dtype=np.uint32)
            mesh.loop_triangles.foreach_get("loops", tri_loops)
        offset += triangle_loops_bytes
        if extra_uv_layers:
            layer_bytes = loop_count * 8
            for extra_layer in extra_uv_layers:
                uv_buf = np.frombuffer(view[offset:offset + layer_bytes], dtype=np.float32)
                _read_uv_layer_into(extra_layer, uv_buf)
                offset += layer_bytes
        for attr, _name, _domain, count, _active, _render in color_attrs:
            attr_bytes = count * 16
            col_buf = np.frombuffer(view[offset:offset + attr_bytes], dtype=np.float32)
            attr.data.foreach_get("color", col_buf)
            offset += attr_bytes
        if vertex_weights_bytes:
            view[offset:offset + vertex_weights_bytes] = vw_bytes
            offset += vertex_weights_bytes
        tri_poly_idx = None
        if prim_quads_bytes:
            tri_poly_idx = _scratch_array(scratch, "tri_poly_idx", triangle_count, np.uint32)
            mesh.loop_triangles.foreach_get("polygon_index", tri_poly_idx)
            poly_starts = _scratch_array(scratch, "poly_starts", poly_count, np.uint32)
            poly_totals = _scratch_array(scratch, "poly_totals", poly_count, np.uint32)
            mesh.polygons.foreach_get("loop_start", poly_starts)
            mesh.polygons.foreach_get("loop_total", poly_totals)
            loop_verts = _scratch_array(scratch, "loop_verts", loop_count, np.uint32)
            mesh.loops.foreach_get("vertex_index", loop_verts)
            pq = np.frombuffer(view[offset:offset + prim_quads_bytes], dtype=np.uint32).reshape(triangle_count, 4)
            pq.fill(0)
            pq[:, 3] = 0xFFFFFFFF
            is_quad = poly_totals[tri_poly_idx] == 4
            if np.any(is_quad):
                q_starts = poly_starts[tri_poly_idx[is_quad]]
                pq[is_quad, 0] = loop_verts[q_starts + 0]
                pq[is_quad, 1] = loop_verts[q_starts + 1]
                pq[is_quad, 2] = loop_verts[q_starts + 2]
                pq[is_quad, 3] = loop_verts[q_starts + 3]
            offset += prim_quads_bytes
        if tangents_bytes:
            tan_dst = np.frombuffer(view[offset:offset + tangents_bytes], dtype=np.float32).reshape(loop_count, 4)
            try:
                mesh.calc_tangents(uvmap=uv_layer.name)
                t_xyz = _scratch_array(scratch, "loop_tangents", loop_count * 3, np.float32)
                t_sign = _scratch_array(scratch, "loop_bitan_sign", loop_count, np.float32)
                mesh.loops.foreach_get("tangent", t_xyz)
                mesh.loops.foreach_get("bitangent_sign", t_sign)
                tan_dst[:, :3] = t_xyz.reshape(loop_count, 3)
                tan_dst[:, 3] = t_sign
                if hasattr(mesh, "free_tangents"):
                    mesh.free_tangents()
            except RuntimeError:
                if hasattr(mesh, "free_tangents"):
                    mesh.free_tangents()
                tan_dst.fill(0.0)
                tan_dst[:, 0] = 1.0
                tan_dst[:, 3] = 1.0
                has_tangents = False
            offset += tangents_bytes
        if generic_attributes_bytes:
            for attr, _name, domain, _out_dtype, components, is_int, prop_name, src_count, out_count in generic_attrs:
                attr_bytes = out_count * components * 4
                np_dtype = np.int32 if is_int else np.float32
                raw_data_type = str(getattr(attr, "data_type", "") or "")
                if raw_data_type == "BOOLEAN":
                    fetch_dtype = np.bool_
                elif raw_data_type == "INT8":
                    fetch_dtype = np.int8
                else:
                    fetch_dtype = np_dtype
                dst_arr = np.frombuffer(view[offset:offset + attr_bytes], dtype=np_dtype)
                if domain == "FACE":
                    if tri_poly_idx is None:
                        tri_poly_idx = _scratch_array(scratch, "tri_poly_idx", triangle_count, np.uint32)
                        mesh.loop_triangles.foreach_get("polygon_index", tri_poly_idx)
                    src_arr = np.empty(src_count * components, dtype=fetch_dtype)
                    attr.data.foreach_get(prop_name, src_arr)
                    if components == 1:
                        dst_arr[:] = src_arr[tri_poly_idx]
                    else:
                        dst_arr.reshape(out_count, components)[:] = src_arr.reshape(src_count, components)[tri_poly_idx]
                elif fetch_dtype != np_dtype:
                    tmp_arr = np.empty(src_count * components, dtype=fetch_dtype)
                    attr.data.foreach_get(prop_name, tmp_arr)
                    dst_arr[:] = tmp_arr
                else:
                    attr.data.foreach_get(prop_name, dst_arr)
                offset += attr_bytes
        payload: bytearray | bytes = buffer
    else:
        coordinates = array("f", [0.0]) * (vertex_count * 3)
        indices = array("I", [0]) * index_count
        mat_indices = array("I", [0]) * triangle_count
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
            _read_uv_layer_into(uv_layer, uvs)
            chunks.append(uvs.tobytes())
        if need_triangle_loops:
            tri_loops = array("I", [0]) * index_count
            mesh.loop_triangles.foreach_get("loops", tri_loops)
            chunks.append(tri_loops.tobytes())
        for extra_layer in extra_uv_layers:
            extra_uvs = array("f", [0.0]) * (loop_count * 2)
            _read_uv_layer_into(extra_layer, extra_uvs)
            chunks.append(extra_uvs.tobytes())
        for attr, _name, _domain, count, _active, _render in color_attrs:
            col = array("f", [0.0]) * (count * 4)
            attr.data.foreach_get("color", col)
            chunks.append(col.tobytes())
        if vertex_weights_bytes:
            chunks.append(vw_bytes)
        tri_poly_idx_py = None
        if prim_quads_bytes:
            tri_poly_idx_py = array("I", [0]) * triangle_count
            mesh.loop_triangles.foreach_get("polygon_index", tri_poly_idx_py)
            poly_starts = array("I", [0]) * poly_count
            poly_totals = array("I", [0]) * poly_count
            mesh.polygons.foreach_get("loop_start", poly_starts)
            mesh.polygons.foreach_get("loop_total", poly_totals)
            loop_verts = array("I", [0]) * loop_count
            mesh.loops.foreach_get("vertex_index", loop_verts)
            pq = array("I", [0]) * (triangle_count * 4)
            for t in range(triangle_count):
                p_i = tri_poly_idx_py[t]
                base_q = t * 4
                if p_i < poly_count and poly_totals[p_i] == 4:
                    ls = poly_starts[p_i]
                    pq[base_q + 0] = loop_verts[ls + 0]
                    pq[base_q + 1] = loop_verts[ls + 1]
                    pq[base_q + 2] = loop_verts[ls + 2]
                    pq[base_q + 3] = loop_verts[ls + 3]
                else:
                    pq[base_q + 3] = 0xFFFFFFFF
            chunks.append(pq.tobytes())
        if tangents_bytes:
            tan_arr = array("f", [0.0]) * (loop_count * 4)
            try:
                mesh.calc_tangents(uvmap=uv_layer.name)
                t_xyz = array("f", [0.0]) * (loop_count * 3)
                t_sign = array("f", [0.0]) * loop_count
                mesh.loops.foreach_get("tangent", t_xyz)
                mesh.loops.foreach_get("bitangent_sign", t_sign)
                for li in range(loop_count):
                    tan_arr[li * 4 + 0] = t_xyz[li * 3 + 0]
                    tan_arr[li * 4 + 1] = t_xyz[li * 3 + 1]
                    tan_arr[li * 4 + 2] = t_xyz[li * 3 + 2]
                    tan_arr[li * 4 + 3] = t_sign[li]
                if hasattr(mesh, "free_tangents"):
                    mesh.free_tangents()
            except RuntimeError:
                try:
                    if hasattr(mesh, "free_tangents"):
                        mesh.free_tangents()
                except Exception:
                    pass
                for li in range(loop_count):
                    tan_arr[li * 4 + 0] = 1.0
                    tan_arr[li * 4 + 3] = 1.0
                has_tangents = False
            chunks.append(tan_arr.tobytes())
        if generic_attributes_bytes:
            for attr, _name, domain, _out_dtype, components, is_int, prop_name, src_count, out_count in generic_attrs:
                typecode = "i" if is_int else "f"
                src_a = array(typecode, [0]) * (src_count * components)
                attr.data.foreach_get(prop_name, src_a)
                if domain == "FACE":
                    if tri_poly_idx_py is None:
                        tri_poly_idx_py = array("I", [0]) * triangle_count
                        mesh.loop_triangles.foreach_get("polygon_index", tri_poly_idx_py)
                    dst_a = array(typecode, [0]) * (out_count * components)
                    for t in range(out_count):
                        p_i = tri_poly_idx_py[t]
                        for c in range(components):
                            dst_a[t * components + c] = src_a[p_i * components + c]
                    chunks.append(dst_a.tobytes())
                else:
                    chunks.append(src_a.tobytes())
        payload = b"".join(chunks)
        if target is not None:
            memoryview(target)[:len(payload)] = payload
            payload = target

    color_attributes_meta = [
        {
            "name": name,
            "domain": domain,
            "data_type": str(attr.data_type),
            "bytes": count * 16,
            "active": is_active,
            "active_render": is_render,
        }
        for attr, name, domain, count, is_active, is_render in color_attrs
    ]
    active_color_name = next((c["name"] for c in color_attributes_meta if c["active"]), "")

    generic_attributes_meta = [
        {
            "name": name,
            "domain": domain,
            "data_type": out_dtype,
            "components": components,
            "count": out_count,
            "bytes": out_count * components * 4,
        }
        for _attr, name, domain, out_dtype, components, _is_int, _prop, _sc, out_count in generic_attrs
    ]

    metadata = {
        "vertex_count": vertex_count,
        "index_count": index_count,
        "triangle_count": triangle_count,
        "loop_count": loop_count,
        "has_uv": has_uv,
        "active_uv_layer": str(uv_layer.name) if uv_layer is not None else "",
        "uv_layers": uv_layers_meta,
        "per_corner_normals": per_corner_normals,
        "coordinates_bytes": coordinates_bytes,
        "normals_bytes": normals_bytes,
        "indices_bytes": indices_bytes,
        "material_indices_bytes": material_indices_bytes,
        "uvs_bytes": uvs_bytes,
        "triangle_loops_bytes": triangle_loops_bytes,
        "extra_uvs_bytes": extra_uvs_bytes,
        "active_color_attribute": active_color_name,
        "color_attributes": color_attributes_meta,
        "color_attributes_bytes": color_attributes_bytes,
        "vertex_group_names": vg_names,
        "vertex_weight_count": vw_count,
        "vertex_weights_bytes": vertex_weights_bytes,
        "prim_quads_bytes": prim_quads_bytes,
        "has_tangents": has_tangents,
        "tangents_bytes": tangents_bytes,
        "generic_attributes": generic_attributes_meta,
        "generic_attributes_bytes": generic_attributes_bytes,
        "triangulated": True,
    }
    return payload, metadata


def mesh_update_byte_size(mesh, vertex_weights: tuple[list[str], bytes, int] | None = None) -> int:
    """Exact byte size of the payload that ``_mesh_binary`` produces for this mesh."""

    mesh.calc_loop_triangles()
    vertex_count = len(mesh.vertices)
    triangle_count = len(mesh.loop_triangles)
    index_count = triangle_count * 3
    loop_count = len(mesh.loops)
    poly_count = len(mesh.polygons)
    uv_layer, uv_layers_meta, extra_uv_layers = _iter_uv_layers(mesh, loop_count, triangle_count)
    has_uv = uv_layer is not None
    per_corner_normals = hasattr(mesh, "corner_normals") and loop_count > 0 and triangle_count > 0
    color_attrs = _iter_color_attributes(mesh, vertex_count, loop_count)
    has_corner_color = any(domain == "CORNER" for _, _, domain, _, _, _ in color_attrs)
    exclude_attr_names = {m["name"] for m in uv_layers_meta} | {name for _, name, _, _, _, _ in color_attrs}
    generic_attrs = _iter_generic_attributes(
        mesh, vertex_count, loop_count, poly_count, triangle_count, exclude_attr_names
    )
    has_corner_generic = any(domain == "CORNER" for _, _, domain, _, _, _, _, _, _ in generic_attrs)
    need_triangle_loops = (has_uv or has_corner_color or has_corner_generic) and loop_count > 0 and triangle_count > 0
    vw_bytes_len = len(vertex_weights[1]) if vertex_weights is not None else 0
    prim_quads_bytes = (triangle_count * 16) if (triangle_count > 0 and poly_count > 0 and loop_count > 0) else 0
    tangents_bytes = (loop_count * 16) if _can_compute_tangents(mesh, has_uv, loop_count, triangle_count) else 0
    generic_attributes_bytes = sum(out_count * components * 4 for _, _, _, _, components, _, _, _, out_count in generic_attrs)
    return (
        vertex_count * 12
        + (index_count * 12 if per_corner_normals else vertex_count * 12)
        + index_count * 4
        + triangle_count * 4
        + (loop_count * 8 if has_uv else 0)
        + (index_count * 4 if need_triangle_loops else 0)
        + len(extra_uv_layers) * loop_count * 8
        + sum(count * 16 for _, _, _, count, _, _ in color_attrs)
        + vw_bytes_len
        + prim_quads_bytes
        + tangents_bytes
        + generic_attributes_bytes
    )


def mesh_vertices_byte_size(mesh) -> int:
    return len(mesh.vertices) * 12


def _mesh_positions_binary(mesh, target=None) -> tuple[bytearray | bytes | memoryview, int, int]:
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
                if target is not None:
                    if np is not None:
                        out = np.frombuffer(target, dtype=np.uint8)
                        ctypes.memmove(out.ctypes.data, ptr, coordinates_bytes)
                    else:
                        memoryview(target)[:coordinates_bytes] = ctypes.string_at(ptr, coordinates_bytes)
                    return target, vertex_count, coordinates_bytes
                return ctypes.string_at(ptr, coordinates_bytes), vertex_count, coordinates_bytes
    if np is not None:
        if target is not None and len(target) >= coordinates_bytes:
            buffer = target
        else:
            buffer = bytearray(coordinates_bytes)
        coords = np.frombuffer(memoryview(buffer)[:coordinates_bytes], dtype=np.float32)
        mesh.vertices.foreach_get("co", coords)
        return buffer, vertex_count, coordinates_bytes
    coordinates = array("f", [0.0]) * (vertex_count * 3)
    mesh.vertices.foreach_get("co", coordinates)
    if target is not None:
        memoryview(target)[:coordinates_bytes] = coordinates.tobytes()
        return target, vertex_count, coordinates_bytes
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


def object_collection_names(obj) -> list[str]:
    """Return sorted unique Blender collection names containing this object."""
    cols = getattr(obj, "users_collection", None)
    if not cols:
        return []
    names = sorted({str(c.name) for c in cols if getattr(c, "name", "")})
    return names


def collect_mesh_update(
    mesh_uuid: str,
    evaluated_mesh,
    target=None,
    scratch=None,
    vertex_weights: tuple[list[str], bytes, int] | None = None,
) -> tuple[dict, bytearray | bytes | memoryview]:
    """Extract a full triangulated mesh asset with normals, material indices, UVs, colors, and vertex weights."""

    payload, mesh_meta = _mesh_binary(
        evaluated_mesh,
        target=target,
        scratch=scratch,
        vertex_weights=vertex_weights,
    )
    metadata = {
        "event": "MESH_UPDATE",
        "mesh_uuid": mesh_uuid,
        "mesh": mesh_meta,
    }
    return metadata, payload


def collect_mesh_vertices_update(mesh_uuid: str, evaluated_mesh, target=None) -> tuple[dict, bytearray | bytes | memoryview]:
    """Extract only vertex positions for topology-unchanged Edit/Sculpt/Pose updates."""

    payload, vertex_count, coordinates_bytes = _mesh_positions_binary(evaluated_mesh, target=target)
    metadata = {
        "event": "MESH_VERTICES_UPDATE",
        "mesh_uuid": mesh_uuid,
        "vertex_count": vertex_count,
        "coordinates_bytes": coordinates_bytes,
    }
    return metadata, payload


def collect_render_visible_collection_pointers(view_layer) -> set[int] | None:
    """Return pointers of all collections in view_layer that are not excluded and not hidden in render."""

    if view_layer is None:
        return None
    root = getattr(view_layer, "layer_collection", None)
    if root is None:
        return None
    visible: set[int] = set()
    stack = [root]
    while stack:
        lc = stack.pop()
        if bool(getattr(lc, "exclude", False)):
            continue
        col = getattr(lc, "collection", None)
        if col is None or bool(getattr(col, "hide_render", False)):
            continue
        visible.add(col.as_pointer())
        children = getattr(lc, "children", None)
        if children:
            stack.extend(children)
    return visible


def object_outliner_visibility(
    obj,
    view_layer=None,
    render_visible_collections: set[int] | None = None,
) -> tuple[bool, bool]:
    """Return (visible_viewport, visible_render) honoring object and collection Outliner toggles."""

    if view_layer is None:
        view_layer = getattr(bpy.context, "view_layer", None)
    if view_layer is not None:
        try:
            visible_viewport = bool(obj.visible_get(view_layer=view_layer))
        except Exception:
            visible_viewport = not (bool(getattr(obj, "hide_viewport", False)) or bool(obj.hide_get()))
    else:
        visible_viewport = not (bool(getattr(obj, "hide_viewport", False)) or bool(obj.hide_get()))

    if bool(getattr(obj, "hide_render", False)):
        visible_render = False
    else:
        if render_visible_collections is None and view_layer is not None:
            render_visible_collections = collect_render_visible_collection_pointers(view_layer)
        if render_visible_collections is not None:
            users = getattr(obj, "users_collection", ())
            visible_render = any(col.as_pointer() in render_visible_collections for col in users) if users else True
        else:
            visible_render = True
    return visible_viewport, visible_render


def object_visibility_flags(obj) -> int:
    """Pack Blender object ray-visibility flags into a 6-bit bitmask."""

    flags = 0
    if bool(getattr(obj, "visible_camera", True)):
        flags |= 1 << 0
    if bool(getattr(obj, "visible_diffuse", True)):
        flags |= 1 << 1
    if bool(getattr(obj, "visible_glossy", True)):
        flags |= 1 << 2
    if bool(getattr(obj, "visible_transmission", True)):
        flags |= 1 << 3
    if bool(getattr(obj, "visible_volume_scatter", True)):
        flags |= 1 << 4
    if bool(getattr(obj, "visible_shadow", True)):
        flags |= 1 << 5
    return flags


def object_visibility_signature(
    obj,
    view_layer=None,
    render_visible_collections: set[int] | None = None,
) -> tuple[int, bool, bool, bool, bool]:
    vis_vp, vis_rd = object_outliner_visibility(
        obj, view_layer=view_layer, render_visible_collections=render_visible_collections
    )
    return (
        object_visibility_flags(obj),
        bool(getattr(obj, "is_shadow_catcher", False)),
        bool(getattr(obj, "is_holdout", False)),
        vis_vp,
        vis_rd,
    )


def collect_instance_binding(
    instance,
    mesh_uuid: str,
    material_uuids: list[str | None] | None = None,
    *,
    view_layer=None,
    render_visible_collections: set[int] | None = None,
) -> dict:
    """Create an INSTANCE_UPDATE binding an object instance to a shared mesh asset and material slots."""

    evaluated_obj = instance.object
    original_obj = evaluated_obj.original
    source_uuid, render_uuid = instance_uuid(instance)
    if material_uuids is None:
        material_uuids = object_material_uuids(original_obj)
    vis_flags, is_shadow_catcher, is_holdout, vis_vp, vis_rd = object_visibility_signature(
        original_obj, view_layer=view_layer, render_visible_collections=render_visible_collections
    )
    return {
        "event": "INSTANCE_UPDATE",
        "object_uuid": render_uuid,
        "source_uuid": source_uuid,
        "mesh_uuid": mesh_uuid,
        "is_instance": bool(instance.is_instance),
        "object_type": original_obj.type,
        "name": original_obj.name,
        "material_uuids": material_uuids,
        "collections": object_collection_names(original_obj),
        "visibility_flags": vis_flags,
        "is_shadow_catcher": is_shadow_catcher,
        "is_holdout": is_holdout,
        "visible_viewport": vis_vp,
        "visible_render": vis_rd,
        "matrix_world": _matrix_values(instance.matrix_world),
    }


def collect_object_instance_binding(
    obj,
    matrix_world,
    mesh_uuid: str,
    material_uuids: list[str | None] | None = None,
    *,
    object_uuid: str | None = None,
    view_layer=None,
    render_visible_collections: set[int] | None = None,
) -> dict:
    """Create an INSTANCE_UPDATE directly from a Blender object (e.g., fast-path or viewport-hidden render-only object)."""

    oid = object_uuid or ensure_uuid(obj)
    if material_uuids is None:
        material_uuids = object_material_uuids(obj)
    vis_flags, is_shadow_catcher, is_holdout, vis_vp, vis_rd = object_visibility_signature(
        obj, view_layer=view_layer, render_visible_collections=render_visible_collections
    )
    mat_list = list(matrix_world) if isinstance(matrix_world, (list, tuple)) else _matrix_values(matrix_world)
    return {
        "event": "INSTANCE_UPDATE",
        "object_uuid": oid,
        "source_uuid": oid,
        "mesh_uuid": mesh_uuid,
        "is_instance": False,
        "object_type": obj.type,
        "name": obj.name,
        "material_uuids": material_uuids,
        "collections": object_collection_names(obj),
        "visibility_flags": vis_flags,
        "is_shadow_catcher": is_shadow_catcher,
        "is_holdout": is_holdout,
        "visible_viewport": vis_vp,
        "visible_render": vis_rd,
        "matrix_world": mat_list,
    }


def collect_instance_transform_update(instance) -> dict:
    _source_uuid, render_uuid = instance_uuid(instance)
    return {
        "event": "OBJECT_TRANSFORM",
        "object_uuid": render_uuid,
        "matrix_world": _matrix_values(instance.matrix_world),
    }


def collect_material_update(material) -> dict:
    """Extract material identity, basic PBR preview parameters, and referenced image textures."""

    base_color = [float(c) for c in material.diffuse_color[:4]]
    metallic = float(getattr(material, "metallic", 0.0))
    roughness = float(getattr(material, "roughness", 0.5))
    textures: list[dict] = []
    node_tree = getattr(material, "node_tree", None)
    if getattr(material, "use_nodes", False) and node_tree is not None:
        found_bsdf = False
        for node in node_tree.nodes:
            if not found_bsdf and node.type == "BSDF_PRINCIPLED":
                bc = node.inputs.get("Base Color")
                if bc is not None and hasattr(bc, "default_value"):
                    base_color = [float(c) for c in bc.default_value[:4]]
                met = node.inputs.get("Metallic")
                if met is not None and hasattr(met, "default_value"):
                    metallic = float(met.default_value)
                rgh = node.inputs.get("Roughness")
                if rgh is not None and hasattr(rgh, "default_value"):
                    roughness = float(rgh.default_value)
                found_bsdf = True
            elif node.type == "TEX_IMAGE":
                img = getattr(node, "image", None)
                if img is not None:
                    cs = getattr(img, "colorspace_settings", None)
                    textures.append(
                        {
                            "node_name": str(node.name),
                            "image_uuid": ensure_uuid(img),
                            "image_name": str(img.name),
                            "colorspace": str(getattr(cs, "name", "") or "") if cs is not None else "",
                            "projection": str(getattr(node, "projection", "FLAT") or "FLAT"),
                            "extension": str(getattr(node, "extension", "REPEAT") or "REPEAT"),
                        }
                    )
    return {
        "event": "MATERIAL_UPDATE",
        "material_uuid": ensure_uuid(material),
        "name": material.name,
        "base_color": base_color,
        "metallic": metallic,
        "roughness": roughness,
        "use_nodes": bool(getattr(material, "use_nodes", False)),
        "surface_render_method": str(getattr(material, "surface_render_method", "DITHERED") or "DITHERED"),
        "use_backface_culling": bool(getattr(material, "use_backface_culling", False)),
        "displacement_method": str(getattr(material, "displacement_method", "BUMP") or "BUMP"),
        "pass_index": int(getattr(material, "pass_index", 0)),
        "textures": textures,
        "custom_properties": collect_custom_properties(material),
    }


def _socket_default_to_json(socket):
    if not hasattr(socket, "default_value"):
        return None
    val = socket.default_value
    if isinstance(val, (bool, int, float, str)):
        return val
    try:
        return [float(x) for x in val]
    except TypeError:
        return None


def _extract_shader_node_properties(node) -> dict:
    props: dict = {}
    for attr in (
        "operation",
        "blend_type",
        "use_clamp",
        "clamp_result",
        "clamp_factor",
        "data_type",
        "factor_mode",
        "distribution",
        "subsurface_method",
        "component",
        "interpolation",
        "projection",
        "extension",
        "projection_blend",
        "vector_type",
        "space",
        "invert",
        "noise_type",
        "noise_dimensions",
        "voronoi_dimensions",
        "feature",
        "distance",
        "wave_type",
        "bands_direction",
        "rings_direction",
        "wave_profile",
        "gradient_type",
        "musgrave_dimensions",
        "musgrave_type",
        "normalize",
        "uv_map",
        "attribute_name",
        "attribute_type",
        "from_instancer",
        "target",
        "is_active_output",
        "samples",
        "only_local",
        "inside",
    ):
        if hasattr(node, attr):
            val = getattr(node, attr)
            if isinstance(val, (bool, int, float, str)):
                props[attr] = val
    if node.type == "TEX_IMAGE" or node.type == "TEX_ENVIRONMENT":
        img = getattr(node, "image", None)
        if img is not None:
            cs = getattr(img, "colorspace_settings", None)
            props["image_uuid"] = ensure_uuid(img)
            props["image_name"] = str(img.name)
            props["colorspace"] = str(getattr(cs, "name", "") or "") if cs is not None else ""
    if node.type == "VALTORGB" and getattr(node, "color_ramp", None) is not None:
        cr = node.color_ramp
        props["color_mode"] = str(getattr(cr, "color_mode", "RGB"))
        props["interpolation"] = str(getattr(cr, "interpolation", "LINEAR"))
        props["hue_interpolation"] = str(getattr(cr, "hue_interpolation", "NEAR"))
        props["elements"] = [
            {"position": float(el.position), "color": [float(c) for c in el.color[:4]]}
            for el in cr.elements
        ]
    return props


def _flatten_shader_tree(node_tree, prefix: str, out_nodes: list[dict], out_links: list[dict], depth: int = 0) -> tuple[dict[str, tuple[str, int]], dict[str, list[tuple[str, int]]]]:
    """Flatten a Blender ShaderNodeTree (expanding ShaderNodeGroup up to depth 8) into a flat DAG."""
    if node_tree is None or depth > 8:
        return {}, {}
    # Map group interface outputs -> internal source (node_id, socket_idx) and inputs -> internal sinks.
    group_inputs: dict[str, list[tuple[str, int]]] = {}
    group_outputs: dict[str, tuple[str, int]] = {}

    sub_input_maps: dict[str, dict[str, list[tuple[str, int]]]] = {}
    sub_output_maps: dict[str, dict[str, tuple[str, int]]] = {}

    for node in node_tree.nodes:
        if node.mute:
            continue
        if node.type == "GROUP" and getattr(node, "node_tree", None) is not None:
            sub_prefix = f"{prefix}{node.name}/"
            sub_in, sub_out = _flatten_shader_tree(node.node_tree, sub_prefix, out_nodes, out_links, depth + 1)
            sub_input_maps[node.name] = sub_in
            sub_output_maps[node.name] = sub_out
            continue
        if node.type in {"GROUP_INPUT", "GROUP_OUTPUT", "REROUTE", "FRAME"}:
            continue
        node_id = f"{prefix}{node.name}"
        inputs_default: list[dict] = []
        for idx, sock in enumerate(node.inputs):
            if not sock.is_linked:
                dv = _socket_default_to_json(sock)
                if dv is not None:
                    inputs_default.append({"index": idx, "name": str(sock.name), "default": dv})
        out_nodes.append(
            {
                "id": node_id,
                "name": str(node.name),
                "bl_idname": str(node.bl_idname),
                "type": str(node.type),
                "properties": _extract_shader_node_properties(node),
                "inputs": inputs_default,
            }
        )

    def _socket_index(sockets, sock) -> int:
        for i, s in enumerate(sockets):
            if s == sock:
                return i
        return 0

    def _resolve_source(sock, visited: set[int]) -> tuple[str, int] | None:
        node = sock.node
        if node.type == "REROUTE":
            if node.as_pointer() in visited:
                return None
            visited.add(node.as_pointer())
            if node.inputs and node.inputs[0].is_linked:
                return _resolve_source(node.inputs[0].links[0].from_socket, visited)
            return None
        if node.type == "GROUP":
            out_map = sub_output_maps.get(node.name)
            if out_map is not None:
                key = str(getattr(sock, "identifier", "") or sock.name)
                return out_map.get(key) or out_map.get(sock.name)
            return None
        if node.type == "GROUP_INPUT":
            return ("__GROUP_INPUT__", _socket_index(node.outputs, sock))
        if node.mute:
            return None
        return (f"{prefix}{node.name}", _socket_index(node.outputs, sock))

    for link in node_tree.links:
        if not link.is_valid or getattr(link, "is_muted", False):
            continue
        src = _resolve_source(link.from_socket, set())
        if src is None:
            continue
        to_node = link.to_node
        to_sock = link.to_socket
        if to_node.type == "REROUTE" or to_node.mute:
            continue
        if to_node.type == "GROUP_OUTPUT":
            if src[0] != "__GROUP_INPUT__":
                key = str(getattr(to_sock, "identifier", "") or to_sock.name)
                group_outputs[key] = src
                group_outputs[to_sock.name] = src
            continue
        if to_node.type == "GROUP":
            in_map = sub_input_maps.get(to_node.name)
            if in_map is not None:
                key = str(getattr(to_sock, "identifier", "") or to_sock.name)
                targets = in_map.get(key) or in_map.get(to_sock.name) or []
                for t_id, t_idx in targets:
                    if src[0] == "__GROUP_INPUT__":
                        gkey = str(getattr(link.from_socket, "identifier", "") or link.from_socket.name)
                        group_inputs.setdefault(gkey, []).append((t_id, t_idx))
                        group_inputs.setdefault(link.from_socket.name, []).append((t_id, t_idx))
                    else:
                        out_links.append(
                            {
                                "from_node": src[0],
                                "from_socket_index": src[1],
                                "to_node": t_id,
                                "to_socket_index": t_idx,
                            }
                        )
            continue
        to_id = f"{prefix}{to_node.name}"
        to_idx = _socket_index(to_node.inputs, to_sock)
        if src[0] == "__GROUP_INPUT__":
            gkey = str(getattr(link.from_socket, "identifier", "") or link.from_socket.name)
            group_inputs.setdefault(gkey, []).append((to_id, to_idx))
            group_inputs.setdefault(link.from_socket.name, []).append((to_id, to_idx))
        else:
            out_links.append(
                {
                    "from_node": src[0],
                    "from_socket_index": src[1],
                    "to_node": to_id,
                    "to_socket_index": to_idx,
                }
            )
    return group_inputs, group_outputs


def collect_material_tree_update(material) -> dict:
    """Extract a flattened DAG representation of Blender's native ShaderNodeTree."""

    nodes: list[dict] = []
    links: list[dict] = []
    use_nodes = bool(getattr(material, "use_nodes", False))
    node_tree = getattr(material, "node_tree", None)
    if use_nodes and node_tree is not None:
        _flatten_shader_tree(node_tree, "", nodes, links, 0)
    return {
        "event": "MATERIAL_TREE_UPDATE",
        "material_uuid": ensure_uuid(material),
        "name": str(material.name),
        "use_nodes": use_nodes,
        "surface_render_method": str(getattr(material, "surface_render_method", "DITHERED") or "DITHERED"),
        "use_backface_culling": bool(getattr(material, "use_backface_culling", False)),
        "displacement_method": str(getattr(material, "displacement_method", "BUMP") or "BUMP"),
        "nodes": nodes,
        "links": links,
    }


def collect_image_update(image) -> dict:
    """Extract lightweight image/texture index metadata (without pixel data)."""

    raw_path = str(getattr(image, "filepath", "") or "")
    abs_path = ""
    if raw_path:
        try:
            abs_path = str(bpy.path.abspath(raw_path) or "")
        except Exception:
            abs_path = raw_path
    size = getattr(image, "size", (0, 0))
    width = int(size[0]) if len(size) >= 1 else 0
    height = int(size[1]) if len(size) >= 2 else 0
    cs = getattr(image, "colorspace_settings", None)
    return {
        "event": "IMAGE_UPDATE",
        "image_uuid": ensure_uuid(image),
        "name": str(image.name),
        "filepath": abs_path,
        "filepath_raw": raw_path,
        "source": str(getattr(image, "source", "FILE") or "FILE"),
        "file_format": str(getattr(image, "file_format", "") or ""),
        "width": width,
        "height": height,
        "channels": int(getattr(image, "channels", 4) or 4),
        "is_float": bool(getattr(image, "is_float", False)),
        "packed": getattr(image, "packed_file", None) is not None,
        "colorspace": str(getattr(cs, "name", "") or "") if cs is not None else "",
        "alpha_mode": str(getattr(image, "alpha_mode", "STRAIGHT") or "STRAIGHT"),
    }


def collect_armature_update(obj, depsgraph=None) -> dict:
    """Extract armature hierarchy, rest (bind) matrices, and evaluated pose matrices."""

    evaluated_obj = obj.evaluated_get(depsgraph) if depsgraph is not None else obj
    armature = obj.data
    pose = getattr(evaluated_obj, "pose", None)
    pose_bones = pose.bones if pose is not None else None
    bones_out: list[dict] = []
    if armature is not None:
        for bone in armature.bones:
            rest_mat = _matrix_values(bone.matrix_local)
            p_bone = pose_bones.get(bone.name) if pose_bones is not None else None
            pose_mat = _matrix_values(p_bone.matrix) if p_bone is not None else rest_mat
            bones_out.append(
                {
                    "name": str(bone.name),
                    "parent": str(bone.parent.name) if bone.parent is not None else None,
                    "use_deform": bool(getattr(bone, "use_deform", True)),
                    "head": [float(v) for v in bone.head_local[:3]],
                    "tail": [float(v) for v in bone.tail_local[:3]],
                    "rest_matrix": rest_mat,
                    "pose_matrix": pose_mat,
                }
            )
    return {
        "event": "ARMATURE_UPDATE",
        "object_uuid": ensure_uuid(obj),
        "data_uuid": ensure_uuid(armature) if armature is not None else "",
        "name": str(obj.name),
        "matrix_world": _matrix_values(evaluated_obj.matrix_world),
        "bones": bones_out,
    }


def _collect_light_linking_collection(collection) -> tuple[str, list[str]]:
    """Expand a Blender Light Linking collection into (mode, sorted object UUIDs)."""

    if collection is None:
        return "ALL", []
    included: set[str] = set()
    excluded: set[str] = set()
    col_objs = getattr(collection, "collection_objects", None)
    if col_objs is not None:
        for item in col_objs:
            target = getattr(item, "object", None)
            if target is None:
                continue
            state = str(getattr(getattr(item, "light_linking", None), "link_state", "INCLUDE") or "INCLUDE")
            uid = ensure_uuid(target)
            if state == "EXCLUDE":
                excluded.add(uid)
            else:
                included.add(uid)
    else:
        for target in getattr(collection, "all_objects", ()):
            included.add(ensure_uuid(target))
    if included:
        return "INCLUDE", sorted(included - excluded)
    if excluded:
        return "EXCLUDE", sorted(excluded)
    return "ALL", []


def collect_light_update(
    obj,
    depsgraph=None,
    *,
    view_layer=None,
    render_visible_collections: set[int] | None = None,
) -> dict:
    """Extract light object transform, full photometric parameters, visibility, and light linking."""

    evaluated_obj = obj.evaluated_get(depsgraph) if depsgraph is not None else obj
    light = obj.data
    vl = view_layer or getattr(depsgraph, "view_layer", None) or getattr(bpy.context, "view_layer", None)
    vis_vp, vis_rd = object_outliner_visibility(
        obj, view_layer=vl, render_visible_collections=render_visible_collections
    )
    data = {
        "event": "LIGHT_UPDATE",
        "object_uuid": ensure_uuid(obj),
        "data_uuid": ensure_uuid(light),
        "name": obj.name,
        "light_type": light.type,
        "color": [float(c) for c in light.color[:3]],
        "energy": float(light.energy),
        "exposure": float(getattr(light, "exposure", 0.0)),
        "normalize": bool(getattr(light, "normalize", True)),
        "use_shadow": bool(getattr(light, "use_shadow", True)),
        "use_custom_distance": bool(getattr(light, "use_custom_distance", False)),
        "cutoff_distance": float(getattr(light, "cutoff_distance", 40.0)),
        "diffuse_factor": float(getattr(light, "diffuse_factor", 1.0)),
        "specular_factor": float(getattr(light, "specular_factor", 1.0)),
        "transmission_factor": float(getattr(light, "transmission_factor", 1.0)),
        "volume_factor": float(getattr(light, "volume_factor", 1.0)),
        "visible_viewport": vis_vp,
        "visible_render": vis_rd,
        "matrix_world": _matrix_values(evaluated_obj.matrix_world),
    }
    if light.type in {"POINT", "SPOT"}:
        data["shadow_soft_size"] = float(getattr(light, "shadow_soft_size", 0.1))
        data["use_soft_falloff"] = bool(getattr(light, "use_soft_falloff", False))
    if light.type == "SUN":
        data["angle"] = float(getattr(light, "angle", 0.00918))
    if light.type == "SPOT":
        data["spot_size"] = float(getattr(light, "spot_size", 0.785398))
        data["spot_blend"] = float(getattr(light, "spot_blend", 0.15))
    if light.type == "AREA":
        data["shape"] = getattr(light, "shape", "SQUARE")
        data["size"] = float(getattr(light, "size", 1.0))
        data["size_y"] = float(getattr(light, "size_y", 1.0))
        data["spread"] = float(getattr(light, "spread", 3.141592653589793))
        data["is_portal"] = bool(getattr(light, "is_portal", False))
    ll = getattr(obj, "light_linking", None)
    if ll is not None:
        ll_mode, ll_uuids = _collect_light_linking_collection(getattr(ll, "receiver_collection", None))
        sl_mode, sl_uuids = _collect_light_linking_collection(getattr(ll, "blocker_collection", None))
        data["light_link_mode"] = ll_mode
        data["light_link_uuids"] = ll_uuids
        data["shadow_link_mode"] = sl_mode
        data["shadow_link_uuids"] = sl_uuids
    return data


def _extract_bg_node_info(bg_node) -> tuple[list[float], float, str | None, str | None, str, list[float], list[float]]:
    color = [0.05, 0.05, 0.05]
    strength = 1.0
    env_texture = None
    env_image_uuid = None
    env_projection = "EQUIRECTANGULAR"
    env_rotation = [0.0, 0.0, 0.0]
    env_scale = [1.0, 1.0, 1.0]
    col_in = bg_node.inputs.get("Color")
    if col_in is not None:
        if hasattr(col_in, "default_value"):
            color = [float(c) for c in col_in.default_value[:3]]
        if col_in.is_linked and col_in.links:
            from_node = col_in.links[0].from_node
            if from_node.type == "TEX_ENVIRONMENT" and from_node.image is not None:
                env_texture = bpy.path.abspath(from_node.image.filepath) or from_node.image.name
                env_image_uuid = ensure_uuid(from_node.image)
                env_projection = str(getattr(from_node, "projection", "EQUIRECTANGULAR") or "EQUIRECTANGULAR")
                vec_in = from_node.inputs.get("Vector")
                if vec_in is not None and vec_in.is_linked and vec_in.links:
                    map_node = vec_in.links[0].from_node
                    if map_node.type == "MAPPING":
                        rot_in = map_node.inputs.get("Rotation")
                        if rot_in is not None and hasattr(rot_in, "default_value"):
                            env_rotation = [float(v) for v in rot_in.default_value[:3]]
                        scl_in = map_node.inputs.get("Scale")
                        if scl_in is not None and hasattr(scl_in, "default_value"):
                            env_scale = [float(v) for v in scl_in.default_value[:3]]
    str_in = bg_node.inputs.get("Strength")
    if str_in is not None and hasattr(str_in, "default_value"):
        strength = float(str_in.default_value)
    return color, strength, env_texture, env_image_uuid, env_projection, env_rotation, env_scale


def collect_world_update(world) -> dict:
    """Extract world background color, strength, HDRI texture/UUID, Mapping rotation/scale, and camera ray split."""

    color = [float(c) for c in getattr(world, "color", (0.05, 0.05, 0.05))[:3]]
    strength = 1.0
    env_texture = None
    env_image_uuid = None
    env_projection = "EQUIRECTANGULAR"
    env_rotation = [0.0, 0.0, 0.0]
    env_scale = [1.0, 1.0, 1.0]
    camera_bg_color = None
    camera_bg_strength = None
    node_tree = getattr(world, "node_tree", None)
    if getattr(world, "use_nodes", False) and node_tree is not None:
        out_node = None
        for node in node_tree.nodes:
            if node.type == "OUTPUT_WORLD" and getattr(node, "is_active_output", True):
                out_node = node
                break
        surf_in = out_node.inputs.get("Surface") if out_node is not None else None
        if surf_in is not None and surf_in.is_linked and surf_in.links:
            root = surf_in.links[0].from_node
            if root.type == "BACKGROUND":
                color, strength, env_texture, env_image_uuid, env_projection, env_rotation, env_scale = _extract_bg_node_info(root)
            elif root.type == "MIX_SHADER":
                fac_in = root.inputs.get("Fac")
                is_cam_split = (
                    fac_in is not None
                    and fac_in.is_linked
                    and fac_in.links
                    and fac_in.links[0].from_node.type == "LIGHT_PATH"
                    and fac_in.links[0].from_socket.name == "Is Camera Ray"
                )
                s1 = root.inputs[1].links[0].from_node if len(root.inputs) > 1 and root.inputs[1].is_linked else None
                s2 = root.inputs[2].links[0].from_node if len(root.inputs) > 2 and root.inputs[2].is_linked else None
                if is_cam_split and s1 is not None and s1.type == "BACKGROUND":
                    color, strength, env_texture, env_image_uuid, env_projection, env_rotation, env_scale = _extract_bg_node_info(s1)
                    if s2 is not None and s2.type == "BACKGROUND":
                        c_col, c_str, *_ = _extract_bg_node_info(s2)
                        camera_bg_color = c_col
                        camera_bg_strength = c_str
                elif s1 is not None and s1.type == "BACKGROUND":
                    color, strength, env_texture, env_image_uuid, env_projection, env_rotation, env_scale = _extract_bg_node_info(s1)
        else:
            for node in node_tree.nodes:
                if node.type == "BACKGROUND":
                    color, strength, env_texture, env_image_uuid, env_projection, env_rotation, env_scale = _extract_bg_node_info(node)
                    break
    payload = {
        "event": "WORLD_UPDATE",
        "world_uuid": ensure_uuid(world),
        "name": world.name,
        "color": color,
        "strength": strength,
        "environment_texture": env_texture,
        "environment_image_uuid": env_image_uuid,
        "environment_projection": env_projection,
        "environment_rotation": env_rotation,
        "environment_scale": env_scale,
    }
    if camera_bg_color is not None:
        payload["camera_bg_color"] = camera_bg_color
        payload["camera_bg_strength"] = camera_bg_strength if camera_bg_strength is not None else 1.0
    return payload


def collect_camera_dof(camera_object, depsgraph=None) -> dict:
    """Extract physical depth-of-field parameters, resolving focus_object to world-space distance."""

    cam = camera_object.data
    dof = getattr(cam, "dof", None)
    if dof is None:
        return {
            "use_dof": False,
            "focus_distance": 10.0,
            "aperture_fstop": 2.8,
            "aperture_blades": 0,
            "aperture_rotation": 0.0,
            "aperture_ratio": 1.0,
        }
    focus_dist = float(getattr(dof, "focus_distance", 10.0))
    focus_obj = getattr(dof, "focus_object", None)
    if focus_obj is not None:
        try:
            eval_cam = camera_object.evaluated_get(depsgraph) if depsgraph is not None else camera_object
            eval_focus = focus_obj.evaluated_get(depsgraph) if depsgraph is not None else focus_obj
            cam_pos = eval_cam.matrix_world.translation
            target_pos = eval_focus.matrix_world.translation
            focus_dist = max(0.001, float((target_pos - cam_pos).length))
        except Exception:
            pass
    return {
        "use_dof": bool(getattr(dof, "use_dof", False)),
        "focus_distance": focus_dist,
        "aperture_fstop": float(getattr(dof, "aperture_fstop", 2.8)),
        "aperture_blades": int(getattr(dof, "aperture_blades", 0)),
        "aperture_rotation": float(getattr(dof, "aperture_rotation", 0.0)),
        "aperture_ratio": float(getattr(dof, "aperture_ratio", 1.0)),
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
            "sensor_height_mm": float(getattr(cam, "sensor_height", 24.0)),
            "sensor_fit": str(getattr(cam, "sensor_fit", "AUTO") or "AUTO"),
            "shift_x": float(getattr(cam, "shift_x", 0.0)),
            "shift_y": float(getattr(cam, "shift_y", 0.0)),
            "ortho_scale": float(cam.ortho_scale),
            "clip_start": float(cam.clip_start),
            "clip_end": float(cam.clip_end),
            "dof": collect_camera_dof(obj, depsgraph),
        }
    return data


def collect_scene_update(scene) -> dict:
    """Extract scene-level timeline, frame rate, render resolution, unit, and color management metadata."""

    render = scene.render
    fps = int(getattr(render, "fps", 24))
    fps_base = float(getattr(render, "fps_base", 1.0))
    effective_fps = (float(fps) / fps_base) if fps_base > 0.0 else float(fps)

    frame_current = int(getattr(scene, "frame_current", 1))
    frame_subframe = float(getattr(scene, "frame_subframe", 0.0))
    frame_start = int(getattr(scene, "frame_start", 1))
    frame_end = int(getattr(scene, "frame_end", 250))
    frame_step = max(1, int(getattr(scene, "frame_step", 1)))
    use_preview_range = bool(getattr(scene, "use_preview_range", False))
    frame_preview_start = int(getattr(scene, "frame_preview_start", frame_start))
    frame_preview_end = int(getattr(scene, "frame_preview_end", frame_end))

    span_frames = max(0, frame_end - frame_start + 1)
    frame_count = ((frame_end - frame_start) // frame_step + 1) if frame_end >= frame_start else 0
    duration_seconds = (float(span_frames) / effective_fps) if effective_fps > 0.0 else 0.0

    resolution_x = int(getattr(render, "resolution_x", 1920))
    resolution_y = int(getattr(render, "resolution_y", 1080))
    resolution_percentage = int(getattr(render, "resolution_percentage", 100))
    pixel_aspect_x = float(getattr(render, "pixel_aspect_x", 1.0))
    pixel_aspect_y = float(getattr(render, "pixel_aspect_y", 1.0))
    render_engine = str(getattr(render, "engine", ""))

    active_cam = getattr(scene, "camera", None)
    active_camera_uuid = ensure_uuid(active_cam) if active_cam is not None else None

    unit_settings = getattr(scene, "unit_settings", None)
    unit_system = str(getattr(unit_settings, "system", "METRIC")) if unit_settings is not None else "METRIC"
    unit_scale_length = float(getattr(unit_settings, "scale_length", 1.0)) if unit_settings is not None else 1.0

    view_settings = getattr(scene, "view_settings", None)
    view_transform = str(getattr(view_settings, "view_transform", "")) if view_settings is not None else ""
    look = str(getattr(view_settings, "look", "")) if view_settings is not None else ""
    exposure = float(getattr(view_settings, "exposure", 0.0)) if view_settings is not None else 0.0
    gamma = float(getattr(view_settings, "gamma", 1.0)) if view_settings is not None else 1.0

    return {
        "event": "SCENE_UPDATE",
        "scene_uuid": ensure_uuid(scene),
        "name": scene.name,
        "fps": fps,
        "fps_base": fps_base,
        "effective_fps": effective_fps,
        "frame_current": frame_current,
        "frame_subframe": frame_subframe,
        "frame_start": frame_start,
        "frame_end": frame_end,
        "frame_step": frame_step,
        "frame_count": frame_count,
        "duration_seconds": duration_seconds,
        "use_preview_range": use_preview_range,
        "frame_preview_start": frame_preview_start,
        "frame_preview_end": frame_preview_end,
        "resolution_x": resolution_x,
        "resolution_y": resolution_y,
        "resolution_percentage": resolution_percentage,
        "pixel_aspect_x": pixel_aspect_x,
        "pixel_aspect_y": pixel_aspect_y,
        "render_engine": render_engine,
        "active_camera_uuid": active_camera_uuid,
        "unit_system": unit_system,
        "unit_scale_length": unit_scale_length,
        "view_transform": view_transform,
        "look": look,
        "exposure": exposure,
        "gamma": gamma,
        "use_motion_blur": bool(getattr(render, "use_motion_blur", False)),
        "motion_blur_shutter": float(getattr(render, "motion_blur_shutter", 0.5)),
        "motion_blur_position": str(getattr(render, "motion_blur_position", "CENTER") or "CENTER"),
        "custom_properties": collect_custom_properties(scene),
    }


def _encode_datablock_ref(data_block) -> dict:
    return {
        "$ref": {
            "target_type": data_block_kind(data_block),
            "uuid": ensure_uuid(data_block),
            "name": data_block.name,
        }
    }


def _serialize_modifier_value(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bpy.types.ID):
        return _encode_datablock_ref(value)
    if hasattr(value, "to_list"):
        try:
            return [_serialize_modifier_value(item) for item in value.to_list()]
        except Exception:
            return _UNSUPPORTED_RNA
    if isinstance(value, (list, tuple)):
        return [_serialize_modifier_value(item) for item in value]
    if isinstance(value, set):
        return sorted(str(item) for item in value)
    try:
        return [_serialize_modifier_value(item) for item in value]
    except TypeError:
        return _UNSUPPORTED_RNA


def _serialize_rna_property(owner, prop):
    try:
        value = getattr(owner, prop.identifier)
    except Exception:
        return _UNSUPPORTED_RNA
    ptype = prop.type
    if ptype == "POINTER":
        if value is None:
            return None
        if isinstance(value, bpy.types.ID):
            return _encode_datablock_ref(value)
        return _UNSUPPORTED_RNA
    if ptype == "COLLECTION":
        return _UNSUPPORTED_RNA
    if ptype == "ENUM":
        if getattr(prop, "is_enum_flag", False):
            return sorted(str(item) for item in value)
        return str(value)
    if ptype == "STRING":
        return str(value)
    if ptype == "BOOLEAN":
        if getattr(prop, "is_array", False):
            return [bool(item) for item in value]
        return bool(value)
    if ptype == "INT":
        if getattr(prop, "is_array", False):
            return [int(item) for item in value]
        return int(value)
    if ptype == "FLOAT":
        if getattr(prop, "is_array", False):
            return [float(item) for item in value]
        return float(value)
    return _UNSUPPORTED_RNA


def _geometry_nodes_inputs(modifier):
    """Blender 5.x stores Geometry Nodes socket values on modifier.properties.inputs."""

    properties = getattr(modifier, "properties", None)
    return getattr(properties, "inputs", None) if properties is not None else None


def _collect_geometry_nodes_inputs(modifier) -> list[dict]:
    node_group = getattr(modifier, "node_group", None)
    if node_group is None:
        return []
    interface = getattr(node_group, "interface", None)
    items_tree = getattr(interface, "items_tree", None) if interface is not None else None
    if items_tree is None:
        return []
    sockets = _geometry_nodes_inputs(modifier)
    if sockets is None:
        return []
    inputs = []
    for item in items_tree:
        if getattr(item, "item_type", "") != "SOCKET" or getattr(item, "in_out", "") != "INPUT":
            continue
        socket_type = str(getattr(item, "socket_type", ""))
        if socket_type == "NodeSocketGeometry":
            continue
        identifier = str(getattr(item, "identifier", ""))
        if not identifier:
            continue
        socket = getattr(sockets, identifier, None)
        if socket is None:
            continue
        try:
            encoded_val = _serialize_modifier_value(socket.value)
        except Exception:
            encoded_val = _UNSUPPORTED_RNA
        if encoded_val is _UNSUPPORTED_RNA:
            encoded_val = None
        inputs.append(
            {
                "identifier": identifier,
                "name": str(getattr(item, "name", identifier)),
                "socket_type": socket_type,
                "value": encoded_val,
                "use_attribute": str(getattr(socket, "type", "VALUE")) == "ATTRIBUTE",
                "attribute_name": str(getattr(socket, "attribute_name", "")),
            }
        )
    return inputs


def collect_object_modifiers_update(obj) -> dict:
    """Extract an object's modifier stack, reflected RNA properties, and Geometry Nodes inputs."""

    modifiers_out = []
    for idx, mod in enumerate(getattr(obj, "modifiers", ())):
        props = {}
        for prop in mod.bl_rna.properties:
            ident = prop.identifier
            if ident in _MODIFIER_SKIP_PROPS:
                continue
            encoded = _serialize_rna_property(mod, prop)
            if encoded is not _UNSUPPORTED_RNA:
                props[ident] = encoded
        entry = {
            "index": idx,
            "name": mod.name,
            "type": mod.type,
            "show_viewport": bool(getattr(mod, "show_viewport", True)),
            "show_render": bool(getattr(mod, "show_render", True)),
            "show_in_editmode": bool(getattr(mod, "show_in_editmode", True)),
            "show_on_cage": bool(getattr(mod, "show_on_cage", False)),
            "is_active": bool(getattr(mod, "is_active", False)),
            "properties": props,
        }
        if mod.type == "NODES":
            ng = getattr(mod, "node_group", None)
            entry["node_group_uuid"] = ensure_uuid(ng) if ng is not None else None
            entry["node_group_name"] = ng.name if ng is not None else None
            entry["node_inputs"] = _collect_geometry_nodes_inputs(mod)
        modifiers_out.append(entry)
    return {
        "event": "OBJECT_MODIFIERS_UPDATE",
        "object_uuid": ensure_uuid(obj),
        "object_name": obj.name,
        "modifiers": modifiers_out,
    }
