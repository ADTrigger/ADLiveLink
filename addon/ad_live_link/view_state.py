"""Camera and viewport state extraction for the external viewer."""

from __future__ import annotations

import math

import bpy


def _matrix_values(matrix) -> list[float]:
    return [float(value) for row in matrix for value in row]


def _matrix_signature(matrix) -> tuple[float, ...]:
    return tuple(float(value) for row in matrix for value in row)


def _perspective_fov(lens: float, sensor_width: float) -> float:
    return math.degrees(2.0 * math.atan(sensor_width / (2.0 * lens)))


def _camera_signature(camera_object, source: str) -> tuple:
    camera = camera_object.data
    return (
        source,
        camera.type,
        _matrix_signature(camera_object.matrix_world),
        float(camera.lens),
        float(camera.sensor_width),
        float(camera.ortho_scale) if camera.type == "ORTHO" else 0.0,
        float(camera.clip_start),
        float(camera.clip_end),
    )


def _camera_state(camera_object, source: str, scene) -> dict:
    camera = camera_object.data
    sensor_width = float(camera.sensor_width)
    lens = float(camera.lens)
    frame = camera.view_frame(scene=scene)
    depth = abs(float(frame[0].z))
    half_width = max(abs(float(corner.x)) for corner in frame)
    fov_degrees = math.degrees(2.0 * math.atan(half_width / depth)) if depth else _perspective_fov(lens, sensor_width)
    return {
        "event": "VIEW_UPDATE",
        "source": source,
        "projection": "ORTHO" if camera.type == "ORTHO" else "PERSP",
        "matrix_world": _matrix_values(camera_object.matrix_world),
        "fov_degrees": fov_degrees if camera.type != "ORTHO" else 0.0,
        "lens_mm": lens,
        "sensor_width_mm": sensor_width,
        "ortho_scale": float(camera.ortho_scale) if camera.type == "ORTHO" else 0.0,
        "clip_start": float(camera.clip_start),
        "clip_end": float(camera.clip_end),
    }


def collect_view_state_if_changed(scene, last_signature: tuple | None = None) -> tuple[tuple | None, dict | None]:
    """Short-circuit before matrix inversion and dict allocation when the view has not changed."""

    if scene is None:
        return None, None
    window_manager = getattr(bpy.context, "window_manager", None)
    if window_manager is None:
        return None, None

    best_space = None
    best_region_3d = None
    best_area_size = -1
    ctx_area = getattr(bpy.context, "area", None)
    if ctx_area is not None and ctx_area.type == "VIEW_3D":
        space = ctx_area.spaces.active
        region_3d = getattr(space, "region_3d", None) if space is not None else None
        if space is not None and region_3d is not None:
            best_space = space
            best_region_3d = region_3d

    if best_space is None:
        for window in window_manager.windows:
            screen = getattr(window, "screen", None)
            if screen is None:
                continue
            for area in screen.areas:
                if area.type != "VIEW_3D":
                    continue
                space = area.spaces.active
                if space is None:
                    continue
                region_3d = getattr(space, "region_3d", None)
                if region_3d is None:
                    continue
                area_size = int(area.width) * int(area.height)
                if area_size > best_area_size:
                    best_area_size = area_size
                    best_space = space
                    best_region_3d = region_3d

    if best_space is not None and best_region_3d is not None:
        space = best_space
        region_3d = best_region_3d
        if region_3d.view_perspective == "CAMERA" and scene.camera is not None:
            signature = _camera_signature(scene.camera, "VIEWPORT_CAMERA")
            if signature == last_signature:
                return signature, None
            return signature, _camera_state(scene.camera, "VIEWPORT_CAMERA", scene)

        view_matrix = region_3d.view_matrix
        lens = float(space.lens)
        perspective = region_3d.view_perspective
        ortho_scale = float(region_3d.view_distance) if perspective == "ORTHO" else 0.0
        clip_start = float(space.clip_start)
        clip_end = float(space.clip_end)
        signature = (
            "VIEWPORT",
            perspective,
            _matrix_signature(view_matrix),
            lens,
            ortho_scale,
            clip_start,
            clip_end,
        )
        if signature == last_signature:
            return signature, None

        try:
            matrix_world = view_matrix.inverted()
        except ValueError:
            matrix_world = None
        if matrix_world is not None:
            sensor_width = 32.0
            state = {
                "event": "VIEW_UPDATE",
                "source": "VIEWPORT",
                "projection": "ORTHO" if perspective == "ORTHO" else "PERSP",
                "matrix_world": _matrix_values(matrix_world),
                "fov_degrees": _perspective_fov(lens, sensor_width),
                "lens_mm": lens,
                "sensor_width_mm": sensor_width,
                "ortho_scale": ortho_scale,
                "clip_start": clip_start,
                "clip_end": clip_end,
            }
            return signature, state

    if scene.camera is not None:
        signature = _camera_signature(scene.camera, "CAMERA")
        if signature == last_signature:
            return signature, None
        return signature, _camera_state(scene.camera, "CAMERA", scene)
    return None, None


def collect_view_state(scene) -> dict | None:
    """Prefer the visible 3D viewport and fall back to the active scene camera."""

    _signature, state = collect_view_state_if_changed(scene, None)
    return state
