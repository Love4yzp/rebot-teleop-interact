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
import re
import shutil
import socket
import threading
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator
from urllib.parse import urlparse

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


_NETWORK_ERROR_RE = re.compile(
    r"Failed to load resource: the server responded with a status of (\d{3})"
)


@dataclass
class _ExpectedHttpRule:
    path_substr: str
    statuses: set[int]
    matched: int = 0

    def matches(self, url: str, status: int) -> bool:
        if status not in self.statuses:
            return False
        parsed_path = urlparse(url).path if url else ""
        return self.path_substr in url or self.path_substr in parsed_path


@dataclass
class PageDiagnostics:
    page_errors: list[str] = field(default_factory=list)
    console_errors: list[str] = field(default_factory=list)
    unexpected_5xx: list[str] = field(default_factory=list)
    _active_rules: list[_ExpectedHttpRule] = field(default_factory=list)
    _approved_responses: list[tuple[str, int]] = field(default_factory=list)

    @contextmanager
    def expect_http_error(self, path_substr: str, *statuses: int) -> Iterator[None]:
        """Explicitly whitelist expected HTTP error responses (and their browser network log)
        within a narrow negative-path scope."""
        if not statuses:
            raise ValueError("expect_http_error requires at least one HTTP status code")
        rule = _ExpectedHttpRule(path_substr=path_substr, statuses=set(statuses))
        self._active_rules.append(rule)
        ok = False
        try:
            yield
            ok = True
        finally:
            self._active_rules.remove(rule)
        if ok and rule.matched == 0:
            raise AssertionError(
                f"Expected HTTP error matching path={path_substr!r} statuses={sorted(rule.statuses)} "
                "did not occur within expect_http_error scope"
            )

    def _is_expected_http(self, url: str, status: int, *, record_response: bool) -> bool:
        for rule in self._active_rules:
            if rule.matches(url, status):
                if record_response:
                    rule.matched += 1
                    self._approved_responses.append((url, status))
                return True
        return False

    def on_response(self, response) -> None:
        status = int(response.status)
        url = str(response.url)
        if status >= 400:
            if self._is_expected_http(url, status, record_response=True):
                return
            if status >= 500:
                method = getattr(response.request, "method", "?")
                self.unexpected_5xx.append(f"{status} {method} {url}")

    def on_console(self, msg) -> None:
        if msg.type != "error":
            return
        text = str(msg.text)
        m = _NETWORK_ERROR_RE.search(text)
        if m:
            status = int(m.group(1))
            loc = msg.location or {}
            url = str(loc.get("url") or "")
            # Pre-existing asset gap: frontend/index.html has no favicon, so Chromium requests
            # /favicon.ico and receives 404. Only that exact path+status is ignored; all other
            # 4xx/5xx resource errors still fail the test.
            if status == 404 and url and urlparse(url).path == "/favicon.ico":
                return
            if url and (
                (url, status) in self._approved_responses
                or self._is_expected_http(url, status, record_response=False)
            ):
                return
        loc = msg.location or {}
        url = str(loc.get("url") or "")
        self.console_errors.append(f"{text} ({url})" if url else text)

    def assert_clean(self) -> None:
        assert self.page_errors == [], f"Unexpected pageerror(s): {self.page_errors}"
        assert self.console_errors == [], f"Unexpected console error(s): {self.console_errors}"
        assert self.unexpected_5xx == [], f"Unexpected 5xx response(s): {self.unexpected_5xx}"


@contextmanager
def _open_page(browser, base_url: str):
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    diag = PageDiagnostics()
    page.on("pageerror", lambda err: diag.page_errors.append(str(err)))
    page.on("console", diag.on_console)
    page.on("response", diag.on_response)
    try:
        page.goto(base_url, wait_until="networkidle")
        yield page, diag
        diag.assert_clean()
    finally:
        context.close()


def test_e2e_standby_online_and_action_playback(browser, tmp_path: Path) -> None:
    cfg = _make_e2e_cfg(tmp_path)
    _seed_action(cfg.recordings_dir, "打招呼", duration_s=0.45)

    with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, _diag):
        assert page.title() == "rebot-teleop-interact"
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
        page.get_by_text("打招呼", exact=True).wait_for(timeout=5000)

        row = page.get_by_test_id("action-row").filter(has_text="打招呼")
        row.get_by_role("button", name="执行", exact=True).click()

        # Active playback stage appears, then smoothly returns to standby
        page.get_by_test_id("mode-title").filter(has_text="执行中").wait_for(timeout=5000)
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=6000)


def test_e2e_estop_hotkey_and_resume(browser, tmp_path: Path) -> None:
    cfg = _make_e2e_cfg(tmp_path)
    _seed_action(cfg.recordings_dir, "巡展循环", duration_s=4.0)

    with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, _diag):
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
        row = page.get_by_test_id("action-row").filter(has_text="巡展循环")
        row.get_by_role("button", name="循环", exact=True).click()
        page.get_by_test_id("mode-title").filter(has_text="执行中").wait_for(timeout=5000)

        # Global Esc emergency stop locks arm in paused
        page.keyboard.press("Escape")
        page.get_by_text("急停已锁定", exact=True).wait_for(timeout=5000)

        # Explicit resume unlocks back to standby
        page.get_by_test_id("resume-btn").click()
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)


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
        with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, _diag):
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
            page.get_by_text("外挂扩展模式", exact=True).wait_for(timeout=5000)

            card = page.get_by_test_id("ext-mode-card").filter(has_text="语音视觉抓取")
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
        with (
            _live_server(cfg) as base_url,
            _open_page(browser, base_url) as (page_a, _diag_a),
            _open_page(browser, base_url) as (page_b, _diag_b),
        ):
            page_a.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
            page_b.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)

            # Tab A switches into external mode -> Tab B syncs automatically via /ws
            page_a.get_by_test_id("ext-mode-card").filter(has_text="语音视觉抓取").get_by_role(
                "button", name="切换"
            ).click()
            page_a.get_by_role("alertdialog").get_by_role("button", name="确认切换").click()
            page_b.get_by_text("外挂模式运行中：语音视觉抓取").wait_for(timeout=6000)

            # Tab B stops external mode -> Tab A returns to standby automatically via /ws
            page_b.get_by_role("button", name="停止外挂并收回机械臂").click()
            page_a.get_by_text("待机就绪", exact=True).wait_for(timeout=6000)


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
        with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, diag):
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)

            page.get_by_test_id("ext-mode-card").filter(has_text="语音视觉抓取").get_by_role(
                "button", name="切换"
            ).click()
            page.get_by_role("alertdialog").get_by_role("button", name="确认切换").click()
            page.get_by_text("外挂模式运行中：语音视觉抓取").wait_for(timeout=6000)

            # External status endpoint returns 503 -> backend returns 409 fail-closed & stays released
            stub.fail_status.add("voice")
            with diag.expect_http_error("/api/external-modes/voice-grasp/stop", 409):
                page.get_by_role("button", name="停止外挂并收回机械臂").click()
                page.get_by_test_id("toast").filter(has_text="停止失败").wait_for(timeout=5000)
            page.get_by_text("外挂模式运行中：语音视觉抓取").wait_for(timeout=3000)

            # Operator confirms external is dead and uses explicit force reclaim
            page.get_by_role("button", name="强制收回串口").click()
            page.get_by_role("alertdialog").get_by_role("button", name="确认强制收回").click()
            page.get_by_text("待机就绪", exact=True).wait_for(timeout=6000)


def test_e2e_device_drawer_safety_confirm_and_unit_toggle(browser, tmp_path: Path) -> None:
    cfg = _make_e2e_cfg(tmp_path)
    _seed_action(cfg.recordings_dir, "挥手", duration_s=0.5)

    with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, _diag):
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)

        # Joint panel defaults to degrees and toggles cleanly to radians
        page.get_by_test_id("joint-value").filter(has_text="°").first.wait_for(timeout=3000)
        page.get_by_role("button", name="rad", exact=True).click()
        assert "°" not in page.get_by_test_id("joint-value").first.inner_text()

        # Open Device Drawer via header button; disabling safety requires in-app confirmation
        page.get_by_role("button", name="设备与设置").click()
        drawer = page.get_by_role("dialog", name="设备控制与设置")
        drawer.wait_for(timeout=3000)

        drawer.get_by_role("button", name="关闭限速与跳变急停...").click()
        modal = page.get_by_role("alertdialog")
        modal.wait_for(timeout=3000)
        modal.get_by_role("button", name="保持开启").click()
        page.get_by_test_id("safety-badge").filter(has_text="安全保护开启").wait_for(timeout=3000)

        drawer.get_by_role("button", name="关闭限速与跳变急停...").click()
        page.get_by_role("alertdialog").get_by_role("button", name="确认关闭保护").click()
        page.get_by_test_id("safety-badge").filter(has_text="限速保护已关").wait_for(timeout=3000)

        drawer.get_by_role("button", name="重新开启全部安全保护").click()
        page.get_by_test_id("safety-badge").filter(has_text="安全保护开启").wait_for(timeout=3000)


def test_e2e_queue_chips_stepper_and_post_record_review(browser, tmp_path: Path) -> None:
    cfg = _make_e2e_cfg(tmp_path)
    _seed_action(cfg.recordings_dir, "招手", duration_s=0.35)
    _seed_action(cfg.recordings_dir, "点头", duration_s=0.35)

    with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, _diag):
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)

        # Check both actions and verify visual queue chips appear
        page.get_by_test_id("action-row").filter(has_text="招手").get_by_test_id(
            "action-checkbox"
        ).click()
        page.get_by_test_id("action-row").filter(has_text="点头").get_by_test_id(
            "action-checkbox"
        ).click()
        qbar = page.get_by_test_id("queue-bar")
        qbar.get_by_text("招手").wait_for(timeout=3000)
        qbar.get_by_text("点头").wait_for(timeout=3000)

        # Start looped queue playback -> stepper and loop badge appear, Space stops it
        qbar.get_by_role("button", name="串联循环").click()
        page.get_by_test_id("queue-stepper").wait_for(timeout=5000)
        page.get_by_test_id("loop-badge").filter(has_text="第 1 圈").wait_for(timeout=5000)
        page.keyboard.press("Space")
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)

        # Record via R hotkey, stop via Space -> post-record review banner appears
        page.keyboard.press("r")
        page.get_by_test_id("mode-title").filter(has_text="录制中").wait_for(timeout=5000)
        time.sleep(0.25)
        page.keyboard.press("Space")
        review = page.get_by_test_id("review-banner")
        review.wait_for(timeout=5000)
        review.get_by_role("button", name="丢弃重录").click()
        review.wait_for(state="detached", timeout=5000)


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

    with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, diag):
        page.get_by_text("需要管理员登录", exact=True).wait_for(timeout=5000)

        # Wrong token rejected inline
        page.get_by_label("管理员令牌").fill("wrong-token")
        with diag.expect_http_error("/api/auth/login", 401):
            page.get_by_role("button", name="登录", exact=True).click()
            page.get_by_role("alert").wait_for(timeout=5000)

        # Valid admin token logs in, receives WS snapshot, and plays action
        page.get_by_label("管理员令牌").fill(admin_tok)
        page.get_by_role("button", name="登录", exact=True).click()
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
        page.get_by_text("展厅跳舞", exact=True).wait_for(timeout=5000)

        row = page.get_by_test_id("action-row").filter(has_text="展厅跳舞")
        row.get_by_role("button", name="执行", exact=True).click()
        page.get_by_test_id("mode-title").filter(has_text="执行中").wait_for(timeout=5000)
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=6000)


def _actions_by_id(base_url: str) -> dict[str, dict]:
    with urllib.request.urlopen(f"{base_url}/api/actions", timeout=3) as resp:
        return {item["id"]: item for item in json.load(resp)}


def _wait_action_state(base_url: str, action_id: str, predicate, timeout_s: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last: dict | None = None
    while time.monotonic() < deadline:
        last = _actions_by_id(base_url).get(action_id)
        if last is not None and predicate(last):
            return last
        time.sleep(0.05)
    raise AssertionError(f"action {action_id} did not reach expected state; last={last!r}")


def test_e2e_action_invocation_key_takeover_and_phrase_conflict(browser, tmp_path: Path) -> None:
    """Contract v1.6: edit key/phrases/objects/start, confirm take_over on key conflict, show phrase conflict."""
    from playwright.sync_api import expect

    cfg = _make_e2e_cfg(tmp_path)
    old_id = _seed_action(cfg.recordings_dir, "旧舞蹈", duration_s=0.35)
    new_id = _seed_action(cfg.recordings_dir, "新舞蹈", duration_s=0.35)
    lib = ActionLibrary(cfg.recordings_dir)
    lib.update(
        old_id,
        key="dance",
        invocation={"phrases": ["跳个舞"], "objects": [], "start": "好，看我跳。"},
    )

    with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, diag):
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
        row_new = page.get_by_test_id("action-row").filter(has_text="新舞蹈")
        row_new.wait_for(timeout=5000)
        row_old = page.get_by_test_id("action-row").filter(has_text="旧舞蹈")
        row_old.wait_for(timeout=5000)

        # Re-record flow: same key AND same phrase prompts for take_over, then
        # succeeds and clears both key and invocation on the old action.
        panel = page.get_by_test_id("trigger-panel")
        row_new.get_by_test_id("action-more-btn").click()
        row_new.get_by_role("menuitem", name="设置触发 Key").click()
        panel.get_by_label("触发 Key").fill("dance")
        panel.get_by_label("触发 Key").press("Enter")
        phrases_input = panel.get_by_label("口令")
        phrases_input.fill("跳个舞")
        phrases_input.press("Enter")
        phrases_input.fill("Say Hi")
        phrases_input.press("Enter")
        # Space must NOT split "Say Hi" into two pills
        panel.get_by_test_id("pill-phrase").get_by_test_id("pill-text").filter(
            has_text="Say Hi"
        ).wait_for(timeout=3000)
        # Double-click inline edit "Say Hi" -> "跳舞" and commit via Enter
        panel.get_by_test_id("pill-phrase").filter(has_text="Say Hi").dblclick()
        inline_edit = panel.get_by_test_id("pill-editor-input")
        inline_edit.wait_for(timeout=3000)
        inline_edit.fill("跳舞")
        inline_edit.press("Enter")
        panel.get_by_test_id("pill-phrase").get_by_test_id("pill-text").filter(
            has_text="跳舞"
        ).wait_for(timeout=3000)

        panel.get_by_test_id("trigger-advanced-summary").click()
        panel.get_by_label("对象词").fill("机器人")
        panel.get_by_label("对象词").press("Enter")
        panel.get_by_label("开场白").fill("看我表演")

        with diag.expect_http_error(f"/api/actions/{new_id}", 409):
            panel.get_by_role("button", name="保存", exact=True).click()
            dialog = page.get_by_role("alertdialog")
            dialog.wait_for(timeout=5000)
        dialog_text = dialog.inner_text()
        assert "旧舞蹈" in dialog_text
        assert "口令与开场白" in dialog_text and "清除" in dialog_text
        dialog.get_by_role("button", name="确认接管").click()

        row_new.get_by_test_id("action-key-badge").filter(has_text="dance").wait_for(timeout=5000)
        new_meta = _wait_action_state(
            base_url, new_id, lambda a: a["key"] == "dance" and a.get("invocation") is not None
        )
        old_meta = _actions_by_id(base_url)[old_id]
        assert new_meta["invocation"] == {
            "phrases": ["跳个舞", "跳舞"],
            "objects": ["机器人"],
            "start": "看我表演",
        }
        assert old_meta["key"] is None and old_meta["invocation"] is None

        # Edit key + multiple phrases + objects + start on the old action
        row_old.get_by_test_id("action-more-btn").click()
        row_old.get_by_role("menuitem", name="设置触发 Key").click()
        panel.get_by_label("触发 Key").fill("lift")
        panel.get_by_label("触发 Key").press("Enter")
        phrases_input = panel.get_by_label("口令")
        phrases_input.fill("举起来")
        phrases_input.press("Enter")
        phrases_input.fill("抬起来")
        phrases_input.press("Enter")
        # Test 2-stage Backspace arm -> Esc disarm (must keep both pills intact)
        phrases_input.press("Backspace")
        armed_pill = panel.get_by_test_id("pill-phrase").filter(has_text="抬起来")
        expect(armed_pill).to_have_attribute("data-armed", "true", timeout=3000)
        phrases_input.press("Escape")
        expect(panel.get_by_test_id("pill-phrase").nth(0)).to_have_attribute("data-armed", "false")
        expect(panel.get_by_test_id("pill-phrase").nth(1)).to_have_attribute("data-armed", "false")
        assert panel.get_by_test_id("pill-phrase").count() == 2

        panel.get_by_test_id("trigger-advanced-summary").click()
        panel.get_by_label("对象词").fill("机器人")
        panel.get_by_label("对象词").press("Enter")
        panel.get_by_label("开场白").fill("看我的")
        panel.get_by_role("button", name="保存", exact=True).click()

        row_old.get_by_test_id("action-key-badge").filter(has_text="lift").wait_for(timeout=5000)
        old_edited = _wait_action_state(
            base_url,
            old_id,
            lambda a: a["key"] == "lift" and a.get("invocation") is not None,
        )
        assert old_edited["invocation"] == {
            "phrases": ["举起来", "抬起来"],
            "objects": ["机器人"],
            "start": "看我的",
        }

        # Phrase conflict shows backend reason inline, highlights conflicting pill, and does not prompt take_over
        panel.get_by_label("口令").fill(" 跳 个 舞！ ")
        panel.get_by_label("口令").press("Enter")
        with diag.expect_http_error(f"/api/actions/{old_id}", 409):
            panel.get_by_role("button", name="保存", exact=True).click()
            error_box = panel.get_by_test_id("trigger-form-error")
            error_box.wait_for(timeout=5000)
        assert "新舞蹈" in error_box.inner_text()
        assert page.get_by_role("alertdialog").count() == 0
        old_after_conflict = _actions_by_id(base_url)[old_id]
        assert old_after_conflict["invocation"]["phrases"] == ["举起来", "抬起来"]


def _http_json(base_url: str, method: str, path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=3) as resp:
        return json.load(resp)


def test_e2e_setup_form_keeps_draft_across_refresh(browser, tmp_path: Path) -> None:
    """Background action-list refresh must not close/overwrite an open setup form."""
    cfg = _make_e2e_cfg(tmp_path)
    draft_id = _seed_action(cfg.recordings_dir, "草稿动作", duration_s=0.35)
    trigger_id = _seed_action(cfg.recordings_dir, "刷新触发", duration_s=0.6)
    lib = ActionLibrary(cfg.recordings_dir)
    lib.update(
        draft_id,
        key="draft",
        invocation={"phrases": ["旧口令"], "objects": ["旧对象"], "start": "旧开场"},
    )
    assert trigger_id

    with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, _diag):
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
        row_a = page.get_by_test_id("action-row").filter(has_text="草稿动作")
        row_b = page.get_by_test_id("action-row").filter(has_text="刷新触发")
        row_a.wait_for(timeout=5000)
        row_b.wait_for(timeout=5000)

        panel = page.get_by_test_id("trigger-panel")
        row_a.get_by_test_id("action-more-btn").click()
        row_a.get_by_role("menuitem", name="设置触发 Key").click()
        panel.get_by_label("触发 Key", exact=True).fill("typed-key")
        panel.get_by_label("触发 Key", exact=True).press("Enter")
        panel.get_by_label("口令", exact=True).fill("草稿口令")
        panel.get_by_label("口令", exact=True).press("Enter")
        panel.get_by_label("对象词", exact=True).fill("草稿对象")
        panel.get_by_label("对象词", exact=True).press("Enter")
        panel.get_by_label("开场白", exact=True).fill("草稿开场")

        # Server-side data changes; then trigger an in-app action-list refresh
        # by renaming another action (stays in standby, same mounted panel).
        updated = _http_json(
            base_url,
            "PATCH",
            f"/api/actions/{draft_id}",
            {
                "key": "server-key",
                "invocation": {
                    "phrases": ["服务端口令"],
                    "objects": ["服务端对象"],
                    "start": "服务端开场",
                },
            },
        )
        assert updated["key"] == "server-key"
        row_b.get_by_test_id("action-more-btn").click()
        row_b.get_by_role("menuitem", name="重命名动作").click()
        name_input = page.get_by_label("动作名称")
        name_input.fill("刷新触发改名")
        name_input.press("Enter")
        page.get_by_test_id("action-row").filter(has_text="刷新触发改名").wait_for(timeout=5000)
        row_a.get_by_test_id("action-key-badge").filter(has_text="server-key").wait_for(
            timeout=5000
        )

        # Inspector stays open and typed drafts are untouched
        panel.get_by_test_id("key-pill").filter(has_text="typed-key").wait_for(timeout=3000)
        panel.get_by_test_id("pill-phrase").get_by_test_id("pill-text").filter(
            has_text="草稿口令"
        ).wait_for(timeout=3000)
        panel.get_by_test_id("pill-object").get_by_test_id("pill-text").filter(
            has_text="草稿对象"
        ).wait_for(timeout=3000)
        assert panel.get_by_label("开场白").input_value() == "草稿开场"

        # Cancel discards drafts and immediately reflects latest server data
        panel.get_by_role("button", name="取消", exact=True).click()
        panel.get_by_test_id("key-pill").filter(has_text="server-key").wait_for(timeout=3000)
        panel.get_by_test_id("pill-phrase").get_by_test_id("pill-text").filter(
            has_text="服务端口令"
        ).wait_for(timeout=3000)
        panel.get_by_test_id("pill-object").get_by_test_id("pill-text").filter(
            has_text="服务端对象"
        ).wait_for(timeout=3000)
        assert panel.get_by_label("开场白").input_value() == "服务端开场"

        # Save success updates server and shows the latest saved values in the inspector
        panel.get_by_test_id("key-pill").dblclick()
        panel.get_by_label("触发 Key").fill("saved-key")
        panel.get_by_label("触发 Key").press("Enter")
        panel.get_by_label("开场白").fill("已保存开场")
        panel.get_by_role("button", name="保存", exact=True).click()
        row_a.get_by_test_id("action-key-badge").filter(has_text="saved-key").wait_for(
            timeout=5000
        )
        saved = _wait_action_state(
            base_url,
            draft_id,
            lambda a: a["key"] == "saved-key"
            and a.get("invocation", {}).get("start") == "已保存开场",
        )
        assert saved["invocation"]["phrases"] == ["服务端口令"]
        panel.get_by_test_id("key-pill").filter(has_text="saved-key").wait_for(timeout=3000)
        assert panel.get_by_label("开场白").input_value() == "已保存开场"


def test_e2e_bilingual_switch_login_console_and_persistence(browser, tmp_path: Path) -> None:
    """Verify zh/en switching on login screen and main console, localStorage persistence, and switch-back."""
    admin_tok = "e2e-bilingual-admin-999"
    trigger_tok = "e2e-bilingual-trigger-888"
    cfg = _make_e2e_cfg(
        tmp_path,
        admin_token=admin_tok,
        trigger_token=trigger_tok,
        require_auth=True,
    )
    _seed_action(cfg.recordings_dir, "挥手致意", duration_s=0.4)

    with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, diag):
        # Default language is zh on login overlay
        page.get_by_text("需要管理员登录", exact=True).wait_for(timeout=5000)
        assert page.evaluate("document.documentElement.lang") == "zh-CN"
        assert page.title() == "rebot-teleop-interact"

        # Switch to EN right on the login page before signing in
        page.get_by_test_id("login-form").get_by_role("group", name="切换界面语言").get_by_role(
            "button", name="EN", exact=True
        ).click()
        page.get_by_text("Admin Sign-In Required", exact=True).wait_for(timeout=3000)
        assert page.evaluate("document.documentElement.lang") == "en"
        assert page.evaluate("localStorage.getItem('rebot_lang')") == "en"
        assert "Arm Control Console" in page.title()

        # Invalid token shows localized English error
        page.get_by_label("Admin token").fill("bad-token")
        with diag.expect_http_error("/api/auth/login", 401):
            page.get_by_role("button", name="Sign In", exact=True).click()
            page.get_by_role("alert").filter(has_text="Invalid admin token").wait_for(timeout=5000)

        # Sign in -> main console renders cleanly in English
        page.get_by_label("Admin token").fill(admin_tok)
        page.get_by_role("button", name="Sign In", exact=True).click()
        page.get_by_text("Standby", exact=True).wait_for(timeout=5000)
        page.get_by_text("Control Mode", exact=True).wait_for(timeout=3000)
        page.get_by_role("button", name="Device & Settings").wait_for(timeout=3000)
        page.get_by_role("button", name="Sign Out", exact=True).wait_for(timeout=3000)

        # Verify showroom trigger key / voice phrases inspector in English
        panel = page.get_by_test_id("trigger-panel")
        row = page.get_by_test_id("action-row").filter(has_text="挥手致意")
        row.get_by_test_id("action-more-btn").click()
        row.get_by_role("menuitem", name="Set Trigger Key").click()
        panel.get_by_label("Trigger Key", exact=True).wait_for(timeout=3000)
        panel.get_by_label("Voice Phrases", exact=True).wait_for(timeout=3000)
        panel.get_by_test_id("trigger-advanced-summary").click()
        panel.get_by_label("Target Objects", exact=True).wait_for(timeout=3000)
        panel.get_by_label("Opening Line", exact=True).wait_for(timeout=3000)
        panel.get_by_role("button", name="Cancel", exact=True).wait_for(timeout=3000)

        # Verify Device Drawer in English (3 tabs)
        page.get_by_role("button", name="Device & Settings").click()
        drawer = page.get_by_role("dialog", name="Device Controls & Settings")
        drawer.wait_for(timeout=3000)
        drawer.get_by_role("tab", name="Device", exact=True).wait_for(timeout=3000)
        drawer.get_by_role("tab", name="External API", exact=True).wait_for(timeout=3000)
        drawer.get_by_role("tab", name="System", exact=True).wait_for(timeout=3000)
        drawer.get_by_text("Arm Maintenance", exact=True).wait_for(timeout=3000)
        drawer.get_by_text("Safety Policy", exact=True).wait_for(timeout=3000)
        drawer.get_by_role("button", name="Close drawer").click()

        # Reload preserves EN from localStorage
        page.reload(wait_until="networkidle")
        page.get_by_text("Standby", exact=True).wait_for(timeout=5000)
        assert page.evaluate("document.documentElement.lang") == "en"
        assert page.evaluate("localStorage.getItem('rebot_lang')") == "en"

        # Switch back to Chinese in top bar -> immediate switch and persists on reload
        page.get_by_role("banner").get_by_role("group", name="Switch interface language").get_by_role(
            "button", name="中", exact=True
        ).click()
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=3000)
        assert page.evaluate("document.documentElement.lang") == "zh-CN"
        assert page.title() == "rebot-teleop-interact"
        assert page.evaluate("localStorage.getItem('rebot_lang')") == "zh"

        page.reload(wait_until="networkidle")
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
        assert page.evaluate("document.documentElement.lang") == "zh-CN"


def test_e2e_keyframe_editor_slave_only_author_save_and_play(browser, tmp_path: Path) -> None:
    """Beta Web Keyframe Editor: hidden by default, enabled via confirmed drawer toggle,
    runs in follower-only mode (master=False), jogs/moves, captures >=2 keyframes, saves, and plays."""
    cfg = _make_e2e_cfg(
        tmp_path,
        mock_slave=True,
        mock_master=False,
        keyframe_max_vel_rad_s=0.45,
    )

    with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, _diag):
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=5000)
        page.get_by_text("纯从臂就绪", exact=True).wait_for(timeout=5000)

        # Default OFF: main stage must NOT show Keyframe Editor button
        assert page.get_by_role("button", name="关键帧编排").count() == 0

        # Open Device Drawer -> switch to System tab -> enable Experimental (Beta) switch with safety confirmation
        page.get_by_role("button", name="设备与设置").click()
        drawer = page.get_by_role("dialog", name="设备控制与设置")
        drawer.wait_for(timeout=3000)
        drawer.get_by_role("tab", name="系统与安全", exact=True).click()
        drawer.get_by_role("switch", name="网页关键帧编排").click()

        confirm_dlg = page.get_by_role("alertdialog")
        confirm_dlg.wait_for(timeout=3000)
        confirm_dlg.get_by_role("button", name="确认安全并开启").click()
        drawer.get_by_role("button", name="关闭抽屉").click()

        # Entry button appears and is enabled in follower-only mode (master=False)
        kf_entry = page.get_by_test_id("keyframe-entry-btn")
        kf_entry.wait_for(timeout=5000)
        assert kf_entry.is_enabled()
        kf_entry.click()

        # Inside Keyframe Editor
        page.get_by_test_id("keyframe-editor").wait_for(timeout=5000)

        # Jog J1 +10° -> sends /api/arm/pose and settles back to standby
        j1_row = page.get_by_test_id("keyframe-axis-row").filter(
            has=page.get_by_text("J1", exact=True)
        )
        assert j1_row.get_attribute("data-joint") == "joint1"
        j1_row.get_by_role("button", name="+10°", exact=True).click()
        # Wait for J1 measured angle readout to reflect ~10°
        page.get_by_test_id("joint-row").filter(has_text="J1").get_by_test_id(
            "joint-value"
        ).filter(has_text="10.0°").wait_for(timeout=6000)

        # Capture keyframe #1 (current pose at J1=10°)
        page.get_by_role("button", name="记录当前姿态", exact=True).click()
        page.get_by_test_id("keyframe-card").first.wait_for(timeout=3000)

        # Save disabled with only 1 keyframe
        save_btn = page.get_by_role("button", name="保存为动作", exact=True)
        assert save_btn.is_disabled()

        # Jog J1 +10° again (to ~20°) and capture keyframe #2
        j1_row.get_by_role("button", name="+10°", exact=True).click()
        page.get_by_test_id("joint-row").filter(has_text="J1").get_by_test_id(
            "joint-value"
        ).filter(has_text="20.0°").wait_for(timeout=6000)
        page.get_by_role("button", name="记录当前姿态", exact=True).click()
        assert page.get_by_test_id("keyframe-card").count() == 2

        # Give action a name and save
        page.get_by_label("关键帧动作名称").fill("纯从臂关键帧测试")
        assert save_btn.is_enabled()
        save_btn.click()

        # Returns to action library with review banner and plays back smoothly
        review = page.get_by_test_id("review-banner")
        review.wait_for(timeout=5000)
        assert "纯从臂关键帧测试" in review.inner_text()
        review.get_by_role("button", name="立即试播").click()

        page.get_by_test_id("mode-title").filter(has_text="执行中").wait_for(timeout=5000)
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=8000)


def test_e2e_first_run_password_setup_and_external_api_panel(browser, tmp_path: Path) -> None:
    """First-run browser password setup -> logout -> password sign-in -> generate trigger key & observe live external heartbeat."""
    from playwright.sync_api import expect

    cfg = _make_e2e_cfg(
        tmp_path,
        require_auth=True,
        admin_token=None,
        trigger_token=None,
        mock_slave=True,
        mock_master=False,
    )
    aid = _seed_action(cfg.recordings_dir, "欢迎挥手", duration_s=0.35)
    ActionLibrary(cfg.recordings_dir).update(aid, key="wave")

    with _live_server(cfg) as base_url, _open_page(browser, base_url) as (page, _diag):
        # 1. First-run setup overlay appears
        page.get_by_text("首次使用 · 设置管理员密码", exact=True).wait_for(timeout=5000)
        page.get_by_label("新管理员密码").fill("ShowroomPass2026")
        page.get_by_label("确认管理员密码").fill("ShowroomPass2026")
        page.get_by_role("button", name="设置密码并进入", exact=True).click()

        # Automatically enters console
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=6000)

        # 2. Sign out -> password login screen -> sign back in with password
        page.get_by_role("button", name="退出", exact=True).click()
        page.get_by_text("管理员登录", exact=True).wait_for(timeout=5000)
        page.get_by_label("管理员密码").fill("ShowroomPass2026")
        page.get_by_role("button", name="登录", exact=True).click()
        page.get_by_text("待机就绪", exact=True).wait_for(timeout=6000)

        # 3. Open DeviceDrawer -> verify Security (System tab) & External Trigger API (External tab)
        page.get_by_role("button", name="设备与设置").click()
        drawer = page.get_by_role("dialog", name="设备控制与设置")
        drawer.wait_for(timeout=3000)

        drawer.get_by_role("tab", name="系统与安全", exact=True).click()
        sec_section = drawer.get_by_test_id("drawer-section-security")
        sec_section.get_by_text("密码保护", exact=True).wait_for(timeout=3000)
        sec_section.get_by_text("python -m backend.auth_cli reset").wait_for(timeout=3000)
        drawer.get_by_test_id("drawer-section-session").get_by_role(
            "button", name="退出登录", exact=True
        ).wait_for(timeout=3000)

        drawer.get_by_role("tab", name="外部接入", exact=True).click()
        ext_section = drawer.get_by_test_id("drawer-section-external-api")
        ext_section.get_by_role("button", name="生成外部接入码", exact=True).click()
        key_el = ext_section.get_by_test_id("drawer-secret-key")
        key_el.wait_for(timeout=5000)
        trigger_key = key_el.inner_text().strip()
        assert trigger_key.startswith("rbt_")

        # 4. Call /api/catalog and /api/trigger from an external HTTP client using the generated key
        req_cat = urllib.request.Request(
            f"{base_url}/api/catalog",
            headers={"Authorization": f"Bearer {trigger_key}"},
        )
        with urllib.request.urlopen(req_cat, timeout=5.0) as resp:
            assert resp.status == 200

        req_trig = urllib.request.Request(
            f"{base_url}/api/trigger",
            data=json.dumps({"action": "wave", "request_id": "e2e-ext-1"}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {trigger_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req_trig, timeout=5.0) as resp:
            assert resp.status == 202

        # 5. Live external activity updates inside DeviceDrawer via /ws
        ext_section.get_by_test_id("drawer-activity").get_by_text("同步目录").wait_for(timeout=5000)
        ext_section.get_by_test_id("drawer-activity").get_by_text("wave (202)").wait_for(
            timeout=5000
        )

        # 5b. Top-bar external live indicator turns green and jumps straight to External tab
        drawer.get_by_role("button", name="关闭抽屉").click()
        ext_live_btn = page.get_by_test_id("ext-live-btn")
        expect(ext_live_btn).to_have_attribute("data-live", "true", timeout=5000)
        ext_live_btn.get_by_text("外部在线", exact=True).wait_for(timeout=5000)
        ext_live_btn.click()
        drawer.wait_for(timeout=3000)
        assert (
            drawer.get_by_role("tab", name="外部接入", exact=True).get_attribute("aria-selected")
            == "true"
        )

        # 6. Revoke trigger key via UI
        ext_section = drawer.get_by_test_id("drawer-section-external-api")
        ext_section.get_by_role("button", name="撤销接入码", exact=True).click()
        page.get_by_role("alertdialog").get_by_role("button", name="确认撤销", exact=True).click()
        ext_section.get_by_text("未配置密钥", exact=True).wait_for(timeout=5000)
