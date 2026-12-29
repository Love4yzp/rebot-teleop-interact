"""L3 Sanity Bounds tests for runtime config, Compose files, and Dockerfile.

Validates that configurations are structurally valid and fall inside safe physical
and security intervals without pinning exact tuning defaults.
"""
from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from backend.config import Config

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_BASE = REPO_ROOT / "deploy" / "docker-compose.yml"
COMPOSE_SHOWROOM = REPO_ROOT / "deploy" / "docker-compose.showroom.yml"
DOCKERFILE = REPO_ROOT / "deploy" / "Dockerfile"

_ENV_PREFIXES = ("REBOT_",)
_ENV_EXACT = {"MASTER_PORT", "SLAVE_PORT", "MASTER_BAUDRATE"}


class _ComposeLoader(yaml.SafeLoader):
    """YAML SafeLoader extended to accept Docker Compose custom tags."""


def _construct_compose_override(loader: yaml.SafeLoader, node: yaml.Node) -> Any:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return loader.construct_scalar(node)


_ComposeLoader.add_constructor("!override", _construct_compose_override)


def _load_compose(path: Path) -> dict[str, Any]:
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeLoader)
    assert isinstance(data, dict), f"{path.name} must parse to a YAML mapping"
    return data


def _clear_rebot_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith(_ENV_PREFIXES) or key in _ENV_EXACT:
            monkeypatch.delenv(key, raising=False)


def _parse_volume_entry(entry: Any) -> tuple[str | None, str | None]:
    """Return (source, target) for either short-string or long-dict Compose volume syntax."""
    if isinstance(entry, str):
        parts = entry.split(":")
        if len(parts) >= 2:
            return parts[0].strip(), parts[1].strip()
        return None, parts[0].strip()
    if isinstance(entry, dict):
        src = entry.get("source")
        tgt = entry.get("target")
        return (str(src).strip() if src is not None else None,
                str(tgt).strip() if tgt is not None else None)
    return None, None


def _has_hardcoded_secret_default(raw: Any) -> bool:
    """Return True if a Compose env value embeds a non-empty literal or fallback secret."""
    if raw is None:
        return False
    val = str(raw).strip()
    if not val:
        return False
    # Accept required substitution like ${VAR:?reason} or empty default like ${VAR:-}
    match = re.fullmatch(r"\$\{[A-Za-z_][A-Za-z0-9_]*(:?[-?])(.*)\}", val)
    if match:
        op, rest = match.group(1), match.group(2)
        if op in (":?", "?"):
            return False
        return rest != ""
    return True


def _parse_dockerfile_stages(path: Path) -> list[tuple[str | None, list[tuple[str, str]]]]:
    """Parse Dockerfile into (stage_alias, [(INSTRUCTION, raw_args), ...]) honoring continuations."""
    logical_lines: list[str] = []
    buf = ""
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            if not buf:
                continue
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
        else:
            buf += stripped
            logical_lines.append(buf.strip())
            buf = ""
    if buf.strip():
        logical_lines.append(buf.strip())

    stages: list[tuple[str | None, list[tuple[str, str]]]] = []
    cur_alias: str | None = None
    cur_instrs: list[tuple[str, str]] = []
    for line in logical_lines:
        parts = line.split(None, 1)
        instr = parts[0].upper()
        args = parts[1].strip() if len(parts) > 1 else ""
        if instr == "FROM":
            if cur_instrs or cur_alias is not None:
                stages.append((cur_alias, cur_instrs))
            alias_match = re.search(r"\bAS\s+(\S+)\s*$", args, flags=re.IGNORECASE)
            cur_alias = alias_match.group(1) if alias_match else None
            cur_instrs = [(instr, args)]
        else:
            cur_instrs.append((instr, args))
    if cur_instrs or cur_alias is not None:
        stages.append((cur_alias, cur_instrs))
    return stages


def _extract_env_assignments(args: str) -> dict[str, str]:
    """Parse Docker ENV instruction arguments (`KEY=VALUE ...` or legacy `KEY VALUE`)."""
    assignments: dict[str, str] = {}
    if "=" in args:
        for match in re.finditer(r'([A-Za-z_][A-Za-z0-9_]*)=("(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|\S+)', args):
            key = match.group(1)
            val = match.group(2)
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            assignments[key] = val
    else:
        parts = args.split(None, 1)
        if len(parts) == 2:
            assignments[parts[0]] = parts[1].strip().strip('"').strip("'")
    return assignments


# ---------------------------------------------------------------------------
# Default Config Sanity Bounds (no exact tuning defaults pinned)
# ---------------------------------------------------------------------------

def test_default_config_within_safe_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_rebot_env(monkeypatch)
    cfg = Config.from_env()

    float_fields = (
        "hardware_probe_interval_s",
        "return_time_s",
        "transition_time_s",
        "follow_transition_time_s",
        "queue_blend_time_s",
        "loop_blend_time_s",
        "end_hold_time_s",
        "home_disable_time_s",
        "record_filter_alpha",
        "min_record_interval_s",
        "min_joint_change_rad",
        "max_joint_vel_rad_s",
        "transition_max_vel_rad_s",
        "spike_threshold_rad",
        "recover_blend_time_s",
        "auto_play_delay_s",
        "keyframe_max_vel_rad_s",
    )
    for name in float_fields:
        value = getattr(cfg, name)
        assert math.isfinite(value), f"{name} must be finite, got {value!r}"

    # Rates & bus
    assert 10 <= cfg.update_rate_hz <= 200
    assert 1 <= cfg.ws_push_hz <= cfg.update_rate_hz
    assert cfg.baudrate > 0
    assert 0 < cfg.hardware_probe_interval_s <= 60.0

    # Motion timing bounds
    assert 0 < cfg.return_time_s <= 30.0
    assert 0 < cfg.transition_time_s <= 30.0
    assert 0 < cfg.follow_transition_time_s <= 30.0
    assert 0 < cfg.queue_blend_time_s <= 30.0
    assert 0 < cfg.loop_blend_time_s <= 30.0
    assert 0 <= cfg.end_hold_time_s <= 10.0
    assert 0 < cfg.home_disable_time_s <= 30.0
    assert 0 < cfg.recover_blend_time_s <= 30.0
    assert 0 <= cfg.auto_play_delay_s <= 300.0

    # Velocity, spike, and filter bounds
    assert 0 < cfg.transition_max_vel_rad_s <= 3.0
    assert 0 < cfg.max_joint_vel_rad_s <= 10.0
    assert cfg.transition_max_vel_rad_s <= cfg.max_joint_vel_rad_s
    assert 0.05 <= cfg.keyframe_max_vel_rad_s <= 2.0
    assert 0 < cfg.spike_threshold_rad <= math.pi
    assert 0.0 < cfg.record_filter_alpha <= 1.0
    assert 0 <= cfg.min_record_interval_s <= 1.0
    assert 0 <= cfg.min_joint_change_rad <= 0.5

    # Gripper & security defaults
    assert 0 < cfg.gripper_force <= 1000
    assert cfg.auth_cookie_ttl_s >= 60
    assert cfg.idempotency_max_entries >= 256
    assert cfg.safety_default_enabled is True
    assert cfg.trigger_token is None
    assert cfg.admin_token is None


# ---------------------------------------------------------------------------
# Malformed / Out-of-Range / NaN / Inf Environment Variable Handling
# ---------------------------------------------------------------------------

def _assert_clamped_or_rejected(
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
    raw_value: str,
    attr: str,
    lo: float,
    hi: float,
) -> None:
    _clear_rebot_env(monkeypatch)
    monkeypatch.setenv(env_key, raw_value)
    try:
        cfg = Config.from_env()
    except ValueError:
        return
    val = getattr(cfg, attr)
    assert math.isfinite(val), f"{env_key}={raw_value!r} produced non-finite {attr}={val!r}"
    assert lo <= val <= hi, f"{env_key}={raw_value!r} produced out-of-range {attr}={val!r} (expected [{lo}, {hi}])"


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "-5", "0", "999999", "not-a-number"])
def test_guarded_keyframe_max_vel_env_sanitized(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    _assert_clamped_or_rejected(monkeypatch, "REBOT_KEYFRAME_MAX_VEL", raw, "keyframe_max_vel_rad_s", 0.05, 2.0)


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "-100", "0", "999999", "not-a-number"])
def test_guarded_gripper_force_env_sanitized(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    _assert_clamped_or_rejected(monkeypatch, "REBOT_GRIPPER_FORCE", raw, "gripper_force", 50, 5000)


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "-1", "0", "10", "not-a-number"])
def test_guarded_auth_cookie_ttl_env_sanitized(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    _assert_clamped_or_rejected(monkeypatch, "REBOT_AUTH_COOKIE_TTL_S", raw, "auth_cookie_ttl_s", 60, float("inf"))


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "-1", "0", "10", "not-a-number"])
def test_guarded_idempotency_max_entries_env_sanitized(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    _assert_clamped_or_rejected(monkeypatch, "REBOT_IDEMPOTENCY_MAX_ENTRIES", raw, "idempotency_max_entries", 256, float("inf"))


@pytest.mark.parametrize(
    ("env_key", "attr", "lo", "hi"),
    [
        ("REBOT_RETURN_TIME", "return_time_s", 1e-6, 30.0),
        ("REBOT_TRANSITION_TIME", "transition_time_s", 1e-6, 30.0),
        ("REBOT_TRANSITION_MAX_VEL", "transition_max_vel_rad_s", 1e-6, 3.0),
        ("REBOT_MAX_JOINT_VEL", "max_joint_vel_rad_s", 1e-6, 10.0),
        ("REBOT_SPIKE_THRESHOLD", "spike_threshold_rad", 1e-6, math.pi),
        ("REBOT_PROBE_INTERVAL", "hardware_probe_interval_s", 1e-6, 60.0),
        ("REBOT_UPDATE_HZ", "update_rate_hz", 10, 200),
        ("REBOT_WS_PUSH_HZ", "ws_push_hz", 1, 200),
        ("REBOT_BAUDRATE", "baudrate", 1, 10_000_000),
    ],
)
def test_invalid_string_env_falls_back_to_safe_default(
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
    attr: str,
    lo: float,
    hi: float,
) -> None:
    _assert_clamped_or_rejected(monkeypatch, env_key, "not-a-number", attr, lo, hi)


@pytest.mark.parametrize(
    ("env_key", "attr", "raw", "lo", "hi"),
    [
        ("REBOT_RETURN_TIME", "return_time_s", "nan", 1e-6, 30.0),
        ("REBOT_RETURN_TIME", "return_time_s", "inf", 1e-6, 30.0),
        ("REBOT_RETURN_TIME", "return_time_s", "-5", 1e-6, 30.0),
        ("REBOT_TRANSITION_TIME", "transition_time_s", "nan", 1e-6, 30.0),
        ("REBOT_TRANSITION_TIME", "transition_time_s", "-1", 1e-6, 30.0),
        ("REBOT_TRANSITION_MAX_VEL", "transition_max_vel_rad_s", "nan", 1e-6, 3.0),
        ("REBOT_TRANSITION_MAX_VEL", "transition_max_vel_rad_s", "999", 1e-6, 3.0),
        ("REBOT_MAX_JOINT_VEL", "max_joint_vel_rad_s", "inf", 1e-6, 10.0),
        ("REBOT_MAX_JOINT_VEL", "max_joint_vel_rad_s", "-2", 1e-6, 10.0),
        ("REBOT_SPIKE_THRESHOLD", "spike_threshold_rad", "nan", 1e-6, math.pi),
        ("REBOT_SPIKE_THRESHOLD", "spike_threshold_rad", "0", 1e-6, math.pi),
        ("REBOT_PROBE_INTERVAL", "hardware_probe_interval_s", "-5", 1e-6, 60.0),
        ("REBOT_UPDATE_HZ", "update_rate_hz", "-10", 10, 200),
        ("REBOT_UPDATE_HZ", "update_rate_hz", "0", 10, 200),
        ("REBOT_UPDATE_HZ", "update_rate_hz", "999999", 10, 200),
        ("REBOT_WS_PUSH_HZ", "ws_push_hz", "0", 1, 200),
        ("REBOT_BAUDRATE", "baudrate", "-1", 1, 10_000_000),
        ("REBOT_BAUDRATE", "baudrate", "0", 1, 10_000_000),
        ("REBOT_FOLLOW_TRANSITION_TIME", "follow_transition_time_s", "nan", 1e-6, 30.0),
        ("REBOT_FOLLOW_TRANSITION_TIME", "follow_transition_time_s", "-2", 1e-6, 30.0),
        ("REBOT_AUTO_PLAY_DELAY", "auto_play_delay_s", "inf", 0.0, 300.0),
        ("REBOT_AUTO_PLAY_DELAY", "auto_play_delay_s", "-5", 0.0, 300.0),
    ],
)
def test_unguarded_numeric_env_rejects_or_clamps_dangerous_values(
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
    attr: str,
    raw: str,
    lo: float,
    hi: float,
) -> None:
    _assert_clamped_or_rejected(monkeypatch, env_key, raw, attr, lo, hi)


def test_cross_field_config_bounds_hold_under_extreme_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_rebot_env(monkeypatch)
    monkeypatch.setenv("REBOT_UPDATE_HZ", "20")
    monkeypatch.setenv("REBOT_WS_PUSH_HZ", "999")
    monkeypatch.setenv("REBOT_MAX_JOINT_VEL", "0.2")
    monkeypatch.setenv("REBOT_TRANSITION_MAX_VEL", "2.5")
    cfg = Config.from_env()
    assert 1 <= cfg.ws_push_hz <= cfg.update_rate_hz == 20
    assert 0 < cfg.transition_max_vel_rad_s <= cfg.max_joint_vel_rad_s <= 0.2


# ---------------------------------------------------------------------------
# Deployment Compose & Dockerfile Sanity
# ---------------------------------------------------------------------------

def test_compose_base_device_cgroup_rules_and_volumes() -> None:
    data = _load_compose(COMPOSE_BASE)
    svc = data["services"]["rebot-teleop-interact"]

    rules = svc.get("device_cgroup_rules") or []
    majors: set[str] = set()
    for rule in rules:
        m = re.fullmatch(r"c\s+(\d+):\*?\s+rmw", str(rule).strip())
        if m:
            majors.add(m.group(1))
    assert {"188", "166", "170"}.issubset(majors), (
        f"Expected CH340 (188), CDC ACM (166), and CH343 (170) in device_cgroup_rules; got {sorted(majors)}"
    )

    for entry in svc.get("volumes") or []:
        src, tgt = _parse_volume_entry(entry)
        combined = f"{src or ''} -> {tgt or ''}"
        assert "frontend/dist" not in combined, (
            f"{COMPOSE_BASE.name} must not mount frontend/dist over Stage-1 build: {entry!r}"
        )


def test_compose_showroom_security_and_volume_invariants() -> None:
    data = _load_compose(COMPOSE_SHOWROOM)
    svc = data["services"]["rebot-teleop-interact"]
    env = svc.get("environment") or {}
    assert isinstance(env, dict)

    assert str(env.get("REBOT_REQUIRE_AUTH")) == "1"
    assert str(env.get("REBOT_DISABLE_AUTO_PLAY")) == "1"
    assert str(env.get("REBOT_AUTO_PLAY_ACTION", "")) == ""

    for secret_key in ("REBOT_ADMIN_TOKEN", "REBOT_TRIGGER_TOKEN"):
        assert not _has_hardcoded_secret_default(env.get(secret_key)), (
            f"{COMPOSE_SHOWROOM.name} must not hardcode a default value for {secret_key}: {env.get(secret_key)!r}"
        )

    assert "${SLAVE_PORT:?" in str(env.get("SLAVE_PORT", "")), (
        "Showroom override must require an explicit pinned SLAVE_PORT"
    )
    assert "none" in str(env.get("MASTER_PORT", "")).lower(), (
        "Showroom override must default MASTER_PORT to none"
    )

    for entry in svc.get("volumes") or []:
        src, tgt = _parse_volume_entry(entry)
        combined = f"{src or ''} -> {tgt or ''}"
        assert "frontend/dist" not in combined, (
            f"{COMPOSE_SHOWROOM.name} must not mount frontend/dist over Stage-1 build: {entry!r}"
        )
        assert not (tgt and tgt.rstrip("/") == "/app/backend"), (
            f"{COMPOSE_SHOWROOM.name} must not bind-mount host backend/ over the showroom image: {entry!r}"
        )


def test_dockerfile_runtime_stage_structural_sanity() -> None:
    """Validate Dockerfile stage layout and PATH precedence structurally (no Docker daemon required).

    Centralizes the runtime CLI PATH invariant previously checked via substring grep in
    tests/test_auth_password_and_external_api.py.
    """
    stages = _parse_dockerfile_stages(DOCKERFILE)
    assert len(stages) >= 2, "Expected multi-stage build (frontend-build + runtime)"

    stage_names = [alias for alias, _ in stages]
    assert "frontend-build" in stage_names

    _, runtime_instrs = stages[-1]

    # Verify Stage-1 frontend build artifact is copied into the final runtime stage
    copies_frontend = any(
        instr == "COPY" and "--from=frontend-build" in args and "frontend/dist" in args
        for instr, args in runtime_instrs
    )
    assert copies_frontend, "Runtime stage must COPY built frontend/dist from frontend-build stage"

    # Verify final stage prepends /app/.venv/bin to PATH so `docker exec ... python -m backend.auth_cli`
    # resolves the project virtualenv interpreter directly.
    path_values: list[str] = []
    for instr, args in runtime_instrs:
        if instr == "ENV":
            env_map = _extract_env_assignments(args)
            if "PATH" in env_map:
                path_values.append(env_map["PATH"])
    assert path_values, "Runtime stage must explicitly prepend /app/.venv/bin to PATH"
    segments = [seg for seg in path_values[-1].split(":") if seg]
    assert segments[0] == "/app/.venv/bin", (
        f"Expected /app/.venv/bin first on runtime PATH, got {segments!r}"
    )
    assert any(seg in ("${PATH}", "$PATH") for seg in segments[1:]), (
        f"Runtime PATH must preserve inherited PATH after /app/.venv/bin, got {segments!r}"
    )
