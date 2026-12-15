"""Declarative external-mode plugin registry and safe hardware handoff manager.

External heavy workloads (such as GPU voice-vision grasping or hand-eye
calibration) stay completely outside this repository. Deployments declare them
in a server-side read-only JSON file (``REBOT_EXTERNAL_MODES_FILE``, defaulting
to ``<recordings_dir>/external_modes.json`` when present).

Supported plugin drivers:
- ``webhook``: HTTP POST start/stop + optional GET status (Docker-friendly,
  requires no privileged ``docker.sock`` mount).
- ``command``: Direct argv execution (``shell=False``) for native Linux host
  deployments.

Safety contract:
- Lock order is strictly ``ExternalModeManager._lock`` ->
  ``Controller._probe_lock`` -> ``Controller.lock`` -> ``SlaveArm._io_lock``.
- Exclusive modes (``requires_release=True``, default) ALWAYS invoke
  ``controller.release_hardware()`` first; any E-stop lockout or home-disable
  failure aborts before touching the external workload.
- Status probes are fail-closed: HTTP 5xx, timeouts, connection errors, and
  subprocess timeouts return ``None`` (unknown), never ``False`` (stopped).
- Reclaiming hardware is refused unless no exclusive external mode is active
  (or the active mode is confirmed stopped, or an operator explicitly passes
  ``force=True`` after verifying the external process is dead).
- On startup, ``reconcile_on_startup()`` checks running exclusive modes and
  any persisted active-mode marker so a restarted server never races an
  already-running external workload for the USB-CAN serial port.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

from .controller import Controller, ControllerError

log = logging.getLogger(__name__)

ExternalModeKind = Literal["webhook", "command"]
_MODE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class ExternalModeError(Exception):
    """Raised when an external mode operation cannot be completed safely."""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


def _validate_http_url(url: str, field_name: str, mode_id: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"external mode '{mode_id}': {field_name} must be an http(s) URL, got {url!r}"
        )
    return url


def _sanitize_dynamic_url(raw: Any, mode_id: str) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return _validate_http_url(raw.strip(), "ui_url", mode_id)
    except ValueError as e:
        log.warning("Ignoring unsafe dynamic ui_url from external mode %s: %s", mode_id, e)
        return None


def _validate_argv(value: Any, field_name: str, mode_id: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(x, str) and x for x in value):
        raise ValueError(
            f"external mode '{mode_id}': {field_name} must be a non-empty list of strings"
        )
    return list(value)


@dataclass(frozen=True)
class ExternalModeSpec:
    id: str
    name: str
    kind: ExternalModeKind
    description: str = ""
    requires_release: bool = True
    ui_url: Optional[str] = None
    timeout_s: float = 15.0
    stop_poll_timeout_s: float = 10.0

    # webhook fields
    start_url: Optional[str] = None
    stop_url: Optional[str] = None
    status_url: Optional[str] = None
    headers: dict[str, str] = field(default_factory=dict)
    start_payload: dict[str, Any] = field(default_factory=dict)
    stop_payload: dict[str, Any] = field(default_factory=dict)

    # command fields (argv only; never shell=True)
    start_cmd: Optional[list[str]] = None
    stop_cmd: Optional[list[str]] = None
    status_cmd: Optional[list[str]] = None
    cwd: Optional[str] = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ExternalModeSpec":
        if not isinstance(raw, dict):
            raise ValueError("external mode entry must be an object")
        mode_id = str(raw.get("id") or "").strip()
        if not _MODE_ID_RE.match(mode_id):
            raise ValueError(
                f"external mode id must match ^[A-Za-z0-9_-]{{1,64}}$, got {mode_id!r}"
            )
        name = str(raw.get("name") or mode_id).strip()
        description = str(raw.get("description") or "").strip()
        kind = raw.get("kind")
        if kind not in ("webhook", "command"):
            raise ValueError(f"external mode '{mode_id}': unsupported kind {kind!r}")
        requires_release = bool(raw.get("requires_release", True))
        ui_url_raw = raw.get("ui_url")
        ui_url = _validate_http_url(str(ui_url_raw), "ui_url", mode_id) if ui_url_raw else None
        timeout_s = max(1.0, min(120.0, float(raw.get("timeout_s", 15.0))))
        stop_poll_timeout_s = max(0.5, min(60.0, float(raw.get("stop_poll_timeout_s", 10.0))))

        status_url_raw = raw.get("status_url")
        status_url = (
            _validate_http_url(str(status_url_raw), "status_url", mode_id)
            if status_url_raw
            else None
        )

        headers_raw = raw.get("headers") or {}
        if not isinstance(headers_raw, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in headers_raw.items()
        ):
            raise ValueError(f"external mode '{mode_id}': headers must be string:string map")
        headers = dict(headers_raw)

        start_payload = raw.get("start_payload") or {}
        stop_payload = raw.get("stop_payload") or {}
        if not isinstance(start_payload, dict) or not isinstance(stop_payload, dict):
            raise ValueError(f"external mode '{mode_id}': start_payload/stop_payload must be objects")

        start_url: Optional[str] = None
        stop_url: Optional[str] = None
        start_cmd: Optional[list[str]] = None
        stop_cmd: Optional[list[str]] = None
        status_cmd: Optional[list[str]] = None
        cwd: Optional[str] = None

        if kind == "webhook":
            if not raw.get("start_url") or not raw.get("stop_url"):
                raise ValueError(
                    f"external mode '{mode_id}': webhook mode requires start_url and stop_url"
                )
            start_url = _validate_http_url(str(raw["start_url"]), "start_url", mode_id)
            stop_url = _validate_http_url(str(raw["stop_url"]), "stop_url", mode_id)
        else:
            start_cmd = _validate_argv(raw.get("start_cmd"), "start_cmd", mode_id)
            stop_cmd = _validate_argv(raw.get("stop_cmd"), "stop_cmd", mode_id)
            if raw.get("status_cmd") is not None:
                status_cmd = _validate_argv(raw.get("status_cmd"), "status_cmd", mode_id)
            if raw.get("cwd"):
                cwd = str(raw["cwd"])

        return cls(
            id=mode_id,
            name=name,
            kind=kind,
            description=description,
            requires_release=requires_release,
            ui_url=ui_url,
            timeout_s=timeout_s,
            stop_poll_timeout_s=stop_poll_timeout_s,
            start_url=start_url,
            stop_url=stop_url,
            status_url=status_url,
            headers=headers,
            start_payload=dict(start_payload),
            stop_payload=dict(stop_payload),
            start_cmd=start_cmd,
            stop_cmd=stop_cmd,
            status_cmd=status_cmd,
            cwd=cwd,
        )


def load_external_modes(path: Optional[Path]) -> list[ExternalModeSpec]:
    """Load external mode definitions from JSON file.

    Returns an empty list when ``path`` is None or does not exist.
    Raises ``ValueError`` if the file exists but contains invalid JSON or schema.
    """
    if path is None or not path.exists():
        return []
    raw_text = path.read_text(encoding="utf-8")
    data = json.loads(raw_text)
    items = data.get("modes", []) if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("external modes config must be a list or {\"modes\": [...]}")

    specs: list[ExternalModeSpec] = []
    seen: set[str] = set()
    for entry in items:
        spec = ExternalModeSpec.from_dict(entry)
        if spec.id in seen:
            raise ValueError(f"duplicate external mode id: {spec.id!r}")
        seen.add(spec.id)
        specs.append(spec)
    return specs


class ExternalModeManager:
    """Coordinates safe handoff between Controller and configured external modes."""

    def __init__(
        self,
        controller: Controller,
        config_path: Optional[Path] = None,
        state_path: Optional[Path] = None,
    ):
        self._controller = controller
        self._config_path = Path(config_path) if config_path is not None else None
        self._state_path = (
            Path(state_path)
            if state_path is not None
            else (controller.cfg.recordings_dir / ".active_external_mode.json")
        )
        self._lock = threading.RLock()
        self._modes: dict[str, ExternalModeSpec] = {}
        self._active_mode_id: Optional[str] = None
        self._active_pair: tuple[Optional[str], Optional[str]] = (None, None)
        self._last_errors: dict[str, str] = {}
        self._load_error: Optional[str] = None
        self.reload(strict=False)

    # ------------------------------------------------------------------
    # Active-mode state & crash-safe persistence
    # ------------------------------------------------------------------

    def _persist_active_marker(self, mode_id: Optional[str]) -> None:
        try:
            if not mode_id:
                self._state_path.unlink(missing_ok=True)
                return
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"active_mode_id": mode_id}), encoding="utf-8")
            tmp.replace(self._state_path)
        except OSError as e:
            log.warning("Failed to persist active external mode marker %s: %s", self._state_path, e)

    def _read_persisted_active_marker(self) -> Optional[str]:
        try:
            if not self._state_path.exists():
                return None
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            mid = data.get("active_mode_id")
            return str(mid) if isinstance(mid, str) and mid else None
        except Exception as e:  # noqa: BLE001
            log.warning("Failed to read active external mode marker %s: %s", self._state_path, e)
            return None

    def _set_active_locked(self, mode_id: Optional[str]) -> None:
        self._active_mode_id = mode_id
        if not mode_id:
            self._active_pair = (None, None)
            self._persist_active_marker(None)
        else:
            spec = self._modes.get(mode_id)
            self._active_pair = (mode_id, spec.name if spec else mode_id)
            self._persist_active_marker(mode_id if (spec and spec.requires_release) else None)

    @property
    def load_error(self) -> Optional[str]:
        with self._lock:
            return self._load_error

    def active_info(self) -> tuple[Optional[str], Optional[str]]:
        """Lock-free accessor used by Controller.snapshot()."""
        return self._active_pair

    def reconcile_on_startup(self) -> None:
        """Detect running or previously active exclusive external modes before probing USB.

        Must be called before ``Controller.run()`` starts the hardware supervisor
        so a restarted server never competes for the serial port with an active
        external workload.
        """
        with self._lock:
            exclusive_specs = [s for s in self._modes.values() if s.requires_release]
            persisted_id = self._read_persisted_active_marker()

        # 1) Live probe all exclusive modes (outside lock)
        for spec in exclusive_specs:
            running, _, _ = self._probe_running(spec)
            if running is True:
                with self._lock:
                    self._set_active_locked(spec.id)
                    self._controller.enter_released_on_boot(
                        reason=f"启动检测到外挂模式「{spec.name}」正在运行，已保持串口让权态"
                    )
                log.warning("Startup detected running external mode %s; keeping controller released", spec.id)
                return

        # 2) Fail-closed if a persisted exclusive mode was active before restart
        #    and we could NOT confirm it is stopped (probe returned None).
        if persisted_id:
            with self._lock:
                spec = self._modes.get(persisted_id)
            if spec is not None and spec.requires_release:
                running, _, _ = self._probe_running(spec)
                if running is False:
                    with self._lock:
                        self._persist_active_marker(None)
                    return
                with self._lock:
                    self._set_active_locked(spec.id)
                    self._controller.enter_released_on_boot(
                        reason=f"重启前外挂模式「{spec.name}」未确认停止，已保持让权态以防串口冲突"
                    )
                log.warning(
                    "Startup found unconfirmed persisted external mode %s; keeping controller released",
                    spec.id,
                )
            else:
                with self._lock:
                    self._persist_active_marker(None)

    def reload(self, strict: bool = True) -> list[ExternalModeSpec]:
        with self._lock:
            if strict and self._active_mode_id is not None:
                active = self._modes.get(self._active_mode_id)
                label = active.name if active else self._active_mode_id
                raise ExternalModeError(
                    f"外挂模式「{label}」正在运行，请先停止后再重载配置",
                    status_code=409,
                )
            try:
                specs = load_external_modes(self._config_path)
            except Exception as e:  # noqa: BLE001
                self._load_error = str(e)
                log.warning("Failed to load external modes from %s: %s", self._config_path, e)
                if strict:
                    raise ExternalModeError(f"外挂模式配置解析失败: {e}", status_code=400) from e
                return list(self._modes.values())
            self._modes = {s.id: s for s in specs}
            self._load_error = None
            if self._active_mode_id and self._active_mode_id not in self._modes:
                self._set_active_locked(None)
            elif self._active_mode_id:
                self._set_active_locked(self._active_mode_id)
            log.info(
                "Loaded %d external mode(s) from %s",
                len(self._modes),
                self._config_path,
            )
            return specs

    # ------------------------------------------------------------------
    # Low-level transport invocations
    # ------------------------------------------------------------------

    @staticmethod
    def _http_json(
        method: str,
        url: str,
        timeout_s: float,
        headers: dict[str, str],
        payload: Optional[dict[str, Any]] = None,
    ) -> tuple[int, Any]:
        body = None
        req_headers = {"Accept": "application/json", **headers}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                status = resp.status
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return status, {}
                try:
                    return status, json.loads(raw)
                except json.JSONDecodeError:
                    return status, {"raw": raw}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace").strip()
            raise ExternalModeError(
                f"HTTP {e.code} from {url}: {detail or e.reason}",
                status_code=502,
            ) from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ExternalModeError(f"无法连接外部服务 {url}: {e}", status_code=502) from e

    @staticmethod
    def _run_command(
        argv: list[str],
        cwd: Optional[str],
        timeout_s: float,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                argv,
                shell=False,
                cwd=cwd,
                timeout=timeout_s,
                capture_output=True,
                text=True,
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            raise ExternalModeError(f"外部命令执行超时 ({timeout_s:.1f}s)", status_code=504) from e
        except OSError as e:
            raise ExternalModeError(f"外部命令无法启动: {e}", status_code=502) from e

    def _probe_running(
        self, spec: ExternalModeSpec
    ) -> tuple[Optional[bool], Optional[str], Optional[str]]:
        """Fail-closed status probe returning ``(running_or_none, detail, dynamic_ui_url)``.

        Returns ``False`` ONLY when the external service explicitly reports
        ``{"running": false}`` or ``status_cmd`` exits cleanly with non-zero.
        Timeouts, HTTP 5xx, connection errors, and OS/subprocess failures return
        ``None`` (unknown) so safety gates fail closed instead of reclaiming serial
        ports from a hung or overloaded external workload.
        """
        if spec.status_url:
            try:
                _, data = self._http_json(
                    "GET",
                    spec.status_url,
                    timeout_s=min(spec.timeout_s, 3.0),
                    headers=spec.headers,
                )
                if isinstance(data, dict):
                    running = bool(data["running"]) if "running" in data else True
                    detail = str(data["detail"]) if data.get("detail") is not None else None
                    ui_url = _sanitize_dynamic_url(data.get("ui_url"), spec.id)
                    return running, detail, ui_url
                return True, None, None
            except ExternalModeError as e:
                return None, f"状态不可达（未确认已停止）: {e}", None

        if spec.status_cmd:
            try:
                proc = self._run_command(
                    spec.status_cmd,
                    spec.cwd,
                    timeout_s=min(spec.timeout_s, 3.0),
                )
                detail = (proc.stdout or proc.stderr or "").strip() or None
                return proc.returncode == 0, detail, None
            except ExternalModeError as e:
                return None, f"状态探测失败（未确认已停止）: {e}", None

        return None, None, None

    def _invoke_action(self, spec: ExternalModeSpec, action: Literal["start", "stop"]) -> None:
        verb = "启动" if action == "start" else "停止"
        if spec.kind == "webhook":
            url = spec.start_url if action == "start" else spec.stop_url
            extra = spec.start_payload if action == "start" else spec.stop_payload
            assert url is not None
            payload = {"mode_id": spec.id, "action": action, **extra}
            self._http_json("POST", url, spec.timeout_s, spec.headers, payload)
        else:
            argv = spec.start_cmd if action == "start" else spec.stop_cmd
            assert argv is not None
            proc = self._run_command(argv, spec.cwd, spec.timeout_s)
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
                raise ExternalModeError(f"{verb}外部模式「{spec.name}」失败: {msg}", status_code=502)

    def _wait_until_stopped(self, spec: ExternalModeSpec) -> None:
        if not spec.status_url and not spec.status_cmd:
            return
        deadline = time.monotonic() + spec.stop_poll_timeout_s
        while True:
            running, detail, _ = self._probe_running(spec)
            if running is False:
                return
            if time.monotonic() >= deadline:
                suffix = f"（{detail}）" if detail else ""
                raise ExternalModeError(
                    f"外部模式「{spec.name}」在 {spec.stop_poll_timeout_s:.1f}s 内未确认停止，拒绝收回串口以避免冲突{suffix}",
                    status_code=409,
                )
            time.sleep(0.25)

    def _build_status_dict(
        self,
        spec: ExternalModeSpec,
        active: bool,
        last_error: Optional[str],
        probe_result: tuple[Optional[bool], Optional[str], Optional[str]] = (None, None, None),
    ) -> dict[str, Any]:
        running, detail, dynamic_ui = probe_result
        if active and running is False and not detail:
            detail = "外部进程已退出，可收回机械臂控制权"
        effective_running = running if running is not None else active
        return {
            "id": spec.id,
            "name": spec.name,
            "description": spec.description,
            "kind": spec.kind,
            "requires_release": spec.requires_release,
            "ui_url": dynamic_ui or spec.ui_url,
            "active": active,
            "running": effective_running,
            "detail": detail,
            "last_error": last_error,
        }

    def _mode_status_dict(self, spec: ExternalModeSpec, probe: bool) -> dict[str, Any]:
        probe_result = self._probe_running(spec) if probe else (None, None, None)
        return self._build_status_dict(
            spec,
            active=(self._active_mode_id == spec.id),
            last_error=self._last_errors.get(spec.id),
            probe_result=probe_result,
        )

    def _guard_manual_claim_locked(self, force: bool = False) -> None:
        mid = self._active_mode_id
        if not mid:
            return
        spec = self._modes.get(mid)
        if spec is None:
            self._set_active_locked(None)
            return
        if not spec.requires_release:
            return
        if force:
            log.warning("Force-reclaiming hardware from active external mode %s", mid)
            self._set_active_locked(None)
            return
        running, detail, _ = self._probe_running(spec)
        if running is False:
            log.info("Active external mode %s already exited; allowing hardware claim", mid)
            self._set_active_locked(None)
            return
        suffix = f"（{detail}）" if detail else ""
        raise ExternalModeError(
            f"外挂模式「{spec.name}」仍在占用机械臂或无法确认已退出{suffix}，请先停止该外挂模式再收回硬件",
            status_code=409,
        )

    # ------------------------------------------------------------------
    # Public operations
    # ------------------------------------------------------------------

    def list_statuses(self, probe: bool = True) -> list[dict[str, Any]]:
        with self._lock:
            specs = list(self._modes.values())
        probed = [self._probe_running(spec) if probe else (None, None, None) for spec in specs]
        with self._lock:
            return [
                self._build_status_dict(
                    spec,
                    active=(self._active_mode_id == spec.id),
                    last_error=self._last_errors.get(spec.id),
                    probe_result=probe_res,
                )
                for spec, probe_res in zip(specs, probed)
            ]

    def start_mode(self, mode_id: str) -> dict[str, Any]:
        with self._lock:
            spec = self._modes.get(mode_id)
            if spec is None:
                raise ExternalModeError(f"未找到外挂模式: {mode_id}", status_code=404)

            if self._active_mode_id and self._active_mode_id != mode_id:
                other = self._modes.get(self._active_mode_id)
                if other is not None:
                    running, _, _ = self._probe_running(other)
                    if running is False:
                        self._set_active_locked(None)
                    else:
                        raise ExternalModeError(
                            f"外挂模式「{other.name}」正在运行，请先停止后再切换",
                            status_code=409,
                        )

            if self._active_mode_id == mode_id:
                running, _, _ = self._probe_running(spec)
                if running is not False:
                    return {
                        "mode": self._mode_status_dict(spec, probe=False),
                        "snapshot": self._controller.snapshot(),
                    }

            if spec.requires_release:
                if self._controller.mode != "released":
                    try:
                        self._controller.release_hardware()
                    except ControllerError as e:
                        self._last_errors[mode_id] = str(e)
                        raise ExternalModeError(f"让出硬件失败，已中止启动: {e}", status_code=409) from e

            try:
                self._invoke_action(spec, "start")
            except ExternalModeError as e:
                self._last_errors[mode_id] = str(e)
                log.error("External mode %s start failed: %s", mode_id, e)
                raise

            self._set_active_locked(mode_id)
            self._last_errors.pop(mode_id, None)
            log.info("External mode activated: %s (%s)", spec.id, spec.name)
            return {
                "mode": self._mode_status_dict(spec, probe=False),
                "snapshot": self._controller.snapshot(),
            }

    def stop_mode(self, mode_id: Optional[str] = None, reclaim: bool = True) -> dict[str, Any]:
        with self._lock:
            target_id = mode_id or self._active_mode_id
            if not target_id:
                raise ExternalModeError("当前没有运行中的外挂模式", status_code=409)
            spec = self._modes.get(target_id)
            if spec is None:
                raise ExternalModeError(f"未找到外挂模式: {target_id}", status_code=404)

            try:
                self._invoke_action(spec, "stop")
                self._wait_until_stopped(spec)
            except ExternalModeError as e:
                self._last_errors[target_id] = str(e)
                log.error("External mode %s stop failed: %s", target_id, e)
                raise

            if self._active_mode_id == target_id:
                self._set_active_locked(None)
            self._last_errors.pop(target_id, None)

            # Only reclaim hardware when no other exclusive external mode owns the arm.
            if reclaim and spec.requires_release and self._controller.mode == "released":
                if self._active_mode_id is None:
                    self._controller.claim_hardware()
                else:
                    other = self._modes.get(self._active_mode_id)
                    other_name = other.name if other else self._active_mode_id
                    log.warning(
                        "Skipping hardware reclaim after stopping inactive mode %s because %s is active",
                        target_id,
                        other_name,
                    )

            log.info("External mode stopped: %s (reclaim=%s)", spec.id, reclaim)
            return {
                "mode": self._mode_status_dict(spec, probe=False),
                "snapshot": self._controller.snapshot(),
            }

    def claim_hardware_guarded(self, force: bool = False) -> dict[str, Any]:
        """Atomically verify no exclusive external mode is running, then reclaim hardware."""
        with self._lock:
            self._guard_manual_claim_locked(force=force)
            return self._controller.claim_hardware()
