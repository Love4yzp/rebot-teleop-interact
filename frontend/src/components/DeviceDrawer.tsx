import { useEffect, useState } from "react";
import { api } from "../api";
import { useI18n } from "../i18n";
import type { ActionMeta, AuthStatus, SettingsState, StateSnapshot } from "../types";
import { useConfirm } from "./ConfirmDialog";
import {
  ChevronDownIcon,
  ChevronUpIcon,
  LoopIcon,
  ShieldIcon,
  XIcon,
} from "./Icons";
import { useToast } from "./Toaster";

const CLI_RESET_CMD = "docker exec rebot-teleop-interact python -m backend.auth_cli reset";

async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* fall through to legacy textarea copy */
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

export type DrawerTab = "device" | "external" | "system";

const DRAWER_TABS: readonly DrawerTab[] = ["device", "external", "system"];

interface Props {
  open: boolean;
  initialTab?: DrawerTab;
  auth: AuthStatus | null;
  snapshot: StateSnapshot | null;
  actions: ActionMeta[];
  settings: SettingsState;
  onClose: () => void;
  onAuthChange: (next: AuthStatus) => void;
  onSettingsChange: (next: SettingsState) => void;
  onRefresh: () => void;
  onLogout?: () => void;
}

export function DeviceDrawer({
  open,
  initialTab = "device",
  auth,
  snapshot,
  actions,
  settings,
  onClose,
  onAuthChange,
  onSettingsChange,
  onRefresh,
  onLogout,
}: Props) {
  const { t } = useI18n();
  const toast = useToast();
  const confirm = useConfirm();
  const [activeTab, setActiveTab] = useState<DrawerTab>(initialTab);
  const [busy, setBusy] = useState(false);
  const [delayDraft, setDelayDraft] = useState(settings.auto_play_delay_s);
  const [showPwdForm, setShowPwdForm] = useState(false);
  const [curPwd, setCurPwd] = useState("");
  const [newPwd, setNewPwd] = useState("");
  const [confirmPwd, setConfirmPwd] = useState("");
  const [pwdError, setPwdError] = useState<string | null>(null);
  const [revealedKey, setRevealedKey] = useState<string | null>(null);

  useEffect(() => {
    if (open) {
      setActiveTab(initialTab);
    }
  }, [open, initialTab]);

  useEffect(() => {
    setDelayDraft(settings.auto_play_delay_s);
  }, [settings.auto_play_delay_s]);

  useEffect(() => {
    if (!open) {
      setShowPwdForm(false);
      setCurPwd("");
      setNewPwd("");
      setConfirmPwd("");
      setPwdError(null);
      setRevealedKey(null);
      return;
    }
    void api
      .authStatus()
      .then((status) => onAuthChange(status))
      .catch(() => {
        /* ignore */
      });
  }, [open, onAuthChange]);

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

  async function handleCopy(text: string) {
    const ok = await copyToClipboard(text);
    toast.push(ok ? "ok" : "warn", ok ? t("drawer.copiedToast") : t("drawer.copyFailedToast"));
  }

  async function handleSubmitPassword(e: React.FormEvent) {
    e.preventDefault();
    if (busy || !auth) return;
    const isInitialSetup = !auth.password_configured && !auth.env_admin_token_active;
    if (!isInitialSetup && !curPwd.trim()) {
      setPwdError(t("drawer.currentPasswordRequired"));
      return;
    }
    if (newPwd.trim().length < 8) {
      setPwdError(t("setup.tooShort"));
      return;
    }
    if (newPwd.length > 128) {
      setPwdError(t("setup.tooLong"));
      return;
    }
    if (newPwd !== confirmPwd) {
      setPwdError(t("setup.mismatch"));
      return;
    }
    setBusy(true);
    setPwdError(null);
    try {
      const next = isInitialSetup
        ? await api.setupPassword(newPwd)
        : await api.changePassword(curPwd, newPwd);
      onAuthChange(next);
      setShowPwdForm(false);
      setCurPwd("");
      setNewPwd("");
      setConfirmPwd("");
      toast.push(
        "ok",
        isInitialSetup ? t("drawer.passwordSetToast") : t("drawer.passwordChangedToast"),
      );
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setPwdError(msg);
      toast.push("err", t("drawer.passwordFailed", { err: msg }));
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateTriggerKey() {
    if (busy || !auth) return;
    if (auth.trigger_key_configured) {
      const ok = await confirm({
        title: t("drawer.extApiRotateConfirmTitle"),
        description: t("drawer.extApiRotateConfirmDesc", {
          prefix: auth.trigger_key_prefix ?? "rbt_",
        }),
        confirmLabel: t("drawer.extApiRotateConfirmBtn"),
        danger: true,
      });
      if (!ok) return;
    }
    setBusy(true);
    try {
      const res = await api.createTriggerKey();
      setRevealedKey(res.key);
      onAuthChange({
        ...auth,
        trigger_key_configured: true,
        trigger_key_prefix: res.prefix,
      });
      toast.push("ok", t("drawer.extApiGeneratedToast"));
    } catch (err) {
      toast.push(
        "err",
        t("drawer.extApiKeyFailed", { err: err instanceof Error ? err.message : String(err) }),
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleRevokeTriggerKey() {
    if (busy || !auth || !auth.trigger_key_configured) return;
    const ok = await confirm({
      title: t("drawer.extApiRevokeConfirmTitle"),
      description: t("drawer.extApiRevokeConfirmDesc", {
        prefix: auth.trigger_key_prefix ?? "rbt_",
      }),
      confirmLabel: t("drawer.extApiRevokeConfirmBtn"),
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      const next = await api.revokeTriggerKey();
      setRevealedKey(null);
      onAuthChange(next);
      toast.push("info", t("drawer.extApiRevokedToast"));
    } catch (err) {
      toast.push(
        "err",
        t("drawer.extApiKeyFailed", { err: err instanceof Error ? err.message : String(err) }),
      );
    } finally {
      setBusy(false);
    }
  }

  const origin = typeof window !== "undefined" ? window.location.origin : "";
  const nowTs = snapshot?.ts ?? Date.now() / 1000;
  const extApi = snapshot?.external_api;
  const authModeBadge =
    auth?.auth_mode === "password"
      ? t("drawer.authModePassword")
      : auth?.auth_mode === "token"
        ? t("drawer.authModeToken")
        : auth?.auth_mode === "setup_required"
          ? t("drawer.authModeSetup")
          : t("drawer.authModeOpen");
  const isInitialPasswordSetup = auth != null && !auth.password_configured && !auth.env_admin_token_active;

  const extApiBadge = auth?.trigger_key_configured
    ? t("drawer.extApiBadgeKey", { prefix: auth.trigger_key_prefix ?? "rbt_" })
    : auth?.env_trigger_token_active
      ? t("drawer.extApiBadgeEnv")
      : auth?.auth_mode === "open"
        ? t("drawer.extApiBadgeOpen")
        : t("drawer.extApiBadgeUnset");

  const extApiAuthSummary = auth
    ? auth.trigger_key_configured && auth.env_trigger_token_active
      ? t("drawer.extApiAuthBoth", { prefix: auth.trigger_key_prefix ?? "rbt_" })
      : auth.trigger_key_configured
        ? t("drawer.extApiAuthKeyOnly", { prefix: auth.trigger_key_prefix ?? "rbt_" })
        : auth.env_trigger_token_active
          ? t("drawer.extApiAuthEnvOnly")
          : auth.auth_mode === "open"
            ? t("drawer.extApiAuthOpen")
            : t("drawer.extApiAuthNone")
    : t("drawer.extApiAuthOpen");

  function fmtAgo(ts: number | null | undefined): string {
    if (ts == null || !Number.isFinite(ts)) return "0";
    return String(Math.max(0, Math.round(nowTs - ts)));
  }

  const tabLabels: Record<DrawerTab, string> = {
    device: t("drawer.tabDevice"),
    external: t("drawer.tabExternal"),
    system: t("drawer.tabSystem"),
  };

  function handleTabKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    const idx = DRAWER_TABS.indexOf(activeTab);
    if (e.key === "ArrowRight") {
      e.preventDefault();
      setActiveTab(DRAWER_TABS[(idx + 1) % DRAWER_TABS.length]);
    } else if (e.key === "ArrowLeft") {
      e.preventDefault();
      setActiveTab(DRAWER_TABS[(idx - 1 + DRAWER_TABS.length) % DRAWER_TABS.length]);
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

        <div
          className="drawer-tabs"
          role="tablist"
          aria-label={t("drawer.tabsAria")}
          onKeyDown={handleTabKeyDown}
        >
          {DRAWER_TABS.map((tab) => {
            const isSelected = activeTab === tab;
            return (
              <button
                key={tab}
                id={`drawer-tab-${tab}`}
                type="button"
                role="tab"
                aria-selected={isSelected}
                aria-controls={`drawer-panel-${tab}`}
                tabIndex={isSelected ? 0 : -1}
                className={`drawer-tab${isSelected ? " is-active" : ""}`}
                onClick={() => setActiveTab(tab)}
              >
                {tabLabels[tab]}
              </button>
            );
          })}
        </div>

        <div className="drawer__body">
          {activeTab === "device" && (
            <div
              id="drawer-panel-device"
              role="tabpanel"
              aria-labelledby="drawer-tab-device"
              className="drawer-tabpanel"
            >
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
                        {t("common.seconds", { count: delayDraft.toFixed(0) })} ·{" "}
                        {t("drawer.autoPlayDelayRange")}
                      </span>
                    </div>
                    <input
                      type="range"
                      min={1}
                      max={30}
                      step={1}
                      value={Math.min(30, Math.max(1, Math.round(delayDraft)))}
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
            </div>
          )}

          {activeTab === "external" && (
            <div
              id="drawer-panel-external"
              role="tabpanel"
              aria-labelledby="drawer-tab-external"
              className="drawer-tabpanel"
            >
              <section className="drawer-sec" data-section="external-api" data-testid="drawer-section-external-api">
                <div className="drawer-sec__head">
                  <h4>{t("drawer.extApiTitle")}</h4>
                  <span className="drawer-sec__sub">{extApiBadge}</span>
                </div>
                <p className="drawer-sec__note">{t("drawer.extApiDesc")}</p>

                <div className="drawer-code-block">
                  <div className="drawer-code-block__label">{t("drawer.extApiEndpointLabel")}</div>
                  <div className="drawer-code-row">
                    <code className="drawer-code">{`${origin}/api/catalog`}</code>
                    <button
                      type="button"
                      className="btn btn--xs btn--ghost"
                      onClick={() => void handleCopy(origin)}
                    >
                      {t("drawer.extApiCopyBase")}
                    </button>
                  </div>
                  <div className="drawer-code-row">
                    <code className="drawer-code">{`${origin}/api/trigger`}</code>
                  </div>
                </div>

                <div className="drawer-kv">
                  <span className="drawer-kv__label">{t("drawer.extApiAuthStatusLabel")}</span>
                  <span className="drawer-kv__val">{extApiAuthSummary}</span>
                </div>

                <div className="drawer-activity" data-testid="drawer-activity">
                  <div className="drawer-code-block__label">{t("drawer.extApiActivityLabel")}</div>
                  <div className="drawer-activity__line">
                    {extApi?.last_catalog_sync_ts != null
                      ? t("drawer.extApiCatalogSynced", {
                          sec: fmtAgo(extApi.last_catalog_sync_ts),
                          client: extApi.last_catalog_client ?? "-",
                        })
                      : t("drawer.extApiNoCatalog")}
                  </div>
                  <div className="drawer-activity__line">
                    {extApi?.last_trigger_ts != null
                      ? t("drawer.extApiLastTrigger", {
                          action: extApi.last_trigger_action ?? "-",
                          status: extApi.last_trigger_status ?? "-",
                          sec: fmtAgo(extApi.last_trigger_ts),
                          client: extApi.last_trigger_client ?? "-",
                        })
                      : t("drawer.extApiNoTrigger")}
                  </div>
                  {extApi?.last_stop_ts != null && (
                    <div className="drawer-activity__line">
                      {t("drawer.extApiLastStop", {
                        sec: fmtAgo(extApi.last_stop_ts),
                        client: extApi.last_stop_client ?? "-",
                      })}
                    </div>
                  )}
                </div>

                {revealedKey && (
                  <div className="drawer-secret-card" role="region" aria-label={t("drawer.extApiOneTimeTitle")}>
                    <div className="drawer-secret-card__title">{t("drawer.extApiOneTimeTitle")}</div>
                    <code className="drawer-secret-card__key" data-testid="drawer-secret-key">{revealedKey}</code>
                    <p className="drawer-sec__note">{t("drawer.extApiOneTimeHint")}</p>
                    <div className="drawer-inline-form__actions">
                      <button
                        type="button"
                        className="btn btn--sm btn--primary"
                        onClick={() => void handleCopy(revealedKey)}
                      >
                        {t("drawer.extApiCopyKey")}
                      </button>
                      <button
                        type="button"
                        className="btn btn--sm btn--ghost"
                        onClick={() => setRevealedKey(null)}
                      >
                        {t("common.close")}
                      </button>
                    </div>
                  </div>
                )}

                {auth && (
                  <div className="drawer-inline-form__actions">
                    <button
                      type="button"
                      className="btn btn--sm btn--primary"
                      disabled={busy}
                      onClick={() => void handleCreateTriggerKey()}
                    >
                      {auth.trigger_key_configured
                        ? t("drawer.extApiRotateBtn")
                        : t("drawer.extApiGenerateBtn")}
                    </button>
                    {auth.trigger_key_configured && (
                      <button
                        type="button"
                        className="btn btn--sm btn--danger-outline"
                        disabled={busy}
                        onClick={() => void handleRevokeTriggerKey()}
                      >
                        {t("drawer.extApiRevokeBtn")}
                      </button>
                    )}
                  </div>
                )}
              </section>
            </div>
          )}

          {activeTab === "system" && (
            <div
              id="drawer-panel-system"
              role="tabpanel"
              aria-labelledby="drawer-tab-system"
              className="drawer-tabpanel"
            >
              {auth && (
                <section className="drawer-sec" data-section="security" data-testid="drawer-section-security">
                  <div className="drawer-sec__head">
                    <h4>{t("drawer.securityTitle")}</h4>
                    <span className="drawer-sec__sub">{authModeBadge}</span>
                  </div>
                  <p className="drawer-sec__note">
                    {auth.auth_mode === "open"
                      ? t("drawer.securityOpenNote")
                      : auth.auth_mode === "password"
                        ? t("drawer.securityPasswordNote")
                        : t("drawer.securityTokenNote")}
                  </p>
                  {auth.password_configured && auth.env_admin_token_active && (
                    <div className="drawer-badge-row">
                      <span className="drawer-mini-badge">{t("drawer.securityEnvTokenBadge")}</span>
                    </div>
                  )}

                  {!showPwdForm ? (
                    <button
                      type="button"
                      className="btn btn--ghost btn--block"
                      disabled={busy}
                      onClick={() => {
                        setPwdError(null);
                        setShowPwdForm(true);
                      }}
                    >
                      {auth.password_configured
                        ? t("drawer.changePasswordBtn")
                        : t("drawer.setPasswordBtn")}
                    </button>
                  ) : (
                    <form className="drawer-inline-form" onSubmit={(e) => void handleSubmitPassword(e)}>
                      {!isInitialPasswordSetup && (
                        <input
                          type="password"
                          className="drawer-input"
                          minLength={1}
                          maxLength={256}
                          placeholder={
                            auth.password_configured
                              ? t("drawer.currentPasswordPlaceholder")
                              : t("drawer.currentTokenPlaceholder")
                          }
                          aria-label={t("drawer.currentPasswordAria")}
                          autoComplete="current-password"
                          value={curPwd}
                          onChange={(e) => setCurPwd(e.target.value)}
                        />
                      )}
                      <input
                        type="password"
                        className="drawer-input"
                        minLength={8}
                        maxLength={128}
                        placeholder={t("drawer.newPasswordPlaceholder")}
                        aria-label={t("drawer.newPasswordAria")}
                        autoComplete="new-password"
                        value={newPwd}
                        onChange={(e) => setNewPwd(e.target.value)}
                      />
                      <input
                        type="password"
                        className="drawer-input"
                        minLength={8}
                        maxLength={128}
                        placeholder={t("drawer.confirmPasswordPlaceholder")}
                        aria-label={t("drawer.confirmPasswordAria")}
                        autoComplete="new-password"
                        value={confirmPwd}
                        onChange={(e) => setConfirmPwd(e.target.value)}
                      />
                      <p className="drawer-sec__note">{t("drawer.passwordRuleHint")}</p>
                      {pwdError && (
                        <div className="login-error" role="alert">
                          {pwdError}
                        </div>
                      )}
                      <div className="drawer-inline-form__actions">
                        <button
                          type="button"
                          className="btn btn--sm btn--ghost"
                          disabled={busy}
                          onClick={() => {
                            setShowPwdForm(false);
                            setCurPwd("");
                            setNewPwd("");
                            setConfirmPwd("");
                            setPwdError(null);
                          }}
                        >
                          {t("common.cancel")}
                        </button>
                        <button type="submit" className="btn btn--sm btn--primary" disabled={busy}>
                          {t("common.save")}
                        </button>
                      </div>
                    </form>
                  )}

                  <div className="drawer-code-block">
                    <div className="drawer-code-block__label">{t("drawer.cliResetLabel")}</div>
                    <div className="drawer-code-row">
                      <code className="drawer-code">{CLI_RESET_CMD}</code>
                      <button
                        type="button"
                        className="btn btn--xs btn--ghost"
                        onClick={() => void handleCopy(CLI_RESET_CMD)}
                      >
                        {t("common.copy")}
                      </button>
                    </div>
                  </div>
                </section>
              )}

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

              {onLogout && (
                <section className="drawer-sec" data-section="session" data-testid="drawer-section-session">
                  <div className="drawer-sec__head">
                    <h4>{t("drawer.sessionTitle")}</h4>
                    <span className="drawer-sec__sub">{authModeBadge}</span>
                  </div>
                  <p className="drawer-sec__note">{t("drawer.sessionNote")}</p>
                  <button
                    type="button"
                    className="btn btn--danger-outline btn--block"
                    disabled={busy}
                    onClick={() => {
                      onClose();
                      onLogout();
                    }}
                  >
                    {t("drawer.logoutBtn")}
                  </button>
                </section>
              )}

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
          )}
        </div>
      </aside>
    </div>
  );
}
