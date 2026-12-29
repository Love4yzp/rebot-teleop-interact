# Architecture & Scope: `rebot-teleop-interact`

## Product Positioning

`rebot-teleop-interact` is a **pure joint-space teleoperation, recording, show-loop playback, and external-mode handoff workbench** for the **Seeed B601-DM** follower arm and optional **reBot Arm 102 (PiPER Mate)** leader arm.

It is intentionally scoped as the **zero-calibration, zero-vision** counterpart to [`Seeed-Solution/rebot-armd`](https://github.com/Seeed-Solution/rebot-armd):

| Dimension | `rebot-teleop-interact` (this repo) | `Seeed-Solution/rebot-armd` |
|---|---|---|
| Control space | **Pure joint space** (7-axis angles, limits, slew & spike safety) | Joint + **Cartesian space** (URDF FK/IK, workspace/keepout, dynamics) |
| Primary use cases | Physical leader-follower teleop, quick show-loop recording & replay, unattended boot auto-play, safe hardware handoff | Vision-guided grasping, gravity-compensation hand-guiding, calibration wizard, AI Agent / MCP actions, policy runtime |
| Setup friction | Plug in USB-CAN (+ optional leader USB), open browser — no camera, URDF, or calibration required | Requires camera/arm profile & calibration for Cartesian/vision features |
| Explicit non-goals | **No** camera streaming, YOLO/ArUco, hand-eye calibration, URDF/IK, LLM/MCP, or voice grasping inside this repo | Does not implement physical leader-follower teleop or kiosk boot auto-play |

## External Mode Plugin Contract

Exhibition or vehicle hosts frequently share one physical B601-DM arm with heavier, GPU/camera-dependent projects (e.g. `voice-rebot-arm` or hand-eye calibration). Instead of embedding private demos into this repo—or forcing operators to write ad-hoc wrapper services—`rebot-teleop-interact` loads an optional **read-only server-side config file**:

- Path: `REBOT_EXTERNAL_MODES_FILE` (defaults to `<recordings_dir>/external_modes.json`).
- If the file is absent, the registry is empty and the UI stays pure teleop/playback.
- Configuration is **never writable over HTTP**, preventing remote command injection.
- See [external_modes.example.json](../deploy/external_modes.example.json) for a ready-to-adapt template.

### Supported Plugin Drivers

1. **`webhook` (recommended for Docker deployments)**
   - Calls `POST start_url`, `POST stop_url`, and optional `GET status_url` (`{"running": bool, "detail"?: str, "ui_url"?: str}`).
   - Keeps the container unprivileged (no `/var/run/docker.sock` mount).
2. **`command` (for native Linux host deployments)**
   - Executes `start_cmd`, `stop_cmd`, and optional `status_cmd` (exit `0` = running) directly as `argv` arrays (`shell=False`).

### Handoff & Safety Invariants

Lock acquisition order across the backend is strictly:

1. `ExternalModeManager._lock`
2. `Controller._probe_lock`
3. `Controller.lock`
4. `SlaveArm._io_lock`

(`Controller.snapshot()` reads the active external mode ID/name from a lock-free atomic pair outside `Controller.lock`.)

Every exclusive external mode (`requires_release: true`, the default) follows this atomic handoff sequence:

1. **Start (`POST /api/external-modes/{id}/start`)**:
   - Rejects if another external mode is currently active and not confirmed stopped (`409`).
   - Calls `controller.release_hardware()` first (enforces E-stop lockout, homes arm safely, verifies 6 arm joints at home, disables torque, closes serial ports, releases optional `REBOT_MODE_LOCK_PATH` flock). Any failure aborts **before** invoking the external plugin.
   - Invokes external `start`. If external `start` fails, the controller remains safely in `released` with the error recorded (never blindly re-opening serial ports while an external process may be partially started).
2. **Stop (`POST /api/external-modes/{id}/stop`)**:
   - Invokes external `stop`.
   - If `status_url` or `status_cmd` is configured, polls until `running == false` (up to `stop_poll_timeout_s`). Probes are **fail-closed**: HTTP 5xx, timeouts, and unreachable endpoints return `unknown`, never `false`. Timeout refuses `claim_hardware()` (`409`).
   - Clears active external mode and, only when `reclaim: true` (default) and no other external mode remains active, calls `controller.claim_hardware()` to auto-reconnect back into `standby`.
3. **Startup Reconciliation & Manual Claim Guard**:
   - On server startup (before the hardware supervisor probes USB), `reconcile_on_startup()` checks live exclusive modes and the persisted active marker (`.active_external_mode.json`); if an exclusive external mode is running or unconfirmed after restart, the controller boots directly into `released` so it never races an external workload for `/dev/ttyACM*`.
   - `POST /api/hardware/claim` atomically refuses reclaim (`409`) while an active exclusive mode is running or unconfirmed, unless explicitly overridden with `{"force": true}` after on-site verification.

## Showroom Headless Control Plane & Auth

For unattended voice/button triggering, `backend/auth.py` wraps the FastAPI app as the outermost ASGI middleware (default-deny on `/api/*`, `/ws`, `/docs`, `/redoc`, `/openapi.json`; `REBOT_TRIGGER_TOKEN` restricted to the 4 exact trigger routes; HMAC-derived `HttpOnly; SameSite=Strict` cookies with Origin checks for browser admin sessions; `auth_mode=open` when both tokens are unset).

`Controller.trigger_action()` resolves actions strictly by unique `Action.key`, checks the bounded in-memory idempotency table (`request_id`) before arm state, and executes a lock-ordered two-phase reservation (reserve under `controller.lock` → enable torque and read measured pose outside `controller.lock` → re-verify reservation and commit under `controller.lock`). Triggered runs auto-home before starting when any arm joint exceeds `0.08 rad`, execute `once`, and auto-home afterward (keeping gripper value and torque) through phases `homing_start` → `approach` → `playing` → `homing_end`; `completed` is recorded only after the final homing send succeeds. Explicit `SLAVE_PORT`/`MASTER_PORT` values never fall back to serial scanning, and `MASTER_PORT=none` disables leader probing completely. See [showroom/contract.md](showroom/contract.md) and [showroom/acceptance.md](showroom/acceptance.md).
