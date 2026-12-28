"""Pydantic request/response models and the internal Action dataclass."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator


ACTION_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_ZERO_WIDTH_CHARS = "\u200b\u200c\u200d\ufeff"
_ZERO_WIDTH_TABLE = str.maketrans("", "", _ZERO_WIDTH_CHARS)
_LINE_SEPARATORS = {"\u2028", "\u2029"}


def normalize_phrase_text(text: str) -> str:
    """Fold case and strip whitespace/punctuation/control chars for phrase matching."""
    folded = text.casefold()
    return "".join(
        ch
        for ch in folded
        if not ch.isspace() and unicodedata.category(ch)[0] not in ("P", "Z", "C")
    )


def _safe_error_text(text: object, max_len: int = 200) -> str:
    safe = str(text).encode("utf-8", errors="replace").decode("utf-8")
    safe = "".join(ch if ch.isprintable() else " " for ch in safe).strip()
    return safe[:max_len] or "字段无效"


_INVOCATION_FIELD_LABELS = {
    "phrases": "口令",
    "objects": "对象词",
    "start": "开场白",
}


def format_validation_error(errors: list[dict]) -> str:
    """Turn a Pydantic error list into one short, field-specific reason."""
    if not errors:
        return "字段无效"
    first = errors[0]
    loc = [str(part) for part in first.get("loc", ()) if part != "body"]
    last = loc[-1] if loc else ""
    if first.get("type") == "missing" and last == "phrases" and (
        "invocation" in loc or loc == ["phrases"]
    ):
        return "口令（phrases）至少填 1 条（条数必须为 1-10）"
    msg = str(first.get("msg", "字段无效"))
    if msg.startswith("Value error, "):
        msg = msg[len("Value error, "):]
    msg = _safe_error_text(msg)
    if last and (
        msg.startswith(last)
        or (
            last in _INVOCATION_FIELD_LABELS
            and msg.startswith(f"{_INVOCATION_FIELD_LABELS[last]}（{last}")
        )
    ):
        return msg
    field = ".".join(_safe_error_text(part) for part in loc)
    if field:
        return f"{field}: {msg}"
    return msg


def _has_disallowed_unicode(text: str) -> bool:
    for ch in text:
        if ch in _LINE_SEPARATORS:
            return True
        if unicodedata.category(ch).startswith("C"):
            return True
    return False


def _format_field_label(field_name: str, display_name: str | None = None) -> str:
    if display_name:
        return f"{display_name}（{field_name}）"
    return field_name


def _clean_invocation_text(
    value,
    *,
    field_name: str,
    max_len: int,
    allow_empty: bool = False,
    display_name: str | None = None,
) -> str:
    label = _format_field_label(field_name, display_name)
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是字符串")
    processed = value.translate(_ZERO_WIDTH_TABLE)
    if _has_disallowed_unicode(processed):
        raise ValueError(f"{label} 不得包含控制字符")
    cleaned = processed.strip()
    if allow_empty:
        if len(cleaned) > max_len:
            raise ValueError(f"{label} 长度不能超过 {max_len} 字符")
    elif not (1 <= len(cleaned) <= max_len):
        raise ValueError(f"{label} 长度必须为 1-{max_len} 字符")
    return cleaned


def _clean_invocation_list(
    value,
    *,
    field_name: str,
    min_items: int,
    max_items: int,
    display_name: str | None = None,
) -> list[str]:
    label = _format_field_label(field_name, display_name)
    if not isinstance(value, list):
        raise ValueError(f"{label} 必须是字符串数组")
    cleaned: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(value):
        item_name = f"{field_name}[{i}]"
        item_label = _format_field_label(item_name, display_name)
        text = _clean_invocation_text(
            item,
            field_name=item_name,
            max_len=32,
            display_name=display_name,
        )
        norm = normalize_phrase_text(text)
        if not norm:
            raise ValueError(f"{item_label} 去掉标点空白后不能为空")
        if norm in seen:
            continue
        seen.add(norm)
        cleaned.append(text)
    if len(cleaned) < min_items:
        raise ValueError(f"{label} 至少填 {min_items} 条（条数必须为 {min_items}-{max_items}）")
    if len(cleaned) > max_items:
        raise ValueError(f"{label} 条数必须为 {min_items}-{max_items}")
    return cleaned


class Invocation(BaseModel):
    """Contract §10.1 action invocation text (trimmed and validated)."""

    model_config = ConfigDict(extra="forbid")

    phrases: list[str]
    objects: list[str] = Field(default_factory=list)
    start: str = ""

    @field_validator("phrases", mode="before")
    @classmethod
    def _validate_phrases(cls, value):
        return _clean_invocation_list(
            value,
            field_name="phrases",
            min_items=1,
            max_items=10,
            display_name="口令",
        )

    @field_validator("objects", mode="before")
    @classmethod
    def _validate_objects(cls, value):
        return _clean_invocation_list(
            value,
            field_name="objects",
            min_items=0,
            max_items=20,
            display_name="对象词",
        )

    @field_validator("start", mode="before")
    @classmethod
    def _validate_start(cls, value):
        return _clean_invocation_text(
            value,
            field_name="start",
            max_len=60,
            allow_empty=True,
            display_name="开场白",
        )

PlayMode = Literal["loop", "once"]
TransitionKind = Literal["to_action", "to_follow", "to_record", "to_home", "to_pose"]
RecoverPhase = Literal["homing", "handshake"]
RunStatus = Literal["running", "completed", "stopped", "failed"]
RunPhase = Literal["homing_start", "approach", "playing", "homing_end"]
AuthMode = Literal["open", "setup_required", "password", "token"]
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
    invocation: Optional[dict] = None

    def meta_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "key": self.key,
            "invocation": self.invocation,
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
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = None
    default_play_mode: Optional[PlayMode] = None
    key: Optional[str] = None
    invocation: Optional[Invocation] = None
    take_over: Optional[StrictBool] = None


class TriggerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(..., min_length=1)
    request_id: str = Field(..., min_length=1, max_length=64)


class AuthSetupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str = Field(..., min_length=1, max_length=256)


class AuthLoginRequest(BaseModel):
    password: Optional[str] = None
    token: Optional[str] = None


class AuthChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(..., min_length=1, max_length=256)
    new_password: str = Field(..., min_length=1, max_length=256)


class AuthStatusResponse(BaseModel):
    auth_mode: AuthMode
    authenticated: bool
    setup_required: bool = False
    password_configured: bool = False
    env_admin_token_active: bool = False
    trigger_key_configured: bool = False
    trigger_key_prefix: Optional[str] = None
    env_trigger_token_active: bool = False


class TriggerKeyCreateResponse(BaseModel):
    key: str
    prefix: str
    trigger_key_configured: bool = True
    trigger_key_prefix: str


class ExternalApiSummary(BaseModel):
    last_catalog_sync_ts: Optional[float] = None
    last_catalog_client: Optional[str] = None
    last_trigger_ts: Optional[float] = None
    last_trigger_client: Optional[str] = None
    last_trigger_action: Optional[str] = None
    last_trigger_status: Optional[int] = None
    last_stop_ts: Optional[float] = None
    last_stop_client: Optional[str] = None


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
    keyframe_editor_enabled: Optional[bool] = None


class MovePoseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    joint_states: dict[str, object]
    max_vel_rad_s: Optional[float] = Field(default=None, gt=0.0, allow_inf_nan=False)


class KeyframeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    joint_states: dict[str, object]
    move_duration_s: float = Field(default=1.5, ge=0.0, le=30.0, allow_inf_nan=False)
    hold_duration_s: float = Field(default=0.2, ge=0.0, le=10.0, allow_inf_nan=False)


class CreateFromKeyframesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = None
    default_play_mode: PlayMode = "once"
    keyframes: list[KeyframeSpec] = Field(..., min_length=2, max_length=64)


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
    keyframe_editor_enabled: bool = False
    keyframe_editor_locked: bool = False
    keyframe_max_vel_rad_s: float = 0.45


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
    external_api: ExternalApiSummary = Field(default_factory=ExternalApiSummary)
    last_error: Optional[str] = None


class ActionMeta(BaseModel):
    id: str
    name: str
    key: Optional[str] = None
    invocation: Optional[Invocation] = None
    created_at: str
    updated_at: str
    default_play_mode: PlayMode
    duration_s: float
    frame_count: int


class CatalogAction(BaseModel):
    key: str
    name: str
    duration_s: float
    invocation: Optional[Invocation] = None


class CatalogResponse(BaseModel):
    revision: str
    actions: list[CatalogAction]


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
