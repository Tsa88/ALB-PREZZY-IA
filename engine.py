"""Execution engine for ALB-PREZZY-IA ZUI presentation system.

Takes a PresentationInput payload and produces a PresentationOutput with a
full animation plan (per-frame camera states, visible object lists, narration
cues) for each transition in the navigation path.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import math
import os
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Bootstrap: load Pydantic models from 'tsa88' (the file has no .py extension)
# ---------------------------------------------------------------------------
_here = os.path.dirname(os.path.abspath(__file__))
_loader = importlib.machinery.SourceFileLoader(
    "tsa88_models", os.path.join(_here, "tsa88")
)
_spec = importlib.util.spec_from_loader("tsa88_models", _loader)
_mod = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_loader.exec_module(_mod)
# Pydantic v2 requires model_rebuild() when models are loaded dynamically with
# 'from __future__ import annotations' so that forward references are resolved.
# Rebuild all BaseModel subclasses found in the module.
import inspect as _inspect
import pydantic as _pydantic

for _name, _cls in _inspect.getmembers(_mod, _inspect.isclass):
    if issubclass(_cls, _pydantic.BaseModel) and _cls.__module__ == "tsa88_models":
        _cls.model_rebuild(_types_namespace=vars(_mod))

PresentationInput: Any = _mod.PresentationInput
PresentationOutput: Any = _mod.PresentationOutput
PresentationObject: Any = _mod.PresentationObject
PathPoint: Any = _mod.PathPoint
FrameAnimation: Any = _mod.FrameAnimation
TransitionPlan: Any = _mod.TransitionPlan

# ---------------------------------------------------------------------------
# Easing functions  (t ∈ [0, 1] → [0, 1])
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
# Fallback reference size (presentation units) used for framing objects that
# have no explicit size defined.
_DEFAULT_FRAME_REFERENCE_PX = 300.0

# Fallback reference size (presentation units) used for visibility culling of
# objects that have no explicit size defined.
_DEFAULT_CULL_REFERENCE_PX = 10.0


def _ease_linear(t: float) -> float:
    return t


def _ease_in_cubic(t: float) -> float:
    return t ** 3


def _ease_out_cubic(t: float) -> float:
    return 1.0 - (1.0 - t) ** 3


def _ease_in_out_cubic(t: float) -> float:
    if t < 0.5:
        return 4.0 * t ** 3
    return 1.0 - (-2.0 * t + 2.0) ** 3 / 2.0


def _ease_in_sine(t: float) -> float:
    return 1.0 - math.cos(t * math.pi / 2.0)


def _ease_out_sine(t: float) -> float:
    return math.sin(t * math.pi / 2.0)


def _ease_in_out_sine(t: float) -> float:
    return -(math.cos(math.pi * t) - 1.0) / 2.0


_EASING_FUNCTIONS = {
    "linear": _ease_linear,
    "ease_in_cubic": _ease_in_cubic,
    "ease_out_cubic": _ease_out_cubic,
    "ease_in_out_cubic": _ease_in_out_cubic,
    "ease_in_sine": _ease_in_sine,
    "ease_out_sine": _ease_out_sine,
    "ease_in_out_sine": _ease_in_out_sine,
}


def _get_easing(name: str):
    return _EASING_FUNCTIONS.get(name, _ease_in_out_cubic)


# ---------------------------------------------------------------------------
# Global transform computation
# ---------------------------------------------------------------------------


def _compute_global_transforms(
    objects: List[Any],
) -> Dict[str, Any]:
    """Compute global position, scale and rotation for every object.

    Handles arbitrary parent-child hierarchies by processing parents before
    children.  Returns a mapping of ``object_id -> updated PresentationObject``.
    """
    obj_map: Dict[str, Any] = {o.id: o.model_copy(deep=True) for o in objects}
    processed: set = set()

    def _process(obj_id: str) -> None:
        if obj_id in processed:
            return
        obj = obj_map[obj_id]
        # Make sure the parent is processed first.
        if obj.parent_id is not None and obj.parent_id not in processed:
            _process(obj.parent_id)
        parent = obj_map.get(obj.parent_id) if obj.parent_id else None
        if parent is None:
            obj.global_position = (obj.position.x, obj.position.y)
            obj.global_scale = obj.scale
            obj.global_rotation = obj.rotation
        else:
            pr = math.radians(parent.global_rotation or 0.0)
            ps = parent.global_scale or 1.0
            lx, ly = obj.position.x, obj.position.y
            # Rotate local position by parent's global rotation then scale.
            rx = lx * math.cos(pr) - ly * math.sin(pr)
            ry = lx * math.sin(pr) + ly * math.cos(pr)
            px, py = parent.global_position or (0.0, 0.0)
            obj.global_position = (px + rx * ps, py + ry * ps)
            obj.global_scale = ps * obj.scale
            obj.global_rotation = (parent.global_rotation or 0.0) + obj.rotation
        processed.add(obj_id)

    for oid in list(obj_map.keys()):
        _process(oid)

    return obj_map


# ---------------------------------------------------------------------------
# Camera framing
# ---------------------------------------------------------------------------


def _frame_object(
    obj: Any,
    viewport: Tuple[int, int],
    margin: float,
) -> Tuple[float, float, float]:
    """Return ``(cam_x, cam_y, cam_scale)`` that frames *obj* within the viewport."""
    gx, gy = obj.global_position or (obj.position.x, obj.position.y)
    gs = obj.global_scale or obj.scale
    vw, vh = viewport

    if obj.size is not None:
        obj_w = obj.size.w * gs
        obj_h = obj.size.h * gs
        fit_scale = min(
            vw / (obj_w * (1.0 + 2.0 * margin)) if obj_w > 0 else float("inf"),
            vh / (obj_h * (1.0 + 2.0 * margin)) if obj_h > 0 else float("inf"),
        )
    else:
        # No explicit size — zoom to a sensible default around the object.
        fit_scale = min(vw, vh) / (gs * _DEFAULT_FRAME_REFERENCE_PX * (1.0 + 2.0 * margin))

    return (gx, gy, max(fit_scale, 1e-6))


def _resolve_camera(
    path_point: Any,
    obj_map: Dict[str, Any],
    viewport: Tuple[int, int],
    margin: float,
) -> Tuple[float, float, float, float]:
    """Return ``(x, y, scale, rotation)`` for a path point.

    Explicit camera fields take priority; framing from target object fills any
    missing values.
    """
    x: Optional[float] = (
        path_point.target_camera_position[0]
        if path_point.target_camera_position
        else None
    )
    y: Optional[float] = (
        path_point.target_camera_position[1]
        if path_point.target_camera_position
        else None
    )
    scale: Optional[float] = path_point.target_camera_scale
    rotation: float = path_point.target_camera_rotation or 0.0

    if path_point.target_object_id and path_point.target_object_id in obj_map:
        obj = obj_map[path_point.target_object_id]
        fx, fy, fs = _frame_object(obj, viewport, margin)
        if x is None:
            x = fx
        if y is None:
            y = fy
        if scale is None:
            scale = fs

    return (x or 0.0, y or 0.0, scale or 1.0, rotation)


# ---------------------------------------------------------------------------
# Visibility culling
# ---------------------------------------------------------------------------


def _visible_objects(
    obj_map: Dict[str, Any],
    cam_scale: float,
    min_pixel_size: float,
) -> List[str]:
    """Return ids of objects whose projected size meets the *min_pixel_size* threshold."""
    visible = []
    for oid, obj in obj_map.items():
        gs = obj.global_scale or obj.scale
        if obj.size is not None:
            projected = max(obj.size.w, obj.size.h) * gs * cam_scale
        else:
            # Use a reference size for sizeless objects.
            projected = _DEFAULT_CULL_REFERENCE_PX * gs * cam_scale
        if projected >= min_pixel_size:
            visible.append(oid)
    return visible


# ---------------------------------------------------------------------------
# Camera interpolation
# ---------------------------------------------------------------------------


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _lerp_angle(a: float, b: float, t: float) -> float:
    """Interpolate angles (degrees) via the shortest arc."""
    delta = ((b - a) + 180.0) % 360.0 - 180.0
    return a + delta * t


def _interpolate_camera(
    start: Tuple[float, float, float, float],
    end: Tuple[float, float, float, float],
    t: float,
    easing_fn,
) -> Tuple[float, float, float, float]:
    te = easing_fn(t)
    x = _lerp(start[0], end[0], te)
    y = _lerp(start[1], end[1], te)
    # Log-space scale interpolation gives perceptually uniform zoom.
    log_s = _lerp(
        math.log(max(start[2], 1e-9)),
        math.log(max(end[2], 1e-9)),
        te,
    )
    scale = math.exp(log_s)
    rotation = _lerp_angle(start[3], end[3], te)
    return (x, y, scale, rotation)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def execute(payload: dict) -> dict:
    """Execute a presentation plan.

    Parameters
    ----------
    payload:
        JSON-serialisable dict that matches the ``PresentationInput`` schema
        (see ``tsa88``).

    Returns
    -------
    dict
        JSON-serialisable dict matching the ``PresentationOutput`` schema.

    Raises
    ------
    pydantic.ValidationError
        If *payload* does not conform to ``PresentationInput``.
    """
    pres_input = PresentationInput.model_validate(payload)

    # 1. Compute global transforms for all objects.
    obj_map = _compute_global_transforms(pres_input.presentation_structure)

    vp = pres_input.viewport_size
    margin = pres_input.framing_margin
    dt = pres_input.frame_dt
    min_px = pres_input.min_pixel_size
    path = pres_input.navigation_path

    # 2. Pre-resolve camera state for every path point.
    resolved_cameras = [_resolve_camera(pp, obj_map, vp, margin) for pp in path]

    # 3. Generate per-transition animation frames.
    animation_plan: List[Any] = []
    cumulative_time: float = 0.0

    for i in range(len(path) - 1):
        end_pp = path[i + 1]
        start_cam = resolved_cameras[i]
        end_cam = resolved_cameras[i + 1]

        duration = end_pp.transition_duration
        n_frames = max(1, round(duration / dt))
        easing_fn = _get_easing(end_pp.easing_function)

        frames: List[Any] = []
        for f in range(n_frames + 1):  # inclusive of the endpoint frame
            t = f / n_frames
            cam = _interpolate_camera(start_cam, end_cam, t, easing_fn)
            vis = _visible_objects(obj_map, cam[2], min_px)
            narration = end_pp.narration_text if f == n_frames else None
            frames.append(
                FrameAnimation(
                    timestamp=round(cumulative_time + t * duration, 6),
                    current_camera_state=cam,
                    visible_objects=vis,
                    narration_cue=narration,
                )
            )

        animation_plan.append(
            TransitionPlan(
                transition_id=f"t{i}_{i + 1}",
                start_path_point=path[i].model_dump(),
                end_path_point=end_pp.model_dump(),
                frames=frames,
            )
        )
        cumulative_time += duration

    output = PresentationOutput(
        final_presentation_structure=list(obj_map.values()),
        animation_plan=animation_plan,
    )
    return output.model_dump()
