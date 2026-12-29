"""FastAPI app: REST + WebSocket + static frontend.

Runs the Controller in a dedicated thread; hardware auto-online supervision
runs in a separate background thread so the HTTP/WS server stays reachable even
when no USB arms are plugged in.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .auth import (
    AuthConfig,
    AuthError,
    AuthMiddleware,
    authenticate_scope,
    build_clear_cookie_header,
    build_set_cookie_header,
)
from .config import Config
from .controller import Controller, ControllerError, TriggerError
from .external_modes import ExternalModeError, ExternalModeManager
from .keyframes import KeyframeValidationError, compile_keyframes_to_frames
from .models import (
    ActionMeta,
    ActionPatch,
    AuthChangePasswordRequest,
    AuthLoginRequest,
    AuthSetupRequest,
    AuthStatusResponse,
    CatalogResponse,
    CreateFromKeyframesRequest,
    ExternalModeActionResponse,
    ExternalModeStatus,
    ExternalModeStopRequest,
    HardwareClaimRequest,
    HealthResponse,
    MockHardwarePatch,
    MovePoseRequest,
    PlayQueueRequest,
    PlayRequest,
    RecordStartRequest,
    RunStatusResponse,
    SafetyRequest,
    SettingsPatch,
    SettingsState,
    StateSnapshot,
    TriggerKeyCreateResponse,
    TriggerRequest,
    TriggerResponse,
    format_validation_error,
)
from .storage import ActionLibrary, ActionLibraryError

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Snapshot pub-sub: control thread pushes, async WS task fans out
# ---------------------------------------------------------------------------

class SnapshotHub:
    def __init__(self):
        self._loop: asyncio.AbstractEventLoop | None = None
        self._latest: dict | None = None
        self._listeners: set[asyncio.Queue] = set()

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def push_from_thread(self, snap: dict) -> None:
        self._latest = snap
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(self._fanout, snap)

    def _fanout(self, snap: dict) -> None:
        for q in list(self._listeners):
            try:
                q.put_nowait(snap)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=8)
        if self._latest is not None:
            try:
                q.put_nowait(self._latest)
            except asyncio.QueueFull:
                pass
        self._listeners.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._listeners.discard(q)


# ---------------------------------------------------------------------------
# Lifespan: start controller thread (never kills server when USB is absent)
# ---------------------------------------------------------------------------

def build_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or Config.from_env()
    auth_cfg = AuthConfig.from_config(cfg)
    if auth_cfg.auth_mode == "open":
        log.warning(
            "!!! AUTH DISABLED (auth_mode=open): REBOT_ADMIN_TOKEN, "
            "REBOT_TRIGGER_TOKEN, and recordings/auth.json admin password are unset. "
            "Do NOT expose to untrusted networks."
        )
    elif auth_cfg.auth_mode == "setup_required":
        log.info(
            "AUTH SETUP REQUIRED: REBOT_REQUIRE_AUTH=1 with no admin credential yet. "
            "Open the web UI to set an admin password (or run: python -m backend.auth_cli set-password)."
        )
    library = ActionLibrary(cfg.recordings_dir)
    library.migrate_legacy_slots()
    if cfg.seed_default_actions:
        library.seed_default_actions()
    controller = Controller(cfg, library)
    external_modes = ExternalModeManager(controller, cfg.external_modes_file)
    controller.set_external_mode_provider(external_modes.active_info)
    hub = SnapshotHub()
    controller.add_listener(hub.push_from_thread)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop = asyncio.get_running_loop()
        hub.attach_loop(loop)

        await run_in_threadpool(external_modes.reconcile_on_startup)
        thread = threading.Thread(target=controller.run, daemon=True, name="controller")
        thread.start()

        try:
            yield {
                "controller": controller,
                "library": library,
                "external_modes": external_modes,
                "hub": hub,
                "cfg": cfg,
                "auth_cfg": auth_cfg,
            }
        finally:
            controller.request_shutdown()
            thread.join(timeout=25.0)

    app = FastAPI(title="rebot-teleop-interact", version="0.5.0", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(request: Request, exc: RequestValidationError):
        if request.url.path == "/api/trigger":
            return JSONResponse(
                status_code=422,
                content={"code": "INVALID_REQUEST", "message": "触发请求参数无效"},
            )
        if request.method == "PATCH" and re.fullmatch(r"/api/actions/[^/]+", request.url.path):
            message = format_validation_error(exc.errors())
            if any("invocation" in str(err.get("loc", ())) for err in exc.errors()):
                return JSONResponse(
                    status_code=422,
                    content={"code": "INVALID_INVOCATION", "message": message},
                )
            return JSONResponse(
                status_code=422,
                content={"code": "INVALID_REQUEST", "message": message},
            )
        if request.url.path in ("/api/arm/pose", "/api/actions/from-keyframes"):
            return JSONResponse(
                status_code=422,
                content={
                    "code": "INVALID_REQUEST",
                    "message": format_validation_error(exc.errors()),
                },
            )
        if request.url.path in ("/api/auth/setup", "/api/auth/password"):
            return JSONResponse(
                status_code=422,
                content={
                    "code": "INVALID_PASSWORD",
                    "message": format_validation_error(exc.errors()),
                },
            )
        return await request_validation_exception_handler(request, exc)

    if auth_cfg.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=sorted(auth_cfg.allowed_origins),
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    def _client_ip(request: Request) -> str | None:
        return request.client.host if request.client else None

    # ----------------------------------------------------------------------
    # Auth routes
    # ----------------------------------------------------------------------

    @app.get("/api/auth/status", response_model=AuthStatusResponse)
    async def auth_status(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        role, _source = authenticate_scope(request.scope, auth_cfg)
        return AuthStatusResponse(**auth_cfg.status_dict(authenticated=(role == "admin")))

    @app.post("/api/auth/setup", response_model=AuthStatusResponse)
    async def auth_setup(request: Request, body: AuthSetupRequest):
        try:
            status_dict, cookie_val = await run_in_threadpool(
                auth_cfg.setup_password, body.password
            )
        except AuthError as e:
            return JSONResponse(
                status_code=e.status_code,
                content={"code": e.code, "message": e.message},
                headers={"Cache-Control": "no-store"},
            )
        secure = request.url.scheme == "https"
        resp = JSONResponse(status_code=200, content=status_dict)
        resp.headers["Set-Cookie"] = build_set_cookie_header(
            cookie_val, auth_cfg.cookie_ttl_s, secure=secure
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/auth/login", response_model=AuthStatusResponse)
    async def auth_login(request: Request, body: AuthLoginRequest):
        client_ip = _client_ip(request) or "unknown"
        allowed, retry_after = auth_cfg.rate_limiter.check(client_ip)
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"code": "RATE_LIMITED", "message": "登录尝试过于频繁，请稍后再试"},
                headers={
                    "Retry-After": str(retry_after),
                    "Cache-Control": "no-store",
                },
            )

        secret = body.password if body.password is not None else body.token
        mode = auth_cfg.auth_mode
        ok = (
            bool(secret)
            and mode in ("password", "token")
            and await run_in_threadpool(auth_cfg.verify_admin_credential, secret)
        )
        if not ok:
            auth_cfg.rate_limiter.record_failure(client_ip)
            msg = "管理员密码无效" if mode == "password" else "管理员令牌无效"
            return JSONResponse(
                status_code=401,
                content={"code": "UNAUTHORIZED", "message": msg},
                headers={"Cache-Control": "no-store"},
            )

        auth_cfg.rate_limiter.clear(client_ip)
        cookie_val = auth_cfg.mint_cookie()
        secure = request.url.scheme == "https"
        resp = JSONResponse(
            status_code=200,
            content=auth_cfg.status_dict(authenticated=True),
        )
        resp.headers["Set-Cookie"] = build_set_cookie_header(
            cookie_val, auth_cfg.cookie_ttl_s, secure=secure
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request):
        secure = request.url.scheme == "https"
        resp = JSONResponse(status_code=200, content={"ok": True})
        resp.headers["Set-Cookie"] = build_clear_cookie_header(secure=secure)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/auth/password", response_model=AuthStatusResponse)
    async def auth_change_password(request: Request, body: AuthChangePasswordRequest):
        try:
            status_dict, cookie_val = await run_in_threadpool(
                auth_cfg.change_password,
                body.current_password,
                body.new_password,
            )
        except AuthError as e:
            return JSONResponse(
                status_code=e.status_code,
                content={"code": e.code, "message": e.message},
                headers={"Cache-Control": "no-store"},
            )
        secure = request.url.scheme == "https"
        resp = JSONResponse(status_code=200, content=status_dict)
        resp.headers["Set-Cookie"] = build_set_cookie_header(
            cookie_val, auth_cfg.cookie_ttl_s, secure=secure
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/auth/trigger-key", response_model=TriggerKeyCreateResponse)
    async def auth_create_trigger_key(response: Response):
        response.headers["Cache-Control"] = "no-store"
        key, prefix = await run_in_threadpool(auth_cfg.create_trigger_key)
        return TriggerKeyCreateResponse(
            key=key,
            prefix=prefix,
            trigger_key_configured=True,
            trigger_key_prefix=prefix,
        )

    @app.delete("/api/auth/trigger-key", response_model=AuthStatusResponse)
    async def auth_revoke_trigger_key(response: Response):
        response.headers["Cache-Control"] = "no-store"
        status_dict = await run_in_threadpool(auth_cfg.revoke_trigger_key)
        return AuthStatusResponse(**status_dict)

    # ----------------------------------------------------------------------
    # Showroom trigger & run status routes (trigger token allowed)
    # ----------------------------------------------------------------------

    @app.post("/api/trigger", status_code=202, response_model=TriggerResponse)
    async def trigger(request: Request, req: TriggerRequest):
        client_ip = _client_ip(request)
        try:
            run, deduplicated = await run_in_threadpool(
                controller.trigger_action, req.action, req.request_id
            )
        except TriggerError as e:
            controller.record_external_trigger(client_ip, req.action, e.status_code)
            return JSONResponse(
                status_code=e.status_code,
                content={"code": e.code, "message": e.message},
            )
        controller.record_external_trigger(client_ip, req.action, 202)
        return TriggerResponse(
            run_id=run["run_id"],
            status=run["status"],
            expected_duration_s=run["expected_duration_s"],
            deduplicated=deduplicated,
        )

    @app.get("/api/runs/{run_id}", response_model=RunStatusResponse)
    async def get_run(run_id: str):
        run = controller.get_run(run_id)
        if run is None:
            return JSONResponse(
                status_code=404,
                content={"code": "UNKNOWN_RUN", "message": f"未找到运行记录: {run_id}"},
            )
        return RunStatusResponse(**run)

    @app.get("/api/catalog", response_model=CatalogResponse)
    async def get_catalog(request: Request, response: Response):
        controller.record_external_catalog_sync(_client_ip(request))
        payload = await run_in_threadpool(library.catalog)
        revision = payload["revision"]
        etag = f'"{revision}"'
        if_none_match = request.headers.get("if-none-match")
        if if_none_match:
            for token in if_none_match.split(","):
                candidate = token.strip()
                if candidate.startswith("W/"):
                    candidate = candidate[2:].strip()
                if candidate == "*" or candidate == etag:
                    return Response(status_code=304, headers={"ETag": etag})
        response.headers["ETag"] = etag
        return payload

    # ----------------------------------------------------------------------
    # REST routes
    # ----------------------------------------------------------------------

    @app.get("/api/health", response_model=HealthResponse)
    async def health():
        return HealthResponse(
            ok=controller.running,
            mode=controller.mode,
            master_connected=controller.master is not None,
            slave_connected=bool(controller.slaves),
            external_modes_load_error=external_modes.load_error,
        )

    @app.get("/api/state", response_model=StateSnapshot)
    async def state():
        return StateSnapshot(**controller.snapshot())

    @app.get("/api/actions", response_model=list[ActionMeta])
    async def list_actions():
        return [ActionMeta(**a.meta_dict()) for a in library.list()]

    @app.post("/api/actions/record/start", response_model=StateSnapshot)
    async def record_start(req: RecordStartRequest):
        try:
            await run_in_threadpool(controller.start_record, req.name)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/actions/record/stop", response_model=ActionMeta)
    async def record_stop():
        try:
            action = controller.stop_record()
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return ActionMeta(**action.meta_dict())

    @app.post("/api/actions/record/discard", response_model=StateSnapshot)
    async def record_discard():
        try:
            controller.discard_record()
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/actions/play", response_model=StateSnapshot)
    async def play_queue(req: PlayQueueRequest):
        for aid in req.action_ids:
            if not library.exists(aid):
                raise HTTPException(status_code=404, detail=f"Action not found: {aid}")
        try:
            await run_in_threadpool(controller.start_playback_queue, req.action_ids, req.mode)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/actions/{action_id}/play", response_model=StateSnapshot)
    async def play(action_id: str, req: PlayRequest):
        if not library.exists(action_id):
            raise HTTPException(status_code=404, detail="Action not found")
        try:
            await run_in_threadpool(controller.start_playback, action_id, req.mode)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/actions/stop", response_model=StateSnapshot)
    async def stop_play(request: Request):
        controller.record_external_stop(_client_ip(request))
        controller.stop_playback()
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/standby", response_model=StateSnapshot)
    async def standby():
        try:
            controller.enter_standby()
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/follow", response_model=StateSnapshot)
    async def follow():
        try:
            await run_in_threadpool(controller.enter_follow)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/arm/home-disable", response_model=StateSnapshot)
    async def home_disable():
        try:
            await run_in_threadpool(controller.home_and_disable)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    def _check_keyframe_editor_enabled() -> JSONResponse | None:
        if cfg.disable_keyframe_editor:
            return JSONResponse(
                status_code=403,
                content={
                    "code": "KEYFRAME_EDITOR_DISABLED",
                    "message": "网页关键帧编排已被服务端环境变量 (REBOT_DISABLE_KEYFRAME_EDITOR) 锁定禁用",
                },
            )
        cur_settings = library.get_settings(
            default_delay_s=cfg.auto_play_delay_s,
            keyframe_editor_locked=False,
        )
        if not cur_settings.keyframe_editor_enabled:
            return JSONResponse(
                status_code=403,
                content={
                    "code": "KEYFRAME_EDITOR_DISABLED",
                    "message": "网页关键帧编排未开启，请先在「设备与设置」中开启实验功能开关",
                },
            )
        return None

    @app.post("/api/arm/pose", response_model=StateSnapshot)
    async def move_arm_pose(req: MovePoseRequest):
        denied = _check_keyframe_editor_enabled()
        if denied is not None:
            return denied
        try:
            snap = await run_in_threadpool(
                controller.move_to_pose,
                req.joint_states,
                req.max_vel_rad_s,
            )
        except KeyframeValidationError as e:
            return JSONResponse(
                status_code=422,
                content={"code": e.code, "message": e.message, **e.extra},
            )
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**snap)

    @app.post("/api/actions/from-keyframes", response_model=ActionMeta)
    async def create_action_from_keyframes(req: CreateFromKeyframesRequest):
        denied = _check_keyframe_editor_enabled()
        if denied is not None:
            return denied
        try:
            frames = compile_keyframes_to_frames(
                req.keyframes,
                update_rate_hz=cfg.update_rate_hz,
                max_vel_rad_s=cfg.keyframe_max_vel_rad_s,
            )
        except KeyframeValidationError as e:
            return JSONResponse(
                status_code=422,
                content={"code": e.code, "message": e.message, **e.extra},
            )
        clean_name = req.name.strip() if isinstance(req.name, str) and req.name.strip() else None
        action = await run_in_threadpool(
            library.create,
            frames,
            clean_name,
            req.default_play_mode,
        )
        return ActionMeta(**action.meta_dict())

    @app.post("/api/pause", response_model=StateSnapshot)
    async def pause():
        controller.pause()
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/resume", response_model=StateSnapshot)
    async def resume():
        try:
            controller.resume()
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/safety", response_model=StateSnapshot)
    async def set_safety(req: SafetyRequest):
        controller.set_safety(req.enabled)
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/recover", response_model=StateSnapshot)
    async def recover():
        try:
            snap = await run_in_threadpool(controller.recover)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**snap)

    @app.post("/api/hardware/release", response_model=StateSnapshot)
    async def hardware_release():
        try:
            snap = await run_in_threadpool(controller.release_hardware)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**snap)

    @app.post("/api/hardware/claim", response_model=StateSnapshot)
    async def hardware_claim(req: HardwareClaimRequest | None = None):
        force = req.force if req is not None else False
        try:
            snap = await run_in_threadpool(external_modes.claim_hardware_guarded, force)
        except ExternalModeError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e))
        return StateSnapshot(**snap)

    async def _run_stop_external(
        mode_id: str | None,
        req: ExternalModeStopRequest | None,
    ) -> ExternalModeActionResponse:
        reclaim = req.reclaim if req is not None else True
        try:
            res = await run_in_threadpool(external_modes.stop_mode, mode_id, reclaim)
        except ExternalModeError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e))
        return ExternalModeActionResponse(
            mode=ExternalModeStatus(**res["mode"]),
            snapshot=StateSnapshot(**res["snapshot"]),
        )

    @app.get("/api/external-modes", response_model=list[ExternalModeStatus])
    async def list_external_modes(probe: bool = True):
        items = await run_in_threadpool(external_modes.list_statuses, probe)
        return [ExternalModeStatus(**item) for item in items]

    @app.post("/api/external-modes/reload", response_model=list[ExternalModeStatus])
    async def reload_external_modes():
        try:
            await run_in_threadpool(external_modes.reload, True)
        except ExternalModeError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e))
        items = await run_in_threadpool(external_modes.list_statuses, False)
        return [ExternalModeStatus(**item) for item in items]

    @app.post("/api/external-modes/{mode_id}/start", response_model=ExternalModeActionResponse)
    async def start_external_mode(mode_id: str):
        try:
            res = await run_in_threadpool(external_modes.start_mode, mode_id)
        except ExternalModeError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e))
        return ExternalModeActionResponse(
            mode=ExternalModeStatus(**res["mode"]),
            snapshot=StateSnapshot(**res["snapshot"]),
        )

    @app.post("/api/external-modes/{mode_id}/stop", response_model=ExternalModeActionResponse)
    async def stop_external_mode(mode_id: str, req: ExternalModeStopRequest | None = None):
        return await _run_stop_external(mode_id, req)

    @app.post("/api/external-modes/stop", response_model=ExternalModeActionResponse)
    async def stop_active_external_mode(req: ExternalModeStopRequest | None = None):
        return await _run_stop_external(None, req)

    @app.get("/api/settings", response_model=SettingsState)
    async def get_settings():
        return library.get_settings(
            default_delay_s=cfg.auto_play_delay_s,
            keyframe_editor_locked=cfg.disable_keyframe_editor,
            keyframe_max_vel_rad_s=cfg.keyframe_max_vel_rad_s,
        )

    @app.patch("/api/settings", response_model=SettingsState)
    async def patch_settings(req: SettingsPatch):
        if cfg.disable_keyframe_editor and req.keyframe_editor_enabled is True:
            return JSONResponse(
                status_code=403,
                content={
                    "code": "KEYFRAME_EDITOR_LOCKED",
                    "message": "网页关键帧编排已被服务端环境变量 (REBOT_DISABLE_KEYFRAME_EDITOR) 锁定，禁止启用",
                },
            )
        return await run_in_threadpool(
            library.update_settings,
            req.auto_play_enabled,
            req.auto_play_action_ids,
            req.auto_play_delay_s,
            req.keyframe_editor_enabled,
            cfg.disable_keyframe_editor,
            cfg.keyframe_max_vel_rad_s,
        )

    @app.post("/api/mock/hardware", response_model=StateSnapshot)
    async def mock_hardware(req: MockHardwarePatch):
        try:
            snap = await run_in_threadpool(controller.set_mock_hardware, req.slave, req.master)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**snap)

    @app.get("/api/debug/slave")
    async def debug_slave():
        out = []
        for slave in controller.slaves:
            motors = []
            for i, m in enumerate(getattr(slave, "motors", []) or []):
                def _f(x):
                    return float(x) if x is not None else None
                motors.append({
                    "idx": i,
                    "slave_id": getattr(m, "SlaveID", None),
                    "measured_pos": _f(getattr(m, "state_q", None)),
                    "measured_tau": _f(getattr(m, "state_tau", None)),
                })
            out.append({"port": getattr(slave, "port", None), "motors": motors})
        return {
            "commanded": controller.last_output_joint_states,
            "master_last": controller.last_joint_states,
            "slaves": out,
        }

    @app.patch("/api/actions/{action_id}", response_model=ActionMeta)
    async def patch_action(action_id: str, body: ActionPatch):
        if not library.exists(action_id):
            raise HTTPException(status_code=404, detail="Action not found")
        kwargs: dict = {
            "name": body.name,
            "default_play_mode": body.default_play_mode,
        }
        if "key" in body.model_fields_set:
            kwargs["key"] = body.key
        if "invocation" in body.model_fields_set:
            kwargs["invocation"] = (
                body.invocation.model_dump() if body.invocation is not None else None
            )
        if "take_over" in body.model_fields_set:
            kwargs["take_over"] = bool(body.take_over)
        try:
            action = await run_in_threadpool(library.update, action_id, **kwargs)
        except ActionLibraryError as e:
            return JSONResponse(
                status_code=e.status_code,
                content={"code": e.code, "message": e.message},
            )
        return ActionMeta(**action.meta_dict())

    @app.delete("/api/actions/{action_id}")
    async def delete_action(action_id: str):
        if not library.exists(action_id):
            raise HTTPException(status_code=404, detail="Action not found")
        snap = controller.snapshot()
        if snap.get("active_action_id") == action_id or action_id in (snap.get("active_queue_ids") or []):
            controller.stop_playback()
        await run_in_threadpool(library.delete, action_id)
        return {"ok": True}

    # ----------------------------------------------------------------------
    # WebSocket
    # ----------------------------------------------------------------------

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        await socket.accept()
        try:
            await socket.send_json(controller.snapshot())
        except WebSocketDisconnect:
            return
        q = hub.subscribe()
        try:
            while True:
                snap = await q.get()
                await socket.send_json(snap)
        except WebSocketDisconnect:
            pass
        finally:
            hub.unsubscribe(q)

    # ----------------------------------------------------------------------
    # Static frontend (must mount LAST so /api and /ws routes win)
    # ----------------------------------------------------------------------

    static_dir = Path(__file__).resolve().parent.parent / "frontend" / "dist"
    if static_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="frontend")
    else:
        log.warning("Frontend dist not found at %s; serving API only", static_dir)

    # Outermost ASGI auth middleware (must be added LAST so it wraps CORS & routes)
    app.add_middleware(AuthMiddleware, auth_cfg=auth_cfg)

    return app


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    datefmt="%H:%M:%S",
)

app = build_app()
