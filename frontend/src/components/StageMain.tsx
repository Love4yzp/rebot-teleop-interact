import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import { localizeHardwareHint, useI18n } from "../i18n";
import type {
  ActionMeta,
  ExternalModeStatus,
  PlayMode,
  SettingsState,
  StateSnapshot,
} from "../types";
import { useConfirm } from "./ConfirmDialog";
import { ArmVisualizer } from "./ArmVisualizer";
import {
  AlertIcon,
  ArmNodeIcon,
  CheckIcon,
  ExternalLinkIcon,
  LoopIcon,
  PlayIcon,
  RecordIcon,
  SearchIcon,
  ShieldIcon,
  SlidersIcon,
  StopIcon,
  TeleopLinkIcon,
  XIcon,
} from "./Icons";
import { computeMaxMasterDelta } from "./JointPanel";
import { KeyframeEditor, type EditorKeyframe } from "./KeyframeEditor";
import { ActionTriggerPanel } from "./ActionTriggerPanel";
import { fmtDur, RecordingRow } from "./RecordingRow";
import { useToast } from "./Toaster";

interface Props {
  snapshot: StateSnapshot;
  modeStartTs: number | null;
  actions: ActionMeta[];
  settings: SettingsState;
  externalModes: ExternalModeStatus[];
  selectedIds: string[];
  inspectedActionId: string | null;
  inspectFocusSignal: number;
  playDisabled: boolean;
  recentSavedAction: ActionMeta | null;
  onDismissSaved: () => void;
  onRecordedAction: (action: ActionMeta) => void;
  onInspectAction: (action: ActionMeta, focusKey?: boolean) => void;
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
  inspectedActionId,
  inspectFocusSignal,
  playDisabled,
  recentSavedAction,
  onDismissSaved,
  onRecordedAction,
  onInspectAction,
  onToggleSelect,
  onClearSelection,
  onChange,
  onToggleAutoPlay,
  onOpenPicker,
  onPause,
}: Props) {
  const { t } = useI18n();
  const toast = useToast();
  const confirm = useConfirm();
  const [releasedBusy, setReleasedBusy] = useState(false);
  const [keyframeEditorOpen, setKeyframeEditorOpen] = useState(false);
  const [editorKeyframes, setEditorKeyframes] = useState<EditorKeyframe[]>([]);

  useEffect(() => {
    if (!settings.keyframe_editor_enabled) {
      setKeyframeEditorOpen(false);
    }
  }, [settings.keyframe_editor_enabled]);

  const fallbackElapsed = modeStartTs != null ? Math.max(0, snapshot.ts - modeStartTs) : 0;
  const elapsed =
    snapshot.playback_elapsed_s != null ? snapshot.playback_elapsed_s : fallbackElapsed;

  const showKeyframeEditor =
    keyframeEditorOpen &&
    settings.keyframe_editor_enabled &&
    !settings.keyframe_editor_locked &&
    (snapshot.mode === "standby" ||
      (snapshot.mode === "transition" && snapshot.transition_kind === "to_pose"));

  if (showKeyframeEditor) {
    return (
      <KeyframeEditor
        snapshot={snapshot}
        maxVelRadS={settings.keyframe_max_vel_rad_s}
        keyframes={editorKeyframes}
        onKeyframesChange={setEditorKeyframes}
        onBack={() => setKeyframeEditorOpen(false)}
        onSavedAction={(saved) => {
          setKeyframeEditorOpen(false);
          onRecordedAction(saved);
          onChange();
        }}
      />
    );
  }

  if (snapshot.mode === "standby" || snapshot.mode === "follow" || snapshot.mode === "offline") {
    return (
      <WorkspaceStage
        snapshot={snapshot}
        actions={actions}
        settings={settings}
        externalModes={externalModes}
        selectedIds={selectedIds}
        inspectedActionId={inspectedActionId}
        inspectFocusSignal={inspectFocusSignal}
        playDisabled={playDisabled}
        recentSavedAction={recentSavedAction}
        onDismissSaved={onDismissSaved}
        onInspectAction={onInspectAction}
        onToggleSelect={onToggleSelect}
        onClearSelection={onClearSelection}
        onChange={onChange}
        onToggleAutoPlay={onToggleAutoPlay}
        onOpenPicker={onOpenPicker}
        onOpenKeyframeEditor={() => setKeyframeEditorOpen(true)}
      />
    );
  }

  if (snapshot.mode === "record") {
    return (
      <div className="stage-panel stage-panel--center">
        <div className="focus-card focus-card--danger">
          <div className="mode-indicator">
            <div data-testid="mode-title" className="mode-indicator__title" style={{ color: "var(--accent-rec)" }}>
              {t("record.title")}
            </div>
            <div className="mode-indicator__subtitle">{t("record.subtitle")}</div>
          </div>

          <div className="focus-visual-row">
            <ArmVisualizer
              joints={snapshot.joint_states}
              mode={snapshot.mode}
              slaveConnected={snapshot.slave_connected}
              size="hero"
            />
            <div className="big-stat">
              <div className="rec-wave" aria-hidden="true">
                <span />
                <span />
                <span />
                <span />
                <span />
              </div>
              <div className="big-stat__main" style={{ color: "var(--accent-rec)" }}>
                {elapsed.toFixed(1)}
                <span className="big-stat__unit">s</span>
              </div>
              <div className="big-stat__sub">
                {t("common.frames", { count: snapshot.recording_frames ?? 0 })}
              </div>
            </div>
          </div>

          <div className="focus-actions">
            <button
              type="button"
              className="btn btn--danger btn--lg"
              aria-label={t("record.stopAria")}
              onClick={async () => {
                try {
                  const a = await api.stopRecord();
                  toast.push(
                    "ok",
                    t("record.savedToast", {
                      name: a.name,
                      frames: a.frame_count,
                      duration: a.duration_s.toFixed(1),
                    }),
                  );
                  onRecordedAction(a);
                  onChange();
                } catch (e) {
                  toast.push(
                    "err",
                    t("record.stopFailed", { err: e instanceof Error ? e.message : String(e) }),
                  );
                }
              }}
            >
              <StopIcon size={14} />
              <span>{t("record.stopAndSave")}</span>
              <kbd className="kbd">SPACE / R</kbd>
            </button>
            <button
              type="button"
              className="btn btn--ghost btn--lg"
              onClick={async () => {
                try {
                  await api.discardRecord();
                  toast.push("info", t("record.discardedToast"));
                  onChange();
                } catch (e) {
                  toast.push(
                    "err",
                    t("record.discardFailed", { err: e instanceof Error ? e.message : String(e) }),
                  );
                }
              }}
            >
              <XIcon size={14} />
              <span>{t("record.discard")}</span>
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (snapshot.mode === "transition") {
    const target = actions.find((a) => a.id === snapshot.active_action_id);
    const kind = snapshot.transition_kind;
    const title =
      kind === "to_follow"
        ? t("trans.toFollow")
        : kind === "to_record"
          ? t("trans.toRecord")
          : kind === "to_home"
            ? t("trans.toHome")
            : kind === "to_pose"
              ? t("trans.toPose")
              : t("trans.toAction");
    const sub =
      kind === "to_action"
        ? `${target?.name ?? "—"}${
            snapshot.active_queue_ids.length > 1
              ? t("trans.queueSegment", {
                  current: snapshot.active_queue_index + 1,
                  total: snapshot.active_queue_ids.length,
                })
              : ""
          }`
        : kind === "to_pose"
          ? t("trans.toPoseSubtitle")
          : t("trans.subtitle");
    const progress = snapshot.transition_progress ?? 0;

    return (
      <div className="stage-panel stage-panel--center">
        <div className="focus-card focus-card--warning">
          <div className="mode-indicator">
            <div data-testid="mode-title" className="mode-indicator__title" style={{ color: "var(--accent-trans)" }}>
              {title}
            </div>
            <div className="mode-indicator__subtitle">{sub}</div>
          </div>

          <ArmVisualizer
            joints={snapshot.joint_states}
            ghostJoints={snapshot.master_connected ? snapshot.master_joint_states : null}
            mode={snapshot.mode}
            slaveConnected={snapshot.slave_connected}
            size="hero"
          />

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
            aria-label={t("common.cancel")}
            onClick={async () => {
              try {
                await api.standby();
                toast.push("info", t("trans.cancelledToast"));
              } catch (e) {
                toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
              }
            }}
          >
            <StopIcon size={14} />
            <span>{t("trans.cancelAndStandby")}</span>
          </button>
        </div>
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

    const ringRadius = 56;
    const ringCirc = 2 * Math.PI * ringRadius;
    const ringOffset = ringCirc * (1 - progress);

    const quickSwitchActions = actions
      .filter((a) => a.id !== snapshot.active_action_id)
      .slice(0, 4);

    return (
      <div className="stage-panel stage-panel--center">
        <div className="focus-card focus-card--info">
          {qLen > 1 && (
            <div data-testid="queue-stepper" className="queue-stepper" aria-label={t("play.queueStepperAria")}>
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
            <div data-testid="mode-title" className="mode-indicator__title" style={{ color: "var(--accent-play)" }}>
              {snapshot.safety_enabled ? t("play.titleSafe") : t("play.titleUnsafe")}
            </div>
            <div className="mode-indicator__subtitle">
              {action?.name ?? snapshot.active_action_id ?? "—"}
              {qLen > 1 ? t("trans.queueSegment", { current: qIdx + 1, total: qLen }) : ""}
              {!snapshot.master_connected ? t("play.slaveOnlyTag") : ""}
            </div>
          </div>

          <div className="focus-visual-row">
            <ArmVisualizer
              joints={snapshot.joint_states}
              mode={snapshot.mode}
              slaveConnected={snapshot.slave_connected}
              size="hero"
            />
            <div className="play-ring-wrap">
              <svg className="play-ring" viewBox="0 0 132 132" aria-hidden="true">
                <circle className="play-ring__track" cx="66" cy="66" r={ringRadius} />
                <circle
                  className="play-ring__fill"
                  cx="66"
                  cy="66"
                  r={ringRadius}
                  strokeDasharray={ringCirc}
                  strokeDashoffset={ringOffset}
                />
              </svg>
              <div className="play-ring__center">
                <div className="big-stat__main big-stat__main--ring" style={{ color: "var(--accent-play)" }}>
                  {e.toFixed(1)}
                  <span className="big-stat__unit">s</span>
                </div>
                <div className="big-stat__denom">/ {dur.toFixed(1)}s</div>
              </div>
            </div>
          </div>

          {isLoop && (
            <span data-testid="loop-badge" className="loop-badge">
              <LoopIcon size={12} />
              <span>
                {loopCount > 0 ? t("play.loopCycle", { count: loopCount }) : t("play.looping")}
              </span>
            </span>
          )}

          <button
            type="button"
            className="btn btn--danger-outline btn--lg"
            aria-label={t("play.stopAria")}
            onClick={async () => {
              try {
                await api.stopPlay();
                toast.push("info", t("play.stoppedToast"));
              } catch (e) {
                toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
              }
            }}
          >
            <StopIcon size={14} />
            <span>{t("play.stopAndStandby")}</span>
            <kbd className="kbd">SPACE</kbd>
          </button>

          {quickSwitchActions.length > 0 && (
            <div className="quick-switch">
              <span className="quick-switch__label">{t("play.quickSwitch")}</span>
              <div className="quick-switch__btns">
                {quickSwitchActions.map((a) => (
                  <button
                    key={a.id}
                    type="button"
                    className="btn btn--ghost btn--sm"
                    onClick={async () => {
                      try {
                        await api.play(a.id, snapshot.active_play_mode ?? "once");
                        toast.push("ok", t("play.switchedToast", { name: a.name }));
                      } catch (err) {
                        toast.push(
                          "err",
                          t("play.switchFailed", {
                            err: err instanceof Error ? err.message : String(err),
                          }),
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
      </div>
    );
  }

  if (snapshot.mode === "paused") {
    const recovering = snapshot.recovering;
    const phase = snapshot.recover_phase ?? "homing";
    const rPct = Math.round((snapshot.recover_progress ?? 0) * 100);

    return (
      <div className="stage-panel stage-panel--center">
        <div className="focus-card focus-card--danger paused-stage">
          <div className="focus-emblem focus-emblem--danger" aria-hidden="true">
            {recovering ? <ShieldIcon size={24} /> : <AlertIcon size={24} />}
          </div>
          <div className="paused-stage__title">
            {recovering ? t("paused.recoveringTitle") : t("paused.title")}
          </div>

          {recovering ? (
            <>
              <div className="queue-stepper">
                <span
                  className={`queue-step${phase === "homing" ? " is-current" : " is-done"}`}
                >
                  {phase !== "homing" && <CheckIcon size={12} />}
                  <span>
                    {t("paused.stepHoming", { pct: phase === "homing" ? ` (${rPct}%)` : "" })}
                  </span>
                </span>
                <span className="queue-stepper__arrow">→</span>
                <span
                  className={`queue-step${phase === "handshake" ? " is-current" : ""}`}
                >
                  <span>{t("paused.stepHandshake")}</span>
                </span>
                <span className="queue-stepper__arrow">→</span>
                <span className="queue-step">
                  <span>{t("paused.stepLocked")}</span>
                </span>
              </div>
              <div className="paused-stage__hint">
                {t("paused.abortHintPrefix")}
                <b>{t("paused.abortHintStrong")}</b>
                {t("paused.abortHintSuffix")}
              </div>
              <div className="paused-stage__actions">
                <button
                  type="button"
                  className="btn btn--danger btn--lg"
                  onClick={onPause}
                >
                  <StopIcon size={14} />
                  <span>{t("paused.abortBtn")}</span>
                  <kbd className="kbd">ESC</kbd>
                </button>
              </div>
            </>
          ) : (
            <>
              <div className="paused-stage__hint">
                {t("paused.hintLine1")}
                <br />
                {snapshot.last_error ? (
                  <span style={{ color: "var(--accent-rec)" }}>{snapshot.last_error}</span>
                ) : (
                  t("paused.hintLine2")
                )}
              </div>
              <div className="paused-stage__actions">
                <button
                  type="button"
                  data-testid="resume-btn"
                  className="paused-stage__resume"
                  onClick={async () => {
                    try {
                      await api.resume();
                      toast.push("ok", t("app.resumedToast"));
                    } catch (e) {
                      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                    }
                  }}
                >
                  <PlayIcon size={14} />
                  <span>{t("paused.resumeBtn")}</span>
                </button>
                {snapshot.slave_connected && (
                  <button
                    type="button"
                    className="paused-stage__recover"
                    onClick={async () => {
                      const ok = await confirm({
                        title: t("paused.recoverConfirmTitle"),
                        description: t("paused.recoverConfirmDesc"),
                        confirmLabel: t("paused.recoverConfirmBtn"),
                      });
                      if (!ok) return;
                      try {
                        toast.push("info", t("paused.recoverStartToast"));
                        const after = await api.recover();
                        if (after.mode === "paused" && !after.last_error?.includes("中止")) {
                          toast.push("ok", t("paused.recoverDoneToast"));
                        }
                      } catch (e) {
                        toast.push(
                          "err",
                          t("paused.recoverFailed", {
                            err: e instanceof Error ? e.message : String(e),
                          }),
                        );
                      }
                    }}
                  >
                    {t("paused.recoverBtn")}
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
    const activeName = snapshot.active_external_mode_name ?? activeExt?.name ?? activeExtId ?? "";
    return (
      <div className="stage-panel stage-panel--center">
        <div className="focus-card focus-card--released paused-stage">
          <div className="handoff-diagram" aria-hidden="true">
            <span className="handoff-node handoff-node--idle">
              <ArmNodeIcon size={15} />
              <span>reBot</span>
            </span>
            <span className="handoff-arrow">
              <span className="handoff-arrow__line" />
              <span className="handoff-arrow__tag mono">USB</span>
            </span>
            <span className="handoff-node handoff-node--active">
              <ExternalLinkIcon size={14} />
              <span>{activeName || "External"}</span>
            </span>
          </div>
          <div className="paused-stage__title" style={{ color: "var(--accent-released)" }}>
            {activeExtId
              ? t("released.externalTitle", { name: activeName })
              : t("released.title")}
          </div>
          <div className="paused-stage__hint">
            {activeExtId ? (
              <>
                {activeExt?.description || t("released.externalDefaultDesc")}
                {activeExt?.detail ? (
                  <>
                    <br />
                    <span>{t("released.statusDetail", { detail: activeExt.detail })}</span>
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
                {t("released.hintLine1")}
                <br />
                {t("released.hintLine2")}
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
                <span>{t("released.openExternalUi")}</span>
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
                      toast.push("ok", t("released.stoppedExternalToast", { name: activeName }));
                    } catch (e) {
                      toast.push(
                        "err",
                        t("released.stopExternalFailed", {
                          err: e instanceof Error ? e.message : String(e),
                        }),
                      );
                    } finally {
                      onChange();
                      setReleasedBusy(false);
                    }
                  }}
                >
                  <StopIcon size={14} />
                  <span>{t("released.stopExternalReclaim")}</span>
                </button>
                <button
                  type="button"
                  className="paused-stage__recover"
                  disabled={releasedBusy}
                  title={t("released.forceReclaimTitle")}
                  onClick={async () => {
                    const ok = await confirm({
                      title: t("released.forceReclaimConfirmTitle"),
                      description: t("released.forceReclaimConfirmDesc", { name: activeName }),
                      confirmLabel: t("released.forceReclaimConfirmBtn"),
                      danger: true,
                    });
                    if (!ok) return;
                    setReleasedBusy(true);
                    try {
                      await api.claimHardware(true);
                      toast.push("ok", t("released.forceReclaimedToast"));
                    } catch (e) {
                      toast.push(
                        "err",
                        t("released.forceReclaimFailed", {
                          err: e instanceof Error ? e.message : String(e),
                        }),
                      );
                    } finally {
                      onChange();
                      setReleasedBusy(false);
                    }
                  }}
                >
                  {t("released.forceReclaim")}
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
                    toast.push("ok", t("released.reclaimedToast"));
                  } catch (e) {
                    toast.push(
                      "err",
                      t("released.reclaimFailed", {
                        err: e instanceof Error ? e.message : String(e),
                      }),
                    );
                  } finally {
                    onChange();
                    setReleasedBusy(false);
                  }
                }}
              >
                <PlayIcon size={14} />
                <span>{t("released.reclaim")}</span>
              </button>
            )}
          </div>
          {!activeExtId && externalModes.length > 0 && (
            <div className="ext-modes ext-modes--released">
              <div className="ext-modes__title">{t("released.launchConfigured")}</div>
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
                        toast.push("ok", t("released.startedExternalToast", { name: m.name }));
                      } catch (e) {
                        toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                      } finally {
                        onChange();
                        setReleasedBusy(false);
                      }
                    }}
                  >
                    <PlayIcon size={12} />
                    <span>{t("released.startMode", { name: m.name })}</span>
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
      <div className="focus-card focus-card--warning">
        <div className="mode-indicator">
          <div data-testid="mode-title" className="mode-indicator__title" style={{ color: "var(--accent-trans)" }}>
            {t("return.title")}
          </div>
          <div className="mode-indicator__subtitle">{t("return.subtitle")}</div>
        </div>
        <ArmVisualizer
          joints={snapshot.joint_states}
          ghostJoints={snapshot.master_connected ? snapshot.master_joint_states : null}
          mode={snapshot.mode}
          slaveConnected={snapshot.slave_connected}
          size="hero"
        />
        <div className="progress-wrap">
          <div className="progress-bar progress-bar--trans">
            <div className="progress-bar__fill progress-bar__fill--trans" style={{ width: `${returnPct}%` }} />
          </div>
          <div className="progress-pct">{returnPct}%</div>
        </div>
        <button
          type="button"
          className="btn btn--ghost btn--lg"
          aria-label={t("play.stopAndStandby")}
          onClick={async () => {
            try {
              await api.standby();
              toast.push("info", t("return.standbyToast"));
            } catch (e) {
              toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
            }
          }}
        >
          <StopIcon size={14} />
          <span>{t("play.stopAndStandby")}</span>
        </button>
      </div>
    </div>
  );
}

function WorkspaceStage({
  snapshot,
  actions,
  settings,
  externalModes,
  selectedIds,
  inspectedActionId,
  inspectFocusSignal,
  playDisabled,
  recentSavedAction,
  onDismissSaved,
  onInspectAction,
  onToggleSelect,
  onClearSelection,
  onChange,
  onToggleAutoPlay,
  onOpenPicker,
  onOpenKeyframeEditor,
}: {
  snapshot: StateSnapshot;
  actions: ActionMeta[];
  settings: SettingsState;
  externalModes: ExternalModeStatus[];
  selectedIds: string[];
  inspectedActionId: string | null;
  inspectFocusSignal: number;
  playDisabled: boolean;
  recentSavedAction: ActionMeta | null;
  onDismissSaved: () => void;
  onInspectAction: (action: ActionMeta, focusKey?: boolean) => void;
  onToggleSelect: (id: string) => void;
  onClearSelection: () => void;
  onChange: () => void;
  onToggleAutoPlay: (actionId: string) => void;
  onOpenPicker: () => void;
  onOpenKeyframeEditor: () => void;
}) {
  const { lang, t } = useI18n();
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

  const sortedActions = useMemo(
    () =>
      actions
        .slice()
        .sort((a, b) => (b.created_at || "").localeCompare(a.created_at || "")),
    [actions],
  );

  const visibleActions = useMemo(() => {
    const q = filterText.trim().toLowerCase();
    if (!q) return sortedActions.slice(0, RECENT_LIMIT);
    return sortedActions.filter(
      (a) =>
        a.name.toLowerCase().includes(q) ||
        (a.key ?? "").toLowerCase().includes(q) ||
        (a.invocation?.phrases ?? []).some((p) => p.toLowerCase().includes(q)),
    );
  }, [sortedActions, filterText]);

  const inspectedAction = useMemo(() => {
    if (inspectedActionId) {
      const exact = actions.find((a) => a.id === inspectedActionId);
      if (exact) return exact;
    }
    return sortedActions[0] ?? null;
  }, [actions, sortedActions, inspectedActionId]);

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
        t("lib.queueStarted", {
          count: selectedActions.length,
          loopTag: mode === "loop" ? t("banner.loopTag") : "",
        }),
      );
    } catch (e) {
      toast.push(
        "err",
        t("lib.queueFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleStartRecord() {
    if (!canTeleop) return;
    setBusy(true);
    try {
      await api.startRecord();
      toast.push(
        "info",
        isFollow ? t("workspace.recordStartFollowToast") : t("workspace.recordStartAlignToast"),
      );
    } catch (e) {
      toast.push(
        "err",
        t("workspace.recordFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleTeleop() {
    setBusy(true);
    try {
      if (isFollow) {
        await api.standby();
        toast.push("info", t("workspace.teleopExitedToast"));
      } else {
        await api.follow();
        toast.push("ok", t("workspace.teleopEnteringToast"));
      }
    } catch (e) {
      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  const maxVisibleDuration = useMemo(
    () => visibleActions.reduce((m, a) => Math.max(m, a.duration_s || 0), 0),
    [visibleActions],
  );

  const liveSaved = recentSavedAction
    ? actions.find((a) => a.id === recentSavedAction.id) ?? recentSavedAction
    : null;

  const localizedHint = localizeHardwareHint(snapshot.hardware_status_hint, lang);

  return (
    <div className="stage-panel stage-panel--workspace">
      <div className="workspace-left">
        <section className="control-strip">
          <div className="control-strip__head">
            <div className="control-strip__title-group">
              <span className="control-strip__title">{t("workspace.modeCardTitle")}</span>
              <span
                className={`control-strip__badge sc-status-badge ${
                  isFollow || canTeleop
                    ? "sc-status-normal"
                    : isOffline
                      ? "sc-status-disabled"
                      : "sc-status-normal"
                }`}
              >
                {isFollow
                  ? t("workspace.badgeFollow")
                  : isOffline
                    ? t("workspace.badgeOffline")
                    : canTeleop
                      ? t("workspace.badgeDual")
                      : t("workspace.badgeSlaveOnly")}
              </span>
            </div>

            {masterDelta && (
              <span className="control-strip__delta mono">
                {t("workspace.masterDeltaLabel")}{" "}
                {t("workspace.masterDeltaVal", {
                  label: masterDelta.label,
                  deg: masterDelta.deltaDeg.toFixed(1),
                  sec: masterDelta.estAlignS.toFixed(1),
                })}
              </span>
            )}
          </div>

          {/* Visual hardware signal-flow topology: lets layout explain what modes are unlocked */}
          <div className="topo-strip" aria-hidden="true">
            <div className={`topo-node${snapshot.master_connected ? " is-on" : " is-off"}`}>
              <span className="topo-node__dot" />
              <ArmNodeIcon size={14} />
              <span className="topo-node__label">{t("banner.master")}</span>
              <span className="topo-node__state mono">
                {snapshot.master_connected ? t("drawer.online") : t("foot.offline")}
              </span>
            </div>
            <div className={`topo-bridge${isFollow ? " is-live" : canTeleop ? " is-ready" : ""}`}>
              <span className="topo-bridge__line" />
              <span className="topo-bridge__pill mono">
                {isFollow
                  ? "30 Hz"
                  : masterDelta
                    ? `Δ${masterDelta.deltaDeg.toFixed(0)}°`
                    : canTeleop
                      ? "READY"
                      : "—"}
              </span>
              <span className="topo-bridge__line" />
            </div>
            <div className={`topo-node${snapshot.slave_connected ? " is-on" : " is-off"}`}>
              <span className="topo-node__dot" />
              <ArmNodeIcon size={14} />
              <span className="topo-node__label">{t("banner.slave")}</span>
              <span className="topo-node__state mono">
                {snapshot.slave_connected
                  ? snapshot.slave_torque_enabled
                    ? t("drawer.torqueOn")
                    : t("drawer.torqueOff")
                  : t("foot.offline")}
              </span>
            </div>
          </div>

          <div className="control-strip__grid">
            <button
              type="button"
              className={`cta-btn cta-btn--tile ${isFollow ? "cta-btn--active" : "cta-btn--teleop"}`}
              disabled={busy || (!isFollow && !canTeleop)}
              onClick={() => void handleToggleTeleop()}
              title={
                isFollow
                  ? t("workspace.exitTeleopTitle")
                  : canTeleop
                    ? t("workspace.startTeleopTitle")
                    : t("workspace.needBothArmsTitle")
              }
            >
              <span className="cta-btn__inner">
                <TeleopLinkIcon size={14} />
                <span>{isFollow ? t("workspace.exitTeleop") : t("workspace.startTeleop")}</span>
                {canTeleop && <kbd className="kbd">T</kbd>}
              </span>
            </button>

            <button
              type="button"
              className="cta-btn cta-btn--tile cta-btn--rec"
              disabled={!canTeleop || busy}
              onClick={() => void handleStartRecord()}
              title={
                canTeleop ? t("workspace.startRecordTitle") : t("workspace.recordNeedMasterTitle")
              }
            >
              <span className="cta-btn__inner">
                <RecordIcon size={12} />
                <span>
                  {canTeleop ? t("workspace.startRecord") : t("workspace.recordNeedMaster")}
                </span>
                {canTeleop && <kbd className="kbd">R</kbd>}
              </span>
            </button>

            {settings.keyframe_editor_enabled && !settings.keyframe_editor_locked && (
              <button
                type="button"
                data-testid="keyframe-entry-btn"
                className="cta-btn cta-btn--tile cta-btn--beta"
                disabled={busy || !snapshot.slave_connected || snapshot.mode !== "standby"}
                onClick={onOpenKeyframeEditor}
                title={
                  snapshot.slave_connected && snapshot.mode === "standby"
                    ? t("workspace.openKeyframeEditorTitle")
                    : t("workspace.openKeyframeEditorDisabledTitle")
                }
              >
                <span className="cta-btn__inner">
                  <SlidersIcon size={12} />
                  <span>{t("workspace.openKeyframeEditor")}</span>
                  <span className="beta-badge">{t("workspace.betaBadge")}</span>
                </span>
              </button>
            )}
          </div>

          {externalModes.length > 0 && (
            <div className="ext-modes ext-modes--strip">
              <div className="ext-modes__head">
                <div className="ext-modes__title">{t("workspace.extSectionTitle")}</div>
                <p className="ext-modes__sub">{t("workspace.extSectionDesc")}</p>
              </div>
              <div className="ext-modes__list">
                {externalModes.map((m) => (
                  <div key={m.id} data-testid="ext-mode-card" className="ext-mode-card">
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
                          title={t("workspace.extOpenNewTab")}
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
                              toast.push("ok", t("workspace.extStoppedToast", { name: m.name }));
                            } catch (e) {
                              toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                            } finally {
                              onChange();
                              setBusy(false);
                            }
                          }}
                        >
                          {t("workspace.extStop")}
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="btn btn--ext btn--sm"
                          disabled={busy}
                          onClick={async () => {
                            const ok = await confirm({
                              title: t("workspace.extSwitchConfirmTitle", { name: m.name }),
                              description: m.requires_release
                                ? t("workspace.extSwitchReleaseDesc")
                                : t("workspace.extSwitchDirectDesc", { name: m.name }),
                              confirmLabel: t("workspace.extSwitchConfirmBtn"),
                            });
                            if (!ok) return;
                            setBusy(true);
                            try {
                              await api.startExternalMode(m.id);
                              toast.push("ok", t("workspace.extSwitchedToast", { name: m.name }));
                            } catch (e) {
                              toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                            } finally {
                              onChange();
                              setBusy(false);
                            }
                          }}
                        >
                          {t("workspace.extSwitch")}
                        </button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {localizedHint && <div className="control-strip__hint">{localizedHint}</div>}
        </section>

        <section className="quick-library">
          {liveSaved && (
            <div data-testid="review-banner" className="review-banner">
              <div className="review-banner__info">
                <div className="review-banner__title">
                  {t("review.justRecorded")}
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
                              toast.push("ok", t("row.renamedToast", { name: next }));
                              onChange();
                            } catch (err) {
                              toast.push(
                                "err",
                                t("row.renameFailed", {
                                  err: err instanceof Error ? err.message : String(err),
                                }),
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
                    <span>{lang === "zh" ? `「${liveSaved.name}」` : `"${liveSaved.name}"`}</span>
                  )}
                </div>
                <div className="review-banner__meta">
                  {fmtDur(liveSaved.duration_s)} ·{" "}
                  {t("common.frames", { count: liveSaved.frame_count })}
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
                  <span>{t("review.previewNow")}</span>
                </button>
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() => {
                    setSavedNameDraft(liveSaved.name);
                    setRenamingSaved(true);
                  }}
                >
                  {t("review.rename")}
                </button>
                <button
                  type="button"
                  className="btn btn--danger-outline btn--sm"
                  onClick={async () => {
                    try {
                      await api.remove(liveSaved.id);
                      onDismissSaved();
                      onChange();
                      toast.push("info", t("review.discardedToast", { name: liveSaved.name }));
                    } catch (e) {
                      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                    }
                  }}
                >
                  {t("review.discardRerecord")}
                </button>
                <button
                  type="button"
                  className="mini-icon-btn"
                  onClick={onDismissSaved}
                  aria-label={t("review.dismissAria")}
                >
                  <XIcon size={13} />
                </button>
              </div>
            </div>
          )}

          <div className="quick-library__header">
            <div>
              <div className="quick-library__title">
                {t("lib.title", { count: actions.length })}
              </div>
              <div className="quick-library__sub">{t("lib.sub")}</div>
            </div>
            <div className="quick-library__header-actions">
              <label className="search-field">
                <SearchIcon size={13} />
                <input
                  className="search-field__input"
                  placeholder={t("lib.filterPlaceholder")}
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
                  {t("lib.showAll", { count: actions.length })}
                </button>
              )}
            </div>
          </div>

          {selectedActions.length > 0 && (
            <div data-testid="queue-bar" className="queue-bar">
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
                <span className="queue-bar__dur">
                  {t("lib.totalDur", { dur: fmtDur(totalSelectedDur) })}
                </span>
              </div>
              <div className="queue-bar__actions">
                <button
                  type="button"
                  className="rec-row__btn rec-row__btn--ghost"
                  onClick={onClearSelection}
                >
                  {t("lib.clearSelection")}
                </button>
                <button
                  type="button"
                  className="rec-row__btn rec-row__btn--loop"
                  disabled={playDisabled || busy}
                  onClick={() => void handlePlayQueue("loop")}
                >
                  <LoopIcon size={12} />
                  <span>{t("lib.loopQueue")}</span>
                </button>
                <button
                  type="button"
                  className="rec-row__btn rec-row__btn--play"
                  disabled={playDisabled || busy}
                  onClick={() => void handlePlayQueue("once")}
                >
                  <PlayIcon size={11} />
                  <span>{t("lib.playQueue")}</span>
                </button>
              </div>
            </div>
          )}

          {visibleActions.length === 0 ? (
            <div className="quick-library__empty">
              {filterText.trim()
                ? t("lib.noMatch", { query: filterText.trim() })
                : t("lib.empty")}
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
                    active={inspectedAction?.id === a.id}
                    playDisabled={playDisabled}
                    showDelete
                    selectable
                    selected={idx >= 0}
                    queueOrder={idx >= 0 ? idx + 1 : undefined}
                    onToggleSelect={onToggleSelect}
                    isAutoPlay={settings.auto_play_action_ids.includes(a.id)}
                    onToggleAutoPlay={onToggleAutoPlay}
                    maxDuration={maxVisibleDuration}
                    onInspect={onInspectAction}
                    onChange={onChange}
                  />
                );
              })}
            </div>
          )}
        </section>
      </div>

      <div className="workspace-right">
        <ActionTriggerPanel
          action={inspectedAction}
          focusSignal={inspectFocusSignal}
          onChange={onChange}
        />
      </div>
    </div>
  );
}
