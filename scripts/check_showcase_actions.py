"""Read-only validator for showroom actions (acceptance A53).

Checks:
1. Required action keys exist (default: ``dance,lift``) and no duplicate keys exist.
2. Each checked action has non-empty frames with finite, strictly increasing timestamps.
3. All 6 arm joints (joint1..joint6) are present and finite on every frame (and gripper if present).
4. First and last frames have all 6 arm joints within ``--home-tol`` rad of 0.0 (default 0.08).
5. Adjacent frame joint speeds are within ``--max-vel`` rad/s (default 4.0 / REBOT_MAX_JOINT_VEL).

Exit code: 0 when all checks pass, 1 when any check fails. Never modifies files.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from typing import Iterable

ARM_JOINTS = ("joint1", "joint2", "joint3", "joint4", "joint5", "joint6")
DEFAULT_HOME_TOL_RAD = 0.08
DEFAULT_MAX_VEL_RAD_S = 4.0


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
    for fp in sorted(actions_dir.glob("*.json")):
        if fp.name.endswith(".json.tmp"):
            continue
        try:
            with open(fp, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                errors.append(f"{fp.name}: JSON 顶层必须是对象")
                continue
            data["_file"] = fp.name
            loaded.append(data)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{fp.name}: 读取失败: {e}")
    return loaded, errors


def check_actions(
    recordings_path: Path,
    required_keys: Iterable[str] = ("dance", "lift"),
    home_tol_rad: float = DEFAULT_HOME_TOL_RAD,
    max_vel_rad_s: float = DEFAULT_MAX_VEL_RAD_S,
) -> tuple[bool, list[str]]:
    actions_dir = _resolve_actions_dir(recordings_path)
    actions, errors = _load_actions(actions_dir)
    if not actions_dir.is_dir():
        return False, errors

    by_key: dict[str, list[dict]] = {}
    for act in actions:
        key = act.get("key")
        if isinstance(key, str) and key:
            by_key.setdefault(key, []).append(act)

    # Duplicate keys across the whole library
    for key, items in sorted(by_key.items()):
        if len(items) > 1:
            files = ", ".join(it["_file"] for it in items)
            errors.append(f"重复 key '{key}': {files}")

    req_list = [k.strip() for k in required_keys if k.strip()]
    for key in req_list:
        if key not in by_key:
            errors.append(f"缺少必需 key '{key}'")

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
        prev_js: dict[str, float] | None = None
        for idx, frame in enumerate(frames):
            if not isinstance(frame, dict):
                errors.append(f"{label} 帧 {idx}: 不是对象")
                break
            t_raw = frame.get("t")
            if not isinstance(t_raw, (int, float)) or isinstance(t_raw, bool) or not math.isfinite(t_raw):
                errors.append(f"{label} 帧 {idx}: 时间戳 t 非法 ({t_raw!r})")
                break
            t = float(t_raw)
            js = frame.get("joint_states")
            if not isinstance(js, dict):
                errors.append(f"{label} 帧 {idx}: 缺少 joint_states")
                break

            bad_joints = [
                j
                for j in ARM_JOINTS
                if not isinstance(js.get(j), (int, float))
                or isinstance(js.get(j), bool)
                or not math.isfinite(js[j])
            ]
            if bad_joints:
                errors.append(f"{label} 帧 {idx}: 臂关节缺失或非有限值 ({', '.join(bad_joints)})")
                break
            if "gripper" in js:
                g = js["gripper"]
                if not isinstance(g, (int, float)) or isinstance(g, bool) or not math.isfinite(g):
                    errors.append(f"{label} 帧 {idx}: gripper 非有限值 ({g!r})")
                    break

            if prev_t is not None and prev_js is not None:
                dt = t - prev_t
                if dt <= 0.0:
                    errors.append(f"{label} 帧 {idx}: 时间戳未严格递增 ({prev_t} -> {t})")
                    break
                for j in ARM_JOINTS:
                    vel = abs(float(js[j]) - float(prev_js[j])) / dt
                    if vel > max_vel_rad_s:
                        errors.append(
                            f"{label} 帧 {idx}: {j} 速度超限 ({vel:.3f} > {max_vel_rad_s:.3f} rad/s)"
                        )
            else:
                # First frame home check
                for j in ARM_JOINTS:
                    val = float(js[j])
                    if abs(val) > home_tol_rad:
                        errors.append(
                            f"{label} 首帧: {j}={val:.4f} rad 距零超过容差 {home_tol_rad:.3f}"
                        )

            prev_t = t
            prev_js = js

        # Last frame home check (only if last frame itself was valid)
        if prev_js is not None and isinstance(frames[-1], dict):
            last_js = frames[-1].get("joint_states")
            if last_js is prev_js:
                for j in ARM_JOINTS:
                    val = float(last_js[j])
                    if abs(val) > home_tol_rad:
                        errors.append(
                            f"{label} 末帧: {j}={val:.4f} rad 距零超过容差 {home_tol_rad:.3f}"
                        )

    return len(errors) == 0, errors


def main(argv: list[str] | None = None) -> int:
    default_max_vel = DEFAULT_MAX_VEL_RAD_S
    env_max_vel = os.environ.get("REBOT_MAX_JOINT_VEL")
    if env_max_vel:
        try:
            default_max_vel = float(env_max_vel)
        except ValueError:
            pass

    parser = argparse.ArgumentParser(description="只读校验展厅动作文件（key、始末位、有限值、速度限值）")
    parser.add_argument(
        "--dir",
        type=Path,
        default=Path("recordings"),
        help="recordings 根目录或 recordings/actions 目录（默认: recordings）",
    )
    parser.add_argument(
        "--required-keys",
        default="dance,lift",
        help="必需存在的动作 key，逗号分隔（默认: dance,lift）",
    )
    parser.add_argument(
        "--home-tol",
        type=float,
        default=DEFAULT_HOME_TOL_RAD,
        help=f"首末帧 6 轴距零容差 rad（默认: {DEFAULT_HOME_TOL_RAD}）",
    )
    parser.add_argument(
        "--max-vel",
        type=float,
        default=default_max_vel,
        help=f"相邻帧最大关节速度 rad/s（默认: {default_max_vel}）",
    )
    args = parser.parse_args(argv)

    ok, errors = check_actions(
        recordings_path=args.dir,
        required_keys=args.required_keys.split(","),
        home_tol_rad=args.home_tol,
        max_vel_rad_s=args.max_vel,
    )
    if ok:
        print(f"OK: {args.dir} 展厅动作校验通过 (keys={args.required_keys})")
        return 0
    print(f"FAIL: {args.dir} 展厅动作校验失败 ({len(errors)} 项):", file=sys.stderr)
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
