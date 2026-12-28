# 通用展厅契约（v1.6）

适用两仓：`Love4yzp/rebot-teleop-interact`（下称 arm）与 `openvoicestream` 的 `agent/ovs_agent/apps/showroom_director/`（下称 director）。
两仓只通过本文的 HTTP 接口耦合，不互相 import。改接口先改本文。

## 1. 拓扑

```
麦克风/唤醒词 ─┐
实体按钮/侧屏 ─┴─> director(:18000) ──HTTP──> arm(:5000) ──> 机械臂
                     │  └──HTTP──> reachy-mini-daemon(:8000，形态 B)
                     └──WS──> OVS server(:8621)；LLM(:1828，可选)
```

| 端口 | 服务 | J4012 | RK3576（8 GB） |
|---|---|---|---|
| 5000 | arm | 有，nice -10 | 有，nice -10 |
| 8000 | reachy-mini-daemon | B2 本机；B1 在 Reachy 内 | 同左 |
| 8621 | OVS server | GPU TensorRT | NPU，`rk3576-default`（Qwen3-ASR + Matcha），基于 `docker-compose.rk.yml` |
| 1828 | edge-llm | 可选 | 不部署：仓库已注明本地 MiniCPM5 在 RK3576 不可行。闲聊需接外部 LLM；没有时只回固定话，动作触发不受影响 |
| 18000 | director 面板与按钮 | 有 | 有 |

主控盒为 J4012 或 RK3576，本期不做 R2100；R2000（CM4）不作主控盒。形态 A：`reachy.enabled: false`。形态 B1：director 跑在无线 Reachy 的 CM4 上，跨网访问盒子；B2：Reachy 用 USB 接盒子。形态只由配置切换。

## 2. arm 鉴权

| 变量 | 作用 |
|---|---|
| `REBOT_TRIGGER_TOKEN` | 只能访问下面 5 条触发路由 |
| `REBOT_ADMIN_TOKEN` | 全部路由，含触发路由 |
| `REBOT_REQUIRE_AUTH=1` | 展厅部署必设；缺 admin token 则拒绝启动 |
| `REBOT_ALLOWED_ORIGINS` | 可选，逗号分隔，Cookie 鉴权额外允许的 Origin |

触发路由（方法 + 路径精确匹配）：`POST /api/trigger`、`GET /api/runs/{run_id}`、`POST /api/actions/stop`、`GET /api/state`、`GET /api/catalog`。

- 在 ASGI 层统一拦截，默认拒绝：所有 `/api/*` 与 `/ws` 都要 admin，除非在触发路由表内。公开的只有 `GET /api/health`、`/api/auth/*` 和静态文件。`/docs`、`/redoc`、`/openapi.json` 按 admin 处理。
- 机器用 `Authorization: Bearer <token>`，常数时间比较。token 不进 URL、日志、快照。
- 浏览器：`POST /api/auth/login {"token"}` 校验 admin token，下发 `HttpOnly; SameSite=Strict; Path=/` Cookie；值由 admin token 经 HMAC 派生并带过期时间，不得是 token 原文。`POST /api/auth/logout` 清除。`GET /api/auth/status` → `{"auth_mode":"open|token","authenticated":bool}`。
- 用 Cookie 鉴权的写请求和 `/ws` 必须校验 `Origin` 与 `Host` 同源（或在允许列表中）。同主机不同端口属于 same-site，SameSite 挡不住。
- 两个 token 都没设：保持现有开放行为，启动时打醒目警告，`auth_mode=open`。只设 trigger token：admin 路由返回 403。两者相等：拒绝启动。空白字符串视为未设。
- 错误：未带或错误凭据 401 `UNAUTHORIZED`；trigger token 访问 admin 路由 403 `FORBIDDEN`。

## 3. 动作 key

- `Action.key: str | None`，格式 `^[a-z][a-z0-9_-]{0,31}$`，全库唯一。旧文件无此字段，读作 `None`，不自动生成。
- 用现有动作 PATCH 接口设置或清除（显式传 `null`）；重复 409 `KEY_CONFLICT`，格式错 422。唯一性检查与写入必须在同一把库锁内。
- 触发只认 key，不认名字或 uuid。首场用 `dance`、`lift`，可随时新增。

## 4. `POST /api/trigger`

请求 `{"action":"dance","request_id":"<1..64 字符>"}`，多余字段 422。
成功 `202`：

```json
{"run_id":"…","status":"running","expected_duration_s":12.4,"deduplicated":false}
```

`expected_duration_s` = 起始回零 + 过渡段 + 动作时长 + 结束回零。错误体一律顶层 `{"code","message"}`，不套 `detail`。

| HTTP | code | 条件 |
|---|---|---|
| 404 | `UNKNOWN_ACTION` | key 不存在 |
| 409 | `ARM_BUSY` | 恢复中（先于 paused 判断）、`released`、`playback`、动作/回零 `transition`、已有预约 |
| 409 | `ARM_ESTOP` | `paused` |
| 409 | `ARM_OFFLINE` | `offline` |
| 409 | `ARM_IN_TELEOP` | `follow`、`record`、`return_to_follow`，以及去 follow/record 的 `transition` |
| 409 | `REQUEST_ID_CONFLICT` | 同 id 换了动作 |
| 503 | `ARM_FAULT` | 使能力矩失败等硬件错误 |

语义：

1. 先查 `request_id`，再看状态。同 id 同动作返回原 run（当前 status，`deduplicated:true`），不再动作。
2. 只从 `standby` 开始，强制 `once`，忽略动作自带的播放模式。
3. **锁内**检查状态并建立预约；**锁外**做使能力矩等串口 I/O；**锁内**复核预约仍有效再提交。读动作库在 `controller.lock` 外。锁序不变。
4. 预约期间发生停止、急停、断线、释放硬件或管理端播放，预约失效且不得起动。停止 → 202 且 `status:"stopped"`；急停 → 409 `ARM_ESTOP`；断线 → 409 `ARM_OFFLINE`；其余 → 409 `ARM_BUSY`。
5. 被拒绝或起动失败的请求不占用 `request_id`，可用原 id 重试。并发同 id 只产生一次起动。
6. 幂等表在内存中，有界（≥256 条，运行中的不淘汰），重启即失。

### 4.1 触发播放自动回零

动作由人手动遥操录制，首末帧不在零位是正常的。触发播放必须自己回零，不能依赖录制质量：

`standby →（不在零位时）回零 → 平滑过渡到首帧 → 播放一次 → 回零 → standby（保持力矩）`

- “在零位”= 6 个臂关节的实测值距零都 ≤0.08 rad（`HOME_POSITION_TOLERANCE_RAD`）。
- 复用现有 `to_home` 过渡和它的速度上限（0.6 rad/s）与最短时长；回零后**不卸力**。夹爪在两段回零中保持当时的开合值，不强行归零。
- 全程经过 `_apply_safety()`。两段回零期间再触发 → `ARM_BUSY`。
- 任一段中停止 → 就地保持、`stopped`，**不自动继续回零**；下一次触发会先回零。急停、断线、安全门同样立即终止整个序列。
- 只作用于 `/api/trigger`。网页的单次、循环、队列播放行为不变。

## 5. `GET /api/runs/{run_id}`

`{"run_id","action","request_id","status","phase","reason","started_at","ended_at","expected_duration_s"}`；不存在 404 `UNKNOWN_RUN`。

| status | 何时 |
|---|---|
| `running` | 已提交；`phase` 为 `homing_start`、`approach`、`playing`、`homing_end`，终态时为 `null` |
| `completed` | 动作播完，且结束回零的最后一条指令**确实发送成功**之后 |
| `stopped` | 停止接口、急停、被管理端操作取代；`reason` 区分 |
| `failed` | 安全门触发、断线、发送失败、使能失败 |

终态不可再变。`completed` 只说明指令发完，不代表动作在物理上到位。

## 6. `POST /api/actions/stop`

幂等，无动作时也返回 2xx；现有返回字段保留，只可新增。停止后机械臂**带力矩保持当前姿态**，不回零。它不停止遥操作或录制，也不是急停；`paused` 下不改变状态。

## 7. 串口

- 指定了 `SLAVE_PORT` / `MASTER_PORT` 而设备不存在：视为离线，**不扫描其它串口**，每个监督周期重查该路径。
- `MASTER_PORT=none`（不分大小写）：不探测、不打开任何主臂串口。
- 未指定：保持现有自动检测。
- 展厅用 `/dev/serial/by-id/…` 固定从臂端口，并设 `REBOT_DISABLE_AUTO_PLAY=1` 硬关闭开机自动播放（优先于 `REBOT_AUTO_PLAY_ACTION` 与 `recordings/settings.json`），否则触发永远是 `ARM_BUSY`。

## 8. director

硬约束：客户端对话循环（`server_loop: false`、`tools_enabled: false`）；若环境变量使 server loop 生效则拒绝启动。机械臂不注册为 LLM 工具。物理动作只从 Mode 路由或按钮入口发出，**不得**从插件的 `on_user_utterance` 广播发出（它对每个 ASR 片段都触发）。**停止例外**：停止幂等且不引发动作，应从该广播立即以后台任务发出，不等待框架的 TTS 中止；机械臂停止每次识别到都下发，只允许合并在途请求，不得以「刚才已停成功」为由跳过（动作可能由其他入口启动）；同一句话只对 Reachy 回中去重。不得误停随后新触发的动作。

### 8.1 路由顺序

规整文本（去标点空白、剥唤醒词）后依次：

1. **停止**（从宽）：含「停下/停止/别跳/不要跳/别举/不要动…」等停止意思即停；「否定 + 动作短语」（不要跳舞、别举起来）也按停止处理。停止是幂等的，误停代价低于漏停。「别停」「停车」等排除。
2. **动作意图**（从严）：白名单整句匹配，整句必须是 `礼貌/祈使前缀* + 可选对象 + 配置短语 + 语气/礼貌后缀*`，有任何剩余字都不触发。「能不能跳个舞」「可以跳个舞吗」算命令；「你会跳舞吗」「她在跳舞」「大家把手举起来」「他说跳个舞」不触发。
3. 整句由多个动作命令组成（「跳个舞再举起来」）→ 不触发，请用户说清。
4. 其余 → `ctx.run_default_dialogue_turn(text)`；LLM 不可用时说一句固定的话，动作触发不受影响。

拿不准时不触发。

**仅动作模式**（`dialogue_enabled: false`，默认，首场采用）：不连接任何 LLM，也不因缺少 LLM 报错或延迟启动。第 4 类不进对话，改说一句固定提示（如「想看表演，请照着提示牌上的话跟我说。」）；每次唤醒最多提示一次，之后未命中的话保持安静。设为 `true` 才走 `run_default_dialogue_turn`。

### 8.2 触发与播报

- 所有固定话术（开始、提示、错误）**不得包含任何动作短语或停止词**（其任意前缀、后缀也不得命中），启动时校验，避免扬声器的声音被麦克风收回后自己触发动作、停掉正在执行的动作或循环告警。不得改用「回声时段忽略停止词」的做法，否则会丢掉真人喊停。
- 每次意图一个新 uuid `request_id`。仅连接错误或超时可用**同一 id** 重试一次；仍不确定则查 `/api/state` 前不得宣称已开始。绝不换 id 自动重试。
- 只有 `202` 且 `status=="running"` 才说「开始」。各错误码有各自的话；未知错误码和超时用通用的如实说法，不说成功。
- 401/403 对访客只说「机械臂暂时用不了」，细节进日志。
- 停止与触发竞争：停止发生后，触发请求返回 202 或结果不确定（超时、连接中断、5xx、非 JSON），都必须再补发一次停止；只有明确被拒或确定没发出去才可不补。
- 停止请求超时 ≤2 s，失败要明确播报机械臂没有响应，并指示按现场物理急停按钮（措辞不得含停止词，见上文固定话术约束）。停止级联同时中止 TTS 与 LLM 回合、停 Reachy 动作；机械臂停止先发，不等其它步骤。

### 8.3 按钮入口（:18000）

`POST /api/showroom/action {"action":"dance"}`、`POST /api/showroom/stop`。与语音共用同一个触发/停止服务。不得依赖 `inject_user_text`（LLM 回合中它返回 409）。沿用 `OVS_CONTROL_API_KEY`；监听非回环地址时必须设置该 key，否则拒绝启动。停止在任何会话状态（含休眠）下都可用。

### 8.4 场景 YAML

```yaml
metadata:
  showroom:
    dialogue_enabled: false
    arm:
      base_url: "${REBOT_BASE_URL:-http://127.0.0.1:5000}"
      token_env: REBOT_TRIGGER_TOKEN     # 只写变量名，不写 token
      connect_timeout_s: 1.0
      request_timeout_s: 3.0
      azimuth_deg: 0                     # Reachy 看向机械臂的方位
    actions:
      dance: {phrases: [跳个舞, 跳舞], start: "好，看我跳。"}
      lift:  {phrases: [举起来, 抬起来], start: "好，看我的。"}
    stop_phrases: [别跳了, 不要动了]
    replies: {ARM_BUSY: …, ARM_IN_TELEOP: …, ARM_OFFLINE: …, ARM_ESTOP: …, unknown: …}
    reachy:
      enabled: false
      base_url: "${REACHY_BASE_URL:-http://127.0.0.1:8000}"
      transport: wired                   # wired | wireless
      allow_daemon_restart: false
```

启动时严格校验：未知字段、空短语、动作间短语重复、非法 key、缺 token 都直接报错。

### 8.5 Reachy 状态映射

| 对话阶段 | 行为 |
|---|---|
| 唤醒 | 有 DoA 则转向声源；没有则跳过 |
| listening | 开追踪；没有人脸则用 `attentive2` |
| thinking | 停追踪并确认，转到 yaw 0.06 / pitch 0.02 |
| speaking | 停追踪并确认，回中，每 10 s 从安全动作池取一个 |
| idle | 丢脸 10 s 后停追踪，每 15 s 重扫，每 8 s 微动 |
| 机械臂已开始 | 头转向 `azimuth_deg`，到时或停止后恢复 |

动作池：`inquiring2 thoughtful2 laughing2 attentive2 displeased1 thoughtful1`。有线形态下声卡二选一：daemon 加 `--no-media`，语音用 Reachy 自带声卡（首场默认；没有人脸追踪和声源转向）；或 daemon 保留媒体，语音用独立的麦克风/扬声器。Reachy 出错只降级，不得阻塞语音或机械臂。`wireless` 时即使 `allow_daemon_restart: true` 也不得因丢包重启 daemon；连续失败只退避重试并告警。

## 9. 现场安全须知

- 语音和网页按钮都不是急停。现场必须有独立的物理急停。
- 切断 24 V 时，受重力的关节会下坠；急停选型和臂下净空要按此考虑。
- 回零和过渡路径是关节空间直接插值，没有碰撞检测，需要人工清场。

## 10. 动作目录与自动同步（v1.6）

目的：录完动作后只在 arm 网页填一次触发 key、口令和开场白，director 与其它程序自动得到，不改配置、不重启。arm 只保存和分发这些文字，不解释、不做语音识别；口令能否使用由 director 判断。

### 10.1 动作的 `invocation` 字段

`Action.invocation: {"phrases":[str], "objects":[str], "start":str} | null`，旧文件读作 `null`。

- 用 `PATCH /api/actions/{id}` 整体设置或显式传 `null` 清除；不传则不变。多余字段、类型错误或超限 422。
- `phrases` 1–10 条、`objects` 0–20 条，每条去首尾空白后 1–32 字符，且去掉标点空白后不得为空；`start` 0–60 字符（可选，留空静默执行）；不得含控制字符。
- 口令在全库内（比较时忽略大小写、空白和标点）不得重复，冲突 409 `PHRASE_CONFLICT`，信息中写明占用者。检查与写入在同一把库锁内。
- 可以先填 `invocation` 后设 key；没有 key 的动作不进目录。文件中该字段损坏时读作 `null` 并记日志，不得影响动作加载与播放。
- `PATCH` 可带 `take_over: true`：同一把锁内把 `key` 从原动作移到本动作，并清空原动作的 `invocation`；本次传了 `invocation`（含 `null`）就用本次的，未传则沿用原动作的，原动作没有则保留本动作自己的。口令查重时不计原动作，因此重录可沿用同样的口令。用于重录。先校验再写；任何时刻都不得让两个动作同时持有同一 key。写入中途失败时应尽力恢复原动作的 key 与 `invocation`，恢复也失败才允许暂时无人持有，并记错误日志。不传 `take_over` 时冲突仍为 409。

### 10.2 `GET /api/catalog`

触发 token 或 admin token 可读，只读，不碰串口、不取 `controller.lock`：

```json
{"revision":"<内容哈希>","actions":[
  {"key":"dance","name":"跳舞","duration_s":12.4,
   "invocation":{"phrases":["跳个舞"],"objects":[],"start":"好，看我跳。"}}]}
```

- 只列有 key 的动作，按 key 排序；不含 uuid、帧数据。`invocation` 可为 `null`。
- `revision` 只由 `actions` 内容决定，重启不变。带 `ETag: "<revision>"`；`If-None-Match` 命中返回 304。
- 目录请求不得让 30 Hz 控制循环变慢：不得每次请求都重新解析全部录制文件，用缓存，写入时失效。

### 10.3 director 同步

配置 `metadata.showroom.arm.catalog_sync: false`（默认，行为与 v1.5 完全一致）、`catalog_poll_s: 10`（5–300）。开启后：

- 后台轮询，不阻塞启动、语音或停止。启动时先用 YAML 动作；拉取失败、401、非法响应保留最后一份有效动作集，不清空，恢复后自动继续。响应超过 256 KB 或 100 个动作、`revision` 不是 1–128 字或含控制字符、双引号，均视为非法。动作字段超出 10.1 的限制时只拒绝该动作。
- 合并：目录动作有 `invocation` 时以目录为准，覆盖 YAML 同名项；为 `null` 时用 YAML 同名项，没有则只能用按钮触发，不响应语音。目录中不存在的 key 一律不可触发，即使 YAML 里有。成功同步到空目录即没有可触发动作。
- 目录动作逐条过与 YAML 相同的校验：规整后至少 2 字、不与其它动作或停止词重复、口令本身经路由必须命中该动作而不是停止；开场白和全部固定话术不得含任何动作口令，其任意前缀后缀不得命中停止或动作。**不合格只拒绝该动作并记录原因，不影响其它动作，不得放宽停止规则。** 与固定话术冲突时拒绝新口令。结果须与动作顺序无关：口令完全重复时两个都拒绝；仅部分重叠时，只拒绝口令路由不到自己的那个（如已有「跳舞」，「跳舞转圈」被拒，「跳舞」保留）。
- 被拒绝的动作不回退到 YAML 旧口令，以免口令与动作不符。
- 生效方式：校验完再一次性替换不可变的动作集与路由器；一次话语的路由、查动作、播报使用同一份快照。停止始终可用，任何同步状态下都不得丢失。校验在后台线程进行，期间停止照常下发；校验超出时间或轮数上限按同步失败处理，保留最后一份有效动作集。
- 停止历史：本进程见过的口令（YAML 与历次目录，含已删除、改名、被拒绝的，至少 2 字，上限 2000 条）继续参与「否定 + 口令 = 停止」，但不能触发动作。历史口令不得成为拒绝其它动作的理由；话术因此可能误停时只记警告。唯一例外是动作自己的口令因历史口令被判为停止，此时只拒绝该动作。
- 正在执行的动作不受影响。
- `revision` 未变不重建。日志只在变化或状态转换时写，不刷屏，不含 token。
- `GET /api/showroom/actions`（沿用 `OVS_CONTROL_API_KEY`）返回 `{"source":"yaml|catalog","revision","last_sync_ok","last_sync_age_s","active":[{"key","phrases","start"}],"rejected":[{"key","reason"}],"warnings":[…]}`，供现场排查；`warnings` 为字符串数组，列出可能因历史口令误停的话术。

机械臂仍不注册为 LLM 工具。
