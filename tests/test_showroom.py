"""Showroom headless control plane acceptance tests (A01–A43, A53).

All tests run strictly offline with REBOT_MOCK=1 or fake serial doubles.
Concurrency tests use threading.Event / threading.Barrier rather than sleep luck.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import serial
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient

from backend import auth as auth_mod
from backend.app import build_app
from backend.config import Config
from backend.controller import ALL_JOINTS, Controller, TriggerError, detect_master_port, detect_slave_port
from backend.storage import ActionKeyError, ActionLibrary
from scripts import check_showcase_actions

ADMIN_TOKEN = "adm_secret_token_9xK2"
TRIGGER_TOKEN = "trg_secret_token_7mP4"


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


def _pose(j1: float = 0.0, j2: float = 0.0, j3: float = 0.0) -> dict[str, float]:
    return {
        "joint1": j1,
        "joint2": j2,
        "joint3": j3,
        "joint4": 0.0,
        "joint5": 0.0,
        "joint6": 0.0,
        "gripper": 0.0,
    }


def _make_keyed_action(
    lib: ActionLibrary,
    name: str,
    key: str | None = None,
    duration: float = 0.08,
    default_play_mode: str = "once",
    peak_j1: float = 0.05,
    start_j1: float = 0.0,
    end_j1: float = 0.0,
    gripper: float = 0.0,
):
    def _p(j1: float) -> dict[str, float]:
        d = _pose(j1)
        d["gripper"] = gripper
        return d

    frames = [
        {"t": 0.0, "joint_states": _p(start_j1)},
        {"t": duration / 2, "joint_states": _p(peak_j1)},
        {"t": duration, "joint_states": _p(end_j1)},
    ]
    action = lib.create(frames=frames, name=name, default_play_mode=default_play_mode)
    if key is not None:
        action = lib.update(action.id, key=key)
    return action


def _step_once(ctrl: Controller, dt: float = 0.02) -> None:
    mode = ctrl.mode
    if mode == "transition":
        js, should_disable = ctrl._update_transition()
        if js:
            ctrl._send_safely(js, dt, source="transition")
        if should_disable:
            ctrl._finish_home_and_disable()
    elif mode == "playback":
        js = ctrl._update_playback()
        if js:
            ctrl._send_safely(js, dt, source="playback")
    elif mode in ("follow", "record"):
        js = ctrl._read_master_live()
        if js:
            ctrl._send_safely(js, dt, source=mode)
    elif mode == "return_to_follow":
        js = ctrl._update_return_to_follow()
        if js:
            ctrl._send_safely(js, dt, source="return_to_follow")


def _step_until(ctrl: Controller, predicate, timeout_s: float = 2.0, dt: float = 0.015) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _step_once(ctrl, dt)
        if predicate():
            return True
        time.sleep(dt)
    return predicate()


def _fill_path(path: str) -> str:
    return (
        path.replace("{run_id}", "run-nonexistent")
        .replace("{action_id}", "act-nonexistent")
        .replace("{mode_id}", "mode-nonexistent")
    )


async def _raw_asgi_http(
    app,
    method: str,
    raw_path: str,
    decoded_path: str | None = None,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    scheme: str = "http",
) -> tuple[int, dict]:
    sent: list[dict] = []
    hdrs = [(b"host", b"127.0.0.1:5000")]
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": scheme,
        "path": decoded_path if decoded_path is not None else raw_path,
        "raw_path": raw_path.encode("latin-1"),
        "query_string": b"",
        "headers": hdrs,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 5000),
    }

    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    raw_out = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    try:
        parsed = json.loads(raw_out.decode("utf-8"))
    except Exception:
        parsed = {"raw": raw_out.decode("utf-8", errors="replace")}
    return int(start["status"]), parsed


# ---------------------------------------------------------------------------
# A01–A07: Auth, cookies, Origin checks, path variants, token hygiene
# ---------------------------------------------------------------------------

def test_a01_route_enumeration_auth_matrix(tmp_path: Path):
    """A01: Enumerate app.routes; every non-public route requires auth and only 5 allow trigger token."""
    expected_public = {
        ("GET", "/api/health"),
        ("POST", "/api/auth/setup"),
        ("POST", "/api/auth/login"),
        ("POST", "/api/auth/logout"),
        ("GET", "/api/auth/status"),
    }
    expected_trigger = {
        ("POST", "/api/trigger"),
        ("GET", "/api/runs/{run_id}"),
        ("POST", "/api/actions/stop"),
        ("GET", "/api/state"),
        ("GET", "/api/catalog"),
    }
    expected_admin = {
        ("POST", "/api/auth/password"),
        ("POST", "/api/auth/trigger-key"),
        ("DELETE", "/api/auth/trigger-key"),
        ("GET", "/api/actions"),
        ("POST", "/api/actions/record/start"),
        ("POST", "/api/actions/record/stop"),
        ("POST", "/api/actions/record/discard"),
        ("POST", "/api/actions/play"),
        ("POST", "/api/actions/{action_id}/play"),
        ("POST", "/api/standby"),
        ("POST", "/api/follow"),
        ("POST", "/api/arm/home-disable"),
        ("POST", "/api/arm/pose"),
        ("POST", "/api/actions/from-keyframes"),
        ("POST", "/api/pause"),
        ("POST", "/api/resume"),
        ("POST", "/api/safety"),
        ("POST", "/api/recover"),
        ("POST", "/api/hardware/release"),
        ("POST", "/api/hardware/claim"),
        ("GET", "/api/external-modes"),
        ("POST", "/api/external-modes/reload"),
        ("POST", "/api/external-modes/{mode_id}/start"),
        ("POST", "/api/external-modes/{mode_id}/stop"),
        ("POST", "/api/external-modes/stop"),
        ("GET", "/api/settings"),
        ("PATCH", "/api/settings"),
        ("POST", "/api/mock/hardware"),
        ("GET", "/api/debug/slave"),
        ("PATCH", "/api/actions/{action_id}"),
        ("DELETE", "/api/actions/{action_id}"),
        ("GET", "/docs"),
        ("GET", "/docs/oauth2-redirect"),
        ("GET", "/redoc"),
        ("GET", "/openapi.json"),
    }

    cfg = _make_cfg(
        tmp_path,
        admin_token=ADMIN_TOKEN,
        trigger_token=TRIGGER_TOKEN,
        require_auth=True,
    )
    app = build_app(cfg)

    discovered_http: set[tuple[str, str]] = set()
    discovered_ws: set[str] = set()
    for route in app.routes:
        if isinstance(route, APIWebSocketRoute):
            discovered_ws.add(route.path)
        elif isinstance(route, APIRoute):
            for method in route.methods or ():
                if method in ("HEAD", "OPTIONS"):
                    continue
                discovered_http.add((method, route.path))
        elif getattr(route, "path", None) in ("/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"):
            discovered_http.add(("GET", route.path))

    # Fail immediately if a new route was added without classifying it here
    classified = expected_public | expected_trigger | expected_admin
    assert discovered_http == classified, (
        f"Unclassified routes: added={discovered_http - classified}, missing={classified - discovered_http}"
    )
    assert discovered_ws == {"/ws"}

    with TestClient(app) as client:
        for method, route_path in sorted(expected_public):
            url = _fill_path(route_path)
            if route_path == "/api/auth/login":
                kw = {"json": {"token": "wrong"}}
            elif route_path == "/api/auth/setup":
                kw = {"json": {"password": "setup_password_123"}}
            else:
                kw = {}
            r = client.request(method, url, **kw)
            assert r.status_code != 403, f"public route {method} {route_path} unexpectedly 403"
            if route_path == "/api/auth/setup":
                assert r.status_code == 409, f"setup when configured got {r.status_code}"
                assert r.json()["code"] == "ALREADY_CONFIGURED"
            elif route_path != "/api/auth/login":
                assert r.status_code == 200, f"public route {method} {route_path} got {r.status_code}"

        for method, route_path in sorted(expected_trigger):
            url = _fill_path(route_path)
            kw = {"json": {"action": "missing", "request_id": "a01"}} if route_path == "/api/trigger" else {}
            r_no = client.request(method, url, **kw)
            assert r_no.status_code == 401, f"{method} {route_path} without auth got {r_no.status_code}"
            assert r_no.json()["code"] == "UNAUTHORIZED"

            r_tr = client.request(
                method,
                url,
                headers={"Authorization": f"Bearer {TRIGGER_TOKEN}"},
                **kw,
            )
            assert r_tr.status_code not in (401, 403), (
                f"trigger route {method} {route_path} rejected trigger token: {r_tr.status_code}"
            )

        for method, route_path in sorted(expected_admin):
            url = _fill_path(route_path)
            r_no = client.request(method, url)
            assert r_no.status_code == 401, f"admin {method} {route_path} without auth got {r_no.status_code}"
            assert r_no.json()["code"] == "UNAUTHORIZED"
            assert "detail" not in r_no.json()

            r_tr = client.request(method, url, headers={"Authorization": f"Bearer {TRIGGER_TOKEN}"})
            assert r_tr.status_code == 403, f"admin {method} {route_path} with trigger got {r_tr.status_code}"
            assert r_tr.json()["code"] == "FORBIDDEN"
            assert "detail" not in r_tr.json()


def test_a02_ws_auth(tmp_path: Path):
    """A02: /ws rejects missing/trigger credentials; accepts admin Cookie+Origin or admin Bearer."""
    cfg = _make_cfg(tmp_path, admin_token=ADMIN_TOKEN, trigger_token=TRIGGER_TOKEN, require_auth=True)
    app = build_app(cfg)
    with TestClient(app) as client:
        with pytest.raises(Exception):
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()

        with pytest.raises(Exception):
            with client.websocket_connect(
                "/ws", headers={"Authorization": f"Bearer {TRIGGER_TOKEN}"}
            ) as ws:
                ws.receive_json()

        with client.websocket_connect(
            "/ws", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}
        ) as ws:
            snap = ws.receive_json()
            assert "mode" in snap

        login = client.post("/api/auth/login", json={"token": ADMIN_TOKEN})
        assert login.status_code == 200
        with client.websocket_connect(
            "/ws", headers={"Origin": "http://testserver"}
        ) as ws:
            snap = ws.receive_json()
            assert "mode" in snap


def test_a03_token_combinations_and_validation(tmp_path: Path, caplog):
    """A03: All 4 token combinations, equal tokens, whitespace tokens, and REBOT_REQUIRE_AUTH=1."""
    # 1. Both unset -> open mode with warning
    with caplog.at_level(logging.WARNING):
        open_app = build_app(_make_cfg(tmp_path, admin_token=None, trigger_token=None))
    assert any("AUTH DISABLED" in rec.message for rec in caplog.records)
    with TestClient(open_app) as c:
        st = c.get("/api/auth/status").json()
        assert st["auth_mode"] == "open"
        assert st["authenticated"] is True
        assert st["setup_required"] is False
        assert st["password_configured"] is False
        assert st["env_admin_token_active"] is False
        assert st["trigger_key_configured"] is False
        assert st["trigger_key_prefix"] is None
        assert st["env_trigger_token_active"] is False
        assert c.get("/api/actions").status_code == 200

    # 2. Whitespace treated as unset
    ws_app = build_app(_make_cfg(tmp_path, admin_token="   ", trigger_token="\t"))
    with TestClient(ws_app) as c:
        assert c.get("/api/auth/status").json()["auth_mode"] == "open"

    # 3. Only trigger token set -> trigger routes pass, admin routes 403
    tr_app = build_app(_make_cfg(tmp_path, admin_token=None, trigger_token=TRIGGER_TOKEN))
    with TestClient(tr_app) as c:
        st_tr = c.get("/api/auth/status").json()
        assert st_tr["auth_mode"] == "token"
        assert st_tr["authenticated"] is False
        assert st_tr["env_trigger_token_active"] is True
        assert c.get("/api/state").status_code == 401
        assert c.get("/api/state", headers={"Authorization": f"Bearer {TRIGGER_TOKEN}"}).status_code == 200
        assert c.get("/api/actions", headers={"Authorization": f"Bearer {TRIGGER_TOKEN}"}).status_code == 403
        assert c.post("/api/auth/login", json={"token": TRIGGER_TOKEN}).status_code == 401

    # 4. Only admin token set
    ad_app = build_app(_make_cfg(tmp_path, admin_token=ADMIN_TOKEN, trigger_token=None))
    with TestClient(ad_app) as c:
        assert c.get("/api/actions").status_code == 401
        assert c.get("/api/actions", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}).status_code == 200

    # 5. Both tokens set (tested across A01/A02); equal tokens rejected
    with pytest.raises(ValueError, match="equal"):
        build_app(_make_cfg(tmp_path, admin_token="same", trigger_token="same"))

    # 6. REBOT_REQUIRE_AUTH=1 without env admin token and without auth.json enters setup_required (strict 401)
    for cfg_setup in (
        _make_cfg(tmp_path / "setup1", admin_token=None, trigger_token=TRIGGER_TOKEN, require_auth=True),
        _make_cfg(tmp_path / "setup2", admin_token="   ", trigger_token=None, require_auth=True),
    ):
        setup_app = build_app(cfg_setup)
        with TestClient(setup_app) as c:
            st_setup = c.get("/api/auth/status").json()
            assert st_setup["auth_mode"] == "setup_required"
            assert st_setup["setup_required"] is True
            assert st_setup["authenticated"] is False
            assert c.get("/api/health").status_code == 200
            assert c.get("/api/state").status_code == 401
            assert c.get("/api/actions").status_code == 401
            with pytest.raises(Exception):
                with c.websocket_connect("/ws") as ws:
                    ws.receive_json()

    # 7. Non-ASCII configured tokens rejected clearly at startup
    with pytest.raises(ValueError, match="ASCII"):
        build_app(_make_cfg(tmp_path, admin_token="管理令牌", trigger_token=None))
    with pytest.raises(ValueError, match="ASCII"):
        build_app(_make_cfg(tmp_path, admin_token=None, trigger_token="触发令牌"))

    # 7b. Placeholder tokens starting with replace-with- (case-insensitive) rejected without echoing secret
    for bad_admin in ("replace-with-admin-secret", "REPLACE-WITH-ADMIN-999"):
        with pytest.raises(ValueError, match="REBOT_ADMIN_TOKEN.*replace-with-") as exc_info:
            build_app(_make_cfg(tmp_path, admin_token=bad_admin, trigger_token=TRIGGER_TOKEN, require_auth=True))
        assert bad_admin not in str(exc_info.value)
    for bad_trigger in ("replace-with-trigger-secret", "Replace-With-Trigger-999"):
        with pytest.raises(ValueError, match="REBOT_TRIGGER_TOKEN.*replace-with-") as exc_info:
            build_app(_make_cfg(tmp_path, admin_token=ADMIN_TOKEN, trigger_token=bad_trigger, require_auth=True))
        assert bad_trigger not in str(exc_info.value)

    # 8. Non-ASCII login token and non-ASCII Bearer header return 401 (never 500)
    with TestClient(ad_app) as c:
        r_login = c.post("/api/auth/login", json={"token": "错误口令"})
        assert r_login.status_code == 401 and r_login.json()["code"] == "UNAUTHORIZED"

    st_hdr, body_hdr = asyncio.run(
        _raw_asgi_http(
            ad_app,
            "GET",
            "/api/state",
            headers={"Authorization": "Bearer \xe9\xe9"},
        )
    )
    assert st_hdr == 401 and body_hdr["code"] == "UNAUTHORIZED"


def test_a04_cookie_hmac_tamper_expire_rotate_logout(tmp_path: Path):
    """A04: Cookie excludes raw token; tampering, expiry, token rotation, and logout invalidate it."""
    cfg = _make_cfg(tmp_path, admin_token=ADMIN_TOKEN, require_auth=True, auth_cookie_ttl_s=120)
    app = build_app(cfg)
    with TestClient(app) as client:
        r = client.post("/api/auth/login", json={"token": ADMIN_TOKEN})
        assert r.status_code == 200
        set_cookie = r.headers.get("set-cookie", "")
        assert "HttpOnly" in set_cookie
        assert "SameSite=Strict" in set_cookie
        assert "Path=/" in set_cookie
        assert ADMIN_TOKEN not in set_cookie

        cookie_val = client.cookies.get(auth_mod.COOKIE_NAME)
        assert cookie_val and ADMIN_TOKEN not in cookie_val
        st_auth = client.get("/api/auth/status").json()
        assert st_auth["auth_mode"] == "token" and st_auth["authenticated"] is True
        assert client.get("/api/actions").status_code == 200

        # Tamper signature
        exp, sig = cookie_val.split(".")
        bad_sig = ("0" if sig[0] != "0" else "1") + sig[1:]
        assert client.get("/api/actions", cookies={auth_mod.COOKIE_NAME: f"{exp}.{bad_sig}"}).status_code == 401
        # Wait: TestClient merges jar cookies; verify via fresh client for strict isolation
        with TestClient(app) as c2:
            assert c2.get("/api/actions", cookies={auth_mod.COOKIE_NAME: f"{exp}.{bad_sig}"}).status_code == 401
            # Tamper expiry
            assert c2.get("/api/actions", cookies={auth_mod.COOKIE_NAME: f"{int(exp) + 10}.{sig}"}).status_code == 401
            # Non-ASCII cookie signature returns 401 (never 500)
            st_na, body_na = asyncio.run(
                _raw_asgi_http(
                    app,
                    "GET",
                    "/api/actions",
                    headers={"Cookie": f"{auth_mod.COOKIE_NAME}={exp}.\xe9\xe9"},
                )
            )
            assert st_na == 401 and body_na["code"] == "UNAUTHORIZED"

        # Expiry
        with patch("backend.auth.time.time", return_value=float(exp) + 5):
            assert client.get("/api/actions").status_code == 401

        # Logout clears cookie
        out = client.post("/api/auth/logout")
        assert out.status_code == 200
        assert "Max-Age=0" in out.headers.get("set-cookie", "")
        assert client.get("/api/auth/status").json()["authenticated"] is False

    # Token rotation invalidates previously issued cookie
    rotated_app = build_app(_make_cfg(tmp_path, admin_token="new_rotated_admin_tok", require_auth=True))
    with TestClient(rotated_app) as c3:
        assert c3.get("/api/actions", cookies={auth_mod.COOKIE_NAME: cookie_val}).status_code == 401


def test_a05_cookie_origin_enforcement_and_bearer_exempt(tmp_path: Path):
    """A05: Cookie writes & /ws reject cross-origin (incl. same host diff port); Bearer unaffected."""
    cfg = _make_cfg(
        tmp_path,
        admin_token=ADMIN_TOKEN,
        trigger_token=TRIGGER_TOKEN,
        require_auth=True,
        allowed_origins=("http://allowed.example:3000",),
    )
    app = build_app(cfg)
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"token": ADMIN_TOKEN}).status_code == 200

        # Same host, different port -> rejected
        r1 = client.post("/api/actions/stop", headers={"Origin": "http://testserver:8000"})
        assert r1.status_code == 403 and r1.json()["code"] == "FORBIDDEN"

        # Different host -> rejected
        r2 = client.post("/api/actions/stop", headers={"Origin": "http://evil.example"})
        assert r2.status_code == 403

        # Missing Origin -> rejected
        r3 = client.post("/api/actions/stop")
        assert r3.status_code == 403

        # Null Origin -> rejected
        r4 = client.post("/api/actions/stop", headers={"Origin": "null"})
        assert r4.status_code == 403

        # Same origin -> allowed
        r5 = client.post("/api/actions/stop", headers={"Origin": "http://testserver"})
        assert r5.status_code == 200

        # Allowlisted origin -> allowed
        r6 = client.post("/api/actions/stop", headers={"Origin": "http://allowed.example:3000"})
        assert r6.status_code == 200

        # WS cross-origin -> rejected
        with pytest.raises(Exception):
            with client.websocket_connect("/ws", headers={"Origin": "http://testserver:9999"}) as ws:
                ws.receive_json()

        # Bearer ignores Origin completely
        r7 = client.post(
            "/api/actions/stop",
            headers={"Authorization": f"Bearer {TRIGGER_TOKEN}", "Origin": "http://evil.example"},
        )
        assert r7.status_code == 200
        with client.websocket_connect(
            "/ws",
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}", "Origin": "http://evil.example"},
        ) as ws:
            assert "mode" in ws.receive_json()


def test_a06_path_variants_cannot_bypass_auth(tmp_path: Path):
    """A06: Trailing slash, double slash, percent-encoding, case, and HEAD/OPTIONS cannot bypass."""
    cfg = _make_cfg(tmp_path, admin_token=ADMIN_TOKEN, trigger_token=TRIGGER_TOKEN, require_auth=True)
    app = build_app(cfg)

    variants = [
        ("GET", "/api/state/", "/api/state/"),
        ("GET", "//api/state", "//api/state"),
        ("GET", "/API/state", "/API/state"),
        ("GET", "/api/%73tate", "/api/state"),
        ("HEAD", "/api/state", "/api/state"),
        ("OPTIONS", "/api/state", "/api/state"),
        ("POST", "/api/trigger/", "/api/trigger/"),
        ("POST", "//api/trigger", "//api/trigger"),
        ("POST", "/API/TRIGGER", "/API/TRIGGER"),
        ("POST", "/api/%74rigger", "/api/trigger"),
        ("HEAD", "/api/actions/stop", "/api/actions/stop"),
        ("OPTIONS", "/api/actions/stop", "/api/actions/stop"),
        ("GET", "/api/runs/abc/", "/api/runs/abc/"),
        ("GET", "/api/runs/a%2fb", "/api/runs/a/b"),
        ("GET", "/api/runs/..", "/api/runs/.."),
        ("HEAD", "/api/runs/abc", "/api/runs/abc"),
        ("GET", "/api/health/", "/api/health/"),
        ("HEAD", "/api/health", "/api/health"),
        ("OPTIONS", "/api/health", "/api/health"),
        ("GET", "/Docs", "/Docs"),
        ("GET", "/OPENAPI.JSON", "/OPENAPI.JSON"),
        ("GET", "//docs", "//docs"),
        ("GET", "/ws/", "/ws/"),
        ("GET", "//ws", "//ws"),
        ("GET", "/WS", "/WS"),
    ]

    async def _run():
        for method, raw_path, dec_path in variants:
            st_no, body_no = await _raw_asgi_http(app, method, raw_path, dec_path)
            assert st_no == 401, f"no-auth {method} {raw_path} expected 401, got {st_no} ({body_no})"
            st_tr, body_tr = await _raw_asgi_http(
                app,
                method,
                raw_path,
                dec_path,
                headers={"Authorization": f"Bearer {TRIGGER_TOKEN}"},
            )
            assert st_tr == 403, f"trigger {method} {raw_path} expected 403, got {st_tr} ({body_tr})"

    asyncio.run(_run())


def test_a07_tokens_absent_from_logs_and_state(tmp_path: Path, caplog):
    """A07: Neither token appears in logs or /api/state; query-string token ignored."""
    cfg = _make_cfg(tmp_path, admin_token=ADMIN_TOKEN, trigger_token=TRIGGER_TOKEN, require_auth=True)
    app = build_app(cfg)
    with caplog.at_level(logging.DEBUG):
        with TestClient(app) as client:
            assert client.get(f"/api/state?token={ADMIN_TOKEN}").status_code == 401
            assert client.post("/api/auth/login", json={"token": ADMIN_TOKEN}).status_code == 200
            st = client.get("/api/state", headers={"Authorization": f"Bearer {TRIGGER_TOKEN}"})
            assert st.status_code == 200
            assert ADMIN_TOKEN not in st.text
            assert TRIGGER_TOKEN not in st.text
            assert client.post(
                "/api/trigger",
                json={"action": "unknown", "request_id": "req-a07"},
                headers={"Authorization": f"Bearer {TRIGGER_TOKEN}"},
            ).status_code == 404

    # Inspect all server-side logs (exclude httpx client's own request-URL echo for the negative ?token= probe)
    server_logs = "\n".join(rec.getMessage() for rec in caplog.records if not rec.name.startswith("httpx"))
    assert ADMIN_TOKEN not in server_logs
    assert TRIGGER_TOKEN not in server_logs


# ---------------------------------------------------------------------------
# A10–A12: Action keys
# ---------------------------------------------------------------------------

def test_a10_legacy_json_loads_key_as_none(tmp_path: Path):
    """A10: Legacy action JSON without 'key' loads cleanly with key=None (not auto-generated)."""
    actions_dir = tmp_path / "actions"
    actions_dir.mkdir(parents=True)
    raw = {
        "id": "legacy1",
        "name": "老动作",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "default_play_mode": "loop",
        "duration_s": 0.1,
        "frames": [{"t": 0.0, "joint_states": _pose()}],
    }
    (actions_dir / "legacy1.json").write_text(json.dumps(raw), encoding="utf-8")
    lib = ActionLibrary(tmp_path)
    act = lib.get("legacy1")
    assert act.key is None
    assert act.meta_dict()["key"] is None


def test_a11_key_set_clear_invalid_and_duplicate(tmp_path: Path):
    """A11: PATCH sets, clears (explicit null), rejects invalid format (422), rejects duplicate (409)."""
    app = build_app(_make_cfg(tmp_path))
    lib: ActionLibrary = ActionLibrary(tmp_path)
    a1 = _make_keyed_action(lib, "舞", key=None)
    a2 = _make_keyed_action(lib, "举", key=None)

    with TestClient(app) as client:
        r = client.patch(f"/api/actions/{a1.id}", json={"key": "dance"})
        assert r.status_code == 200 and r.json()["key"] == "dance"

        # Updating unrelated field keeps existing key
        r_name = client.patch(f"/api/actions/{a1.id}", json={"name": "跳舞"})
        assert r_name.status_code == 200 and r_name.json()["key"] == "dance"

        # Invalid formats -> 422
        for bad in ("Dance", "1abc", "", "has space", "a" * 33, "bad.key"):
            rb = client.patch(f"/api/actions/{a2.id}", json={"key": bad})
            assert rb.status_code == 422, f"key={bad!r} got {rb.status_code}"

        # Duplicate -> 409 KEY_CONFLICT
        rd = client.patch(f"/api/actions/{a2.id}", json={"key": "dance"})
        assert rd.status_code == 409 and rd.json()["code"] == "KEY_CONFLICT"

        # Explicit null clears key, freeing it for a2
        rc = client.patch(f"/api/actions/{a1.id}", json={"key": None})
        assert rc.status_code == 200 and rc.json()["key"] is None
        r2 = client.patch(f"/api/actions/{a2.id}", json={"key": "dance"})
        assert r2.status_code == 200 and r2.json()["key"] == "dance"


def test_a12_concurrent_set_same_key_only_one_wins(tmp_path: Path):
    """A12: Concurrent assignment of the same key across threads lets exactly one succeed."""
    lib = ActionLibrary(tmp_path)
    actions = [_make_keyed_action(lib, f"act{i}") for i in range(6)]
    barrier = threading.Barrier(len(actions))
    outcomes: list[str] = []
    out_lock = threading.Lock()

    def worker(aid: str):
        barrier.wait()
        try:
            lib.update(aid, key="dance")
            res = "ok"
        except ActionKeyError as e:
            res = e.code
        with out_lock:
            outcomes.append(res)

    threads = [threading.Thread(target=worker, args=(a.id,)) for a in actions]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert outcomes.count("ok") == 1
    assert outcomes.count("KEY_CONFLICT") == len(actions) - 1


# ---------------------------------------------------------------------------
# A20–A28: Trigger contract, reservation races, idempotency
# ---------------------------------------------------------------------------

def test_a20_trigger_all_states_and_error_codes(tmp_path: Path):
    """A20: Cover every HTTP status & error code in contract §4 (incl. recovering before paused)."""
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=True)
    app = build_app(cfg)
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.2)

    with TestClient(app) as client:
        # Unknown action -> 404 UNKNOWN_ACTION
        r = client.post("/api/trigger", json={"action": "nope", "request_id": "id-404"})
        assert r.status_code == 404 and r.json()["code"] == "UNKNOWN_ACTION" and "detail" not in r.json()

        # Extra field -> 422 (top-level code/message, no detail)
        r = client.post("/api/trigger", json={"action": "dance", "request_id": "id-extra", "extra": 1})
        assert r.status_code == 422 and "code" in r.json() and "detail" not in r.json()

        # Unknown run -> 404 UNKNOWN_RUN
        r = client.get("/api/runs/does-not-exist")
        assert r.status_code == 404 and r.json()["code"] == "UNKNOWN_RUN"

        ctrl: Controller = client.portal.call(lambda: app.state) if False else None
        # Drive controller states directly via unit controller for exact determinism
        c = Controller(cfg, lib)
        c.probe_hardware_once()

        cases = [
            # (setup, expected_status, expected_code)
            ("recovering_and_paused", 409, "ARM_BUSY"),
            ("paused", 409, "ARM_ESTOP"),
            ("offline", 409, "ARM_OFFLINE"),
            ("released", 409, "ARM_BUSY"),
            ("playback", 409, "ARM_BUSY"),
            ("to_action", 409, "ARM_BUSY"),
            ("to_home", 409, "ARM_BUSY"),
            ("follow", 409, "ARM_IN_TELEOP"),
            ("record", 409, "ARM_IN_TELEOP"),
            ("return_to_follow", 409, "ARM_IN_TELEOP"),
            ("to_follow", 409, "ARM_IN_TELEOP"),
            ("to_record", 409, "ARM_IN_TELEOP"),
        ]
        for idx, (state_name, status, code) in enumerate(cases):
            c.mode = "standby"
            c._recovering = False
            c.transition_kind = None
            if state_name == "recovering_and_paused":
                c._recovering = True
                c.mode = "paused"
            elif state_name in ("to_action", "to_home", "to_follow", "to_record"):
                c.mode = "transition"
                c.transition_kind = state_name
            else:
                c.mode = state_name

            with pytest.raises(TriggerError) as ei:
                c.trigger_action("dance", f"req-state-{idx}")
            assert ei.value.status_code == status, f"{state_name}: got {ei.value.status_code}"
            assert ei.value.code == code, f"{state_name}: got {ei.value.code}"


def test_a21_trigger_forces_once_even_when_default_loop(tmp_path: Path):
    """A21: Trigger always executes once and returns to standby even if action default is loop."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "循环舞", key="dance", duration=0.05, default_play_mode="loop")
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    run, dedup = ctrl.trigger_action("dance", "req-once-1")
    assert dedup is False and run["status"] == "running"
    assert ctrl.current_play_mode == "once"
    assert _step_until(ctrl, lambda: ctrl.get_run(run["run_id"])["status"] == "completed", timeout_s=2.0)
    assert ctrl.mode == "standby"
    assert ctrl.get_run(run["run_id"])["ended_at"] is not None


def test_a22_trigger_idempotency_sequential_concurrent_completed_conflict(tmp_path: Path):
    """A22: Same request_id deduplicates sequentially, concurrently (1 start), after completion, and conflicts on action change."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.05)
    _make_keyed_action(lib, "举", key="lift", duration=0.05)
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    enable_calls = 0
    enable_entered = threading.Event()
    enable_release = threading.Event()
    ctrl.slaves[0].torque_enabled = False
    orig_enable = ctrl.slaves[0].enable_all

    def slow_enable():
        nonlocal enable_calls
        enable_calls += 1
        enable_entered.set()
        enable_release.wait(timeout=3.0)
        orig_enable()

    ctrl.slaves[0].enable_all = slow_enable

    barrier = threading.Barrier(4)
    results: list[tuple[dict, bool]] = []
    errors: list[Exception] = []
    res_lock = threading.Lock()

    def worker():
        barrier.wait()
        try:
            out = ctrl.trigger_action("dance", "same-id-1")
            with res_lock:
                results.append(out)
        except Exception as e:  # noqa: BLE001
            with res_lock:
                errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    assert enable_entered.wait(timeout=2.0)
    enable_release.set()
    for t in threads:
        t.join(timeout=3.0)

    assert not errors
    assert enable_calls == 1
    assert len(results) == 4
    run_ids = {r[0]["run_id"] for r in results}
    assert len(run_ids) == 1
    assert [r[1] for r in results].count(False) == 1
    assert [r[1] for r in results].count(True) == 3

    # Sequential duplicate while running
    r_dup, is_dup = ctrl.trigger_action("dance", "same-id-1")
    assert is_dup is True and r_dup["run_id"] == next(iter(run_ids))

    # Finish -> duplicate still returns completed run
    assert _step_until(ctrl, lambda: ctrl.get_run(r_dup["run_id"])["status"] == "completed", timeout_s=2.0)
    r_after, is_dup_after = ctrl.trigger_action("dance", "same-id-1")
    assert is_dup_after is True and r_after["status"] == "completed"

    # Same request_id with different action -> 409 REQUEST_ID_CONFLICT
    with pytest.raises(TriggerError) as ei:
        ctrl.trigger_action("lift", "same-id-1")
    assert ei.value.status_code == 409 and ei.value.code == "REQUEST_ID_CONFLICT"


def test_a23_rejected_request_does_not_consume_request_id(tmp_path: Path):
    """A23: A rejected trigger does not occupy request_id; retrying after recovery succeeds."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.05)
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    ctrl.pause()
    with pytest.raises(TriggerError) as ei:
        ctrl.trigger_action("dance", "retry-id")
    assert ei.value.code == "ARM_ESTOP"

    ctrl.resume()
    run, dedup = ctrl.trigger_action("dance", "retry-id")
    assert dedup is False and run["status"] == "running"


def test_a24_idempotency_table_bounded_preserves_running(tmp_path: Path):
    """A24: Bounded idempotency table (>=256) evicts oldest terminal runs and never evicts running runs."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.02)
    ctrl = Controller(_make_cfg(tmp_path, idempotency_max_entries=256), lib)
    ctrl.probe_hardware_once()

    # Keep one active running run
    running, _ = ctrl.trigger_action("dance", "req-running")
    running_id = running["run_id"]

    # Insert 270 completed runs directly via store helper to stay fast and deterministic
    for i in range(270):
        rec = ctrl._runs[running_id]
        from backend.controller import RunRecord
        done = RunRecord(
            run_id=f"done-{i:04d}",
            action="dance",
            request_id=f"req-done-{i:04d}",
            status="completed",
            phase=None,
            reason="completed",
            started_at="2026-01-01T00:00:00Z",
            ended_at="2026-01-01T00:00:01Z",
            expected_duration_s=0.1,
        )
        with ctrl.lock:
            ctrl._store_run_locked(done)

    assert len(ctrl._runs) == 256
    assert ctrl.get_run(running_id) is not None
    assert ctrl.get_run("done-0000") is None
    assert ctrl.get_run("done-0269") is not None


def test_a25_concurrent_distinct_request_ids_exactly_one_202(tmp_path: Path):
    """A25: Concurrent triggers with distinct request_ids produce exactly one accepted run and rest ARM_BUSY."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.1)
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    ctrl.slaves[0].torque_enabled = False
    entered = threading.Event()
    release = threading.Event()
    orig_enable = ctrl.slaves[0].enable_all

    def slow_enable():
        entered.set()
        release.wait(timeout=3.0)
        orig_enable()

    ctrl.slaves[0].enable_all = slow_enable

    barrier = threading.Barrier(5)
    ok_runs: list[dict] = []
    busy_codes: list[str] = []
    lk = threading.Lock()

    def worker(idx: int):
        barrier.wait()
        try:
            run, _ = ctrl.trigger_action("dance", f"distinct-{idx}")
            with lk:
                ok_runs.append(run)
        except TriggerError as e:
            with lk:
                busy_codes.append(e.code)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    assert entered.wait(timeout=2.0)
    release.set()
    for t in threads:
        t.join(timeout=3.0)

    assert len(ok_runs) == 1
    assert busy_codes == ["ARM_BUSY"] * 4


@pytest.mark.parametrize(
    "event_name,expect_return,expect_status,expect_code",
    [
        ("stop", True, "stopped", None),
        ("estop", False, 409, "ARM_ESTOP"),
        ("disconnect", False, 409, "ARM_OFFLINE"),
        ("release", False, 409, "ARM_BUSY"),
        ("admin_play", False, 409, "ARM_BUSY"),
    ],
)
def test_a26_reservation_cancelled_by_concurrent_events(
    tmp_path: Path,
    event_name: str,
    expect_return: bool,
    expect_status,
    expect_code: str | None,
):
    """A26: Events injected while enable_torque blocks invalidate reservation and prevent trigger start."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.1)
    admin_act = _make_keyed_action(lib, "管理动作", key=None, duration=0.2)
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    ctrl.slaves[0].torque_enabled = False
    entered = threading.Event()
    release = threading.Event()
    orig_enable = ctrl.slaves[0].enable_all

    def slow_enable():
        entered.set()
        release.wait(timeout=3.0)
        orig_enable()

    ctrl.slaves[0].enable_all = slow_enable

    outcome: dict = {}

    def run_trigger():
        try:
            run, dedup = ctrl.trigger_action("dance", f"res-{event_name}")
            outcome["run"] = run
            outcome["dedup"] = dedup
        except TriggerError as e:
            outcome["err"] = e

    t = threading.Thread(target=run_trigger)
    t.start()
    assert entered.wait(timeout=2.0)

    admin_thread: threading.Thread | None = None
    if event_name == "stop":
        ctrl.stop_playback()
    elif event_name == "estop":
        ctrl.pause()
    elif event_name == "disconnect":
        ctrl._handle_slave_disconnect("unplugged")
    elif event_name == "release":
        ctrl.release_hardware()
    elif event_name == "admin_play":
        admin_thread = threading.Thread(
            target=ctrl.start_playback_queue, args=([admin_act.id], "once")
        )
        admin_thread.start()
        # Wait until admin play has cancelled the reservation under lock
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with ctrl.lock:
                if ctrl._active_reservation and ctrl._active_reservation.cancelled_reason == "busy":
                    break
            time.sleep(0.005)

    release.set()
    t.join(timeout=3.0)
    if admin_thread is not None:
        admin_thread.join(timeout=3.0)

    if expect_return:
        assert outcome["run"]["status"] == expect_status
        assert ctrl.mode == "standby"
        assert ctrl.current_action is None
    else:
        err: TriggerError = outcome["err"]
        assert err.status_code == expect_status and err.code == expect_code
        assert ctrl._active_run_id is None
        # Rejected reservation must NOT occupy request_id
        assert f"res-{event_name}" not in ctrl._request_id_to_run
        if event_name == "admin_play":
            assert ctrl.play_queue and ctrl.play_queue[0].id == admin_act.id


def test_a27_controller_lock_not_held_during_enable_torque(tmp_path: Path):
    """A27: Another thread can acquire controller.lock while _ensure_slave_torque is blocked."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.05)
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    ctrl.slaves[0].torque_enabled = False
    entered = threading.Event()
    release = threading.Event()
    orig_enable = ctrl.slaves[0].enable_all

    def slow_enable():
        entered.set()
        release.wait(timeout=3.0)
        orig_enable()

    ctrl.slaves[0].enable_all = slow_enable
    t = threading.Thread(target=ctrl.trigger_action, args=("dance", "lock-check"))
    t.start()
    assert entered.wait(timeout=2.0)

    acquired = ctrl.lock.acquire(blocking=False)
    try:
        assert acquired is True, "controller.lock was held during enable_all!"
    finally:
        if acquired:
            ctrl.lock.release()

    release.set()
    t.join(timeout=3.0)


def test_a28_enable_torque_failure_returns_503_and_clears_reservation(tmp_path: Path):
    """A28: Enable failure returns 503 ARM_FAULT, leaves no reservation/idempotency entry, allows retry."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.05)
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    ctrl.slaves[0].torque_enabled = False
    orig_enable = ctrl.slaves[0].enable_all

    def fail_enable():
        raise RuntimeError("CAN timeout")

    ctrl.slaves[0].enable_all = fail_enable
    with pytest.raises(TriggerError) as ei:
        ctrl.trigger_action("dance", "retry-after-503")
    assert ei.value.status_code == 503 and ei.value.code == "ARM_FAULT"
    assert ctrl._active_reservation is None
    assert "retry-after-503" not in ctrl._request_id_to_run

    # Retry succeeds with the exact same request_id once hardware recovers
    ctrl.slaves[0].enable_all = orig_enable
    run, dedup = ctrl.trigger_action("dance", "retry-after-503")
    assert dedup is False and run["status"] == "running"


# ---------------------------------------------------------------------------
# A30–A32: Run lifecycle & terminal immutability
# ---------------------------------------------------------------------------

def test_a30_completed_only_after_last_frame_sent_and_failure_marks_failed(tmp_path: Path):
    """A30: Run becomes completed only after ending-home's final send succeeds; send failure marks failed."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.04, start_j1=0.0, end_j1=0.3, peak_j1=0.3)
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    # Case 1: normal completion only AFTER homing_end's last instruction is actually sent
    run, _ = ctrl.trigger_action("dance", "ok-send")
    assert _step_until(ctrl, lambda: ctrl.get_run(run["run_id"])["phase"] == "homing_end", timeout_s=2.0)
    ctrl.transition_start_time = time.monotonic() - 10.0
    final_frame, _ = ctrl._update_transition()
    assert final_frame is not None
    # Still running until final frame is sent and settle completes
    assert ctrl.get_run(run["run_id"])["status"] == "running"
    assert ctrl.get_run(run["run_id"])["phase"] == "homing_end"
    assert ctrl._send_safely(final_frame, 0.02, source="transition") is not None
    assert ctrl.get_run(run["run_id"])["status"] == "running"

    # Now advance past settle without sending another frame -> transitions to completed
    ctrl._home_settle_until = time.monotonic() - 0.01
    last_out, should_disable = ctrl._update_transition()
    assert last_out is None and should_disable is False
    rec_ok = ctrl.get_run(run["run_id"])
    assert rec_ok["status"] == "completed" and rec_ok["phase"] is None
    assert ctrl.mode == "standby" and ctrl.slaves[0].torque_enabled is True

    # Case 2: ending-home final instruction NOT sent -> failed (never falsely completed)
    run_skip, _ = ctrl.trigger_action("dance", "skip-final-send")
    assert _step_until(ctrl, lambda: ctrl.get_run(run_skip["run_id"])["phase"] == "homing_end", timeout_s=2.0)
    ctrl.transition_start_time = time.monotonic() - 10.0
    skipped_frame, _ = ctrl._update_transition()
    assert skipped_frame is not None
    ctrl._home_settle_until = time.monotonic() - 0.01
    ctrl._update_transition()
    rec_skip = ctrl.get_run(run_skip["run_id"])
    assert rec_skip["status"] == "failed" and rec_skip["reason"] == "send_failed"

    # Case 3: ending-home last-frame send raises -> failed
    run2, _ = ctrl.trigger_action("dance", "fail-send")
    assert _step_until(ctrl, lambda: ctrl.get_run(run2["run_id"])["phase"] == "homing_end", timeout_s=2.0)
    ctrl.transition_start_time = time.monotonic() - 10.0
    last_frame2, _ = ctrl._update_transition()
    assert last_frame2 is not None

    def boom(_js):
        raise OSError("USB disconnected on final homing frame")

    ctrl.slaves[0].send_joint_states = boom
    ctrl._send_safely(last_frame2, 0.02, source="transition")
    final = ctrl.get_run(run2["run_id"])
    assert final["status"] == "failed" and final["reason"] == "send_failed" and final["phase"] is None


def test_a30_final_send_race_isolates_old_and_new_runs(tmp_path: Path):
    """A30: Concurrent trigger/stop during ending-home final send cannot preempt or cross-contaminate runs."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.04, start_j1=0.0, end_j1=0.2, peak_j1=0.2)
    ctrl = Controller(_make_cfg(tmp_path, home_disable_time_s=0.04, transition_time_s=0.04), lib)
    ctrl.probe_hardware_once()

    r1, _ = ctrl.trigger_action("dance", "race-run-1")
    r1_id = r1["run_id"]
    assert _step_until(ctrl, lambda: ctrl.get_run(r1_id)["phase"] == "homing_end", timeout_s=2.0)
    ctrl.transition_start_time = time.monotonic() - 10.0
    final_frame, _ = ctrl._update_transition()
    assert final_frame is not None

    send_entered = threading.Event()
    send_release = threading.Event()
    orig_send = ctrl.slaves[0].send_joint_states
    stale_error: list[Exception] = []
    barrier = threading.Barrier(2)

    def blocking_send(js):
        send_entered.set()
        send_release.wait(timeout=3.0)
        raise RuntimeError("stale send failure")

    ctrl.slaves[0].send_joint_states = blocking_send

    def sender():
        barrier.wait()
        try:
            ctrl._send_safely(final_frame, 0.02, source="transition")
        except RuntimeError as e:
            stale_error.append(e)

    t_send = threading.Thread(target=sender)
    t_send.start()
    barrier.wait()
    assert send_entered.wait(timeout=2.0)

    # 1. While run1's final homing send is in-flight, new trigger MUST get ARM_BUSY (cannot preempt)
    with pytest.raises(TriggerError) as ei:
        ctrl.trigger_action("dance", "preempt-attempt")
    assert ei.value.status_code == 409 and ei.value.code == "ARM_BUSY"

    # 2. Stop run1 and immediately start run2 while run1's blocked send is still finishing
    ctrl.stop_playback()
    ctrl.slaves[0].send_joint_states = orig_send
    r2, _ = ctrl.trigger_action("dance", "race-run-2")
    r2_id = r2["run_id"]
    assert r2_id != r1_id
    assert ctrl.get_run(r2_id)["status"] == "running"

    # Release run1's stale failing send -> stale exception MUST be discarded;
    # run1 stays stopped, run2 stays running (never paused/failed by run1)
    send_release.set()
    t_send.join(timeout=3.0)
    assert stale_error == []

    rec1 = ctrl.get_run(r1_id)
    assert rec1["status"] == "stopped" and rec1["reason"] == "stopped" and rec1["phase"] is None
    rec2 = ctrl.get_run(r2_id)
    assert rec2["status"] == "running" and rec2["reason"] is None
    assert ctrl.mode == "transition"

    # 3. Stale _broadcast_to_slaves guarded by owner_run_id skips sending after stop
    sent_count = 0

    def count_send(js):
        nonlocal sent_count
        sent_count += 1
        orig_send(js)

    ctrl.slaves[0].send_joint_states = count_send
    assert ctrl._broadcast_to_slaves(_pose(0.1), owner_run_id=r1_id) is False
    assert sent_count == 0


def test_a31_stop_estop_disconnect_safety_gate_and_immutability(tmp_path: Path):
    """A31: Stop, estop, disconnect, and safety gate record proper terminal statuses/reasons and stay immutable."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.3)
    bad = lib.create(
        frames=[
            {"t": 0.0, "joint_states": _pose(0.0)},
            {"t": 0.02, "joint_states": _pose(float("nan"))},
        ],
        name="坏动作",
    )
    lib.update(bad.id, key="bad")
    ctrl = Controller(_make_cfg(tmp_path), lib)
    ctrl.probe_hardware_once()

    # Stop
    r_stop, _ = ctrl.trigger_action("dance", "t-stop")
    assert _step_until(ctrl, lambda: ctrl.mode == "playback", timeout_s=1.0)
    ctrl.stop_playback()
    rec = ctrl.get_run(r_stop["run_id"])
    assert rec["status"] == "stopped" and rec["reason"] == "stopped"
    # Terminal state immutable
    ctrl.pause()
    assert ctrl.get_run(r_stop["run_id"])["status"] == "stopped"
    assert ctrl.get_run(r_stop["run_id"])["reason"] == "stopped"
    ctrl.resume()

    # Estop
    r_estop, _ = ctrl.trigger_action("dance", "t-estop")
    assert _step_until(ctrl, lambda: ctrl.mode == "playback", timeout_s=1.0)
    ctrl.pause()
    rec = ctrl.get_run(r_estop["run_id"])
    assert rec["status"] == "stopped" and rec["reason"] == "estop"
    ctrl.resume()

    # Disconnect
    r_disc, _ = ctrl.trigger_action("dance", "t-disc")
    assert _step_until(ctrl, lambda: ctrl.mode == "playback", timeout_s=1.0)
    ctrl._handle_slave_disconnect("cable pulled")
    rec = ctrl.get_run(r_disc["run_id"])
    assert rec["status"] == "failed" and rec["reason"] == "slave_disconnected"

    # Reconnect and trigger safety gate
    ctrl.set_mock_hardware(slave=True)
    r_gate, _ = ctrl.trigger_action("bad", "t-gate")
    assert _step_until(ctrl, lambda: ctrl.mode == "paused", timeout_s=1.5)
    rec = ctrl.get_run(r_gate["run_id"])
    assert rec["status"] == "failed" and rec["reason"] == "safety_gate"


def test_a32_stop_during_transition_marks_stopped(tmp_path: Path):
    """A32: Calling stop during to_action transition finishes the run as stopped and holds pose."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "远舞", key="dance", duration=0.2, peak_j1=0.3)
    ctrl = Controller(_make_cfg(tmp_path, transition_time_s=0.5), lib)
    ctrl.probe_hardware_once()

    run, _ = ctrl.trigger_action("dance", "stop-in-trans")
    assert ctrl.mode == "transition"
    ctrl.stop_playback()
    assert ctrl.mode == "standby"
    assert ctrl.slaves[0].torque_enabled is True
    rec = ctrl.get_run(run["run_id"])
    assert rec["status"] == "stopped" and rec["reason"] == "stopped"


# ---------------------------------------------------------------------------
# A40–A43: Serial port pinning & MASTER_PORT=none
# ---------------------------------------------------------------------------

def test_a40_pinned_slave_missing_ignores_other_ch343_then_auto_attaches(tmp_path: Path):
    """A40: Missing pinned SLAVE_PORT never opens another CH343; auto-attaches once it appears."""
    pinned = "/dev/serial/by-id/my-b601-dm"
    other_ch343 = [
        SimpleNamespace(device="/dev/ttyCH343USB9", vid=0x1A86, pid=0x55D3, manufacturer="WCH", product="CH343")
    ]
    opened: list[str] = []
    present = {pinned: False}

    class _FakeSlave:
        def __init__(self, port, baudrate, name, gripper_force=350):
            opened.append(port)
            self.port = port
            self.name = name
            self.torque_enabled = True

        def setup(self):
            return _pose()

        def close(self):
            pass

    cfg = _make_cfg(tmp_path, mock=False, slave_port=pinned, master_port="none")
    ctrl = Controller(cfg, ActionLibrary(tmp_path))

    with (
        patch("backend.controller.serial.tools.list_ports.comports", return_value=other_ch343),
        patch("backend.controller.os.path.exists", side_effect=lambda p: present.get(p, False)),
        patch("backend.controller.SlaveArm", _FakeSlave),
    ):
        assert detect_slave_port(pinned) is None
        ctrl.probe_hardware_once()
        assert ctrl.mode == "offline"
        assert opened == []

        present[pinned] = True
        ctrl.probe_hardware_once()
        assert ctrl.mode == "standby"
        assert opened == [pinned]


def test_a41_pinned_master_missing_never_probes_other_ch340():
    """A41: Missing pinned MASTER_PORT never scans or probes other CH340 ports."""
    other_ch340 = [
        SimpleNamespace(device="/dev/ttyUSB0", vid=0x1A86, pid=0x7523, manufacturer="QinHeng", product="CH340")
    ]
    with (
        patch("backend.controller.os.path.exists", return_value=False),
        patch("backend.controller.serial.tools.list_ports.comports", return_value=other_ch340) as list_ports,
        patch("backend.controller.probe_master_port") as probe,
    ):
        assert detect_master_port(preferred_master="/dev/serial/by-id/missing-leader") is None
        probe.assert_not_called()
        list_ports.assert_not_called()


@pytest.mark.parametrize("val", ["none", "NONE", "None"])
def test_a42_master_port_none_zero_probes(tmp_path: Path, val: str):
    """A42: MASTER_PORT=none (case-insensitive) performs zero leader probes."""
    cfg = _make_cfg(tmp_path, mock=False, master_port=val)
    ctrl = Controller(cfg, ActionLibrary(tmp_path))
    with (
        patch("backend.controller.detect_slave_port", return_value=None),
        patch("backend.controller.detect_master_port") as det_master,
        patch("backend.controller.probe_master_port") as probe,
    ):
        assert detect_master_port(preferred_master=val) is None
        ctrl.probe_hardware_once()
        det_master.assert_not_called()
        probe.assert_not_called()


def test_a43_unspecified_ports_preserve_autodetect():
    """A43: Unspecified SLAVE_PORT / MASTER_PORT retain existing auto-detection."""
    ports = [
        SimpleNamespace(device="/dev/ttyACM0", vid=0x2E88, pid=0x4603, manufacturer="HDSC", product="CDC Device"),
        SimpleNamespace(device="/dev/ttyUSB0", vid=0x1A86, pid=0x7523, manufacturer="QinHeng", product="CH340"),
    ]
    with (
        patch("backend.controller.serial.tools.list_ports.comports", return_value=ports),
        patch("backend.controller.probe_master_port", return_value=True),
    ):
        assert detect_slave_port(None) == "/dev/ttyACM0"
        assert detect_master_port(None, exclude_port="/dev/ttyACM0", probe=True) == ("/dev/ttyUSB0", 1_000_000)


# ---------------------------------------------------------------------------
# A53: Read-only showcase action checker script
# ---------------------------------------------------------------------------

def test_a53_check_showcase_actions_script(tmp_path: Path, capsys):
    """A53 (v1.1): Validate keys, completeness/finiteness, joint limits, velocity limits; home distance is info only."""
    lib = ActionLibrary(tmp_path)
    # First/last frames deliberately far from zero — must PASS under v1.1 and print info
    dance = _make_keyed_action(
        lib, "跳舞", key="dance", duration=0.4, start_j1=0.35, peak_j1=0.45, end_j1=-0.25
    )
    lift = _make_keyed_action(lib, "举手", key="lift", duration=0.4, peak_j1=0.05)

    dance_path = lib._path(dance.id)
    before_bytes = dance_path.read_bytes()
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert "INFO:" in captured.out and "0.3500 rad" in captured.out and "0.2500 rad" in captured.out
    assert dance_path.read_bytes() == before_bytes

    # Missing required key -> non-zero
    lib.update(lift.id, key=None)
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 1
    lib.update(lift.id, key="lift")

    # Joint out of hardware limits -> non-zero
    bad_lim = json.loads(before_bytes.decode("utf-8"))
    bad_lim["frames"][0]["joint_states"]["joint1"] = 9.9
    dance_path.write_text(json.dumps(bad_lim), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 1

    # Velocity limit exceeded -> non-zero
    bad_vel = json.loads(before_bytes.decode("utf-8"))
    bad_vel["frames"][1]["t"] = 0.005
    bad_vel["frames"][1]["joint_states"]["joint1"] = 1.2
    dance_path.write_text(json.dumps(bad_vel), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path), "--max-vel", "4.0"]) == 1

    # Non-finite frame -> non-zero (use allow_nan json write)
    bad_nan = json.loads(before_bytes.decode("utf-8"))
    bad_nan["frames"][1]["joint_states"]["joint2"] = math.nan
    dance_path.write_text(json.dumps(bad_nan, allow_nan=True), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 1

    # Duplicate key -> non-zero
    dance_path.write_bytes(before_bytes)
    dup_path = lib._path(lift.id)
    dup_data = json.loads(dup_path.read_text(encoding="utf-8"))
    dup_data["key"] = "dance"
    dup_path.write_text(json.dumps(dup_data), encoding="utf-8")
    assert check_showcase_actions.main(["--dir", str(tmp_path)]) == 1


# ---------------------------------------------------------------------------
# A60–A65: Contract v1.1 trigger auto-homing
# ---------------------------------------------------------------------------

def _advance_homing_if_active(ctrl: Controller) -> None:
    if ctrl.mode == "transition" and ctrl.transition_kind == "to_home":
        ctrl.transition_start_time = time.monotonic() - 10.0


def test_a60_trigger_far_from_zero_walks_all_four_phases_and_keeps_torque(tmp_path: Path):
    """A60: Action with start/end far from zero walks homing_start->approach->playing->homing_end->completed with torque kept."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(
        lib, "远端舞", key="dance", duration=0.06, start_j1=0.6, peak_j1=0.8, end_j1=-0.6, gripper=-0.4
    )
    ctrl = Controller(_make_cfg(tmp_path, home_disable_time_s=0.05, transition_time_s=0.04), lib)
    ctrl.probe_hardware_once()

    # Start measured pose away from zero
    start_pose = _pose(0.5)
    start_pose["gripper"] = -0.3
    ctrl.slaves[0]._pose = dict(start_pose)
    ctrl.last_output_joint_states = dict(start_pose)

    run, dedup = ctrl.trigger_action("dance", "req-a60")
    assert dedup is False
    assert run["status"] == "running" and run["phase"] == "homing_start"
    # Expected duration includes start homing + settle + approach + action + end homing + settle
    assert run["expected_duration_s"] > (0.5 / 0.6 + 0.35 + 0.04 + 0.06 + 0.6 / 0.6 + 0.35 - 0.05)

    seen_phases: list[str] = [run["phase"]]
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        _step_once(ctrl, 0.02)
        rec = ctrl.get_run(run["run_id"])
        if rec["phase"] and (not seen_phases or seen_phases[-1] != rec["phase"]):
            seen_phases.append(rec["phase"])
        if rec["status"] != "running":
            break
        # Advance simulated homing clock by one dt per tick (exercises full S-curve through _apply_safety)
        if ctrl.mode == "transition" and ctrl.transition_kind == "to_home":
            if ctrl._home_settle_until is not None:
                ctrl._home_settle_until -= 0.05
            elif ctrl.transition_start_time is not None:
                ctrl.transition_start_time -= 0.02
        time.sleep(0.002)

    final = ctrl.get_run(run["run_id"])
    assert seen_phases == ["homing_start", "approach", "playing", "homing_end"]
    assert final["status"] == "completed" and final["phase"] is None
    assert ctrl.mode == "standby"
    assert ctrl.slaves[0].torque_enabled is True
    end_pose = ctrl.slaves[0].get_measured_joint_states()
    for j in ("joint1", "joint2", "joint3", "joint4", "joint5", "joint6"):
        assert abs(end_pose[j]) <= 0.01
    # Gripper kept its value from the end of the action (-0.4)
    assert math.isclose(end_pose["gripper"], -0.4, abs_tol=1e-6)


def test_a61_trigger_starting_at_home_skips_homing_start(tmp_path: Path):
    """A61: Starting within HOME_POSITION_TOLERANCE_RAD skips homing_start and goes straight to approach."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.05, start_j1=0.2, peak_j1=0.3, end_j1=0.2)
    ctrl = Controller(_make_cfg(tmp_path, home_disable_time_s=0.04, transition_time_s=0.04), lib)
    ctrl.probe_hardware_once()

    near_zero = _pose(0.05)  # <= 0.08 rad
    ctrl.slaves[0]._pose = dict(near_zero)
    ctrl.last_output_joint_states = dict(near_zero)

    run, _ = ctrl.trigger_action("dance", "req-a61")
    assert run["phase"] == "approach"
    assert ctrl.transition_kind == "to_action"


def test_a62_trigger_after_mid_action_stop_homes_first(tmp_path: Path):
    """A62: After stopping mid-action away from zero, the next trigger runs homing_start first."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(lib, "舞", key="dance", duration=0.2, start_j1=0.5, peak_j1=0.6, end_j1=0.5)
    ctrl = Controller(_make_cfg(tmp_path, home_disable_time_s=0.04, transition_time_s=0.04), lib)
    ctrl.probe_hardware_once()

    r1, _ = ctrl.trigger_action("dance", "req-a62-1")
    assert r1["phase"] == "approach"
    assert _step_until(ctrl, lambda: ctrl.get_run(r1["run_id"])["phase"] == "playing", timeout_s=2.0)
    # Stop mid-action while arm is away from zero (~0.5 rad)
    ctrl.stop_playback()
    assert ctrl.get_run(r1["run_id"])["status"] == "stopped"
    assert abs(ctrl.slaves[0].get_measured_joint_states()["joint1"]) > 0.08

    # Next trigger MUST detect measured pose > 0.08 rad and run homing_start first
    r2, _ = ctrl.trigger_action("dance", "req-a62-2")
    assert r2["phase"] == "homing_start"
    assert ctrl.transition_kind == "to_home"


@pytest.mark.parametrize("target_phase", ["homing_start", "approach", "playing", "homing_end"])
@pytest.mark.parametrize("event", ["stop", "estop", "disconnect"])
def test_a63_cancel_in_all_four_phases_stops_immediately(
    tmp_path: Path, target_phase: str, event: str
):
    """A63: Stop, estop, or disconnect in any of the 4 phases terminates immediately without continuing homing."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(
        lib, "舞", key="dance", duration=0.15, start_j1=0.4, peak_j1=0.5, end_j1=0.4
    )
    ctrl = Controller(_make_cfg(tmp_path, home_disable_time_s=0.05, transition_time_s=0.05), lib)
    ctrl.probe_hardware_once()
    ctrl.slaves[0]._pose = _pose(0.5)
    ctrl.last_output_joint_states = _pose(0.5)

    run, _ = ctrl.trigger_action("dance", f"a63-{target_phase}-{event}")
    run_id = run["run_id"]

    # Advance cleanly to the target phase
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and ctrl.get_run(run_id)["phase"] != target_phase:
        _step_once(ctrl, 0.015)
        if ctrl.mode == "transition" and ctrl.transition_kind == "to_home":
            if ctrl._home_settle_until is not None and ctrl._active_run_last_send_ok:
                ctrl._home_settle_until = time.monotonic() - 0.01
            elif ctrl.transition_start_time is not None:
                ctrl.transition_start_time = min(
                    ctrl.transition_start_time, time.monotonic() - ctrl.transition_duration_s
                )
        time.sleep(0.01)
    assert ctrl.get_run(run_id)["phase"] == target_phase

    if event == "stop":
        ctrl.stop_playback()
        expected_status, expected_reason, expected_mode = "stopped", "stopped", "standby"
    elif event == "estop":
        ctrl.pause()
        expected_status, expected_reason, expected_mode = "stopped", "estop", "paused"
    else:
        ctrl._handle_slave_disconnect("cable out")
        expected_status, expected_reason, expected_mode = "failed", "slave_disconnected", "offline"

    rec = ctrl.get_run(run_id)
    assert rec["status"] == expected_status
    assert rec["reason"] == expected_reason
    assert rec["phase"] is None
    assert ctrl.mode == expected_mode
    assert ctrl._home_next_action is None
    assert ctrl._home_is_end is False


def test_a64_homing_speed_cap_gripper_preserved_and_busy_rejected(tmp_path: Path):
    """A64: Homing caps speed at 0.6 rad/s, preserves gripper value in both homings, and rejects re-triggers with ARM_BUSY."""
    lib = ActionLibrary(tmp_path)
    _make_keyed_action(
        lib, "夹爪舞", key="dance", duration=0.05, start_j1=0.6, peak_j1=0.6, end_j1=0.6, gripper=-0.8
    )
    ctrl = Controller(_make_cfg(tmp_path, home_disable_time_s=0.05, transition_time_s=0.04), lib)
    ctrl.probe_hardware_once()

    start_pose = _pose(1.2)
    start_pose["gripper"] = -0.8
    ctrl.slaves[0]._pose = dict(start_pose)
    ctrl.last_output_joint_states = dict(start_pose)

    run, _ = ctrl.trigger_action("dance", "req-a64")
    assert run["phase"] == "homing_start"
    # Duration cap: 1.2 rad / 0.6 rad/s = 2.0 s
    assert ctrl.transition_duration_s >= 1.99
    assert math.isclose(ctrl.transition_to_js["gripper"], -0.8, abs_tol=1e-6)
    # Re-trigger during homing_start -> ARM_BUSY
    with pytest.raises(TriggerError) as ei:
        ctrl.trigger_action("dance", "req-a64-busy-start")
    assert ei.value.status_code == 409 and ei.value.code == "ARM_BUSY"

    # Advance to homing_end
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and ctrl.get_run(run["run_id"])["phase"] != "homing_end":
        _step_once(ctrl, 0.015)
        if ctrl.mode == "transition" and ctrl.transition_kind == "to_home":
            if ctrl._home_settle_until is not None:
                ctrl._home_settle_until = time.monotonic() - 0.01
            elif ctrl.transition_start_time is not None:
                ctrl.transition_start_time = min(
                    ctrl.transition_start_time, time.monotonic() - ctrl.transition_duration_s
                )
        time.sleep(0.01)

    assert ctrl.get_run(run["run_id"])["phase"] == "homing_end"
    assert ctrl.transition_duration_s >= 0.99  # 0.6 / 0.6 = 1.0 s
    assert math.isclose(ctrl.transition_to_js["gripper"], -0.8, abs_tol=1e-6)
    # Re-trigger during homing_end -> ARM_BUSY
    with pytest.raises(TriggerError) as ei2:
        ctrl.trigger_action("dance", "req-a64-busy-end")
    assert ei2.value.status_code == 409 and ei2.value.code == "ARM_BUSY"


def test_a65_web_playback_once_loop_queue_unchanged(tmp_path: Path):
    """A65: Web single/loop/queue playback do not insert auto-homing before or after."""
    lib = ActionLibrary(tmp_path)
    a1 = _make_keyed_action(lib, "网页1", key=None, duration=0.05, start_j1=0.5, peak_j1=0.5, end_j1=0.5)
    a2 = _make_keyed_action(lib, "网页2", key=None, duration=0.05, start_j1=0.3, peak_j1=0.3, end_j1=0.3)
    ctrl = Controller(_make_cfg(tmp_path, transition_time_s=0.04, queue_blend_time_s=0.04), lib)
    ctrl.probe_hardware_once()

    ctrl.slaves[0]._pose = _pose(0.4)
    ctrl.last_output_joint_states = _pose(0.4)

    # 1. Single once: starts directly with to_action, ends in standby at last pose (NOT zero)
    ctrl.start_playback(a1.id, mode="once")
    assert ctrl.transition_kind == "to_action"
    assert _step_until(ctrl, lambda: ctrl.mode == "standby", timeout_s=2.0)
    assert math.isclose(ctrl.slaves[0].get_measured_joint_states()["joint1"], 0.5, abs_tol=0.05)

    # 2. Queue: blends directly a1 -> a2 -> standby at a2 end (no homing)
    ctrl.start_playback_queue([a1.id, a2.id], mode="once")
    assert ctrl.transition_kind == "to_action"
    saw_a2 = False

    def q_done():
        nonlocal saw_a2
        if ctrl.play_queue_index == 1:
            saw_a2 = True
        return saw_a2 and ctrl.mode == "standby"

    assert _step_until(ctrl, q_done, timeout_s=3.0)
    assert math.isclose(ctrl.slaves[0].get_measured_joint_states()["joint1"], 0.3, abs_tol=0.05)

    # 3. Loop: stays away from home and loops directly
    ctrl.start_playback(a1.id, mode="loop")
    assert ctrl.transition_kind == "to_action"
    assert _step_until(ctrl, lambda: ctrl.playback_loop_count >= 2, timeout_s=3.0)
    assert ctrl.transition_kind != "to_home"
