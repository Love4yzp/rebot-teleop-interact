"""Regression tests for pre-hardware safety review fixes (items 1–9).

Every test here is designed to expose real defects present at commit 68e42d9
and verify the fixes strictly offline with REBOT_MOCK=1 or fake serial doubles.
"""
from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app import build_app
from backend.config import Config
from backend.controller import ALL_JOINTS, ARM_JOINTS, Controller, SlaveArm, TriggerError
from backend.pipermate import PiPER_MateAgilex, clamp_joint_states_rad, probe_master_port
from backend.storage import ActionLibrary
from scripts import check_showcase_actions


def _make_cfg(tmp_path: Path, **overrides) -> Config:
    base = dict(
        master_port=None,
        slave_port=None,
        baudrate=921600,
        update_rate_hz=50,
        gripper_exist=True,
        mock=True,
        mock_slave=True,
        mock_master=False,
        hardware_probe_interval_s=0.05,
        mode_lock_path=None,
        recordings_dir=tmp_path,
        return_time_s=0.06,
        transition_time_s=0.05,
        follow_transition_time_s=0.06,
        queue_blend_time_s=0.04,
        loop_blend_time_s=0.04,
        end_hold_time_s=0.02,
        home_disable_time_s=0.05,
        record_filter_alpha=0.35,
        min_record_interval_s=0.01,
        min_joint_change_rad=0.001,
        safety_default_enabled=True,
        max_joint_vel_rad_s=4.0,
        transition_max_vel_rad_s=2.0,
        spike_threshold_rad=1.5,
        recover_blend_time_s=0.05,
        auto_play_action=None,
        auto_play_delay_s=1.0,
        ws_push_hz=25,
    )
    base.update(overrides)
    return Config(**base)


def _pose(j1: float = 0.0, j2: float = 0.0, j3: float = 0.0, gripper: float = 0.0) -> dict[str, float]:
    return {
        "joint1": j1,
        "joint2": j2,
        "joint3": j3,
        "joint4": 0.0,
        "joint5": 0.0,
        "joint6": 0.0,
        "gripper": gripper,
    }


def _make_action(lib: ActionLibrary, name: str, key: str | None = None, start_j1: float = 0.4, end_j1: float = 0.4, duration: float = 0.1):
    act = lib.create(
        frames=[
            {"t": 0.0, "joint_states": _pose(start_j1)},
            {"t": duration / 2, "joint_states": _pose(start_j1)},
            {"t": duration, "joint_states": _pose(end_j1)},
        ],
        name=name,
    )
    if key is not None:
        act = lib.update(act.id, key=key)
    return act


# ---------------------------------------------------------------------------
# Item 1 (P0): Planning origin vs _apply_safety baseline
# ---------------------------------------------------------------------------

def test_p0_1_trigger_syncs_baseline_small_delta(tmp_path: Path):
    """P0-1: Measured 0.4 vs stale last_output 0.8 (delta > 0.133 rad/tick) must emit from 0.4, not 0.6667."""
    lib = ActionLibrary(tmp_path)
    _make_action(lib, "舞", key="dance", start_j1=0.4, end_j1=0.4)
    ctrl = Controller(_make_cfg(tmp_path, update_rate_hz=30, max_joint_vel_rad_s=4.0), lib)
    ctrl.probe_hardware_once()

    # Start away from zero so homing_start plans from measured 0.4
    ctrl.slaves[0]._pose = _pose(0.4)
    ctrl.last_output_joint_states = _pose(0.8)  # stale command baseline

    sent: list[dict[str, float]] = []
    orig_send = ctrl.slaves[0].send_joint_states

    def rec_send(js):
        sent.append(dict(js))
        orig_send(js)

    ctrl.slaves[0].send_joint_states = rec_send
    run, _ = ctrl.trigger_action("dance", "p0-1-small")
    assert run["phase"] == "homing_start"
    assert math.isclose(ctrl.snapshot()["joint_states"]["joint1"], 0.4, abs_tol=1e-6)

    ctrl.step_once(1.0 / 30.0)
    assert sent
    assert sent[0]["joint1"] <= 0.41, f"Expected first frame near measured 0.4, got {sent[0]['joint1']}"


def test_p0_1_trigger_syncs_baseline_large_delta_no_spike_pause(tmp_path: Path):
    """P0-1: Measured 0.0 vs stale last_output 2.0 (> 1.5 rad spike) must not trip safety_gate."""
    lib = ActionLibrary(tmp_path)
    _make_action(lib, "舞", key="dance", start_j1=0.05, end_j1=0.05)
    ctrl = Controller(_make_cfg(tmp_path, spike_threshold_rad=1.5), lib)
    ctrl.probe_hardware_once()

    ctrl.slaves[0]._pose = _pose(0.0)
    ctrl.last_output_joint_states = _pose(2.0)

    sent: list[dict[str, float]] = []
    orig_send = ctrl.slaves[0].send_joint_states

    def rec_send(js):
        sent.append(dict(js))
        orig_send(js)

    ctrl.slaves[0].send_joint_states = rec_send
    run, _ = ctrl.trigger_action("dance", "p0-1-large")
    assert run["phase"] == "approach"
    ctrl.step_once(1.0 / 30.0)
    assert len(sent) == 1
    assert ctrl.snapshot()["mode"] == "transition"
    assert abs(sent[0]["joint1"]) < 0.1


@pytest.mark.parametrize("entry", ["play", "home_disable", "follow", "record"])
@pytest.mark.parametrize("stale_j1", [0.8, 2.0])
def test_p0_1_web_entries_refresh_outside_lock_and_sync_baseline(tmp_path: Path, entry: str, stale_j1: float):
    """P0-1: Web entries from standby refresh measured pose outside controller.lock and sync baseline."""
    lib = ActionLibrary(tmp_path)
    act = _make_action(lib, "网页", key=None, start_j1=0.4, end_j1=0.4)
    ctrl = Controller(_make_cfg(tmp_path, mock_master=(entry in ("follow", "record"))), lib)
    ctrl.probe_hardware_once()

    measured_j1 = 0.4 if stale_j1 == 0.8 else 0.0
    ctrl.slaves[0]._pose = _pose(measured_j1)
    ctrl.last_output_joint_states = _pose(stale_j1)

    lock_was_free: list[bool] = []
    orig_refresh = ctrl.slaves[0].refresh_and_get_measured_joint_states

    def checked_refresh(**kwargs):
        acq = ctrl.lock.acquire(blocking=False)
        lock_was_free.append(acq)
        if acq:
            ctrl.lock.release()
        return orig_refresh(**kwargs)

    ctrl.slaves[0].refresh_and_get_measured_joint_states = checked_refresh

    if entry == "play":
        ctrl.start_playback_queue([act.id], mode="once")
    elif entry == "home_disable":
        ctrl.home_and_disable()
    elif entry == "follow":
        ctrl.enter_follow()
    else:
        ctrl.start_record("rec")

    sent: list[dict[str, float]] = []
    orig_send = ctrl.slaves[0].send_joint_states

    def rec_send(js):
        sent.append(dict(js))
        orig_send(js)

    ctrl.slaves[0].send_joint_states = rec_send

    assert lock_was_free and all(lock_was_free), "measured pose refresh must run outside controller.lock"
    assert math.isclose(ctrl.snapshot()["joint_states"]["joint1"], measured_j1, abs_tol=1e-6)

    ctrl.step_once(1.0 / 30.0)
    assert len(sent) == 1
    assert ctrl.snapshot()["mode"] == "transition"
    assert abs(sent[0]["joint1"] - measured_j1) <= 0.15


# ---------------------------------------------------------------------------
# Item 2 (P0): Stale frames after stop/pause & cross-run isolation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cancel_op", ["stop", "pause"])
def test_p0_2_stale_frame_after_stop_or_pause_not_sent(tmp_path: Path, cancel_op: str):
    """P0-2: Frame produced before stop/pause must not be sent afterward."""
    lib = ActionLibrary(tmp_path)
    _make_action(lib, "舞", key="dance", start_j1=0.05, end_j1=0.05)
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    run, _ = ctrl.trigger_action("dance", f"p0-2-{cancel_op}")

    sent: list[dict] = []
    ctrl.slaves[0].send_joint_states = lambda pose: sent.append(dict(pose))

    # Concurrency hook: inject stop/pause in the exact window between frame
    # generation and _send_safely inside step_once(), which cannot be hit
    # deterministically from a single thread using public methods alone.
    orig_send_safely = ctrl._send_safely

    def racy_send_safely(target_js, dt, source, expected_epoch=None):
        if cancel_op == "stop":
            ctrl.stop_playback()
        else:
            ctrl.pause()
        return orig_send_safely(target_js, dt, source=source, expected_epoch=expected_epoch)

    ctrl._send_safely = racy_send_safely  # type: ignore[method-assign]
    ctrl.step_once(0.02)
    assert sent == []
    assert ctrl.get_run(run["run_id"])["status"] == "stopped"


def test_p0_2_stop_and_immediate_retrigger_drops_stale_frame(tmp_path: Path):
    """P0-2: Stale NaN/spike frame from run1 after stop + retrigger must be dropped and never affect run2."""
    lib = ActionLibrary(tmp_path)
    _make_action(lib, "舞", key="dance", start_j1=0.05, end_j1=0.05)
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    r1, _ = ctrl.trigger_action("dance", "p0-2-r1")

    sent: list[dict] = []
    ctrl.slaves[0].send_joint_states = lambda pose: sent.append(dict(pose))
    r2_holder: list[dict] = []

    # Concurrency hook: inject stop + immediate retrigger + stale NaN frame in
    # the exact window between frame generation and _send_safely inside step_once().
    orig_send_safely = ctrl._send_safely

    def racy_stale_nan(target_js, dt, source, expected_epoch=None):
        ctrl.stop_playback()
        r2, _ = ctrl.trigger_action("dance", "p0-2-r2")
        r2_holder.append(r2)
        stale_bad = _pose(float("nan"))
        return orig_send_safely(stale_bad, dt, source=source, expected_epoch=expected_epoch)

    ctrl._send_safely = racy_stale_nan  # type: ignore[method-assign]
    ctrl.step_once(0.02)
    assert r2_holder
    r2 = r2_holder[0]
    assert r2["run_id"] != r1["run_id"]
    assert sent == []
    assert ctrl.snapshot()["mode"] == "transition"
    assert ctrl.get_run(r1["run_id"])["status"] == "stopped"
    assert ctrl.get_run(r2["run_id"])["status"] == "running"


def test_p0_2_stale_exception_after_stop_retrigger_ignored(tmp_path: Path):
    """P0-2: Non-serial exception from run1's stale in-flight send must be discarded and leave run2 running."""
    lib = ActionLibrary(tmp_path)
    _make_action(lib, "舞", key="dance", start_j1=0.05, end_j1=0.05)
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    r1, _ = ctrl.trigger_action("dance", "p0-2-ex-r1")

    entered = threading.Event()
    release = threading.Event()
    orig_send = ctrl.slaves[0].send_joint_states

    def failing_send(_js):
        entered.set()
        release.wait(timeout=3.0)
        raise RuntimeError("stale boom")

    ctrl.slaves[0].send_joint_states = failing_send
    t = threading.Thread(target=ctrl.step_once, args=(0.02,))
    t.start()
    assert entered.wait(timeout=2.0)

    ctrl.stop_playback()
    ctrl.slaves[0].send_joint_states = orig_send
    r2, _ = ctrl.trigger_action("dance", "p0-2-ex-r2")
    release.set()
    t.join(timeout=3.0)

    assert ctrl.get_run(r1["run_id"])["status"] == "stopped"
    assert ctrl.get_run(r2["run_id"])["status"] == "running"
    assert ctrl.snapshot()["mode"] == "transition"


# ---------------------------------------------------------------------------
# Item 3 (P0): Non-serial exception pauses controller and halts motion
# ---------------------------------------------------------------------------

def test_p0_3_non_serial_send_exception_enters_paused_and_stops_sending(tmp_path: Path):
    """P0-3: Non-serial exception in active motion must mark run failed, pause, and emit zero further frames."""
    lib = ActionLibrary(tmp_path)
    _make_action(lib, "舞", key="dance", start_j1=0.05, end_j1=0.05, duration=0.5)
    ctrl = Controller(_make_cfg(tmp_path, update_rate_hz=50), lib)
    ctrl.probe_hardware_once()

    calls = 0
    failed_once = threading.Event()

    def boom_on_first(_js):
        nonlocal calls
        calls += 1
        failed_once.set()
        raise RuntimeError("unexpected driver fault")

    ctrl.slaves[0].send_joint_states = boom_on_first
    run, _ = ctrl.trigger_action("dance", "p0-3-boom")

    thread = threading.Thread(target=ctrl.run, daemon=True)
    thread.start()
    try:
        assert failed_once.wait(timeout=2.0)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and ctrl.mode != "paused":
            time.sleep(0.01)
        assert ctrl.mode == "paused"
        assert ctrl.get_run(run["run_id"])["status"] == "failed"
        calls_at_pause = calls
        time.sleep(0.35)  # longer than old 0.2s retry loop sleep
        assert calls == calls_at_pause, f"Controller kept sending after pause: {calls_at_pause} -> {calls}"
    finally:
        ctrl.request_shutdown()
        thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# Item 4 (P0): Hard switch REBOT_DISABLE_AUTO_PLAY=1
# ---------------------------------------------------------------------------

def test_p0_4_disable_auto_play_hard_switch(tmp_path: Path):
    """P0-4: REBOT_DISABLE_AUTO_PLAY=1 blocks both settings.json and env auto-play; default unchanged."""
    lib = ActionLibrary(tmp_path)
    act = _make_action(lib, "自播", key="dance")
    lib.update_settings(auto_play_enabled=True, auto_play_action_ids=[act.id], auto_play_delay_s=1.0)

    # Hard switch ON: blocks both env and settings.json
    ctrl_off = Controller(
        _make_cfg(tmp_path, auto_play_action=act.id, disable_auto_play=True),
        lib,
    )
    ctrl_off.probe_hardware_once()
    assert ctrl_off.snapshot()["auto_play_countdown_s"] is None
    assert ctrl_off.mode == "standby"

    # Hard switch OFF (default): preserves existing behavior
    ctrl_on = Controller(
        _make_cfg(tmp_path, auto_play_action=act.id, disable_auto_play=False),
        lib,
    )
    ctrl_on.probe_hardware_once()
    assert ctrl_on.snapshot()["auto_play_countdown_s"] is not None

    # Showroom compose enables hard switch
    compose = (Path(__file__).resolve().parent.parent / "deploy" / "docker-compose.showroom.yml").read_text(
        encoding="utf-8"
    )
    assert 'REBOT_DISABLE_AUTO_PLAY: "1"' in compose


# ---------------------------------------------------------------------------
# Item 5 (P0): np.float32 handling & SlaveArm.safe_shutdown measured pose
# ---------------------------------------------------------------------------

class _FakeSerial:
    def __init__(self, port, baudrate, timeout=0.5):
        self.port = port
        self.is_open = True

    def close(self):
        self.is_open = False


class _NpFloat32MotorControl:
    def __init__(self, ser, *, respond_ids=None, positions=None):
        self.serial_ = ser
        self.respond_ids = set(range(1, 8)) if respond_ids is None else set(respond_ids)
        self.positions = positions or {sid: np.float32(-0.05 * sid) for sid in range(1, 8)}
        self.sent: list[tuple] = []

    def addMotor(self, m):
        pass

    def disable(self, m):
        pass

    def switchControlMode(self, m, mode):
        return True

    def enable(self, m):
        pass

    def refresh_motor_status(self, m):
        if m.SlaveID in self.respond_ids:
            m.state_q = np.float32(self.positions[m.SlaveID])

    def recv(self):
        pass

    def control_Pos_Vel(self, m, pos, vel):
        self.sent.append(("pos_vel", m.SlaveID, pos, vel))
        self.positions[m.SlaveID] = np.float32(pos)
        if m.SlaveID in self.respond_ids:
            m.state_q = np.float32(pos)

    def control_pos_force(self, m, pos, vel, force):
        self.sent.append(("pos_force", m.SlaveID, pos, vel, force))
        self.positions[m.SlaveID] = np.float32(pos)
        if m.SlaveID in self.respond_ids:
            m.state_q = np.float32(pos)


def test_p0_5_np_float32_across_controller_and_pipermate():
    """P0-5: np.float32 motor/servo readings must be accepted; bool/NaN/inf rejected."""
    mc_holder: list[_NpFloat32MotorControl] = []

    def make_mc(ser):
        mc = _NpFloat32MotorControl(ser)
        mc_holder.append(mc)
        return mc

    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch("backend.controller.MotorControl", make_mc),
        patch("backend.controller.time.sleep"),
    ):
        arm = SlaveArm("/dev/ttyACM0")
        arm.setup()
        measured = arm.get_measured_joint_states()
        assert set(measured.keys()) == set(ALL_JOINTS)
        arm.check_health()
        for sid in range(1, 8):
            mc_holder[0].positions[sid] = np.float32(0.02)
            arm.motors[sid - 1].state_q = np.float32(0.02)
        arm.disable_at_home()
        assert arm.torque_enabled is False

    # clamp_joint_states_rad accepts np.float32, rejects bool/NaN/inf
    clamped = clamp_joint_states_rad({
        "joint1": np.float32(0.25),
        "joint2": True,
        "joint3": np.float32("nan"),
        "joint4": np.float32("inf"),
    })
    assert list(clamped.keys()) == ["joint1"] and math.isclose(clamped["joint1"], 0.25, abs_tol=1e-5)

    # pipermate probe & reader accept np.float32
    class _NpStarai:
        def __init__(self, port, baud):
            self.uart = SimpleNamespace(dtr=True, rts=True)
            self.servos = {i: SimpleNamespace(angle_monitor=None) for i in range(7)}
            self.write = {"Stop_On_Control_Mode": lambda *a: None}
            self.sync_read = {
                "Monitor": lambda ids: {k: SimpleNamespace(current_position=np.float32(5.0)) for k in ids}
            }

        def openPort(self):
            pass

        def closePort(self):
            pass

        def reset_multi_turn_angle(self, sid):
            pass

    with patch("backend.pipermate.StaraiPortHandler", _NpStarai):
        assert probe_master_port("/dev/ttyUSB0") is True
        master = PiPER_MateAgilex("/dev/ttyUSB0")
        js = master.get_fashionstar_joint_states()
        assert set(js.keys()) == set(ALL_JOINTS)


def test_p0_5_safe_shutdown_no_motion_when_pose_unreadable_and_ignores_stale_from_js():
    """P0-5: safe_shutdown refuses to move/disable when pose unreadable, and ignores stale from_js."""
    # Case 1: motors don't answer -> zero commands, torque stays enabled
    mc_dead = _NpFloat32MotorControl(None, respond_ids=range(1, 8))
    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch("backend.controller.MotorControl", return_value=mc_dead),
        patch("backend.controller.time.sleep"),
    ):
        arm = SlaveArm("/dev/ttyACM0")
        arm.setup()
        mc_dead.respond_ids.clear()
        mc_dead.sent.clear()
        with pytest.raises(RuntimeError, match="无响应|实测"):
            arm.safe_shutdown(from_js=_pose(0.0))
        assert mc_dead.sent == []
        assert arm.torque_enabled is True

    # Case 2: measured joint3 = -3.0, stale from_js = 0.0 -> must plan >= 125 steps for 3.0 rad
    mc_far = _NpFloat32MotorControl(None, respond_ids=range(1, 8))
    mc_far.positions = {sid: np.float32(0.0) for sid in range(1, 8)}
    mc_far.positions[3] = np.float32(-3.0)
    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch("backend.controller.MotorControl", return_value=mc_far),
        patch("backend.controller.time.sleep"),
    ):
        arm2 = SlaveArm("/dev/ttyACM0")
        arm2.setup()
        mc_far.sent.clear()
        arm2.safe_shutdown(from_js=_pose(0.0), min_duration=2.0, max_vel_rad_s=0.6)
        assert len(mc_far.sent) >= 125 * 7
        assert arm2.torque_enabled is False


# ---------------------------------------------------------------------------
# Item 6 & 7 (P1): Shutdown join timeout & Dockerfile scripts copy
# ---------------------------------------------------------------------------

def test_p1_6_and_p1_7_app_join_timeout_and_dockerfile_scripts():
    """P1-6 & P1-7: app.py joins controller thread >= 25s; Dockerfile copies scripts/."""
    root = Path(__file__).resolve().parent.parent
    app_src = (root / "backend" / "app.py").read_text(encoding="utf-8")
    assert "thread.join(timeout=25.0)" in app_src

    dockerfile = (root / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY scripts/ ./scripts/" in dockerfile


# ---------------------------------------------------------------------------
# Item 8 (P1): check_showcase_actions.py new rules (positive + negative each)
# ---------------------------------------------------------------------------

def _write_raw_action(actions_dir: Path, name: str, payload: dict) -> Path:
    actions_dir.mkdir(parents=True, exist_ok=True)
    fp = actions_dir / f"{name}.json"
    fp.write_text(json.dumps(payload), encoding="utf-8")
    return fp


def _base_action_payload(aid: str, key: str) -> dict:
    return {
        "id": aid,
        "name": aid,
        "key": key,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "default_play_mode": "once",
        "duration_s": 0.5,
        "frames": [
            {"t": 0.0, "joint_states": _pose(0.0)},
            {"t": 0.5, "joint_states": _pose(0.5)},
        ],
    }


def test_p1_8_check_showcase_new_rules(tmp_path: Path):
    """P1-8: Each new check_showcase_actions rule has one passing and one failing case."""
    ad = tmp_path / "actions"

    # Baseline passing pair (matches default required keys: wave,dance)
    dance_p = _write_raw_action(ad, "dance", _base_action_payload("dance", "dance"))
    _write_raw_action(ad, "wave", _base_action_payload("wave", "wave"))
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 0

    # 1. First frame t in [0.0, 0.05]
    p = _base_action_payload("dance", "dance")
    p["frames"][0]["t"] = 0.05
    dance_p.write_text(json.dumps(p), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 0
    for bad_t in (-0.01, 0.06):
        p["frames"][0]["t"] = bad_t
        dance_p.write_text(json.dumps(p), encoding="utf-8")
        assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 1

    # 2. ACTION_KEY_RE format
    p = _base_action_payload("dance", "dance")
    p["key"] = "dance_01"
    dance_p.write_text(json.dumps(p), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path), "--required-keys", "dance_01,wave"]) == 0
    p["key"] = "Bad-Key"
    dance_p.write_text(json.dumps(p), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path), "--required-keys", "Bad-Key,wave"]) == 1

    # 3. ActionLibrary._read / ActionMeta loadable (missing id caught!)
    p = _base_action_payload("dance", "dance")
    del p["id"]
    dance_p.write_text(json.dumps(p), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 1

    # 4. Adjacent arm step <= spike_threshold_rad (even when dt makes velocity <= 4.0!)
    p = _base_action_payload("dance", "dance")
    p["frames"][1] = {"t": 1.0, "joint_states": _pose(1.5)}  # step=1.5 ok, vel=1.5 ok
    dance_p.write_text(json.dumps(p), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 0
    p["frames"][1] = {"t": 1.0, "joint_states": _pose(1.6)}  # step=1.6 > 1.5, vel=1.6 <= 4.0
    dance_p.write_text(json.dumps(p), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 1

    # 5. Gripper velocity limit (max_vel * 6.0 = 24.0 rad/s)
    p = _base_action_payload("dance", "dance")
    p["frames"][1] = {"t": 0.1, "joint_states": _pose(0.0, gripper=-2.4)}  # vel = 24.0 ok
    dance_p.write_text(json.dumps(p), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 0
    p["frames"][1] = {"t": 0.1, "joint_states": _pose(0.0, gripper=-2.5)}  # vel = 25.0 > 24.0
    dance_p.write_text(json.dumps(p), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 1


# ---------------------------------------------------------------------------
# Item 9 (P2): CORS OPTIONS preflight for allowlisted origins only
# ---------------------------------------------------------------------------

def test_p2_9_cors_preflight_allowed_only_for_allowlisted_origin(tmp_path: Path):
    """P2-9: AuthMiddleware allows genuine CORS OPTIONS preflight only for allowlisted origins."""
    cfg = _make_cfg(
        tmp_path,
        admin_token="adm-preflight-tok",
        trigger_token="trg-preflight-tok",
        require_auth=True,
        allowed_origins=("http://panel.example:3000",),
    )
    app = build_app(cfg)
    with TestClient(app) as client:
        ok = client.options(
            "/api/trigger",
            headers={
                "Origin": "http://panel.example:3000",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert ok.status_code == 200
        assert ok.headers.get("access-control-allow-origin") == "http://panel.example:3000"

        # Unlisted origin -> 401
        bad_orig = client.options(
            "/api/trigger",
            headers={
                "Origin": "http://evil.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert bad_orig.status_code == 401

        # Missing Access-Control-Request-Method -> 401
        no_acrm = client.options(
            "/api/trigger",
            headers={"Origin": "http://panel.example:3000"},
        )
        assert no_acrm.status_code == 401
