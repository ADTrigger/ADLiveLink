"""Offline .blend file loader using headless Blender -> ADLiveLink SceneSnapshot."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import numpy as np

from .types import (
    InstanceData,
    LightData,
    MaterialData,
    MeshData,
    SceneObjectData,
    SceneSnapshot,
    ViewState,
    WorldData,
)

_HEADLESS_EXTRACT_SCRIPT = r'''
import json, math, sys, uuid
from pathlib import Path
import bpy
import numpy as np

out_dir = Path(sys.argv[sys.argv.index("--") + 1])
mesh_types = {"MESH", "CURVE", "SURFACE", "FONT", "META"}
UUID_PROP = "_live_link_uuid"

def uid(block):
    val = block.get(UUID_PROP)
    if not val:
        val = str(uuid.uuid4())
    return str(val)

def mat4(m):
    return [float(v) for row in m for v in row]

scene = bpy.context.scene
depsgraph = bpy.context.evaluated_depsgraph_get()

bin_chunks = []
bin_offset = 0
def append_bin(b):
    global bin_offset
    off = bin_offset
    bin_chunks.append(b)
    bin_offset += len(b)
    return off, len(b)

manifest = {
    "protocol_version": 2,
    "frame": int(scene.frame_current),
    "meshes": {},
    "instances": {},
    "materials": {},
    "lights": {},
    "scene_objects": {},
    "world": None,
    "view": None,
}

def _json_prop(v):
    if v is None or isinstance(v, (bool, int, float, str)): return v
    if hasattr(v, "to_dict"): return _json_prop(v.to_dict())
    if hasattr(v, "to_list"): return [_json_prop(x) for x in v.to_list()]
    if isinstance(v, dict): return {str(k): _json_prop(val) for k, val in v.items()}
    if isinstance(v, (list, tuple)): return [_json_prop(x) for x in v]
    return None

def _custom_props(block):
    out = {}
    for k in block.keys():
        if not isinstance(k, str) or k in {UUID_PROP, "_RNA_UI"} or k.startswith("_"):
            continue
        val = _json_prop(block[k])
        if val is not None or block[k] is None:
            out[k] = val
    return out

# Materials
for mat in bpy.data.materials:
    mu = uid(mat)
    bc = [float(c) for c in mat.diffuse_color[:4]]
    met = float(getattr(mat, "metallic", 0.0))
    rgh = float(getattr(mat, "roughness", 0.5))
    nt = getattr(mat, "node_tree", None)
    if nt is not None:
        for n in nt.nodes:
            if n.type == "BSDF_PRINCIPLED":
                if "Base Color" in n.inputs: bc = [float(c) for c in n.inputs["Base Color"].default_value[:4]]
                if "Metallic" in n.inputs: met = float(n.inputs["Metallic"].default_value)
                if "Roughness" in n.inputs: rgh = float(n.inputs["Roughness"].default_value)
                break
    manifest["materials"][mu] = {
        "material_uuid": mu, "name": mat.name, "base_color": bc,
        "metallic": met, "roughness": rgh, "use_nodes": nt is not None,
        "custom_properties": _custom_props(mat),
    }

# World
if scene.world is not None:
    w = scene.world
    col = [float(c) for c in getattr(w, "color", (0.05, 0.05, 0.05))[:3]]
    strength = 1.0
    env_tex = None
    nt = getattr(w, "node_tree", None)
    if nt is not None:
        for n in nt.nodes:
            if n.type == "BACKGROUND":
                ci = n.inputs.get("Color")
                if ci is not None:
                    if hasattr(ci, "default_value"): col = [float(c) for c in ci.default_value[:3]]
                    if ci.is_linked and ci.links:
                        fn = ci.links[0].from_node
                        if fn.type == "TEX_ENVIRONMENT" and fn.image is not None:
                            env_tex = bpy.path.abspath(fn.image.filepath) or fn.image.name
                si = n.inputs.get("Strength")
                if si is not None and hasattr(si, "default_value"): strength = float(si.default_value)
                break
    manifest["world"] = {
        "world_uuid": uid(w), "name": w.name, "color": col,
        "strength": strength, "environment_texture": env_tex,
    }

# Meshes + Instances
scene_ptrs = {o.as_pointer() for o in scene.objects}
rendered_ptrs = set()
for inst in depsgraph.object_instances:
    if inst.object is None: continue
    ev = inst.object
    orig = ev.original
    ptr = orig.as_pointer()
    if orig.type not in mesh_types or ptr not in scene_ptrs:
        continue
    src_u = uid(orig)
    if inst.is_instance:
        pu = uid(inst.parent.original) if inst.parent is not None else src_u
        pid = ".".join(str(x) for x in inst.persistent_id)
        ren_u = f"{src_u}:instance:{pu}:{pid}"
    else:
        ren_u = src_u
    if orig.type == "MESH" and orig.data is not None and not orig.modifiers and orig.data.shape_keys is None:
        mesh_u = uid(orig.data)
    else:
        mesh_u = f"{src_u}:eval"

    if mesh_u not in manifest["meshes"]:
        em = ev.to_mesh()
        try:
            if em is None or len(em.vertices) == 0:
                continue
            em.calc_loop_triangles()
            vc = len(em.vertices)
            tc = len(em.loop_triangles)
            ic = tc * 3
            lc = len(em.loops)
            uv_layer = em.uv_layers.active if hasattr(em, "uv_layers") else None
            has_uv = uv_layer is not None and lc > 0 and tc > 0

            co = np.empty(vc * 3, dtype=np.float32); em.vertices.foreach_get("co", co)
            no = np.empty(vc * 3, dtype=np.float32); em.vertices.foreach_get("normal", no)
            idx = np.empty(ic, dtype=np.uint32); em.loop_triangles.foreach_get("vertices", idx)
            mi = np.empty(tc, dtype=np.int32); em.loop_triangles.foreach_get("material_index", mi)
            parts = [co.tobytes(), no.tobytes(), idx.tobytes(), mi.tobytes()]
            uv_b = tl_b = 0
            if has_uv:
                uv = np.empty(lc * 2, dtype=np.float32); uv_layer.uv.foreach_get("vector", uv)
                tl = np.empty(ic, dtype=np.uint32); em.loop_triangles.foreach_get("loops", tl)
                parts.append(uv.tobytes()); parts.append(tl.tobytes())
                uv_b, tl_b = lc * 8, ic * 4
            off, sz = append_bin(b"".join(parts))
            manifest["meshes"][mesh_u] = {
                "mesh_uuid": mesh_u, "offset": off, "size": sz,
                "vertex_count": vc, "index_count": ic, "triangle_count": tc, "loop_count": lc,
                "has_uv": has_uv, "coordinates_bytes": vc * 12, "normals_bytes": vc * 12,
                "indices_bytes": ic * 4, "material_indices_bytes": tc * 4,
                "uvs_bytes": uv_b, "triangle_loops_bytes": tl_b,
            }
        finally:
            ev.to_mesh_clear()

    rendered_ptrs.add(ptr)
    manifest["instances"][ren_u] = {
        "object_uuid": ren_u, "source_uuid": src_u, "mesh_uuid": mesh_u,
        "name": orig.name, "object_type": orig.type, "is_instance": bool(inst.is_instance),
        "material_uuids": [uid(s.material) if s.material is not None else None for s in orig.material_slots],
        "matrix_world": mat4(inst.matrix_world),
    }

# Lights & Non-mesh Scene Objects
for obj in scene.objects:
    ev = obj.evaluated_get(depsgraph)
    if obj.type == "LIGHT" and obj.data is not None:
        ou = uid(obj); light = obj.data
        entry = {
            "object_uuid": ou, "data_uuid": uid(light), "name": obj.name,
            "light_type": light.type, "color": [float(c) for c in light.color[:3]],
            "energy": float(light.energy), "matrix_world": mat4(ev.matrix_world), "extra": {},
        }
        if light.type in {"POINT", "SPOT"}: entry["extra"]["shadow_soft_size"] = float(getattr(light, "shadow_soft_size", 0.1))
        if light.type == "SUN": entry["extra"]["angle"] = float(getattr(light, "angle", 0.00918))
        if light.type == "SPOT":
            entry["extra"]["spot_size"] = float(getattr(light, "spot_size", 0.785398))
            entry["extra"]["spot_blend"] = float(getattr(light, "spot_blend", 0.15))
        if light.type == "AREA":
            entry["extra"]["shape"] = getattr(light, "shape", "SQUARE")
            entry["extra"]["size"] = float(getattr(light, "size", 1.0))
            entry["extra"]["size_y"] = float(getattr(light, "size_y", 1.0))
        manifest["lights"][ou] = entry
    elif obj.as_pointer() not in rendered_ptrs:
        ou = uid(obj)
        cam_info = None
        if obj.type == "CAMERA" and obj.data is not None:
            c = obj.data
            cam_info = {
                "camera_type": c.type, "lens_mm": float(c.lens),
                "sensor_width_mm": float(c.sensor_width), "ortho_scale": float(c.ortho_scale),
                "clip_start": float(c.clip_start), "clip_end": float(c.clip_end),
            }
        manifest["scene_objects"][ou] = {
            "object_uuid": ou, "object_type": obj.type, "name": obj.name,
            "data_uuid": uid(obj.data) if obj.data is not None else None,
            "matrix_world": mat4(ev.matrix_world), "camera": cam_info,
        }

if scene.camera is not None:
    c = scene.camera.data
    lens = float(c.lens); sw = float(c.sensor_width)
    fov = math.degrees(2.0 * math.atan(sw / (2.0 * lens))) if lens else 45.0
    manifest["view"] = {
        "source": "CAMERA", "orthographic": c.type == "ORTHO",
        "matrix_world": mat4(scene.camera.matrix_world),
        "fov_degrees": 0.0 if c.type == "ORTHO" else fov,
        "lens_mm": lens, "sensor_width_mm": sw,
        "ortho_scale": float(c.ortho_scale) if c.type == "ORTHO" else 0.0,
        "clip_start": float(c.clip_start), "clip_end": float(c.clip_end),
    }

(out_dir / "scene.bin").write_bytes(b"".join(bin_chunks))
(out_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
'''


def _find_blender(blender_exe: str | os.PathLike[str] | None) -> str:
    if blender_exe:
        return str(blender_exe)
    env_path = os.environ.get("BLENDER_EXE") or os.environ.get("ADLIVELINK_BLENDER_EXE")
    if env_path and Path(env_path).is_file():
        return env_path
    found = shutil.which("blender")
    if found:
        return found
    raise FileNotFoundError(
        "Could not locate blender.exe. Pass blender_exe=... or set BLENDER_EXE environment variable."
    )


def load_blend(
    blend_path: str | os.PathLike[str],
    *,
    blender_exe: str | os.PathLike[str] | None = None,
    timeout: float = 60.0,
) -> SceneSnapshot:
    """Load a .blend file offline via headless Blender into an ADLiveLink SceneSnapshot."""

    blend_file = Path(blend_path)
    if not blend_file.is_file():
        raise FileNotFoundError(f"Blend file not found: {blend_file}")
    exe = _find_blender(blender_exe)

    with tempfile.TemporaryDirectory(prefix="adlivelink-load-") as tmp:
        tmp_dir = Path(tmp)
        script_path = tmp_dir / "extract.py"
        script_path.write_text(_HEADLESS_EXTRACT_SCRIPT, encoding="utf-8")

        result = subprocess.run(
            [exe, "-b", "--factory-startup", str(blend_file), "--python", str(script_path), "--", str(tmp_dir)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        manifest_path = tmp_dir / "manifest.json"
        bin_path = tmp_dir / "scene.bin"
        if not manifest_path.is_file() or not bin_path.is_file():
            raise RuntimeError(
                f"Headless Blender extraction failed (rc={result.returncode}):\n{result.stderr}\n{result.stdout}"
            )

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        raw_bin = bin_path.read_bytes()

    snap = SceneSnapshot(
        frame=int(manifest.get("frame", 0)),
        protocol_version=int(manifest.get("protocol_version", 2)),
        revision=1,
    )

    for mu, m in manifest["meshes"].items():
        raw = memoryview(raw_bin)[m["offset"]:m["offset"] + m["size"]]
        vc, tc, lc = m["vertex_count"], m["triangle_count"], m["loop_count"]
        has_uv = bool(m["has_uv"])
        pos = 0
        positions = np.frombuffer(raw[pos:pos + m["coordinates_bytes"]], dtype=np.float32).copy().reshape(vc, 3) if vc else np.empty((0, 3), dtype=np.float32)
        pos += m["coordinates_bytes"]
        normals = np.frombuffer(raw[pos:pos + m["normals_bytes"]], dtype=np.float32).copy().reshape(vc, 3) if vc else np.empty((0, 3), dtype=np.float32)
        pos += m["normals_bytes"]
        indices = np.frombuffer(raw[pos:pos + m["indices_bytes"]], dtype=np.uint32).copy().reshape(tc, 3) if tc else np.empty((0, 3), dtype=np.uint32)
        pos += m["indices_bytes"]
        mat_indices = np.frombuffer(raw[pos:pos + m["material_indices_bytes"]], dtype=np.int32).copy() if tc else np.empty((0,), dtype=np.int32)
        pos += m["material_indices_bytes"]
        uvs = np.frombuffer(raw[pos:pos + m["uvs_bytes"]], dtype=np.float32).copy().reshape(lc, 2) if (has_uv and lc) else None
        pos += m["uvs_bytes"]
        tri_loops = np.frombuffer(raw[pos:pos + m["triangle_loops_bytes"]], dtype=np.uint32).copy().reshape(tc, 3) if (has_uv and tc) else None
        snap.meshes[mu] = MeshData(
            mesh_uuid=mu,
            positions=positions,
            normals=normals,
            indices=indices,
            material_indices=mat_indices,
            uvs=uvs,
            triangle_loops=tri_loops,
            has_uv=has_uv,
            vertex_revision=1,
            topology_revision=1,
        )

    for oid, inst in manifest["instances"].items():
        snap.instances[oid] = InstanceData(
            object_uuid=oid,
            source_uuid=inst["source_uuid"],
            mesh_uuid=inst["mesh_uuid"],
            name=inst["name"],
            object_type=inst["object_type"],
            is_instance=inst["is_instance"],
            material_uuids=inst["material_uuids"],
            matrix_world=np.asarray(inst["matrix_world"], dtype=np.float32).reshape(4, 4),
        )

    for mid, mat in manifest["materials"].items():
        bc = mat["base_color"]
        snap.materials[mid] = MaterialData(
            material_uuid=mid,
            name=mat["name"],
            base_color=(float(bc[0]), float(bc[1]), float(bc[2]), float(bc[3])),
            metallic=float(mat["metallic"]),
            roughness=float(mat["roughness"]),
            use_nodes=bool(mat["use_nodes"]),
            custom_properties=dict(mat.get("custom_properties") or {}),
        )

    for oid, l in manifest["lights"].items():
        c = l["color"]
        snap.lights[oid] = LightData(
            object_uuid=oid,
            data_uuid=l["data_uuid"],
            name=l["name"],
            light_type=l["light_type"],
            color=(float(c[0]), float(c[1]), float(c[2])),
            energy=float(l["energy"]),
            matrix_world=np.asarray(l["matrix_world"], dtype=np.float32).reshape(4, 4),
            extra=l["extra"],
        )

    for oid, obj in manifest["scene_objects"].items():
        snap.scene_objects[oid] = SceneObjectData(
            object_uuid=oid,
            object_type=obj["object_type"],
            name=obj["name"],
            data_uuid=obj["data_uuid"],
            matrix_world=np.asarray(obj["matrix_world"], dtype=np.float32).reshape(4, 4),
            camera=obj["camera"],
        )

    if manifest["world"] is not None:
        w = manifest["world"]
        c = w["color"]
        snap.world = WorldData(
            world_uuid=w["world_uuid"],
            name=w["name"],
            color=(float(c[0]), float(c[1]), float(c[2])),
            strength=float(w["strength"]),
            environment_texture=w["environment_texture"],
        )

    if manifest["view"] is not None:
        v = manifest["view"]
        snap.view = ViewState(
            source=v["source"],
            orthographic=bool(v["orthographic"]),
            matrix_world=np.asarray(v["matrix_world"], dtype=np.float32).reshape(4, 4),
            fov_degrees=float(v["fov_degrees"]),
            lens_mm=float(v["lens_mm"]),
            sensor_width_mm=float(v["sensor_width_mm"]),
            ortho_scale=float(v["ortho_scale"]),
            clip_start=float(v["clip_start"]),
            clip_end=float(v["clip_end"]),
        )

    return snap
