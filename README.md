# rebot-teleop-interact

Seeed B601-DM 7 轴机械臂的**纯关节空间**遥操、动作录放、展台巡展与外挂模式交接控制台，配套可选的 reBot Arm 102（PiPER Mate）主臂用于物理示教。

> **与 [`Seeed-Solution/rebot-armd`](https://github.com/Seeed-Solution/rebot-armd) 的边界**：`rebot-armd` 面向视觉抓取、重力补偿、标定与 Agent/算法控制；`rebot-teleop-interact` 专注**免标定、免视觉、插 USB 即用的物理主从遥操与动作展示**，核心不内置相机/视觉/语音/IK，需要语音抓取或手眼标定时通过声明式**外挂模式接口**安全交接串口。详见 [docs/architecture.md](docs/architecture.md)。

服务采用待机优先与自动上线架构：只要从臂接电连上主机，无需连接主臂即可直接通过浏览器点播、排队或循环播放动作；插上主臂后自动解锁遥操与录制。

支持任意 x86_64 / ARM64 Linux 主机（Docker 或原生部署），Web UI 通过局域网任意浏览器访问。

## 核心能力

- 待机优先与只接从臂回放：开机进入 `offline`，检测到从臂真实电机反馈后自动上线到 `standby`，不依赖主臂即可单次、循环或队列播放动作。
- 主从臂热插拔与双波特率探测：后台每 1.5 秒巡检串口。从臂走 HDSC CDC / CH343；主臂走只读舵机握手，自动分辨多路 CH340，并依次探测 `1 Mbps` 与 `115200` 波特率。
- 全模式物理安全门禁：遥操、录制、过渡、回放和回归全部经过限位裁剪、角速度限幅和突跳检测；急停进入 `paused` 锁定态，断线重连不会解除，必须人工点击解除锁定。
- 回零验证卸力：一键回零失能先平滑回到零位，读取 6 个臂关节实际角度确认到位后才关闭力矩；未确认到位时保持使能并锁进 `paused`。
- 声明式外挂模式交接（External Modes）：在 `recordings/external_modes.json`（或 `REBOT_EXTERNAL_MODES_FILE`）中配置外部项目（如语音视觉抓取、手眼标定，支持 `webhook` 与原生 `command` 两种接入方式），前端自动渲染一键切换入口，按 `回零失能关串口 → 启动外挂 → 确认停止 → 收回串口` 原子交接，无需修改本仓代码或另写切换壳。
- LeRobot 动作导入：内置 `scripts/import_lerobot_recordings.py`，可把 `lerobot-demo` 的角度制 JSON 批量转换并校验后导入动作库。

## 展厅三步部署

展厅场景（与 OpenVoiceStream 语音服务通过 HTTP + Bearer 令牌解耦）优先使用 `deploy/showroom.sh`；需要手工排障时再用下方「快速部署」和 `deploy/docker-compose.showroom.yml`。

1. **机械臂端**：运行 `deploy/showroom.sh setup`（需 Docker Compose `>= 2.24.4`，交互选择 `/dev/serial/by-id/...` 并生成 `600` 权限 `.env.showroom`，密钥不打印），清场且确认物理急停触手可及后运行 `deploy/showroom.sh up`（非交互传 `--confirm-safety`）。
2. **语音端**：在语音仓运行 `deploy/showroom/showroom.sh setup --arm-env <机械臂 .env.showroom>` 自动识别 J4012 / RK3576 并导入 `REBOT_TRIGGER_TOKEN`，再运行 `deploy/showroom/showroom.sh up`（若启用 Reachy，先在宿主机单独启动 `reachy-mini-daemon --no-media`）。
3. **录制与联调**：打开 `http://<主机IP>:5000` 录制动作、填写 `key` 和触发口令，等待约 10 秒后用 `deploy/showroom/showroom.sh status` 确认服务正常并测试触发与停止（语音「停止」不能替代物理急停）。

常用子命令：`deploy/showroom.sh setup | record | exhibit | up | down | status | logs`（`down` 不会带 `-v`，保留 `recordings/`）。

**录制 → 恢复展示（启用/关闭主臂）**

- `setup` 默认写入 `MASTER_PORT=none`（无头展示模式）。需要用主臂录制动作时：
  1. **录制**：`deploy/showroom.sh record`（可交互选择 `/dev/serial/by-id/...` 或传 `--master-port <路径>`；只修改 `MASTER_PORT`，不丢其他配置），然后重新运行 `deploy/showroom.sh up` 生效。
  2. **登录网页**：`deploy/showroom.sh` 不会在终端打印密钥。本地查看 `REBOT_ADMIN_TOKEN`：
     ```bash
     grep '^REBOT_ADMIN_TOKEN=' deploy/.env.showroom | cut -d= -f2-
     ```
     （不要把令牌贴进聊天记录或日志。）
  3. **恢复展示**：录完后在网页回零失能，运行 `deploy/showroom.sh exhibit` 将 `MASTER_PORT` 恢复为 `none`，再重新运行 `deploy/showroom.sh up` 生效。

---

## 快速部署（Linux + Docker，手工备用）

### 1. 确认宿主机串口 major 号

```bash
ls -lL /dev/ttyUSB* /dev/ttyACM* /dev/ttyCH343* /dev/serial/by-id/* 2>/dev/null
```

常见设备号为 `188`（CH340 主臂）、`166`（HDSC CDC 从臂）、`170`（CH343）。如果目标主机内核分配了其他 major 号，同步修改 `deploy/docker-compose.yml` 中的 `device_cgroup_rules`。

### 2. 导入已有动作（可选）

如果机器上有历史 `lerobot-demo` 录制文件，先做一次转换预览，确认无异常后再写入 `recordings/`：

```bash
uv run python scripts/import_lerobot_recordings.py ~/lerobot-demo/recordings --dry-run
uv run python scripts/import_lerobot_recordings.py ~/lerobot-demo/recordings --dest ./recordings
```

### 3. 启动容器

```bash
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml logs -f
```

默认对外端口为 `5000`（可用 `REBOT_PORT` 覆盖），在局域网浏览器打开：

```text
http://<主机IP>:5000
```

## 基本操作

1. 从臂上电并接入 USB 后，页面自动从离线切到待机，右侧动作库可以直接点播、循环或勾选多个动作组成队列播放。
2. 需要遥操或录新动作时，插上主臂并上电，1.5 秒内自动点亮遥操与录制入口；遥操中拔掉主臂会安全退回待机，播放中拔掉主臂不受影响。
3. 任何运动过程中按页面急停键或键盘 `Esc` 会立刻锁定在当前姿态（`paused`）；排除现场问题后点击「解除锁定」回到待机。
4. 收工或准备搬运时点击「回零失能」，机械臂缓慢回零并确认到位后卸力；下次点播任意动作会自动重新使能并平滑过渡起步。
5. 需要把机械臂交给语音抓取、手眼标定等外挂项目时：
   - 若已配置 `recordings/external_modes.json`（参考 [deploy/external_modes.example.json](deploy/external_modes.example.json)），直接在主舞台「外挂扩展模式」点「切换」，服务会自动回零失能、关串口并拉起对应外挂；用完点击「停止外挂并收回机械臂」。
   - 若未配置外挂清单，也可点击底部「让出硬件」手动释出串口，用完点击「收回硬件」。

## 架构概览

```text
Browser (React + TypeScript + Tailwind SPA)
   │  REST /api/*  &  WebSocket /ws (10 Hz)
   ▼
FastAPI (backend/app.py)
   ├─ Control Thread (default 30 Hz, backend/controller.py)
   │    ├─ Master read (optional CH340 / FashionStar UART)
   │    ├─ Safety Gate (limits + slew + spike + NaN reject)
   │    └─ Slave write (HDSC CDC / DM_CAN 7-axis)
   └─ Hardware Supervisor Thread (1.5 s)
        ├─ Idle active CAN health check / active-motion passive feedback check
        └─ Hot-plug discovery & safe fallback
```

## 常用环境变量

完整定义见 `backend/config.py`，均可在 `deploy/docker-compose.yml` 中配置：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `REBOT_PORT` | `5000` | Docker 宿主机映射端口 |
| `SLAVE_PORT` | 自动探测 | 指定从臂串口（如 `/dev/rebot-slave`） |
| `MASTER_PORT` | 自动探测 | 指定主臂串口（如 `/dev/rebot-master`） |
| `MASTER_BAUDRATE` | 自动探测 | 指定主臂波特率；留空依次探测 `1000000` 与 `115200` |
| `REBOT_BAUDRATE` | `921600` | 从臂 USB-CAN 串口波特率 |
| `REBOT_GRIPPER` | `1` | 是否启用夹爪映射 |
| `REBOT_GRIPPER_FORCE` | `350` | 夹爪力控电流上限（范围 `50`-`5000`） |
| `REBOT_UPDATE_HZ` | `30` | 控制循环频率 |
| `REBOT_TRANSITION_TIME` | `0.6` | 播放前过渡到动作首帧的最短时间（秒） |
| `REBOT_FOLLOW_TRANSITION_TIME` | `1.5` | 待机进入遥操的最短平滑时间（秒） |
| `REBOT_RETURN_TIME` | `2.0` | 从遥操发起的单次播放结束后滑回主臂的时长（秒） |
| `REBOT_SAFETY_DEFAULT` | `1` | 启动时默认开启安全限幅与突跳保护 |
| `REBOT_AUTO_PLAY_ACTION` | 空 | 可选，冷启动首次上线自动循环播放的动作 ID 或名称 |
| `REBOT_DISABLE_AUTO_PLAY` | `0` | 设为 `1` 时硬关闭自动播放，优先级高于 `REBOT_AUTO_PLAY_ACTION` 与 `recordings/settings.json`（展厅覆盖默认开启） |
| `REBOT_AUTO_PLAY_DELAY` | `3.0` | 自动巡展启动前倒计时（秒） |
| `REBOT_MODE_LOCK_PATH` | 空 | 可选，与外部程序共享的 `flock` 文件路径 |
| `REBOT_EXTERNAL_MODES_FILE` | `<recordings>/external_modes.json` | 可选，声明式外挂模式配置文件路径（文件不存在时自动忽略） |
| `REBOT_RECORDINGS_DIR` | `./recordings` | 动作库与设置文件存储目录 |
| `REBOT_MOCK` | `0` | 设为 `1` 启动纯内存模拟硬件，用于 macOS 与前端联调 |
| `REBOT_TRIGGER_TOKEN` | 空 | 可选，仅允许调用 5 条触发路由（`POST /api/trigger`、`GET /api/runs/{run_id}`、`POST /api/actions/stop`、`GET /api/state`、`GET /api/catalog`） |
| `REBOT_ADMIN_TOKEN` | 空 | 可选，管理端全部路由与 `/ws` 鉴权令牌（不得与 trigger token 相等） |
| `REBOT_REQUIRE_AUTH` | `0` | 设为 `1` 时缺失 `REBOT_ADMIN_TOKEN` 将拒绝启动（展厅部署必设） |
| `REBOT_ALLOWED_ORIGINS` | 空 | 可选，逗号分隔，Cookie 鉴权额外允许的 Origin 列表 |

## 展厅无头控制面与鉴权

展厅主控盒支持 **J4012** 或 **RK3576**（本期不做 R2100），部署使用 `deploy/docker-compose.showroom.yml` 覆盖文件（`nice -10` + `SYS_NICE`、固定 `SLAVE_PORT`、默认 `MASTER_PORT=none`、强制鉴权、关闭开机自播），契约与验收见 [docs/showroom/contract.md](docs/showroom/contract.md) 与 [docs/showroom/acceptance.md](docs/showroom/acceptance.md)。

**请将令牌写入 `.env` 文件（例如权限 `chmod 600 .env`，不要提交进 Git），不要直接写在命令行以免进入命令历史：**

```bash
# .env（示例，token 须为纯 ASCII 且两者不得相等）
SLAVE_PORT=/dev/serial/by-id/<b601-dm>
REBOT_ADMIN_TOKEN=<ascii-admin-token>
REBOT_TRIGGER_TOKEN=<ascii-trigger-token>
```

### 第一步：接主臂录制动作并设置 key

`deploy/docker-compose.showroom.yml` 默认 `MASTER_PORT=none`。首次或需要重录 `dance` / `lift` 时，先在 `.env` 中临时加上主臂固定路径：

```bash
# 临时添加到 .env：
MASTER_PORT=/dev/serial/by-id/<rebot-leader>
```

```bash
docker compose --env-file .env -f deploy/docker-compose.yml -f deploy/docker-compose.showroom.yml up -d --build
```

打开网页用管理员令牌登录后，完成 `dance`、`lift` 的录制，并在动作卡片「更多 → 设置触发 Key」中分别绑定 `dance`、`lift`。随后在容器内运行只读校验脚本（检查 key、可加载性、首帧时间、完整有限值、关节限位、单步跳变与速度限值；首末帧距零距离仅作 `INFO:` 信息输出，触发时会自动回零）：

```bash
docker compose --env-file .env -f deploy/docker-compose.yml -f deploy/docker-compose.showroom.yml exec rebot-teleop-interact uv run --no-sync --no-dev python scripts/check_showcase_actions.py --dir /app/recordings
```

### 第二步：切回展厅运行模式

校验通过后，先在网页**退出遥操**并执行**回零失能**，再从 `.env` 删除或注释 `MASTER_PORT`（恢复默认 `MASTER_PORT=none`，零次主臂探测），重启服务即可进入展厅模式：

```bash
docker compose --env-file .env -f deploy/docker-compose.yml -f deploy/docker-compose.showroom.yml up -d --build
```

### 新增动作（无需改配置或重启）

1. 在网页录制新动作，或把兼容格式的动作 JSON 放进 `recordings/actions/`（外部导入/删除的文件也会被目录自动发现）。
2. 在动作卡片「更多 → 设置触发 Key」中一次填写：触发 Key、口令（每行一条，1–10 条）、可选对象词（每行一条）和开场白，点击保存。没有触发 Key 的动作不会出现在目录里。
3. 若 Key 已被其它动作占用，页面会显示占用者并请求确认；确认后以 `take_over` 接管该 Key（本次未修改口令时，旧动作的口令与开场白一并移到当前动作）。
4. 保存后 `GET /api/catalog` 立即更新（`revision` 变化，带 `ETag`），director 等程序按各自轮询周期自动获取。

查看当前目录（`GET /api/catalog`，触发令牌或管理员令牌均可读取）：

```bash
curl -sS \
  -H "Authorization: Bearer <TRIGGER_TOKEN>" \
  "http://<ARM_HOST>:5000/api/catalog"
```

## 数据与存储

动作文件保存在 `recordings/actions/<uuid>.json`（原子写入，名称存在文件内，按创建时间排序），巡展配置保存在 `recordings/settings.json`。如果 `actions/` 为空且根目录存在旧版 `slot_<N>.json`，首次启动会自动导入并保留原文件。

## 本地开发与测试

```bash
# 后端无硬件联调（macOS / Linux）
REBOT_MOCK=1 uv run uvicorn backend.app:app --reload --port 8000

# 后端单元测试（默认跳过浏览器 E2E）
uv run pytest -v tests/

# 全栈浏览器 E2E 测试（需先构建 frontend/dist，复用系统 Chromium）
uv run --group e2e pytest -v -m e2e tests/test_e2e_browser.py

# 前端热重载开发（代理 /api 与 /ws 到 :8000）
cd frontend && npm install && npm run dev

# 前端类型检查与生产构建
cd frontend && npm run build
```

## 常见问题

- 页面一直停在离线：确认从臂 24 V 电源已通电且 USB-CAN 线插牢；只有 USB 通电、电机没 24 V 供电时，服务会拒绝上线以避免假零点瞬移。
- 主臂插上没反应：查看容器日志确认是否被 `MASTER_BAUDRATE` 锁错波特率，或宿主机 `device_cgroup_rules` 缺少 `188`。
- 回零失能失败并进入锁定：检查机械臂是否被物理遮挡或某臂关节未回到零位附近，排除后先解除锁定再重试。

## License

MIT。`backend/u2can/` 来自 [cmjang/DM_CAN](https://github.com/cmjang/DM_CAN)（MIT）。
