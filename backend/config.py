"""Environment-variable backed configuration."""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path


def _env_float(
    key: str,
    default: float,
    lo: float | None = None,
    hi: float | None = None,
) -> float:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    if lo is not None and val < lo:
        return lo
    if hi is not None and val > hi:
        return hi
    return val


def _env_int(
    key: str,
    default: int,
    lo: int | None = None,
    hi: int | None = None,
) -> int:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    if lo is not None and val < lo:
        return lo
    if hi is not None and val > hi:
        return hi
    return val


def _env_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "")


@dataclass
class Config:
    # --- hardware ---
    master_port: str | None
    slave_port: str | None
    baudrate: int
    update_rate_hz: int
    gripper_exist: bool
    mock: bool                         # synthesize joint data, no real serial I/O
    mock_slave: bool                   # initial slave state when mock=True
    mock_master: bool                  # initial master state when mock=True
    hardware_probe_interval_s: float   # background auto-online poll period
    mode_lock_path: str | None         # optional flock shared with external demos

    # --- recordings ---
    recordings_dir: Path

    # --- timing ---
    return_time_s: float               # slow blend from playback end → live master
    transition_time_s: float           # minimum blend from current → action[0]
    follow_transition_time_s: float    # minimum blend from standby → live master
    queue_blend_time_s: float          # minimum blend between queued actions
    loop_blend_time_s: float           # blend from action[-1] → action[0] when looping
    end_hold_time_s: float             # hold-still pad appended at end of recording
    home_disable_time_s: float         # minimum blend to home before torque disable

    # --- recording filter ---
    record_filter_alpha: float
    min_record_interval_s: float
    min_joint_change_rad: float

    # --- safety (applied across ALL motion modes) ---
    safety_default_enabled: bool
    max_joint_vel_rad_s: float         # per-joint slew limit; clipped each tick
    transition_max_vel_rad_s: float    # adaptive slow speed cap for transitions
    spike_threshold_rad: float         # per-tick |Δ| above this → auto-pause
    recover_blend_time_s: float        # slow blend to home before re-handshake

    # --- auto-play on boot (optional exhibition unattended mode) ---
    auto_play_action: str | None       # optional env override (action id or name)
    auto_play_delay_s: float           # countdown before auto-playing on first boot

    # --- web ---
    ws_push_hz: int
    master_baudrate: int | None = None
    gripper_force: int = 350
    external_modes_file: Path | None = None
    disable_auto_play: bool = False    # hard override blocking both env and settings.json
    keyframe_max_vel_rad_s: float = 0.45   # safe speed cap for web keyframe jog & compilation
    disable_keyframe_editor: bool = False  # hard server lock disabling keyframe editor APIs & toggle
    seed_default_actions: bool = True      # one-time seeding of built-in actions on empty fresh start

    # --- showroom auth & trigger ---
    trigger_token: str | None = None
    admin_token: str | None = None
    require_auth: bool = False
    allowed_origins: tuple[str, ...] = ()
    auth_cookie_ttl_s: int = 7 * 86400
    idempotency_max_entries: int = 512

    @classmethod
    def from_env(cls) -> "Config":
        repo_root = Path(__file__).resolve().parent.parent
        recordings = Path(os.environ.get("REBOT_RECORDINGS_DIR", repo_root / "recordings"))
        ext_modes_raw = os.environ.get("REBOT_EXTERNAL_MODES_FILE")
        external_modes_file = Path(ext_modes_raw) if ext_modes_raw else (recordings / "external_modes.json")
        trigger_token = (os.environ.get("REBOT_TRIGGER_TOKEN") or "").strip() or None
        admin_token = (os.environ.get("REBOT_ADMIN_TOKEN") or "").strip() or None
        origins_raw = os.environ.get("REBOT_ALLOWED_ORIGINS") or ""
        allowed_origins = tuple(o.strip() for o in origins_raw.split(",") if o.strip())
        update_rate_hz = _env_int("REBOT_UPDATE_HZ", 30, 10, 200)
        ws_push_hz = _env_int("REBOT_WS_PUSH_HZ", 10, 1, update_rate_hz)
        max_joint_vel_rad_s = _env_float("REBOT_MAX_JOINT_VEL", 4.0, 0.05, 10.0)
        transition_max_vel_rad_s = _env_float(
            "REBOT_TRANSITION_MAX_VEL",
            0.9,
            0.05,
            min(3.0, max_joint_vel_rad_s),
        )
        keyframe_max_vel = _env_float("REBOT_KEYFRAME_MAX_VEL", 0.45, 0.05, 2.0)
        return cls(
            master_port=os.environ.get("MASTER_PORT") or None,
            slave_port=os.environ.get("SLAVE_PORT") or None,
            baudrate=_env_int("REBOT_BAUDRATE", 921600, 1200, 10_000_000),
            update_rate_hz=update_rate_hz,
            gripper_exist=_env_bool("REBOT_GRIPPER", True),
            mock=_env_bool("REBOT_MOCK", False),
            mock_slave=_env_bool("REBOT_MOCK_SLAVE", True),
            mock_master=_env_bool("REBOT_MOCK_MASTER", True),
            hardware_probe_interval_s=_env_float("REBOT_PROBE_INTERVAL", 1.5, 0.1, 60.0),
            mode_lock_path=os.environ.get("REBOT_MODE_LOCK_PATH") or None,
            recordings_dir=recordings,
            return_time_s=_env_float("REBOT_RETURN_TIME", 2.0, 0.05, 30.0),
            transition_time_s=_env_float("REBOT_TRANSITION_TIME", 0.6, 0.05, 30.0),
            follow_transition_time_s=_env_float("REBOT_FOLLOW_TRANSITION_TIME", 1.5, 0.05, 30.0),
            queue_blend_time_s=_env_float("REBOT_QUEUE_BLEND_TIME", 0.6, 0.05, 30.0),
            loop_blend_time_s=_env_float("REBOT_LOOP_BLEND_TIME", 0.35, 0.05, 30.0),
            end_hold_time_s=_env_float("REBOT_END_HOLD_TIME", 0.15, 0.0, 10.0),
            home_disable_time_s=_env_float("REBOT_HOME_DISABLE_TIME", 2.0, 0.05, 30.0),
            record_filter_alpha=_env_float("REBOT_RECORD_FILTER", 0.35, 0.01, 1.0),
            min_record_interval_s=_env_float("REBOT_MIN_REC_INTERVAL", 0.01, 0.0, 1.0),
            min_joint_change_rad=_env_float("REBOT_MIN_JOINT_CHANGE", 0.003, 0.0, 0.5),
            safety_default_enabled=_env_bool("REBOT_SAFETY_DEFAULT", True),
            max_joint_vel_rad_s=max_joint_vel_rad_s,
            transition_max_vel_rad_s=transition_max_vel_rad_s,
            spike_threshold_rad=_env_float("REBOT_SPIKE_THRESHOLD", 1.5, 0.05, math.pi),
            recover_blend_time_s=_env_float("REBOT_RECOVER_BLEND_TIME", 2.0, 0.05, 30.0),
            auto_play_action=os.environ.get("REBOT_AUTO_PLAY_ACTION") or None,
            auto_play_delay_s=_env_float("REBOT_AUTO_PLAY_DELAY", 3.0, 0.0, 300.0),
            ws_push_hz=ws_push_hz,
            master_baudrate=_env_int("MASTER_BAUDRATE", 0, 0, 10_000_000) or None,
            gripper_force=_env_int("REBOT_GRIPPER_FORCE", 350, 50, 5000),
            external_modes_file=external_modes_file,
            disable_auto_play=_env_bool("REBOT_DISABLE_AUTO_PLAY", False),
            keyframe_max_vel_rad_s=keyframe_max_vel,
            disable_keyframe_editor=_env_bool("REBOT_DISABLE_KEYFRAME_EDITOR", False),
            seed_default_actions=_env_bool("REBOT_SEED_DEFAULT_ACTIONS", True),
            trigger_token=trigger_token,
            admin_token=admin_token,
            require_auth=_env_bool("REBOT_REQUIRE_AUTH", False),
            allowed_origins=allowed_origins,
            auth_cookie_ttl_s=_env_int("REBOT_AUTH_COOKIE_TTL_S", 7 * 86400, 60),
            idempotency_max_entries=_env_int("REBOT_IDEMPOTENCY_MAX_ENTRIES", 512, 256),
        )
