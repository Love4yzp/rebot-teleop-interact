"""Headless teleop / record / playback controller with standby-first state machine,
independent master/slave auto-online supervision, serialized hardware I/O, and
all-mode motion safety.

Modes:
    offline             waiting for slave arm; web/WS stays online
    standby             default ready state (slave only required); safe to play actions
    transition          adaptive S-curve blend (to_action / to_follow / to_record / to_home / to_pose)
    playback            playing single action or multi-action queue (loop or once)
    follow              master → slave 30Hz teleop (requires master + slave)
    record              follow + filtered sampling into action library
    return_to_follow    after "once" playback from follow: slow blend → live master pose
    paused              emergency stop / spike lockout; slave holds pose
    released            serial ports cleanly released for external programs
"""
from __future__ import annotations

import fcntl
import logging
import math
import os
import threading
import time
import uuid
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

import serial
import serial.tools.list_ports

from .config import Config
from .keyframes import (
    KeyframeValidationError,
    compute_pose_transition_duration,
    validate_pose,
)
from .models import Action, ControllerMode, PlayMode, RunPhase, RunStatus, TransitionKind
from .pipermate import (
    PiPER_MateAgilex,
    clamp_joint_states_rad,
    is_finite_real,
    probe_master_port,
)
from .storage import ActionLibrary
from .u2can.DM_CAN import (
    Control_Type,
    DM_Motor_Type,
    Motor,
    MotorControl,
)

log = logging.getLogger(__name__)

ARM_JOINTS = ("joint1", "joint2", "joint3", "joint4", "joint5", "joint6")
ALL_JOINTS = (*ARM_JOINTS, "gripper")
# 0.08 rad (~4.6°) tolerates minor gravity sag on J2/J3 while proving arm is at home.
# Gripper (0x07, low-torque force control, -6x ratio) is excluded so a missing or
# mechanically stopped gripper never blocks arm torque disable.
HOME_POSITION_TOLERANCE_RAD = 0.08
_ACTIVE_MOTION_WINDOW_S = 0.25
_SLAVE_FEEDBACK_TIMEOUT_S = 1.0


def _require_home_pose(measured: dict[str, float]) -> None:
    bad = [
        f"{joint}={measured.get(joint, math.nan):.3f}"
        for joint in ARM_JOINTS
        if not is_finite_real(measured.get(joint))
        or abs(float(measured[joint])) > HOME_POSITION_TOLERANCE_RAD
    ]
    if bad:
        raise RuntimeError(f"未确认从臂回零到位，保持使能 ({', '.join(bad)})")


def _is_at_home(measured: dict[str, float]) -> bool:
    return all(
        is_finite_real(measured.get(joint))
        and abs(float(measured[joint])) <= HOME_POSITION_TOLERANCE_RAD
        for joint in ARM_JOINTS
    )


def _home_target_keeping_gripper(from_js: dict[str, float]) -> dict[str, float]:
    target = {k: 0.0 for k in ALL_JOINTS}
    grip = from_js.get("gripper")
    if is_finite_real(grip):
        target["gripper"] = float(grip)
    return clamp_joint_states_rad(target)

# Cooldown before re-probing a CH340 port that did not answer as a FashionStar leader
_MASTER_PROBE_COOLDOWN_S = 15.0


# ---------------------------------------------------------------------------
# Port detection (supports stable symlinks, by-path, CH343, and CH340 probe)
# ---------------------------------------------------------------------------

def _realpath_or_raw(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def detect_slave_port(preferred_slave: Optional[str] = None) -> Optional[str]:
    """Find the B601-DM slave serial port (HDSC CDC or CH343 on ReTerminal DM).

    When ``preferred_slave`` is explicitly configured, never fall back to
    scanning unrelated serial devices.
    """
    if preferred_slave:
        return preferred_slave if os.path.exists(preferred_slave) else None

    ports = list(serial.tools.list_ports.comports())
    candidates = [
        p.device
        for p in ports
        if (p.manufacturer or "").upper() == "HDSC"
        or (p.product or "").upper().startswith("CDC")
        or (p.vid == 0x2E88 and p.pid == 0x4603)
        or "CH343" in (p.device or "").upper()
        or "CH343" in (p.product or "").upper()
    ]
    if not candidates:
        return None
    if len(candidates) > 1:
        log.warning("Slave: %d candidates found, picking %s", len(candidates), candidates[0])
    return candidates[0]


def detect_master_port(
    preferred_master: Optional[str] = None,
    exclude_port: Optional[str] = None,
    probe: bool = True,
    failed_cooldowns: Optional[dict[str, float]] = None,
    baudrate: Optional[int] = None,
) -> Optional[tuple[str, int]]:
    """Find the reBot Arm 102 leader port (CH340), disambiguating multiple CH340s
    via read-only FashionStar servo probing with failure backoff.

    When ``preferred_master`` is explicitly configured (or ``none``), never fall
    back to scanning unrelated CH340 devices.
    """
    exclude_real = _realpath_or_raw(exclude_port)
    now = time.monotonic()
    baudrates = (baudrate,) if baudrate else (1_000_000, 115_200)

    def _detect_baud(dev: str) -> Optional[int]:
        for candidate_baud in baudrates:
            if not probe or probe_master_port(dev, candidate_baud):
                return candidate_baud
        return None

    def _on_cooldown(dev: str) -> bool:
        if failed_cooldowns is None:
            return False
        until = failed_cooldowns.get(dev)
        return until is not None and now < until

    def _mark_failed(dev: str) -> None:
        if failed_cooldowns is not None:
            failed_cooldowns[dev] = now + _MASTER_PROBE_COOLDOWN_S

    if preferred_master:
        if preferred_master.strip().lower() == "none":
            return None
        if not os.path.exists(preferred_master):
            return None
        if _realpath_or_raw(preferred_master) == exclude_real:
            return None
        if _on_cooldown(preferred_master):
            return None
        matched_baud = _detect_baud(preferred_master)
        if matched_baud is not None:
            if failed_cooldowns is not None:
                failed_cooldowns.pop(preferred_master, None)
            return preferred_master, matched_baud
        _mark_failed(preferred_master)
        return None

    ports = list(serial.tools.list_ports.comports())
    candidates = [
        p.device
        for p in ports
        if p.vid == 0x1A86
        and p.pid == 0x7523
        and _realpath_or_raw(p.device) != exclude_real
    ]
    # Drop stale cooldown entries for ports that were unplugged so replug probes immediately
    if failed_cooldowns is not None:
        present = set(candidates)
        for stale in [k for k in list(failed_cooldowns) if k not in present and k != preferred_master]:
            failed_cooldowns.pop(stale, None)

    if not candidates:
        return None

    for dev in candidates:
        if _on_cooldown(dev):
            continue
        matched_baud = _detect_baud(dev)
        if matched_baud is not None:
            if failed_cooldowns is not None:
                failed_cooldowns.pop(dev, None)
            return dev, matched_baud
        _mark_failed(dev)
    return None


# ---------------------------------------------------------------------------
# Slave arm wrapper (thread-safe serialized serial I/O + response verification)
# ---------------------------------------------------------------------------

class SlaveArm:
    def __init__(
        self,
        port: str,
        baudrate: int = 921600,
        name: str = "slave_1",
        gripper_force: int = 350,
    ):
        self.port = port
        self.baudrate = baudrate
        self.name = name
        self.gripper_force = max(50, min(5000, int(gripper_force)))
        self._io_lock = threading.RLock()
        self.serial_device: Optional[serial.Serial] = None
        self.motor_control: Optional[MotorControl] = None
        self.motors: list[Motor] = []
        self.torque_enabled: bool = False
        self._closed: bool = False
        self._last_send_ts: float = 0.0
        self._last_feedback_ts: list[float] = [0.0] * 7

    def setup(self) -> dict[str, float]:
        """Open CAN bridge, verify real motor responses, enable all 7 motors,
        and return measured initial pose (never fabricated all-zeros).
        """
        with self._io_lock:
            self._closed = False
            self.serial_device = serial.Serial(self.port, self.baudrate, timeout=0.5)
            motors = [
                Motor(DM_Motor_Type.DM4340, 0x01, 0x11),
                Motor(DM_Motor_Type.DM4340, 0x02, 0x12),
                Motor(DM_Motor_Type.DM4340, 0x03, 0x13),
                Motor(DM_Motor_Type.DM4310, 0x04, 0x14),
                Motor(DM_Motor_Type.DM4310, 0x05, 0x15),
                Motor(DM_Motor_Type.DM4310, 0x06, 0x16),
                Motor(DM_Motor_Type.DM4310, 0x07, 0x17),
            ]
            self.motor_control = MotorControl(self.serial_device)
            for m in motors:
                self.motor_control.addMotor(m)
            self.motors = motors

            # Verify real motor responses BEFORE enabling torque (guards against
            # 24V power-off / disconnected CAN bus where USB bridge still enumerates).
            measured = self._refresh_and_verify_locked(require_arm_joints=True)
            self.enable_all()
            # Re-read fresh pose after enable
            measured = self._refresh_and_verify_locked(require_arm_joints=True)
            log.info("[%s] initialized & verified on %s (measured=%s)", self.name, self.port, measured)
            return measured

    def _refresh_and_verify_locked(self, require_arm_joints: bool) -> dict[str, float]:
        if not self.motor_control or len(self.motors) < 7:
            raise RuntimeError("Slave motors not initialized")

        # Mark state_q with NaN sentinel so we can distinguish genuine CAN replies
        # from Motor.__init__'s default 0.0.
        for m in self.motors:
            m.state_q = float("nan")

        for _attempt in range(3):
            for m in self.motors:
                if math.isfinite(m.state_q):
                    continue
                self.motor_control.refresh_motor_status(m)
                time.sleep(0.01)
                self.motor_control.recv()
            if all(math.isfinite(self.motors[i].state_q) for i in range(6)):
                break
            time.sleep(0.02)
            self.motor_control.recv()

        missing_arm = [
            f"joint{i + 1}(id=0x{self.motors[i].SlaveID:02x})"
            for i in range(6)
            if not math.isfinite(self.motors[i].state_q)
        ]
        if require_arm_joints and missing_arm:
            raise RuntimeError(
                f"从臂电机无响应（请检查 24V 供电与 CAN 线）: {', '.join(missing_arm)}"
            )

        now = time.monotonic()
        out: dict[str, float] = {}
        for i in range(6):
            q = self.motors[i].state_q
            if math.isfinite(q):
                out[f"joint{i + 1}"] = float(q)
                self._last_feedback_ts[i] = now
        grip_q = self.motors[6].state_q
        if math.isfinite(grip_q):
            out["gripper"] = float(grip_q)
            self._last_feedback_ts[6] = now
        else:
            log.warning("[%s] gripper (id=0x07) did not respond during refresh; defaulting to 0.0", self.name)
            out["gripper"] = 0.0
        return clamp_joint_states_rad(out)

    def enable_all(self) -> None:
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                return
            for idx, motor in enumerate(self.motors):
                self.motor_control.disable(motor)
                mode = Control_Type.Torque_Pos if idx == 6 else Control_Type.POS_VEL
                ok = self.motor_control.switchControlMode(motor, mode)
                if not ok and idx < 6:
                    raise RuntimeError(
                        f"电机 joint{idx + 1} (id=0x{motor.SlaveID:02x}) 切换控制模式失败，请检查供电"
                    )
                self.motor_control.enable(motor)
                time.sleep(0.002)
            self.torque_enabled = True

    def disable_all(self) -> None:
        with self._io_lock:
            if self._closed or not self.motor_control or not self.motors:
                self.torque_enabled = False
                return
            for motor in self.motors:
                try:
                    self.motor_control.disable(motor)
                    time.sleep(0.002)
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] disable id=%d failed: %s", self.name, motor.SlaveID, e)
            self.torque_enabled = False

    def refresh_and_get_measured_joint_states(self, require_arm_joints: bool = False) -> dict[str, float]:
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                return {}
            return self._refresh_and_verify_locked(require_arm_joints=require_arm_joints)

    def check_health(
        self,
        active_window_s: float = _ACTIVE_MOTION_WINDOW_S,
        feedback_timeout_s: float = _SLAVE_FEEDBACK_TIMEOUT_S,
    ) -> None:
        """Verify slave motor liveness without stalling active motion.

        During active motion (`send_joint_states` running within `active_window_s`),
        each `control_Pos_Vel` already triggers `recv()` on the CAN bus; verify those
        passive feedback timestamps instead of holding `_io_lock` for 70-270 ms.
        When idle, actively poll `refresh_motor_status` to catch 24V power loss.
        """
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                raise RuntimeError("从臂未初始化或已关闭")
            now = time.monotonic()
            if self._last_send_ts > 0.0 and (now - self._last_send_ts) <= active_window_s:
                stale = [
                    f"joint{i + 1}(id=0x{self.motors[i].SlaveID:02x})"
                    for i in range(6)
                    if (now - self._last_feedback_ts[i]) > feedback_timeout_s
                ]
                if stale:
                    raise RuntimeError(
                        f"从臂运动中电机反馈超时（请检查 24V 供电与 CAN 线）: {', '.join(stale)}"
                    )
                return
            measured = self._refresh_and_verify_locked(require_arm_joints=True)
            if not all(joint in measured for joint in ARM_JOINTS):
                raise RuntimeError("从臂电机反馈不完整")

    def disable_at_home(self) -> None:
        with self._io_lock:
            if self._closed:
                raise RuntimeError("从臂已断开，无法确认回零")
            measured = self._refresh_and_verify_locked(require_arm_joints=True)
            _require_home_pose(measured)
            self.disable_all()

    def send_joint_states(self, js: dict[str, float], abort_check=None) -> bool:
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                return False
            # Hard invariant: never substitute 0.0 for missing/non-finite joints.
            for k in ALL_JOINTS:
                v = js.get(k)
                if not is_finite_real(v):
                    raise ValueError(f"Refusing to send incomplete/non-finite joint {k!r}: {v!r}")
            if abort_check is not None and abort_check():
                return False
            prev_q = [self.motors[i].state_q for i in range(6)]
            for i in range(6):
                self.motors[i].state_q = float("nan")
            self.motor_control.control_Pos_Vel(self.motors[0], js["joint1"], 15)
            time.sleep(0.0005)
            self.motor_control.control_Pos_Vel(self.motors[1], js["joint2"], 15)
            time.sleep(0.0005)
            self.motor_control.control_Pos_Vel(self.motors[2], js["joint3"], 15)
            time.sleep(0.0005)
            self.motor_control.control_Pos_Vel(self.motors[3], js["joint4"], 15)
            time.sleep(0.0005)
            self.motor_control.control_Pos_Vel(self.motors[4], js["joint5"], 15)
            time.sleep(0.0005)
            self.motor_control.control_Pos_Vel(self.motors[5], js["joint6"], 15)
            time.sleep(0.0005)
            self.motor_control.control_pos_force(self.motors[6], js["gripper"], 2000, self.gripper_force)
            now = time.monotonic()
            self._last_send_ts = now
            for i in range(6):
                if is_finite_real(self.motors[i].state_q):
                    self._last_feedback_ts[i] = now
                else:
                    self.motors[i].state_q = prev_q[i]
            return True

    def recover(self) -> dict[str, float]:
        """Re-handshake all motors after a single CAN/power line was reconnected."""
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                return {}
            log.warning("[%s] recover: re-enabling all motors", self.name)
            for motor in self.motors:
                try:
                    self.motor_control.disable(motor)
                    time.sleep(0.005)
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] disable id=%d failed: %s", self.name, motor.SlaveID, e)
            for idx, motor in enumerate(self.motors):
                try:
                    mode = Control_Type.Torque_Pos if idx == 6 else Control_Type.POS_VEL
                    self.motor_control.switchControlMode(motor, mode)
                    self.motor_control.enable(motor)
                    time.sleep(0.005)
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] re-enable id=%d failed: %s", self.name, motor.SlaveID, e)
            self.torque_enabled = True
            measured = self._refresh_and_verify_locked(require_arm_joints=False)
            log.info("[%s] recover done (measured=%s)", self.name, measured)
            return measured

    def get_measured_joint_states(self) -> dict[str, float]:
        with self._io_lock:
            if not self.motors:
                return {}
            out: dict[str, float] = {}
            for i in range(min(6, len(self.motors))):
                val = getattr(self.motors[i], "state_q", None)
                if is_finite_real(val):
                    out[f"joint{i + 1}"] = float(val)
            if len(self.motors) > 6:
                val = getattr(self.motors[6], "state_q", None)
                if is_finite_real(val):
                    out["gripper"] = float(val)
            return clamp_joint_states_rad(out)

    def safe_shutdown(
        self,
        from_js: Optional[dict[str, float]] = None,
        min_duration: float = 2.0,
        max_vel_rad_s: float = 0.6,
        settle_s: float = 0.35,
    ) -> None:
        """Adaptive slow return to zero pose using freshly measured pose + settle wait before disabling torque.

        Never substitutes 0.0 for missing/unreadable arm joints; keeps torque enabled on read failure.
        """
        _ = from_js  # intentionally ignored: always plan from fresh measured hardware state
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                return
            try:
                if not self.torque_enabled:
                    self.disable_all()
                    return
                measured = self._refresh_and_verify_locked(require_arm_joints=True)
                missing = [k for k in ARM_JOINTS if not is_finite_real(measured.get(k))]
                if missing:
                    raise RuntimeError(
                        f"无法读取从臂完整实测位姿，中止回零并保持使能 ({', '.join(missing)})"
                    )
                current_arm = [float(measured[k]) for k in ARM_JOINTS]
                grip_valid = is_finite_real(self.motors[6].state_q)
                current_grip = float(measured["gripper"]) if grip_valid else None
                max_delta = max(abs(v) for v in current_arm)
                duration = max(min_duration, max_delta / max(0.1, max_vel_rad_s))
                steps = max(20, int(duration * 25))
                dt = duration / steps
                log.info(
                    "[%s] safe shutdown: slow zero over %.2fs (max_delta=%.2f rad) → settle %.2fs → disable",
                    self.name, duration, max_delta, settle_s,
                )

                for step in range(1, steps + 1):
                    a = step / steps
                    a = a * a * (3 - 2 * a)
                    for i in range(6):
                        pos = current_arm[i] * (1.0 - a)
                        self.motor_control.control_Pos_Vel(self.motors[i], pos, 0.8)
                        time.sleep(0.001)
                    if current_grip is not None:
                        grip = current_grip * (1.0 - a)
                        self.motor_control.control_pos_force(self.motors[6], grip, 1000, 200)
                    time.sleep(dt)

                if settle_s > 0:
                    time.sleep(settle_s)
                self.disable_at_home()
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] safe_shutdown error: %s", self.name, e)
                raise

    def close(self) -> None:
        with self._io_lock:
            self._closed = True
            try:
                if self.serial_device is not None and self.serial_device.is_open:
                    self.serial_device.close()
                    log.info("[%s] serial closed", self.name)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] close failed: %s", self.name, e)


# ---------------------------------------------------------------------------
# Mock master / slave — mirrors real SlaveArm invariants faithfully
# ---------------------------------------------------------------------------

class MockMaster:
    """Stand-in for PiPER_MateAgilex. Returns a deterministic, clamped wave."""

    def __init__(self, gripper_exist: bool = True):
        self.port = "<mock-master>"
        self.gripper_exist = gripper_exist
        self._t0 = time.monotonic()

    def get_fashionstar_joint_states(self) -> dict[str, float]:
        t = time.monotonic() - self._t0
        js: dict[str, float] = {
            "joint1": 0.7 * math.sin(2 * math.pi * t / 8.0),
            "joint2": -0.6 + 0.45 * math.sin(2 * math.pi * t / 6.5 + 1.0),
            "joint3": -0.7 + 0.5 * math.sin(2 * math.pi * t / 5.5 + 2.0),
            "joint4": 0.5 * math.sin(2 * math.pi * t / 7.0 + 0.5),
            "joint5": 0.4 * math.sin(2 * math.pi * t / 4.5 + 1.5),
            "joint6": 0.4 * math.sin(2 * math.pi * t / 5.0 + 2.5),
            "gripper": -0.8 + 0.5 * math.sin(2 * math.pi * t / 9.0),
        }
        return clamp_joint_states_rad(js)

    def close(self) -> None:
        pass


class MockSlave:
    """Stand-in for SlaveArm enforcing the same 7-axis completeness check."""

    def __init__(self, name: str = "mock_slave_1"):
        self.name = name
        self.port = "<mock-slave>"
        self._io_lock = threading.RLock()
        self.torque_enabled: bool = False
        self._pose: dict[str, float] = {k: 0.0 for k in ALL_JOINTS}

    def setup(self) -> dict[str, float]:
        with self._io_lock:
            self.torque_enabled = True
            log.info("[%s] mock slave initialized (no serial I/O)", self.name)
            return dict(self._pose)

    def enable_all(self) -> None:
        with self._io_lock:
            self.torque_enabled = True

    def disable_all(self) -> None:
        with self._io_lock:
            self.torque_enabled = False

    def refresh_and_get_measured_joint_states(self, require_arm_joints: bool = False) -> dict[str, float]:
        with self._io_lock:
            return dict(self._pose)

    def check_health(self, **_kwargs) -> None:
        return None

    def disable_at_home(self) -> None:
        with self._io_lock:
            _require_home_pose(self.refresh_and_get_measured_joint_states(require_arm_joints=True))
            self.disable_all()

    def send_joint_states(self, js: dict[str, float]) -> None:
        with self._io_lock:
            for k in ALL_JOINTS:
                v = js.get(k)
                if not is_finite_real(v):
                    raise ValueError(f"MockSlave rejecting incomplete/non-finite {k!r}: {v!r}")
            self._pose = clamp_joint_states_rad(dict(js))

    def recover(self) -> dict[str, float]:
        with self._io_lock:
            self.torque_enabled = True
            return dict(self._pose)

    def get_measured_joint_states(self) -> dict[str, float]:
        with self._io_lock:
            return dict(self._pose)

    def safe_shutdown(
        self,
        from_js: Optional[dict[str, float]] = None,
        min_duration: float = 2.0,
        max_vel_rad_s: float = 0.6,
        settle_s: float = 0.35,
    ) -> None:
        with self._io_lock:
            self._pose = {k: 0.0 for k in ALL_JOINTS}
            self.torque_enabled = False

    def close(self) -> None:
        return


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------

class ControllerError(Exception):
    """Raised when a command is invalid in the current mode or hardware state."""


class TriggerError(ControllerError):
    """Structured error returned by ``POST /api/trigger`` and ``GET /api/runs/{id}``."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


_HOME_SETTLE_S = 0.35
_HOME_MAX_VEL_RAD_S = 0.6


@dataclass
class RunRecord:
    run_id: str
    action: str
    request_id: str
    status: RunStatus
    phase: Optional[RunPhase]
    reason: Optional[str]
    started_at: str
    ended_at: Optional[str]
    expected_duration_s: float

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "action": self.action,
            "request_id": self.request_id,
            "status": self.status,
            "phase": self.phase,
            "reason": self.reason,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "expected_duration_s": self.expected_duration_s,
        }


@dataclass
class _TriggerReservation:
    run_id: str
    action_key: str
    request_id: str
    done: threading.Event = field(default_factory=threading.Event)
    cancelled_reason: Optional[Literal["stopped", "estop", "offline", "busy"]] = None
    outcome_run: Optional[dict] = None
    outcome_error: Optional[TriggerError] = None


class Controller:
    def __init__(self, cfg: Config, library: ActionLibrary):
        self.cfg = cfg
        self.library = library

        # ---- runtime state (all guarded by self.lock) ----
        self.lock = threading.RLock()
        # Serializes hardware discovery, release, and claim to prevent double-open races
        self._probe_lock = threading.RLock()
        self.running = True
        self.mode: ControllerMode = "offline"
        self.safety_enabled: bool = cfg.safety_default_enabled
        self._recovering: bool = False
        self._recover_phase2: bool = False
        self._recover_progress: float = 0.0
        self._recover_abort = threading.Event()
        self._failed_master_probes: dict[str, float] = {}

        # Mock topology toggles (only honored when cfg.mock=True)
        self._mock_want_slave: bool = cfg.mock_slave
        self._mock_want_master: bool = cfg.mock_master

        # Recording
        self.record_buffer: list[dict] = []
        self.record_action_name: Optional[str] = None
        self.record_start_time: Optional[float] = None
        self.last_recorded_time: Optional[float] = None
        self.last_recorded_joint_states: Optional[dict] = None
        self._pending_record_name: Optional[str] = None

        # Playback (supports single action or multi-action sequence queue)
        self.play_queue: list[Action] = []
        self.play_queue_index: int = 0
        self.current_action: Optional[Action] = None
        self.current_play_mode: Optional[PlayMode] = None
        self.playback_origin: str = "standby"   # "standby" | "follow"
        self.play_start_time: Optional[float] = None
        self.play_index: int = 0
        self.playback_loop_count: int = 0

        # Transition (adaptive S-curve blend)
        self.transition_kind: Optional[TransitionKind] = None
        self.transition_start_time: Optional[float] = None
        self.transition_duration_s: float = cfg.transition_time_s
        self._transition_duration_locked: bool = False
        self.transition_from_js: Optional[dict] = None
        self.transition_to_js: Optional[dict] = None
        self.transition_target_action: Optional[Action] = None
        self.transition_target_mode: Optional[PlayMode] = None
        self._transition_disable_on_finish: bool = False
        self._home_settle_until: Optional[float] = None

        # Return-to-follow (current_output → live master)
        self.return_start_time: Optional[float] = None
        self.return_from_js: Optional[dict] = None

        # Boot auto-play (exhibition unattended mode; cold-boot only)
        self._boot_autoplay_consumed: bool = False
        self._autoplay_deadline: Optional[float] = None
        self._autoplay_action_ids: list[str] = []

        # Master/slave shared state
        self.last_joint_states: Optional[dict] = None        # last master read
        self.last_output_joint_states: Optional[dict] = None # last slave write / measured base
        self.frame_count: int = 0
        self.last_error: Optional[str] = None

        # Hardware (managed dynamically by hardware supervisor under _probe_lock)
        self.master: Optional[PiPER_MateAgilex | MockMaster] = None
        self.master_port: Optional[str] = None
        self.slaves: list[SlaveArm | MockSlave] = []
        self.slave_port: Optional[str] = None
        self._mode_lock_file = None

        self._probe_wakeup = threading.Event()
        self._supervisor_thread: Optional[threading.Thread] = None

        # Snapshot listeners (e.g., WS broadcaster)
        self._listeners: list = []
        # Optional lock-free provider returning (external_mode_id, external_mode_name)
        self._external_mode_provider = None

        # Headless trigger runs & bounded in-memory idempotency table
        self._max_runs: int = max(256, int(getattr(cfg, "idempotency_max_entries", 512)))
        self._runs: OrderedDict[str, RunRecord] = OrderedDict()
        self._request_id_to_run: dict[str, str] = {}
        self._active_reservation: Optional[_TriggerReservation] = None
        self._active_run_id: Optional[str] = None
        self._active_run_last_send_ok: bool = False
        self._home_next_action: Optional[Action] = None
        self._home_is_end: bool = False
        self._complete_run_after_send: Optional[str] = None
        # Monotonic epoch bumped on every _stop_active_locked() / pause() to drop stale frames
        self._motion_epoch: int = 0

        # External Trigger API observability (in-memory summary; IP/action/status only, no secrets)
        self._ext_api_last_catalog_sync_ts: Optional[float] = None
        self._ext_api_last_catalog_client: Optional[str] = None
        self._ext_api_last_trigger_ts: Optional[float] = None
        self._ext_api_last_trigger_client: Optional[str] = None
        self._ext_api_last_trigger_action: Optional[str] = None
        self._ext_api_last_trigger_status: Optional[int] = None
        self._ext_api_last_stop_ts: Optional[float] = None
        self._ext_api_last_stop_client: Optional[str] = None

    def set_external_mode_provider(self, fn) -> None:
        self._external_mode_provider = fn

    def record_external_catalog_sync(self, client: Optional[str]) -> None:
        with self.lock:
            self._ext_api_last_catalog_sync_ts = time.time()
            self._ext_api_last_catalog_client = client

    def record_external_trigger(self, client: Optional[str], action: str, status: int) -> None:
        with self.lock:
            self._ext_api_last_trigger_ts = time.time()
            self._ext_api_last_trigger_client = client
            self._ext_api_last_trigger_action = action
            self._ext_api_last_trigger_status = int(status)

    def record_external_stop(self, client: Optional[str]) -> None:
        with self.lock:
            self._ext_api_last_stop_ts = time.time()
            self._ext_api_last_stop_client = client

    # ------------------------------------------------------------------
    # Optional cross-process hardware lock (e.g., /run/lock/lerobot-arm-demo.lock)
    # ------------------------------------------------------------------
    def _acquire_mode_lock(self) -> bool:
        if not self.cfg.mode_lock_path:
            return True
        if self._mode_lock_file is not None:
            return True
        try:
            lock_path = Path(self.cfg.mode_lock_path)
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            f = open(lock_path, "a+", encoding="utf-8")
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            f.seek(0)
            f.truncate()
            f.write(f"rebot-teleop-interact pid={os.getpid()} acquired={time.time():.3f}\n")
            f.flush()
            self._mode_lock_file = f
            return True
        except OSError as e:
            log.debug("Mode lock %s busy: %s", self.cfg.mode_lock_path, e)
            return False

    def _release_mode_lock(self) -> None:
        if self._mode_lock_file is None:
            return
        try:
            fcntl.flock(self._mode_lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._mode_lock_file.close()
        except OSError:
            pass
        self._mode_lock_file = None

    # ------------------------------------------------------------------
    # Hardware supervisor (auto-online + passive unplug detection)
    # ------------------------------------------------------------------
    def start_hardware_supervisor(self) -> None:
        if self._supervisor_thread is not None and self._supervisor_thread.is_alive():
            return
        self._probe_wakeup.set()
        self._supervisor_thread = threading.Thread(
            target=self._hardware_supervisor_loop,
            daemon=True,
            name="hardware-supervisor",
        )
        self._supervisor_thread.start()

    def trigger_hardware_probe(self) -> None:
        self._probe_wakeup.set()

    def probe_hardware_once(self) -> None:
        """Run one serialized hardware discovery / presence-check cycle."""
        with self._probe_lock:
            with self.lock:
                if not self.running or self.mode == "released" or self._recovering:
                    return
                is_mock = self.cfg.mock
                want_mock_slave = self._mock_want_slave
                want_mock_master = self._mock_want_master
                cur_slave_port = self.slave_port
                cur_master_port = self.master_port
                slaves = list(self.slaves)

            if is_mock:
                self._sync_mock_hardware(want_mock_slave, want_mock_master)
                return

            # Passive unplug detection for idle states (standby/paused/playback)
            if cur_slave_port and not os.path.exists(cur_slave_port):
                self._handle_slave_disconnect(f"设备已移除 ({cur_slave_port})")
                cur_slave_port = None
            elif cur_slave_port:
                for slave in slaves:
                    try:
                        slave.check_health()
                    except Exception as e:  # noqa: BLE001
                        self._handle_slave_disconnect(str(e))
                        return
            if cur_master_port and not os.path.exists(cur_master_port):
                self._handle_master_disconnect(f"设备已移除 ({cur_master_port})")
                cur_master_port = None

            with self.lock:
                if not self.running or self.mode == "released" or self._recovering:
                    return
                need_slave = not bool(self.slaves)
                need_master = self.master is None

            if not need_slave and not need_master:
                return

            if not self._acquire_mode_lock():
                return

            # 1. Probe & attach slave arm if offline
            if need_slave:
                port = detect_slave_port(self.cfg.slave_port)
                if port:
                    slave = SlaveArm(
                        port,
                        self.cfg.baudrate,
                        "slave_1",
                        gripper_force=self.cfg.gripper_force,
                    )
                    try:
                        measured = slave.setup()
                    except Exception as e:  # noqa: BLE001
                        log.warning("Slave setup failed on %s: %s", port, e)
                        slave.close()
                        with self.lock:
                            self.last_error = f"从臂未就绪 ({port}): {e}"
                    else:
                        if self._attach_slave(slave, port, measured):
                            cur_slave_port = port

            # 2. Probe & attach master arm independently (never blocks playback)
            master_disabled = bool(
                self.cfg.master_port and self.cfg.master_port.strip().lower() == "none"
            )
            if need_master and not master_disabled:
                detected = detect_master_port(
                    preferred_master=self.cfg.master_port,
                    exclude_port=cur_slave_port,
                    probe=True,
                    failed_cooldowns=self._failed_master_probes,
                    baudrate=self.cfg.master_baudrate,
                )
                if detected:
                    port, baudrate = detected
                    try:
                        master = PiPER_MateAgilex(
                            fashionstar_port=port,
                            gripper_exist=self.cfg.gripper_exist,
                            fashionstar_baud=baudrate,
                        )
                    except Exception as e:  # noqa: BLE001
                        log.warning("Master setup failed on %s: %s", port, e)
                        self._failed_master_probes[port] = time.monotonic() + _MASTER_PROBE_COOLDOWN_S
                    else:
                        self._attach_master(master, port)

            # If released concurrently while probing and nothing stayed attached, free lock file
            with self.lock:
                if self.mode == "released" and not self.slaves and self.master is None:
                    self._release_mode_lock()

    def _sync_mock_hardware(self, want_slave: bool, want_master: bool) -> None:
        with self.lock:
            has_slave = bool(self.slaves)
            has_master = self.master is not None

        if want_slave and not has_slave:
            slave = MockSlave("mock_slave_1")
            measured = slave.setup()
            self._attach_slave(slave, slave.port, measured)
        elif not want_slave and has_slave:
            self._handle_slave_disconnect("mock slave unplugged")

        if want_master and not has_master:
            master = MockMaster(gripper_exist=self.cfg.gripper_exist)
            self._attach_master(master, master.port)
        elif not want_master and has_master:
            self._handle_master_disconnect("mock master unplugged")

    def _attach_slave(
        self,
        slave: SlaveArm | MockSlave,
        port: str,
        measured: dict[str, float],
    ) -> bool:
        with self.lock:
            if not self.running or self.mode == "released" or self.slaves:
                drop = True
            else:
                drop = False
                self.slaves = [slave]
                self.slave_port = port
                full_base = {k: float(measured.get(k, 0.0)) for k in ALL_JOINTS}
                self.last_output_joint_states = clamp_joint_states_rad(full_base)
                if self.mode == "offline":
                    self.mode = "standby"
                    self.last_error = None
                    self._maybe_arm_boot_autoplay_locked()
                log.info("Slave online on %s → mode=%s", port, self.mode)
        if drop:
            slave.disable_all()
            slave.close()
            return False
        return True

    def _attach_master(self, master: PiPER_MateAgilex | MockMaster, port: str) -> bool:
        with self.lock:
            if not self.running or self.mode == "released" or self.master is not None:
                drop = True
            else:
                drop = False
                self.master = master
                self.master_port = port
                log.info("Master online on %s", port)
        if drop:
            master.close()
            return False
        return True

    def _hardware_supervisor_loop(self) -> None:
        interval = max(0.2, self.cfg.hardware_probe_interval_s)
        while self.running:
            self._probe_wakeup.wait(timeout=interval)
            self._probe_wakeup.clear()
            if not self.running:
                break
            try:
                self.probe_hardware_once()
            except Exception as e:  # noqa: BLE001
                log.exception("Hardware supervisor probe error: %s", e)

    def _handle_master_disconnect(self, reason: str) -> None:
        with self.lock:
            old = self.master
            self.master = None
            self.master_port = None
            need_fallback = self.mode in ("follow", "record", "return_to_follow") or (
                self.mode == "transition" and self.transition_kind in ("to_follow", "to_record")
            )
            if need_fallback:
                self._stop_active_locked(cancel_run_reason="master_disconnected")
                self.mode = "standby" if self.slaves else "offline"
                self.last_error = f"主臂已断开（{reason}），已安全退回待机"
                log.warning("Master lost (%s); fell back to %s", reason, self.mode)
            else:
                log.info("Master disconnected during %s (no impact on playback/standby)", self.mode)
        if old is not None:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass

    def _handle_slave_disconnect(self, reason: str) -> None:
        with self.lock:
            old_slaves = list(self.slaves)
            self.slaves = []
            self.slave_port = None
            self._cancel_autoplay_locked()
            self._boot_autoplay_consumed = True
            self._cancel_reservation_locked("offline")
            self._stop_active_locked(cancel_run_reason="slave_disconnected", fail_run=True)
            if self.mode not in ("released", "paused"):
                self.mode = "offline"
            self.last_error = f"从臂已断开（{reason}）"
            log.warning("Slave disconnected: %s → mode=%s", reason, self.mode)
        for s in old_slaves:
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass

    def cleanup(self) -> None:
        log.info("Cleaning up hardware...")
        self.running = False
        self._recover_abort.set()
        self._probe_wakeup.set()
        with self._probe_lock:
            with self.lock:
                master = self.master
                slaves = list(self.slaves)
                last_out = deepcopy(self.last_output_joint_states)
                paused = self.mode == "paused"
                self.master = None
                self.master_port = None
                self.slaves = []
                self.slave_port = None
            if master is not None:
                try:
                    master.close()
                except Exception as e:  # noqa: BLE001
                    log.warning("Master close failed: %s", e)
            for s in slaves:
                try:
                    if not paused:
                        s.safe_shutdown(from_js=last_out)
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] safe_shutdown failed: %s", s.name, e)
                try:
                    s.close()
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] close failed: %s", s.name, e)
            self._release_mode_lock()
        log.info("Cleanup complete.")

    def request_shutdown(self) -> None:
        log.info("Shutdown requested")
        self.running = False
        self._recover_abort.set()
        self._probe_wakeup.set()

    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    # ------------------------------------------------------------------
    # Boot auto-play (cold-boot only, with safety countdown & cancel)
    # ------------------------------------------------------------------
    def _resolve_boot_autoplay_ids_locked(self) -> tuple[list[str], float]:
        if self.cfg.disable_auto_play:
            return [], self.cfg.auto_play_delay_s
        if self.cfg.auto_play_action:
            refs = [r.strip() for r in self.cfg.auto_play_action.split(",") if r.strip()]
            ids: list[str] = []
            for ref in refs:
                action = self.library.find_by_id_or_name(ref)
                if action is not None:
                    ids.append(action.id)
            if ids:
                return ids, max(1.0, self.cfg.auto_play_delay_s)
        settings = self.library.get_settings(default_delay_s=self.cfg.auto_play_delay_s)
        if settings.auto_play_enabled and settings.auto_play_action_ids:
            return list(settings.auto_play_action_ids), settings.auto_play_delay_s
        return [], self.cfg.auto_play_delay_s

    def _maybe_arm_boot_autoplay_locked(self) -> None:
        if self._boot_autoplay_consumed:
            return
        ids, delay_s = self._resolve_boot_autoplay_ids_locked()
        self._boot_autoplay_consumed = True
        if not ids:
            return
        self._autoplay_action_ids = ids
        self._autoplay_deadline = time.monotonic() + delay_s
        log.info("Cold-boot auto-play armed: %s in %.1fs", ids, delay_s)

    def _cancel_autoplay_locked(self) -> None:
        self._autoplay_deadline = None
        self._autoplay_action_ids = []

    def _tick_autoplay(self) -> None:
        action_ids: list[str] = []
        with self.lock:
            if self._autoplay_deadline is None:
                return
            if self.mode != "standby" or not self.slaves:
                self._cancel_autoplay_locked()
                return
            if time.monotonic() < self._autoplay_deadline:
                return
            action_ids = list(self._autoplay_action_ids)
            self._cancel_autoplay_locked()
        if action_ids:
            valid_ids = [aid for aid in action_ids if self.library.exists(aid)]
            if not valid_ids:
                log.info("Cold-boot auto-play skipped: configured action(s) no longer exist")
                return
            try:
                log.info("Starting cold-boot auto-play queue: %s", valid_ids)
                self.start_playback_queue(valid_ids, mode="loop")
            except (ControllerError, FileNotFoundError) as e:
                log.warning("Cold-boot auto-play skipped: %s", e)

    # ------------------------------------------------------------------
    # Math & universal safety gate
    # ------------------------------------------------------------------
    @staticmethod
    def _filter(new_js: dict, last: Optional[dict], alpha: float) -> dict:
        if last is None:
            return deepcopy(new_js)
        return {k: last[k] + alpha * (new_js[k] - last[k]) for k in new_js}

    @staticmethod
    def _changed_enough(a: Optional[dict], b: Optional[dict], threshold: float) -> bool:
        if a is None or b is None:
            return True
        return any(abs(a[k] - b[k]) > threshold for k in a)

    @staticmethod
    def _interpolate(frame_a: dict, frame_b: dict, t_now: float) -> dict:
        t0, t1 = frame_a["t"], frame_b["t"]
        js0, js1 = frame_a["joint_states"], frame_b["joint_states"]
        if abs(t1 - t0) < 1e-9:
            return deepcopy(js0)
        a = max(0.0, min(1.0, (t_now - t0) / (t1 - t0)))
        a = a * a * (3 - 2 * a)
        return {k: js0[k] + a * (js1[k] - js0[k]) for k in js0 if k in js1}

    @staticmethod
    def _blend(js_from: dict, js_to: dict, alpha: float) -> dict:
        a = max(0.0, min(1.0, alpha))
        a = a * a * (3 - 2 * a)
        out: dict[str, float] = {}
        for k in ALL_JOINTS:
            if k not in js_to:
                continue
            start = float(js_from.get(k, js_to[k]))
            out[k] = start + a * (float(js_to[k]) - start)
        return out

    def _adaptive_duration(
        self,
        from_js: dict[str, float],
        to_js: dict[str, float],
        min_duration_s: float,
        max_vel_rad_s: Optional[float] = None,
    ) -> float:
        vel = max(0.1, max_vel_rad_s or self.cfg.transition_max_vel_rad_s)
        max_delta = 0.0
        for k in ARM_JOINTS:
            if k in from_js and k in to_js:
                max_delta = max(max_delta, abs(float(to_js[k]) - float(from_js[k])))
        return max(min_duration_s, max_delta / vel)

    def _current_output_js(self) -> dict[str, float]:
        if self.last_output_joint_states is not None:
            return deepcopy(self.last_output_joint_states)
        for slave in list(self.slaves):
            measured = slave.get_measured_joint_states()
            if len(measured) >= 6:
                full = {k: float(measured.get(k, 0.0)) for k in ALL_JOINTS}
                self.last_output_joint_states = clamp_joint_states_rad(full)
                return deepcopy(self.last_output_joint_states)
        return {k: 0.0 for k in ALL_JOINTS}

    def _ensure_slave_torque(self) -> dict[str, float]:
        """Re-enable slave torque if disabled (outside self.lock so WS/HTTP stay live)."""
        with self.lock:
            slaves = list(self.slaves)
            if not slaves:
                raise ControllerError("从臂未连接")
            need_enable = any(not getattr(s, "torque_enabled", True) for s in slaves)

        if need_enable:
            measured_pose: Optional[dict[str, float]] = None
            for s in slaves:
                try:
                    s.enable_all()
                    m = s.refresh_and_get_measured_joint_states(require_arm_joints=not self.cfg.mock)
                    if m:
                        measured_pose = m
                except Exception as e:  # noqa: BLE001
                    raise ControllerError(f"从臂重新使能失败: {e}") from e
            with self.lock:
                if measured_pose:
                    full = {k: float(measured_pose.get(k, self._current_output_js().get(k, 0.0))) for k in ALL_JOINTS}
                    self.last_output_joint_states = clamp_joint_states_rad(full)

        with self.lock:
            return self._current_output_js()

    def _apply_safety(self, js: dict[str, float], dt: float, source: str) -> Optional[dict[str, float]]:
        """Universal motion safety gate applied to EVERY motion mode.

        1. Reject missing or non-finite arm joints (never fall back to 0.0!).
        2. Always enforce hard 7-axis joint radian limits.
        3. When safety_enabled=True, enforce spike auto-pause and velocity slew limit.
        """
        last = self.last_output_joint_states

        # Step 1: completeness & finiteness check for all 6 arm joints
        missing_or_bad = [
            k for k in ARM_JOINTS
            if k not in js or not is_finite_real(js[k])
        ]
        if missing_or_bad:
            msg = f"安全熔断({source}): 帧数据缺失或含非法值 ({', '.join(missing_or_bad)})"
            log.error(msg)
            self.last_error = msg
            return None

        # Gripper: if missing/non-finite, hold previous gripper instead of jumping to 0.0
        raw_complete: dict[str, float] = {k: float(js[k]) for k in ARM_JOINTS}
        g = js.get("gripper")
        if is_finite_real(g):
            raw_complete["gripper"] = float(g)
        elif last is not None and "gripper" in last:
            raw_complete["gripper"] = float(last["gripper"])
        else:
            raw_complete["gripper"] = 0.0

        # Step 2: hard 7-axis radian limits (always enforced)
        clamped = clamp_joint_states_rad(raw_complete)
        if not self.safety_enabled or last is None:
            return clamped

        # Step 3: spike auto-pause & velocity slew-rate limiter
        spike = self.cfg.spike_threshold_rad
        for k in ARM_JOINTS:
            if k not in last:
                continue
            delta = clamped[k] - last[k]
            if abs(delta) > spike:
                log.warning(
                    "Safety spike in %s on %s (Δ=%.3f rad > %.3f rad), pausing",
                    source, k, delta, spike,
                )
                self.last_error = f"安全熔断({source}): {k} 跳变过大 (Δ={delta:.2f} rad)"
                return None

        max_step = self.cfg.max_joint_vel_rad_s * max(dt, 1e-3)
        max_grip_step = max_step * 6.0
        out: dict[str, float] = {}
        for k in ALL_JOINTS:
            v = clamped[k]
            if k not in last:
                out[k] = v
                continue
            limit = max_grip_step if k == "gripper" else max_step
            delta = v - last[k]
            if delta > limit:
                out[k] = last[k] + limit
            elif delta < -limit:
                out[k] = last[k] - limit
            else:
                out[k] = v
        return out

    def _broadcast_to_slaves(
        self,
        js: dict[str, float],
        owner_run_id: Optional[str] = None,
        expected_epoch: Optional[int] = None,
    ) -> bool:
        with self.lock:
            slaves = list(self.slaves)
            if not slaves or self.mode in ("paused", "offline", "released") or self._recovering:
                return False
            if expected_epoch is not None and self._motion_epoch != expected_epoch:
                return False
            if owner_run_id is not None and self._active_run_id != owner_run_id:
                return False
        safe_js = clamp_joint_states_rad(js)
        abort_check = (
            (lambda: self._motion_epoch != expected_epoch)
            if expected_epoch is not None
            else None
        )
        for slave in slaves:
            if abort_check is not None and abort_check():
                return False
            if isinstance(slave, SlaveArm):
                res = slave.send_joint_states(safe_js, abort_check=abort_check)
            else:
                res = slave.send_joint_states(safe_js)
            if res is False:
                return False
        with self.lock:
            if expected_epoch is not None and self._motion_epoch != expected_epoch:
                return False
            if owner_run_id is not None and self._active_run_id != owner_run_id:
                return False
            self.last_output_joint_states = deepcopy(safe_js)
        return True

    # ------------------------------------------------------------------
    # Trigger runs & bounded idempotency (contract §4, §5)
    # ------------------------------------------------------------------
    def _store_run_locked(self, run: RunRecord) -> None:
        self._runs[run.run_id] = run
        self._request_id_to_run[run.request_id] = run.run_id
        self._evict_runs_locked()

    def _evict_runs_locked(self) -> None:
        if len(self._runs) <= self._max_runs:
            return
        to_remove: list[str] = []
        excess = len(self._runs) - self._max_runs
        for rid, rec in self._runs.items():
            if excess <= 0:
                break
            if rec.status != "running":
                to_remove.append(rid)
                excess -= 1
        for rid in to_remove:
            rec = self._runs.pop(rid, None)
            if rec is not None and self._request_id_to_run.get(rec.request_id) == rid:
                self._request_id_to_run.pop(rec.request_id, None)

    def _set_run_phase_locked(self, run_id: Optional[str], phase: Optional[RunPhase]) -> None:
        if not run_id:
            return
        rec = self._runs.get(run_id)
        if rec is not None and rec.status == "running":
            rec.phase = phase

    def _finish_run_locked(
        self,
        run_id: Optional[str],
        status: RunStatus,
        reason: str,
    ) -> None:
        if not run_id:
            return
        rec = self._runs.get(run_id)
        if rec is not None and rec.status == "running":
            rec.status = status
            rec.phase = None
            rec.reason = reason
            rec.ended_at = _now_iso()
        if self._active_run_id == run_id:
            self._active_run_id = None
            self._active_run_last_send_ok = False
        if self._complete_run_after_send == run_id:
            self._complete_run_after_send = None
        self._evict_runs_locked()

    def _cancel_reservation_locked(
        self,
        reason: Literal["stopped", "estop", "offline", "busy"],
    ) -> None:
        res = self._active_reservation
        if res is not None and res.cancelled_reason is None:
            res.cancelled_reason = reason

    def _check_trigger_state_locked(self) -> None:
        if self._recovering:
            raise TriggerError(409, "ARM_BUSY", "正在恢复中，请稍后重试")
        if self.mode == "paused":
            raise TriggerError(409, "ARM_ESTOP", "急停已锁定，请先解除锁定")
        if self.mode == "offline":
            raise TriggerError(409, "ARM_OFFLINE", "从臂离线")
        if self.mode in ("follow", "record", "return_to_follow"):
            raise TriggerError(409, "ARM_IN_TELEOP", "机械臂正在遥操作或录制中")
        if self.mode == "transition":
            if self.transition_kind in ("to_follow", "to_record"):
                raise TriggerError(409, "ARM_IN_TELEOP", "机械臂正在进入遥操作或录制")
            raise TriggerError(409, "ARM_BUSY", "机械臂正在执行过渡动作")
        if self.mode in ("released", "playback"):
            raise TriggerError(409, "ARM_BUSY", "机械臂当前忙或已让出硬件")
        if not self.slaves:
            raise TriggerError(409, "ARM_OFFLINE", "从臂离线")
        if self.mode != "standby":
            raise TriggerError(409, "ARM_BUSY", "机械臂不在待机状态")

    def _estimate_trigger_duration(
        self,
        from_js: dict[str, float],
        action: Action,
        include_start_home: Optional[bool] = None,
    ) -> float:
        if not action.frames:
            return 0.0
        need_start_home = (not _is_at_home(from_js)) if include_start_home is None else include_start_home
        if need_start_home:
            start_home_js = _home_target_keeping_gripper(from_js)
            start_home_s = (
                self._adaptive_duration(
                    from_js,
                    start_home_js,
                    self.cfg.home_disable_time_s,
                    max_vel_rad_s=_HOME_MAX_VEL_RAD_S,
                )
                + _HOME_SETTLE_S
            )
            approach_from = start_home_js
        else:
            start_home_s = 0.0
            approach_from = from_js

        raw_first = action.frames[0]["joint_states"]
        first_js = clamp_joint_states_rad(deepcopy(raw_first))
        if "gripper" not in first_js:
            first_js["gripper"] = float(approach_from.get("gripper", 0.0))
        approach_s = self._adaptive_duration(approach_from, first_js, self.cfg.transition_time_s)
        action_s = float(action.frames[-1]["t"]) if len(action.frames) > 1 else 0.0

        raw_last = action.frames[-1]["joint_states"]
        last_js = clamp_joint_states_rad(deepcopy(raw_last))
        if "gripper" not in last_js:
            last_js["gripper"] = float(first_js.get("gripper", 0.0))
        end_home_js = _home_target_keeping_gripper(last_js)
        end_home_s = (
            self._adaptive_duration(
                last_js,
                end_home_js,
                self.cfg.home_disable_time_s,
                max_vel_rad_s=_HOME_MAX_VEL_RAD_S,
            )
            + _HOME_SETTLE_S
        )
        return round(start_home_s + approach_s + max(0.0, action_s) + end_home_s, 3)

    def _read_measured_pose_for_start(self, fallback_js: dict[str, float]) -> dict[str, float]:
        """Read fresh measured slave pose outside controller.lock (raises ControllerError on failure)."""
        with self.lock:
            slaves = list(self.slaves)
        if not slaves:
            raise ControllerError("从臂未连接")
        measured: dict[str, float] = {}
        for s in slaves:
            try:
                m = s.refresh_and_get_measured_joint_states(require_arm_joints=not self.cfg.mock)
            except Exception as e:  # noqa: BLE001
                raise ControllerError(f"读取从臂实测位姿失败: {e}") from e
            if m and not measured:
                measured = m
        missing = [
            j
            for j in ARM_JOINTS
            if not is_finite_real(measured.get(j))
        ]
        if missing:
            raise ControllerError(f"从臂实测位姿不完整: {', '.join(missing)}")
        full = {j: float(measured[j]) for j in ARM_JOINTS}
        g = measured.get("gripper")
        if is_finite_real(g):
            full["gripper"] = float(g)
        else:
            fb_g = fallback_js.get("gripper", 0.0)
            full["gripper"] = float(fb_g) if is_finite_real(fb_g) else 0.0
        return clamp_joint_states_rad(full)

    def _measure_slave_pose_for_trigger(self, fallback_js: dict[str, float]) -> dict[str, float]:
        """Read fresh measured slave pose outside controller.lock for /api/trigger."""
        with self.lock:
            if not self.slaves:
                raise TriggerError(409, "ARM_OFFLINE", "从臂未连接")
        try:
            return self._read_measured_pose_for_start(fallback_js)
        except ControllerError as e:
            raise TriggerError(503, "ARM_FAULT", str(e)) from e

    def _lookup_request_id_locked(
        self,
        action_key: str,
        request_id: str,
    ) -> tuple[Optional[dict], Optional[_TriggerReservation]]:
        existing_id = self._request_id_to_run.get(request_id)
        if existing_id is not None:
            existing = self._runs.get(existing_id)
            if existing is not None:
                if existing.action != action_key:
                    raise TriggerError(
                        409,
                        "REQUEST_ID_CONFLICT",
                        f"request_id '{request_id}' 已用于动作 '{existing.action}'",
                    )
                return existing.to_dict(), None
        res = self._active_reservation
        if res is not None and res.request_id == request_id:
            if res.action_key != action_key:
                raise TriggerError(
                    409,
                    "REQUEST_ID_CONFLICT",
                    f"request_id '{request_id}' 已用于动作 '{res.action_key}'",
                )
            return None, res
        return None, None

    def get_run(self, run_id: str) -> Optional[dict]:
        with self.lock:
            rec = self._runs.get(run_id)
            return rec.to_dict() if rec is not None else None

    def trigger_action(self, action_key: str, request_id: str) -> tuple[dict, bool]:
        """Trigger an action strictly by key with idempotency and two-phase reservation.

        Returns ``(run_dict, deduplicated)``. Reads ``ActionLibrary`` strictly
        outside ``self.lock`` and runs ``_ensure_slave_torque()`` outside ``self.lock``.
        """
        # Step 1: check request_id before looking at arm state (contract §4.1)
        with self.lock:
            existing, wait_res = self._lookup_request_id_locked(action_key, request_id)
        if existing is not None:
            return existing, True
        if wait_res is not None:
            wait_res.done.wait()
            if wait_res.outcome_error is not None:
                raise wait_res.outcome_error
            if wait_res.outcome_run is not None:
                return dict(wait_res.outcome_run), True
            raise TriggerError(503, "ARM_FAULT", "并发预约未返回结果")

        # Step 2: load action strictly outside controller.lock
        action = self.library.find_by_key(action_key)
        if action is None:
            raise TriggerError(404, "UNKNOWN_ACTION", f"未找到动作 key: {action_key}")
        if not action.frames:
            raise TriggerError(503, "ARM_FAULT", f"动作 '{action_key}' 没有有效帧")

        # Step 3: re-check request_id, check state, establish reservation under lock
        with self.lock:
            existing, wait_res = self._lookup_request_id_locked(action_key, request_id)
            if existing is not None:
                return existing, True
            if wait_res is None:
                if self._active_reservation is not None:
                    raise TriggerError(409, "ARM_BUSY", "已有触发预约正在准备中")
                self._check_trigger_state_locked()
                self._cancel_autoplay_locked()
                res = _TriggerReservation(
                    run_id=uuid.uuid4().hex,
                    action_key=action_key,
                    request_id=request_id,
                )
                self._active_reservation = res
                est_from = self._current_output_js()
        if wait_res is not None:
            wait_res.done.wait()
            if wait_res.outcome_error is not None:
                raise wait_res.outcome_error
            if wait_res.outcome_run is not None:
                return dict(wait_res.outcome_run), True
            raise TriggerError(503, "ARM_FAULT", "并发预约未返回结果")

        # Step 4: enable slave torque & read fresh measured pose outside controller.lock
        try:
            try:
                torque_js = self._ensure_slave_torque()
            except Exception as e:  # noqa: BLE001
                err = TriggerError(503, "ARM_FAULT", f"使能力矩失败: {e}")
                with self.lock:
                    if self._active_reservation is res:
                        self._active_reservation = None
                    res.outcome_error = err
                raise err from e

            # Skip serial pose read if reservation was already cancelled during enable_torque
            with self.lock:
                already_cancelled = res.cancelled_reason is not None

            from_js: dict[str, float] = est_from
            if not already_cancelled:
                try:
                    from_js = self._measure_slave_pose_for_trigger(torque_js)
                except TriggerError as err:
                    with self.lock:
                        if res.cancelled_reason is None:
                            if self._active_reservation is res:
                                self._active_reservation = None
                            res.outcome_error = err
                            raise
                        # Reservation was cancelled concurrently; let Step 5 map the cancel reason

            # Step 5: re-verify reservation and commit under lock
            with self.lock:
                if self._active_reservation is res:
                    self._active_reservation = None

                cancelled = res.cancelled_reason
                if cancelled == "stopped":
                    now = _now_iso()
                    run = RunRecord(
                        run_id=res.run_id,
                        action=action_key,
                        request_id=request_id,
                        status="stopped",
                        phase=None,
                        reason="stopped",
                        started_at=now,
                        ended_at=now,
                        expected_duration_s=self._estimate_trigger_duration(est_from, action),
                    )
                    self._store_run_locked(run)
                    res.outcome_run = run.to_dict()
                    return dict(res.outcome_run), False
                if cancelled == "estop":
                    err = TriggerError(409, "ARM_ESTOP", "预约期间触发急停")
                    res.outcome_error = err
                    raise err
                if cancelled == "offline":
                    err = TriggerError(409, "ARM_OFFLINE", "预约期间从臂断开")
                    res.outcome_error = err
                    raise err
                if cancelled == "busy":
                    err = TriggerError(409, "ARM_BUSY", "预约期间状态已变更")
                    res.outcome_error = err
                    raise err

                try:
                    self._check_trigger_state_locked()
                except TriggerError as err:
                    res.outcome_error = err
                    raise

                self._stop_active_locked(cancel_run_reason=None)
                need_start_home = not _is_at_home(from_js)
                initial_phase: RunPhase = "homing_start" if need_start_home else "approach"
                expected_duration_s = self._estimate_trigger_duration(
                    from_js, action, include_start_home=need_start_home
                )
                run = RunRecord(
                    run_id=res.run_id,
                    action=action_key,
                    request_id=request_id,
                    status="running",
                    phase=initial_phase,
                    reason=None,
                    started_at=_now_iso(),
                    ended_at=None,
                    expected_duration_s=expected_duration_s,
                )
                self._store_run_locked(run)
                self._active_run_id = run.run_id
                self._active_run_last_send_ok = False
                self._complete_run_after_send = None
                self.play_queue = [action]
                self.play_queue_index = 0
                self.current_play_mode = "once"
                self.playback_origin = "standby"
                self.playback_loop_count = 0
                self.last_error = None
                if need_start_home:
                    self._begin_home_transition_locked(
                        from_js=from_js,
                        next_action=action,
                        is_end=False,
                    )
                else:
                    self._begin_transition_to_action_locked(
                        from_js=from_js,
                        action=action,
                        play_mode="once",
                        min_duration_s=self.cfg.transition_time_s,
                    )
                res.outcome_run = run.to_dict()
                return dict(res.outcome_run), False
        finally:
            with self.lock:
                if self._active_reservation is res:
                    self._active_reservation = None
                if res.outcome_run is None and res.outcome_error is None:
                    res.outcome_error = TriggerError(503, "ARM_FAULT", "触发未完成")
            res.done.set()

    # ------------------------------------------------------------------
    # Public commands (called by REST handlers)
    # ------------------------------------------------------------------
    def _reject_if_motion_locked(self) -> None:
        if self._recovering:
            raise ControllerError("正在复位中，请等待完成或按急停中止")
        if self.mode == "paused":
            raise ControllerError("急停已锁定，请先解除锁定")

    def enter_standby(self) -> None:
        with self.lock:
            self._reject_if_motion_locked()
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先点击「收回硬件」")
            self._cancel_reservation_locked("busy")
            self._stop_active_locked(cancel_run_reason="replaced")
            self.mode = "standby" if self.slaves else "offline"
            log.info("Entered %s", self.mode)

    def enter_follow(self) -> None:
        with self.lock:
            self._reject_if_motion_locked()
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先收回硬件")
            if not self.slaves:
                raise ControllerError("从臂未连接")
            if self.master is None:
                raise ControllerError("主臂未连接，无法开启遥操（动作回放不受影响）")
            if self.mode == "follow":
                return
            started_from_standby = self.mode == "standby"
            self._cancel_reservation_locked("busy")

        torque_js = self._ensure_slave_torque()
        from_js = (
            self._read_measured_pose_for_start(torque_js)
            if started_from_standby
            else torque_js
        )
        with self.lock:
            self._reject_if_motion_locked()
            if not self.slaves or self.master is None or self.mode == "released":
                raise ControllerError("硬件状态已变化，请重试")
            self._cancel_reservation_locked("busy")
            self._stop_active_locked(cancel_run_reason="replaced")
            self.last_output_joint_states = deepcopy(from_js)
            self.transition_kind = "to_follow"
            self.transition_start_time = time.monotonic()
            self.transition_duration_s = self.cfg.follow_transition_time_s
            self._transition_duration_locked = False
            self.transition_from_js = deepcopy(from_js)
            self.transition_to_js = None
            self.mode = "transition"
            self.last_error = None
            log.info("Smooth transition → follow (min %.2fs)", self.transition_duration_s)

    def force_follow(self) -> None:
        self.enter_follow()

    def start_record(self, name: Optional[str] = None) -> None:
        with self.lock:
            self._reject_if_motion_locked()
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先收回硬件")
            if not self.slaves:
                raise ControllerError("从臂未连接")
            if self.master is None:
                raise ControllerError("主臂未连接，无法录制动作")
            if self.mode == "record":
                raise ControllerError("正在录制中")
            if self.mode == "follow":
                self._begin_record_locked(name)
                return
            started_from_standby = self.mode == "standby"
            self._cancel_reservation_locked("busy")

        torque_js = self._ensure_slave_torque()
        from_js = (
            self._read_measured_pose_for_start(torque_js)
            if started_from_standby
            else torque_js
        )
        with self.lock:
            self._reject_if_motion_locked()
            if not self.slaves or self.master is None or self.mode == "released":
                raise ControllerError("硬件状态已变化，请重试")
            self._cancel_reservation_locked("busy")
            self._stop_active_locked(cancel_run_reason="replaced")
            self._pending_record_name = name
            self.last_output_joint_states = deepcopy(from_js)
            self.transition_kind = "to_record"
            self.transition_start_time = time.monotonic()
            self.transition_duration_s = self.cfg.follow_transition_time_s
            self._transition_duration_locked = False
            self.transition_from_js = deepcopy(from_js)
            self.transition_to_js = None
            self.mode = "transition"
            self.last_error = None
            log.info("Smooth transition → record (name=%s)", name)

    def stop_record(self) -> Action:
        with self.lock:
            if self.mode != "record":
                raise ControllerError("当前未在录制")
            frames = self.record_buffer
            if frames:
                last = deepcopy(frames[-1])
                frames.append({
                    "t": last["t"] + self.cfg.end_hold_time_s,
                    "joint_states": deepcopy(last["joint_states"]),
                })
            name = self.record_action_name
            self.record_buffer = []
            self.record_action_name = None
            self.record_start_time = None
            self.last_recorded_time = None
            self.last_recorded_joint_states = None
            self.mode = "follow" if self.master is not None else "standby"
            if not frames:
                log.warning("Recording stopped with no frames; nothing saved")
                raise ControllerError("未采集到有效动作帧")
            action = self.library.create(frames=frames, name=name)
            log.info("Recording saved as action %s (%s)", action.id, action.name)
            return action

    def discard_record(self) -> None:
        """Stop current recording without saving frames to disk."""
        with self.lock:
            if self.mode != "record":
                raise ControllerError("当前未在录制")
            self.record_buffer = []
            self.record_action_name = None
            self.record_start_time = None
            self.last_recorded_time = None
            self.last_recorded_joint_states = None
            self.mode = "follow" if self.master is not None else "standby"
            log.info("Recording discarded → %s", self.mode)

    def start_playback(self, action_id: str, mode: PlayMode) -> Action:
        actions = self.start_playback_queue([action_id], mode)
        return actions[0]

    def start_playback_queue(self, action_ids: list[str], mode: PlayMode) -> list[Action]:
        """Play one or more actions in sequence. Requires ONLY slave arm (master optional)."""
        if not action_ids:
            raise ControllerError("请至少选择一个动作")
        actions: list[Action] = []
        for aid in action_ids:
            action = self.library.get(aid)
            if not action.frames:
                raise ControllerError(f"动作「{action.name}」没有有效帧")
            actions.append(action)

        with self.lock:
            self._reject_if_motion_locked()
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先收回硬件")
            if not self.slaves:
                raise ControllerError("从臂未连接，无法执行动作")
            origin = "follow" if self.mode == "follow" else "standby"
            started_from_standby = self.mode == "standby"
            self._cancel_reservation_locked("busy")

        torque_js = self._ensure_slave_torque()
        from_js = (
            self._read_measured_pose_for_start(torque_js)
            if started_from_standby
            else torque_js
        )
        with self.lock:
            self._reject_if_motion_locked()
            if not self.slaves or self.mode == "released":
                raise ControllerError("从臂状态已变化，无法执行动作")
            self._cancel_reservation_locked("busy")
            self._stop_active_locked(cancel_run_reason="replaced")
            self.play_queue = actions
            self.play_queue_index = 0
            self.current_play_mode = mode
            self.playback_origin = origin
            self.playback_loop_count = 1 if mode == "loop" else 0
            self.last_error = None
            self._begin_transition_to_action_locked(
                from_js=from_js,
                action=actions[0],
                play_mode=mode,
                min_duration_s=self.cfg.transition_time_s,
            )
            return actions

    def stop_playback(self) -> None:
        with self.lock:
            self._cancel_autoplay_locked()
            self._cancel_reservation_locked("stopped")
            if self.mode in ("playback", "transition", "return_to_follow"):
                origin = self.playback_origin
                self._stop_active_locked(cancel_run_reason="stopped")
                if not self.slaves:
                    self.mode = "offline"
                elif origin == "follow" and self.master is not None:
                    self._begin_return_to_follow_locked()
                else:
                    self.mode = "standby"
            elif self._active_run_id is not None:
                self._finish_run_locked(self._active_run_id, "stopped", "stopped")

    def home_and_disable(self) -> None:
        """Slowly move slave to zero pose, settle, then disable torque and stay in standby."""
        with self.lock:
            self._reject_if_motion_locked()
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出")
            if not self.slaves:
                raise ControllerError("从臂未连接")
            self._cancel_reservation_locked("busy")
            self._stop_active_locked(cancel_run_reason="replaced")
            if not any(getattr(s, "torque_enabled", True) for s in self.slaves):
                self.mode = "standby"
                return
            self.mode = "standby"
            fallback_js = self._current_output_js()

        from_js = self._read_measured_pose_for_start(fallback_js)
        with self.lock:
            self._reject_if_motion_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出")
            if not self.slaves:
                raise ControllerError("从臂未连接")
            if not any(getattr(s, "torque_enabled", True) for s in self.slaves):
                self.mode = "standby"
                return
            self._cancel_reservation_locked("busy")
            self._stop_active_locked(cancel_run_reason="replaced")
            home_js = {k: 0.0 for k in ALL_JOINTS}
            duration = self._adaptive_duration(
                from_js, home_js, self.cfg.home_disable_time_s, max_vel_rad_s=0.6
            )
            self.last_output_joint_states = deepcopy(from_js)
            self.transition_kind = "to_home"
            self.transition_start_time = time.monotonic()
            self.transition_duration_s = duration
            self._transition_duration_locked = True
            self.transition_from_js = deepcopy(from_js)
            self.transition_to_js = home_js
            self._transition_disable_on_finish = True
            self._home_settle_until = None
            self.mode = "transition"
            self.last_error = None
            log.info("Smooth home-and-disable started (%.2fs)", duration)

    def move_to_pose(
        self,
        target_js: dict[str, object],
        max_vel_rad_s: Optional[float] = None,
    ) -> dict:
        """Slowly move slave arm to a validated 7-axis target pose via S-curve transition.

        Allowed only in ``standby`` or while retargeting an active ``to_pose`` transition.
        Does not require a leader arm.
        """
        if max_vel_rad_s is not None:
            if not is_finite_real(max_vel_rad_s) or float(max_vel_rad_s) <= 0.0:
                raise KeyframeValidationError("INVALID_POSE", "max_vel_rad_s 必须是大于 0 的有限数值")

        cfg_cap = max(0.05, min(2.0, float(self.cfg.keyframe_max_vel_rad_s)))
        vel = (
            max(0.05, min(cfg_cap, float(max_vel_rad_s)))
            if max_vel_rad_s is not None
            else cfg_cap
        )

        # Validate pose structure & soft limits up front BEFORE touching hardware torque
        with self.lock:
            self._reject_if_motion_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先收回硬件")
            if not self.slaves:
                raise ControllerError("从臂未连接")
            allowed_now = self.mode == "standby" or (
                self.mode == "transition" and self.transition_kind == "to_pose"
            )
            if not allowed_now:
                raise ControllerError("当前模式不支持移姿，请先停止当前任务回到待机")
            fallback_grip = float(self._current_output_js().get("gripper", 0.0))
            validate_pose(
                target_js,
                require_gripper=False,
                fallback_gripper=fallback_grip,
                label="目标姿态",
            )
            started_from_standby = self.mode == "standby"
            self._cancel_autoplay_locked()
            self._cancel_reservation_locked("busy")

        if started_from_standby:
            torque_js = self._ensure_slave_torque()
            from_js = self._read_measured_pose_for_start(torque_js)
        else:
            with self.lock:
                from_js = self._current_output_js()

        with self.lock:
            self._reject_if_motion_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先收回硬件")
            if not self.slaves:
                raise ControllerError("从臂未连接")
            allowed_after = self.mode == "standby" or (
                self.mode == "transition" and self.transition_kind == "to_pose"
            )
            if not allowed_after:
                raise ControllerError("状态已变化，无法执行移姿，请重试")
            if not started_from_standby or self.mode == "transition":
                # Re-sample the live commanded pose under lock for seamless retargeting
                # (also prevents a concurrent standby request from rewinding last_output_joint_states)
                from_js = self._current_output_js()
            validated_target = validate_pose(
                target_js,
                require_gripper=False,
                fallback_gripper=float(from_js.get("gripper", 0.0)),
                label="目标姿态",
            )
            self._cancel_autoplay_locked()
            self._cancel_reservation_locked("busy")
            self._stop_active_locked(cancel_run_reason="replaced")
            duration = compute_pose_transition_duration(
                from_js,
                validated_target,
                max_vel_rad_s=vel,
                min_duration_s=0.15,
            )
            self.last_output_joint_states = deepcopy(from_js)
            self.transition_kind = "to_pose"
            self.transition_start_time = time.monotonic()
            self.transition_duration_s = duration
            self._transition_duration_locked = True
            self.transition_from_js = deepcopy(from_js)
            self.transition_to_js = deepcopy(validated_target)
            self.mode = "transition"
            self.last_error = None
            log.info(
                "Smooth pose transition started (%.2fs, cap=%.2f rad/s)",
                duration,
                vel,
            )
        return self.snapshot()

    def pause(self) -> None:
        """Emergency stop: halt all commands (also aborts Phase-1 recover motion)."""
        with self.lock:
            self._motion_epoch += 1
            self._cancel_autoplay_locked()
            self._boot_autoplay_consumed = True
            self._cancel_reservation_locked("estop")
            if self._recovering:
                self._recover_abort.set()
                self.last_error = "已中止复位（急停）"
                log.warning("Emergency stop aborted ongoing recover")
                return
            if self.mode in ("paused", "offline", "released"):
                return
            self._stop_active_locked(cancel_run_reason="estop")
            self.mode = "paused"
            log.warning("Paused (emergency stop; slave holding current pose)")

    def resume(self) -> None:
        """Leave paused mode safely into standby (aborts recover Phase 1 if active)."""
        with self.lock:
            if self._recovering:
                if self._recover_phase2:
                    raise ControllerError("电机正在重新握手，请稍候片刻再解除锁定")
                self._recover_abort.set()
                self.mode = "standby" if self.slaves else "offline"
                self.last_error = None
                log.info("Recover Phase 1 aborted by resume → %s", self.mode)
                return
            if self.mode != "paused":
                return
            self.mode = "standby" if self.slaves else "offline"
            self.last_error = None
            log.info("Unlocked from paused → %s", self.mode)

    def set_safety(self, enabled: bool) -> None:
        with self.lock:
            self.safety_enabled = bool(enabled)
            log.warning("Safety mode %s", "ENABLED" if enabled else "DISABLED")
            if not enabled:
                self.last_error = None

    def release_hardware(self) -> dict:
        """Safely home/disable slave, close all serial ports, and pause auto-online."""
        with self._probe_lock:
            with self.lock:
                self._reject_if_motion_locked()
                self._cancel_autoplay_locked()
                self._boot_autoplay_consumed = True
                self._cancel_reservation_locked("busy")
                self._stop_active_locked(cancel_run_reason="replaced")
                self.mode = "released"
                master = self.master
                slaves = list(self.slaves)
                last_out = deepcopy(self.last_output_joint_states)
                self.last_error = None

            try:
                for slave in slaves:
                    slave.safe_shutdown(from_js=last_out)
            except Exception as e:  # noqa: BLE001
                with self.lock:
                    self.mode = "paused"
                    self.last_error = f"硬件让权失败: {e}"
                raise ControllerError(self.last_error) from e

            with self.lock:
                self.master = None
                self.master_port = None
                self.slaves = []
                self.slave_port = None

            if master is not None:
                try:
                    master.close()
                except Exception as e:  # noqa: BLE001
                    log.warning("Release master close failed: %s", e)
            for s in slaves:
                try:
                    s.close()
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] release close failed: %s", s.name, e)
            self._release_mode_lock()
            log.info("Hardware released to external programs")
        return self.snapshot()

    def enter_released_on_boot(self, reason: str) -> None:
        """Start directly in ``released`` before the supervisor loop probes USB."""
        with self._probe_lock:
            with self.lock:
                self._boot_autoplay_consumed = True
                self.mode = "released"
                self.last_error = reason
            self._release_mode_lock()

    def claim_hardware(self) -> dict:
        """Reclaim hardware ownership and run a single serialized probe."""
        with self._probe_lock:
            with self.lock:
                if self.mode != "released":
                    return self.snapshot()
                self._boot_autoplay_consumed = True
                self._failed_master_probes.clear()
                self.mode = "offline"
                self.last_error = None
            self.probe_hardware_once()
        return self.snapshot()

    def set_mock_hardware(self, slave: Optional[bool] = None, master: Optional[bool] = None) -> dict:
        if not self.cfg.mock:
            raise ControllerError("仅 REBOT_MOCK=1 模式下支持模拟热插拔")
        with self.lock:
            if slave is not None:
                self._mock_want_slave = bool(slave)
            if master is not None:
                self._mock_want_master = bool(master)
        self.probe_hardware_once()
        return self.snapshot()

    def recover(self) -> dict:
        """Two-phase recovery from a single DM motor CAN/power drop.

        Serialized with control thread via SlaveArm._io_lock and self._recovering.
        """
        with self.lock:
            if self._recovering:
                return self.snapshot()
            if not self.slaves:
                raise ControllerError("从臂未连接，无法复位")
            self._cancel_autoplay_locked()
            self._boot_autoplay_consumed = True
            self._recovering = True
            self._recover_phase2 = False
            self._recover_progress = 0.0
            self._recover_abort.clear()
            self._cancel_reservation_locked("busy")
            self._stop_active_locked(cancel_run_reason="replaced")
            self.mode = "paused"
            self.last_error = None
            from_js = deepcopy(self._current_output_js())
            slaves = list(self.slaves)
        log.warning("Recover requested")

        try:
            aborted = False
            if from_js:
                home_js = {k: 0.0 for k in ALL_JOINTS}
                home_js["gripper"] = float(from_js.get("gripper", 0.0))
                aborted = not self._blend_slave_during_recover(slaves, from_js, home_js)

            if not aborted and not self._recover_abort.is_set():
                with self.lock:
                    self._recover_phase2 = True
                    self._recover_progress = 1.0
                errors: list[str] = []
                measured: dict[str, float] = {}
                for slave in slaves:
                    try:
                        m = slave.recover()
                        if m and not measured:
                            measured = m
                    except Exception as e:  # noqa: BLE001
                        log.exception("[%s] recover failed", slave.name)
                        errors.append(f"{slave.name}: {e}")

                with self.lock:
                    base = dict(self.last_output_joint_states or {k: 0.0 for k in ALL_JOINTS})
                    for k, v in measured.items():
                        if k in ALL_JOINTS and math.isfinite(v):
                            base[k] = v
                    self.last_output_joint_states = clamp_joint_states_rad(base)
                    if errors:
                        self.last_error = "recover: " + "; ".join(errors)
        finally:
            with self.lock:
                self._recover_phase2 = False
                self._recover_progress = 0.0
                self._recovering = False
                self._recover_abort.clear()
        return self.snapshot()

    def _blend_slave_during_recover(
        self,
        slaves: list[SlaveArm | MockSlave],
        from_js: dict[str, float],
        to_js: dict[str, float],
    ) -> bool:
        duration = self._adaptive_duration(
            from_js, to_js, self.cfg.recover_blend_time_s, max_vel_rad_s=0.6
        )
        if duration <= 0 or not slaves:
            return True
        steps = max(1, int(duration * self.cfg.update_rate_hz))
        dt = duration / steps
        for step in range(1, steps + 1):
            if self._recover_abort.is_set():
                return False
            with self.lock:
                if self.mode != "paused":
                    return False
            a = step / steps
            a = a * a * (3 - 2 * a)
            js = clamp_joint_states_rad(
                {k: float(from_js.get(k, 0.0)) + a * (to_js[k] - float(from_js.get(k, 0.0))) for k in ALL_JOINTS}
            )
            for slave in slaves:
                try:
                    slave.send_joint_states(js)
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] recover blend send failed: %s", slave.name, e)
            with self.lock:
                self.last_output_joint_states = deepcopy(js)
                self._recover_progress = round(step / steps, 3)
            if self._recover_abort.wait(timeout=dt):
                return False
        return True

    # ------------------------------------------------------------------
    # Internal mode transitions
    # ------------------------------------------------------------------
    def _stop_active_locked(
        self,
        cancel_run_reason: Optional[str] = "replaced",
        fail_run: bool = False,
    ) -> None:
        self._motion_epoch += 1
        if cancel_run_reason is not None and self._active_run_id is not None:
            self._finish_run_locked(
                self._active_run_id,
                "failed" if fail_run else "stopped",
                cancel_run_reason,
            )
        if self.mode == "record":
            self.record_buffer = []
            self.record_action_name = None
            self.record_start_time = None
            self.last_recorded_time = None
            self.last_recorded_joint_states = None
        self._pending_record_name = None
        self.play_queue = []
        self.play_queue_index = 0
        self.current_action = None
        self.current_play_mode = None
        self.playback_origin = "standby"
        self.play_start_time = None
        self.play_index = 0
        self.playback_loop_count = 0
        self.transition_kind = None
        self.transition_start_time = None
        self._transition_duration_locked = False
        self.transition_from_js = None
        self.transition_to_js = None
        self.transition_target_action = None
        self.transition_target_mode = None
        self._transition_disable_on_finish = False
        self._home_settle_until = None
        self._home_next_action = None
        self._home_is_end = False
        self._active_run_last_send_ok = False
        self.return_start_time = None
        self.return_from_js = None

    def _begin_record_locked(self, name: Optional[str]) -> None:
        self._stop_active_locked()
        self.record_buffer = []
        self.record_action_name = name
        self.record_start_time = time.monotonic()
        self.last_recorded_time = 0.0
        self.last_recorded_joint_states = None
        self.mode = "record"
        init = self.last_output_joint_states or self.last_joint_states
        if init is not None:
            snap = deepcopy(init)
            self.record_buffer.append({"t": 0.0, "joint_states": snap})
            self.last_recorded_joint_states = deepcopy(snap)
        log.info("Recording started (name=%s)", name)

    def _begin_transition_to_action_locked(
        self,
        from_js: dict[str, float],
        action: Action,
        play_mode: PlayMode,
        min_duration_s: float,
    ) -> None:
        raw_first = action.frames[0]["joint_states"]
        # Validate completeness of target frame up front; leave missing arm joints
        # for _apply_safety to catch cleanly rather than injecting 0.0.
        to_js = clamp_joint_states_rad(deepcopy(raw_first))
        if "gripper" not in to_js:
            to_js["gripper"] = float(from_js.get("gripper", 0.0))
        duration = self._adaptive_duration(from_js, to_js, min_duration_s)
        self.transition_kind = "to_action"
        self.transition_start_time = time.monotonic()
        self.transition_duration_s = duration
        self._transition_duration_locked = True
        self.last_output_joint_states = deepcopy(from_js)
        self.transition_from_js = deepcopy(from_js)
        self.transition_to_js = to_js
        self.transition_target_action = action
        self.transition_target_mode = play_mode
        self.current_action = None
        self.play_start_time = None
        self.play_index = 0
        self.mode = "transition"
        log.info(
            "Transition → action %s (%s) over %.2fs (mode=%s, queue=%d/%d)",
            action.id, action.name, duration, play_mode,
            self.play_queue_index + 1, max(1, len(self.play_queue)),
        )

    def _begin_home_transition_locked(
        self,
        from_js: dict[str, float],
        next_action: Optional[Action],
        is_end: bool,
    ) -> None:
        home_js = _home_target_keeping_gripper(from_js)
        duration = self._adaptive_duration(
            from_js, home_js, self.cfg.home_disable_time_s, max_vel_rad_s=_HOME_MAX_VEL_RAD_S
        )
        self.transition_kind = "to_home"
        self.transition_start_time = time.monotonic()
        self.transition_duration_s = duration
        self._transition_duration_locked = True
        self.last_output_joint_states = deepcopy(from_js)
        self.transition_from_js = deepcopy(from_js)
        self.transition_to_js = home_js
        self._transition_disable_on_finish = False
        self._home_settle_until = None
        self._home_next_action = next_action
        self._home_is_end = is_end
        self._active_run_last_send_ok = False
        self.current_action = None
        self.play_start_time = None
        self.play_index = 0
        self.mode = "transition"
        self._set_run_phase_locked(
            self._active_run_id,
            "homing_end" if is_end else "homing_start",
        )
        log.info(
            "Trigger auto-home (%s) over %.2fs (keeping gripper=%.3f)",
            "end" if is_end else "start",
            duration,
            home_js.get("gripper", 0.0),
        )

    def _begin_playback_locked(self, action: Action, mode: PlayMode) -> None:
        self.current_action = action
        self.current_play_mode = mode
        self.play_start_time = time.monotonic()
        self.play_index = 0
        self.mode = "playback"
        if self._active_run_id is not None:
            self._set_run_phase_locked(self._active_run_id, "playing")
        log.info(
            "Playback start: %s (%s, %.2fs, %s, queue=%d/%d)",
            action.id, action.name, action.duration_s, mode,
            self.play_queue_index + 1, max(1, len(self.play_queue)),
        )

    def _begin_return_to_follow_locked(self) -> None:
        from_js = self._current_output_js()
        self.play_queue = []
        self.play_queue_index = 0
        self.current_action = None
        self.current_play_mode = None
        self.play_start_time = None
        self.play_index = 0
        self.playback_loop_count = 0
        self.return_start_time = time.monotonic()
        self.return_from_js = from_js
        self.mode = "return_to_follow"
        log.info("Return-to-follow start (%.2fs)", self.cfg.return_time_s)

    # ------------------------------------------------------------------
    # Per-tick updates
    # ------------------------------------------------------------------
    def _update_recording(self, js: dict) -> None:
        with self.lock:
            if self.mode != "record" or self.record_start_time is None:
                return
            t_rel = time.monotonic() - self.record_start_time
            if (
                self.last_recorded_time is not None
                and (t_rel - self.last_recorded_time) < self.cfg.min_record_interval_s
            ):
                return
            filtered = self._filter(
                js, self.last_recorded_joint_states, alpha=self.cfg.record_filter_alpha
            )
            if not self._changed_enough(
                filtered, self.last_recorded_joint_states, threshold=self.cfg.min_joint_change_rad
            ):
                return
            self.record_buffer.append({"t": t_rel, "joint_states": deepcopy(filtered)})
            self.last_recorded_joint_states = deepcopy(filtered)
            self.last_recorded_time = t_rel

    def _read_master_live(self) -> Optional[dict[str, float]]:
        master = self.master
        if master is None:
            return None
        try:
            js = master.get_fashionstar_joint_states()
            if js:
                with self.lock:
                    self.last_joint_states = deepcopy(js)
                return js
            return None
        except (serial.SerialException, OSError) as e:
            self._handle_master_disconnect(str(e))
            return None

    def _update_transition(self) -> tuple[Optional[dict[str, float]], bool]:
        """Return (target_joint_states, should_disable_slaves_outside_lock)."""
        js, should_disable, _epoch = self._update_transition_with_epoch()
        return js, should_disable

    def _update_transition_with_epoch(self) -> tuple[Optional[dict[str, float]], bool, int]:
        """Return (target_joint_states, should_disable_slaves_outside_lock, motion_epoch)."""
        with self.lock:
            if self.mode != "transition":
                return None, False, self._motion_epoch
            kind = self.transition_kind
            pre_epoch = self._motion_epoch

        live_master_js: Optional[dict[str, float]] = None
        if kind in ("to_follow", "to_record"):
            live_master_js = self._read_master_live()
            if live_master_js is None and self.master is None:
                with self.lock:
                    return None, False, self._motion_epoch

        with self.lock:
            if (
                self.mode != "transition"
                or self.transition_start_time is None
                or self._motion_epoch != pre_epoch
            ):
                return None, False, self._motion_epoch
            from_js = self.transition_from_js
            if from_js is None:
                self._stop_active_locked()
                self.mode = "standby" if self.slaves else "offline"
                return None, False, self._motion_epoch

            if kind in ("to_follow", "to_record"):
                if live_master_js is None:
                    return deepcopy(self.last_output_joint_states or from_js), False, self._motion_epoch
                to_js = clamp_joint_states_rad(live_master_js)
                # Lock adaptive duration ONCE on the first live master reading
                # so alpha never moves backwards while tracking a moving master.
                if not self._transition_duration_locked:
                    self.transition_duration_s = self._adaptive_duration(
                        from_js, to_js, self.cfg.follow_transition_time_s
                    )
                    self.transition_start_time = time.monotonic()
                    self._transition_duration_locked = True
            else:
                to_js = self.transition_to_js
                if to_js is None:
                    self._stop_active_locked()
                    self.mode = "standby" if self.slaves else "offline"
                    return None, False, self._motion_epoch

            elapsed = time.monotonic() - self.transition_start_time
            T = max(1e-6, self.transition_duration_s)
            alpha = elapsed / T

            if kind == "to_home" and alpha >= 1.0:
                # Hold at 0.0 for 0.35s so motors physically settle before finishing
                if self._home_settle_until is None:
                    self._home_settle_until = time.monotonic() + _HOME_SETTLE_S
                    if self._home_is_end:
                        self._active_run_last_send_ok = False
                    return deepcopy(to_js), False, self._motion_epoch
                if time.monotonic() < self._home_settle_until:
                    if self._home_is_end:
                        self._active_run_last_send_ok = False
                    return deepcopy(to_js), False, self._motion_epoch
                disable_after = self._transition_disable_on_finish
                if disable_after:
                    return None, True, self._motion_epoch
                next_action = self._home_next_action
                if next_action is not None:
                    self._home_next_action = None
                    self._home_settle_until = None
                    self._home_is_end = False
                    self._set_run_phase_locked(self._active_run_id, "approach")
                    self._begin_transition_to_action_locked(
                        from_js=deepcopy(to_js),
                        action=next_action,
                        play_mode="once",
                        min_duration_s=self.cfg.transition_time_s,
                    )
                    return deepcopy(to_js), False, self._motion_epoch
                if self._home_is_end:
                    run_id = self._active_run_id
                    last_ok = self._active_run_last_send_ok
                    if last_ok:
                        self._finish_run_locked(run_id, "completed", "completed")
                        log.info("Trigger end-home completed → standby (torque kept)")
                    else:
                        self._finish_run_locked(run_id, "failed", "send_failed")
                        log.warning("Trigger end-home finished without confirmed final send")
                    self._stop_active_locked(cancel_run_reason=None)
                    self.mode = "standby"
                    return None, False, self._motion_epoch
                self._stop_active_locked()
                self.mode = "standby"
                return None, False, self._motion_epoch

            if alpha >= 1.0:
                if kind == "to_action":
                    action = self.transition_target_action
                    play_mode = self.transition_target_mode or "once"
                    self.transition_kind = None
                    self.transition_start_time = None
                    self.transition_from_js = None
                    self.transition_to_js = None
                    self.transition_target_action = None
                    self.transition_target_mode = None
                    if action is not None:
                        self._begin_playback_locked(action, play_mode)
                        return deepcopy(to_js), False, self._motion_epoch
                    self.mode = "standby"
                    return deepcopy(to_js), False, self._motion_epoch

                if kind == "to_follow":
                    self._stop_active_locked()
                    self.mode = "follow"
                    return deepcopy(to_js), False, self._motion_epoch

                if kind == "to_record":
                    pending_name = self._pending_record_name
                    self._begin_record_locked(pending_name)
                    return deepcopy(to_js), False, self._motion_epoch

                if kind == "to_pose":
                    final_js = deepcopy(to_js)
                    self._stop_active_locked(cancel_run_reason=None)
                    self.mode = "standby"
                    log.info("Smooth pose transition completed → standby")
                    return final_js, False, self._motion_epoch

            if kind == "to_home" and self._home_is_end:
                self._active_run_last_send_ok = False
            return self._blend(from_js, to_js, alpha), False, self._motion_epoch

    def _finish_home_and_disable(self, expected_epoch: Optional[int] = None) -> None:
        with self.lock:
            if expected_epoch is not None and self._motion_epoch != expected_epoch:
                return
            if self.mode != "transition" or self.transition_kind != "to_home":
                return
            slaves = list(self.slaves)
        try:
            for slave in slaves:
                slave.disable_at_home()
        except Exception as e:  # noqa: BLE001
            with self.lock:
                if expected_epoch is not None and self._motion_epoch != expected_epoch:
                    return
                self.last_error = f"回零失能失败: {e}"
                self._stop_active_locked()
                self.mode = "paused"
            return
        with self.lock:
            if expected_epoch is not None and self._motion_epoch != expected_epoch:
                return
            if self.mode == "transition" and self.transition_kind == "to_home":
                self._stop_active_locked()
                self.mode = "standby"
                log.info("Home measured; slave torque disabled")

    def _update_playback(self) -> Optional[dict[str, float]]:
        js, _epoch = self._update_playback_with_epoch()
        return js

    def _update_playback_with_epoch(self) -> tuple[Optional[dict[str, float]], int]:
        with self.lock:
            if self.mode != "playback" or self.current_action is None:
                return None, self._motion_epoch
            seq = self.current_action.frames
            if not seq:
                self._stop_active_locked()
                self.mode = "standby"
                return None, self._motion_epoch

            elapsed = time.monotonic() - (self.play_start_time or time.monotonic())
            total = float(seq[-1]["t"]) if len(seq) > 1 else 0.0

            if len(seq) == 1 or total <= 1e-9 or elapsed >= total:
                # Always anchor the next transition to the actual commanded slave pose
                actual_pose = self._current_output_js()
                target_end = deepcopy(seq[-1]["joint_states"])
                has_next = self.play_queue_index + 1 < len(self.play_queue)
                if has_next:
                    self.play_queue_index += 1
                    next_action = self.play_queue[self.play_queue_index]
                    self._begin_transition_to_action_locked(
                        from_js=actual_pose,
                        action=next_action,
                        play_mode=self.current_play_mode or "once",
                        min_duration_s=self.cfg.queue_blend_time_s,
                    )
                    return actual_pose, self._motion_epoch

                if self.current_play_mode == "loop" and self.play_queue:
                    self.play_queue_index = 0
                    self.playback_loop_count += 1
                    first_action = self.play_queue[0]
                    self._begin_transition_to_action_locked(
                        from_js=actual_pose,
                        action=first_action,
                        play_mode="loop",
                        min_duration_s=self.cfg.loop_blend_time_s,
                    )
                    return actual_pose, self._motion_epoch

                # "once" finished
                if self._active_run_id is not None:
                    # Triggered playback always finishes with auto-home (keeping gripper & torque)
                    self._begin_home_transition_locked(
                        from_js=actual_pose,
                        next_action=None,
                        is_end=True,
                    )
                    return actual_pose, self._motion_epoch
                origin = self.playback_origin
                if origin == "follow" and self.master is not None:
                    self._begin_return_to_follow_locked()
                else:
                    self._stop_active_locked(cancel_run_reason=None)
                    self.mode = "standby"
                    log.info("Once playback completed → standby")
                return target_end, self._motion_epoch

            while (
                self.play_index < len(seq) - 1
                and seq[self.play_index + 1]["t"] < elapsed
            ):
                self.play_index += 1
            while self.play_index > 0 and seq[self.play_index]["t"] > elapsed:
                self.play_index -= 1

            i = self.play_index
            if i >= len(seq) - 1:
                return deepcopy(seq[-1]["joint_states"]), self._motion_epoch
            return self._interpolate(seq[i], seq[i + 1], elapsed), self._motion_epoch

    def _update_return_to_follow(self) -> Optional[dict[str, float]]:
        js, _epoch = self._update_return_to_follow_with_epoch()
        return js

    def _update_return_to_follow_with_epoch(self) -> tuple[Optional[dict[str, float]], int]:
        with self.lock:
            if self.mode != "return_to_follow":
                return None, self._motion_epoch
            pre_epoch = self._motion_epoch
        master_js = self._read_master_live()
        if master_js is None and self.master is None:
            with self.lock:
                return None, self._motion_epoch
        with self.lock:
            if (
                self.mode != "return_to_follow"
                or self.return_start_time is None
                or self._motion_epoch != pre_epoch
            ):
                return None, self._motion_epoch
            elapsed = time.monotonic() - self.return_start_time
            T = self.cfg.return_time_s
            alpha = min(1.0, elapsed / T) if T > 1e-9 else 1.0
            if not master_js:
                return deepcopy(self.last_output_joint_states or {}), self._motion_epoch
            if alpha >= 1.0:
                self._stop_active_locked()
                self.mode = "follow"
                return master_js, self._motion_epoch
            return self._blend(self.return_from_js or master_js, master_js, alpha), self._motion_epoch

    # ------------------------------------------------------------------
    # State snapshot (for /api/state and WS broadcast)
    # ------------------------------------------------------------------
    def _hardware_hint_locked(self) -> Optional[str]:
        if self.mode == "released":
            return "硬件串口已让出给外部程序"
        if not self.slaves:
            return "等待从臂上线（请检查从臂 24V 电源与 USB 连接）"
        if not any(getattr(s, "torque_enabled", True) for s in self.slaves):
            return "从臂已回零卸力（点任意动作将自动重新使能并平滑起步）"
        if self.master is None:
            return "主臂未连接（可直接执行动作回放与回零；插上主臂后自动解锁遥操与录制）"
        return None

    def snapshot(self) -> dict:
        ext_id, ext_name = (
            self._external_mode_provider()
            if self._external_mode_provider is not None
            else (None, None)
        )
        with self.lock:
            recording_frames = len(self.record_buffer) if self.mode == "record" else None
            countdown: Optional[float] = None
            if self._autoplay_deadline is not None and self.mode == "standby":
                countdown = round(max(0.0, self._autoplay_deadline - time.monotonic()), 1)
            active_id = (
                self.current_action.id
                if self.current_action
                else (self.transition_target_action.id if self.transition_target_action else None)
            )
            torque_on = bool(self.slaves) and any(
                getattr(s, "torque_enabled", True) for s in self.slaves
            )
            now_mono = time.monotonic()
            playback_elapsed_s: Optional[float] = None
            playback_duration_s: Optional[float] = None
            if self.mode == "playback" and self.current_action is not None:
                seq = self.current_action.frames
                total = float(seq[-1]["t"]) if len(seq) > 1 else float(self.current_action.duration_s)
                playback_duration_s = round(max(0.0, total), 2)
                if self.play_start_time is not None:
                    e = max(0.0, now_mono - self.play_start_time)
                    if total > 0:
                        e = min(e, total)
                    playback_elapsed_s = round(e, 2)
            elif self.mode == "record" and self.record_start_time is not None:
                playback_elapsed_s = round(max(0.0, now_mono - self.record_start_time), 2)

            transition_progress: Optional[float] = None
            if self.mode == "transition" and self.transition_start_time is not None:
                T = max(1e-6, self.transition_duration_s)
                transition_progress = round(max(0.0, min(1.0, (now_mono - self.transition_start_time) / T)), 3)
            elif self.mode == "return_to_follow" and self.return_start_time is not None:
                T = max(1e-6, self.cfg.return_time_s)
                transition_progress = round(max(0.0, min(1.0, (now_mono - self.return_start_time) / T)), 3)

            recover_phase = (
                ("handshake" if self._recover_phase2 else "homing")
                if self._recovering
                else None
            )
            recover_progress = round(self._recover_progress, 3) if self._recovering else None

            return {
                "ts": time.time(),
                "mode": self.mode,
                "slave_connected": bool(self.slaves),
                "master_connected": self.master is not None,
                "slave_port": self.slave_port,
                "master_port": self.master_port,
                "slave_torque_enabled": torque_on,
                "safety_enabled": self.safety_enabled,
                "recovering": self._recovering,
                "transition_kind": self.transition_kind,
                "active_action_id": active_id,
                "active_queue_ids": [a.id for a in self.play_queue],
                "active_queue_index": self.play_queue_index if self.play_queue else 0,
                "active_play_mode": self.current_play_mode or self.transition_target_mode,
                "active_external_mode_id": ext_id,
                "active_external_mode_name": ext_name,
                "auto_play_countdown_s": countdown,
                "hardware_status_hint": self._hardware_hint_locked(),
                "mock_mode": self.cfg.mock,
                "frame_count": self.frame_count,
                "recording_frames": recording_frames,
                "playback_elapsed_s": playback_elapsed_s,
                "playback_duration_s": playback_duration_s,
                "playback_loop_count": self.playback_loop_count,
                "transition_progress": transition_progress,
                "recover_phase": recover_phase,
                "recover_progress": recover_progress,
                "joint_states": (
                    dict(self.last_output_joint_states)
                    if self.last_output_joint_states
                    else (dict(self.last_joint_states) if self.last_joint_states else {})
                ),
                "master_joint_states": (
                    dict(self.last_joint_states)
                    if (self.master is not None and self.last_joint_states)
                    else None
                ),
                "external_api": {
                    "last_catalog_sync_ts": self._ext_api_last_catalog_sync_ts,
                    "last_catalog_client": self._ext_api_last_catalog_client,
                    "last_trigger_ts": self._ext_api_last_trigger_ts,
                    "last_trigger_client": self._ext_api_last_trigger_client,
                    "last_trigger_action": self._ext_api_last_trigger_action,
                    "last_trigger_status": self._ext_api_last_trigger_status,
                    "last_stop_ts": self._ext_api_last_stop_ts,
                    "last_stop_client": self._ext_api_last_stop_client,
                },
                "last_error": self.last_error,
            }

    # ------------------------------------------------------------------
    # Main control loop
    # ------------------------------------------------------------------
    def _send_safely(
        self,
        target_js: dict[str, float],
        dt: float,
        source: str,
        expected_epoch: Optional[int] = None,
    ) -> Optional[dict[str, float]]:
        with self.lock:
            if expected_epoch is not None and self._motion_epoch != expected_epoch:
                return None
            if not self.slaves or self.mode in ("paused", "offline", "released") or self._recovering:
                return None
            epoch = self._motion_epoch
            owner_run_id = self._active_run_id
            owner_is_end_home = self._home_is_end
            send_js = self._apply_safety(target_js, dt, source=source)
            if send_js is None:
                if owner_run_id is not None and self._active_run_id == owner_run_id:
                    self._finish_run_locked(owner_run_id, "failed", "safety_gate")
                self.pause()
                return None
        try:
            sent_ok = self._broadcast_to_slaves(
                send_js,
                owner_run_id=owner_run_id,
                expected_epoch=epoch,
            )
        except (serial.SerialException, OSError) as e:
            with self.lock:
                if owner_run_id is not None and self._active_run_id == owner_run_id:
                    self._finish_run_locked(owner_run_id, "failed", "send_failed")
            self._handle_slave_disconnect(str(e))
            return None
        except Exception as e:  # noqa: BLE001
            with self.lock:
                if self._motion_epoch != epoch:
                    log.warning("Discarding stale exception from epoch %d (%s): %s", epoch, source, e)
                    return None
                if owner_run_id is not None and self._active_run_id == owner_run_id:
                    self._finish_run_locked(owner_run_id, "failed", "send_failed")
                self.last_error = f"发送异常({source}): {e}"
                self.pause()
            log.exception("Non-serial send error in %s; paused controller", source)
            return None
        with self.lock:
            if self._motion_epoch != epoch:
                return None
            if (
                owner_run_id is not None
                and owner_is_end_home
                and self._active_run_id == owner_run_id
                and self._home_is_end
            ):
                self._active_run_last_send_ok = bool(sent_ok)
        return send_js if sent_ok else None

    def run(self) -> None:
        update_interval = 1.0 / max(1, self.cfg.update_rate_hz)
        push_interval = 1.0 / max(1, self.cfg.ws_push_hz)
        last_push = 0.0
        last_standby_master_read = 0.0

        self.start_hardware_supervisor()
        log.info("Control loop @ %dHz starting (standby-first auto-online)", self.cfg.update_rate_hz)
        try:
            while self.running:
                loop_start = time.monotonic()
                try:
                    self._tick_autoplay()
                    with self.lock:
                        mode = self.mode
                        loop_epoch = self._motion_epoch

                    if mode in ("follow", "record"):
                        js = self._read_master_live()
                        if js:
                            sent = self._send_safely(
                                js, update_interval, source=mode, expected_epoch=loop_epoch
                            )
                            if sent is not None:
                                if mode == "record":
                                    with self.lock:
                                        if self._motion_epoch == loop_epoch:
                                            self._update_recording(sent)
                                self.frame_count += 1
                    elif mode == "transition":
                        js, should_disable, epoch = self._update_transition_with_epoch()
                        if js:
                            sent = self._send_safely(
                                js, update_interval, source="transition", expected_epoch=epoch
                            )
                            if sent is not None:
                                self.frame_count += 1
                        if should_disable:
                            self._finish_home_and_disable(expected_epoch=epoch)
                    elif mode == "playback":
                        js, epoch = self._update_playback_with_epoch()
                        if js:
                            sent = self._send_safely(
                                js, update_interval, source="playback", expected_epoch=epoch
                            )
                            if sent is not None:
                                self.frame_count += 1
                    elif mode == "return_to_follow":
                        js, epoch = self._update_return_to_follow_with_epoch()
                        if js:
                            sent = self._send_safely(
                                js, update_interval, source="return_to_follow", expected_epoch=epoch
                            )
                            if sent is not None:
                                self.frame_count += 1
                    elif mode == "standby":
                        if self.master is not None and (loop_start - last_standby_master_read) >= 0.25:
                            last_standby_master_read = loop_start
                            self._read_master_live()
                    elif mode in ("paused", "offline", "released"):
                        pass

                    now = time.monotonic()
                    if now - last_push >= push_interval:
                        last_push = now
                        snap = self.snapshot()
                        for fn in self._listeners:
                            try:
                                fn(snap)
                            except Exception as e:  # noqa: BLE001
                                log.debug("listener error: %s", e)

                    sleep_time = max(0.0, update_interval - (time.monotonic() - loop_start))
                    time.sleep(sleep_time)

                except KeyboardInterrupt:
                    log.info("Control loop interrupted")
                    break
                except Exception as e:  # noqa: BLE001
                    log.exception("Unexpected error in control loop")
                    with self.lock:
                        self.last_error = str(e)
                        if self.mode in ("follow", "record", "transition", "playback", "return_to_follow"):
                            if self._active_run_id is not None:
                                self._finish_run_locked(self._active_run_id, "failed", "loop_error")
                            self.pause()
                    time.sleep(0.2)
        finally:
            self.cleanup()
