# AGENTS.md

`rebot-teleop-interact` — pure joint-space standby-first teleop, recording, playback, and external-mode handoff workbench for a **Seeed B601-DM 7-axis slave arm** (DM4340/DM4310 over USB-CAN) and an optional **reBot Arm 102 / PiPER Mate leader arm** (FashionStar UART over CH340). Single-process FastAPI backend serving a React SPA at `/`, REST at `/api/*`, and 10 Hz state snapshots over `/ws`.

## Commands

```bash
# Backend (macOS or headless UI dev, skips serial I/O)
REBOT_MOCK=1 uv run uvicorn backend.app:app --reload --port 8000

# Backend (Linux with real hardware)
uv run uvicorn backend.app:app --reload --port 8000

# Backend test suite (Python 3.12, offline, skips browser e2e by default)
uv run pytest -v tests/

# Full-stack browser E2E suite (requires built frontend/dist + Playwright + Chromium)
uv run --group e2e pytest -v -m e2e tests/test_e2e_browser.py

# Frontend dev (proxies /api and /ws to :8000)
cd frontend && npm install && npm run dev

# Frontend typecheck and production build (output served by FastAPI)
cd frontend && npm run build

# Import recordings from LeRobot JSON format (add --dry-run to inspect first)
uv run python scripts/import_lerobot_recordings.py <src_dir> --dest ./recordings
```

## Context Pointers

- Read `docs/architecture.md` for product scope vs `Seeed-Solution/rebot-armd` and the external-mode plugin contract (`backend/external_modes.py`).
- Read `docs/standby-auto-online-plan.md` when changing the state machine, hot-plug flow, safety thresholds, boot auto-play, or hardware release/claim.
- Read `docs/showroom/contract.md` and `docs/showroom/acceptance.md` when changing auth (`backend/auth.py`), action keys, `/api/trigger`, `/api/runs/{run_id}`, or pinned serial port behavior.
- Read `backend/config.py` for the full environment variable list and defaults.
- Read `backend/app.py` for REST and WebSocket endpoints.
- Read `backend/models.py` and `frontend/src/modeStyle.ts` when adding or renaming a controller mode.

## Architecture

### Threads and Lock Order

Three threads share `Controller` (`backend/controller.py`): FastAPI request handlers, the control loop (`Controller.run()`, default 30 Hz), and the hardware supervisor (`_hardware_supervisor_loop()`, default 1.5 s).

Acquire locks strictly in this order to avoid deadlocks:

1. `external_modes._lock` (RLock): serializes external-mode start/stop/reload and guarded hardware claim (`backend/external_modes.py`).
2. `controller._probe_lock` (RLock): serializes discovery, `release_hardware()`, `claim_hardware()`, and `cleanup()`.
3. `controller.lock` (RLock): guards mutable controller fields; keep critical sections short and release it before blocking serial I/O.
4. `slave._io_lock` (RLock): serializes every CAN/serial operation on `SlaveArm`.

`Controller.snapshot()` reads active external mode info via a lock-free atomic tuple outside `controller.lock`.

`SnapshotHub` (`backend/app.py`) fans out snapshots from the control thread via `loop.call_soon_threadsafe` into per-client `asyncio.Queue(maxsize=8)`; full queues drop frames rather than stall control.

### Mode State Machine

Nine `ControllerMode` literals (`backend/models.py`): `offline`, `standby`, `paused`, `released`, `follow`, `record`, `transition`, `playback`, `return_to_follow`. Adding a mode requires updating `backend/models.py`, `Controller.run()` in `backend/controller.py`, `frontend/src/modeStyle.ts`, and `frontend/src/components/StageMain.tsx`.

- Startup enters `offline` and never crashes on missing USB hardware. When the slave arm verifies real CAN replies, it transitions to `standby` (holding its measured pose).
- Playback (`once`, `loop`, and queued playlists) runs with only the slave arm connected. Leader arm presence unlocks `follow` and `record`.
- `once` playback returns to `follow` only when started from `follow` and the leader is still connected; otherwise it returns to `standby`.

### Hardware Drivers and Port Detection

- Slave (`SlaveArm` in `backend/controller.py` + `backend/u2can/DM_CAN.py`): HDSC CDC or CH343 serial bridge (`921600` bps). Joints 1-6 use `Control_Type.POS_VEL`; joint 7 (gripper, CAN `0x07/0x17`) uses `Control_Type.Torque_Pos` with configurable `REBOT_GRIPPER_FORCE` (default `350`).
- Master (`PiPER_MateAgilex` in `backend/pipermate.py`): CH340 (`1a86:7523`). Disambiguates multiple CH340 devices using a read-only `id=0` angle query (`probe_master_port`) with 15 s failure cooldown, probing `1_000_000` bps then `115_200` bps (override with `MASTER_BAUDRATE`).
- Linux-only dependency: `backend/controller.py` imports `fcntl` for optional cross-process `REBOT_MODE_LOCK_PATH` locking.

## Safety Invariants

Preserve all of these on every change:

1. **No physical motion without on-site supervision**: run tests with `REBOT_MOCK=1` or mocked serial drivers; never send commands to real motors during unattended work.
2. **Real CAN verification on attach**: `SlaveArm.setup()` marks `state_q = NaN` and requires genuine CAN replies from all 6 arm joints before enabling torque, preventing silent zero-pose snaps when 24 V power is off.
3. **Zero-free safety gate**: `_apply_safety()` runs across all motion modes (`follow`, `record`, `transition`, `playback`, `return_to_follow`). Incomplete or non-finite arm joints abort into `paused` instead of substituting `0.0`.
4. **Non-stalling health check**: during active motion (`send_joint_states()` running), `SlaveArm.check_health()` checks passive feedback timestamps updated by `control_Pos_Vel()` rather than running blocking `refresh_motor_status()` loops. Active polling runs only while idle.
5. **Emergency-stop lockout**: `paused` rejects motion, homing, standby, and hardware release until explicit `resume()`. Disconnect/reconnect never clears `paused`.
6. **Verified home before torque disable**: `disable_at_home()` confirms all 6 gravity-bearing arm joints (`ARM_JOINTS`) are within `HOME_POSITION_TOLERANCE_RAD` before disabling torque. Exclude `gripper` from this check so a missing or mechanically stopped gripper cannot block arm release.
7. **Read-only leader probing**: `probe_master_port()` must keep `dtr=False, rts=False` and never unlock servos or send broadcast `0xFF` resets.
8. **Safe external-mode handoff**: external modes (`backend/external_modes.py`) are loaded strictly from server-side config (`REBOT_EXTERNAL_MODES_FILE`, never writable via HTTP; `command` uses argv with `shell=False`). Exclusive modes must release hardware before starting, and manual or automatic hardware reclaim must be refused if the external mode fails to stop or still reports running.

## Storage and Frontend Contracts

- Actions live in `recordings/actions/<uuid>.json` (atomic `.tmp` rename, sorted by ISO-8601 `created_at`). Settings live in `recordings/settings.json`. Legacy `recordings/slot_<N>.json` files auto-import once when `actions/` is empty. Built-in default actions live in `backend/seed_actions/` and are seeded once on an empty library unless `recordings/.seeded_defaults` exists (controlled by `REBOT_SEED_DEFAULT_ACTIONS`, default `1`).
- Frontend uses React + Vite + TypeScript + Tailwind utility classes and custom tokens in `frontend/src/index.css` (no DaisyUI).
- `frontend/src/useWs.ts` is the sole state source and computes `elapsed` from `snapshot.ts` relative to the mode/action start; keep this contract when extending snapshots.

## Deployment Gotchas

- `deploy/docker-compose.yml` binds `/dev:/dev` for live USB hot-plug and pins `device_cgroup_rules` to char majors `188` (CH340), `166` (CDC ACM), and `170` (CH343). Verify host majors with `ls -l /dev/ttyUSB* /dev/ttyACM*` on a new kernel.
- **Ubuntu 22.04 / JetPack 6.2 `brltty` CH340 hijack**: `brltty` udev rules claim USB `1a86:7523` (leader arm CH340) and unbind `ch341`, leaving `lsusb -t` showing `Driver=` and no `/dev/ttyUSB*`. Remove it with `sudo apt-get remove --purge -y brltty && sudo udevadm control --reload-rules` (avoid `apt autoremove` on JetPack), then replug or toggle `/sys/bus/usb/devices/<dev>/authorized` `0`→`1` and verify `/dev/ttyUSB*` binds to `ch341`.
- `deploy/docker-compose.showroom.yml` overrides the base stack for exhibition deployments (`nice -10` + `SYS_NICE`, pinned `SLAVE_PORT`, `MASTER_PORT=none`, `REBOT_REQUIRE_AUTH=1`, boot auto-play disabled).
- Keep `../frontend/dist` out of docker-compose volume mounts so the host does not mask the Stage-1 image build.
- Mount FastAPI `StaticFiles` at `/` last in `build_app()` so `/api/*` and `/ws` always take precedence; register `AuthMiddleware` (`backend/auth.py`) after CORS/routes so it wraps every HTTP and WebSocket request outermost.

## Testing Layers (L1 / L2 / L3)

- **L1 — Contract / BDD**: assert public HTTP/WS APIs, protocols, safety invariants, and zero browser console/page errors; couple checks to user-visible contracts rather than private methods or internal CSS classes.
- **L2 — Golden Eval (`@pytest.mark.golden`)**: evaluate physical motion-quality metrics on fixed trajectories and boundary cases so better algorithms pass unchanged.
- **L3 — Sanity Bounds (`tests/test_config_sanity.py`)**: verify config, env-var, Compose, and Dockerfile validity within safe physical and security bounds; assert acceptable ranges rather than exact tuning defaults.
