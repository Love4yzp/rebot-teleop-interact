"""Full-stack browser E2E tests (Playwright + real FastAPI/WS + built React SPA).

Run with:
    cd frontend && npm run build
    uv run --group e2e pytest -v -m e2e tests/test_e2e_browser.py

Uses the system Chromium executable when available (override with
``E2E_CHROMIUM_PATH``) so no 300 MB browser download is required on Linux hosts
that already ship Chromium.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pytest
import uvicorn

from backend.app import build_app
from backend.config import Config
from backend.storage import ActionLibrary
from tests.test_external_modes import _WebhookStub

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIST = REPO_ROOT / "frontend" / "dist" / "index.html"

pytestmark = pytest.mark.e2e


def _find_chromium() -> str | None:
    env_path = os.environ.get("E2E_CHROMIUM_PATH")
    if env_path:
        return env_path
    for candidate in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_action(recordings_dir: Path, name: str, duration_s: float = 0.6) -> str:
    lib = ActionLibrary(recordings_dir)
    steps = max(3, int(duration_s * 15))
    frames = []
    for i in range(steps + 1):
        t = round(duration_s * i / steps, 4)
        j1 = round(0.15 * (i / steps), 4)
        frames.append(
            {
                "t": t,
                "joint_states": {
                    "joint1": j1,
                    "joint2": 0.0,
                    "joint3": 0.0,
                    "joint4": 0.0,
                    "joint5": 0.0,
                    "joint6": 0.0,
                    "gripper": 0.0,
                },
            }
        )
    action = lib.create(frames=frames, name=name)
    return action.id


def _make_e2e_cfg(tmp_path: Path, external_modes_file: Path | None = None, **overrides) -> Config:
    base = dict(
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
        return_time_s=0.15,
        transition_time_s=0.15,
        follow_transition_time_s=0.15,
        queue_blend_time_s=0.15,
        loop_blend_time_s=0.15,
        end_hold_time_s=0.05,
        home_disable_time_s=0.15,
        record_filter_alpha=0.35,
        min_record_interval_s=0.01,
        min_joint_change_rad=0.003,
        safety_default_enabled=True,
        max_joint_vel_rad_s=4.0,
        transition_max_vel_rad_s=1.2,
        spike_threshold_rad=1.5,
        recover_blend_time_s=0.15,
        auto_play_action=None,
        auto_play_delay_s=0.1,
        ws_push_hz=15,
        external_modes_file=external_modes_file,
    )
    base.update(overrides)
    return Config(**base)


@contextmanager
def _live_server(cfg: Config) -> Iterator[str]:
    if not FRONTEND_DIST.exists():
        pytest.skip("frontend/dist not built; run `cd frontend && npm run build` first")

    port = _free_port()
    app = build_app(cfg)
    uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(uv_cfg)
    thread = threading.Thread(target=server.run, daemon=True, name="e2e-uvicorn")
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 8.0
    ready = False
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=0.5) as resp:
                if resp.status == 200:
                    ready = True
                    break
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    if not ready:
        server.should_exit = True
        thread.join(timeout=3.0)
        raise RuntimeError(f"Live test server did not become ready on {base_url}")

    try:
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.fixture(scope="module")
def browser():
    playwright_sync = pytest.importorskip("playwright.sync_api")
    exe = _find_chromium()
    launch_kwargs = {"headless": True}
    if exe:
        launch_kwargs["executable_path"] = exe
    with playwright_sync.sync_playwright() as p:
        b = p.chromium.launch(**launch_kwargs)
        try:
            yield b
        finally:
            b.close()


def _open_page(browser, base_url: str):
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    page_errors: list[str] = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.goto(base_url, wait_until="networkidle")
    return context, page, page_errors


def test_e2e_standby_online_and_action_playback(browser, tmp_path: Path) -> None:
    cfg = _make_e2e_cfg(tmp_path)
    _seed_action(cfg.recordings_dir, "打招呼", duration_s=0.45)

    with _live_server(cfg) as base_url:
        ctx, page, page_errors = _open_page(browser, base_url)
        try:
            assert page.title() == "rebot-teleop-interact"
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
            page.get_by_text("打招呼", exact=True).wait_for(timeout=5000)

            row = page.locator(".rec-row", has_text="打招呼")
            row.get_by_role("button", name="执行", exact=True).click()

            # Active playback stage appears, then smoothly returns to standby
            page.locator(".mode-indicator__title", has_text="执行中").wait_for(timeout=5000)
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=6000)
            assert page_errors == []
        finally:
            ctx.close()


def test_e2e_estop_hotkey_and_resume(browser, tmp_path: Path) -> None:
    cfg = _make_e2e_cfg(tmp_path)
    _seed_action(cfg.recordings_dir, "巡展循环", duration_s=4.0)

    with _live_server(cfg) as base_url:
        ctx, page, page_errors = _open_page(browser, base_url)
        try:
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
            row = page.locator(".rec-row", has_text="巡展循环")
            row.get_by_role("button", name="循环", exact=True).click()
            page.locator(".mode-indicator__title", has_text="执行中").wait_for(timeout=5000)

            # Global Esc emergency stop locks arm in paused
            page.keyboard.press("Escape")
            page.get_by_text("急停已锁定", exact=True).wait_for(timeout=5000)

            # Explicit resume unlocks back to standby
            page.locator(".paused-stage__resume").click()
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
            assert page_errors == []
        finally:
            ctx.close()


def test_e2e_external_mode_handoff_and_stop_reclaim(browser, tmp_path: Path) -> None:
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
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        cfg = _make_e2e_cfg(tmp_path, ext_file)
        with _live_server(cfg) as base_url:
            ctx, page, page_errors = _open_page(browser, base_url)
            try:
                page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
                page.get_by_text("外挂扩展模式", exact=True).wait_for(timeout=5000)

                card = page.locator(".ext-mode-card", has_text="语音视觉抓取")
                card.get_by_role("button", name="切换").click()
                page.get_by_role("alertdialog").get_by_role("button", name="确认切换").click()

                page.get_by_text("外挂模式运行中：语音视觉抓取").wait_for(timeout=6000)
                page.get_by_text("外挂模式运行中 · 语音视觉抓取").wait_for(timeout=5000)
                ext_link = page.get_by_role("link", name="打开外挂界面")
                assert ext_link.get_attribute("href") == f"{stub.base_url}/voice/ui"
                assert stub.running_by_prefix["voice"] is True

                page.get_by_role("button", name="停止外挂并收回机械臂").click()
                page.get_by_text("待机就绪", exact=True).wait_for(timeout=6000)
                assert stub.running_by_prefix["voice"] is False
                assert page_errors == []
            finally:
                ctx.close()


def test_e2e_multi_tab_ws_sync(browser, tmp_path: Path) -> None:
    with _WebhookStub() as stub:
        ext_file = tmp_path / "external_modes.json"
        ext_file.write_text(
            json.dumps(
                {
                    "modes": [
                        {
                            "id": "voice-grasp",
                            "name": "语音视觉抓取",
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
        cfg = _make_e2e_cfg(tmp_path, ext_file)
        with _live_server(cfg) as base_url:
            ctx_a, page_a, err_a = _open_page(browser, base_url)
            ctx_b, page_b, err_b = _open_page(browser, base_url)
            try:
                page_a.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
                page_b.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)

                # Tab A switches into external mode -> Tab B syncs automatically via /ws
                page_a.locator(".ext-mode-card", has_text="语音视觉抓取").get_by_role(
                    "button", name="切换"
                ).click()
                page_a.get_by_role("alertdialog").get_by_role("button", name="确认切换").click()
                page_b.get_by_text("外挂模式运行中：语音视觉抓取").wait_for(timeout=6000)

                # Tab B stops external mode -> Tab A returns to standby automatically via /ws
                page_b.get_by_role("button", name="停止外挂并收回机械臂").click()
                page_a.get_by_text("待机就绪", exact=True).wait_for(timeout=6000)
                assert err_a == []
                assert err_b == []
            finally:
                ctx_a.close()
                ctx_b.close()


def test_e2e_external_mode_503_fail_closed_and_force_reclaim(browser, tmp_path: Path) -> None:
    with _WebhookStub() as stub:
        ext_file = tmp_path / "external_modes.json"
        ext_file.write_text(
            json.dumps(
                {
                    "modes": [
                        {
                            "id": "voice-grasp",
                            "name": "语音视觉抓取",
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
        cfg = _make_e2e_cfg(tmp_path, ext_file)
        with _live_server(cfg) as base_url:
            ctx, page, page_errors = _open_page(browser, base_url)
            try:
                page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)

                page.locator(".ext-mode-card", has_text="语音视觉抓取").get_by_role(
                    "button", name="切换"
                ).click()
                page.get_by_role("alertdialog").get_by_role("button", name="确认切换").click()
                page.get_by_text("外挂模式运行中：语音视觉抓取").wait_for(timeout=6000)

                # External status endpoint returns 503 -> normal stop fails closed & stays released
                stub.fail_status.add("voice")
                page.get_by_role("button", name="停止外挂并收回机械臂").click()
                page.locator(".toast", has_text="停止失败").wait_for(timeout=5000)
                page.get_by_text("外挂模式运行中：语音视觉抓取").wait_for(timeout=3000)

                # Operator confirms external is dead and uses explicit force reclaim
                page.get_by_role("button", name="强制收回串口").click()
                page.get_by_role("alertdialog").get_by_role("button", name="确认强制收回").click()
                page.get_by_text("待机就绪", exact=True).wait_for(timeout=6000)
                assert page_errors == []
            finally:
                ctx.close()


def test_e2e_device_drawer_safety_confirm_and_unit_toggle(browser, tmp_path: Path) -> None:
    cfg = _make_e2e_cfg(tmp_path)
    _seed_action(cfg.recordings_dir, "挥手", duration_s=0.5)

    with _live_server(cfg) as base_url:
        ctx, page, page_errors = _open_page(browser, base_url)
        try:
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)

            # Joint panel defaults to degrees and toggles cleanly to radians
            page.locator(".joint-bar__value", has_text="°").first.wait_for(timeout=3000)
            page.get_by_role("button", name="rad", exact=True).click()
            assert "°" not in page.locator(".joint-bar__value").first.inner_text()

            # Open Device Drawer via header button; disabling safety requires in-app confirmation
            page.get_by_role("button", name="设备与设置").click()
            drawer = page.get_by_role("dialog", name="设备控制与设置")
            drawer.wait_for(timeout=3000)

            drawer.get_by_role("button", name="关闭限速与跳变急停...").click()
            modal = page.get_by_role("alertdialog")
            modal.wait_for(timeout=3000)
            modal.get_by_role("button", name="保持开启").click()
            page.locator(".foot-bar__safety-badge", has_text="安全保护开启").wait_for(timeout=3000)

            drawer.get_by_role("button", name="关闭限速与跳变急停...").click()
            page.get_by_role("alertdialog").get_by_role("button", name="确认关闭保护").click()
            page.locator(".foot-bar__safety-badge", has_text="限速保护已关").wait_for(timeout=3000)

            drawer.get_by_role("button", name="重新开启全部安全保护").click()
            page.locator(".foot-bar__safety-badge", has_text="安全保护开启").wait_for(timeout=3000)
            assert page_errors == []
        finally:
            ctx.close()


def test_e2e_queue_chips_stepper_and_post_record_review(browser, tmp_path: Path) -> None:
    cfg = _make_e2e_cfg(tmp_path)
    _seed_action(cfg.recordings_dir, "招手", duration_s=0.35)
    _seed_action(cfg.recordings_dir, "点头", duration_s=0.35)

    with _live_server(cfg) as base_url:
        ctx, page, page_errors = _open_page(browser, base_url)
        try:
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)

            # Check both actions and verify visual queue chips appear
            page.locator(".rec-row", has_text="招手").locator(".rec-row__check").click()
            page.locator(".rec-row", has_text="点头").locator(".rec-row__check").click()
            qbar = page.locator(".queue-bar")
            qbar.get_by_text("招手").wait_for(timeout=3000)
            qbar.get_by_text("点头").wait_for(timeout=3000)

            # Start looped queue playback -> stepper and loop badge appear, Space stops it
            qbar.get_by_role("button", name="串联循环").click()
            page.locator(".queue-stepper").wait_for(timeout=5000)
            page.locator(".loop-badge", has_text="第 1 圈").wait_for(timeout=5000)
            page.keyboard.press("Space")
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)

            # Record via R hotkey, stop via Space -> post-record review banner appears
            page.keyboard.press("r")
            page.locator(".mode-indicator__title", has_text="录制中").wait_for(timeout=5000)
            time.sleep(0.25)
            page.keyboard.press("Space")
            review = page.locator(".review-banner")
            review.wait_for(timeout=5000)
            review.get_by_role("button", name="丢弃重录").click()
            review.wait_for(state="detached", timeout=5000)
            assert page_errors == []
        finally:
            ctx.close()


def test_e2e_a52_token_mode_login_snapshot_and_playback(browser, tmp_path: Path) -> None:
    """A52: In token mode, login via UI cookie flow, receive WS snapshot, and play action."""
    admin_tok = "e2e-admin-secret-123"
    trigger_tok = "e2e-trigger-secret-456"
    cfg = _make_e2e_cfg(
        tmp_path,
        admin_token=admin_tok,
        trigger_token=trigger_tok,
        require_auth=True,
    )
    _seed_action(cfg.recordings_dir, "展厅跳舞", duration_s=0.45)

    with _live_server(cfg) as base_url:
        ctx, page, page_errors = _open_page(browser, base_url)
        try:
            page.get_by_text("需要管理员登录", exact=True).wait_for(timeout=5000)

            # Wrong token rejected inline
            page.get_by_label("管理员令牌").fill("wrong-token")
            page.get_by_role("button", name="登录", exact=True).click()
            page.get_by_role("alert").wait_for(timeout=5000)

            # Valid admin token logs in, receives WS snapshot, and plays action
            page.get_by_label("管理员令牌").fill(admin_tok)
            page.get_by_role("button", name="登录", exact=True).click()
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
            page.get_by_text("展厅跳舞", exact=True).wait_for(timeout=5000)

            row = page.locator(".rec-row", has_text="展厅跳舞")
            row.get_by_role("button", name="执行", exact=True).click()
            page.locator(".mode-indicator__title", has_text="执行中").wait_for(timeout=5000)
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=6000)
            assert page_errors == []
        finally:
            ctx.close()
