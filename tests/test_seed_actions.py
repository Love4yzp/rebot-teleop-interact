"""L1 contract tests for built-in real seed actions and one-time seeding."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import build_app
from backend.config import Config
from backend.storage import DEFAULT_SEED_DIR, SEEDED_SENTINEL_NAME, ActionLibrary


def _clear_rebot_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(__import__("os").environ):
        if key.startswith("REBOT_") or key in {"MASTER_PORT", "SLAVE_PORT", "MASTER_BAUDRATE"}:
            monkeypatch.delenv(key, raising=False)


def _fresh_env_cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **env_overrides: str) -> Config:
    _clear_rebot_env(monkeypatch)
    monkeypatch.setenv("REBOT_MOCK", "1")
    monkeypatch.setenv("REBOT_MOCK_SLAVE", "1")
    monkeypatch.setenv("REBOT_MOCK_MASTER", "0")
    monkeypatch.setenv("REBOT_RECORDINGS_DIR", str(tmp_path))
    monkeypatch.setenv("REBOT_DISABLE_AUTO_PLAY", "1")
    for k, v in env_overrides.items():
        monkeypatch.setenv(k, v)
    return Config.from_env()


def test_builtin_seed_files_metadata_hygiene() -> None:
    files = sorted(DEFAULT_SEED_DIR.glob("*.json"))
    assert [f.name for f in files] == ["dance.json", "wave.json"]

    by_key = {}
    for fp in files:
        data = json.loads(fp.read_text(encoding="utf-8"))
        by_key[data["key"]] = data

    wave = by_key["wave"]
    assert wave["name"] == "挥手"
    assert wave["default_play_mode"] == "once"
    assert wave["invocation"] == {
        "phrases": ["挥手", "挥挥手", "打招呼", "打个招呼", "say hi", "say hello", "say hi to everyone", "wave", "wave hello"],
        "objects": ["大家", "向大家", "给大家", "朋友", "机械臂", "机器人", "everyone", "robot"],
        "start": "马上向大家致意！",
    }
    assert wave["frame_count"] == len(wave["frames"]) == 133
    assert wave["duration_s"] == pytest.approx(wave["frames"][-1]["t"])

    dance = by_key["dance"]
    assert dance["name"] == "跳舞"
    assert dance["default_play_mode"] == "once"
    assert dance["invocation"] == {
        "phrases": ["跳舞", "跳个舞", "跳一支舞", "来段舞蹈", "dance", "let's dance", "do a dance", "dance for us"],
        "objects": ["大家", "给大家", "机械臂", "机器人", "everyone", "robot", "arm"],
        "start": "好嘞，看我表演！",
    }
    assert dance["frame_count"] == len(dance["frames"]) == 137
    assert dance["duration_s"] == pytest.approx(dance["frames"][-1]["t"])


def test_fresh_boot_seeds_default_actions_and_exposes_catalog_with_etag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No REBOT_SEED_DEFAULT_ACTIONS set -> production default True
    cfg = _fresh_env_cfg(tmp_path, monkeypatch)
    assert cfg.seed_default_actions is True
    assert not (tmp_path / SEEDED_SENTINEL_NAME).exists()

    app = build_app(cfg)
    assert (tmp_path / SEEDED_SENTINEL_NAME).exists()

    with TestClient(app) as client:
        r_actions = client.get("/api/actions")
        assert r_actions.status_code == 200
        actions = r_actions.json()
        assert {a["key"] for a in actions} == {"wave", "dance"}
        by_key = {a["key"]: a for a in actions}
        assert by_key["wave"]["name"] == "挥手"
        assert by_key["wave"]["invocation"] == {
            "phrases": ["挥手", "挥挥手", "打招呼", "打个招呼", "say hi", "say hello", "say hi to everyone", "wave", "wave hello"],
            "objects": ["大家", "向大家", "给大家", "朋友", "机械臂", "机器人", "everyone", "robot"],
            "start": "马上向大家致意！",
        }
        assert by_key["wave"]["frame_count"] == 133
        assert by_key["dance"]["name"] == "跳舞"
        assert by_key["dance"]["invocation"] == {
            "phrases": ["跳舞", "跳个舞", "跳一支舞", "来段舞蹈", "dance", "let's dance", "do a dance", "dance for us"],
            "objects": ["大家", "给大家", "机械臂", "机器人", "everyone", "robot", "arm"],
            "start": "好嘞，看我表演！",
        }
        assert by_key["dance"]["frame_count"] == 137

        r_cat = client.get("/api/catalog")
        assert r_cat.status_code == 200
        etag = r_cat.headers.get("etag")
        cat = r_cat.json()
        assert etag == f'"{cat["revision"]}"'
        assert [a["key"] for a in cat["actions"]] == ["dance", "wave"]
        cat_by_key = {a["key"]: a for a in cat["actions"]}
        assert cat_by_key["wave"]["invocation"] == by_key["wave"]["invocation"]
        assert cat_by_key["dance"]["invocation"] == by_key["dance"]["invocation"]

        r_304 = client.get("/api/catalog", headers={"If-None-Match": etag})
        assert r_304.status_code == 304


def test_deleted_defaults_do_not_resurrect_on_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _fresh_env_cfg(tmp_path, monkeypatch)
    app1 = build_app(cfg)
    with TestClient(app1) as client:
        actions = client.get("/api/actions").json()
        assert len(actions) == 2
        for a in actions:
            r = client.delete(f"/api/actions/{a['id']}")
            assert r.status_code == 200
        assert client.get("/api/actions").json() == []

    # Restart against the same recordings dir -> must stay empty
    app2 = build_app(_fresh_env_cfg(tmp_path, monkeypatch))
    with TestClient(app2) as client:
        assert client.get("/api/actions").json() == []
        assert client.get("/api/catalog").json()["actions"] == []


def test_existing_user_action_suppresses_seeding_and_marks_sentinel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib = ActionLibrary(tmp_path)
    existing = lib.create(
        frames=[
            {"t": 0.0, "joint_states": {"joint1": 0.0, "joint2": 0.0, "joint3": 0.0, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
            {"t": 0.2, "joint_states": {"joint1": 0.1, "joint2": 0.0, "joint3": 0.0, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
        ],
        name="用户旧动作",
    )
    assert not (tmp_path / SEEDED_SENTINEL_NAME).exists()

    app = build_app(_fresh_env_cfg(tmp_path, monkeypatch))
    assert (tmp_path / SEEDED_SENTINEL_NAME).exists()
    with TestClient(app) as client:
        actions = client.get("/api/actions").json()
        assert [a["id"] for a in actions] == [existing.id]
        assert actions[0]["name"] == "用户旧动作"
        assert client.delete(f"/api/actions/{existing.id}").status_code == 200

    # Deleting the last old action and restarting must not pull in defaults
    app2 = build_app(_fresh_env_cfg(tmp_path, monkeypatch))
    with TestClient(app2) as client:
        assert client.get("/api/actions").json() == []


def test_legacy_slot_migration_prevents_default_seeding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "slot_1.json").write_text(
        json.dumps(
            {
                "frames": [
                    {"t": 0.0, "joint_states": {"joint1": 0.0, "joint2": 0.0, "joint3": 0.0, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
                    {"t": 0.2, "joint_states": {"joint1": 0.1, "joint2": 0.0, "joint3": 0.0, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
                ]
            }
        ),
        encoding="utf-8",
    )
    app = build_app(_fresh_env_cfg(tmp_path, monkeypatch))
    assert (tmp_path / SEEDED_SENTINEL_NAME).exists()
    with TestClient(app) as client:
        actions = client.get("/api/actions").json()
        assert len(actions) == 1
        assert actions[0]["name"] == "slot_1 (imported)"


def test_env_flag_zero_skips_seeding_without_sentinel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_off = _fresh_env_cfg(tmp_path, monkeypatch, REBOT_SEED_DEFAULT_ACTIONS="0")
    assert cfg_off.seed_default_actions is False
    app1 = build_app(cfg_off)
    assert not (tmp_path / SEEDED_SENTINEL_NAME).exists()
    with TestClient(app1) as client:
        assert client.get("/api/actions").json() == []

    # Later starting with default enabled should still seed
    app2 = build_app(_fresh_env_cfg(tmp_path, monkeypatch))
    assert (tmp_path / SEEDED_SENTINEL_NAME).exists()
    with TestClient(app2) as client:
        assert {a["key"] for a in client.get("/api/actions").json()} == {"wave", "dance"}


def test_seed_default_actions_handles_missing_empty_and_invalid_seed_files(
    tmp_path: Path,
) -> None:
    lib = ActionLibrary(tmp_path / "rec")

    # Missing directory -> 0, no sentinel
    assert lib.seed_default_actions(tmp_path / "nonexistent") == 0
    assert not (lib.root / SEEDED_SENTINEL_NAME).exists()

    # Empty directory -> 0, no sentinel
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert lib.seed_default_actions(empty_dir) == 0
    assert not (lib.root / SEEDED_SENTINEL_NAME).exists()

    # Invalid seed files only (path traversal id, bad key, empty frames) -> 0, no sentinel
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "1_traversal.json").write_text(
        json.dumps(
            {
                "id": "../escape",
                "name": "bad",
                "default_play_mode": "once",
                "duration_s": 0.1,
                "frames": [{"t": 0.0, "joint_states": {}}],
            }
        ),
        encoding="utf-8",
    )
    (bad_dir / "2_bad_key.json").write_text(
        json.dumps(
            {
                "id": "badkey1",
                "name": "bad key",
                "key": "BAD-KEY",
                "default_play_mode": "once",
                "duration_s": 0.1,
                "frames": [{"t": 0.0, "joint_states": {}}],
            }
        ),
        encoding="utf-8",
    )
    (bad_dir / "3_empty_frames.json").write_text(
        json.dumps(
            {
                "id": "empty1",
                "name": "empty",
                "default_play_mode": "once",
                "duration_s": 0.0,
                "frames": [],
            }
        ),
        encoding="utf-8",
    )
    assert lib.seed_default_actions(bad_dir) == 0
    assert not (lib.root / SEEDED_SENTINEL_NAME).exists()
    assert lib.list() == []
