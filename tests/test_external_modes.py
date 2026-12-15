"""Tests for declarative external mode plugins, safety handoff, and rename contract."""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app import build_app
from backend.config import Config
from backend.controller import ControllerError
from backend.external_modes import load_external_modes

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_cfg(tmp_path: Path, external_modes_file: Path | None = None) -> Config:
    return Config(
        master_port=None,
        slave_port=None,
        baudrate=921600,
        update_rate_hz=30,
        gripper_exist=True,
        mock=True,
        mock_slave=True,
        mock_master=True,
        hardware_probe_interval_s=0.1,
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
        ws_push_hz=10,
        external_modes_file=external_modes_file,
    )


def _wait_mode(client: TestClient, expected: str, timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        last = client.get("/api/state").json()
        if last.get("mode") == expected:
            return last
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for mode={expected}, last={last}")


class _WebhookStub:
    """In-process HTTP server simulating multiple external mode services."""

    def __init__(self) -> None:
        self.running_by_prefix: dict[str, bool] = {}
        self.fail_start: set[str] = set()
        self.fail_stop: set[str] = set()
        self.fail_status: set[str] = set()
        self.stick_running_after_stop: set[str] = set()
        self.custom_ui_url: dict[str, str] = {}
        self.calls: list[tuple[str, str, Any]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _prefix(self) -> str:
                parts = [p for p in self.path.split("/") if p]
                return parts[0] if parts else "default"

            def do_GET(self) -> None:  # noqa: N802
                prefix = self._prefix()
                stub.calls.append(("GET", self.path, None))
                if prefix in stub.fail_status:
                    self._send(503, {"error": "overloaded"})
                    return
                is_running = stub.running_by_prefix.get(prefix, False)
                ui_url = stub.custom_ui_url.get(
                    prefix,
                    f"http://127.0.0.1:{stub.port}/{prefix}/ui",
                )
                self._send(
                    200,
                    {
                        "running": is_running,
                        "detail": "active" if is_running else "stopped",
                        "ui_url": ui_url,
                    },
                )

            def do_POST(self) -> None:  # noqa: N802
                prefix = self._prefix()
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                stub.calls.append(("POST", self.path, body))
                if self.path.endswith("/start"):
                    if prefix in stub.fail_start:
                        self._send(500, {"error": "gpu unavailable"})
                        return
                    stub.running_by_prefix[prefix] = True
                    self._send(200, {"ok": True})
                elif self.path.endswith("/stop"):
                    if prefix in stub.fail_stop:
                        self._send(500, {"error": "stuck"})
                        return
                    if prefix not in stub.stick_running_after_stop:
                        stub.running_by_prefix[prefix] = False
                    self._send(200, {"ok": True})
                else:
                    self._send(404, {"error": "unknown"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "_WebhookStub":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_rename_metadata_and_example_config_valid(tmp_path: Path) -> None:
    app = build_app(_make_cfg(tmp_path, tmp_path / "missing.json"))
    assert app.title == "rebot-teleop-interact"

    specs = load_external_modes(REPO_ROOT / "deploy" / "external_modes.example.json")
    ids = [s.id for s in specs]
    assert "voice-grasp" in ids
    assert "hand-eye-calibration" in ids


def test_load_external_modes_validation(tmp_path: Path) -> None:
    assert load_external_modes(tmp_path / "missing.json") == []

    bad_id = tmp_path / "bad_id.json"
    bad_id.write_text(
        json.dumps(
            {
                "modes": [
                    {
                        "id": "../evil",
                        "kind": "webhook",
                        "start_url": "http://127.0.0.1:9000/start",
                        "stop_url": "http://127.0.0.1:9000/stop",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="external mode id"):
        load_external_modes(bad_id)

    bad_scheme = tmp_path / "bad_scheme.json"
    bad_scheme.write_text(
        json.dumps(
            {
                "modes": [
                    {
                        "id": "ssrf",
                        "kind": "webhook",
                        "start_url": "file:///etc/passwd",
                        "stop_url": "http://127.0.0.1:9000/stop",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="http\\(s\\) URL"):
        load_external_modes(bad_scheme)

    bad_kind = tmp_path / "bad_kind.json"
    bad_kind.write_text(json.dumps({"modes": [{"id": "x", "kind": "ssh"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported kind"):
        load_external_modes(bad_kind)

    dup = tmp_path / "dup.json"
    dup.write_text(
        json.dumps(
            {
                "modes": [
                    {
                        "id": "vg",
                        "kind": "webhook",
                        "start_url": "http://127.0.0.1:9000/start",
                        "stop_url": "http://127.0.0.1:9000/stop",
                    },
                    {
                        "id": "vg",
                        "kind": "webhook",
                        "start_url": "http://127.0.0.1:9000/start",
                        "stop_url": "http://127.0.0.1:9000/stop",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate"):
        load_external_modes(dup)

    bad_cmd = tmp_path / "bad_cmd.json"
    bad_cmd.write_text(
        json.dumps({"modes": [{"id": "c", "kind": "command", "start_cmd": "echo hi", "stop_cmd": ["true"]}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="non-empty list"):
        load_external_modes(bad_cmd)


def test_webhook_external_mode_handoff_lifecycle_and_ws_sync(tmp_path: Path) -> None:
    with _WebhookStub() as stub:
        ext_file = tmp_path / "external_modes.json"
        ext_file.write_text(
            json.dumps(
                {
                    "modes": [
                        {
                            "id": "voice-grasp",
                            "name": "语音视觉抓取",
                            "description": "GPU 语音抓取外挂",
                            "kind": "webhook",
                            "requires_release": True,
                            "start_url": f"{stub.base_url}/voice/start",
                            "stop_url": f"{stub.base_url}/voice/stop",
                            "status_url": f"{stub.base_url}/voice/status",
                            "stop_poll_timeout_s": 1.0,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        app = build_app(_make_cfg(tmp_path, ext_file))
        with TestClient(app) as client:
            _wait_mode(client, "standby")

            modes = client.get("/api/external-modes").json()
            assert len(modes) == 1
            assert modes[0]["id"] == "voice-grasp"
            assert modes[0]["active"] is False
            assert modes[0]["running"] is False

            # Start external mode -> releases arm, calls webhook start
            res = client.post("/api/external-modes/voice-grasp/start")
            assert res.status_code == 200
            body = res.json()
            assert body["snapshot"]["mode"] == "released"
            assert body["snapshot"]["active_external_mode_id"] == "voice-grasp"
            assert body["snapshot"]["active_external_mode_name"] == "语音视觉抓取"
            assert stub.running_by_prefix["voice"] is True

            # Idempotent re-start does not invoke webhook start twice
            start_posts_before = sum(1 for m, p, _ in stub.calls if m == "POST" and p == "/voice/start")
            idem = client.post("/api/external-modes/voice-grasp/start")
            assert idem.status_code == 200
            start_posts_after = sum(1 for m, p, _ in stub.calls if m == "POST" and p == "/voice/start")
            assert start_posts_after == start_posts_before

            # WS initial snapshot carries active external mode info
            with client.websocket_connect("/ws") as ws:
                ws_snap = ws.receive_json()
                assert ws_snap["mode"] == "released"
                assert ws_snap["active_external_mode_id"] == "voice-grasp"
                assert ws_snap["active_external_mode_name"] == "语音视觉抓取"

            # Blind manual hardware claim MUST be refused while external mode is running
            claim_blocked = client.post("/api/hardware/claim")
            assert claim_blocked.status_code == 409
            assert "语音视觉抓取" in claim_blocked.json()["detail"]

            # Reloading config while an external mode is active MUST be refused
            reload_blocked = client.post("/api/external-modes/reload")
            assert reload_blocked.status_code == 409

            # Stop external mode -> calls webhook stop, verifies stopped, reclaims hardware
            stop_res = client.post("/api/external-modes/voice-grasp/stop", json={"reclaim": True})
            assert stop_res.status_code == 200
            assert stub.running_by_prefix["voice"] is False
            snap = _wait_mode(client, "standby")
            assert snap["active_external_mode_id"] is None
            assert snap["slave_connected"] is True


def test_switching_between_two_external_modes_and_reclaim_false(tmp_path: Path) -> None:
    with _WebhookStub() as stub:
        ext_file = tmp_path / "external_modes.json"
        ext_file.write_text(
            json.dumps(
                {
                    "modes": [
                        {
                            "id": "voice-grasp",
                            "name": "语音抓取",
                            "kind": "webhook",
                            "start_url": f"{stub.base_url}/voice/start",
                            "stop_url": f"{stub.base_url}/voice/stop",
                            "status_url": f"{stub.base_url}/voice/status",
                        },
                        {
                            "id": "hand-eye-calib",
                            "name": "手眼标定",
                            "kind": "webhook",
                            "start_url": f"{stub.base_url}/calib/start",
                            "stop_url": f"{stub.base_url}/calib/stop",
                            "status_url": f"{stub.base_url}/calib/status",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        app = build_app(_make_cfg(tmp_path, ext_file))
        with TestClient(app) as client:
            _wait_mode(client, "standby")

            assert client.post("/api/external-modes/voice-grasp/start").status_code == 200
            # Starting second mode while first is running MUST fail with 409
            conflict = client.post("/api/external-modes/hand-eye-calib/start")
            assert conflict.status_code == 409
            assert stub.running_by_prefix.get("calib", False) is False

            # If first mode exited on its own, starting second mode clears stale state and succeeds
            stub.running_by_prefix["voice"] = False
            switched = client.post("/api/external-modes/hand-eye-calib/start")
            assert switched.status_code == 200
            assert switched.json()["snapshot"]["active_external_mode_id"] == "hand-eye-calib"
            assert stub.running_by_prefix["calib"] is True

            # Stopping with reclaim=False stops external mode but keeps arm released
            stop_no_reclaim = client.post(
                "/api/external-modes/hand-eye-calib/stop",
                json={"reclaim": False},
            )
            assert stop_no_reclaim.status_code == 200
            snap = stop_no_reclaim.json()["snapshot"]
            assert snap["mode"] == "released"
            assert snap["active_external_mode_id"] is None


def test_estop_and_release_failure_abort_before_invoking_external_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _WebhookStub() as stub:
        ext_file = tmp_path / "external_modes.json"
        ext_file.write_text(
            json.dumps(
                {
                    "modes": [
                        {
                            "id": "calib",
                            "name": "手眼标定",
                            "kind": "webhook",
                            "start_url": f"{stub.base_url}/calib/start",
                            "stop_url": f"{stub.base_url}/calib/stop",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        app = build_app(_make_cfg(tmp_path, ext_file))
        with TestClient(app) as client:
            _wait_mode(client, "standby")

            # 1) E-stop lockout blocks external mode start
            assert client.post("/api/pause").status_code == 200
            _wait_mode(client, "paused")
            res = client.post("/api/external-modes/calib/start")
            assert res.status_code == 409
            assert stub.calls == []

            # 2) Release hardware failure aborts before invoking external mode
            assert client.post("/api/resume").status_code == 200
            _wait_mode(client, "standby")
            # Inject release failure directly on controller
            from backend import controller as controller_mod

            def _boom(self) -> dict:
                raise ControllerError("home verification failed")

            monkeypatch.setattr(controller_mod.Controller, "release_hardware", _boom)
            res2 = client.post("/api/external-modes/calib/start")
            assert res2.status_code == 409
            assert "home verification failed" in res2.json()["detail"]
            assert stub.calls == []


def test_failed_start_stays_released_and_stuck_stop_refuses_reclaim(tmp_path: Path) -> None:
    with _WebhookStub() as stub:
        ext_file = tmp_path / "external_modes.json"
        ext_file.write_text(
            json.dumps(
                {
                    "modes": [
                        {
                            "id": "voice-grasp",
                            "name": "语音抓取",
                            "kind": "webhook",
                            "start_url": f"{stub.base_url}/voice/start",
                            "stop_url": f"{stub.base_url}/voice/stop",
                            "status_url": f"{stub.base_url}/voice/status",
                            "stop_poll_timeout_s": 0.6,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        app = build_app(_make_cfg(tmp_path, ext_file))
        with TestClient(app) as client:
            _wait_mode(client, "standby")

            # 1) External start fails -> arm stays safely in released (no blind reopen)
            stub.fail_start.add("voice")
            fail_res = client.post("/api/external-modes/voice-grasp/start")
            assert fail_res.status_code == 502
            snap = client.get("/api/state").json()
            assert snap["mode"] == "released"
            assert snap["active_external_mode_id"] is None

            # 2) Start succeeds, then stop hangs with running=True -> refuses reclaim
            stub.fail_start.clear()
            assert client.post("/api/external-modes/voice-grasp/start").status_code == 200
            stub.stick_running_after_stop.add("voice")
            stop_fail = client.post("/api/external-modes/voice-grasp/stop")
            assert stop_fail.status_code == 409
            assert client.get("/api/state").json()["mode"] == "released"

            # 3) External process exits on its own -> manual claim succeeds gracefully
            stub.running_by_prefix["voice"] = False
            claim_ok = client.post("/api/hardware/claim")
            assert claim_ok.status_code == 200
            snap_after = _wait_mode(client, "standby")
            assert snap_after["active_external_mode_id"] is None


def test_non_exclusive_mode_and_reload_and_error_codes(tmp_path: Path) -> None:
    with _WebhookStub() as stub:
        ext_file = tmp_path / "external_modes.json"
        ext_file.write_text(
            json.dumps(
                {
                    "modes": [
                        {
                            "id": "observer",
                            "name": "只读语音播报",
                            "kind": "webhook",
                            "requires_release": False,
                            "start_url": f"{stub.base_url}/obs/start",
                            "stop_url": f"{stub.base_url}/obs/stop",
                            "status_url": f"{stub.base_url}/obs/status",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        app = build_app(_make_cfg(tmp_path, ext_file))
        with TestClient(app) as client:
            _wait_mode(client, "standby")

            # Unknown mode / stop when idle
            assert client.post("/api/external-modes/nonexistent/start").status_code == 404
            assert client.post("/api/external-modes/nonexistent/stop").status_code == 404
            assert client.post("/api/external-modes/stop").status_code == 409

            # Non-exclusive mode keeps arm in standby without releasing hardware
            res = client.post("/api/external-modes/observer/start")
            assert res.status_code == 200
            assert res.json()["snapshot"]["mode"] == "standby"
            assert res.json()["snapshot"]["slave_connected"] is True

            assert client.post("/api/external-modes/observer/stop").status_code == 200
            assert client.get("/api/state").json()["mode"] == "standby"

            # Reloading bad JSON returns 400 and preserves previous valid config
            ext_file.write_text("{not valid json", encoding="utf-8")
            bad_reload = client.post("/api/external-modes/reload")
            assert bad_reload.status_code == 400
            assert [m["id"] for m in client.get("/api/external-modes?probe=false").json()] == ["observer"]

            # Reloading updated valid JSON picks up newly added mode
            ext_file.write_text(
                json.dumps(
                    {
                        "modes": [
                            {
                                "id": "voice-grasp",
                                "name": "语音抓取",
                                "kind": "webhook",
                                "start_url": f"{stub.base_url}/voice/start",
                                "stop_url": f"{stub.base_url}/voice/stop",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            ok_reload = client.post("/api/external-modes/reload")
            assert ok_reload.status_code == 200
            assert [m["id"] for m in ok_reload.json()] == ["voice-grasp"]


def test_command_driver_external_mode_lifecycle(tmp_path: Path) -> None:
    marker = tmp_path / "calib.running"
    ext_file = tmp_path / "external_modes.json"
    ext_file.write_text(
        json.dumps(
            {
                "modes": [
                    {
                        "id": "hand-eye-calibration",
                        "name": "手眼标定",
                        "kind": "command",
                        "requires_release": True,
                        "start_cmd": [
                            sys.executable,
                            "-c",
                            f"from pathlib import Path; Path({str(marker)!r}).write_text('1')",
                        ],
                        "stop_cmd": [
                            sys.executable,
                            "-c",
                            f"from pathlib import Path; Path({str(marker)!r}).unlink(missing_ok=True)",
                        ],
                        "status_cmd": [
                            sys.executable,
                            "-c",
                            f"import sys; from pathlib import Path; sys.exit(0 if Path({str(marker)!r}).exists() else 1)",
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    app = build_app(_make_cfg(tmp_path, ext_file))
    with TestClient(app) as client:
        _wait_mode(client, "standby")

        res = client.post("/api/external-modes/hand-eye-calibration/start")
        assert res.status_code == 200
        assert marker.exists()
        assert res.json()["snapshot"]["mode"] == "released"

        statuses = client.get("/api/external-modes").json()
        assert statuses[0]["active"] is True
        assert statuses[0]["running"] is True

        stop_res = client.post("/api/external-modes/stop")
        assert stop_res.status_code == 200
        assert not marker.exists()
        _wait_mode(client, "standby")


def test_concurrent_snapshots_do_not_deadlock_with_external_handoff(tmp_path: Path) -> None:
    with _WebhookStub() as stub:
        ext_file = tmp_path / "external_modes.json"
        ext_file.write_text(
            json.dumps(
                {
                    "modes": [
                        {
                            "id": "voice-grasp",
                            "name": "语音抓取",
                            "kind": "webhook",
                            "start_url": f"{stub.base_url}/voice/start",
                            "stop_url": f"{stub.base_url}/voice/stop",
                            "status_url": f"{stub.base_url}/voice/status",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        app = build_app(_make_cfg(tmp_path, ext_file))
        with TestClient(app) as client:
            _wait_mode(client, "standby")
            stop_flag = threading.Event()
            errors: list[Exception] = []

            def _reader() -> None:
                while not stop_flag.is_set():
                    try:
                        r = client.get("/api/state")
                        assert r.status_code == 200
                    except Exception as e:  # noqa: BLE001
                        errors.append(e)
                        return

            t = threading.Thread(target=_reader, daemon=True)
            t.start()
            try:
                for _ in range(3):
                    assert client.post("/api/external-modes/voice-grasp/start").status_code == 200
                    assert client.post("/api/external-modes/voice-grasp/stop").status_code == 200
                    _wait_mode(client, "standby")
            finally:
                stop_flag.set()
                t.join(timeout=3.0)
            assert errors == []


def test_stop_inactive_mode_does_not_reclaim_active_exclusive_mode(tmp_path: Path) -> None:
    """Regression test for dual-claim bypass when stopping an inactive mode B while A is active."""
    with _WebhookStub() as stub:
        ext_file = tmp_path / "external_modes.json"
        ext_file.write_text(
            json.dumps(
                {
                    "modes": [
                        {
                            "id": "voice-grasp",
                            "name": "语音抓取",
                            "kind": "webhook",
                            "start_url": f"{stub.base_url}/voice/start",
                            "stop_url": f"{stub.base_url}/voice/stop",
                            "status_url": f"{stub.base_url}/voice/status",
                        },
                        {
                            "id": "hand-eye-calib",
                            "name": "手眼标定",
                            "kind": "webhook",
                            "start_url": f"{stub.base_url}/calib/start",
                            "stop_url": f"{stub.base_url}/calib/stop",
                            "status_url": f"{stub.base_url}/calib/status",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        app = build_app(_make_cfg(tmp_path, ext_file))
        with TestClient(app) as client:
            _wait_mode(client, "standby")
            assert client.post("/api/external-modes/voice-grasp/start").status_code == 200

            # Stopping inactive mode B with reclaim=True MUST keep arm released and mode A active
            res = client.post("/api/external-modes/hand-eye-calib/stop", json={"reclaim": True})
            assert res.status_code == 200
            snap = res.json()["snapshot"]
            assert snap["mode"] == "released"
            assert snap["active_external_mode_id"] == "voice-grasp"
            assert snap["slave_connected"] is False


def test_status_probe_5xx_is_fail_closed_and_dynamic_ui_url_sanitized(tmp_path: Path) -> None:
    with _WebhookStub() as stub:
        stub.custom_ui_url["voice"] = "javascript:alert(1)"
        ext_file = tmp_path / "external_modes.json"
        ext_file.write_text(
            json.dumps(
                {
                    "modes": [
                        {
                            "id": "voice-grasp",
                            "name": "语音抓取",
                            "kind": "webhook",
                            "ui_url": "http://127.0.0.1:8080/safe",
                            "start_url": f"{stub.base_url}/voice/start",
                            "stop_url": f"{stub.base_url}/voice/stop",
                            "status_url": f"{stub.base_url}/voice/status",
                            "stop_poll_timeout_s": 0.6,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        app = build_app(_make_cfg(tmp_path, ext_file))
        with TestClient(app) as client:
            _wait_mode(client, "standby")

            # Unsafe dynamic javascript: ui_url MUST be ignored, falling back to config ui_url
            listed = client.get("/api/external-modes").json()
            assert listed[0]["ui_url"] == "http://127.0.0.1:8080/safe"

            assert client.post("/api/external-modes/voice-grasp/start").status_code == 200

            # Status probe 503 MUST fail-closed (never treat unreachable/5xx as confirmed stopped)
            stub.fail_status.add("voice")
            assert client.post("/api/hardware/claim").status_code == 409
            assert client.post("/api/external-modes/voice-grasp/stop").status_code == 409
            assert client.get("/api/state").json()["mode"] == "released"

            # Explicit force=True allows operator recovery after verifying external exited
            forced = client.post("/api/hardware/claim", json={"force": True})
            assert forced.status_code == 200
            _wait_mode(client, "standby")


def test_startup_reconciles_running_or_persisted_external_mode(tmp_path: Path) -> None:
    with _WebhookStub() as stub:
        ext_file = tmp_path / "external_modes.json"
        ext_file.write_text(
            json.dumps(
                {
                    "modes": [
                        {
                            "id": "voice-grasp",
                            "name": "语音抓取",
                            "kind": "webhook",
                            "start_url": f"{stub.base_url}/voice/start",
                            "stop_url": f"{stub.base_url}/voice/stop",
                            "status_url": f"{stub.base_url}/voice/status",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        # Case 1: External mode already running when server restarts -> boots directly in released
        stub.running_by_prefix["voice"] = True
        app1 = build_app(_make_cfg(tmp_path, ext_file))
        with TestClient(app1) as client1:
            time.sleep(0.25)
            snap = client1.get("/api/state").json()
            assert snap["mode"] == "released"
            assert snap["slave_connected"] is False
            assert snap["active_external_mode_id"] == "voice-grasp"

        # Case 2: Persisted marker exists + status endpoint unreachable -> fail-closed into released
        stub.fail_status.add("voice")
        app2 = build_app(_make_cfg(tmp_path, ext_file))
        with TestClient(app2) as client2:
            time.sleep(0.25)
            snap2 = client2.get("/api/state").json()
            assert snap2["mode"] == "released"
            assert snap2["slave_connected"] is False
            assert snap2["active_external_mode_id"] == "voice-grasp"

        # Case 3: Status explicitly reports running=False -> clears stale marker, boots into standby
        stub.fail_status.clear()
        stub.running_by_prefix["voice"] = False
        app3 = build_app(_make_cfg(tmp_path, ext_file))
        with TestClient(app3) as client3:
            snap3 = _wait_mode(client3, "standby")
            assert snap3["active_external_mode_id"] is None
            assert snap3["slave_connected"] is True


def test_command_driver_error_paths_and_flock_handoff(tmp_path: Path) -> None:
    lock_file = tmp_path / "arm.lock"
    ext_file = tmp_path / "external_modes.json"
    ext_file.write_text(
        json.dumps(
            {
                "modes": [
                    {
                        "id": "nonzero",
                        "name": "非零退出",
                        "kind": "command",
                        "start_cmd": [sys.executable, "-c", "import sys; sys.exit(2)"],
                        "stop_cmd": [sys.executable, "-c", "import sys; sys.exit(0)"],
                    },
                    {
                        "id": "timeout-cmd",
                        "name": "超时命令",
                        "kind": "command",
                        "timeout_s": 1.0,
                        "start_cmd": [sys.executable, "-c", "import time; time.sleep(2.5)"],
                        "stop_cmd": [sys.executable, "-c", "import sys; sys.exit(0)"],
                    },
                    {
                        "id": "missing-bin",
                        "name": "不存在的可执行文件",
                        "kind": "command",
                        "start_cmd": ["/nonexistent/rebot-binary-xyz"],
                        "stop_cmd": ["/nonexistent/rebot-binary-xyz"],
                    },
                    {
                        "id": "flock-holder",
                        "name": "验证锁释放",
                        "kind": "command",
                        "start_cmd": [
                            sys.executable,
                            "-c",
                            (
                                "import fcntl; "
                                f"f=open({str(lock_file)!r}, 'a+'); "
                                "fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB); "
                                "fcntl.flock(f.fileno(), fcntl.LOCK_UN)"
                            ),
                        ],
                        "stop_cmd": [sys.executable, "-c", "import sys; sys.exit(0)"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    cfg = _make_cfg(tmp_path, ext_file)
    cfg.mode_lock_path = str(lock_file)
    app = build_app(cfg)
    with TestClient(app) as client:
        _wait_mode(client, "standby")

        # Non-zero exit -> 502, stays released
        assert client.post("/api/external-modes/nonzero/start").status_code == 502
        assert client.get("/api/state").json()["mode"] == "released"

        # Timeout -> 504
        assert client.post("/api/external-modes/timeout-cmd/start").status_code == 504

        # Missing binary OSError -> 502
        assert client.post("/api/external-modes/missing-bin/start").status_code == 502

        # Recover to standby so flock is re-acquired, then verify external start sees flock released
        assert client.post("/api/hardware/claim").status_code == 200
        _wait_mode(client, "standby")
        assert client.post("/api/external-modes/flock-holder/start").status_code == 200
        assert client.post("/api/external-modes/flock-holder/stop").status_code == 200
        _wait_mode(client, "standby")


def test_boot_load_error_surfaced_in_health(tmp_path: Path) -> None:
    bad_file = tmp_path / "external_modes.json"
    bad_file.write_text("{broken json", encoding="utf-8")
    app = build_app(_make_cfg(tmp_path, bad_file))
    with TestClient(app) as client:
        _wait_mode(client, "standby")
        health = client.get("/api/health").json()
        assert health["external_modes_load_error"] is not None

