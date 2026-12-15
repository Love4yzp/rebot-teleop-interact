import { useMemo, useState } from "react";
import { api } from "../api";
import type {
  ActionMeta,
  ExternalModeStatus,
  PlayMode,
  SettingsState,
  StateSnapshot,
} from "../types";
import { useConfirm } from "./ConfirmDialog";
import {
  CheckIcon,
  ExternalLinkIcon,
  LoopIcon,
  PlayIcon,
  RecordIcon,
  SearchIcon,
  StopIcon,
  XIcon,
} from "./Icons";
import { computeMaxMasterDelta } from "./JointPanel";
import { fmtDur, RecordingRow } from "./RecordingRow";
import { useToast } from "./Toaster";

interface Props {
  snapshot: StateSnapshot;
  modeStartTs: number | null;
  actions: ActionMeta[];
  settings: SettingsState;
  externalModes: ExternalModeStatus[];
  selectedIds: string[];
  playDisabled: boolean;
  recentSavedAction: ActionMeta | null;
  onDismissSaved: () => void;
  onRecordedAction: (action: ActionMeta) => void;
  onToggleSelect: (id: string) => void;
  onClearSelection: () => void;
  onChange: () => void;
  onToggleAutoPlay: (actionId: string) => void;
  onOpenPicker: () => void;
  onPause: () => void;
}

const RECENT_LIMIT = 8;

export function StageMain({
  snapshot,
  modeStartTs,
  actions,
  settings,
  externalModes,
  selectedIds,
  playDisabled,
  recentSavedAction,
  onDismissSaved,
  onRecordedAction,
  onToggleSelect,
  onClearSelection,
  onChange,
  onToggleAutoPlay,
  onOpenPicker,
  onPause,
}: Props) {
  const toast = useToast();
  const confirm = useConfirm();
  const [releasedBusy, setReleasedBusy] = useState(false);

  const fallbackElapsed = modeStartTs != null ? Math.max(0, snapshot.ts - modeStartTs) : 0;
  const elapsed =
    snapshot.playback_elapsed_s != null ? snapshot.playback_elapsed_s : fallbackElapsed;

  if (snapshot.mode === "standby" || snapshot.mode === "follow" || snapshot.mode === "offline") {
    return (
      <WorkspaceStage
        snapshot={snapshot}
        actions={actions}
        settings={settings}
        externalModes={externalModes}
        selectedIds={selectedIds}
        playDisabled={playDisabled}
        recentSavedAction={recentSavedAction}
        onDismissSaved={onDismissSaved}
        onToggleSelect={onToggleSelect}
        onClearSelection={onClearSelection}
        onChange={onChange}
        onToggleAutoPlay={onToggleAutoPlay}
        onOpenPicker={onOpenPicker}
      />
    );
  }

  if (snapshot.mode === "record") {
    return (
      <div className="stage-panel stage-panel--center">
        <div className="mode-indicator">
          <div className="mode-indicator__title" style={{ color: "var(--accent-rec)" }}>
            录制中
          </div>
          <div className="mode-indicator__subtitle">主臂 → 从臂 30Hz 同步录制</div>
        </div>
        <div className="big-stat">
          <div className="big-stat__main" style={{ color: "var(--accent-rec)" }}>
            {elapsed.toFixed(1)}
            <span className="big-stat__unit">s</span>
          </div>
          <div className="big-stat__sub">{snapshot.recording_frames ?? 0} 帧</div>
        </div>
        <div className="focus-actions">
          <button
            type="button"
            className="btn btn--danger btn--lg"
            aria-label="停止录制"
            onClick={async () => {
              try {
                const a = await api.stopRecord();
                toast.push(
                  "ok",
                  `已保存「${a.name}」(${a.frame_count} 帧 / ${a.duration_s.toFixed(1)}s)`,
                );
                onRecordedAction(a);
                onChange();
              } catch (e) {
                toast.push("err", `停止失败：${e instanceof Error ? e.message : String(e)}`);
              }
            }}
          >
            <StopIcon size={14} />
            <span>停止并保存</span>
            <kbd className="kbd">SPACE / R</kbd>
          </button>
          <button
            type="button"
            className="btn btn--ghost btn--lg"
            onClick={async () => {
              try {
                await api.discardRecord();
                toast.push("info", "已丢弃本次录制");
                onChange();
              } catch (e) {
                toast.push("err", `丢弃失败：${e instanceof Error ? e.message : String(e)}`);
              }
            }}
          >
            <XIcon size={14} />
            <span>丢弃本次</span>
          </button>
        </div>
      </div>
    );
  }

  if (snapshot.mode === "transition") {
    const target = actions.find((a) => a.id === snapshot.active_action_id);
    const kind = snapshot.transition_kind;
    const title =
      kind === "to_follow"
        ? "平滑对齐主臂"
        : kind === "to_record"
          ? "对齐主臂准备录制"
          : kind === "to_home"
            ? "慢速回零并失能"
            : "平滑起步";
    const sub =
      kind === "to_action"
        ? `${target?.name ?? "—"}${
            snapshot.active_queue_ids.length > 1
              ? ` · 第 ${snapshot.active_queue_index + 1} / ${snapshot.active_queue_ids.length} 段`
              : ""
          }`
        : "安全限速过渡中，可随时取消";
    const progress = snapshot.transition_progress ?? 0;

    return (
      <div className="stage-panel stage-panel--center">
        <div className="mode-indicator">
          <div className="mode-indicator__title" style={{ color: "var(--accent-trans)" }}>
            {title}
          </div>
          <div className="mode-indicator__subtitle">{sub}</div>
        </div>
        <div className="progress-wrap">
          <div className="progress-bar progress-bar--trans">
            <div
              className="progress-bar__fill progress-bar__fill--trans"
              style={{ width: `${Math.round(progress * 100)}%` }}
            />
          </div>
          <div className="progress-pct">{Math.round(progress * 100)}%</div>
        </div>
        <button
          type="button"
          className="btn btn--ghost btn--lg"
          aria-label="取消"
          onClick={async () => {
            try {
              await api.standby();
              toast.push("info", "已取消并回到待机");
            } catch (e) {
              toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
            }
          }}
        >
          <StopIcon size={14} />
          <span>取消并回待机</span>
        </button>
      </div>
    );
  }

  if (snapshot.mode === "playback") {
    const action = actions.find((a) => a.id === snapshot.active_action_id);
    const dur = snapshot.playback_duration_s ?? action?.duration_s ?? 0;
    const isLoop = snapshot.active_play_mode === "loop";
    const loopCount = snapshot.playback_loop_count ?? 0;
    const e = dur > 0 ? Math.min(elapsed, dur) : elapsed;
    const progress = dur > 0 ? Math.min(1, e / dur) : 0;
    const queueIds = snapshot.active_queue_ids;
    const qLen = queueIds.length;
    const qIdx = snapshot.active_queue_index;

    const quickSwitchActions = actions
      .filter((a) => a.id !== snapshot.active_action_id)
      .slice(0, 4);

    return (
      <div className="stage-panel stage-panel--center">
        {qLen > 1 && (
          <div className="queue-stepper" aria-label="串联播放进度">
            {queueIds.map((id, i) => {
              const item = actions.find((a) => a.id === id);
              const stateCls =
                i < qIdx ? " is-done" : i === qIdx ? " is-current" : "";
              return (
                <span key={`${id}-${i}`} className="queue-stepper__node">
                  <span className={`queue-step${stateCls}`}>
                    {i < qIdx && <CheckIcon size={12} />}
                    <span>
                      {i + 1}. {item?.name ?? id}
                    </span>
                  </span>
                  {i < qLen - 1 && <span className="queue-stepper__arrow">→</span>}
                </span>
              );
            })}
          </div>
        )}

        <div className="mode-indicator">
          <div className="mode-indicator__title" style={{ color: "var(--accent-play)" }}>
            执行中{snapshot.safety_enabled ? " · 安全保护开启" : " · 限速已关"}
          </div>
          <div className="mode-indicator__subtitle">
            {action?.name ?? snapshot.active_action_id ?? "—"}
            {qLen > 1 ? ` · 第 ${qIdx + 1} / ${qLen} 段` : ""}
            {!snapshot.master_connected ? " · 纯从臂模式" : ""}
          </div>
        </div>

        <div className="big-stat">
          <div className="big-stat__line">
            <span className="big-stat__main" style={{ color: "var(--accent-play)" }}>
              {e.toFixed(1)}
              <span className="big-stat__unit">s</span>
            </span>
            <span className="big-stat__denom">/ {dur.toFixed(1)}s</span>
            {isLoop && (
              <span className="loop-badge">
                <LoopIcon size={12} />
                <span>{loopCount > 0 ? `第 ${loopCount} 圈` : "循环中"}</span>
              </span>
            )}
          </div>
        </div>

        <div className="progress-bar">
          <div className="progress-bar__fill" style={{ width: `${progress * 100}%` }} />
        </div>

        <button
          type="button"
          className="btn btn--danger-outline btn--lg"
          aria-label="停止执行"
          onClick={async () => {
            try {
              await api.stopPlay();
              toast.push("info", "已停止执行");
            } catch (e) {
              toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
            }
          }}
        >
          <StopIcon size={14} />
          <span>停止并回待机</span>
          <kbd className="kbd">SPACE</kbd>
        </button>

        {quickSwitchActions.length > 0 && (
          <div className="quick-switch">
            <span className="quick-switch__label">快速切动作</span>
            <div className="quick-switch__btns">
              {quickSwitchActions.map((a) => (
                <button
                  key={a.id}
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={async () => {
                    try {
                      await api.play(a.id, snapshot.active_play_mode ?? "once");
                      toast.push("ok", `平滑切换到「${a.name}」`);
                    } catch (err) {
                      toast.push(
                        "err",
                        `切换失败：${err instanceof Error ? err.message : String(err)}`,
                      );
                    }
                  }}
                >
                  {a.name}
                </button>
              ))}
            </div>
          </div>
        )}
      </div>
    );
  }

  if (snapshot.mode === "paused") {
    const recovering = snapshot.recovering;
    const phase = snapshot.recover_phase ?? "homing";
    const rPct = Math.round((snapshot.recover_progress ?? 0) * 100);

    return (
      <div className="stage-panel stage-panel--center">
        <div className="paused-stage">
          <div className="paused-stage__title">
            {recovering ? "安全复位执行中" : "急停已锁定"}
          </div>

          {recovering ? (
            <>
              <div className="queue-stepper">
                <span
                  className={`queue-step${phase === "homing" ? " is-current" : " is-done"}`}
                >
                  {phase !== "homing" && <CheckIcon size={12} />}
                  <span>
                    1. 慢速回零{phase === "homing" ? ` (${rPct}%)` : ""}
                  </span>
                </span>
                <span className="queue-stepper__arrow">→</span>
                <span
                  className={`queue-step${phase === "handshake" ? " is-current" : ""}`}
                >
                  <span>2. 重新握手电机</span>
                </span>
                <span className="queue-stepper__arrow">→</span>
                <span className="queue-step">
                  <span>3. 保持锁定等待确认</span>
                </span>
              </div>
              <div className="paused-stage__hint">
                中止复位将立即切断运动并<b>保持急停锁定</b>，不会直接解锁机械臂。
              </div>
              <div className="paused-stage__actions">
                <button
                  type="button"
                  className="btn btn--danger btn--lg"
                  onClick={onPause}
                >
                  <StopIcon size={14} />
                  <span>中止复位并保持锁定</span>
                  <kbd className="kbd">ESC</kbd>
                </button>
              </div>
            </>
          ) : (
            <>
              <div className="paused-stage__hint">
                从臂已停止接收运动指令并保持在当前位姿。
                <br />
                {snapshot.last_error ? (
                  <span style={{ color: "var(--accent-rec)" }}>{snapshot.last_error}</span>
                ) : (
                  "确认周围安全后，点击「回到待机」解除锁定。"
                )}
              </div>
              <div className="paused-stage__actions">
                <button
                  type="button"
                  className="paused-stage__resume"
                  onClick={async () => {
                    try {
                      await api.resume();
                      toast.push("ok", "已解除锁定，回到待机");
                    } catch (e) {
                      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                    }
                  }}
                >
                  <PlayIcon size={14} />
                  <span>确认安全，回到待机</span>
                </button>
                {snapshot.slave_connected && (
                  <button
                    type="button"
                    className="paused-stage__recover"
                    onClick={async () => {
                      const ok = await confirm({
                        title: "执行电机复位回零？",
                        description: "将慢速回零并重新握手所有电机，完成后保持锁定等待确认。",
                        confirmLabel: "开始复位",
                      });
                      if (!ok) return;
                      try {
                        toast.push("info", "开始慢速回零并重新握手电机...");
                        const after = await api.recover();
                        if (after.mode === "paused" && !after.last_error?.includes("中止")) {
                          toast.push("ok", "复位完成，请确认安全后回到待机");
                        }
                      } catch (e) {
                        toast.push("err", `复位失败：${e instanceof Error ? e.message : String(e)}`);
                      }
                    }}
                  >
                    电机复位回零
                  </button>
                )}
              </div>
            </>
          )}
        </div>
      </div>
    );
  }

  if (snapshot.mode === "released") {
    const activeExtId = snapshot.active_external_mode_id;
    const activeExt = externalModes.find((m) => m.id === activeExtId) ?? null;
    const activeName = snapshot.active_external_mode_name ?? activeExt?.name ?? activeExtId;
    return (
      <div className="stage-panel stage-panel--center">
        <div className="paused-stage">
          <div className="paused-stage__title" style={{ color: "var(--accent-released)" }}>
            {activeExtId ? `外挂模式运行中：${activeName}` : "硬件串口已让出"}
          </div>
          <div className="paused-stage__hint">
            {activeExtId ? (
              <>
                {activeExt?.description ||
                  "机械臂硬件控制权已交接给当前外挂模式，本服务已暂停串口探测。"}
                {activeExt?.detail ? (
                  <>
                    <br />
                    <span>状态：{activeExt.detail}</span>
                  </>
                ) : null}
                {activeExt?.last_error ? (
                  <>
                    <br />
                    <span style={{ color: "var(--accent-rec)" }}>{activeExt.last_error}</span>
                  </>
                ) : null}
              </>
            ) : (
              <>
                从臂已慢速回零失能，串口已释放，后台自动探测已暂停。
                <br />
                现在可以启动外部 Demo（如语音抓取、手眼标定）；用完后点下方收回控制权。
              </>
            )}
          </div>
          <div className="paused-stage__actions">
            {activeExt?.ui_url && (
              <a
                className="paused-stage__recover"
                href={activeExt.ui_url}
                target="_blank"
                rel="noreferrer"
              >
                <ExternalLinkIcon size={14} />
                <span>打开外挂界面</span>
              </a>
            )}
            {activeExtId ? (
              <>
                <button
                  type="button"
                  className="paused-stage__resume"
                  disabled={releasedBusy}
                  onClick={async () => {
                    setReleasedBusy(true);
                    try {
                      await api.stopExternalMode(activeExtId, true);
                      toast.push("ok", `已停止「${activeName}」并收回机械臂控制权`);
                    } catch (e) {
                      toast.push("err", `停止失败：${e instanceof Error ? e.message : String(e)}`);
                    } finally {
                      onChange();
                      setReleasedBusy(false);
                    }
                  }}
                >
                  <StopIcon size={14} />
                  <span>停止外挂并收回机械臂</span>
                </button>
                <button
                  type="button"
                  className="paused-stage__recover"
                  disabled={releasedBusy}
                  title="仅在确认外部程序已彻底关闭且不再占用串口时使用"
                  onClick={async () => {
                    const ok = await confirm({
                      title: "强制收回机械臂串口？",
                      description: `请确认「${activeName}」已在宿主机彻底退出且不再占用串口。强制收回将立即重新打开串口。`,
                      confirmLabel: "确认强制收回",
                      danger: true,
                    });
                    if (!ok) return;
                    setReleasedBusy(true);
                    try {
                      await api.claimHardware(true);
                      toast.push("ok", "已强制收回硬件控制权");
                    } catch (e) {
                      toast.push(
                        "err",
                        `强制收回失败：${e instanceof Error ? e.message : String(e)}`,
                      );
                    } finally {
                      onChange();
                      setReleasedBusy(false);
                    }
                  }}
                >
                  强制收回串口
                </button>
              </>
            ) : (
              <button
                type="button"
                className="paused-stage__resume"
                disabled={releasedBusy}
                onClick={async () => {
                  setReleasedBusy(true);
                  try {
                    await api.claimHardware(false);
                    toast.push("ok", "已收回控制权，正在自动重连机械臂");
                  } catch (e) {
                    toast.push("err", `收回失败：${e instanceof Error ? e.message : String(e)}`);
                  } finally {
                    onChange();
                    setReleasedBusy(false);
                  }
                }}
              >
                <PlayIcon size={14} />
                <span>收回硬件控制权</span>
              </button>
            )}
          </div>
          {!activeExtId && externalModes.length > 0 && (
            <div className="ext-modes ext-modes--released">
              <div className="ext-modes__title">直接拉起已配置外挂模式</div>
              <div className="ext-modes__list">
                {externalModes.map((m) => (
                  <button
                    key={m.id}
                    type="button"
                    className="ctrl-btn ctrl-btn--ghost"
                    disabled={releasedBusy}
                    onClick={async () => {
                      setReleasedBusy(true);
                      try {
                        await api.startExternalMode(m.id);
                        toast.push("ok", `已启动外挂模式「${m.name}」`);
                      } catch (e) {
                        toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                      } finally {
                        onChange();
                        setReleasedBusy(false);
                      }
                    }}
                  >
                    <PlayIcon size={12} />
                    <span>启动 {m.name}</span>
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    );
  }

  // return_to_follow
  const returnPct = Math.round((snapshot.transition_progress ?? 0) * 100);
  return (
    <div className="stage-panel stage-panel--center">
      <div className="mode-indicator">
        <div className="mode-indicator__title" style={{ color: "var(--accent-return)" }}>
          平滑回到遥操
        </div>
        <div className="mode-indicator__subtitle">正在追随主臂当前位姿...</div>
      </div>
      <div className="progress-wrap">
        <div className="progress-bar">
          <div className="progress-bar__fill" style={{ width: `${returnPct}%` }} />
        </div>
        <div className="progress-pct">{returnPct}%</div>
      </div>
      <button
        type="button"
        className="btn btn--ghost btn--lg"
        aria-label="停止并回待机"
        onClick={async () => {
          try {
            await api.standby();
            toast.push("info", "已回到待机");
          } catch (e) {
            toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
          }
        }}
      >
        <StopIcon size={14} />
        <span>停止并回待机</span>
      </button>
    </div>
  );
}

function WorkspaceStage({
  snapshot,
  actions,
  settings,
  externalModes,
  selectedIds,
  playDisabled,
  recentSavedAction,
  onDismissSaved,
  onToggleSelect,
  onClearSelection,
  onChange,
  onToggleAutoPlay,
  onOpenPicker,
}: {
  snapshot: StateSnapshot;
  actions: ActionMeta[];
  settings: SettingsState;
  externalModes: ExternalModeStatus[];
  selectedIds: string[];
  playDisabled: boolean;
  recentSavedAction: ActionMeta | null;
  onDismissSaved: () => void;
  onToggleSelect: (id: string) => void;
  onClearSelection: () => void;
  onChange: () => void;
  onToggleAutoPlay: (actionId: string) => void;
  onOpenPicker: () => void;
}) {
  const toast = useToast();
  const confirm = useConfirm();
  const [filterText, setFilterText] = useState("");
  const [busy, setBusy] = useState(false);
  const [renamingSaved, setRenamingSaved] = useState(false);
  const [savedNameDraft, setSavedNameDraft] = useState("");

  const isFollow = snapshot.mode === "follow";
  const isOffline = snapshot.mode === "offline";
  const canTeleop = snapshot.slave_connected && snapshot.master_connected;

  const masterDelta = useMemo(
    () =>
      canTeleop && !isFollow
        ? computeMaxMasterDelta(snapshot.joint_states, snapshot.master_joint_states)
        : null,
    [canTeleop, isFollow, snapshot.joint_states, snapshot.master_joint_states],
  );

  const visibleActions = useMemo(() => {
    const q = filterText.trim().toLowerCase();
    const sorted = actions
      .slice()
      .sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""));
    if (!q) return sorted.slice(0, RECENT_LIMIT);
    return sorted.filter((a) => a.name.toLowerCase().includes(q));
  }, [actions, filterText]);

  const selectedActions = useMemo(
    () =>
      selectedIds
        .map((id) => actions.find((a) => a.id === id))
        .filter((a): a is ActionMeta => a != null),
    [selectedIds, actions],
  );
  const totalSelectedDur = selectedActions.reduce((s, a) => s + a.duration_s, 0);

  async function handlePlayQueue(mode: PlayMode) {
    if (selectedActions.length === 0 || playDisabled) return;
    setBusy(true);
    try {
      await api.playQueue(
        selectedActions.map((a) => a.id),
        mode,
      );
      toast.push(
        "ok",
        `平滑启动串联序列（${selectedActions.length} 个动作${mode === "loop" ? " · 循环" : ""}）`,
      );
    } catch (e) {
      toast.push("err", `串联执行失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleStartRecord() {
    if (!canTeleop) return;
    setBusy(true);
    try {
      await api.startRecord();
      toast.push("info", isFollow ? "开始录制" : "平滑对齐主臂后自动开始录制...");
    } catch (e) {
      toast.push("err", `录制失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleTeleop() {
    setBusy(true);
    try {
      if (isFollow) {
        await api.standby();
        toast.push("info", "已退出遥操，回到待机");
      } else {
        await api.follow();
        toast.push("ok", "正在平滑对齐主臂进入遥操...");
      }
    } catch (e) {
      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  const liveSaved = recentSavedAction
    ? actions.find((a) => a.id === recentSavedAction.id) ?? recentSavedAction
    : null;

  return (
    <div className="stage-panel stage-panel--follow">
      <section className="control-card">
        <div className="card-head">
          <span className="card-head__title">操控模式</span>
          <span
            className="card-head__badge"
            style={{
              color: isFollow
                ? "var(--accent-idle)"
                : isOffline
                  ? "var(--accent-return)"
                  : "var(--accent-standby)",
            }}
          >
            {isFollow ? "遥操跟随中" : isOffline ? "等待从臂" : canTeleop ? "双臂在线" : "纯从臂就绪"}
          </span>
        </div>

        {masterDelta && (
          <div className="delta-card">
            <span className="delta-card__label">主从最大偏差</span>
            <span className="delta-card__val">
              {masterDelta.label} {masterDelta.deltaDeg.toFixed(1)}° · 对齐约{" "}
              {masterDelta.estAlignS.toFixed(1)}s
            </span>
          </div>
        )}

        <div className="control-stack">
          <button
            type="button"
            className={`cta-btn ${isFollow ? "cta-btn--active" : "cta-btn--teleop"}`}
            disabled={busy || (!isFollow && !canTeleop)}
            onClick={() => void handleToggleTeleop()}
            title={
              isFollow
                ? "停止主从跟随，安全回到待机（快捷键 T）"
                : canTeleop
                  ? "平滑对齐主臂并进入遥操（快捷键 T）"
                  : "需要同时连接主臂和从臂才能开启遥操"
            }
          >
            <span>{isFollow ? "退出遥操（回到待机）" : "开启主从遥操"}</span>
            {canTeleop && <kbd className="kbd">T</kbd>}
          </button>

          <button
            type="button"
            className="cta-btn cta-btn--rec"
            disabled={!canTeleop || busy}
            onClick={() => void handleStartRecord()}
            title={canTeleop ? "开始录制新动作（快捷键 R）" : "连接主臂后可录制新动作"}
          >
            <span className="cta-btn__inner">
              <RecordIcon size={13} />
              <span>{canTeleop ? "开始录制动作" : "录制（需连接主臂）"}</span>
            </span>
            {canTeleop && <kbd className="kbd">R</kbd>}
          </button>
        </div>

        {externalModes.length > 0 && (
          <div className="ext-modes">
            <div className="ext-modes__title">外挂扩展模式</div>
            <div className="ext-modes__list">
              {externalModes.map((m) => (
                <div key={m.id} className="ext-mode-card">
                  <div className="ext-mode-card__meta">
                    <div className="ext-mode-card__name">{m.name}</div>
                    {m.description ? (
                      <div className="ext-mode-card__desc" title={m.description}>
                        {m.description}
                      </div>
                    ) : null}
                  </div>
                  <div className="ext-mode-card__actions">
                    {m.ui_url && (
                      <a
                        className="icon-btn-sm"
                        href={m.ui_url}
                        target="_blank"
                        rel="noreferrer"
                        title="在新标签页打开外挂界面"
                      >
                        <ExternalLinkIcon size={13} />
                      </a>
                    )}
                    {m.active ? (
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm"
                        disabled={busy}
                        onClick={async () => {
                          setBusy(true);
                          try {
                            await api.stopExternalMode(m.id, true);
                            toast.push("ok", `已停止「${m.name}」`);
                          } catch (e) {
                            toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                          } finally {
                            onChange();
                            setBusy(false);
                          }
                        }}
                      >
                        停止
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="btn btn--ext btn--sm"
                        disabled={busy}
                        onClick={async () => {
                          const ok = await confirm({
                            title: `切换到「${m.name}」？`,
                            description: m.requires_release
                              ? "切换前会先让从臂慢速回零失能并移交串口给外挂程序。"
                              : `确认启动外挂模式「${m.name}」？`,
                            confirmLabel: "确认切换",
                          });
                          if (!ok) return;
                          setBusy(true);
                          try {
                            await api.startExternalMode(m.id);
                            toast.push("ok", `已切换到「${m.name}」`);
                          } catch (e) {
                            toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                          } finally {
                            onChange();
                            setBusy(false);
                          }
                        }}
                      >
                        切换
                      </button>
                    )}
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        <div className="control-card__hint">
          {snapshot.hardware_status_hint ??
            "所有动作均启用 7 轴软限位、平滑起步与跳变急停保护。维护与开机自播配置位于右上角「设备与设置」。"}
        </div>
      </section>

      <section className="quick-library">
        {liveSaved && (
          <div className="review-banner">
            <div className="review-banner__info">
              <div className="review-banner__title">
                刚录制完成：
                {renamingSaved ? (
                  <input
                    className="review-banner__input"
                    value={savedNameDraft}
                    autoFocus
                    onChange={(e) => setSavedNameDraft(e.target.value)}
                    onKeyDown={async (e) => {
                      if (e.key === "Enter") {
                        const next = savedNameDraft.trim();
                        if (next && next !== liveSaved.name) {
                          try {
                            await api.rename(liveSaved.id, next);
                            toast.push("ok", `已重命名为「${next}」`);
                            onChange();
                          } catch (err) {
                            toast.push(
                              "err",
                              `重命名失败：${err instanceof Error ? err.message : String(err)}`,
                            );
                          }
                        }
                        setRenamingSaved(false);
                      } else if (e.key === "Escape") {
                        setRenamingSaved(false);
                      }
                    }}
                    onBlur={() => setRenamingSaved(false)}
                  />
                ) : (
                  <span>「{liveSaved.name}」</span>
                )}
              </div>
              <div className="review-banner__meta">
                {fmtDur(liveSaved.duration_s)} · {liveSaved.frame_count} 帧
              </div>
            </div>
            <div className="review-banner__actions">
              <button
                type="button"
                className="btn btn--primary btn--sm"
                disabled={playDisabled}
                onClick={async () => {
                  try {
                    await api.play(liveSaved.id, "once");
                    onDismissSaved();
                  } catch (e) {
                    toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                  }
                }}
              >
                <PlayIcon size={11} />
                <span>立即试播</span>
              </button>
              <button
                type="button"
                className="btn btn--ghost btn--sm"
                onClick={() => {
                  setSavedNameDraft(liveSaved.name);
                  setRenamingSaved(true);
                }}
              >
                重命名
              </button>
              <button
                type="button"
                className="btn btn--danger-outline btn--sm"
                onClick={async () => {
                  try {
                    await api.remove(liveSaved.id);
                    onDismissSaved();
                    onChange();
                    toast.push("info", `已丢弃「${liveSaved.name}」`);
                  } catch (e) {
                    toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                  }
                }}
              >
                丢弃重录
              </button>
              <button
                type="button"
                className="mini-icon-btn"
                onClick={onDismissSaved}
                aria-label="关闭快审条"
              >
                <XIcon size={13} />
              </button>
            </div>
          </div>
        )}

        <div className="quick-library__header">
          <div>
            <div className="quick-library__title">动作库（{actions.length}）</div>
            <div className="quick-library__sub">
              纯从臂可执行 · 勾选左侧序号可串联播放
            </div>
          </div>
          <div className="quick-library__header-actions">
            <label className="search-field">
              <SearchIcon size={13} />
              <input
                className="search-field__input"
                placeholder="筛选动作..."
                value={filterText}
                onChange={(e) => setFilterText(e.target.value)}
              />
            </label>
            {actions.length > RECENT_LIMIT && (
              <button
                type="button"
                className="btn btn--ghost btn--sm"
                onClick={onOpenPicker}
              >
                全部 {actions.length}
              </button>
            )}
          </div>
        </div>

        {selectedActions.length > 0 && (
          <div className="queue-bar">
            <div className="queue-bar__chips">
              {selectedActions.map((a, i) => (
                <span key={a.id} className="queue-chip-wrap">
                  <span className="queue-chip">
                    <b>{i + 1}</b>
                    <span>{a.name}</span>
                  </span>
                  {i < selectedActions.length - 1 && (
                    <span className="queue-chip__arrow">→</span>
                  )}
                </span>
              ))}
              <span className="queue-bar__dur">共 {fmtDur(totalSelectedDur)}</span>
            </div>
            <div className="queue-bar__actions">
              <button
                type="button"
                className="rec-row__btn rec-row__btn--ghost"
                onClick={onClearSelection}
              >
                清空
              </button>
              <button
                type="button"
                className="rec-row__btn rec-row__btn--loop"
                disabled={playDisabled || busy}
                onClick={() => void handlePlayQueue("loop")}
              >
                <LoopIcon size={12} />
                <span>串联循环</span>
              </button>
              <button
                type="button"
                className="rec-row__btn rec-row__btn--play"
                disabled={playDisabled || busy}
                onClick={() => void handlePlayQueue("once")}
              >
                <PlayIcon size={11} />
                <span>串联执行</span>
              </button>
            </div>
          </div>
        )}

        {visibleActions.length === 0 ? (
          <div className="quick-library__empty">
            {filterText.trim()
              ? `没有匹配「${filterText.trim()}」的动作`
              : "还没有录制动作。接上主臂按 R 录一段，或用脚本导入已有 LeRobot 录制。"}
          </div>
        ) : (
          <div className="quick-library__list">
            {visibleActions.map((a) => {
              const idx = selectedIds.indexOf(a.id);
              return (
                <RecordingRow
                  key={a.id}
                  action={a}
                  variant="quick"
                  playDisabled={playDisabled}
                  showDelete
                  selectable
                  selected={idx >= 0}
                  queueOrder={idx >= 0 ? idx + 1 : undefined}
                  onToggleSelect={onToggleSelect}
                  isAutoPlay={settings.auto_play_action_ids.includes(a.id)}
                  onToggleAutoPlay={onToggleAutoPlay}
                  onChange={onChange}
                />
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
}
