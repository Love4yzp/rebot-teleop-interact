"""Pure validation, timing, and S-curve compilation helpers for Web Keyframe Editor."""
from __future__ import annotations

import math
from typing import Mapping, Optional, Sequence

from .models import KeyframeSpec
from .pipermate import GRIPPER_RATIO, JOINT_RAD_LIMITS, is_finite_real

ARM_JOINTS: tuple[str, ...] = ("joint1", "joint2", "joint3", "joint4", "joint5", "joint6")
ALL_JOINTS: tuple[str, ...] = (*ARM_JOINTS, "gripper")
ALL_JOINTS_SET: frozenset[str] = frozenset(ALL_JOINTS)

MIN_POSE_DURATION_S = 0.15
MAX_MOVE_DURATION_S = 30.0
MAX_HOLD_DURATION_S = 10.0
S_CURVE_PEAK_FACTOR = 1.5
_VEL_EPS = 1e-6


class KeyframeValidationError(Exception):
    """Structured validation error surfaced as HTTP 422."""

    def __init__(self, code: str, message: str, extra: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra or {}


def _clamp_to_joint_limit(joint: str, value: float) -> float:
    lo, hi = JOINT_RAD_LIMITS[joint]
    return max(lo, min(hi, float(value)))


def validate_pose(
    joint_states: Mapping[str, object],
    *,
    require_gripper: bool,
    fallback_gripper: Optional[float] = None,
    label: str = "目标姿态",
) -> dict[str, float]:
    """Strictly validate a 6- or 7-axis target pose in radians.

    Never substitutes 0.0 for missing or non-finite arm joints, and rejects
    out-of-limit values instead of silently clamping user requests.
    """
    if not isinstance(joint_states, Mapping):
        raise KeyframeValidationError("INVALID_POSE", f"{label}: joint_states 必须是对象")

    unknown = [str(k) for k in joint_states.keys() if k not in ALL_JOINTS_SET]
    if unknown:
        raise KeyframeValidationError(
            "INVALID_POSE",
            f"{label}: 包含未知关节字段 ({', '.join(unknown)})",
        )

    out: dict[str, float] = {}
    missing_or_bad: list[str] = []
    out_of_limit: list[str] = []

    for j in ARM_JOINTS:
        val = joint_states.get(j)
        if not is_finite_real(val):
            missing_or_bad.append(j)
            continue
        fval = float(val)  # type: ignore[arg-type]
        lo, hi = JOINT_RAD_LIMITS[j]
        if fval < lo or fval > hi:
            out_of_limit.append(f"{j}={fval:.4f} rad 不在 [{lo:.3f}, {hi:.3f}] 范围内")
        else:
            out[j] = fval

    if missing_or_bad:
        raise KeyframeValidationError(
            "INVALID_POSE",
            f"{label}: 臂关节缺失或非有限数值 ({', '.join(missing_or_bad)})",
        )

    if "gripper" in joint_states and joint_states["gripper"] is not None:
        gval_raw = joint_states["gripper"]
        if not is_finite_real(gval_raw):
            raise KeyframeValidationError(
                "INVALID_POSE",
                f"{label}: gripper 非有限数值",
            )
        gval = float(gval_raw)  # type: ignore[arg-type]
        glo, ghi = JOINT_RAD_LIMITS["gripper"]
        if gval < glo or gval > ghi:
            out_of_limit.append(f"gripper={gval:.4f} rad 不在 [{glo:.3f}, {ghi:.3f}] 范围内")
        else:
            out["gripper"] = gval
    elif require_gripper:
        raise KeyframeValidationError(
            "INVALID_POSE",
            f"{label}: 缺少必需关节 gripper",
        )
    else:
        fb = fallback_gripper if is_finite_real(fallback_gripper) else 0.0
        out["gripper"] = _clamp_to_joint_limit("gripper", float(fb))  # type: ignore[arg-type]

    if out_of_limit:
        raise KeyframeValidationError(
            "INVALID_POSE",
            f"{label}: 关节角度超出软限位 ({'; '.join(out_of_limit)})",
        )

    return out


def compute_pose_transition_duration(
    from_js: Mapping[str, float],
    to_js: Mapping[str, float],
    max_vel_rad_s: float,
    min_duration_s: float = MIN_POSE_DURATION_S,
) -> float:
    """Compute minimum safe S-curve duration so peak joint velocity <= max_vel_rad_s.

    Cubic S-curve s(u) = 3u^2 - 2u^3 has peak derivative 1.5 at u = 0.5.
    Gripper limit scales by GRIPPER_RATIO (6x).
    """
    vel = max(0.05, float(max_vel_rad_s))
    max_arm_delta = 0.0
    for j in ARM_JOINTS:
        if j in from_js and j in to_js:
            max_arm_delta = max(max_arm_delta, abs(float(to_js[j]) - float(from_js[j])))
    grip_delta = 0.0
    if "gripper" in from_js and "gripper" in to_js:
        grip_delta = abs(float(to_js["gripper"]) - float(from_js["gripper"]))

    arm_dur = S_CURVE_PEAK_FACTOR * max_arm_delta / vel
    grip_dur = S_CURVE_PEAK_FACTOR * grip_delta / (vel * GRIPPER_RATIO)
    return max(min_duration_s, arm_dur, grip_dur)


def _scurve(u: float) -> float:
    a = max(0.0, min(1.0, u))
    return a * a * (3.0 - 2.0 * a)


def compile_keyframes_to_frames(
    keyframes: Sequence[KeyframeSpec],
    *,
    update_rate_hz: int = 30,
    max_vel_rad_s: float = 0.45,
) -> list[dict]:
    """Validate keyframes and compile them into 30 Hz S-curve trajectory frames.

    Output format matches recorded actions 100%:
        [{"t": float, "joint_states": {"joint1": ..., ..., "gripper": ...}}, ...]
    """
    if len(keyframes) < 2 or len(keyframes) > 64:
        raise KeyframeValidationError(
            "INVALID_KEYFRAMES",
            f"关键帧数量必须为 2–64 帧（当前 {len(keyframes)} 帧）",
        )

    vel_cap = max(0.05, min(2.0, float(max_vel_rad_s)))
    grip_vel_cap = vel_cap * GRIPPER_RATIO
    hz = max(1, int(update_rate_hz))

    validated: list[tuple[dict[str, float], float, float]] = []
    for idx, kf in enumerate(keyframes):
        pose = validate_pose(
            kf.joint_states,
            require_gripper=True,
            label=f"关键帧 #{idx + 1}",
        )
        if not is_finite_real(kf.move_duration_s):
            raise KeyframeValidationError(
                "INVALID_KEYFRAMES",
                f"关键帧 #{idx + 1}: move_duration_s 非法",
            )
        if not is_finite_real(kf.hold_duration_s):
            raise KeyframeValidationError(
                "INVALID_KEYFRAMES",
                f"关键帧 #{idx + 1}: hold_duration_s 非法",
            )
        move_dur = float(kf.move_duration_s)
        hold_dur = float(kf.hold_duration_s)
        if idx == 0:
            if move_dur < 0.0 or move_dur > MAX_MOVE_DURATION_S:
                raise KeyframeValidationError(
                    "INVALID_KEYFRAMES",
                    f"关键帧 #1: move_duration_s 须在 0–{MAX_MOVE_DURATION_S:.0f}s 之间",
                )
        else:
            if move_dur < MIN_POSE_DURATION_S or move_dur > MAX_MOVE_DURATION_S:
                raise KeyframeValidationError(
                    "INVALID_KEYFRAMES",
                    f"关键帧 #{idx + 1}: move_duration_s 须在 {MIN_POSE_DURATION_S:.2f}–{MAX_MOVE_DURATION_S:.0f}s 之间",
                )
        if hold_dur < 0.0 or hold_dur > MAX_HOLD_DURATION_S:
            raise KeyframeValidationError(
                "INVALID_KEYFRAMES",
                f"关键帧 #{idx + 1}: hold_duration_s 须在 0–{MAX_HOLD_DURATION_S:.0f}s 之间",
            )
        validated.append((pose, move_dur, hold_dur))

    # Segment speed safety verification before sampling
    for idx in range(1, len(validated)):
        prev_pose = validated[idx - 1][0]
        cur_pose, move_dur, _ = validated[idx]
        max_arm_delta = max(abs(cur_pose[j] - prev_pose[j]) for j in ARM_JOINTS)
        grip_delta = abs(cur_pose["gripper"] - prev_pose["gripper"])
        peak_arm_vel = S_CURVE_PEAK_FACTOR * max_arm_delta / move_dur
        peak_grip_vel = S_CURVE_PEAK_FACTOR * grip_delta / move_dur
        if peak_arm_vel > vel_cap + _VEL_EPS or peak_grip_vel > grip_vel_cap + _VEL_EPS:
            min_safe_raw = compute_pose_transition_duration(
                prev_pose,
                cur_pose,
                max_vel_rad_s=vel_cap,
                min_duration_s=MIN_POSE_DURATION_S,
            )
            min_safe_display = math.ceil(min_safe_raw * 100.0) / 100.0
            raise KeyframeValidationError(
                "SEGMENT_TOO_FAST",
                (
                    f"第 {idx} 段（关键帧 #{idx} → #{idx + 1}）速度超出安全上限 "
                    f"({vel_cap:.2f} rad/s)，最短安全时长需 ≥ {min_safe_display:.2f}s"
                    f"（当前 {move_dur:.2f}s）"
                ),
                extra={
                    "segment_index": idx,
                    "min_safe_duration_s": round(min_safe_display, 3),
                },
            )

    # Sample at update_rate_hz with cubic S-curve
    frames: list[dict] = []
    t_cursor = 0.0
    first_pose, _, first_hold = validated[0]
    frames.append({"t": 0.0, "joint_states": dict(first_pose)})
    if first_hold >= 1e-4:
        t_cursor = round(t_cursor + first_hold, 6)
        frames.append({"t": t_cursor, "joint_states": dict(first_pose)})

    for idx in range(1, len(validated)):
        prev_pose = validated[idx - 1][0]
        cur_pose, move_dur, hold_dur = validated[idx]
        steps = max(1, math.ceil(move_dur * hz))
        seg_start_t = t_cursor
        for step in range(1, steps + 1):
            u = step / steps
            a = _scurve(u)
            t_val = round(seg_start_t + move_dur * u, 6)
            if t_val <= frames[-1]["t"]:
                t_val = round(frames[-1]["t"] + 1e-4, 6)
            js = {
                j: _clamp_to_joint_limit(j, prev_pose[j] + a * (cur_pose[j] - prev_pose[j]))
                for j in ALL_JOINTS
            }
            frames.append({"t": t_val, "joint_states": js})
        t_cursor = frames[-1]["t"]

        if hold_dur >= 1e-4:
            t_hold = round(t_cursor + hold_dur, 6)
            if t_hold > frames[-1]["t"]:
                frames.append({"t": t_hold, "joint_states": dict(cur_pose)})
                t_cursor = t_hold

    return frames
