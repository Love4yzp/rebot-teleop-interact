import { LangToggle, useI18n } from "../i18n";
import { MODE_STYLE } from "../modeStyle";
import type { ActionMeta, StateSnapshot } from "../types";
import { ArmNodeIcon, BrandArmIcon, PlayIcon, SlidersIcon, StopIcon } from "./Icons";

interface Props {
  connected: boolean;
  snapshot: StateSnapshot | null;
  modeStartTs: number | null;
  actions: ActionMeta[];
  onPause: () => void;
  onResume: () => void;
  onCancelAutoPlay: () => void;
  onOpenDrawer: () => void;
  onOpenExternalDrawer: () => void;
}

function fmtClock(s: number): string {
  if (!isFinite(s) || s < 0) s = 0;
  const m = Math.floor(s / 60);
  const r = Math.floor(s - m * 60);
  return `${m}:${String(r).padStart(2, "0")}`;
}

function HardwarePills({ snapshot }: { snapshot: StateSnapshot | null }) {
  const { t } = useI18n();
  const slaveOn = snapshot?.slave_connected ?? false;
  const masterOn = snapshot?.master_connected ?? false;
  return (
    <div className="hw-pills">
      <span
        className={`hw-pill ${slaveOn ? "hw-pill--on" : "hw-pill--off"}`}
        title={
          slaveOn
            ? t("banner.slaveConnected", { port: snapshot?.slave_port ?? "" })
            : t("banner.slaveDisconnected")
        }
      >
        <span className="hw-pill__dot" />
        <ArmNodeIcon size={12} />
        {t("banner.slave")}
      </span>
      <span
        className={`hw-pill ${masterOn ? "hw-pill--on" : "hw-pill--off"}`}
        title={
          masterOn
            ? t("banner.masterConnected", { port: snapshot?.master_port ?? "" })
            : t("banner.masterDisconnected")
        }
      >
        <span className="hw-pill__dot" />
        <ArmNodeIcon size={12} />
        {t("banner.master")}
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
  const { t } = useI18n();
  if (recovering) {
    return (
      <button
        type="button"
        className="estop-btn estop-btn--solid"
        onClick={onPause}
        disabled={disabled}
        title={t("banner.abortRecoverTitle")}
      >
        <StopIcon size={13} />
        <span>{t("banner.abortRecover")}</span>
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
        title={t("banner.resumeTitle")}
      >
        <PlayIcon size={13} />
        <span>{t("banner.resume")}</span>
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
      title={t("banner.estopTitle")}
    >
      <StopIcon size={13} />
      <span>{t("banner.estop")}</span>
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
  onOpenExternalDrawer,
}: Props) {
  const { t } = useI18n();
  const extSyncTs = snapshot?.external_api?.last_catalog_sync_ts;
  const extAgeS =
    snapshot != null && extSyncTs != null && Number.isFinite(extSyncTs)
      ? snapshot.ts - extSyncTs
      : null;
  const extLive = extAgeS != null && extAgeS >= -5 && extAgeS <= 30;
  const extAgeLabel = extAgeS != null ? String(Math.max(0, Math.round(extAgeS))) : "0";

  if (!snapshot) {
    return (
      <header className="cmd-header">
        <div className="cmd-header__left">
          <span className="brand-lockup">
            <BrandArmIcon size={24} />
            <span className="brand">rebot-teleop-interact</span>
          </span>
          <span className="cmd-header__status">
            {connected ? t("banner.syncing") : t("banner.offline")}
          </span>
        </div>
        <div className="cmd-header__right">
          <button
            type="button"
            data-testid="ext-live-btn"
            data-live="false"
            className="ext-live-btn"
            onClick={onOpenExternalDrawer}
            disabled
            title={t("banner.extApiTitle")}
          >
            <span className="ext-live-btn__dot" />
            <span className="ext-live-btn__label">{t("banner.extApi")}</span>
          </button>
          <LangToggle />
          <button
            type="button"
            className="header-drawer-btn"
            onClick={onOpenDrawer}
            disabled
          >
            <SlidersIcon size={14} />
            <span className="header-drawer-btn__label">{t("banner.drawerBtn")}</span>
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
    detail = t("banner.autoPlayCountdown", { seconds: countdown.toFixed(1) });
  } else if (snapshot.mode === "offline") {
    detail = t("mode.offline.desc");
  } else if (snapshot.mode === "standby") {
    detail = snapshot.slave_torque_enabled
      ? t("mode.standby.desc")
      : t("banner.standbyDisabled");
  } else if (snapshot.mode === "released") {
    detail = snapshot.active_external_mode_name
      ? t("banner.externalRunning", { name: snapshot.active_external_mode_name })
      : t("mode.released.desc");
  } else if (snapshot.mode === "follow") {
    detail = t("mode.follow.desc");
  } else if (snapshot.mode === "record") {
    const frames = snapshot.recording_frames ?? 0;
    detail = `${fmtClock(elapsed)} · ${t("common.frames", { count: frames })}`;
  } else if (snapshot.mode === "playback" || snapshot.mode === "transition") {
    const action = actions.find((a) => a.id === snapshot.active_action_id);
    const name = action?.name ?? snapshot.active_action_id ?? "";
    const qLen = snapshot.active_queue_ids.length;
    const qTag = qLen > 1 ? ` [${snapshot.active_queue_index + 1}/${qLen}]` : "";
    if (snapshot.mode === "transition") {
      if (snapshot.transition_kind === "to_follow") detail = t("banner.transToFollow");
      else if (snapshot.transition_kind === "to_record") detail = t("banner.transToRecord");
      else if (snapshot.transition_kind === "to_home") detail = t("banner.transToHome");
      else if (snapshot.transition_kind === "to_pose") detail = t("banner.transToPose");
      else detail = t("banner.transToAction", { name, queueTag: qTag });
    } else if (action || snapshot.playback_duration_s != null) {
      const isLoop = snapshot.active_play_mode === "loop";
      const dur = snapshot.playback_duration_s ?? action?.duration_s ?? 0;
      const e = dur > 0 ? Math.min(elapsed, dur) : elapsed;
      const loopTag =
        isLoop && (snapshot.playback_loop_count ?? 0) > 0
          ? t("banner.loopCycle", { count: snapshot.playback_loop_count ?? 0 })
          : isLoop
            ? t("banner.loopTag")
            : "";
      detail = `${name}${qTag} · ${e.toFixed(1)}s / ${dur.toFixed(1)}s${loopTag}`;
    } else {
      detail = `${name}${qTag}`;
    }
  } else if (snapshot.mode === "return_to_follow") {
    detail = t("banner.returnToFollow", { seconds: fallbackElapsed.toFixed(1) });
  } else if (snapshot.mode === "paused") {
    detail = snapshot.recovering
      ? snapshot.recover_phase === "handshake"
        ? t("banner.recoverHandshake")
        : t("banner.recoverHoming")
      : snapshot.last_error || t("mode.paused.desc");
  }

  return (
    <header
      className={`cmd-header cmd-header--${snapshot.mode}`}
      style={{ "--mode-accent": style.accent } as React.CSSProperties}
    >
      <div className="cmd-header__left">
        <span className="brand-lockup" title="rebot-teleop-interact">
          <BrandArmIcon size={26} />
        </span>
        <span className={`mode-chip mode-chip--${style.status}`} title={t(style.descriptionKey)}>
          <span className={`mode-chip__dot${style.pulse ? " is-pulse" : ""}`} />
          <span>{snapshot.recovering ? t("mode.recovering.label") : t(style.labelKey)}</span>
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
            {t("banner.cancelAutoPlay")}
          </button>
        )}
      </div>

      <div className="cmd-header__right">
        <button
          type="button"
          data-testid="ext-live-btn"
          data-live={extLive ? "true" : "false"}
          className={`ext-live-btn${extLive ? " is-live" : ""}`}
          onClick={onOpenExternalDrawer}
          title={
            extLive
              ? t("banner.extLiveTitle", { sec: extAgeLabel })
              : t("banner.extApiTitle")
          }
        >
          <span className="ext-live-btn__dot" />
          <span className="ext-live-btn__label">
            {extLive ? t("banner.extLive") : t("banner.extApi")}
          </span>
        </button>
        <LangToggle />
        <button
          type="button"
          className="header-drawer-btn"
          onClick={onOpenDrawer}
          title={t("banner.drawerTitle")}
        >
          <SlidersIcon size={14} />
          <span className="header-drawer-btn__label">{t("banner.drawerBtn")}</span>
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
