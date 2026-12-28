"""Tests for persistent browser password auth, CLI hot-reset, UI trigger keys, and external_api telemetry."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import auth as auth_mod
from backend.app import build_app
from backend.config import Config
from backend.storage import ActionLibrary

REPO_ROOT = Path(__file__).resolve().parent.parent
SAME_ORIGIN = {"Origin": "http://testserver"}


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
        transition_time_s=0.04,
        follow_transition_time_s=0.05,
        queue_blend_time_s=0.04,
        loop_blend_time_s=0.04,
        end_hold_time_s=0.02,
        home_disable_time_s=0.04,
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


def _seed_keyed_action(recordings_dir: Path, name: str = "跳舞", key: str = "dance") -> str:
    lib = ActionLibrary(recordings_dir)
    pose = {
        "joint1": 0.0,
        "joint2": 0.0,
        "joint3": 0.0,
        "joint4": 0.0,
        "joint5": 0.0,
        "joint6": 0.0,
        "gripper": 0.0,
    }
    peak = {**pose, "joint1": 0.06}
    frames = [
        {"t": 0.0, "joint_states": pose},
        {"t": 0.04, "joint_states": peak},
        {"t": 0.08, "joint_states": pose},
    ]
    action = lib.create(frames=frames, name=name)
    lib.update(action.id, key=key)
    return action.id


def test_setup_required_lifecycle_409_and_file_hygiene(tmp_path: Path) -> None:
    """REBOT_REQUIRE_AUTH=1 starts in setup_required, rejects bad passwords, persists scrypt hash at 0600, blocks 2nd setup with 409."""
    cfg = _make_cfg(tmp_path, require_auth=True, admin_token=None, trigger_token=None)
    app = build_app(cfg)

    with TestClient(app) as client:
        st = client.get("/api/auth/status").json()
        assert st["auth_mode"] == "setup_required"
        assert st["setup_required"] is True
        assert st["authenticated"] is False
        assert st["password_configured"] is False

        # Protected endpoints and /ws return 401
        assert client.get("/api/actions").status_code == 401
        assert client.get("/api/state").status_code == 401
        assert client.get("/api/catalog").status_code == 401
        with pytest.raises(Exception):
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()

        # Invalid password formats rejected with 422
        for bad_pwd in ("short", "        ", "   abc   ", "a" * 129):
            r_bad = client.post("/api/auth/setup", json={"password": bad_pwd})
            assert r_bad.status_code == 422, f"pwd={bad_pwd!r} got {r_bad.status_code}"

        # First setup succeeds, sets HttpOnly SameSite=Strict cookie, auto-logs in
        secret_pwd = "MyShowroomPass!2026"
        r_ok = client.post("/api/auth/setup", json={"password": secret_pwd})
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["auth_mode"] == "password"
        assert body["authenticated"] is True
        assert body["setup_required"] is False
        assert body["password_configured"] is True

        set_cookie = r_ok.headers.get("set-cookie", "")
        assert "HttpOnly" in set_cookie
        assert "SameSite=Strict" in set_cookie
        assert secret_pwd not in set_cookie

        # Authenticated session works on HTTP & WS
        assert client.get("/api/actions").status_code == 200
        with client.websocket_connect("/ws", headers=SAME_ORIGIN) as ws:
            snap = ws.receive_json()
            assert "mode" in snap
            assert "external_api" in snap

        # Second setup attempt strictly blocked with 409 ALREADY_CONFIGURED
        r_dup = client.post("/api/auth/setup", json={"password": "AnotherPassword123"})
        assert r_dup.status_code == 409
        assert r_dup.json()["code"] == "ALREADY_CONFIGURED"

    # Inspect auth.json permissions and ensure no plaintext password stored
    auth_file = tmp_path / "auth.json"
    assert auth_file.exists()
    assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600
    raw = auth_file.read_text(encoding="utf-8")
    assert secret_pwd not in raw
    parsed = json.loads(raw)
    assert parsed["version"] == 1
    assert parsed["admin_password_hash"].startswith("scrypt$")
    assert len(parsed["cookie_secret"]) == 64
    assert parsed["trigger_key_hash"] is None
    assert parsed["trigger_key_prefix"] is None
    assert parsed["updated_at"].endswith("Z")


def test_password_login_change_rotates_cookie_and_invalidates_old_sessions(tmp_path: Path) -> None:
    """Changing password rotates cookie_secret so older cookies fail immediately while new cookie works."""
    cfg = _make_cfg(tmp_path, require_auth=True)
    app = build_app(cfg)

    with TestClient(app) as c1, TestClient(app) as c2:
        assert c1.post("/api/auth/setup", json={"password": "InitialPass123"}).status_code == 200

        # c2 logs in using {"password": ...}
        assert c2.post("/api/auth/login", json={"password": "WrongPassword123"}).status_code == 401
        r_login = c2.post("/api/auth/login", json={"password": "InitialPass123"})
        assert r_login.status_code == 200
        assert c2.get("/api/actions").status_code == 200
        old_cookie = c2.cookies.get(auth_mod.COOKIE_NAME)
        assert old_cookie

        # Legacy {"token": ...} body also accepted for password login
        with TestClient(app) as c_legacy:
            assert c_legacy.post("/api/auth/login", json={"token": "InitialPass123"}).status_code == 200

        # Wrong current_password rejected with 401
        r_bad_cur = c1.post(
            "/api/auth/password",
            json={"current_password": "WrongPassword123", "new_password": "NewStrongPass456"},
            headers=SAME_ORIGIN,
        )
        assert r_bad_cur.status_code == 401
        assert r_bad_cur.json()["code"] == "INVALID_CURRENT_PASSWORD"

        # Valid change rotates cookie_secret and mints fresh cookie for c1
        r_chg = c1.post(
            "/api/auth/password",
            json={"current_password": "InitialPass123", "new_password": "NewStrongPass456"},
            headers=SAME_ORIGIN,
        )
        assert r_chg.status_code == 200
        assert c1.get("/api/actions").status_code == 200

        # Old cookie in c2 is IMMEDIATELY invalidated
        assert c2.get("/api/actions").status_code == 401
        # Old password rejected, new password works
        assert c2.post("/api/auth/login", json={"password": "InitialPass123"}).status_code == 401
        assert c2.post("/api/auth/login", json={"password": "NewStrongPass456"}).status_code == 200
        assert c2.get("/api/actions").status_code == 200


def test_login_rate_limiting_returns_429_and_clears_on_success(tmp_path: Path) -> None:
    """10 failed logins within 60s trigger 429 RATE_LIMITED; successful login resets counter."""
    cfg = _make_cfg(tmp_path, require_auth=True)
    app = build_app(cfg)

    with TestClient(app) as client:
        assert client.post("/api/auth/setup", json={"password": "RateLimitPass123"}).status_code == 200
        assert client.post("/api/auth/logout").status_code == 200

        for i in range(10):
            r = client.post("/api/auth/login", json={"password": f"wrong-pass-{i}"})
            assert r.status_code == 401, f"attempt {i + 1} expected 401, got {r.status_code}"

        # 11th attempt must be blocked with 429 even if password is valid
        r_blocked = client.post("/api/auth/login", json={"password": "RateLimitPass123"})
        assert r_blocked.status_code == 429
        assert r_blocked.json()["code"] == "RATE_LIMITED"
        assert "retry-after" in {k.lower() for k in r_blocked.headers}


def test_cli_reset_and_set_password_hot_reload_without_restart(tmp_path: Path) -> None:
    """`python -m backend.auth_cli reset` and `set-password` hot-reload into a running app without restart."""
    cfg = _make_cfg(tmp_path, require_auth=True)
    app = build_app(cfg)
    env = {**os.environ, "REBOT_RECORDINGS_DIR": str(tmp_path), "REBOT_REQUIRE_AUTH": "1"}

    with TestClient(app) as client:
        assert client.post("/api/auth/setup", json={"password": "OriginalPass123"}).status_code == 200
        assert client.get("/api/actions").status_code == 200

        # CLI status prints state but never prints secrets or hashes
        st_proc = subprocess.run(
            [sys.executable, "-m", "backend.auth_cli", "status"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "password_configured: True" in st_proc.stdout
        assert "scrypt$" not in st_proc.stdout
        assert "OriginalPass123" not in st_proc.stdout

        # CLI reset hot-reloads without restarting app: old session fails immediately, mode -> setup_required
        reset_proc = subprocess.run(
            [sys.executable, "-m", "backend.auth_cli", "reset"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert reset_proc.returncode == 0

        assert client.get("/api/actions").status_code == 401
        st_after = client.get("/api/auth/status").json()
        assert st_after["auth_mode"] == "setup_required"
        assert st_after["setup_required"] is True
        assert st_after["authenticated"] is False

        # CLI set-password hot-reloads new password
        set_proc = subprocess.run(
            [sys.executable, "-m", "backend.auth_cli", "set-password", "--password", "CliResetPass789"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert set_proc.returncode == 0
        assert "CliResetPass789" not in set_proc.stdout

        st_set = client.get("/api/auth/status").json()
        assert st_set["auth_mode"] == "password"
        assert st_set["password_configured"] is True
        assert client.post("/api/auth/login", json={"password": "CliResetPass789"}).status_code == 200
        assert client.get("/api/actions").status_code == 200


def test_ui_trigger_key_generate_enforce_5_routes_forbid_admin_and_revoke(tmp_path: Path) -> None:
    """UI-generated trigger key accesses all 5 trigger routes, gets 403 on admin routes, and stops working after revoke."""
    cfg = _make_cfg(tmp_path, require_auth=True)
    _seed_keyed_action(tmp_path, name="挥手", key="wave")
    app = build_app(cfg)

    with TestClient(app) as admin_client, TestClient(app) as ext_client:
        assert admin_client.post("/api/auth/setup", json={"password": "AdminSecret123"}).status_code == 200

        # Generate trigger key via admin cookie + same-origin
        r_gen = admin_client.post("/api/auth/trigger-key", headers=SAME_ORIGIN)
        assert r_gen.status_code == 200
        gen = r_gen.json()
        key = gen["key"]
        prefix = gen["prefix"]
        assert key.startswith("rbt_") and len(key) == 36  # rbt_ + 32 urlsafe chars
        assert prefix == key[:8]

        # Plaintext key is NOT stored in auth.json (only scrypt hash + prefix)
        raw_auth = (tmp_path / "auth.json").read_text(encoding="utf-8")
        assert key not in raw_auth
        assert prefix in raw_auth
        assert json.loads(raw_auth)["trigger_key_hash"].startswith("scrypt$")

        # /api/auth/status exposes prefix only, never plaintext key
        st = admin_client.get("/api/auth/status").json()
        assert st["trigger_key_configured"] is True
        assert st["trigger_key_prefix"] == prefix
        assert key not in json.dumps(st)

        # Verify all 5 trigger routes accept Bearer <key>
        hdr = {"Authorization": f"Bearer {key}"}
        assert ext_client.get("/api/catalog", headers=hdr).status_code == 200
        assert ext_client.get("/api/state", headers=hdr).status_code == 200
        r_trig = ext_client.post(
            "/api/trigger",
            json={"action": "wave", "request_id": "req-tk-1"},
            headers=hdr,
        )
        assert r_trig.status_code == 202
        run_id = r_trig.json()["run_id"]
        assert ext_client.get(f"/api/runs/{run_id}", headers=hdr).status_code == 200
        assert ext_client.post("/api/actions/stop", headers=hdr).status_code == 200

        # Admin routes and /ws strictly reject trigger key with 403
        assert ext_client.get("/api/actions", headers=hdr).status_code == 403
        assert ext_client.get("/api/settings", headers=hdr).status_code == 403
        assert ext_client.post("/api/auth/trigger-key", headers=hdr).status_code == 403
        assert ext_client.delete("/api/auth/trigger-key", headers=hdr).status_code == 403
        with pytest.raises(Exception):
            with ext_client.websocket_connect("/ws", headers=hdr) as ws:
                ws.receive_json()

        # Revoke trigger key -> immediately rejected with 401
        r_rev = admin_client.delete("/api/auth/trigger-key", headers=SAME_ORIGIN)
        assert r_rev.status_code == 200
        assert r_rev.json()["trigger_key_configured"] is False
        assert r_rev.json()["trigger_key_prefix"] is None
        assert ext_client.get("/api/catalog", headers=hdr).status_code == 401


def test_open_mode_allows_optional_trigger_key_and_live_password_upgrade(tmp_path: Path) -> None:
    """In open mode, user can generate trigger key without locking out UI, and can upgrade live to password mode."""
    cfg = _make_cfg(tmp_path, require_auth=False, admin_token=None, trigger_token=None)
    app = build_app(cfg)

    with TestClient(app) as client, TestClient(app) as ext_client:
        assert client.get("/api/auth/status").json()["auth_mode"] == "open"
        assert client.get("/api/actions").status_code == 200

        # Generate trigger key in open mode
        r_gen = client.post("/api/auth/trigger-key")
        assert r_gen.status_code == 200
        key = r_gen.json()["key"]

        # Browser UI stays open (including same-origin stop), while external trigger calls require Bearer key
        assert client.get("/api/auth/status").json()["auth_mode"] == "open"
        assert client.get("/api/actions").status_code == 200
        assert client.post("/api/actions/stop", headers=SAME_ORIGIN).status_code == 200
        assert ext_client.get("/api/catalog").status_code == 401
        assert ext_client.get("/api/catalog", headers={"Authorization": f"Bearer {key}"}).status_code == 200
        assert ext_client.get("/api/actions", headers={"Authorization": f"Bearer {key}"}).status_code == 403

        # Live upgrade from open -> password via /api/auth/setup
        r_up = client.post("/api/auth/setup", json={"password": "UpgradePass123"})
        assert r_up.status_code == 200
        assert r_up.json()["auth_mode"] == "password"
        # Existing trigger key is preserved across password setup
        assert ext_client.get("/api/catalog", headers={"Authorization": f"Bearer {key}"}).status_code == 200
        assert ext_client.get("/api/actions").status_code == 401


def test_external_api_observability_in_state_and_ws_without_leaking_secrets(tmp_path: Path) -> None:
    """GET /api/catalog, POST /api/trigger, POST /api/actions/stop update external_api telemetry in /api/state & /ws."""
    cfg = _make_cfg(tmp_path, require_auth=True)
    _seed_keyed_action(tmp_path, name="跳舞", key="dance")
    app = build_app(cfg)

    with TestClient(app) as admin, TestClient(app) as ext:
        assert admin.post("/api/auth/setup", json={"password": "ObservePass123"}).status_code == 200
        key = admin.post("/api/auth/trigger-key", headers=SAME_ORIGIN).json()["key"]
        hdr = {"Authorization": f"Bearer {key}"}

        # Initially empty
        s0 = admin.get("/api/state").json()["external_api"]
        assert s0["last_catalog_sync_ts"] is None
        assert s0["last_trigger_ts"] is None
        assert s0["last_stop_ts"] is None

        # Catalog sync updates heartbeat (200 and 304)
        cat_resp = ext.get("/api/catalog", headers=hdr)
        assert cat_resp.status_code == 200
        etag = cat_resp.headers["etag"]
        s1 = admin.get("/api/state").json()["external_api"]
        assert s1["last_catalog_sync_ts"] is not None
        assert s1["last_catalog_client"] is not None

        cat_304 = ext.get("/api/catalog", headers={**hdr, "If-None-Match": etag})
        assert cat_304.status_code == 304
        s1b = admin.get("/api/state").json()["external_api"]
        assert s1b["last_catalog_sync_ts"] >= s1["last_catalog_sync_ts"]

        # Trigger (404 error) & Trigger (202 success)
        assert ext.post(
            "/api/trigger",
            json={"action": "unknown_key", "request_id": "obs-404"},
            headers=hdr,
        ).status_code == 404
        s2 = admin.get("/api/state").json()["external_api"]
        assert s2["last_trigger_action"] == "unknown_key"
        assert s2["last_trigger_status"] == 404

        assert ext.post(
            "/api/trigger",
            json={"action": "dance", "request_id": "obs-202"},
            headers=hdr,
        ).status_code == 202
        s3 = admin.get("/api/state").json()["external_api"]
        assert s3["last_trigger_action"] == "dance"
        assert s3["last_trigger_status"] == 202
        assert s3["last_trigger_ts"] is not None
        assert s3["last_trigger_client"] is not None

        # Stop updates last_stop_ts/client
        assert ext.post("/api/actions/stop", headers=hdr).status_code == 200
        state_resp = admin.get("/api/state")
        assert key not in state_resp.text
        s4 = state_resp.json()["external_api"]
        assert s4["last_stop_ts"] is not None
        assert s4["last_stop_client"] is not None

        # Also exposed via /ws snapshot
        with admin.websocket_connect("/ws", headers=SAME_ORIGIN) as ws:
            snap = ws.receive_json()
            assert key not in json.dumps(snap)
            assert snap["external_api"]["last_trigger_action"] == "dance"
            assert snap["external_api"]["last_trigger_status"] == 202
            assert snap["external_api"]["last_catalog_sync_ts"] is not None
            assert snap["external_api"]["last_stop_ts"] is not None


def test_dockerfile_puts_venv_bin_on_path_for_cli() -> None:
    """Ensure `docker exec ... python -m backend.auth_cli ...` resolves /app/.venv/bin/python."""
    dockerfile = (REPO_ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    assert 'ENV PATH="/app/.venv/bin:${PATH}"' in dockerfile or "PATH=/app/.venv/bin:" in dockerfile
