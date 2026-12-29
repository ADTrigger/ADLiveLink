"""Offline .blend file loader using headless Blender -> ADLiveLink SceneSnapshot."""

from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import weakref

import numpy as np

from .types import (
    InstanceData,
    LightData,
    MaterialData,
    MeshData,
    ModifierData,
    SceneInfo,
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

# Fixed namespace for deterministic offline UUIDs so loading the same .blend in
# different headless processes yields identical UUIDs for blocks that never had
# a persisted ``_live_link_uuid`` custom property.
_UUID5_NS = uuid.UUID("5d2f8c10-3a4b-4c6d-8e9f-0a1b2c3d4e5f")
_UUID5_COLLECTIONS = (
    "scenes", "materials", "worlds", "objects", "meshes", "curves", "cameras",
    "lights", "images", "armatures", "node_groups", "collections", "textures",
    "lattices", "metaballs", "fonts", "grease_pencils", "brushes", "palettes",
    "linestyles", "workspaces", "sounds", "actions", "particles", "texts",
    "movieclips", "masks",
)


def _seed_deterministic_uuids():
    """Assign deterministic UUID5 values in memory only (never saves the .blend)."""
    for coll_name in _UUID5_COLLECTIONS:
        coll = getattr(bpy.data, coll_name, None)
        if coll is None:
            continue
        try:
            items = list(coll)
        except TypeError:
            continue
        name_counts = {}
        for block in items:
            if block is None or not hasattr(block, "keys"):
                continue
            try:
                nm = str(getattr(block, "name", ""))
                occ = name_counts.get(nm, 0)
                name_counts[nm] = occ + 1
                if block.get(UUID_PROP):
                    continue
                bpy_type = getattr(getattr(block, "bl_rna", None), "identifier", None) or type(block).__name__
                block[UUID_PROP] = str(uuid.uuid5(_UUID5_NS, f"{bpy_type}:{nm}:{occ}"))
            except Exception:
                continue


_seed_deterministic_uuids()

_uid_cache = {}
def uid(block):
    val = block.get(UUID_PROP)
    if val:
        return str(val)
    ptr = block.as_pointer()
    cached = _uid_cache.get(ptr)
    if cached is None:
        cached = str(uuid.uuid5(_UUID5_NS, f"{type(block).__name__}:{block.name}"))
        _uid_cache[ptr] = cached
    return cached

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
    "scene_info": None,
    "meshes": {},
    "instances": {},
    "materials": {},
    "lights": {},
    "scene_objects": {},
    "modifiers": {},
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

# Scene Info
_render = scene.render
_fps = int(getattr(_render, "fps", 24))
_fps_base = float(getattr(_render, "fps_base", 1.0))
_effective_fps = (float(_fps) / _fps_base) if _fps_base > 0.0 else float(_fps)
_f_start = int(getattr(scene, "frame_start", 1))
_f_end = int(getattr(scene, "frame_end", 250))
_f_step = max(1, int(getattr(scene, "frame_step", 1)))
_span = max(0, _f_end - _f_start + 1)
_f_count = ((_f_end - _f_start) // _f_step + 1) if _f_end >= _f_start else 0
_dur = (float(_span) / _effective_fps) if _effective_fps > 0.0 else 0.0
_us = getattr(scene, "unit_settings", None)
_vs = getattr(scene, "view_settings", None)
manifest["scene_info"] = {
    "scene_uuid": uid(scene),
    "name": scene.name,
    "fps": _fps,
    "fps_base": _fps_base,
    "effective_fps": _effective_fps,
    "frame_current": int(getattr(scene, "frame_current", 1)),
    "frame_subframe": float(getattr(scene, "frame_subframe", 0.0)),
    "frame_start": _f_start,
    "frame_end": _f_end,
    "frame_step": _f_step,
    "frame_count": _f_count,
    "duration_seconds": _dur,
    "use_preview_range": bool(getattr(scene, "use_preview_range", False)),
    "frame_preview_start": int(getattr(scene, "frame_preview_start", _f_start)),
    "frame_preview_end": int(getattr(scene, "frame_preview_end", _f_end)),
    "resolution_x": int(getattr(_render, "resolution_x", 1920)),
    "resolution_y": int(getattr(_render, "resolution_y", 1080)),
    "resolution_percentage": int(getattr(_render, "resolution_percentage", 100)),
    "pixel_aspect_x": float(getattr(_render, "pixel_aspect_x", 1.0)),
    "pixel_aspect_y": float(getattr(_render, "pixel_aspect_y", 1.0)),
    "render_engine": str(getattr(_render, "engine", "")),
    "active_camera_uuid": uid(scene.camera) if scene.camera is not None else None,
    "unit_system": str(getattr(_us, "system", "METRIC")) if _us is not None else "METRIC",
    "unit_scale_length": float(getattr(_us, "scale_length", 1.0)) if _us is not None else 1.0,
    "view_transform": str(getattr(_vs, "view_transform", "")) if _vs is not None else "",
    "look": str(getattr(_vs, "look", "")) if _vs is not None else "",
    "exposure": float(getattr(_vs, "exposure", 0.0)) if _vs is not None else 0.0,
    "gamma": float(getattr(_vs, "gamma", 1.0)) if _vs is not None else 1.0,
    "custom_properties": _custom_props(scene),
}

# Materials
for mat in bpy.data.materials:
    mu = uid(mat)
    bc = [float(c) for c in mat.diffuse_color[:4]]
    met = float(getattr(mat, "metallic", 0.0))
    rgh = float(getattr(mat, "roughness", 0.5))
    mat_use_nodes = bool(getattr(mat, "use_nodes", False))
    nt = getattr(mat, "node_tree", None)
    if mat_use_nodes and nt is not None:
        for n in nt.nodes:
            if n.type == "BSDF_PRINCIPLED":
                if "Base Color" in n.inputs: bc = [float(c) for c in n.inputs["Base Color"].default_value[:4]]
                if "Metallic" in n.inputs: met = float(n.inputs["Metallic"].default_value)
                if "Roughness" in n.inputs: rgh = float(n.inputs["Roughness"].default_value)
                break
    manifest["materials"][mu] = {
        "material_uuid": mu, "name": mat.name, "base_color": bc,
        "metallic": met, "roughness": rgh, "use_nodes": mat_use_nodes,
        "custom_properties": _custom_props(mat),
    }

# World
if scene.world is not None:
    w = scene.world
    col = [float(c) for c in getattr(w, "color", (0.05, 0.05, 0.05))[:3]]
    strength = 1.0
    env_tex = None
    nt = getattr(w, "node_tree", None)
    if bool(getattr(w, "use_nodes", False)) and nt is not None:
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
            mi = np.empty(tc, dtype=np.uint32); em.loop_triangles.foreach_get("material_index", mi)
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
                "has_uv": has_uv, "per_corner_normals": False,
                "coordinates_bytes": vc * 12, "normals_bytes": vc * 12,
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

_MOD_SKIP = {
    "rna_type", "name", "type", "show_viewport", "show_render",
    "show_in_editmode", "show_on_cage", "show_expanded", "is_active",
    "execution_time", "is_override_data", "persistent_uid",
}
_UNSUP = object()
def _db_kind(b):
    if isinstance(b, bpy.types.Object): return "OBJECT"
    if isinstance(b, bpy.types.Mesh): return "MESH"
    if isinstance(b, bpy.types.Material): return "MATERIAL"
    if isinstance(b, bpy.types.Light): return "LIGHT"
    if isinstance(b, bpy.types.World): return "WORLD"
    if isinstance(b, bpy.types.Camera): return "CAMERA"
    if isinstance(b, bpy.types.Curve): return "CURVE"
    if isinstance(b, bpy.types.NodeTree): return "NODE_TREE"
    if isinstance(b, bpy.types.Collection): return "COLLECTION"
    if isinstance(b, bpy.types.Image): return "IMAGE"
    if isinstance(b, bpy.types.Armature): return "ARMATURE"
    return type(b).__name__.upper()
def _mod_val(v):
    if v is None or isinstance(v, (bool, int, float, str)): return v
    if isinstance(v, bpy.types.ID): return {"$ref": {"target_type": _db_kind(v), "uuid": uid(v), "name": v.name}}
    if hasattr(v, "to_list"): return [_mod_val(x) for x in v.to_list()]
    if isinstance(v, (list, tuple)): return [_mod_val(x) for x in v]
    if isinstance(v, set): return sorted(str(x) for x in v)
    try: return [_mod_val(x) for x in v]
    except TypeError: return _UNSUP
for obj in scene.objects:
    mods = getattr(obj, "modifiers", None)
    if not mods: continue
    ou = uid(obj)
    m_list = []
    for idx, mod in enumerate(mods):
        props = {}
        for p in mod.bl_rna.properties:
            if p.identifier in _MOD_SKIP: continue
            try: raw = getattr(mod, p.identifier)
            except Exception: continue
            if p.type == "POINTER":
                if raw is None: props[p.identifier] = None
                elif isinstance(raw, bpy.types.ID): props[p.identifier] = {"$ref": {"target_type": _db_kind(raw), "uuid": uid(raw), "name": raw.name}}
            elif p.type == "ENUM":
                props[p.identifier] = sorted(str(x) for x in raw) if getattr(p, "is_enum_flag", False) else str(raw)
            elif p.type == "STRING": props[p.identifier] = str(raw)
            elif p.type == "BOOLEAN": props[p.identifier] = [bool(x) for x in raw] if getattr(p, "is_array", False) else bool(raw)
            elif p.type == "INT": props[p.identifier] = [int(x) for x in raw] if getattr(p, "is_array", False) else int(raw)
            elif p.type == "FLOAT": props[p.identifier] = [float(x) for x in raw] if getattr(p, "is_array", False) else float(raw)
        entry = {
            "index": idx, "name": mod.name, "type": mod.type,
            "show_viewport": bool(getattr(mod, "show_viewport", True)),
            "show_render": bool(getattr(mod, "show_render", True)),
            "show_in_editmode": bool(getattr(mod, "show_in_editmode", True)),
            "show_on_cage": bool(getattr(mod, "show_on_cage", False)),
            "is_active": bool(getattr(mod, "is_active", False)),
            "properties": props,
        }
        if mod.type == "NODES":
            ng = getattr(mod, "node_group", None)
            entry["node_group_uuid"] = uid(ng) if ng is not None else None
            entry["node_group_name"] = ng.name if ng is not None else None
            ni = []
            iface = getattr(ng, "interface", None) if ng is not None else None
            gn_inputs = getattr(getattr(mod, "properties", None), "inputs", None)
            for it in (getattr(iface, "items_tree", None) or ()):
                if getattr(it, "item_type", "") != "SOCKET" or getattr(it, "in_out", "") != "INPUT": continue
                st = str(getattr(it, "socket_type", ""))
                if st == "NodeSocketGeometry": continue
                ident = str(getattr(it, "identifier", ""))
                if not ident: continue
                sock = getattr(gn_inputs, ident, None) if gn_inputs is not None else None
                if sock is None: continue
                ev = _mod_val(getattr(sock, "value", None))
                ni.append({"identifier": ident, "name": str(getattr(it, "name", ident)), "socket_type": st, "value": None if ev is _UNSUP else ev, "use_attribute": str(getattr(sock, "type", "VALUE")) == "ATTRIBUTE", "attribute_name": str(getattr(sock, "attribute_name", ""))})
            entry["node_inputs"] = ni
        m_list.append(entry)
    manifest["modifiers"][ou] = m_list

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


# Tracks live root ``scene_bin`` memmaps without holding strong references.
# np.memmap is unhashable so WeakSet/WeakKeyDictionary cannot be used; key by id()
# and store a weakref alongside the owning temp directory.
_LIVE_SCENE_BINS: dict[int, tuple[weakref.ref, Path]] = {}
_LIVE_SCENE_BINS_LOCK = threading.Lock()


def _close_scene_bin_mmap(scene_bin) -> None:
    mmap_obj = getattr(scene_bin, "_mmap", None)
    if mmap_obj is not None:
        try:
            mmap_obj.close()
        except Exception:
            pass


def _cleanup_tracked_scene_bin(key: int, directory: Path) -> None:
    with _LIVE_SCENE_BINS_LOCK:
        entry = _LIVE_SCENE_BINS.pop(key, None)
    scene_bin = entry[0]() if entry is not None else None
    if scene_bin is not None:
        _close_scene_bin_mmap(scene_bin)
    shutil.rmtree(directory, ignore_errors=True)


def _cleanup_temp_dir(directory: Path, key: int, bin_ref: weakref.ref) -> None:
    """Remove the offline extraction temp directory once the root memmap is collected.

    Idempotent: safe to run from weakref.finalize or from explicit cleanup.
    """
    _cleanup_tracked_scene_bin(key, directory)


def _cleanup_all_scene_bins_at_exit() -> None:
    """Close any still-mapped scene.bin memmaps and remove their temp dirs at exit."""
    with _LIVE_SCENE_BINS_LOCK:
        entries = list(_LIVE_SCENE_BINS.items())
    for key, (ref, directory) in entries:
        scene_bin = ref()
        if scene_bin is not None:
            _close_scene_bin_mmap(scene_bin)
        _cleanup_tracked_scene_bin(key, directory)


atexit.register(_cleanup_all_scene_bins_at_exit)


def _memmap_view(raw: np.memmap, offset: int, dtype, shape: tuple[int, ...]) -> np.ndarray:
    """Zero-copy ndarray view into the scene.bin mapping (no allocation, no .copy())."""
    count = 1
    for dim in shape:
        count *= dim
    if count == 0:
        return np.empty(shape, dtype=dtype)
    return np.ndarray(shape, dtype=dtype, buffer=raw, offset=offset)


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

    tmp_dir = Path(tempfile.mkdtemp(prefix="adlivelink-load-"))
    try:
        script_path = tmp_dir / "extract.py"
        script_path.write_text(_HEADLESS_EXTRACT_SCRIPT, encoding="utf-8")

        result = subprocess.run(
            [exe, "-b", "--factory-startup", str(blend_file), "--python", str(script_path), "--", str(tmp_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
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
        # Keep scene.bin on disk and map it read-only-on-write (copy-on-write views are
        # writable without touching the file) instead of reading the whole file into a
        # bytes object and copying every block again. The owner deletes the temp
        # directory when the last array view is dropped.
        if bin_path.stat().st_size:
            scene_bin = np.memmap(bin_path, dtype=np.uint8, mode="c")
            # Every ndarray view keeps ``scene_bin`` alive through its ``.base`` chain.
            # ``weakref.finalize`` runs only after ``scene_bin`` finishes ``ndarray_dealloc``
            # and closes its underlying mmap handle, so ``scene.bin`` can be removed cleanly
            # on Windows without hitting ``BufferError`` or file-in-use locks.
            key = id(scene_bin)
            bin_ref = weakref.ref(scene_bin)
            with _LIVE_SCENE_BINS_LOCK:
                stale = [k for k, (r, _d) in _LIVE_SCENE_BINS.items() if r() is None]
                for k in stale:
                    _LIVE_SCENE_BINS.pop(k, None)
                _LIVE_SCENE_BINS[key] = (bin_ref, tmp_dir)
            weakref.finalize(scene_bin, _cleanup_temp_dir, tmp_dir, key, bin_ref)
        else:
            # np.memmap refuses a zero-length file; an empty scene has no mesh payload.
            scene_bin = np.empty(0, dtype=np.uint8)
            shutil.rmtree(tmp_dir, ignore_errors=True)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    snap = SceneSnapshot(
        frame=int(manifest.get("frame", 0)),
        protocol_version=int(manifest.get("protocol_version", 2)),
        revision=1,
    )

    for mu, m in manifest["meshes"].items():
        raw = scene_bin[m["offset"]:m["offset"] + m["size"]]
        vc, tc, lc = m["vertex_count"], m["triangle_count"], m["loop_count"]
        ic = m["index_count"]
        has_uv = bool(m["has_uv"])
        per_corner_normals = bool(m.get("per_corner_normals", False))
        normal_rows = ic if per_corner_normals else vc
        pos = 0
        positions = _memmap_view(raw, pos, np.float32, (vc, 3)) if vc else np.empty((0, 3), dtype=np.float32)
        pos += m["coordinates_bytes"]
        if normal_rows and m["normals_bytes"] >= normal_rows * 12:
            normals = _memmap_view(raw, pos, np.float32, (normal_rows, 3))
        else:
            normals = np.empty((0, 3), dtype=np.float32)
        pos += m["normals_bytes"]
        indices = _memmap_view(raw, pos, np.uint32, (tc, 3)) if tc else np.empty((0, 3), dtype=np.uint32)
        pos += m["indices_bytes"]
        mat_indices = _memmap_view(raw, pos, np.int32, (tc,)) if tc else np.empty((0,), dtype=np.int32)
        pos += m["material_indices_bytes"]
        uvs = _memmap_view(raw, pos, np.float32, (lc, 2)) if (has_uv and lc) else None
        pos += m["uvs_bytes"]
        tri_loops = _memmap_view(raw, pos, np.uint32, (tc, 3)) if (has_uv and tc) else None
        snap.meshes[mu] = MeshData(
            mesh_uuid=mu,
            positions=positions,
            normals=normals,
            indices=indices,
            material_indices=mat_indices,
            uvs=uvs,
            triangle_loops=tri_loops,
            has_uv=has_uv,
            per_corner_normals=per_corner_normals,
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

    if manifest.get("world") is not None:
        w = manifest["world"]
        c = w["color"]
        snap.world = WorldData(
            world_uuid=w["world_uuid"],
            name=w["name"],
            color=(float(c[0]), float(c[1]), float(c[2])),
            strength=float(w["strength"]),
            environment_texture=w["environment_texture"],
        )
    else:
        # Match live WORLD_CLEARED / None semantics instead of keeping default WorldData().
        snap.world = None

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

    if manifest.get("scene_info") is not None:
        si = manifest["scene_info"]
        snap.scene_info = SceneInfo(
            scene_uuid=str(si.get("scene_uuid", "")),
            name=str(si.get("name", "")),
            fps=int(si.get("fps", 24)),
            fps_base=float(si.get("fps_base", 1.0)),
            effective_fps=float(si.get("effective_fps", 24.0)),
            frame_current=int(si.get("frame_current", snap.frame)),
            frame_subframe=float(si.get("frame_subframe", 0.0)),
            frame_start=int(si.get("frame_start", 1)),
            frame_end=int(si.get("frame_end", 250)),
            frame_step=max(1, int(si.get("frame_step", 1))),
            frame_count=int(si.get("frame_count", 0)),
            duration_seconds=float(si.get("duration_seconds", 0.0)),
            use_preview_range=bool(si.get("use_preview_range", False)),
            frame_preview_start=int(si.get("frame_preview_start", 1)),
            frame_preview_end=int(si.get("frame_preview_end", 250)),
            resolution_x=int(si.get("resolution_x", 1920)),
            resolution_y=int(si.get("resolution_y", 1080)),
            resolution_percentage=int(si.get("resolution_percentage", 100)),
            pixel_aspect_x=float(si.get("pixel_aspect_x", 1.0)),
            pixel_aspect_y=float(si.get("pixel_aspect_y", 1.0)),
            render_engine=str(si.get("render_engine", "")),
            active_camera_uuid=si.get("active_camera_uuid"),
            unit_system=str(si.get("unit_system", "METRIC")),
            unit_scale_length=float(si.get("unit_scale_length", 1.0)),
            view_transform=str(si.get("view_transform", "")),
            look=str(si.get("look", "")),
            exposure=float(si.get("exposure", 0.0)),
            gamma=float(si.get("gamma", 1.0)),
            custom_properties=dict(si.get("custom_properties") or {}),
        )

    for oid, mod_list in (manifest.get("modifiers") or {}).items():
        snap.modifiers[oid] = [
            ModifierData(
                index=int(m.get("index", idx)),
                name=str(m.get("name", "")),
                type=str(m.get("type", "")),
                show_viewport=bool(m.get("show_viewport", True)),
                show_render=bool(m.get("show_render", True)),
                show_in_editmode=bool(m.get("show_in_editmode", True)),
                show_on_cage=bool(m.get("show_on_cage", False)),
                is_active=bool(m.get("is_active", False)),
                node_group_uuid=m.get("node_group_uuid"),
                node_group_name=m.get("node_group_name"),
                properties=dict(m.get("properties") or {}),
                node_inputs=list(m.get("node_inputs") or []),
            )
            for idx, m in enumerate(mod_list)
        ]

    return snap
