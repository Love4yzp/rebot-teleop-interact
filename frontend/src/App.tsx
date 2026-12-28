import { useCallback, useEffect, useRef, useState } from "react";
import { api, setUnauthorizedHandler } from "./api";
import { I18nProvider, LangToggle, useI18n } from "./i18n";
import { useWs } from "./useWs";
import { playCue } from "./sound";
import type { ActionMeta, AuthStatus, ExternalModeStatus, SettingsState } from "./types";
import { ConfirmProvider } from "./components/ConfirmDialog";
import { ToastProvider, useToast } from "./components/Toaster";
import { StatusBanner } from "./components/StatusBanner";
import { JointPanel } from "./components/JointPanel";
import { StageMain } from "./components/StageMain";
import { StatusFoot } from "./components/StatusFoot";
import { ActionPicker } from "./components/ActionPicker";
import { DeviceDrawer } from "./components/DeviceDrawer";

const DEFAULT_SETTINGS: SettingsState = {
  auto_play_enabled: false,
  auto_play_action_ids: [],
  auto_play_delay_s: 3.0,
  keyframe_editor_enabled: false,
  keyframe_editor_locked: false,
  keyframe_max_vel_rad_s: 0.45,
};

export default function App() {
  return (
    <I18nProvider>
      <ToastProvider>
        <ConfirmProvider>
          <AppInner />
        </ConfirmProvider>
      </ToastProvider>
    </I18nProvider>
  );
}

function AppInner() {
  const { lang, t } = useI18n();
  const toast = useToast();
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  const [loginToken, setLoginToken] = useState("");
  const [loginError, setLoginError] = useState<string | null>(null);
  const [loginBusy, setLoginBusy] = useState(false);

  useEffect(() => {
    setLoginError(null);
  }, [lang]);

  const authReady = auth !== null;
  const isAuthenticated = auth !== null && (auth.auth_mode === "open" || auth.authenticated);
  const { connected, snapshot, modeStartTs } = useWs(isAuthenticated);
  const [actions, setActions] = useState<ActionMeta[]>([]);
  const [settings, setSettings] = useState<SettingsState>(DEFAULT_SETTINGS);
  const [externalModes, setExternalModes] = useState<ExternalModeStatus[]>([]);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [recentSavedAction, setRecentSavedAction] = useState<ActionMeta | null>(null);
  const [error, setError] = useState<string | null>(null);
  const lastModeRef = useRef<string | null>(null);
  const lastExtIdRef = useRef<string | null>(null);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      setAuth((prev) =>
        prev?.auth_mode === "token" ? { auth_mode: "token", authenticated: false } : prev,
      );
    });
    return () => setUnauthorizedHandler(null);
  }, []);

  useEffect(() => {
    let cancelled = false;
    void api
      .authStatus()
      .then((status) => {
        if (!cancelled) setAuth(status);
      })
      .catch(() => {
        if (!cancelled) setAuth({ auth_mode: "open", authenticated: true });
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const handleLogin = useCallback(
    async (e: React.FormEvent) => {
      e.preventDefault();
      if (!loginToken.trim()) {
        setLoginError(t("login.emptyToken"));
        return;
      }
      setLoginBusy(true);
      setLoginError(null);
      try {
        const status = await api.login(loginToken.trim());
        setLoginToken("");
        setError(null);
        setAuth(status);
      } catch (err) {
        setLoginError(err instanceof Error ? err.message : t("login.failed"));
      } finally {
        setLoginBusy(false);
      }
    },
    [loginToken, t],
  );

  const handleLogout = useCallback(async () => {
    try {
      await api.logout();
    } catch {
      /* ignore */
    }
    setAuth({ auth_mode: "token", authenticated: false });
  }, []);

  const toggleSelect = useCallback((id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );
  }, []);

  const clearSelection = useCallback(() => setSelectedIds([]), []);

  const handlePause = useCallback(async () => {
    try {
      await api.pause();
      toast.push("info", t("app.pausedToast"));
    } catch (e) {
      toast.push("err", t("app.pauseFailed", { err: e instanceof Error ? e.message : String(e) }));
    }
  }, [toast, t]);

  const handleResume = useCallback(async () => {
    try {
      await api.resume();
      toast.push("ok", t("app.resumedToast"));
    } catch (e) {
      toast.push("err", t("app.resumeFailed", { err: e instanceof Error ? e.message : String(e) }));
    }
  }, [toast, t]);

  const handleCancelAutoPlay = useCallback(async () => {
    try {
      await api.standby();
      toast.push("info", t("app.autoPlayCancelledToast"));
    } catch (e) {
      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
    }
  }, [toast, t]);

  const refresh = useCallback(async () => {
    try {
      const [list, cfg, ext] = await Promise.all([
        api.listActions(),
        api.getSettings(),
        api.listExternalModes(true).catch(() => [] as ExternalModeStatus[]),
      ]);
      setActions(list);
      setSettings(cfg);
      setExternalModes(ext);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    if (isAuthenticated) {
      void refresh();
    }
  }, [isAuthenticated, refresh]);

  useEffect(() => {
    if (!snapshot) return;
    const prev = lastModeRef.current;
    const prevExt = lastExtIdRef.current;
    lastModeRef.current = snapshot.mode;
    lastExtIdRef.current = snapshot.active_external_mode_id;

    // Audio cue when smooth alignment completes and frame capture starts
    if (prev === "transition" && snapshot.mode === "record") {
      playCue("record-start");
    }

    const modeChanged =
      prev != null &&
      prev !== snapshot.mode &&
      (snapshot.mode === "standby" || snapshot.mode === "follow" || snapshot.mode === "released");
    const extChanged = prev != null && prevExt !== snapshot.active_external_mode_id;
    if (modeChanged || extChanged) {
      void refresh();
    }
  }, [snapshot, refresh]);

  // Global keyboard ergonomics: Esc (E-stop), Space (stop play/record), R (record), T (teleop)
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.metaKey || e.ctrlKey || e.altKey) return;

      const m = snapshot?.mode;
      const isMoving =
        snapshot?.recovering ||
        m === "playback" ||
        m === "transition" ||
        m === "follow" ||
        m === "record" ||
        m === "return_to_follow";

      // Escape: emergency stop when moving or recovering (takes priority even when an input is focused)
      if (e.key === "Escape") {
        if (pickerOpen || drawerOpen) return;
        if (isMoving) {
          e.preventDefault();
          void handlePause();
        }
        return;
      }

      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;

      if (pickerOpen || drawerOpen || !snapshot) return;

      if (e.code === "Space") {
        if (m === "playback") {
          e.preventDefault();
          void api
            .stopPlay()
            .then(() => toast.push("info", t("play.stoppedToast")))
            .catch((err) => toast.push("err", String(err)));
        } else if (m === "record") {
          e.preventDefault();
          void api
            .stopRecord()
            .then((a) => {
              playCue("record-stop");
              setRecentSavedAction(a);
              toast.push("ok", t("record.savedShortToast", { name: a.name }));
              void refresh();
            })
            .catch((err) => toast.push("err", String(err)));
        }
        return;
      }

      const key = e.key.toLowerCase();
      const canTeleop = snapshot.slave_connected && snapshot.master_connected;
      if (key === "r" && canTeleop) {
        if (m === "standby" || m === "follow") {
          e.preventDefault();
          void api
            .startRecord()
            .then(() =>
              toast.push(
                "info",
                m === "follow"
                  ? t("workspace.recordStartFollowToast")
                  : t("workspace.recordStartAlignShortToast"),
              ),
            )
            .catch((err) => toast.push("err", String(err)));
        } else if (m === "record") {
          e.preventDefault();
          void api
            .stopRecord()
            .then((a) => {
              playCue("record-stop");
              setRecentSavedAction(a);
              toast.push("ok", t("record.savedShortToast", { name: a.name }));
              void refresh();
            })
            .catch((err) => toast.push("err", String(err)));
        }
      } else if (key === "t" && canTeleop) {
        if (m === "standby") {
          e.preventDefault();
          void api
            .follow()
            .then(() => toast.push("ok", t("workspace.teleopEnteringToast")))
            .catch((err) => toast.push("err", String(err)));
        } else if (m === "follow") {
          e.preventDefault();
          void api
            .standby()
            .then(() => toast.push("info", t("workspace.teleopExitedToast")))
            .catch((err) => toast.push("err", String(err)));
        }
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [snapshot, pickerOpen, drawerOpen, handlePause, toast, refresh, t]);

  const handleToggleAutoPlay = useCallback(
    async (actionId: string) => {
      try {
        const exists = settings.auto_play_action_ids.includes(actionId);
        const nextIds = exists
          ? settings.auto_play_action_ids.filter((id) => id !== actionId)
          : [...settings.auto_play_action_ids, actionId];
        const next = await api.updateSettings({
          auto_play_action_ids: nextIds,
          auto_play_enabled: nextIds.length > 0 ? true : false,
        });
        setSettings(next);
        const act = actions.find((a) => a.id === actionId);
        const name = act?.name ?? actionId;
        toast.push(
          "ok",
          !exists
            ? t("app.autoPlayAddedToast", { name })
            : t("app.autoPlayRemovedToast", { name }),
        );
      } catch (e) {
        toast.push(
          "err",
          t("drawer.settingsFailed", { err: e instanceof Error ? e.message : String(e) }),
        );
      }
    },
    [settings, actions, toast, t],
  );

  const mode = snapshot?.mode ?? "offline";
  // Play is enabled whenever slave is online and controller is in standby or follow (master NOT required)
  const playDisabled = !(snapshot?.slave_connected && (mode === "standby" || mode === "follow"));

  const needsLogin = authReady && auth.auth_mode === "token" && !auth.authenticated;

  return (
    <>
      {needsLogin && (
        <div className="conn-overlay">
          <form className="conn-card login-form" onSubmit={(e) => void handleLogin(e)}>
            <div className="login-form__head">
              <span className="brand">rebot-teleop-interact</span>
              <LangToggle />
            </div>
            <div className="conn-card__title">{t("login.title")}</div>
            <div className="conn-card__hint">{t("login.hint")}</div>
            <input
              type="password"
              className="login-input"
              placeholder={t("login.placeholder")}
              value={loginToken}
              onChange={(e) => setLoginToken(e.target.value)}
              autoFocus
              autoComplete="current-password"
              aria-label={t("login.ariaToken")}
            />
            {loginError && (
              <div className="login-error" role="alert">
                {loginError}
              </div>
            )}
            <button type="submit" className="login-btn" disabled={loginBusy}>
              {loginBusy ? t("login.submitting") : t("login.submit")}
            </button>
          </form>
        </div>
      )}

      {isAuthenticated && !connected && (
        <div className="conn-overlay">
          <div className="conn-card">
            <div className="conn-card__spinner" />
            <div className="conn-card__title">{t("conn.title")}</div>
            <div className="conn-card__hint">{t("conn.hint")}</div>
          </div>
        </div>
      )}

      <div className="app-shell">
        <div className="app-shell__top">
          <StatusBanner
            connected={connected}
            snapshot={snapshot}
            modeStartTs={modeStartTs}
            actions={actions}
            onPause={() => void handlePause()}
            onResume={() => void handleResume()}
            onCancelAutoPlay={() => void handleCancelAutoPlay()}
            onOpenDrawer={() => setDrawerOpen(true)}
          />
          {error && (
            <div className="error-banner" role="alert">
              <span>{error}</span>
              <button
                type="button"
                className="error-banner__close"
                onClick={() => setError(null)}
                aria-label={t("common.close")}
              >
                ✕
              </button>
            </div>
          )}
        </div>

        <JointPanel
          joints={snapshot?.joint_states}
          masterJoints={snapshot?.master_joint_states}
          mode={mode}
          slaveConnected={snapshot?.slave_connected}
          masterConnected={snapshot?.master_connected}
        />

        <main className="main-stage">
          {snapshot ? (
            <StageMain
              snapshot={snapshot}
              modeStartTs={modeStartTs}
              actions={actions}
              settings={settings}
              externalModes={externalModes}
              selectedIds={selectedIds}
              playDisabled={playDisabled}
              recentSavedAction={recentSavedAction}
              onDismissSaved={() => setRecentSavedAction(null)}
              onRecordedAction={(a) => setRecentSavedAction(a)}
              onToggleSelect={toggleSelect}
              onClearSelection={clearSelection}
              onChange={() => void refresh()}
              onToggleAutoPlay={(id) => void handleToggleAutoPlay(id)}
              onOpenPicker={() => setPickerOpen(true)}
              onPause={() => void handlePause()}
            />
          ) : null}
        </main>

        <StatusFoot
          connected={connected}
          snapshot={snapshot}
          onOpenDrawer={() => setDrawerOpen(true)}
          onLogout={auth?.auth_mode === "token" && auth.authenticated ? () => void handleLogout() : undefined}
        />
      </div>

      {pickerOpen && (
        <ActionPicker
          actions={actions}
          settings={settings}
          selectedIds={selectedIds}
          playDisabled={playDisabled}
          onToggleSelect={toggleSelect}
          onClearSelection={clearSelection}
          onClose={() => setPickerOpen(false)}
          onChange={() => void refresh()}
          onToggleAutoPlay={(id) => void handleToggleAutoPlay(id)}
        />
      )}

      <DeviceDrawer
        open={drawerOpen}
        snapshot={snapshot}
        actions={actions}
        settings={settings}
        onClose={() => setDrawerOpen(false)}
        onSettingsChange={setSettings}
        onRefresh={() => void refresh()}
      />
    </>
  );
}
