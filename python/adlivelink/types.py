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
class ColorAttributeData:
    name: str
    domain: str           # "POINT" (per-vertex) or "CORNER" (per-loop)
    data_type: str        # "FLOAT_COLOR" or "BYTE_COLOR"
    values: np.ndarray    # float32 (V, 4) for POINT, or (L, 4) for CORNER (RGBA)
    active: bool = False
    active_render: bool = False


@dataclass(slots=True)
class VertexGroupWeights:
    group_names: list[str] = field(default_factory=list)
    offsets: np.ndarray = field(default_factory=lambda: np.empty((0,), dtype=np.uint32))        # uint32 (V+1,)
    weights: np.ndarray = field(default_factory=lambda: np.empty((0,), dtype=np.float32))       # float32 (N,)
    group_indices: np.ndarray = field(default_factory=lambda: np.empty((0,), dtype=np.uint16))  # uint16 (N,)

    def vertex_weights(self, vertex_index: int) -> list[tuple[str, float]]:
        """Return (group_name, weight) pairs for a single vertex."""
        if vertex_index < 0 or vertex_index + 1 >= len(self.offsets):
            return []
        start = int(self.offsets[vertex_index])
        end = int(self.offsets[vertex_index + 1])
        names = self.group_names
        return [
            (names[int(self.group_indices[i])], float(self.weights[i]))
            for i in range(start, end)
            if int(self.group_indices[i]) < len(names)
        ]


@dataclass(slots=True)
class GenericAttributeData:
    name: str
    domain: str           # "POINT" (V), "CORNER" (L), or "FACE" (remapped to T triangles)
    data_type: str        # "FLOAT", "FLOAT2", "FLOAT_VECTOR", "QUATERNION", "INT", "BOOLEAN"
    components: int
    count: int
    values: np.ndarray    # float32 or int32 (count, components); INT/BOOLEAN use int32


@dataclass(slots=True)
class MeshData:
    mesh_uuid: str
    positions: np.ndarray        # float32 (V, 3)
    normals: np.ndarray          # float32 (V, 3) per-vertex, or (T*3, 3) per-corner when per_corner_normals;
                                 # may be empty (0, 3) after a vertex-only fast-path update until recomputed/full update
    indices: np.ndarray          # uint32  (T, 3)
    material_indices: np.ndarray # int32   (T,)
    uvs: np.ndarray | None = None            # float32 (L, 2) active UV layer
    triangle_loops: np.ndarray | None = None # uint32  (T, 3)
    has_uv: bool = False
    active_uv_layer: str = ""
    uv_layers: dict[str, np.ndarray] = field(default_factory=dict)  # layer name -> float32 (L, 2)
    active_color_attribute: str = ""
    color_attributes: dict[str, ColorAttributeData] = field(default_factory=dict)
    vertex_weights: VertexGroupWeights = field(default_factory=VertexGroupWeights)
    per_corner_normals: bool = False
    prim_quads: np.ndarray | None = None           # uint32 (T, 4); v3 == 0xFFFFFFFF for non-quads
    has_tangents: bool = False
    tangents: np.ndarray | None = None             # float32 (L, 4) when has_tangents is True
    generic_attributes: dict[str, GenericAttributeData] = field(default_factory=dict)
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
    visible_viewport: bool = True
    visible_render: bool = True
    material_uuids: list[str | None] = field(default_factory=list)
    matrix_world: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float32))


@dataclass(slots=True)
class MaterialTextureRef:
    node_name: str
    image_uuid: str
    image_name: str = ""
    colorspace: str = ""
    projection: str = "FLAT"
    extension: str = "REPEAT"


@dataclass(slots=True)
class MaterialData:
    material_uuid: str
    name: str
    base_color: tuple[float, float, float, float] = (0.8, 0.8, 0.8, 1.0)
    metallic: float = 0.0
    roughness: float = 0.5
    use_nodes: bool = False
    textures: list[MaterialTextureRef] = field(default_factory=list)
    custom_properties: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ImageData:
    image_uuid: str
    name: str
    filepath: str = ""
    filepath_raw: str = ""
    source: str = "FILE"
    file_format: str = ""
    width: int = 0
    height: int = 0
    channels: int = 4
    is_float: bool = False
    packed: bool = False
    colorspace: str = ""
    alpha_mode: str = "STRAIGHT"


@dataclass(slots=True)
class BoneData:
    name: str
    parent: str | None = None
    use_deform: bool = True
    head: tuple[float, float, float] = (0.0, 0.0, 0.0)
    tail: tuple[float, float, float] = (0.0, 0.0, 0.0)
    rest_matrix: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float32))
    pose_matrix: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float32))


@dataclass(slots=True)
class ArmatureData:
    object_uuid: str
    data_uuid: str
    name: str
    matrix_world: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float32))
    bones: list[BoneData] = field(default_factory=list)


@dataclass(slots=True)
class NodeEditorContext:
    tree_type: str = ""
    tree_name: str = ""
    active_node: str = ""
    selected_nodes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class UIContextData:
    mode: str = "OBJECT"
    workspace: str = ""
    active_object_uuid: str | None = None
    active_object_name: str = ""
    selected_object_uuids: list[str] = field(default_factory=list)
    active_material_index: int = -1
    active_material_uuid: str | None = None
    active_modifier: str = ""
    active_shape_key: str = ""
    active_vertex_group: str = ""
    active_uv_layer: str = ""
    active_color_attribute: str = ""
    active_bone: str = ""
    selected_bones: list[str] = field(default_factory=list)
    properties_tabs: list[str] = field(default_factory=list)
    node_editor: NodeEditorContext | None = None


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
class AppMessage:
    channel: str
    payload: Any
    request_id: str | None = None


@dataclass(slots=True)
class LightData:
    object_uuid: str
    data_uuid: str
    name: str
    light_type: str
    color: tuple[float, float, float] = (1.0, 1.0, 1.0)
    energy: float = 0.0
    visible_viewport: bool = True
    visible_render: bool = True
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
    projection_matrix: np.ndarray | None = None
    fov_degrees: float = 45.0
    lens_mm: float = 50.0
    sensor_width_mm: float = 36.0
    ortho_scale: float = 10.0
    clip_start: float = 0.01
    clip_end: float = 1000.0


@dataclass(slots=True)
class SceneInfo:
    scene_uuid: str = ""
    name: str = ""
    fps: int = 24
    fps_base: float = 1.0
    effective_fps: float = 24.0
    frame_current: int = 1
    frame_subframe: float = 0.0
    frame_start: int = 1
    frame_end: int = 250
    frame_step: int = 1
    frame_count: int = 250
    duration_seconds: float = 250.0 / 24.0
    use_preview_range: bool = False
    frame_preview_start: int = 1
    frame_preview_end: int = 250
    resolution_x: int = 1920
    resolution_y: int = 1080
    resolution_percentage: int = 100
    pixel_aspect_x: float = 1.0
    pixel_aspect_y: float = 1.0
    render_engine: str = ""
    active_camera_uuid: str | None = None
    unit_system: str = "METRIC"
    unit_scale_length: float = 1.0
    view_transform: str = ""
    look: str = ""
    exposure: float = 0.0
    gamma: float = 1.0
    custom_properties: dict[str, Any] = field(default_factory=dict)

    @property
    def effective_resolution_x(self) -> int:
        return max(1, (self.resolution_x * self.resolution_percentage) // 100)

    @property
    def effective_resolution_y(self) -> int:
        return max(1, (self.resolution_y * self.resolution_percentage) // 100)


@dataclass(slots=True)
class ModifierData:
    index: int
    name: str
    type: str
    show_viewport: bool = True
    show_render: bool = True
    show_in_editmode: bool = True
    show_on_cage: bool = False
    is_active: bool = False
    node_group_uuid: str | None = None
    node_group_name: str | None = None
    properties: dict[str, Any] = field(default_factory=dict)
    node_inputs: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class SceneSnapshot:
    meshes: dict[str, MeshData] = field(default_factory=dict)
    instances: dict[str, InstanceData] = field(default_factory=dict)
    materials: dict[str, MaterialData] = field(default_factory=dict)
    images: dict[str, ImageData] = field(default_factory=dict)
    lights: dict[str, LightData] = field(default_factory=dict)
    armatures: dict[str, ArmatureData] = field(default_factory=dict)
    scene_objects: dict[str, SceneObjectData] = field(default_factory=dict)
    modifiers: dict[str, list[ModifierData]] = field(default_factory=dict)
    world: WorldData | None = field(default_factory=WorldData)
    view: ViewState = field(default_factory=ViewState)
    scene_info: SceneInfo = field(default_factory=SceneInfo)
    ui_context: UIContextData = field(default_factory=UIContextData)
    frame: int = 0
    protocol_version: int = 2
    capabilities: frozenset[str] = frozenset()
    revision: int = 0
