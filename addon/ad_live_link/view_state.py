"""Camera and viewport state extraction for the external viewer."""

from __future__ import annotations

import math

import bpy

from .extractor import collect_camera_dof
from .uuid_registry import UUID_PROPERTY


def _matrix_values(matrix) -> list[float]:
    return [float(value) for row in matrix for value in row]


def _matrix_signature(matrix) -> tuple[float, ...]:
    return tuple(float(value) for row in matrix for value in row)


def _perspective_fov(lens: float, sensor_width: float) -> float:
    return math.degrees(2.0 * math.atan(sensor_width / (2.0 * lens)))


def _space_lens_and_sensor(space) -> tuple[float, float]:
    """Return viewport lens/sensor width with Blender defaults (50mm / 36mm)."""

    try:
        lens = float(getattr(space, "lens", 50.0) or 50.0)
    except (TypeError, ValueError):
        lens = 50.0
    if lens <= 0.0:
        lens = 50.0
    try:
        sensor_size = float(getattr(space, "sensor_width", 36.0) or 36.0)
    except (TypeError, ValueError):
        sensor_size = 36.0
    if sensor_size <= 0.0:
        sensor_size = 36.0
    return lens, sensor_size


def _free_view_fov_degrees(space, lens: float, sensor_width: float, window_matrix) -> float:
    """Horizontal FOV of a free viewport, respecting sensor_fit when aspect is known.

    ``fov_degrees`` in the VIEW_UPDATE payload is a horizontal FOV (see
    ``_camera_state``). Blender's ``sensor_fit`` chooses which axis the sensor
    width maps to; when no reliable aspect ratio is available we fall back to
    the horizontal approximation.
    """

    aspect = None
    if _is_valid_projection_matrix(window_matrix):
        try:
            m00 = abs(float(window_matrix[0][0]))
            m11 = abs(float(window_matrix[1][1]))
            if m00 > 1e-12 and m11 > 0.0:
                aspect = m11 / m00
        except (IndexError, TypeError, ValueError):
            aspect = None
    sensor_fit = str(getattr(space, "sensor_fit", "AUTO") or "AUTO").upper()
    if aspect is not None and aspect > 0.0:
        sensor_height = float(getattr(space, "sensor_height", 24.0) or 24.0)
        if sensor_fit == "VERTICAL":
            return _perspective_fov(lens, sensor_height * aspect)
        if sensor_fit == "AUTO" and aspect < 1.0:
            return _perspective_fov(lens, sensor_height * aspect)
    return _perspective_fov(lens, sensor_width)


def _is_valid_projection_matrix(matrix) -> bool:
    if matrix is None:
        return False
    try:
        return abs(float(matrix[0][0])) > 1e-6 and abs(float(matrix[1][1])) > 1e-6
    except (IndexError, TypeError, ValueError):
        return False


def _calc_scene_camera_projection(camera_object, scene):
    try:
        depsgraph = bpy.context.evaluated_depsgraph_get()
        if depsgraph is None:
            return None
        eval_cam = camera_object.evaluated_get(depsgraph)
        render = getattr(scene, "render", None)
        if render is not None:
            scale = float(getattr(render, "resolution_percentage", 100)) / 100.0
            x = max(1, int(round(float(render.resolution_x) * scale)))
            y = max(1, int(round(float(render.resolution_y) * scale)))
            scale_x = float(getattr(render, "pixel_aspect_x", 1.0))
            scale_y = float(getattr(render, "pixel_aspect_y", 1.0))
        else:
            x, y, scale_x, scale_y = 1920, 1080, 1.0, 1.0
        proj = eval_cam.calc_matrix_camera(depsgraph, x=x, y=y, scale_x=scale_x, scale_y=scale_y)
        return proj if _is_valid_projection_matrix(proj) else None
    except Exception:
        return None


def _camera_signature(camera_object, source: str, scene=None, window_matrix=None) -> tuple:
    camera = camera_object.data
    render = getattr(scene, "render", None) if scene is not None else None
    render_sig = (
        int(render.resolution_x),
        int(render.resolution_y),
        int(render.resolution_percentage),
        float(render.pixel_aspect_x),
        float(render.pixel_aspect_y),
    ) if render is not None else None
    proj_sig = _matrix_signature(window_matrix) if _is_valid_projection_matrix(window_matrix) else None
    dof = collect_camera_dof(camera_object)
    dof_sig = (
        dof["use_dof"],
        round(dof["focus_distance"], 5),
        dof["aperture_fstop"],
        dof["aperture_blades"],
        dof["aperture_rotation"],
        dof["aperture_ratio"],
    )
    return (
        source,
        camera.type,
        _matrix_signature(camera_object.matrix_world),
        float(camera.lens),
        float(camera.sensor_width),
        float(camera.sensor_height),
        str(getattr(camera, "sensor_fit", "AUTO")),
        float(getattr(camera, "shift_x", 0.0)),
        float(getattr(camera, "shift_y", 0.0)),
        float(camera.ortho_scale) if camera.type == "ORTHO" else 0.0,
        float(camera.clip_start),
        float(camera.clip_end),
        dof_sig,
        render_sig,
        proj_sig,
    )


def _camera_state(camera_object, source: str, scene, window_matrix=None) -> dict:
    camera = camera_object.data
    sensor_width = float(camera.sensor_width)
    lens = float(camera.lens)
    frame = camera.view_frame(scene=scene)
    depth = abs(float(frame[0].z))
    xs = [float(corner.x) for corner in frame]
    half_width = 0.5 * (max(xs) - min(xs))
    fov_degrees = math.degrees(2.0 * math.atan(half_width / depth)) if depth > 1e-6 else _perspective_fov(lens, sensor_width)
    proj_matrix = window_matrix if _is_valid_projection_matrix(window_matrix) else _calc_scene_camera_projection(camera_object, scene)
    state = {
        "event": "VIEW_UPDATE",
        "source": source,
        "projection": "ORTHO" if camera.type == "ORTHO" else "PERSP",
        "matrix_world": _matrix_values(camera_object.matrix_world),
        "fov_degrees": fov_degrees if camera.type != "ORTHO" else 0.0,
        "lens_mm": lens,
        "sensor_width_mm": sensor_width,
        "sensor_height_mm": float(getattr(camera, "sensor_height", 24.0)),
        "sensor_fit": str(getattr(camera, "sensor_fit", "AUTO") or "AUTO"),
        "shift_x": float(getattr(camera, "shift_x", 0.0)),
        "shift_y": float(getattr(camera, "shift_y", 0.0)),
        "ortho_scale": float(camera.ortho_scale) if camera.type == "ORTHO" else 0.0,
        "clip_start": float(camera.clip_start),
        "clip_end": float(camera.clip_end),
        "dof": collect_camera_dof(camera_object),
    }
    if _is_valid_projection_matrix(proj_matrix):
        state["projection_matrix"] = _matrix_values(proj_matrix)
    return state


def apply_view_state_write(command: dict, scene) -> tuple[bool, str, object | None, str]:
    """Apply WRITE_VIEW_STATE: drive Blender's native 3D viewport from an external camera.

    This lets the external viewer control Blender (the reverse of the VIEW_UPDATE
    stream). The viewport's ``region_3d`` is updated natively: in camera view the
    active scene camera object is transformed so that the viewport shows exactly
    the requested pose; in free view the viewport matrix is set directly.

    Accepted fields:
      - ``matrix_world``: 16-float row-major camera world matrix (required).
      - ``set_camera_view``: when true and a scene camera exists, switch the
        viewport(s) to camera view (``view_perspective == "CAMERA"``) so the
        result is visible no matter what view mode the user was in.
      - ``update_camera_data``: also apply lens/clip/ortho when in camera view.
      - ``lens_mm``, ``sensor_width_mm``, ``ortho_scale``, ``clip_start``,
        ``clip_end``, ``projection`` ("PERSP"/"ORTHO").
    """

    matrix_values = command.get("matrix_world")
    if not isinstance(matrix_values, (list, tuple)) or len(matrix_values) != 16:
        return False, "matrix_world must be a 16-element float array", None, ""
    try:
        from mathutils import Matrix

        matrix_world = Matrix(
            (
                [float(value) for value in matrix_values[0:4]],
                [float(value) for value in matrix_values[4:8]],
                [float(value) for value in matrix_values[8:12]],
                [float(value) for value in matrix_values[12:16]],
            )
        )
    except (TypeError, ValueError) as exc:
        return False, f"Invalid matrix_world: {exc}", None, ""

    scene = scene or getattr(bpy.context, "scene", None)
    if scene is None:
        return False, "No active scene", None, ""

    window_manager = getattr(bpy.context, "window_manager", None)
    region_3ds = []
    if window_manager is not None:
        for window in window_manager.windows:
            screen = getattr(window, "screen", None)
            if screen is None:
                continue
            for area in screen.areas:
                if area.type != "VIEW_3D":
                    continue
                space = area.spaces.active
                region_3d = getattr(space, "region_3d", None) if space is not None else None
                if region_3d is not None and space is not None:
                    region_3ds.append((space, region_3d))

    set_camera_view = bool(command.get("set_camera_view", True))
    update_camera_data = bool(command.get("update_camera_data", True))
    camera_object = scene.camera
    touched = None
    touched_uuid = ""

    # Path A: a scene camera exists and we're in (or switching to) camera view.
    in_camera_view = any(r3d.view_perspective == "CAMERA" for _space, r3d in region_3ds)
    use_camera_object = camera_object is not None and (
        set_camera_view or not region_3ds or in_camera_view
    )

    if use_camera_object:
        camera_object.matrix_world = matrix_world
        camera = camera_object.data
        if update_camera_data:
            projection = str(command.get("projection") or "").upper()
            if projection in {"PERSP", "ORTHO"}:
                camera.type = projection
            if command.get("lens_mm") is not None:
                camera.lens = float(command["lens_mm"])
            if command.get("sensor_width_mm") is not None:
                camera.sensor_width = float(command["sensor_width_mm"])
            if command.get("ortho_scale") is not None and float(command["ortho_scale"]) > 0.0:
                camera.ortho_scale = float(command["ortho_scale"])
            if command.get("clip_start") is not None:
                camera.clip_start = float(command["clip_start"])
            if command.get("clip_end") is not None:
                camera.clip_end = float(command["clip_end"])
        if set_camera_view:
            for _space, region_3d in region_3ds:
                if region_3d.view_perspective != "CAMERA":
                    region_3d.view_perspective = "CAMERA"
        camera.update_tag()
        camera_object.update_tag()
        touched = camera_object
        try:
            touched_uuid = camera_object.get(UUID_PROPERTY) or ""
        except (AttributeError, TypeError):
            touched_uuid = ""
        # With or without viewports, the scene camera pose/data was applied above.
        return True, "", touched, touched_uuid

    # Path B: no usable camera object — set the free-view region matrix directly.
    if not region_3ds:
        return False, "No 3D viewport and no scene camera to control", None, ""

    try:
        view_matrix = matrix_world.inverted()
    except ValueError as exc:
        return False, f"Cannot invert camera matrix: {exc}", touched, touched_uuid

    for space, region_3d in region_3ds:
        region_3d.view_matrix = view_matrix
        if update_camera_data:
            if command.get("lens_mm") is not None:
                space.lens = float(command["lens_mm"])
            if command.get("clip_start") is not None:
                space.clip_start = float(command["clip_start"])
            if command.get("clip_end") is not None:
                space.clip_end = float(command["clip_end"])
            projection = str(command.get("projection") or "").upper()
            if command.get("ortho_scale") is not None and float(command["ortho_scale"]) > 0.0:
                # Free view has no ortho_scale field; Blender computes
                # ortho_scale = view_distance * sensor_width / lens for free view.
                try:
                    cur_lens, sensor_size = _space_lens_and_sensor(space)
                    region_3d.view_distance = abs(float(command["ortho_scale"])) * cur_lens / sensor_size
                except (AttributeError, TypeError, ValueError):
                    pass
            if projection == "ORTHO" and region_3d.view_perspective != "ORTHO":
                if region_3d.view_perspective == "PERSP":
                    region_3d.view_perspective = "ORTHO"
            elif projection == "PERSP" and region_3d.view_perspective == "ORTHO":
                region_3d.view_perspective = "PERSP"
    return True, "", touched, touched_uuid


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
        window_matrix = getattr(region_3d, "window_matrix", None)
        if region_3d.view_perspective == "CAMERA" and scene.camera is not None:
            signature = _camera_signature(scene.camera, "VIEWPORT_CAMERA", scene=scene, window_matrix=window_matrix)
            if signature == last_signature:
                return signature, None
            return signature, _camera_state(scene.camera, "VIEWPORT_CAMERA", scene, window_matrix=window_matrix)

        view_matrix = region_3d.view_matrix
        lens = float(space.lens)
        perspective = region_3d.view_perspective
        _, sensor_size = _space_lens_and_sensor(space)
        if perspective == "ORTHO":
            # Matches BKE_camera_params_from_view3d: ortho_scale = dist * sensor_size / lens.
            ortho_scale = max(0.0, float(region_3d.view_distance)) * sensor_size / lens
        else:
            ortho_scale = 0.0
        clip_start = float(space.clip_start)
        clip_end = float(space.clip_end)
        proj_sig = _matrix_signature(window_matrix) if _is_valid_projection_matrix(window_matrix) else None
        signature = (
            "VIEWPORT",
            perspective,
            _matrix_signature(view_matrix),
            lens,
            ortho_scale,
            clip_start,
            clip_end,
            proj_sig,
        )
        if signature == last_signature:
            return signature, None

        try:
            matrix_world = view_matrix.inverted()
        except ValueError:
            matrix_world = None
        if matrix_world is not None:
            sensor_width = sensor_size
            state = {
                "event": "VIEW_UPDATE",
                "source": "VIEWPORT",
                "projection": "ORTHO" if perspective == "ORTHO" else "PERSP",
                "matrix_world": _matrix_values(matrix_world),
                "fov_degrees": _free_view_fov_degrees(space, lens, sensor_width, window_matrix),
                "lens_mm": lens,
                "sensor_width_mm": sensor_width,
                "ortho_scale": ortho_scale,
                "clip_start": clip_start,
                "clip_end": clip_end,
            }
            if _is_valid_projection_matrix(window_matrix):
                state["projection_matrix"] = _matrix_values(window_matrix)
            return signature, state

    if scene.camera is not None:
        signature = _camera_signature(scene.camera, "CAMERA", scene=scene)
        if signature == last_signature:
            return signature, None
        return signature, _camera_state(scene.camera, "CAMERA", scene)
    return None, None


def collect_view_state(scene) -> dict | None:
    """Prefer the visible 3D viewport and fall back to the active scene camera."""

    _signature, state = collect_view_state_if_changed(scene, None)
    return state
