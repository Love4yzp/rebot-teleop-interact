"""L2 golden trajectory evaluation suite for physical motion quality and safety.

Evaluates *what* the controller actually commands to the slave arm (never *how*
it interpolates internally), so swapping linear/cosine/cubic/quintic S-curve
planners remains green as long as physical safety and quality invariants hold.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Callable, Optional

import pytest

from backend.config import Config
from backend.controller import (
    ALL_JOINTS,
    ARM_JOINTS,
    HOME_POSITION_TOLERANCE_RAD,
    Controller,
    ControllerError,
    MockMaster,
    MockSlave,
    _HOME_MAX_VEL_RAD_S,
)
from backend.keyframes import compile_keyframes_to_frames
from backend.models import KeyframeSpec
from backend.pipermate import GRIPPER_RATIO, JOINT_RAD_LIMITS, is_finite_real
from backend.storage import ActionLibrary

pytestmark = pytest.mark.golden

_DT = 1.0 / 30.0
_LIMIT_EPS = 1e-6


class _SimClock:
    """Deterministic monotonic clock for jitter-free trajectory evaluation."""

    def __init__(self, start: float = 100.0):
        self.t = start

    def monotonic(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class _RecordingSlave(MockSlave):
    """MockSlave spy capturing every delivered command and torque-disable pose."""

    def __init__(self, clock: _SimClock, initial_pose: Optional[dict[str, float]] = None):
        super().__init__(name="golden_slave")
        self._clock = clock
        if initial_pose is not None:
            self._pose = dict(initial_pose)
        self.commands: list[tuple[float, dict[str, float]]] = []
        self.disable_events: list[tuple[float, dict[str, float]]] = []

    def send_joint_states(self, js: dict[str, float]) -> None:
        super().send_joint_states(js)
        self.commands.append((self._clock.t, dict(js)))

    def disable_all(self) -> None:
        if self.torque_enabled:
            self.disable_events.append((self._clock.t, dict(self._pose)))
        super().disable_all()


class _ScriptedMaster(MockMaster):
    """Deterministic MockMaster returning poses from a callable."""

    def __init__(self, provider: Callable[[], dict[str, float]]):
        super().__init__(gripper_exist=True)
        self._provider = provider

    def get_fashionstar_joint_states(self) -> dict[str, float]:
        return self._provider()


def _make_cfg(tmp_path: Path, **overrides) -> Config:
    base = dict(
        master_port=None,
        slave_port=None,
        baudrate=921600,
        update_rate_hz=30,
        gripper_exist=True,
        mock=True,
        mock_slave=True,
        mock_master=False,
        hardware_probe_interval_s=0.05,
        mode_lock_path=None,
        recordings_dir=tmp_path,
        return_time_s=0.4,
        transition_time_s=0.3,
        follow_transition_time_s=0.4,
        queue_blend_time_s=0.25,
        loop_blend_time_s=0.25,
        end_hold_time_s=0.2,
        home_disable_time_s=0.4,
        record_filter_alpha=0.35,
        min_record_interval_s=0.02,
        min_joint_change_rad=0.001,
        safety_default_enabled=True,
        max_joint_vel_rad_s=4.0,
        transition_max_vel_rad_s=1.0,
        keyframe_max_vel_rad_s=0.45,
        spike_threshold_rad=1.5,
        recover_blend_time_s=0.3,
        auto_play_action=None,
        auto_play_delay_s=5.0,
        disable_auto_play=True,
        ws_push_hz=10,
    )
    base.update(overrides)
    return Config(**base)


def _pose(
    j1: float = 0.0,
    j2: float = 0.0,
    j3: float = 0.0,
    j4: float = 0.0,
    j5: float = 0.0,
    j6: float = 0.0,
    gripper: float = 0.0,
) -> dict[str, float]:
    return {
        "joint1": j1,
        "joint2": j2,
        "joint3": j3,
        "joint4": j4,
        "joint5": j5,
        "joint6": j6,
        "gripper": gripper,
    }


def _near_limit_pose(fraction: float, *, gripper: float = -0.5) -> dict[str, float]:
    """Build a valid pose at `fraction` (0..1) of each joint's soft limit range."""
    out: dict[str, float] = {}
    for j in ARM_JOINTS:
        lo, hi = JOINT_RAD_LIMITS[j]
        out[j] = round(lo + fraction * (hi - lo), 4)
    glo, ghi = JOINT_RAD_LIMITS["gripper"]
    out["gripper"] = round(max(glo, min(ghi, gripper)), 4)
    return out


def _setup_controller(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    initial_pose: Optional[dict[str, float]] = None,
    master_provider: Optional[Callable[[], dict[str, float]]] = None,
    **cfg_overrides,
) -> tuple[Controller, ActionLibrary, _SimClock, _RecordingSlave]:
    clock = _SimClock()
    slave_holder: list[_RecordingSlave] = []

    def _slave_factory(name: str = "mock_slave_1") -> _RecordingSlave:
        s = _RecordingSlave(clock, initial_pose=initial_pose)
        slave_holder.append(s)
        return s

    monkeypatch.setattr("backend.controller.time.monotonic", clock.monotonic)
    monkeypatch.setattr("backend.controller.MockSlave", _slave_factory)
    if master_provider is not None:
        monkeypatch.setattr(
            "backend.controller.MockMaster",
            lambda gripper_exist=True: _ScriptedMaster(master_provider),
        )
        cfg_overrides.setdefault("mock_master", True)

    lib = ActionLibrary(tmp_path)
    ctrl = Controller(_make_cfg(tmp_path, **cfg_overrides), lib)
    ctrl.probe_hardware_once()
    assert slave_holder, "expected mock slave to attach on probe_hardware_once"
    return ctrl, lib, clock, slave_holder[0]


def _run_ticks(
    ctrl: Controller,
    clock: _SimClock,
    done: Callable[[], bool],
    *,
    dt: float = _DT,
    max_sim_s: float = 20.0,
) -> float:
    t0 = clock.t
    steps = max(1, int(math.ceil(max_sim_s / dt)))
    for _ in range(steps):
        clock.advance(dt)
        ctrl.step_once(dt)
        if done():
            return clock.t - t0
    raise AssertionError(
        f"Condition not reached within {max_sim_s:.1f}s simulated time "
        f"(mode={ctrl.snapshot()['mode']}, error={ctrl.snapshot()['last_error']})"
    )


def _assert_all_finite_and_in_limits(commands: list[tuple[float, dict[str, float]]]) -> None:
    assert commands, "expected at least one command delivered to slave"
    for idx, (_t, js) in enumerate(commands):
        for j in ALL_JOINTS:
            val = js.get(j)
            assert is_finite_real(val), f"frame {idx} joint {j} is non-finite: {val!r}"
            lo, hi = JOINT_RAD_LIMITS[j]
            assert lo - _LIMIT_EPS <= float(val) <= hi + _LIMIT_EPS, (
                f"frame {idx} joint {j}={val:.4f} outside [{lo:.4f}, {hi:.4f}]"
            )


def _max_velocities_and_steps(
    commands: list[tuple[float, dict[str, float]]],
    start_pose: dict[str, float],
    dt: float = _DT,
) -> tuple[dict[str, float], dict[str, float]]:
    max_vel = {j: 0.0 for j in ALL_JOINTS}
    max_step = {j: 0.0 for j in ALL_JOINTS}
    prev_t = commands[0][0] - dt
    prev_js = start_pose
    for t, js in commands:
        seg_dt = max(dt * 0.5, t - prev_t)
        for j in ALL_JOINTS:
            step = abs(js[j] - prev_js[j])
            vel = step / seg_dt
            if step > max_step[j]:
                max_step[j] = step
            if vel > max_vel[j]:
                max_vel[j] = vel
        prev_t = t
        prev_js = js
    return max_vel, max_step


def _assert_pose_close(
    actual: dict[str, float],
    expected: dict[str, float],
    tol: float,
    joints: tuple[str, ...] = ALL_JOINTS,
) -> None:
    for j in joints:
        err = abs(actual[j] - expected[j])
        assert err <= tol, f"{j}: actual={actual[j]:.4f}, expected={expected[j]:.4f}, err={err:.4f} > {tol:.4f}"


# ---------------------------------------------------------------------------
# 1. Large-excursion homing & initial alignment
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "case_name,start_pose",
    [
        ("near_high_limits", _near_limit_pose(0.95, gripper=-0.2)),
        ("near_low_limits", _near_limit_pose(0.05, gripper=-4.2)),
        (
            "mixed_extremes",
            _pose(
                j1=2.35,
                j2=-2.80,
                j3=-3.20,
                j4=1.45,
                j5=-1.45,
                j6=1.45,
                gripper=-3.5,
            ),
        ),
    ],
)
def test_golden_large_homing_quality(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    start_pose: dict[str, float],
):
    """Large-excursion homing: finite, speed-bounded, accurate, torque kept until home."""
    ctrl, _lib, clock, slave = _setup_controller(tmp_path, monkeypatch, initial_pose=start_pose)

    ctrl.home_and_disable()
    _run_ticks(
        ctrl,
        clock,
        lambda: ctrl.snapshot()["mode"] == "standby" and not ctrl.snapshot()["slave_torque_enabled"],
        max_sim_s=12.0,
    )

    _assert_all_finite_and_in_limits(slave.commands)
    max_vel, _ = _max_velocities_and_steps(slave.commands, start_pose)
    # Allow factor up to 2.0x nominal homing speed so linear/cosine/cubic/quintic S-curves all pass,
    # while still catching uncontrolled snaps or missing velocity caps.
    home_peak_ceiling = _HOME_MAX_VEL_RAD_S * 2.0
    for j in ARM_JOINTS:
        assert max_vel[j] <= home_peak_ceiling, (
            f"{case_name} {j} peak vel {max_vel[j]:.3f} rad/s > {home_peak_ceiling:.3f}"
        )

    final_pose = slave.get_measured_joint_states()
    _assert_pose_close(final_pose, _pose(), HOME_POSITION_TOLERANCE_RAD, joints=ARM_JOINTS)

    # Torque must only be disabled after all 6 arm joints are confirmed within home tolerance
    assert slave.disable_events, f"{case_name}: expected torque disable after homing"
    for _t, pose_at_disable in slave.disable_events:
        _assert_pose_close(pose_at_disable, _pose(), HOME_POSITION_TOLERANCE_RAD, joints=ARM_JOINTS)


def test_golden_initial_alignment_from_near_limit_pose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Initial alignment across a wide workspace span stays smooth, bounded, and accurate."""
    start_pose = _near_limit_pose(0.08, gripper=-4.0)
    target_pose = _near_limit_pose(0.90, gripper=-0.4)
    vel_cap = 0.45
    ctrl, _lib, clock, slave = _setup_controller(
        tmp_path,
        monkeypatch,
        initial_pose=start_pose,
        keyframe_max_vel_rad_s=vel_cap,
    )

    ctrl.move_to_pose(target_pose, max_vel_rad_s=vel_cap)
    _run_ticks(ctrl, clock, lambda: ctrl.snapshot()["mode"] == "standby", max_sim_s=20.0)

    _assert_all_finite_and_in_limits(slave.commands)
    max_vel, _ = _max_velocities_and_steps(slave.commands, start_pose)
    for j in ARM_JOINTS:
        assert max_vel[j] <= vel_cap * 1.35 + 0.02, f"{j} vel {max_vel[j]:.3f} > cap"
    assert max_vel["gripper"] <= vel_cap * GRIPPER_RATIO * 1.35 + 0.05

    _assert_pose_close(slave.get_measured_joint_states(), target_pose, tol=0.02, joints=ALL_JOINTS)
    assert ctrl.snapshot()["slave_torque_enabled"] is True


# ---------------------------------------------------------------------------
# 2. Keyframe choreography smooth trajectory quality
# ---------------------------------------------------------------------------

def _build_golden_keyframe_cases() -> list[tuple[str, list[KeyframeSpec], Optional[tuple[int, dict[str, float], float]]]]:
    two_frame = [
        KeyframeSpec(joint_states=_pose(0.0, -0.3, -0.3, gripper=-0.2), move_duration_s=0.0, hold_duration_s=0.0),
        KeyframeSpec(joint_states=_pose(0.5, -0.8, -0.9, gripper=-0.2), move_duration_s=2.0, hold_duration_s=0.0),
    ]
    five_frame = [
        KeyframeSpec(joint_states=_pose(0.0, -0.2, -0.2, 0.0, 0.0, 0.0, -0.1), move_duration_s=0.0, hold_duration_s=0.0),
        KeyframeSpec(joint_states=_pose(0.4, -0.6, -0.7, 0.2, -0.2, 0.1, -0.5), move_duration_s=2.0, hold_duration_s=0.0),
        KeyframeSpec(joint_states=_pose(-0.3, -1.0, -1.2, -0.2, 0.3, -0.2, -1.2), move_duration_s=2.5, hold_duration_s=0.0),
        KeyframeSpec(joint_states=_pose(0.2, -0.7, -0.8, 0.4, -0.1, 0.3, -0.8), move_duration_s=2.0, hold_duration_s=0.0),
        KeyframeSpec(joint_states=_pose(0.0, -0.3, -0.3, 0.0, 0.0, 0.0, -0.1), move_duration_s=1.8, hold_duration_s=0.0),
    ]
    gripper_sweep = [
        KeyframeSpec(joint_states=_pose(0.1, -0.4, -0.5, gripper=-0.2), move_duration_s=0.0, hold_duration_s=0.0),
        KeyframeSpec(joint_states=_pose(0.1, -0.4, -0.5, gripper=-3.6), move_duration_s=2.5, hold_duration_s=0.0),
        KeyframeSpec(joint_states=_pose(0.2, -0.5, -0.6, gripper=-0.4), move_duration_s=2.5, hold_duration_s=0.0),
    ]
    hold_pose = _pose(0.35, -0.85, -0.95, 0.15, -0.1, 0.1, -1.0)
    with_hold = [
        KeyframeSpec(joint_states=_pose(0.0, -0.3, -0.3, gripper=-0.2), move_duration_s=0.0, hold_duration_s=0.0),
        KeyframeSpec(joint_states=hold_pose, move_duration_s=2.5, hold_duration_s=1.0),
        KeyframeSpec(joint_states=_pose(-0.2, -0.4, -0.4, gripper=-0.2), move_duration_s=2.5, hold_duration_s=0.0),
    ]
    return [
        ("two_frame_short", two_frame, None),
        ("five_frame_compound", five_frame, None),
        ("gripper_sweep", gripper_sweep, None),
        ("with_hold_segment", with_hold, (2, hold_pose, 1.0)),
    ]


@pytest.mark.parametrize("case_name,keyframes,hold_check", _build_golden_keyframe_cases())
def test_golden_keyframe_trajectory_quality(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    keyframes: list[KeyframeSpec],
    hold_check: Optional[tuple[int, dict[str, float], float]],
):
    """Compiled keyframe sequences play smoothly, obey velocity caps, hit endpoints, and return to standby."""
    vel_cap = 0.45
    start_pose = dict(keyframes[0].joint_states)
    end_pose = dict(keyframes[-1].joint_states)
    frames = compile_keyframes_to_frames(keyframes, update_rate_hz=30, max_vel_rad_s=vel_cap)

    ctrl, lib, clock, slave = _setup_controller(
        tmp_path,
        monkeypatch,
        initial_pose=start_pose,
        keyframe_max_vel_rad_s=vel_cap,
    )
    action = lib.create(frames=frames, name=case_name, default_play_mode="once")

    ctrl.start_playback(action.id, mode="once")
    _run_ticks(ctrl, clock, lambda: ctrl.snapshot()["mode"] == "standby", max_sim_s=20.0)

    _assert_all_finite_and_in_limits(slave.commands)
    max_vel, max_step = _max_velocities_and_steps(slave.commands, start_pose)

    arm_vel_limit = vel_cap * 1.15 + 0.02
    grip_vel_limit = vel_cap * GRIPPER_RATIO * 1.15 + 0.05
    for j in ARM_JOINTS:
        assert max_vel[j] <= arm_vel_limit, f"{case_name} {j} vel {max_vel[j]:.3f} > {arm_vel_limit:.3f}"
        # C0 continuity: no single-tick teleport jump
        assert max_step[j] <= arm_vel_limit * _DT + 1e-3, f"{case_name} {j} jump {max_step[j]:.4f} rad"
    assert max_vel["gripper"] <= grip_vel_limit, (
        f"{case_name} gripper vel {max_vel['gripper']:.3f} > {grip_vel_limit:.3f}"
    )

    # First and last delivered commands match start & end target poses accurately
    _assert_pose_close(slave.commands[0][1], start_pose, tol=0.02)
    _assert_pose_close(slave.commands[-1][1], end_pose, tol=0.02)
    assert ctrl.snapshot()["mode"] == "standby"

    if hold_check is not None:
        _kf_idx, expected_hold_pose, hold_s = hold_check
        near_hold_timestamps = [
            t
            for t, js in slave.commands
            if all(abs(js[j] - expected_hold_pose[j]) <= 0.015 for j in ALL_JOINTS)
        ]
        assert near_hold_timestamps, f"{case_name}: trajectory never reached hold pose"
        held_span = near_hold_timestamps[-1] - near_hold_timestamps[0]
        assert held_span >= hold_s * 0.85, f"{case_name}: hold span {held_span:.2f}s < {hold_s * 0.85:.2f}s"


# ---------------------------------------------------------------------------
# 3. Mid-motion emergency stop & fault injection safety
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("phase_kind", ["playback", "transition"])
def test_golden_mid_motion_estop_locks_zero_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase_kind: str,
):
    """Mid-motion pause() halts output immediately and rejects every motion/release request until resume()."""
    start_pose = _pose(0.0, -0.3, -0.3, gripper=-0.2)
    ctrl, lib, clock, slave = _setup_controller(
        tmp_path,
        monkeypatch,
        initial_pose=start_pose,
        mock_master=True,
    )
    action = lib.create(
        frames=[
            {"t": 0.0, "joint_states": start_pose},
            {"t": 2.0, "joint_states": _pose(0.8, -1.0, -1.1, gripper=-0.6)},
        ],
        name="estop_action",
        default_play_mode="once",
    )

    if phase_kind == "playback":
        ctrl.start_playback(action.id, mode="once")
        _run_ticks(ctrl, clock, lambda: ctrl.snapshot()["mode"] == "playback", max_sim_s=3.0)
        for _ in range(10):
            clock.advance(_DT)
            ctrl.step_once(_DT)
    else:
        ctrl.move_to_pose(_pose(1.0, -1.2, -1.3, gripper=-0.5), max_vel_rad_s=0.45)
        for _ in range(10):
            clock.advance(_DT)
            ctrl.step_once(_DT)
        assert ctrl.snapshot()["mode"] == "transition"

    assert slave.commands, "expected arm to be moving before pause()"
    ctrl.pause()
    assert ctrl.snapshot()["mode"] == "paused"
    count_at_pause = len(slave.commands)

    for _ in range(30):
        clock.advance(_DT)
        ctrl.step_once(_DT)
    assert len(slave.commands) == count_at_pause, "zero motor commands permitted after pause()"

    for rejected_call in (
        lambda: ctrl.start_playback(action.id, mode="once"),
        ctrl.home_and_disable,
        lambda: ctrl.move_to_pose(_pose(0.1, -0.2, -0.2), max_vel_rad_s=0.3),
        ctrl.enter_follow,
        lambda: ctrl.start_record("blocked"),
        ctrl.enter_standby,
        ctrl.release_hardware,
    ):
        with pytest.raises(ControllerError):
            rejected_call()
        assert ctrl.snapshot()["mode"] == "paused"
        assert len(slave.commands) == count_at_pause

    ctrl.resume()
    assert ctrl.snapshot()["mode"] == "standby"


@pytest.mark.parametrize(
    "bad_frame",
    [
        {"joint1": 0.6, "joint2": float("nan"), "joint3": -0.9, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": -0.3},
        {"joint1": 0.6, "joint2": -0.8, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": -0.3},  # missing joint3
    ],
    ids=["nan_joint2", "missing_joint3"],
)
def test_golden_playback_fault_injection_never_substitutes_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_frame: dict[str, float],
):
    """Missing or NaN joint during playback pauses immediately without ever emitting a 0.0 substitution."""
    safe_pose = _pose(0.6, -0.8, -0.9, 0.0, 0.0, 0.0, -0.3)
    ctrl, lib, clock, slave = _setup_controller(tmp_path, monkeypatch, initial_pose=safe_pose)
    action = lib.create(
        frames=[
            {"t": 0.0, "joint_states": safe_pose},
            {"t": 0.2, "joint_states": safe_pose},
            {"t": 0.25, "joint_states": bad_frame},
            {"t": 1.0, "joint_states": safe_pose},
        ],
        name="fault_action",
        default_play_mode="once",
    )

    ctrl.start_playback(action.id, mode="once")
    _run_ticks(ctrl, clock, lambda: ctrl.snapshot()["mode"] == "paused", max_sim_s=5.0)
    assert ctrl.snapshot()["last_error"] is not None

    _assert_all_finite_and_in_limits(slave.commands)
    for _t, js in slave.commands:
        assert abs(js["joint1"] - 0.6) <= 0.1
        assert abs(js["joint2"] - (-0.8)) <= 0.1
        assert abs(js["joint3"] - (-0.9)) <= 0.1


@pytest.mark.parametrize(
    "bad_master_pose",
    [
        {"joint1": 0.5, "joint2": float("nan"), "joint3": -0.8, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": -0.4},
        {"joint1": 0.5, "joint3": -0.8, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": -0.4},  # missing joint2
        {"joint1": float("inf"), "joint2": -0.7, "joint3": -0.8, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": -0.4},
    ],
    ids=["nan_joint2", "missing_joint2", "inf_joint1"],
)
def test_golden_follow_fault_injection_never_substitutes_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_master_pose: dict[str, float],
):
    """Missing/NaN/Inf master reading during follow pauses immediately with zero corrupted commands."""
    good_pose = _pose(0.5, -0.7, -0.8, 0.0, 0.0, 0.0, -0.4)
    current_master = {"pose": dict(good_pose)}
    ctrl, _lib, clock, slave = _setup_controller(
        tmp_path,
        monkeypatch,
        initial_pose=good_pose,
        master_provider=lambda: current_master["pose"],
    )

    ctrl.enter_follow()
    _run_ticks(ctrl, clock, lambda: ctrl.snapshot()["mode"] == "follow", max_sim_s=5.0)
    for _ in range(5):
        clock.advance(_DT)
        ctrl.step_once(_DT)

    # Inject faulty reading mid-follow
    current_master["pose"] = bad_master_pose
    clock.advance(_DT)
    ctrl.step_once(_DT)

    assert ctrl.snapshot()["mode"] == "paused"
    count_at_pause = len(slave.commands)
    for _ in range(10):
        clock.advance(_DT)
        ctrl.step_once(_DT)
    assert len(slave.commands) == count_at_pause

    _assert_all_finite_and_in_limits(slave.commands)
    for _t, js in slave.commands:
        assert abs(js["joint1"] - 0.5) <= 0.1
        assert abs(js["joint2"] - (-0.7)) <= 0.1
        assert abs(js["joint3"] - (-0.8)) <= 0.1


# ---------------------------------------------------------------------------
# 4. Showroom full Run lifecycle
# ---------------------------------------------------------------------------

def test_golden_showroom_full_run_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Full showroom trigger walks homing_start -> approach -> playing -> homing_end -> standby."""
    start_pose = _pose(0.8, -0.6, -0.7, 0.0, 0.0, 0.0, -0.25)
    end_action_pose = _pose(-0.5, -0.4, -0.5, 0.1, 0.0, 0.0, -0.6)
    ctrl, lib, clock, slave = _setup_controller(
        tmp_path,
        monkeypatch,
        initial_pose=start_pose,
        transition_max_vel_rad_s=1.0,
        max_joint_vel_rad_s=4.0,
    )
    action = lib.create(
        frames=[
            {"t": 0.0, "joint_states": _pose(0.45, -0.35, -0.4, 0.0, 0.0, 0.0, -0.25)},
            {"t": 1.0, "joint_states": _pose(-0.55, -0.9, -1.0, 0.2, -0.15, 0.1, -1.1)},
            {"t": 2.0, "joint_states": end_action_pose},
        ],
        name="展厅招手",
        default_play_mode="once",
    )
    lib.update(action.id, key="showcase_wave")

    run, dedup = ctrl.trigger_action("showcase_wave", "golden-showroom-001")
    assert dedup is False
    run_id = run["run_id"]
    expected_s = run["expected_duration_s"]
    assert expected_s > 0.0

    seen_phases: list[str] = [run["phase"]]
    t_start = clock.t
    for _ in range(int(math.ceil(25.0 / _DT))):
        clock.advance(_DT)
        ctrl.step_once(_DT)
        rec = ctrl.get_run(run_id)
        if rec["phase"] and seen_phases[-1] != rec["phase"]:
            seen_phases.append(rec["phase"])
        if rec["status"] != "running":
            break
    elapsed_s = clock.t - t_start

    final_run = ctrl.get_run(run_id)
    assert seen_phases == ["homing_start", "approach", "playing", "homing_end"]
    assert final_run["status"] == "completed"
    assert final_run["phase"] is None
    assert final_run["ended_at"] is not None

    snap = ctrl.snapshot()
    assert snap["mode"] == "standby"
    assert snap["slave_torque_enabled"] is True
    assert slave.disable_events == []

    _assert_all_finite_and_in_limits(slave.commands)
    max_vel, _ = _max_velocities_and_steps(slave.commands, start_pose)
    for j in ARM_JOINTS:
        assert max_vel[j] <= ctrl.cfg.max_joint_vel_rad_s + 1e-2, f"{j} vel {max_vel[j]:.3f} exceeded cap"

    # Total duration stays within a physically reasonable band around expected_duration_s
    assert 0.5 * expected_s <= elapsed_s <= 1.8 * expected_s + 1.0, (
        f"elapsed {elapsed_s:.2f}s out of reasonable band for expected {expected_s:.2f}s"
    )

    # Final arm pose is confirmed home while gripper keeps end-of-action position
    final_pose = slave.get_measured_joint_states()
    _assert_pose_close(final_pose, _pose(), HOME_POSITION_TOLERANCE_RAD, joints=ARM_JOINTS)
    assert math.isclose(final_pose["gripper"], end_action_pose["gripper"], abs_tol=0.02)


# ---------------------------------------------------------------------------
# 5. Built-in real recorded seed actions (J4012)
# ---------------------------------------------------------------------------

def test_golden_builtin_real_seed_actions_full_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Every built-in seed action passes safety check and runs full trigger lifecycle cleanly."""
    from backend.storage import DEFAULT_SEED_DIR
    from scripts.check_showcase_actions import check_actions

    ok, errors, _infos = check_actions(
        DEFAULT_SEED_DIR,
        required_keys=("wave", "dance"),
    )
    assert ok, f"Built-in seed actions failed safety check: {errors}"

    seed_files = sorted(DEFAULT_SEED_DIR.glob("*.json"))
    assert seed_files, "Expected built-in seed action files"

    for fp in seed_files:
        case_dir = tmp_path / fp.stem
        case_dir.mkdir()
        start_pose = _pose(0.8, -0.6, -0.7, 0.0, 0.0, 0.0, -0.25)
        ctrl, lib, clock, slave = _setup_controller(
            case_dir,
            monkeypatch,
            initial_pose=start_pose,
            transition_max_vel_rad_s=1.0,
            max_joint_vel_rad_s=4.0,
        )
        assert lib.seed_default_actions(DEFAULT_SEED_DIR) == len(seed_files)

        import json as _json
        key = _json.loads(fp.read_text(encoding="utf-8"))["key"]
        run, dedup = ctrl.trigger_action(key, f"golden-seed-{key}")
        assert dedup is False
        run_id = run["run_id"]
        expected_s = run["expected_duration_s"]
        assert expected_s > 0.0

        seen_phases: list[str] = [run["phase"]]
        for _ in range(int(math.ceil(40.0 / _DT))):
            clock.advance(_DT)
            ctrl.step_once(_DT)
            rec = ctrl.get_run(run_id)
            if rec["phase"] and seen_phases[-1] != rec["phase"]:
                seen_phases.append(rec["phase"])
            if rec["status"] != "running":
                break

        final_run = ctrl.get_run(run_id)
        assert final_run["status"] == "completed", f"{key} ended with {final_run}"
        assert seen_phases == ["homing_start", "approach", "playing", "homing_end"], (
            f"{key} phases={seen_phases}"
        )
        assert final_run["phase"] is None
        assert final_run["ended_at"] is not None

        snap = ctrl.snapshot()
        assert snap["mode"] == "standby"
        assert snap["slave_torque_enabled"] is True
        assert slave.disable_events == []

        _assert_all_finite_and_in_limits(slave.commands)
        max_vel, _ = _max_velocities_and_steps(slave.commands, start_pose)
        for j in ARM_JOINTS:
            assert max_vel[j] <= ctrl.cfg.max_joint_vel_rad_s + 1e-2, (
                f"{key} {j} vel {max_vel[j]:.3f} exceeded cap {ctrl.cfg.max_joint_vel_rad_s}"
            )

        final_pose = slave.get_measured_joint_states()
        _assert_pose_close(final_pose, _pose(), HOME_POSITION_TOLERANCE_RAD, joints=ARM_JOINTS)
