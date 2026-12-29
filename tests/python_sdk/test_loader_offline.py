"""Tests for loader.py deterministic UUID5 seeding and temp-dir cleanup (GC + exit)."""

from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "python") not in sys.path:
    sys.path.insert(0, str(ROOT / "python"))

from adlivelink import loader  # noqa: E402


class _FakeBlock:
    def __init__(self, name: str, ptr: int, *, persistent_uuid: str | None = None):
        self.name = name
        self._ptr = ptr
        self._props = {"_live_link_uuid": persistent_uuid} if persistent_uuid else {}
        self.type = "MATERIAL"
        self.diffuse_color = (0.2, 0.3, 0.4, 1.0)
        self.metallic = 0.0
        self.roughness = 0.5
        self.node_tree = None
        self.modifiers = []

    def as_pointer(self) -> int:
        return self._ptr

    def get(self, key, default=None):
        return self._props.get(key, default)

    def keys(self):
        return list(self._props.keys())

    def __getitem__(self, key):
        return self._props[key]

    def __setitem__(self, key, value):
        self._props[key] = value


def _run_extract_with_fake_bpy(tmp_dir: Path, ptr_base: int, customize=None) -> dict:
    fake_bpy = ModuleType("bpy")
    id_base = _FakeBlock
    bpy_types = SimpleNamespace(
        ID=id_base,
        Object=type("Object", (id_base,), {}),
        Mesh=type("Mesh", (id_base,), {}),
        Material=type("Material", (id_base,), {}),
        Light=type("Light", (id_base,), {}),
        World=type("World", (id_base,), {}),
        Camera=type("Camera", (id_base,), {}),
        Curve=type("Curve", (id_base,), {}),
        NodeTree=type("NodeTree", (id_base,), {}),
        Collection=type("Collection", (id_base,), {}),
        Image=type("Image", (id_base,), {}),
        Armature=type("Armature", (id_base,), {}),
    )
    fake_bpy.types = bpy_types

    scene = _FakeBlock("Scene", ptr_base + 1)
    scene.frame_current = 12
    scene.render = SimpleNamespace(
        fps=30, fps_base=1.0, resolution_x=1920, resolution_y=1080,
        resolution_percentage=100, engine="BLENDER_EEVEE",
    )
    scene.frame_start = 1
    scene.frame_end = 100
    scene.frame_step = 1
    scene.unit_settings = None
    scene.view_settings = None
    scene.camera = None
    scene.world = None
    scene.objects = []

    mat_a = _FakeBlock("DupName", ptr_base + 11)
    mat_b = _FakeBlock("DupName", ptr_base + 12)
    mat_pre = _FakeBlock("Persisted", ptr_base + 13, persistent_uuid="persisted-uuid-0001")

    fake_bpy.data = SimpleNamespace(
        scenes=[scene],
        materials=[mat_a, mat_b, mat_pre],
        objects=[],
        worlds=[],
        meshes=[],
        cameras=[],
        lights=[],
        images=[],
        armatures=[],
        node_groups=[],
        collections=[],
        textures=[],
    )
    fake_bpy.context = SimpleNamespace(
        scene=scene,
        evaluated_depsgraph_get=lambda: SimpleNamespace(object_instances=[]),
    )
    fake_bpy.path = SimpleNamespace(abspath=lambda p: p)
    if customize is not None:
        customize(mat_a, mat_b, scene)

    old_argv = sys.argv
    sys.argv = ["blender", "-b", "--python", "extract.py", "--", str(tmp_dir)]
    try:
        with mock.patch.dict(sys.modules, {"bpy": fake_bpy}):
            ns = {"__name__": "__adlivelink_extract_test__", "__file__": str(tmp_dir / "extract.py")}
            exec(compile(loader._HEADLESS_EXTRACT_SCRIPT, "extract.py", "exec"), ns)  # noqa: S102
    finally:
        sys.argv = old_argv

    manifest = json.loads((tmp_dir / "manifest.json").read_text(encoding="utf-8"))
    # Return the UUIDs of materials keyed by name plus material order keys
    mats = manifest["materials"]
    by_name = {m["name"]: mid for mid, m in mats.items()}
    # Also fetch original pre-seeded values written to fake blocks via UUID_PROP
    uid_fn = ns["uid"]
    return {
        "manifest": manifest,
        "by_name": by_name,
        "uid_fn": uid_fn,
        "blocks": [mat_a, mat_b, mat_pre],
        "mat_uuids_in_order": [mid for mid in mats.keys()],
        "block_uuids": [mat_a.get("_live_link_uuid"), mat_b.get("_live_link_uuid"), mat_pre.get("_live_link_uuid")],
        "scene_uuid": manifest["scene_info"]["scene_uuid"],
    }


class DeterministicUuidTests(unittest.TestCase):
    def test_deterministic_uuid5_across_runs_and_duplicates_and_persisted(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            r1 = _run_extract_with_fake_bpy(Path(d1), ptr_base=100000)
            r2 = _run_extract_with_fake_bpy(Path(d2), ptr_base=900000)

        u1 = r1["block_uuids"]
        u2 = r2["block_uuids"]
        # Same file (same collection/name order) -> same UUIDs even with different pointers.
        self.assertEqual(u1[0], u2[0])
        self.assertEqual(u1[1], u2[1])
        self.assertEqual(r1["scene_uuid"], r2["scene_uuid"])
        # Two different same-name blocks must get distinct UUIDs.
        self.assertNotEqual(u1[0], u1[1])
        # Pre-existing persistent _live_link_uuid is preserved, never overwritten.
        self.assertEqual(u1[2], "persisted-uuid-0001")
        self.assertIn("persisted-uuid-0001", r1["manifest"]["materials"])

    def test_uid_call_order_independence_for_preseeded_blocks(self):
        # Pre-seeding writes into block[UUID_PROP] so calling uid() in any order yields the
        # exact same UUID per block (no lazy per-call counter drift).
        with tempfile.TemporaryDirectory() as d:
            res = _run_extract_with_fake_bpy(Path(d), ptr_base=555000)
        blocks = res["blocks"]
        uid_fn = res["uid_fn"]
        # Call uid() in reverse order first and verify identical per-block UUIDs.
        reversed_uuids = {id(b): uid_fn(b) for b in reversed(blocks)}
        forward_uuids = [uid_fn(b) for b in blocks]
        for b, u in zip(blocks, forward_uuids):
            self.assertEqual(u, reversed_uuids[id(b)])
        block_uuids = res["block_uuids"]
        self.assertTrue(all(u and len(u) == 36 for u in block_uuids[:2]))


class OfflineFieldParityTests(unittest.TestCase):
    def test_use_nodes_false_ignores_node_tree_and_worldless_is_none(self):
        mat = _FakeBlock("M", 12345)
        mat.diffuse_color = (0.11, 0.22, 0.33, 1.0)
        mat.metallic = 0.0
        mat.roughness = 0.5
        mat.use_nodes = False
        principled = SimpleNamespace(
            type="BSDF_PRINCIPLED",
            inputs={
                "Base Color": SimpleNamespace(default_value=(0.9, 0.8, 0.7, 1.0)),
                "Metallic": SimpleNamespace(default_value=0.95),
                "Roughness": SimpleNamespace(default_value=0.05),
            },
        )

        def customize(mat_a, _mat_b, _scene):
            mat_a.diffuse_color = mat.diffuse_color
            mat_a.metallic = mat.metallic
            mat_a.roughness = mat.roughness
            mat_a.use_nodes = False
            mat_a.node_tree = SimpleNamespace(nodes=[principled])

        with tempfile.TemporaryDirectory() as d:
            res = _run_extract_with_fake_bpy(Path(d), ptr_base=777000, customize=customize)
            for entry in res["manifest"]["materials"].values():
                if entry["name"] == "DupName" and entry["use_nodes"] is False:
                    self.assertAlmostEqual(entry["base_color"][0], 0.11, places=6)
                    self.assertAlmostEqual(entry["metallic"], 0.0, places=6)
                    self.assertAlmostEqual(entry["roughness"], 0.5, places=6)
                    break
            else:
                self.fail("expected a use_nodes=False material entry in manifest")

        # Loading a manifest with world=None must yield snap.world is None (not default WorldData).
        with tempfile.TemporaryDirectory() as parent:
            blend_file = Path(parent) / "empty.blend"
            blend_file.write_bytes(b"fake")
            with mock.patch.object(
                loader.subprocess, "run",
                side_effect=lambda cmd, **_: (_fake_manifest_and_bin(Path(cmd[-1])) or SimpleNamespace(returncode=0, stderr="", stdout="")),
            ):
                snap = loader.load_blend(blend_file, blender_exe="fake")
            self.assertIsNone(snap.world)
            del snap
            gc.collect()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and any(
                tmp_dir.exists() for _ref, tmp_dir in loader._LIVE_SCENE_BINS.values()
            ):
                gc.collect()
                time.sleep(0.05)
            self.assertFalse(any(tmp_dir.exists() for _ref, tmp_dir in loader._LIVE_SCENE_BINS.values()))


def _fake_manifest_and_bin(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    # One triangle mesh with positions(3*3*4=36B), normals(36B), indices(3*4=12B), mat_idx(3*4=12B)
    positions = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0]], dtype=np.float32)
    normals = np.array([[0, 0, 1]] * 3, dtype=np.float32)
    indices = np.array([0, 1, 2], dtype=np.uint32)
    mat_idx = np.array([0, 0, 0], dtype=np.int32)
    blob = positions.tobytes() + normals.tobytes() + indices.tobytes() + mat_idx.tobytes()
    (out_dir / "scene.bin").write_bytes(blob)
    manifest = {
        "protocol_version": 2,
        "frame": 1,
        "meshes": {
            "m-1": {
                "mesh_uuid": "m-1", "offset": 0, "size": len(blob),
                "vertex_count": 3, "index_count": 3, "triangle_count": 1, "loop_count": 3,
                "has_uv": False, "per_corner_normals": False,
                "coordinates_bytes": 36, "normals_bytes": 36,
                "indices_bytes": 12, "material_indices_bytes": 12,
                "uvs_bytes": 0, "triangle_loops_bytes": 0,
            }
        },
        "instances": {}, "materials": {}, "lights": {}, "scene_objects": {}, "modifiers": {},
        "world": None, "view": None, "scene_info": None,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


class LoaderCleanupTests(unittest.TestCase):
    def test_temp_dir_removed_after_normal_release(self):
        with tempfile.TemporaryDirectory() as blend_parent:
            blend_file = Path(blend_parent) / "demo.blend"
            blend_file.write_bytes(b"fake blend")

            def fake_run(cmd, **_kw):
                out_dir = Path(cmd[-1])
                _fake_manifest_and_bin(out_dir)
                return SimpleNamespace(returncode=0, stderr="", stdout="")

            before_keys = set(loader._LIVE_SCENE_BINS)
            with mock.patch.object(loader.subprocess, "run", side_effect=fake_run):
                snap = loader.load_blend(blend_file, blender_exe="fake-blender")
            new_keys = set(loader._LIVE_SCENE_BINS) - before_keys
            self.assertEqual(len(new_keys), 1)
            tmp_dir = loader._LIVE_SCENE_BINS[next(iter(new_keys))][1]
            self.assertTrue((tmp_dir / "scene.bin").is_file())
            self.assertEqual(snap.meshes["m-1"].positions.shape, (3, 3))

            del snap
            gc.collect()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and tmp_dir.exists():
                gc.collect()
                time.sleep(0.05)
            self.assertFalse(tmp_dir.exists(), f"temp dir leaked after GC: {tmp_dir}")

    def test_temp_dir_removed_on_subprocess_exit_with_live_snapshot(self):
        py_dir = str(ROOT / "python")
        child_code = f"""
import json, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, {py_dir!r})
import numpy as np
from adlivelink import loader

blend_dir = Path(sys.argv[1])
blend_file = blend_dir / "child.blend"
blend_file.write_bytes(b"fake blend")

def fake_run(cmd, **kw):
    out_dir = Path(cmd[-1])
    blob = (np.zeros((3, 3), dtype=np.float32).tobytes()
            + np.ones((3, 3), dtype=np.float32).tobytes()
            + np.array([0, 1, 2], dtype=np.uint32).tobytes()
            + np.zeros((3,), dtype=np.int32).tobytes())
    (out_dir / "scene.bin").write_bytes(blob)
    manifest = {{
        "protocol_version": 2, "frame": 1,
        "meshes": {{"m-1": {{"mesh_uuid": "m-1", "offset": 0, "size": len(blob),
            "vertex_count": 3, "index_count": 3, "triangle_count": 1, "loop_count": 3,
            "has_uv": False, "per_corner_normals": False,
            "coordinates_bytes": 36, "normals_bytes": 36, "indices_bytes": 12,
            "material_indices_bytes": 12, "uvs_bytes": 0, "triangle_loops_bytes": 0}}}},
        "instances": {{}}, "materials": {{}}, "lights": {{}}, "scene_objects": {{}}, "modifiers": {{}},
        "world": None, "view": None, "scene_info": None,
    }}
    (out_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return SimpleNamespace(returncode=0, stderr="", stdout="")

loader.subprocess.run = fake_run
GLOBAL_SNAPSHOT = loader.load_blend(blend_file, blender_exe="fake-blender")
tmp_dirs = [str(v[1]) for v in loader._LIVE_SCENE_BINS.values()]
print("TEMPDIR=" + tmp_dirs[-1], flush=True)
# Exit immediately while GLOBAL_SNAPSHOT (and its memmap views) are still alive.
"""
        with tempfile.TemporaryDirectory() as parent_dir:
            env = dict(os.environ)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.run(
                [sys.executable, "-B", "-c", child_code, parent_dir],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, f"child stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}")
            tmp_lines = [line for line in proc.stdout.splitlines() if line.startswith("TEMPDIR=")]
            self.assertTrue(tmp_lines, proc.stdout)
            child_tmp_dir = Path(tmp_lines[-1][len("TEMPDIR="):])
            self.assertFalse(child_tmp_dir.exists(), f"temp dir survived process exit: {child_tmp_dir}")


if __name__ == "__main__":
    unittest.main()
