"""Read-only validator for showroom actions (acceptance A53, contract v1.5).

Checks:
1. Required action keys exist (default: ``wave,dance``), match ``ACTION_KEY_RE``,
   and have no duplicate keys across the library.
2. Each JSON file loads cleanly via ``ActionLibrary._read`` and validates as ``ActionMeta``.
3. Each checked action has non-empty frames with first frame ``0.0 <= t <= 0.05``
   and finite, strictly increasing timestamps.
4. All 6 arm joints (joint1..joint6) are present, finite real numbers (no bool/NaN/inf),
   and within joint rad limits (and ``gripper`` when present).
5. Adjacent frame arm joint step ``|Δ| <= --max-step`` (default 1.5 / REBOT_SPIKE_THRESHOLD).
6. Adjacent frame joint speeds are within ``--max-vel`` rad/s for arm joints
   (default 4.0 / REBOT_MAX_JOINT_VEL) and ``6 * --max-vel`` for gripper.
7. First and last frame distances from zero are printed as informational output only
   (never cause failure — auto-homing is handled by ``/api/trigger``).

Exit code: 0 when all checks pass, 1 when any check fails. Never modifies files.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.models import ACTION_KEY_RE, ActionMeta  # noqa: E402
from backend.pipermate import JOINT_RAD_LIMITS, is_finite_real  # noqa: E402
from backend.storage import ActionLibrary  # noqa: E402

ARM_JOINTS = ("joint1", "joint2", "joint3", "joint4", "joint5", "joint6")
DEFAULT_MAX_VEL_RAD_S = 4.0
DEFAULT_MAX_STEP_RAD = 1.5
FIRST_FRAME_MAX_T_S = 0.05


def _resolve_actions_dir(path: Path) -> Path:
    candidate = path / "actions"
    if candidate.is_dir():
        return candidate
    return path


def _load_actions(actions_dir: Path) -> tuple[list[dict], list[str]]:
    errors: list[str] = []
    loaded: list[dict] = []
    if not actions_dir.is_dir():
        return loaded, [f"动作目录不存在: {actions_dir}"]
    with tempfile.TemporaryDirectory() as tmp_dir:
        reader = ActionLibrary(Path(tmp_dir))
        for fp in sorted(actions_dir.glob("*.json")):
            if fp.name.endswith(".json.tmp"):
                continue
            try:
                with open(fp, encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    errors.append(f"{fp.name}: JSON 顶层必须是对象")
                    continue
                action_obj = reader._read(fp)
                ActionMeta(**action_obj.meta_dict())
                data["_file"] = fp.name
                loaded.append(data)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{fp.name}: 加载或元数据校验失败: {e}")
    return loaded, errors


def _max_zero_dist(js: dict) -> tuple[float, str]:
    worst = 0.0
    worst_joint = ARM_JOINTS[0]
    for j in ARM_JOINTS:
        v = abs(float(js[j]))
        if v >= worst:
            worst = v
            worst_joint = j
    return worst, worst_joint


def check_actions(
    recordings_path: Path,
    required_keys: Iterable[str] = ("wave", "dance"),
    max_vel_rad_s: float = DEFAULT_MAX_VEL_RAD_S,
    max_step_rad: float = DEFAULT_MAX_STEP_RAD,
) -> tuple[bool, list[str], list[str]]:
    actions_dir = _resolve_actions_dir(recordings_path)
    actions, errors = _load_actions(actions_dir)
    infos: list[str] = []
    if not actions_dir.is_dir():
        return False, errors, infos

    by_key: dict[str, list[dict]] = {}
    for act in actions:
        raw_key = act.get("key")
        if raw_key is not None:
            if not isinstance(raw_key, str) or not ACTION_KEY_RE.fullmatch(raw_key):
                errors.append(f"{act['_file']}: key 格式非法 ({raw_key!r})")
                continue
            by_key.setdefault(raw_key, []).append(act)

    # Duplicate keys across the whole library
    for key, items in sorted(by_key.items()):
        if len(items) > 1:
            files = ", ".join(it["_file"] for it in items)
            errors.append(f"重复 key '{key}': {files}")

    req_list = [k.strip() for k in required_keys if k.strip()]
    for key in req_list:
        if not ACTION_KEY_RE.fullmatch(key):
            continue
        if key not in by_key:
            errors.append(f"缺少必需 key '{key}'")

    max_grip_vel_rad_s = max_vel_rad_s * 6.0

    # Validate every required action (and any other keyed action present)
    checked_keys = list(dict.fromkeys([*req_list, *sorted(by_key.keys())]))
    for key in checked_keys:
        items = by_key.get(key)
        if not items or len(items) != 1:
            continue
        act = items[0]
        label = f"{key} ({act['_file']})"
        frames = act.get("frames")
        if not isinstance(frames, list) or not frames:
            errors.append(f"{label}: frames 为空或无效")
            continue

        prev_t: float | None = None
        prev_js: dict | None = None
        first_valid_js: dict | None = None
        for idx, frame in enumerate(frames):
            if not isinstance(frame, dict):
                errors.append(f"{label} 帧 {idx}: 不是对象")
                break
            t_raw = frame.get("t")
            if not is_finite_real(t_raw):
                errors.append(f"{label} 帧 {idx}: 时间戳 t 非法 ({t_raw!r})")
                break
            t = float(t_raw)
            if idx == 0 and not (0.0 <= t <= FIRST_FRAME_MAX_T_S):
                errors.append(
                    f"{label} 首帧: 时间戳 t={t:.4f}s 不在 [0.0, {FIRST_FRAME_MAX_T_S}] 范围内"
                )
            js = frame.get("joint_states")
            if not isinstance(js, dict):
                errors.append(f"{label} 帧 {idx}: 缺少 joint_states")
                break

            bad_joints = [j for j in ARM_JOINTS if not is_finite_real(js.get(j))]
            if bad_joints:
                errors.append(f"{label} 帧 {idx}: 臂关节缺失或非有限值 ({', '.join(bad_joints)})")
                break

            out_of_limit: list[str] = []
            for j in ARM_JOINTS:
                lo, hi = JOINT_RAD_LIMITS[j]
                val = float(js[j])
                if val < lo or val > hi:
                    out_of_limit.append(f"{j}={val:.4f} not in [{lo:.3f}, {hi:.3f}]")
            if "gripper" in js:
                g = js["gripper"]
                if not is_finite_real(g):
                    errors.append(f"{label} 帧 {idx}: gripper 非有限值 ({g!r})")
                    break
                glo, ghi = JOINT_RAD_LIMITS["gripper"]
                gv = float(g)
                if gv < glo or gv > ghi:
                    out_of_limit.append(f"gripper={gv:.4f} not in [{glo:.3f}, {ghi:.3f}]")
            if out_of_limit:
                errors.append(f"{label} 帧 {idx}: 关节超限 ({'; '.join(out_of_limit)})")
                break

            if prev_t is not None and prev_js is not None:
                dt = t - prev_t
                if dt <= 0.0:
                    errors.append(f"{label} 帧 {idx}: 时间戳未严格递增 ({prev_t} -> {t})")
                    break
                for j in ARM_JOINTS:
                    delta = abs(float(js[j]) - float(prev_js[j]))
                    if delta > max_step_rad:
                        errors.append(
                            f"{label} 帧 {idx}: {j} 单步跳变超限 ({delta:.3f} > {max_step_rad:.3f} rad)"
                        )
                    vel = delta / dt
                    if vel > max_vel_rad_s:
                        errors.append(
                            f"{label} 帧 {idx}: {j} 速度超限 ({vel:.3f} > {max_vel_rad_s:.3f} rad/s)"
                        )
                if "gripper" in js and "gripper" in prev_js:
                    g_vel = abs(float(js["gripper"]) - float(prev_js["gripper"])) / dt
                    if g_vel > max_grip_vel_rad_s:
                        errors.append(
                            f"{label} 帧 {idx}: gripper 速度超限 ({g_vel:.3f} > {max_grip_vel_rad_s:.3f} rad/s)"
                        )
            else:
                first_valid_js = js

            prev_t = t
            prev_js = js

        # Informational distance-from-zero report (never fails under contract v1.1+)
        if first_valid_js is not None and prev_js is not None:
            d_first, j_first = _max_zero_dist(first_valid_js)
            d_last, j_last = _max_zero_dist(prev_js)
            infos.append(
                f"{label}: 首帧距零最大 {d_first:.4f} rad ({j_first}), "
                f"末帧距零最大 {d_last:.4f} rad ({j_last}) [仅信息输出]"
            )

    return len(errors) == 0, errors, infos


def _env_float_or(key: str, default: float) -> float:
    raw = os.environ.get(key)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def main(argv: list[str] | None = None) -> int:
    default_max_vel = _env_float_or("REBOT_MAX_JOINT_VEL", DEFAULT_MAX_VEL_RAD_S)
    default_max_step = _env_float_or("REBOT_SPIKE_THRESHOLD", DEFAULT_MAX_STEP_RAD)

    parser = argparse.ArgumentParser(
        description="只读校验展厅动作文件（key、可加载性、首帧时间、限位、单步跳变与速度；始末距零仅作信息输出）"
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=Path("recordings"),
        help="recordings 根目录或 recordings/actions 目录（默认: recordings）",
    )
    parser.add_argument(
        "--required-keys",
        default="wave,dance",
        help="必需存在的动作 key，逗号分隔（默认: wave,dance）",
    )
    parser.add_argument(
        "--max-vel",
        type=float,
        default=default_max_vel,
        help=f"相邻帧最大臂关节速度 rad/s，夹爪为 6x（默认: {default_max_vel}）",
    )
    parser.add_argument(
        "--max-step",
        type=float,
        default=default_max_step,
        help=f"相邻帧最大臂关节步长 rad（默认: {default_max_step}）",
    )
    args = parser.parse_args(argv)

    ok, errors, infos = check_actions(
        recordings_path=args.dir,
        required_keys=args.required_keys.split(","),
        max_vel_rad_s=args.max_vel,
        max_step_rad=args.max_step,
    )
    for info in infos:
        print(f"INFO: {info}")
    if ok:
        print(f"OK: {args.dir} 展厅动作校验通过 (keys={args.required_keys})")
        return 0
    print(f"FAIL: {args.dir} 展厅动作校验失败 ({len(errors)} 项):", file=sys.stderr)
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
