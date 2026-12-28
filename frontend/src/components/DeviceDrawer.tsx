import { useEffect, useState } from "react";
import { api } from "../api";
import { useI18n } from "../i18n";
import type { ActionMeta, SettingsState, StateSnapshot } from "../types";
import { useConfirm } from "./ConfirmDialog";
import {
  ChevronDownIcon,
  ChevronUpIcon,
  LoopIcon,
  ShieldIcon,
  XIcon,
} from "./Icons";
import { useToast } from "./Toaster";

interface Props {
  open: boolean;
  snapshot: StateSnapshot | null;
  actions: ActionMeta[];
  settings: SettingsState;
  onClose: () => void;
  onSettingsChange: (next: SettingsState) => void;
  onRefresh: () => void;
}

export function DeviceDrawer({
  open,
  snapshot,
  actions,
  settings,
  onClose,
  onSettingsChange,
  onRefresh,
}: Props) {
  const { t } = useI18n();
  const toast = useToast();
  const confirm = useConfirm();
  const [busy, setBusy] = useState(false);
  const [delayDraft, setDelayDraft] = useState(settings.auto_play_delay_s);

  useEffect(() => {
    setDelayDraft(settings.auto_play_delay_s);
  }, [settings.auto_play_delay_s]);

  useEffect(() => {
    if (!open) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const slaveOn = snapshot?.slave_connected ?? false;
  const masterOn = snapshot?.master_connected ?? false;
  const safety = snapshot?.safety_enabled ?? true;
  const mode = snapshot?.mode ?? "offline";
  const isReleased = mode === "released";
  const isPaused = mode === "paused";

  const canHomeDisable =
    snapshot != null &&
    slaveOn &&
    snapshot.slave_torque_enabled &&
    (mode === "standby" || mode === "follow");

  const canRecover =
    snapshot != null &&
    slaveOn &&
    !snapshot.recovering &&
    (mode === "standby" || mode === "paused");

  const canPlayAuto =
    slaveOn &&
    (mode === "standby" || mode === "follow") &&
    settings.auto_play_action_ids.some((id) => actions.some((a) => a.id === id));

  const validAutoActions = settings.auto_play_action_ids
    .map((id) => actions.find((a) => a.id === id))
    .filter((a): a is ActionMeta => a != null);

  async function handleHomeDisable() {
    if (busy || !canHomeDisable) return;
    const ok = await confirm({
      title: t("drawer.homeDisableConfirmTitle"),
      description: t("drawer.homeDisableConfirmDesc"),
      confirmLabel: t("drawer.homeDisableConfirmBtn"),
    });
    if (!ok) return;
    setBusy(true);
    try {
      await api.homeDisable();
      toast.push("info", t("drawer.homeDisableStartedToast"));
      onClose();
    } catch (e) {
      toast.push(
        "err",
        t("drawer.homeDisableFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleRecover() {
    if (busy || !canRecover) return;
    const ok = await confirm({
      title: t("paused.recoverConfirmTitle"),
      description: t("drawer.recoverConfirmDesc"),
      confirmLabel: t("paused.recoverConfirmBtn"),
    });
    if (!ok) return;
    setBusy(true);
    try {
      toast.push("info", t("paused.recoverStartToast"));
      onClose();
      const after = await api.recover();
      if (after.mode === "paused" && !after.last_error?.includes("中止")) {
        toast.push("ok", t("drawer.recoverDoneToast"));
      }
    } catch (e) {
      toast.push(
        "err",
        t("paused.recoverFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleOwnership() {
    if (busy || !snapshot) return;
    const extId = snapshot.active_external_mode_id;
    const extName = snapshot.active_external_mode_name;
    if (!isReleased) {
      const ok = await confirm({
        title: t("drawer.releaseConfirmTitle"),
        description: t("drawer.releaseConfirmDesc"),
        confirmLabel: t("drawer.releaseConfirmBtn"),
      });
      if (!ok) return;
    } else if (extId) {
      const ok = await confirm({
        title: t("drawer.stopExtConfirmTitle", { name: extName ?? extId }),
        description: t("drawer.stopExtConfirmDesc"),
        confirmLabel: t("drawer.stopExtConfirmBtn"),
      });
      if (!ok) return;
    }
    setBusy(true);
    try {
      if (isReleased && extId) {
        await api.stopExternalMode(extId, true);
        toast.push("ok", t("drawer.stoppedExtReclaimedToast", { name: extName ?? extId }));
      } else if (isReleased) {
        await api.claimHardware(false);
        toast.push("ok", t("drawer.reclaimedToast"));
      } else {
        await api.releaseHardware();
        toast.push("info", t("drawer.releasedToast"));
      }
      onRefresh();
      onClose();
    } catch (e) {
      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleSafety() {
    if (busy || !snapshot) return;
    if (safety) {
      const ok = await confirm({
        title: t("drawer.disableSafetyConfirmTitle"),
        description: t("drawer.disableSafetyConfirmDesc"),
        confirmLabel: t("drawer.disableSafetyConfirmBtn"),
        cancelLabel: t("drawer.disableSafetyCancelBtn"),
        danger: true,
      });
      if (!ok) return;
    }
    setBusy(true);
    try {
      await api.setSafety(!safety);
      toast.push(
        safety ? "warn" : "ok",
        safety ? t("drawer.safetyDisabledToast") : t("drawer.safetyEnabledToast"),
      );
    } catch (e) {
      toast.push(
        "err",
        t("drawer.safetyFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleAutoMaster() {
    try {
      const next = await api.updateSettings({
        auto_play_enabled: !settings.auto_play_enabled,
      });
      onSettingsChange(next);
      toast.push(
        "ok",
        next.auto_play_enabled ? t("drawer.autoPlayOnToast") : t("drawer.autoPlayOffToast"),
      );
    } catch (e) {
      toast.push(
        "err",
        t("drawer.settingsFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    }
  }

  async function handleCommitDelay(val: number) {
    try {
      const next = await api.updateSettings({ auto_play_delay_s: val });
      onSettingsChange(next);
    } catch (e) {
      toast.push(
        "err",
        t("drawer.delayFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    }
  }

  async function handleMoveAutoItem(index: number, delta: -1 | 1) {
    const ids = settings.auto_play_action_ids.filter((id) =>
      actions.some((a) => a.id === id),
    );
    const target = index + delta;
    if (target < 0 || target >= ids.length) return;
    const copy = ids.slice();
    [copy[index], copy[target]] = [copy[target], copy[index]];
    try {
      const next = await api.updateSettings({ auto_play_action_ids: copy });
      onSettingsChange(next);
    } catch (e) {
      toast.push(
        "err",
        t("drawer.reorderFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    }
  }

  async function handleRemoveAutoItem(id: string) {
    const nextIds = settings.auto_play_action_ids.filter((x) => x !== id);
    try {
      const next = await api.updateSettings({
        auto_play_action_ids: nextIds,
        auto_play_enabled: nextIds.length > 0 ? settings.auto_play_enabled : false,
      });
      onSettingsChange(next);
    } catch (e) {
      toast.push(
        "err",
        t("drawer.removeAutoFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    }
  }

  async function handlePreviewAutoPlay() {
    if (!canPlayAuto || busy) return;
    const ids = validAutoActions.map((a) => a.id);
    if (ids.length === 0) return;
    setBusy(true);
    try {
      await api.playQueue(ids, "loop");
      toast.push("ok", t("drawer.previewStartedToast", { count: ids.length }));
      onClose();
    } catch (e) {
      toast.push(
        "err",
        t("drawer.previewFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleMock(which: "slave" | "master") {
    if (busy || !snapshot?.mock_mode) return;
    setBusy(true);
    try {
      await api.setMockHardware(
        which === "slave" ? { slave: !slaveOn } : { master: !masterOn },
      );
    } catch (e) {
      toast.push(
        "err",
        t("drawer.mockFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    } finally {
      setBusy(false);
    }
  }

  const keyframeMaxVelText = (
    typeof settings.keyframe_max_vel_rad_s === "number" &&
    Number.isFinite(settings.keyframe_max_vel_rad_s) &&
    settings.keyframe_max_vel_rad_s > 0
      ? settings.keyframe_max_vel_rad_s
      : 0.45
  ).toFixed(2);

  async function handleToggleKeyframeEditor() {
    if (busy || settings.keyframe_editor_locked) return;
    const nextEnabled = !settings.keyframe_editor_enabled;
    if (nextEnabled) {
      const ok = await confirm({
        title: t("drawer.keyframeEnableConfirmTitle"),
        description: t("drawer.keyframeEnableConfirmDesc", { vel: keyframeMaxVelText }),
        confirmLabel: t("drawer.keyframeEnableConfirmBtn"),
      });
      if (!ok) return;
    }
    setBusy(true);
    try {
      const next = await api.updateSettings({ keyframe_editor_enabled: nextEnabled });
      onSettingsChange(next);
      toast.push(
        "ok",
        next.keyframe_editor_enabled
          ? t("drawer.keyframeEnabledToast")
          : t("drawer.keyframeDisabledToast"),
      );
    } catch (e) {
      toast.push(
        "err",
        t("drawer.settingsFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="drawer-backdrop" onClick={onClose} role="presentation">
      <aside
        className="drawer"
        role="dialog"
        aria-modal="true"
        aria-label={t("drawer.title")}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="drawer__head">
          <span className="drawer__title">{t("drawer.title")}</span>
          <button
            type="button"
            className="icon-btn-sm"
            onClick={onClose}
            aria-label={t("drawer.closeAria")}
          >
            <XIcon size={15} />
          </button>
        </div>

        <div className="drawer__body">
          <section className="drawer-sec">
            <div className="drawer-sec__head">
              <h4>{t("drawer.maintTitle")}</h4>
              <span className="drawer-sec__sub">
                {slaveOn
                  ? snapshot?.slave_torque_enabled
                    ? t("drawer.torqueOn")
                    : t("drawer.torqueOff")
                  : t("drawer.slaveOffline")}
              </span>
            </div>
            <button
              type="button"
              className="drawer-action"
              disabled={busy || !canHomeDisable}
              onClick={() => void handleHomeDisable()}
            >
              <span>{t("drawer.homeDisable")}</span>
              <span className="drawer-action__hint">
                {snapshot?.slave_torque_enabled
                  ? t("drawer.homeDisableHintOn")
                  : t("drawer.homeDisableHintOff")}
              </span>
            </button>
            <button
              type="button"
              className="drawer-action"
              disabled={busy || !canRecover}
              onClick={() => void handleRecover()}
            >
              <span>{t("drawer.recover")}</span>
              <span className="drawer-action__hint">{t("drawer.recoverHint")}</span>
            </button>
            <button
              type="button"
              className="drawer-action"
              disabled={busy || !snapshot || isPaused}
              onClick={() => void handleOwnership()}
            >
              <span>
                {isReleased
                  ? snapshot?.active_external_mode_id
                    ? t("drawer.stopExternalAndReclaim")
                    : t("drawer.reclaimSerial")
                  : t("drawer.releaseSerial")}
              </span>
              <span className="drawer-action__hint">
                {isReleased ? t("drawer.reclaimHint") : t("drawer.releaseHint")}
              </span>
            </button>
          </section>

          <section className="drawer-sec">
            <div className="drawer-sec__head">
              <h4>{t("drawer.autoPlayTitle")}</h4>
              <button
                type="button"
                className={`toggle-pill${settings.auto_play_enabled ? " is-on" : ""}`}
                disabled={validAutoActions.length === 0}
                onClick={() => void handleToggleAutoMaster()}
              >
                {settings.auto_play_enabled ? t("drawer.enabled") : t("drawer.disabled")}
              </button>
            </div>
            {validAutoActions.length === 0 ? (
              <p className="drawer-sec__note">{t("drawer.autoPlayEmpty")}</p>
            ) : (
              <>
                <div className="auto-list">
                  {validAutoActions.map((a, i) => (
                    <div key={a.id} className="auto-list__item">
                      <span className="auto-list__idx">{i + 1}</span>
                      <span className="auto-list__name">{a.name}</span>
                      <div className="auto-list__ops">
                        <button
                          type="button"
                          className="mini-icon-btn"
                          disabled={i === 0}
                          onClick={() => void handleMoveAutoItem(i, -1)}
                          aria-label={t("drawer.moveUpAria")}
                        >
                          <ChevronUpIcon size={12} />
                        </button>
                        <button
                          type="button"
                          className="mini-icon-btn"
                          disabled={i === validAutoActions.length - 1}
                          onClick={() => void handleMoveAutoItem(i, 1)}
                          aria-label={t("drawer.moveDownAria")}
                        >
                          <ChevronDownIcon size={12} />
                        </button>
                        <button
                          type="button"
                          className="mini-icon-btn"
                          onClick={() => void handleRemoveAutoItem(a.id)}
                          aria-label={t("drawer.removeAria")}
                        >
                          <XIcon size={12} />
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
                <div className="delay-row">
                  <span>{t("drawer.autoPlayDelay")}</span>
                  <span className="mono">
                    {t("common.seconds", { count: delayDraft.toFixed(0) })}
                  </span>
                </div>
                <input
                  type="range"
                  min={1}
                  max={15}
                  step={1}
                  value={Math.round(delayDraft)}
                  onChange={(e) => setDelayDraft(Number(e.target.value))}
                  onMouseUp={() => void handleCommitDelay(delayDraft)}
                  onTouchEnd={() => void handleCommitDelay(delayDraft)}
                  onKeyUp={() => void handleCommitDelay(delayDraft)}
                  className="delay-slider"
                  aria-label={t("drawer.autoPlayDelayAria")}
                />
                <button
                  type="button"
                  className="btn btn--loop btn--block"
                  disabled={busy || !canPlayAuto}
                  onClick={() => void handlePreviewAutoPlay()}
                >
                  <LoopIcon size={13} />
                  <span>{t("drawer.previewAutoPlay")}</span>
                </button>
              </>
            )}
          </section>

          <section className={`drawer-sec${!safety ? " drawer-sec--danger" : ""}`}>
            <div className="drawer-sec__head">
              <h4 className={!safety ? "text-danger" : ""}>{t("drawer.safetyTitle")}</h4>
              <span className={`safety-tag${safety ? " is-safe" : " is-off"}`}>
                <ShieldIcon size={12} />
                {safety ? t("drawer.safetyBadgeOn") : t("drawer.safetyBadgeOff")}
              </span>
            </div>
            <p className="drawer-sec__note">{t("drawer.safetyNote")}</p>
            <button
              type="button"
              className={`btn btn--block ${safety ? "btn--danger-outline" : "btn--primary"}`}
              disabled={busy || !snapshot}
              onClick={() => void handleToggleSafety()}
            >
              {safety ? t("drawer.disableSafetyBtn") : t("drawer.enableSafetyBtn")}
            </button>
          </section>

          <section className="drawer-sec">
            <div className="drawer-sec__head">
              <h4>{t("drawer.experimentalTitle")}</h4>
              <span className="drawer-sec__sub">
                {settings.keyframe_editor_locked
                  ? t("drawer.keyframeEditorLockedBadge")
                  : t("drawer.experimentalSub")}
              </span>
            </div>
            <div className="drawer-sec__head">
              <span className="drawer-sec__label">{t("drawer.keyframeEditorLabel")}</span>
              <button
                type="button"
                role="switch"
                aria-checked={settings.keyframe_editor_enabled}
                aria-label={t("drawer.keyframeEditorLabel")}
                className={`toggle-pill${settings.keyframe_editor_enabled ? " is-on" : ""}`}
                disabled={busy || settings.keyframe_editor_locked}
                onClick={() => void handleToggleKeyframeEditor()}
              >
                {settings.keyframe_editor_locked
                  ? t("drawer.keyframeEditorLockedBadge")
                  : settings.keyframe_editor_enabled
                    ? t("drawer.enabled")
                    : t("drawer.disabled")}
              </button>
            </div>
            <p className="drawer-sec__note">
              {settings.keyframe_editor_locked
                ? t("drawer.keyframeEditorLockedNote")
                : t("drawer.keyframeEditorNote", { vel: keyframeMaxVelText })}
            </p>
          </section>

          {snapshot?.mock_mode && (
            <section className="drawer-sec">
              <div className="drawer-sec__head">
                <h4>{t("drawer.mockTitle")}</h4>
                <span className="drawer-sec__sub">{t("drawer.mockSub")}</span>
              </div>
              <div className="mock-row">
                <button
                  type="button"
                  className={`btn btn--sm ${slaveOn ? "btn--primary" : "btn--ghost"}`}
                  disabled={busy}
                  onClick={() => void handleToggleMock("slave")}
                >
                  {t("drawer.mockSlave", {
                    state: slaveOn ? t("drawer.online") : t("foot.offline"),
                  })}
                </button>
                <button
                  type="button"
                  className={`btn btn--sm ${masterOn ? "btn--primary" : "btn--ghost"}`}
                  disabled={busy}
                  onClick={() => void handleToggleMock("master")}
                >
                  {t("drawer.mockMaster", {
                    state: masterOn ? t("drawer.online") : t("foot.offline"),
                  })}
                </button>
              </div>
            </section>
          )}
        </div>
      </aside>
    </div>
  );
}
