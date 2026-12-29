"""Pure-Python stand-ins for bpy / mathutils used by addon writer unit tests."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from uuid import uuid4


REPO_ROOT = Path(__file__).resolve().parents[2]
PKG_DIR = REPO_ROOT / "addon" / "ad_live_link"
PKG_NAME = "ad_live_link"


class BadPropValue:
    """Sentinel value that raises TypeError when stored as an ID property."""


class FakeMatrix:
    def __init__(self, rows):
        self.rows = [[float(v) for v in row] for row in rows]

    @classmethod
    def identity(cls):
        return cls([[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)])

    def __getitem__(self, idx):
        return self.rows[idx]

    def __iter__(self):
        return iter(self.rows)

    def __eq__(self, other):
        return isinstance(other, FakeMatrix) and self.rows == other.rows

    def copy(self):
        return FakeMatrix(self.rows)

    def inverted(self):
        n = 4
        m = [list(self.rows[i]) + [1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
        for col in range(n):
            pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
            if abs(m[pivot][col]) < 1e-12:
                raise ValueError("Singular matrix")
            m[col], m[pivot] = m[pivot], m[col]
            div = m[col][col]
            m[col] = [v / div for v in m[col]]
            for r in range(n):
                if r != col:
                    factor = m[r][col]
                    m[r] = [a - factor * b for a, b in zip(m[r], m[col])]
        return FakeMatrix([row[n:] for row in m])


_next_pointer = 10000


def _alloc_pointer() -> int:
    global _next_pointer
    _next_pointer += 16
    return _next_pointer


class FakeID:
    def __init__(self, name="Data"):
        self.name = name
        self._id_props = {}
        self._pointer = _alloc_pointer()
        self._update_tags = 0

    def __getitem__(self, key):
        return self._id_props[key]

    def __setitem__(self, key, value):
        if isinstance(value, BadPropValue):
            raise TypeError(f"Unsupported ID property value for {key!r}")
        self._id_props[key] = value

    def __delitem__(self, key):
        del self._id_props[key]

    def __contains__(self, key):
        return key in self._id_props

    def __iter__(self):
        return iter(self._id_props)

    def keys(self):
        return self._id_props.keys()

    def get(self, key, default=None):
        return self._id_props.get(key, default)

    def as_pointer(self):
        return self._pointer

    def update_tag(self):
        self._update_tags += 1


class FakeDataCollection:
    """Models BlendDataCollections (bpy.data.meshes, etc.)."""

    def __init__(self, factory=None):
        self._items = []
        self._factory = factory
        self.removed = []

    def _unique_name(self, base: str) -> str:
        existing = {item.name for item in self._items}
        if base not in existing:
            return base
        idx = 1
        while f"{base}.{idx:03d}" in existing:
            idx += 1
        return f"{base}.{idx:03d}"

    def new(self, *args, **kwargs):
        name_arg = kwargs.get("name")
        rest = list(args)
        if rest and isinstance(rest[0], str):
            if name_arg is None:
                name_arg = rest[0]
            rest = rest[1:]
        if name_arg is None:
            name_arg = "Data"
        unique = self._unique_name(str(name_arg))
        factory_kwargs = {k: v for k, v in kwargs.items() if k != "name"}
        if self._factory is not None:
            item = self._factory(unique, *rest, **factory_kwargs)
        else:
            item = FakeID(unique)
        item.name = unique
        self._items.append(item)
        return item

    def remove(self, item, *args, **kwargs):
        if item in self._items:
            self._items.remove(item)
        self.removed.append(item)

    def get(self, name):
        for item in self._items:
            if item.name == name:
                return item
        return None

    def keys(self):
        return [item.name for item in self._items]

    def __iter__(self):
        return iter(list(self._items))

    def __len__(self):
        return len(self._items)

    def __getitem__(self, idx):
        if isinstance(idx, str):
            found = self.get(idx)
            if found is None:
                raise KeyError(idx)
            return found
        return self._items[idx]


class _IndexableSeq:
    def __init__(self):
        self._items = []

    def __iter__(self):
        return iter(self._items)

    def __len__(self):
        return len(self._items)

    def __getitem__(self, idx):
        return self._items[idx]

    def append(self, value):
        self._items.append(value)


class FakeVertices(_IndexableSeq):
    def add(self, count):
        for _ in range(count):
            self._items.append(SimpleNamespace(co=(0.0, 0.0, 0.0)))

    def foreach_get(self, prop, buf):
        flat = []
        for v in self._items:
            flat.extend(getattr(v, prop))
        for i, val in enumerate(flat):
            buf[i] = val

    def foreach_set(self, prop, values):
        for i, v in enumerate(self._items):
            v.co = (float(values[3 * i]), float(values[3 * i + 1]), float(values[3 * i + 2]))


class FakeLoops(_IndexableSeq):
    def add(self, count):
        for _ in range(count):
            self._items.append(SimpleNamespace(vertex_index=0))

    def foreach_get(self, prop, buf):
        for i, loop in enumerate(self._items):
            buf[i] = getattr(loop, prop)

    def foreach_set(self, prop, values):
        for i, loop in enumerate(self._items):
            setattr(loop, prop, int(values[i]))


class FakePolygons(_IndexableSeq):
    def add(self, count):
        for _ in range(count):
            self._items.append(SimpleNamespace(loop_start=0, loop_total=0, material_index=0))

    def foreach_get(self, prop, buf):
        for i, poly in enumerate(self._items):
            buf[i] = getattr(poly, prop)

    def foreach_set(self, prop, values):
        for i, poly in enumerate(self._items):
            setattr(poly, prop, int(values[i]))


class FakeUVData:
    def __init__(self):
        self.values = []

    def foreach_get(self, prop, buf):
        for i, val in enumerate(self.values):
            buf[i] = val

    def foreach_set(self, prop, values):
        self.values = [float(v) for v in values]


class FakeUVLayer:
    def __init__(self, name):
        self.name = name
        self.uv = FakeUVData()


class FakeUVLayers(_IndexableSeq):
    def __init__(self):
        super().__init__()
        self.active = None

    def get(self, name):
        for layer in self._items:
            if layer.name == name:
                return layer
        return None

    def new(self, name="UVMap"):
        layer = FakeUVLayer(name)
        self._items.append(layer)
        if self.active is None:
            self.active = layer
        return layer

    def clear_items(self):
        self._items.clear()
        self.active = None


class FakeColorData:
    def __init__(self, initial):
        self.values = list(initial)

    def foreach_get(self, prop, buf):
        for i, val in enumerate(self.values):
            buf[i] = val

    def foreach_set(self, prop, values):
        self.values = [float(v) for v in values]


class FakeColorAttr:
    def __init__(self, name, data_type, domain, count):
        self.name = name
        self.data_type = data_type
        self.domain = domain
        comps = 4 if data_type in ("FLOAT_COLOR", "BYTE_COLOR") else 1
        self.data = FakeColorData([0.0] * (count * comps))


class FakeColorAttributes(_IndexableSeq):
    def __init__(self, mesh):
        super().__init__()
        self._mesh = mesh

    def get(self, name):
        for attr in self._items:
            if attr.name == name:
                return attr
        return None

    def new(self, name, type="FLOAT_COLOR", domain="POINT"):
        attr = FakeColorAttr(name, type, domain, max(len(self._mesh.vertices), len(self._mesh.loops)))
        self._items.append(attr)
        return attr


class FakeMeshMaterials:
    def __init__(self):
        self._items = []

    def append(self, mat):
        self._items.append(mat)

    def clear(self):
        self._items.clear()

    def __len__(self):
        return len(self._items)

    def __iter__(self):
        return iter(self._items)

    def __getitem__(self, idx):
        return self._items[idx]

    def __setitem__(self, idx, value):
        self._items[idx] = value


class FakeMesh(FakeID):
    def __init__(self, name):
        super().__init__(name)
        self.vertices = FakeVertices()
        self.loops = FakeLoops()
        self.polygons = FakePolygons()
        self.uv_layers = FakeUVLayers()
        self.materials = FakeMeshMaterials()
        self.color_attributes = FakeColorAttributes(self)
        self.shape_keys = None
        self.is_editmode = False
        self._corner_normals = []
        self._custom_normals_value = None

    @property
    def corner_normals(self):
        return [SimpleNamespace(vector=tuple(n)) for n in self._corner_normals]

    def normals_split_custom_set(self, normals):
        self._custom_normals_value = [tuple(float(c) for c in v) for v in normals]
        self._corner_normals = list(self._custom_normals_value)

    def clear_geometry(self):
        self.vertices = FakeVertices()
        self.loops = FakeLoops()
        self.polygons = FakePolygons()
        self.uv_layers.clear_items()
        self._corner_normals = []
        self._custom_normals_value = None

    def update(self, *args, **kwargs):
        while len(self._corner_normals) < len(self.loops):
            self._corner_normals.append((0.0, 0.0, 1.0))
        if len(self._corner_normals) > len(self.loops):
            self._corner_normals = self._corner_normals[: len(self.loops)]


class FakeNodeSocket:
    def __init__(self, name, default_value):
        self.name = name
        self.default_value = default_value
        self.links = []

    @property
    def is_linked(self):
        return bool(self.links)


class FakeNode:
    def __init__(self, node_type, name):
        self.type = node_type
        self.name = name
        self.inputs = {}
        self.outputs = {}
        if node_type == "BSDF_PRINCIPLED":
            self.inputs["Base Color"] = FakeNodeSocket("Base Color", [0.8, 0.8, 0.8, 1.0])
            self.inputs["Metallic"] = FakeNodeSocket("Metallic", 0.0)
            self.inputs["Roughness"] = FakeNodeSocket("Roughness", 0.5)
        elif node_type == "BACKGROUND":
            self.inputs["Color"] = FakeNodeSocket("Color", [0.05, 0.05, 0.05, 1.0])
            self.inputs["Strength"] = FakeNodeSocket("Strength", 1.0)
            self.outputs["Background"] = FakeNodeSocket("Background", None)
        elif node_type == "TEX_ENVIRONMENT":
            self.outputs["Color"] = FakeNodeSocket("Color", None)
            self.image = None
        for sock in list(self.inputs.values()) + list(self.outputs.values()):
            sock.node = self


class FakeNodeInputs(dict):
    pass


class FakeNodeList(list):
    def __init__(self, tree):
        super().__init__()
        self._tree = tree

    def new(self, type):
        node = FakeNode(type, f"{type}_{len(self)}")
        self.append(node)
        return node


class FakeNodeLinks:
    def __init__(self):
        self._links = []
        self._pairs = []

    def new(self, out_socket, in_socket):
        link = SimpleNamespace(from_socket=out_socket, to_socket=in_socket, from_node=out_socket.node)
        in_socket.links.append(link)
        self._links.append(link)
        self._pairs.append((link, in_socket))
        return link

    def remove(self, link):
        if link in self._links:
            self._links.remove(link)
        for existing, in_socket in list(self._pairs):
            if existing is link:
                self._pairs.remove((existing, in_socket))
                if link in in_socket.links:
                    in_socket.links.remove(link)


class FakeNodeTree:
    def __init__(self, kind):
        self.nodes = FakeNodeList(self)
        self.links = FakeNodeLinks()
        if kind == "MATERIAL":
            self.nodes.new(type="BSDF_PRINCIPLED")
        elif kind == "WORLD":
            bg = self.nodes.new(type="BACKGROUND")
            out = FakeNode("OUTPUT_WORLD", "World Output")
            self.nodes.append(out)


class FakeMaterial(FakeID):
    def __init__(self, name):
        super().__init__(name)
        self._use_nodes = False
        self.node_tree = None
        self.diffuse_color = (0.8, 0.8, 0.8, 1.0)
        self.metallic = 0.0
        self.roughness = 0.5

    @property
    def use_nodes(self):
        return self._use_nodes

    @use_nodes.setter
    def use_nodes(self, value):
        self._use_nodes = bool(value)
        if self._use_nodes and self.node_tree is None:
            self.node_tree = FakeNodeTree("MATERIAL")


class FakeWorld(FakeID):
    def __init__(self, name):
        super().__init__(name)
        self._use_nodes = False
        self.node_tree = None
        self.color = (0.05, 0.05, 0.05)

    @property
    def use_nodes(self):
        return self._use_nodes

    @use_nodes.setter
    def use_nodes(self, value):
        self._use_nodes = bool(value)
        if self._use_nodes and self.node_tree is None:
            self.node_tree = FakeNodeTree("WORLD")


class FakeMaterialSlot:
    def __init__(self, owner_obj, index):
        self._owner = owner_obj
        self.index = index
        self._link = "DATA"
        self._obj_material = None

    @property
    def link(self):
        return self._link

    @link.setter
    def link(self, value):
        if value != self._link and value == "OBJECT":
            # Blender preserves the current effective material when switching link mode.
            self._obj_material = self.material
        self._link = value

    @property
    def material(self):
        if self._link == "DATA":
            mats = getattr(self._owner.data, "materials", None)
            if mats is not None and self.index < len(mats):
                return mats[self.index]
            return None
        return self._obj_material

    @material.setter
    def material(self, value):
        if self._link == "DATA":
            mats = getattr(self._owner.data, "materials", None)
            if mats is not None and self.index < len(mats):
                mats[self.index] = value
        else:
            self._obj_material = value


class FakeModifier:
    def __init__(self, name, mod_type):
        self.name = name
        self.type = mod_type
        self.show_viewport = True
        self.show_render = True
        self.show_in_editmode = False
        self.show_on_cage = False
        self.is_active = False
        self.levels = 1
        self.ratio = 1.0
        self.bl_rna = SimpleNamespace(properties={"levels": SimpleNamespace(type="INT")})


class FakeModifiers(list):
    def new(self, name, type):
        mod = FakeModifier(name, type)
        self.append(mod)
        return mod

    def remove(self, mod):
        if mod in self:
            super().remove(mod)

    def move(self, src, dst):
        item = self.pop(src)
        self.insert(dst, item)


class FakeObject(FakeID):
    def __init__(self, name, data=None, obj_type="MESH"):
        super().__init__(name)
        self.data = data
        self.type = obj_type
        self.matrix_world = FakeMatrix.identity()
        self.modifiers = FakeModifiers()
        self.material_slots = []
        if data is not None and hasattr(data, "materials"):
            for i in range(len(data.materials)):
                self.material_slots.append(FakeMaterialSlot(self, i))


def add_mesh_material_slot(obj, material):
    obj.data.materials.append(material)
    obj.material_slots.append(FakeMaterialSlot(obj, len(obj.data.materials) - 1))


class FakeText(FakeID):
    def __init__(self, name):
        super().__init__(name)
        self._content = ""
        self.use_fake_user = False

    def clear(self):
        self._content = ""

    def write(self, text):
        self._content += str(text)

    def as_string(self):
        return self._content


class FakeCollectionBlock(FakeID):
    pass


class FakeScene(FakeID):
    def __init__(self, name="Scene"):
        super().__init__(name)
        self.world = None
        self.camera = None
        self.frame_current = 1
        self.render = SimpleNamespace(
            resolution_x=1920,
            resolution_y=1080,
            resolution_percentage=100,
            pixel_aspect_x=1.0,
            pixel_aspect_y=1.0,
        )
        self.collection = SimpleNamespace(objects=FakeCollectionBlock("SceneObjects"))
        # link() for collection objects:
        self.collection.objects = SimpleNamespace(linked=[], link=lambda obj: self.collection.objects.linked.append(obj))

    def frame_set(self, frame):
        self.frame_current = int(frame)


class FakeImage(FakeID):
    def __init__(self, name):
        super().__init__(name)
        self.size = (2, 2)
        self.channels = 4
        self.pixels = SimpleNamespace(foreach_get=lambda buf: [buf.__setitem__(i, 0.25) for i in range(16)])
        self.packed_file = SimpleNamespace(data=b"PACKED_BYTES")
        self.colorspace_settings = SimpleNamespace(name="sRGB")
        self.file_format = "PNG"


def make_bpy():
    bpy = ModuleType("bpy")
    types_ns = SimpleNamespace(
        ID=FakeID,
        Scene=FakeScene,
        Object=FakeObject,
        Mesh=FakeMesh,
        Material=FakeMaterial,
        Light=FakeMesh,
        World=FakeWorld,
        Camera=FakeMesh,
        Curve=FakeMesh,
        NodeTree=FakeNodeTree,
        Collection=FakeCollectionBlock,
        Image=FakeImage,
        Armature=FakeMesh,
        Text=FakeText,
    )

    def reset_data():
        data = SimpleNamespace()
        data.scenes = FakeDataCollection(lambda name, *a, **kw: FakeScene(name))
        data.materials = FakeDataCollection(lambda name, *a, **kw: FakeMaterial(name))
        data.meshes = FakeDataCollection(lambda name, *a, **kw: FakeMesh(name))
        data.objects = FakeDataCollection(
            lambda name, *a, **kw: FakeObject(
                name,
                data=kw.get("object_data") or (a[0] if a else None),
                obj_type=kw.get("obj_type", "MESH"),
            )
        )
        data.lights = FakeDataCollection(lambda name, *a, **kw: FakeMesh(name))
        data.worlds = FakeDataCollection(lambda name, *a, **kw: FakeWorld(name))
        data.cameras = FakeDataCollection(lambda name, *a, **kw: FakeMesh(name))
        data.curves = FakeDataCollection(lambda name, *a, **kw: FakeMesh(name))
        data.node_groups = FakeDataCollection(lambda name, *a, **kw: FakeID(name))
        data.armatures = FakeDataCollection(lambda name, *a, **kw: FakeMesh(name))
        data.images = FakeDataCollection(lambda name, *a, **kw: FakeImage(name))
        data.images.load = lambda path, check_existing=True: data.images.new(Path(str(path)).name)
        data.texts = FakeDataCollection(lambda name, *a, **kw: FakeText(name))
        data.collections = FakeDataCollection(lambda name, *a, **kw: FakeCollectionBlock(name))
        bpy.data = data
        return data

    bpy.types = types_ns
    bpy.context = SimpleNamespace(
        scene=None,
        window_manager=SimpleNamespace(windows=[]),
        area=None,
        evaluated_depsgraph_get=lambda: None,
    )
    reset_data()
    bpy.reset_data = reset_data
    return bpy


def make_mathutils():
    mathutils = ModuleType("mathutils")
    mathutils.Matrix = FakeMatrix
    return mathutils


def load_addon_modules(bpy_mod, mathutils_mod, transport_mod=None, extractor_mod=None):
    """Load uuid_registry, writer, view_state without executing heavy __init__.py."""

    if transport_mod is None:
        transport_mod = ModuleType(f"{PKG_NAME}.transport")
        transport_mod.IncomingSharedMemoryCache = type("IncomingSharedMemoryCache", (), {})
        transport_mod.open_existing_readonly_shm = lambda *a, **kw: (_ for _ in ()).throw(OSError("no shm"))
    if extractor_mod is None:
        extractor_mod = ModuleType(f"{PKG_NAME}.extractor")
        extractor_mod.collect_camera_dof = lambda cam: {
            "use_dof": False,
            "focus_distance": 10.0,
            "aperture_fstop": 2.8,
            "aperture_blades": 7,
            "aperture_rotation": 0.0,
            "aperture_ratio": 1.0,
        }

    saved = {}
    pkg_mod = sys.modules.get(PKG_NAME)
    if pkg_mod is None:
        pkg_mod = ModuleType(PKG_NAME)
        pkg_mod.__path__ = [str(PKG_DIR)]
        pkg_mod.__package__ = PKG_NAME
        sys.modules[PKG_NAME] = pkg_mod

    overrides = {
        "bpy": bpy_mod,
        "mathutils": mathutils_mod,
        f"{PKG_NAME}.transport": transport_mod,
        f"{PKG_NAME}.extractor": extractor_mod,
    }
    for key, value in overrides.items():
        saved[key] = sys.modules.get(key)
        sys.modules[key] = value

    modules = {}
    try:
        for sub in ("uuid_registry", "writer", "view_state"):
            full_name = f"{PKG_NAME}.{sub}"
            spec = importlib.util.spec_from_file_location(full_name, PKG_DIR / f"{sub}.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[full_name] = mod
            spec.loader.exec_module(mod)
            modules[sub] = mod
    finally:
        for key, value in saved.items():
            if key in ("bpy", "mathutils"):
                # Keep mocks importable during tests (view_state imports mathutils lazily).
                sys.modules[key] = overrides[key]
            elif value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value
    # Keep submodules (and package) registered so relative lookups & identity work.
    modules["_bpy"] = bpy_mod
    modules["_mathutils"] = mathutils_mod
    return modules
