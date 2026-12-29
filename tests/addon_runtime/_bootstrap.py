"""Offline test bootstrap: mock ``bpy`` and load addon modules without Blender registration."""

from __future__ import annotations

from array import array
from pathlib import Path
import sys
import types
import uuid

PKG_NAME = "_adll_addon_under_test"
ADDON_DIR = Path(__file__).resolve().parents[2] / "addon" / "ad_live_link"


class FakeTimers:
    def __init__(self):
        self.registered = set()

    def register(self, fn, first_interval=None, persistent=False):
        self.registered.add(fn)

    def unregister(self, fn):
        self.registered.discard(fn)

    def is_registered(self, fn):
        return fn in self.registered


class _BpyTypes(types.ModuleType):
    def __init__(self, name):
        super().__init__(name)
        self._classes = {}

    def __getattr__(self, item):
        if item.startswith("__"):
            raise AttributeError(item)
        if item not in self._classes:
            cls = type(item, (), {})
            self._classes[item] = cls
            super().__setattr__(item, cls)
        return self._classes[item]


class _BpyProps(types.ModuleType):
    def __init__(self, name):
        super().__init__(name)

    def __getattr__(self, item):
        if item.endswith("Property"):
            return lambda *a, **k: None
        raise AttributeError(item)


def _install_bpy() -> types.ModuleType:
    bpy = types.ModuleType("bpy")
    types_mod = _BpyTypes("bpy.types")
    props_mod = _BpyProps("bpy.props")

    draw_calls = []
    removed_draw = []

    class SpaceView3D:
        @staticmethod
        def draw_handler_add(fn, args, draw_type, region_type):
            handle = object()
            draw_calls.append((handle, fn, draw_type, region_type))
            return handle

        @staticmethod
        def draw_handler_remove(handle, draw_type):
            removed_draw.append((handle, draw_type))

    types_mod.SpaceView3D = SpaceView3D
    types_mod.WindowManager = type("WindowManager", (), {})
    for extra in ("Operator", "Panel", "AddonPreferences", "ID", "Scene", "Collection",
                  "Material", "Image", "ShaderNodeTree", "GeometryNodeTree", "World",
                  "Light", "Armature", "Camera", "Lattice", "Mesh", "Curve", "MetaBall", "Object"):
        setattr(types_mod, extra, type(extra, (), {}))

    handlers = types.ModuleType("bpy.app.handlers")
    handlers.persistent = lambda fn: fn
    for hname in ("depsgraph_update_post", "frame_change_post", "load_post", "save_post",
                  "undo_pre", "undo_post", "redo_pre", "redo_post"):
        setattr(handlers, hname, [])

    timers = FakeTimers()
    app = types.ModuleType("bpy.app")
    app.handlers = handlers
    app.timers = timers

    bpy.types = types_mod
    bpy.props = props_mod
    bpy.app = app
    bpy.context = types.SimpleNamespace(
        scene=None, mode="OBJECT", view_layer=None, preferences=None,
        active_object=None, selected_objects=[], evaluated_depsgraph_get=lambda: None,
    )
    bpy.data = types.SimpleNamespace(
        materials=[], images=[], lights=[], armatures=[], objects=[], filepath="",
    )

    sys.modules["bpy"] = bpy
    sys.modules["bpy.types"] = types_mod
    sys.modules["bpy.props"] = props_mod
    sys.modules["bpy.app"] = app
    sys.modules["bpy.app.handlers"] = handlers
    return bpy


bpy = sys.modules.get("bpy")
if not isinstance(bpy, types.ModuleType) or not hasattr(getattr(bpy, "app", None), "timers"):
    bpy = _install_bpy()

# Synthetic package pointing at addon/ad_live_link without running its __init__.py.
pkg = sys.modules.get(PKG_NAME)
if pkg is None:
    pkg = types.ModuleType(PKG_NAME)
    pkg.__path__ = [str(ADDON_DIR)]
    pkg.__package__ = PKG_NAME
    sys.modules[PKG_NAME] = pkg


def _set_id_prop(db, key, value):
    try:
        db[key] = value
    except Exception:
        setattr(db, key, value)


def _get_id_prop(db, key):
    if hasattr(db, "get"):
        try:
            return db.get(key)
        except Exception:
            pass
    return getattr(db, key, None)


_uuid_mod = types.ModuleType(f"{PKG_NAME}.uuid_registry")
_uuid_mod.UUID_PROPERTY = "_live_link_uuid"


def _ensure_uuid(db):
    if db is None:
        return ""
    existing = _get_id_prop(db, "_live_link_uuid")
    if not existing:
        existing = str(uuid.uuid4())
        _set_id_prop(db, "_live_link_uuid", existing)
    return str(existing)


_uuid_mod.ensure_uuid = _ensure_uuid


def _ensure_unique_uuid(db, owners):
    val = _ensure_uuid(db)
    if owners is not None:
        owners[val] = db.as_pointer() if hasattr(db, "as_pointer") else 0
    return val


_uuid_mod.ensure_unique_uuid = _ensure_unique_uuid
_uuid_mod.ensure_all_uuids_and_owners = lambda: ({}, {})
_uuid_mod.data_block_kind = lambda db: type(db).__name__
sys.modules[f"{PKG_NAME}.uuid_registry"] = _uuid_mod


class _DefaultStubModule(types.ModuleType):
    def __init__(self, name, defaults=None):
        super().__init__(name)
        self._defaults = defaults or {}

    def __getattr__(self, item):
        if item.startswith("__"):
            raise AttributeError(item)
        if item in self._defaults:
            return self._defaults[item]
        return lambda *a, **k: (False, "stubbed", None, "")


sys.modules[f"{PKG_NAME}.writer"] = _DefaultStubModule(
    f"{PKG_NAME}.writer",
    defaults={"materialize_payload": lambda *a, **k: False},
)
sys.modules[f"{PKG_NAME}.view_state"] = _DefaultStubModule(
    f"{PKG_NAME}.view_state",
    defaults={
        "apply_view_state_write": lambda *a, **k: (False, "stubbed", None, ""),
        "collect_view_state_if_changed": lambda *a, **k: (None, None),
    },
)


def load_module(short_name: str):
    import importlib

    return importlib.import_module(f"{PKG_NAME}.{short_name}")


class PropBag:
    def __init__(self, **kwargs):
        self._props = dict(kwargs)

    def __getitem__(self, key):
        return self._props[key]

    def __setitem__(self, key, value):
        self._props[key] = value

    def __delitem__(self, key):
        del self._props[key]

    def get(self, key, default=None):
        return self._props.get(key, default)

    def __contains__(self, key):
        return key in self._props


class FakeCollection(list):
    def get(self, name):
        for item in self:
            if getattr(item, "name", None) == name:
                return item
        return None


class FakeID(PropBag):
    _next_ptr = 1000

    def __init__(self, name="ID", **extra):
        super().__init__()
        self.name = name
        FakeID._next_ptr += 1
        self._ptr = FakeID._next_ptr
        for key, value in extra.items():
            setattr(self, key, value)

    def as_pointer(self):
        return self._ptr


class FakeDataBuffer:
    """Mock foreach_get target buffer (e.g. UV loop data)."""

    def __init__(self, values, prop_name="uv"):
        self.values = list(values)
        self.prop_name = prop_name

    def __len__(self):
        return len(self.values)

    def foreach_get(self, prop, out):
        assert prop == self.prop_name, f"unexpected foreach_get prop: {prop}"
        for idx, value in enumerate(self.values):
            out[idx] = value
