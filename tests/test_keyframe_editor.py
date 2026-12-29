"""Tests for Web Keyframe Editor (Beta): config/gating, auth, safety, S-curve compile, playback."""
from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import build_app
from backend.config import Config
from backend.controller import ARM_JOINTS, ALL_JOINTS, Controller
from backend.keyframes import (
    KeyframeValidationError,
    compile_keyframes_to_frames,
    compute_pose_transition_duration,
)
from backend.models import KeyframeSpec
from backend.pipermate import JOINT_RAD_LIMITS
from backend.storage import ActionLibrary
from scripts.check_showcase_actions import check_actions

ADMIN_TOKEN = "kf-admin-secret-001"
TRIGGER_TOKEN = "kf-trigger-secret-002"


def _make_cfg(tmp_path: Path, **overrides) -> Config:
    base = dict(
        master_port=None,
        slave_port=None,
        baudrate=921600,
        update_rate_hz=30,
        gripper_exist=True,
        mock=True,
        mock_slave=True,
        mock_master=False,  # slave-only by default for keyframe editor tests
        hardware_probe_interval_s=0.05,
        mode_lock_path=None,
        recordings_dir=tmp_path / "recordings",
        return_time_s=0.1,
        transition_time_s=0.1,
        follow_transition_time_s=0.1,
        queue_blend_time_s=0.1,
        loop_blend_time_s=0.1,
        end_hold_time_s=0.05,
        home_disable_time_s=0.1,
        record_filter_alpha=0.35,
        min_record_interval_s=0.01,
        min_joint_change_rad=0.003,
        safety_default_enabled=True,
        max_joint_vel_rad_s=4.0,
        transition_max_vel_rad_s=0.9,
        spike_threshold_rad=1.5,
        recover_blend_time_s=0.1,
        auto_play_action=None,
        auto_play_delay_s=0.1,
        ws_push_hz=20,
        keyframe_max_vel_rad_s=0.45,
        disable_keyframe_editor=False,
        seed_default_actions=False,
    )
    base.update(overrides)
    return Config(**base)


def _zero_pose(**overrides: float) -> dict[str, float]:
    pose = {k: 0.0 for k in ALL_JOINTS}
    pose.update(overrides)
    return pose


def _wait_state(client: TestClient, predicate, timeout_s: float = 4.0, headers: dict | None = None) -> dict:
    deadline = time.monotonic() + timeout_s
    last: dict = {}
    while time.monotonic() < deadline:
        r = client.get("/api/state", headers=headers or {})
        assert r.status_code == 200
        last = r.json()
        if predicate(last):
            return last
        time.sleep(0.03)
    raise AssertionError(f"State did not reach predicate within {timeout_s}s; last={last!r}")


# ---------------------------------------------------------------------------
# 1. Config & Feature Flag / Double Gating
# ---------------------------------------------------------------------------

def test_config_from_env_keyframe_defaults_and_clamping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REBOT_KEYFRAME_MAX_VEL", raising=False)
    monkeypatch.delenv("REBOT_DISABLE_KEYFRAME_EDITOR", raising=False)
    cfg = Config.from_env()
    assert cfg.keyframe_max_vel_rad_s == pytest.approx(0.45)
    assert cfg.disable_keyframe_editor is False

    monkeypatch.setenv("REBOT_KEYFRAME_MAX_VEL", "9.9")
    monkeypatch.setenv("REBOT_DISABLE_KEYFRAME_EDITOR", "1")
    cfg2 = Config.from_env()
    assert cfg2.keyframe_max_vel_rad_s == pytest.approx(2.0)
    assert cfg2.disable_keyframe_editor is True

    monkeypatch.setenv("REBOT_KEYFRAME_MAX_VEL", "0.001")
    cfg3 = Config.from_env()
    assert cfg3.keyframe_max_vel_rad_s == pytest.approx(0.05)


def test_feature_flag_default_off_persistence_and_backend_403_gate(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    app = build_app(cfg)
    with TestClient(app) as client:
        _wait_state(client, lambda s: s["mode"] == "standby" and s["slave_connected"])

        # Default disabled
        s = client.get("/api/settings").json()
        assert s["keyframe_editor_enabled"] is False
        assert s["keyframe_editor_locked"] is False

        # Both write endpoints strictly return 403 when disabled
        r_pose = client.post("/api/arm/pose", json={"joint_states": _zero_pose(joint1=0.1)})
        assert r_pose.status_code == 403
        assert r_pose.json()["code"] == "KEYFRAME_EDITOR_DISABLED"

        r_create = client.post(
            "/api/actions/from-keyframes",
            json={
                "name": "blocked",
                "keyframes": [
                    {"joint_states": _zero_pose(), "move_duration_s": 0.0, "hold_duration_s": 0.1},
                    {"joint_states": _zero_pose(joint1=0.1), "move_duration_s": 1.0, "hold_duration_s": 0.1},
                ],
            },
        )
        assert r_create.status_code == 403
        assert r_create.json()["code"] == "KEYFRAME_EDITOR_DISABLED"

        # Enable via PATCH /api/settings -> persists to disk and survives unrelated settings update
        r_en = client.patch("/api/settings", json={"keyframe_editor_enabled": True})
        assert r_en.status_code == 200
        assert r_en.json()["keyframe_editor_enabled"] is True
        assert r_en.json()["keyframe_editor_locked"] is False

        r_delay = client.patch("/api/settings", json={"auto_play_delay_s": 5.0})
        assert r_delay.status_code == 200
        assert r_delay.json()["keyframe_editor_enabled"] is True

        raw_disk = json.loads((cfg.recordings_dir / "settings.json").read_text(encoding="utf-8"))
        assert raw_disk["keyframe_editor_enabled"] is True
        assert "keyframe_editor_locked" not in raw_disk
        assert "keyframe_max_vel_rad_s" not in raw_disk

    # Restart app with same recordings_dir -> persisted True still active
    app2 = build_app(_make_cfg(tmp_path))
    with TestClient(app2) as client2:
        assert client2.get("/api/settings").json()["keyframe_editor_enabled"] is True


def test_settings_exposes_readonly_keyframe_max_vel_without_persisting(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, keyframe_max_vel_rad_s=0.30)
    app = build_app(cfg)
    with TestClient(app) as client:
        _wait_state(client, lambda s: s["mode"] == "standby")

        s_get = client.get("/api/settings").json()
        assert s_get["keyframe_max_vel_rad_s"] == pytest.approx(0.30)

        # PATCH returns runtime keyframe_max_vel_rad_s and does not persist it to settings.json
        s_patch = client.patch(
            "/api/settings",
            json={"keyframe_editor_enabled": True, "keyframe_max_vel_rad_s": 1.8},
        )
        assert s_patch.status_code == 200
        assert s_patch.json()["keyframe_editor_enabled"] is True
        assert s_patch.json()["keyframe_max_vel_rad_s"] == pytest.approx(0.30)

        raw_disk = json.loads((cfg.recordings_dir / "settings.json").read_text(encoding="utf-8"))
        assert "keyframe_max_vel_rad_s" not in raw_disk
        assert "keyframe_editor_locked" not in raw_disk


def test_server_env_hard_lock_blocks_toggle_and_endpoints(tmp_path: Path) -> None:
    # Pre-seed settings.json with keyframe_editor_enabled=True to prove env lock overrides disk
    lib = ActionLibrary(tmp_path / "recordings")
    lib.update_settings(keyframe_editor_enabled=True)

    cfg = _make_cfg(tmp_path, disable_keyframe_editor=True)
    app = build_app(cfg)
    with TestClient(app) as client:
        _wait_state(client, lambda s: s["mode"] == "standby")

        s = client.get("/api/settings").json()
        assert s["keyframe_editor_locked"] is True
        assert s["keyframe_editor_enabled"] is False

        r_patch = client.patch("/api/settings", json={"keyframe_editor_enabled": True})
        assert r_patch.status_code == 403
        body = r_patch.json()
        assert body["code"] == "KEYFRAME_EDITOR_LOCKED"
        assert "REBOT_DISABLE_KEYFRAME_EDITOR" in body["message"]

        r_pose = client.post("/api/arm/pose", json={"joint_states": _zero_pose(joint1=0.1)})
        assert r_pose.status_code == 403
        assert r_pose.json()["code"] == "KEYFRAME_EDITOR_DISABLED"

        r_create = client.post(
            "/api/actions/from-keyframes",
            json={
                "keyframes": [
                    {"joint_states": _zero_pose(), "move_duration_s": 0.0, "hold_duration_s": 0.1},
                    {"joint_states": _zero_pose(joint1=0.1), "move_duration_s": 1.0, "hold_duration_s": 0.1},
                ],
            },
        )
        assert r_create.status_code == 403
        assert r_create.json()["code"] == "KEYFRAME_EDITOR_DISABLED"


# ---------------------------------------------------------------------------
# 2. Auth Matrix (Token Mode)
# ---------------------------------------------------------------------------

def test_token_auth_enforced_on_keyframe_endpoints(tmp_path: Path) -> None:
    cfg = _make_cfg(
        tmp_path,
        admin_token=ADMIN_TOKEN,
        trigger_token=TRIGGER_TOKEN,
        require_auth=True,
    )
    app = build_app(cfg)
    admin_hdr = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
    trigger_hdr = {"Authorization": f"Bearer {TRIGGER_TOKEN}"}

    with TestClient(app) as client:
        _wait_state(client, lambda s: s["mode"] == "standby", headers=admin_hdr)

        # Enable feature flag as admin
        assert client.patch("/api/settings", json={"keyframe_editor_enabled": True}, headers=admin_hdr).status_code == 200

        pose_payload = {"joint_states": _zero_pose(joint1=0.05)}
        kf_payload = {
            "name": "auth-test",
            "keyframes": [
                {"joint_states": _zero_pose(), "move_duration_s": 0.0, "hold_duration_s": 0.1},
                {"joint_states": _zero_pose(joint1=0.1), "move_duration_s": 1.0, "hold_duration_s": 0.1},
            ],
        }

        for path, payload in (("/api/arm/pose", pose_payload), ("/api/actions/from-keyframes", kf_payload)):
            r_unauth = client.post(path, json=payload)
            assert r_unauth.status_code == 401
            assert r_unauth.json()["code"] == "UNAUTHORIZED"

            r_trig = client.post(path, json=payload, headers=trigger_hdr)
            assert r_trig.status_code == 403
            assert r_trig.json()["code"] == "FORBIDDEN"

            r_admin = client.post(path, json=payload, headers=admin_hdr)
            assert r_admin.status_code == 200


# ---------------------------------------------------------------------------
# 3. Controller move_to_pose Safety & State Machine
# ---------------------------------------------------------------------------

def test_move_to_pose_slave_only_transition_retarget_and_gripper_default(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False, keyframe_max_vel_rad_s=0.45)
    app = build_app(cfg)
    with TestClient(app) as client:
        _wait_state(client, lambda s: s["mode"] == "standby" and s["slave_connected"] and not s["master_connected"])
        client.patch("/api/settings", json={"keyframe_editor_enabled": True})

        # Set an initial gripper angle first
        r1 = client.post("/api/arm/pose", json={"joint_states": _zero_pose(joint1=0.08, gripper=-0.5)})
        assert r1.status_code == 200
        snap1 = r1.json()
        assert snap1["mode"] == "transition"
        assert snap1["transition_kind"] == "to_pose"

        # Wait until transition completes cleanly back to standby
        settled = _wait_state(client, lambda s: s["mode"] == "standby", timeout_s=3.0)
        assert settled["joint_states"]["joint1"] == pytest.approx(0.08, abs=1e-2)
        assert settled["joint_states"]["gripper"] == pytest.approx(-0.5, abs=1e-2)

        # Omit gripper -> must preserve current gripper (-0.5) while moving J1
        pose_no_grip = {j: 0.0 for j in ARM_JOINTS}
        pose_no_grip["joint1"] = 0.16
        r2 = client.post("/api/arm/pose", json={"joint_states": pose_no_grip})
        assert r2.status_code == 200
        assert r2.json()["transition_kind"] == "to_pose"

        # Retarget mid-transition to joint1=0.22
        pose_no_grip["joint1"] = 0.22
        r3 = client.post("/api/arm/pose", json={"joint_states": pose_no_grip})
        assert r3.status_code == 200
        assert r3.json()["mode"] == "transition"
        assert r3.json()["transition_kind"] == "to_pose"

        settled2 = _wait_state(client, lambda s: s["mode"] == "standby", timeout_s=3.0)
        assert settled2["joint_states"]["joint1"] == pytest.approx(0.22, abs=1e-2)
        assert settled2["joint_states"]["gripper"] == pytest.approx(-0.5, abs=1e-2)


def test_move_to_pose_rejects_invalid_poses_and_unsafe_modes(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=True)
    app = build_app(cfg)
    with TestClient(app) as client:
        _wait_state(client, lambda s: s["mode"] == "standby" and s["slave_connected"])
        client.patch("/api/settings", json={"keyframe_editor_enabled": True})

        # Missing arm joint (never substitute 0.0)
        missing = _zero_pose()
        missing.pop("joint3")
        assert client.post("/api/arm/pose", json={"joint_states": missing}).status_code == 422

        # Bool / non-finite values
        assert client.post("/api/arm/pose", json={"joint_states": {**_zero_pose(), "joint1": True}}).status_code == 422
        assert client.post("/api/arm/pose", json={"joint_states": {**_zero_pose(), "joint2": "0.1"}}).status_code == 422

        # Out of soft limit (arm & gripper)
        lo_j2, hi_j2 = JOINT_RAD_LIMITS["joint2"]
        assert client.post("/api/arm/pose", json={"joint_states": _zero_pose(joint2=hi_j2 + 0.05)}).status_code == 422
        assert client.post("/api/arm/pose", json={"joint_states": _zero_pose(joint2=lo_j2 - 0.05)}).status_code == 422
        assert client.post("/api/arm/pose", json={"joint_states": _zero_pose(gripper=0.1)}).status_code == 422

        # Unknown joint key & extra top-level field
        assert client.post("/api/arm/pose", json={"joint_states": {**_zero_pose(), "joint9": 0.0}}).status_code == 422
        assert client.post("/api/arm/pose", json={"joint_states": _zero_pose(), "extra": 1}).status_code == 422

        # E-stop interrupts active move_to_pose and locks out subsequent move_to_pose
        r_move = client.post("/api/arm/pose", json={"joint_states": _zero_pose(joint1=1.2)})
        assert r_move.status_code == 200
        assert r_move.json()["mode"] == "transition"

        r_pause = client.post("/api/pause")
        assert r_pause.status_code == 200
        assert r_pause.json()["mode"] == "paused"

        r_blocked_paused = client.post("/api/arm/pose", json={"joint_states": _zero_pose(joint1=0.1)})
        assert r_blocked_paused.status_code == 409

        # Resume -> back to standby
        assert client.post("/api/resume").json()["mode"] == "standby"

        # Released rejects move_to_pose
        assert client.post("/api/hardware/release").json()["mode"] == "released"
        assert client.post("/api/arm/pose", json={"joint_states": _zero_pose(joint1=0.1)}).status_code == 409

        # Reclaim & unplug slave -> offline rejects move_to_pose
        client.post("/api/hardware/claim")
        _wait_state(client, lambda s: s["mode"] == "standby")
        client.post("/api/mock/hardware", json={"slave": False})
        _wait_state(client, lambda s: s["mode"] == "offline")
        assert client.post("/api/arm/pose", json={"joint_states": _zero_pose(joint1=0.1)}).status_code == 409


def test_move_to_pose_re_enables_torque_after_home_disable(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False)
    app = build_app(cfg)
    with TestClient(app) as client:
        _wait_state(client, lambda s: s["mode"] == "standby" and s["slave_torque_enabled"])
        client.patch("/api/settings", json={"keyframe_editor_enabled": True})

        assert client.post("/api/arm/home-disable").status_code == 200
        _wait_state(client, lambda s: s["mode"] == "standby" and not s["slave_torque_enabled"], timeout_s=3.0)

        r = client.post("/api/arm/pose", json={"joint_states": _zero_pose(joint1=0.12)})
        assert r.status_code == 200
        assert r.json()["slave_torque_enabled"] is True
        settled = _wait_state(client, lambda s: s["mode"] == "standby", timeout_s=3.0)
        assert settled["joint_states"]["joint1"] == pytest.approx(0.12, abs=1e-2)


def test_move_to_pose_concurrent_standby_race_does_not_rewind_pose(tmp_path: Path) -> None:
    """Two concurrent move_to_pose calls starting from standby must not let the
    second-to-commit request overwrite last_output_joint_states with a stale pose."""
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False)
    lib = ActionLibrary(cfg.recordings_dir)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()
    assert ctrl.mode == "standby"

    entered_read = threading.Event()
    release_first = threading.Event()
    orig_read = ctrl._read_measured_pose_for_start
    call_count = 0

    def _racy_read(fallback_js: dict[str, float]) -> dict[str, float]:
        nonlocal call_count
        call_count += 1
        pose = orig_read(fallback_js)
        if call_count == 1:
            entered_read.set()
            assert release_first.wait(timeout=3.0), "test timed out waiting to resume first request"
        return pose

    ctrl._read_measured_pose_for_start = _racy_read  # type: ignore[method-assign]

    errors: list[BaseException] = []

    def _run_first() -> None:
        try:
            ctrl.move_to_pose(_zero_pose(joint1=0.6))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_run_first)
    t1.start()
    assert entered_read.wait(timeout=2.0)

    # Second request starts while first is paused outside lock, enters to_pose,
    # and control loop advances last_output_joint_states to joint1=0.25.
    ctrl.move_to_pose(_zero_pose(joint1=0.5))
    with ctrl.lock:
        assert ctrl.mode == "transition"
        assert ctrl.transition_kind == "to_pose"
        ctrl.last_output_joint_states = _zero_pose(joint1=0.25)

    # Let the first request finish committing; it must re-sample 0.25 rather than rewinding to 0.0
    release_first.set()
    t1.join(timeout=3.0)
    assert not t1.is_alive()
    assert errors == []

    with ctrl.lock:
        assert ctrl.mode == "transition"
        assert ctrl.transition_kind == "to_pose"
        assert ctrl.transition_from_js is not None
        assert ctrl.transition_from_js["joint1"] == pytest.approx(0.25)
        assert ctrl.last_output_joint_states is not None
        assert ctrl.last_output_joint_states["joint1"] == pytest.approx(0.25)
        assert ctrl.transition_to_js is not None
        assert ctrl.transition_to_js["joint1"] == pytest.approx(0.6)


# ---------------------------------------------------------------------------
# 4. Keyframe Compiler, Speed Validation, check_showcase_actions & Playback
# ---------------------------------------------------------------------------

def test_pose_transition_duration_respects_scurve_peak_factor() -> None:
    a = _zero_pose()
    b = _zero_pose(joint1=0.9)
    # 1.5 * 0.9 / 0.45 = 3.0s
    assert compute_pose_transition_duration(a, b, max_vel_rad_s=0.45) == pytest.approx(3.0)

    c = _zero_pose(gripper=-2.7)
    # 1.5 * 2.7 / (0.45 * 6) = 1.5s
    assert compute_pose_transition_duration(a, c, max_vel_rad_s=0.45) == pytest.approx(1.5)

    # Minimum duration floor
    assert compute_pose_transition_duration(a, a, max_vel_rad_s=0.45) == pytest.approx(0.15)


def test_compile_keyframes_rejects_too_fast_and_passes_showcase_validator(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False, keyframe_max_vel_rad_s=0.45)
    app = build_app(cfg)
    with TestClient(app) as client:
        _wait_state(client, lambda s: s["mode"] == "standby")
        client.patch("/api/settings", json={"keyframe_editor_enabled": True})

        # Segment delta = 0.9 rad on J1 -> needs 1.5 * 0.9 / 0.45 = 3.0s; 1.0s must be rejected with 422
        too_fast = {
            "name": "太快的动作",
            "keyframes": [
                {"joint_states": _zero_pose(), "move_duration_s": 0.0, "hold_duration_s": 0.1},
                {"joint_states": _zero_pose(joint1=0.9), "move_duration_s": 1.0, "hold_duration_s": 0.2},
            ],
        }
        r_fast = client.post("/api/actions/from-keyframes", json=too_fast)
        assert r_fast.status_code == 422
        err = r_fast.json()
        assert err["code"] == "SEGMENT_TOO_FAST"
        assert err["min_safe_duration_s"] == pytest.approx(3.0, abs=0.02)
        assert "3.00s" in err["message"]

        # Gripper too fast: delta = 2.7 rad -> needs 1.5 * 2.7 / (0.45 * 6) = 1.5s; 0.5s rejected
        grip_fast = {
            "keyframes": [
                {"joint_states": _zero_pose(), "move_duration_s": 0.0, "hold_duration_s": 0.0},
                {"joint_states": _zero_pose(gripper=-2.7), "move_duration_s": 0.5, "hold_duration_s": 0.1},
            ],
        }
        r_gfast = client.post("/api/actions/from-keyframes", json=grip_fast)
        assert r_gfast.status_code == 422
        assert r_gfast.json()["code"] == "SEGMENT_TOO_FAST"
        assert r_gfast.json()["min_safe_duration_s"] == pytest.approx(1.5, abs=0.02)

        # Valid 3-keyframe action using safe durations
        valid_req = {
            "name": "安全关键帧挥手",
            "default_play_mode": "once",
            "keyframes": [
                {"joint_states": _zero_pose(), "move_duration_s": 0.0, "hold_duration_s": 0.1},
                {
                    "joint_states": _zero_pose(joint1=0.3, joint2=-0.3, gripper=-1.2),
                    "move_duration_s": 1.2,
                    "hold_duration_s": 0.2,
                },
                {"joint_states": _zero_pose(), "move_duration_s": 1.2, "hold_duration_s": 0.1},
            ],
        }
        r_ok = client.post("/api/actions/from-keyframes", json=valid_req)
        assert r_ok.status_code == 200
        meta = r_ok.json()
        assert meta["name"] == "安全关键帧挥手"
        assert meta["duration_s"] == pytest.approx(0.1 + 1.2 + 0.2 + 1.2 + 0.1, abs=1e-3)
        assert meta["frame_count"] >= 70

        # Assign a showroom key so check_showcase_actions validates the full action
        r_key = client.patch(f"/api/actions/{meta['id']}", json={"key": "wave_kf"})
        assert r_key.status_code == 200

        ok, errors, infos = check_actions(
            cfg.recordings_dir,
            required_keys=("wave_kf",),
            max_vel_rad_s=0.45 + 1e-3,
            max_step_rad=cfg.spike_threshold_rad,
        )
        assert ok, f"check_showcase_actions failed: {errors}"
        assert errors == []
        assert len(infos) == 1

        # Verify actual playback works smoothly in slave-only mode and returns to standby
        r_play = client.post(f"/api/actions/{meta['id']}/play", json={"mode": "once"})
        assert r_play.status_code == 200
        _wait_state(client, lambda s: s["mode"] == "playback", timeout_s=3.0)
        _wait_state(client, lambda s: s["mode"] == "standby", timeout_s=6.0)


def test_compile_keyframes_edge_cases() -> None:
    # < 2 frames rejected
    with pytest.raises(KeyframeValidationError):
        compile_keyframes_to_frames(
            [KeyframeSpec(joint_states=_zero_pose(), move_duration_s=0.0, hold_duration_s=0.1)]
        )

    # S-curve velocity check across every adjacent pair of compiled frames
    frames = compile_keyframes_to_frames(
        [
            KeyframeSpec(joint_states=_zero_pose(), move_duration_s=0.0, hold_duration_s=0.0),
            KeyframeSpec(joint_states=_zero_pose(joint1=0.45, gripper=-2.7), move_duration_s=1.5, hold_duration_s=0.2),
        ],
        update_rate_hz=30,
        max_vel_rad_s=0.45,
    )
    assert frames[0]["t"] == 0.0
    for i in range(1, len(frames)):
        dt = frames[i]["t"] - frames[i - 1]["t"]
        assert dt > 0.0
        for j in ARM_JOINTS:
            vel = abs(frames[i]["joint_states"][j] - frames[i - 1]["joint_states"][j]) / dt
            assert vel <= 0.45 + 1e-4
        gvel = abs(frames[i]["joint_states"]["gripper"] - frames[i - 1]["joint_states"]["gripper"]) / dt
        assert gvel <= 0.45 * 6.0 + 1e-4
