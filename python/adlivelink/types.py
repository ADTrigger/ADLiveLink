"""Data structures for ADLiveLink scenes."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np


@dataclass(slots=True)
class SessionInfo:
    pid: int
    host: str = "127.0.0.1"
    port: int = 8765
    shared_memory: str = ""
    blend_file: str = ""
    blend_name: str = ""
    scene_name: str = ""
    started_at: float = 0.0
    updated_at: float = 0.0


@dataclass(slots=True)
class MeshData:
    mesh_uuid: str
    positions: np.ndarray        # float32 (V, 3)
    normals: np.ndarray          # float32 (V, 3)
    indices: np.ndarray          # uint32  (T, 3)
    material_indices: np.ndarray # int32   (T,)
    uvs: np.ndarray | None = None            # float32 (L, 2)
    triangle_loops: np.ndarray | None = None # uint32  (T, 3)
    has_uv: bool = False
    vertex_revision: int = 0
    topology_revision: int = 0


@dataclass(slots=True)
class InstanceData:
    object_uuid: str
    source_uuid: str
    mesh_uuid: str
    name: str
    object_type: str = "MESH"
    is_instance: bool = False
    material_uuids: list[str | None] = field(default_factory=list)
    matrix_world: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float32))


@dataclass(slots=True)
class MaterialData:
    material_uuid: str
    name: str
    base_color: tuple[float, float, float, float] = (0.8, 0.8, 0.8, 1.0)
    metallic: float = 0.0
    roughness: float = 0.5
    use_nodes: bool = False
    custom_properties: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class WriteAck:
    command: str
    ok: bool
    uuid: str = ""
    request_id: str = ""
    error: str = ""
    result: Any = None
    stdout: str = ""


@dataclass(slots=True)
class LightData:
    object_uuid: str
    data_uuid: str
    name: str
    light_type: str
    color: tuple[float, float, float] = (1.0, 1.0, 1.0)
    energy: float = 0.0
    matrix_world: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float32))
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class WorldData:
    world_uuid: str = ""
    name: str = ""
    color: tuple[float, float, float] = (0.05, 0.05, 0.05)
    strength: float = 1.0
    environment_texture: str | None = None


@dataclass(slots=True)
class SceneObjectData:
    object_uuid: str
    object_type: str
    name: str
    data_uuid: str | None = None
    matrix_world: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float32))
    camera: dict[str, Any] | None = None


@dataclass(slots=True)
class ViewState:
    source: str = ""
    orthographic: bool = False
    matrix_world: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float32))
    fov_degrees: float = 45.0
    lens_mm: float = 50.0
    sensor_width_mm: float = 36.0
    ortho_scale: float = 10.0
    clip_start: float = 0.01
    clip_end: float = 1000.0


@dataclass(slots=True)
class SceneSnapshot:
    meshes: dict[str, MeshData] = field(default_factory=dict)
    instances: dict[str, InstanceData] = field(default_factory=dict)
    materials: dict[str, MaterialData] = field(default_factory=dict)
    lights: dict[str, LightData] = field(default_factory=dict)
    scene_objects: dict[str, SceneObjectData] = field(default_factory=dict)
    world: WorldData = field(default_factory=WorldData)
    view: ViewState = field(default_factory=ViewState)
    frame: int = 0
    protocol_version: int = 2
    revision: int = 0
