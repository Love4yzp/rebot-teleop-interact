"""Pydantic request/response models and the internal Action dataclass."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


ACTION_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

PlayMode = Literal["loop", "once"]
TransitionKind = Literal["to_action", "to_follow", "to_record", "to_home"]
RecoverPhase = Literal["homing", "handshake"]
RunStatus = Literal["running", "completed", "stopped", "failed"]
RunPhase = Literal["homing_start", "approach", "playing", "homing_end"]
AuthMode = Literal["open", "token"]
ControllerMode = Literal[
    "offline",
    "standby",
    "follow",
    "record",
    "transition",
    "playback",
    "return_to_follow",
    "paused",
    "released",
]


# ---------------------------------------------------------------------------
# Internal storage dataclass
# ---------------------------------------------------------------------------

@dataclass
class Action:
    id: str
    name: str
    created_at: str
    updated_at: str
    default_play_mode: PlayMode
    duration_s: float
    frames: list[dict] = field(default_factory=list)
    key: Optional[str] = None

    def meta_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "key": self.key,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "default_play_mode": self.default_play_mode,
            "duration_s": self.duration_s,
            "frame_count": len(self.frames),
        }

    def full_dict(self) -> dict:
        return {**self.meta_dict(), "frames": self.frames}


# ---------------------------------------------------------------------------
# REST request models
# ---------------------------------------------------------------------------

class RecordStartRequest(BaseModel):
    name: Optional[str] = None


class PlayRequest(BaseModel):
    mode: PlayMode = "once"


class PlayQueueRequest(BaseModel):
    action_ids: list[str] = Field(default_factory=list)
    mode: PlayMode = "once"


class SafetyRequest(BaseModel):
    enabled: bool


class ActionPatch(BaseModel):
    name: Optional[str] = None
    default_play_mode: Optional[PlayMode] = None
    key: Optional[str] = None


class TriggerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(..., min_length=1)
    request_id: str = Field(..., min_length=1, max_length=64)


class AuthLoginRequest(BaseModel):
    token: str = Field(..., min_length=1)


class AuthStatusResponse(BaseModel):
    auth_mode: AuthMode
    authenticated: bool


class TriggerResponse(BaseModel):
    run_id: str
    status: RunStatus
    expected_duration_s: float
    deduplicated: bool


class RunStatusResponse(BaseModel):
    run_id: str
    action: str
    request_id: str
    status: RunStatus
    phase: Optional[RunPhase] = None
    reason: Optional[str] = None
    started_at: str
    ended_at: Optional[str] = None
    expected_duration_s: float


class SettingsPatch(BaseModel):
    auto_play_enabled: Optional[bool] = None
    auto_play_action_ids: Optional[list[str]] = None
    auto_play_delay_s: Optional[float] = None


class MockHardwarePatch(BaseModel):
    slave: Optional[bool] = None
    master: Optional[bool] = None


class ExternalModeStopRequest(BaseModel):
    reclaim: bool = True


class HardwareClaimRequest(BaseModel):
    force: bool = False


# ---------------------------------------------------------------------------
# REST response models
# ---------------------------------------------------------------------------

class SettingsState(BaseModel):
    auto_play_enabled: bool = False
    auto_play_action_ids: list[str] = Field(default_factory=list)
    auto_play_delay_s: float = 3.0


class HealthResponse(BaseModel):
    ok: bool
    mode: ControllerMode
    master_connected: bool
    slave_connected: bool
    external_modes_load_error: Optional[str] = None


class StateSnapshot(BaseModel):
    ts: float
    mode: ControllerMode
    slave_connected: bool = False
    master_connected: bool = False
    slave_port: Optional[str] = None
    master_port: Optional[str] = None
    slave_torque_enabled: bool = False
    safety_enabled: bool = True
    recovering: bool = False
    transition_kind: Optional[TransitionKind] = None
    active_action_id: Optional[str] = None
    active_queue_ids: list[str] = Field(default_factory=list)
    active_queue_index: int = 0
    active_play_mode: Optional[PlayMode] = None
    active_external_mode_id: Optional[str] = None
    active_external_mode_name: Optional[str] = None
    auto_play_countdown_s: Optional[float] = None
    hardware_status_hint: Optional[str] = None
    mock_mode: bool = False
    frame_count: int
    recording_frames: Optional[int] = None
    playback_elapsed_s: Optional[float] = None
    playback_duration_s: Optional[float] = None
    playback_loop_count: int = 0
    transition_progress: Optional[float] = None
    recover_phase: Optional[RecoverPhase] = None
    recover_progress: Optional[float] = None
    joint_states: dict = Field(default_factory=dict)
    master_joint_states: Optional[dict] = None
    last_error: Optional[str] = None


class ActionMeta(BaseModel):
    id: str
    name: str
    key: Optional[str] = None
    created_at: str
    updated_at: str
    default_play_mode: PlayMode
    duration_s: float
    frame_count: int


class ExternalModeStatus(BaseModel):
    id: str
    name: str
    description: str = ""
    kind: Literal["webhook", "command"]
    requires_release: bool = True
    ui_url: Optional[str] = None
    active: bool = False
    running: bool = False
    detail: Optional[str] = None
    last_error: Optional[str] = None


class ExternalModeActionResponse(BaseModel):
    mode: ExternalModeStatus
    snapshot: StateSnapshot
