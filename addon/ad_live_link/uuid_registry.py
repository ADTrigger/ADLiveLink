"""Persistent UUIDs for Blender datablocks used by the bridge protocol."""

from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID, uuid4

import bpy

UUID_PROPERTY = "_live_link_uuid"
_VALID_UUID_STRINGS: set[str] = set()


def _valid_uuid(value) -> bool:
    if not isinstance(value, str):
        return False
    if value in _VALID_UUID_STRINGS:
        return True
    try:
        UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    if len(_VALID_UUID_STRINGS) > 100000:
        _VALID_UUID_STRINGS.clear()
    _VALID_UUID_STRINGS.add(value)
    return True


def ensure_uuid(data_block) -> str:
    value = data_block.get(UUID_PROPERTY)
    if not _valid_uuid(value):
        value = str(uuid4())
        data_block[UUID_PROPERTY] = value
        _VALID_UUID_STRINGS.add(value)
    return value


def _all_data_blocks() -> Iterable:
    collections = (
        bpy.data.scenes,
        bpy.data.objects,
        bpy.data.meshes,
        bpy.data.materials,
        bpy.data.lights,
        bpy.data.worlds,
        bpy.data.cameras,
        bpy.data.curves,
        bpy.data.node_groups,
        bpy.data.armatures,
        bpy.data.images,
        getattr(bpy.data, "texts", ()),
        getattr(bpy.data, "collections", ()),
    )
    for collection in collections:
        yield from collection


def ensure_all_uuids_and_owners() -> tuple[dict[str, int], dict[str, object]]:
    """Single-pass UUID assignment, deduplication, owner-pointer map, and UUID->ID index."""

    owners: dict[str, int] = {}
    uuid_index: dict[str, object] = {}
    for data_block in _all_data_blocks():
        value = ensure_uuid(data_block)
        if value in owners:
            value = str(uuid4())
            data_block[UUID_PROPERTY] = value
            _VALID_UUID_STRINGS.add(value)
        owners[value] = data_block.as_pointer()
        uuid_index[value] = data_block
    return owners, uuid_index


def ensure_all_uuids() -> None:
    """Assign UUIDs and repair duplicates after loading or duplicating data."""

    seen = set()
    for data_block in _all_data_blocks():
        value = ensure_uuid(data_block)
        if value in seen:
            data_block[UUID_PROPERTY] = str(uuid4())
        seen.add(data_block[UUID_PROPERTY])


def build_uuid_owners() -> dict[str, int]:
    owners = {}
    for data_block in _all_data_blocks():
        owners[ensure_uuid(data_block)] = data_block.as_pointer()
    return owners


def ensure_unique_uuid(data_block, owners: dict[str, int]) -> str:
    """Give a newly duplicated datablock a UUID distinct from its original."""

    value = ensure_uuid(data_block)
    pointer = data_block.as_pointer()
    owner = owners.get(value)
    if owner is not None and owner != pointer:
        value = str(uuid4())
        data_block[UUID_PROPERTY] = value
    owners[value] = pointer
    return value


def data_block_kind(data_block) -> str:
    if isinstance(data_block, bpy.types.Scene):
        return "SCENE"
    if isinstance(data_block, bpy.types.Object):
        return "OBJECT"
    if isinstance(data_block, bpy.types.Mesh):
        return "MESH"
    if isinstance(data_block, bpy.types.Material):
        return "MATERIAL"
    if isinstance(data_block, bpy.types.Light):
        return "LIGHT"
    if isinstance(data_block, bpy.types.World):
        return "WORLD"
    if isinstance(data_block, bpy.types.Camera):
        return "CAMERA"
    if isinstance(data_block, bpy.types.Curve):
        return "CURVE"
    if isinstance(data_block, bpy.types.NodeTree):
        return "NODE_TREE"
    if isinstance(data_block, bpy.types.Collection):
        return "COLLECTION"
    text_type = getattr(bpy.types, "Text", None)
    if text_type is not None and isinstance(data_block, text_type):
        return "TEXT"
    if isinstance(data_block, bpy.types.Image):
        return "IMAGE"
    if isinstance(data_block, bpy.types.Armature):
        return "ARMATURE"
    return type(data_block).__name__.upper()
