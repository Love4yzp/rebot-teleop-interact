import { MODE_STYLE } from "../modeStyle";
import type { ActionMeta, StateSnapshot } from "../types";
import { PlayIcon, SlidersIcon, StopIcon } from "./Icons";

interface Props {
  connected: boolean;
  snapshot: StateSnapshot | null;
  modeStartTs: number | null;
  actions: ActionMeta[];
  onPause: () => void;
  onResume: () => void;
  onCancelAutoPlay: () => void;
  onOpenDrawer: () => void;
}

function fmtClock(s: number): string {
  if (!isFinite(s) || s < 0) s = 0;
  const m = Math.floor(s / 60);
  const r = Math.floor(s - m * 60);
  return `${m}:${String(r).padStart(2, "0")}`;
}

function HardwarePills({ snapshot }: { snapshot: StateSnapshot | null }) {
  const slaveOn = snapshot?.slave_connected ?? false;
  const masterOn = snapshot?.master_connected ?? false;
  return (
    <div className="hw-pills">
      <span
        className={`hw-pill ${slaveOn ? "hw-pill--on" : "hw-pill--off"}`}
        title={slaveOn ? `从臂已连接 (${snapshot?.slave_port ?? ""})` : "从臂未连接"}
      >
        <span className="hw-pill__dot" />
        从臂
      </span>
      <span
        className={`hw-pill ${masterOn ? "hw-pill--on" : "hw-pill--off"}`}
        title={
          masterOn
            ? `主臂已连接 (${snapshot?.master_port ?? ""})`
            : "主臂未连接（动作回放不受影响）"
        }
      >
        <span className="hw-pill__dot" />
        主臂
      </span>
    </div>
  );
}

function EstopButton({
  mode,
  recovering,
  onPause,
  onResume,
  disabled,
}: {
  mode: StateSnapshot["mode"] | null;
  recovering: boolean;
  onPause: () => void;
  onResume: () => void;
  disabled?: boolean;
}) {
  if (recovering) {
    return (
      <button
        type="button"
        className="estop-btn estop-btn--solid"
        onClick={onPause}
        disabled={disabled}
        title="紧急中止当前复位动作并保持急停锁定（快捷键 Esc）"
      >
        <StopIcon size={13} />
        <span>中止复位</span>
        <kbd className="kbd">ESC</kbd>
      </button>
    );
  }
  if (mode === "paused") {
    return (
      <button
        type="button"
        className="estop-btn estop-btn--resume"
        onClick={onResume}
        disabled={disabled}
        title="确认安全后解除锁定，回到待机"
      >
        <PlayIcon size={13} />
        <span>回到待机</span>
      </button>
    );
  }
  const canPause = mode != null && mode !== "offline" && mode !== "released";
  return (
    <button
      type="button"
      className={`estop-btn${canPause ? " estop-btn--solid" : ""}`}
      onClick={onPause}
      disabled={disabled || !canPause}
      title="紧急停止（快捷键 Esc）：切断指令，从臂原地保持"
    >
      <StopIcon size={13} />
      <span>急停</span>
      <kbd className="kbd">ESC</kbd>
    </button>
  );
}

export function StatusBanner({
  connected,
  snapshot,
  modeStartTs,
  actions,
  onPause,
  onResume,
  onCancelAutoPlay,
  onOpenDrawer,
}: Props) {
  if (!snapshot) {
    return (
      <header className="cmd-header">
        <div className="cmd-header__left">
          <span className="brand">rebot-teleop-interact</span>
          <span className="cmd-header__status">{connected ? "同步状态中..." : "离线"}</span>
        </div>
        <div className="cmd-header__right">
          <button
            type="button"
            className="header-drawer-btn"
            onClick={onOpenDrawer}
            disabled
          >
            <SlidersIcon size={14} />
            <span className="header-drawer-btn__label">设备与设置</span>
          </button>
          <EstopButton
            mode={null}
            recovering={false}
            onPause={onPause}
            onResume={onResume}
            disabled
          />
        </div>
      </header>
    );
  }

  const style = MODE_STYLE[snapshot.mode];
  const fallbackElapsed = modeStartTs != null ? Math.max(0, snapshot.ts - modeStartTs) : 0;
  const elapsed =
    snapshot.playback_elapsed_s != null ? snapshot.playback_elapsed_s : fallbackElapsed;

  const countdown = snapshot.auto_play_countdown_s;
  let detail = "";
  if (countdown != null && snapshot.mode === "standby") {
    detail = `${countdown.toFixed(1)}s 后自动开始循环展示`;
  } else if (snapshot.mode === "offline") {
    detail = "等待从臂自动上线...";
  } else if (snapshot.mode === "standby") {
    detail = snapshot.slave_torque_enabled
      ? "可直接执行动作"
      : "从臂已回零卸力（点动作自动使能）";
  } else if (snapshot.mode === "released") {
    detail = snapshot.active_external_mode_name
      ? `外挂模式运行中 · ${snapshot.active_external_mode_name}`
      : "串口已让出给外部程序";
  } else if (snapshot.mode === "follow") {
    detail = "主臂 → 从臂 30Hz 实时跟随";
  } else if (snapshot.mode === "record") {
    const frames = snapshot.recording_frames ?? 0;
    detail = `${fmtClock(elapsed)} · ${frames} 帧`;
  } else if (snapshot.mode === "playback" || snapshot.mode === "transition") {
    const action = actions.find((a) => a.id === snapshot.active_action_id);
    const name = action?.name ?? snapshot.active_action_id ?? "";
    const qLen = snapshot.active_queue_ids.length;
    const qTag = qLen > 1 ? ` [${snapshot.active_queue_index + 1}/${qLen}]` : "";
    if (snapshot.mode === "transition") {
      if (snapshot.transition_kind === "to_follow") detail = "平滑对齐主臂...";
      else if (snapshot.transition_kind === "to_record") detail = "平滑对齐主臂准备录制...";
      else if (snapshot.transition_kind === "to_home") detail = "慢速回零并失能...";
      else detail = `平滑起步：${name}${qTag}`;
    } else if (action || snapshot.playback_duration_s != null) {
      const isLoop = snapshot.active_play_mode === "loop";
      const dur = snapshot.playback_duration_s ?? action?.duration_s ?? 0;
      const e = dur > 0 ? Math.min(elapsed, dur) : elapsed;
      const loopTag =
        isLoop && (snapshot.playback_loop_count ?? 0) > 0
          ? ` · 第 ${snapshot.playback_loop_count} 圈`
          : isLoop
            ? " · 循环"
            : "";
      detail = `${name}${qTag} · ${e.toFixed(1)}s / ${dur.toFixed(1)}s${loopTag}`;
    } else {
      detail = `${name}${qTag}`;
    }
  } else if (snapshot.mode === "return_to_follow") {
    detail = `平滑追随主臂 · ${fallbackElapsed.toFixed(1)}s`;
  } else if (snapshot.mode === "paused") {
    detail = snapshot.recovering
      ? snapshot.recover_phase === "handshake"
        ? "正在重新握手电机..."
        : "正在慢速回零..."
      : snapshot.last_error || "从臂已锁定在当前位姿";
  }

  return (
    <header
      className={`cmd-header cmd-header--${snapshot.mode}`}
      style={{ "--mode-accent": style.accent } as React.CSSProperties}
    >
      <div className="cmd-header__left">
        <span className="mode-chip">
          <span className={`mode-chip__dot${style.pulse ? " is-pulse" : ""}`} />
          <span>{snapshot.recovering ? "复位中" : style.label}</span>
        </span>
        <HardwarePills snapshot={snapshot} />
      </div>

      <div className="cmd-header__center">
        {detail && <span className="cmd-header__detail" title={detail}>{detail}</span>}
        {countdown != null && snapshot.mode === "standby" && (
          <button
            type="button"
            className="banner-inline-btn"
            onClick={onCancelAutoPlay}
          >
            取消自动播放
          </button>
        )}
      </div>

      <div className="cmd-header__right">
        <button
          type="button"
          className="header-drawer-btn"
          onClick={onOpenDrawer}
          title="打开设备控制与设置抽屉"
        >
          <SlidersIcon size={14} />
          <span className="header-drawer-btn__label">设备与设置</span>
        </button>
        <EstopButton
          mode={snapshot.mode}
          recovering={snapshot.recovering}
          onPause={onPause}
          onResume={onResume}
        />
      </div>
    </header>
  );
}
