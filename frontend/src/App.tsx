import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import { useWs } from "./useWs";
import { playCue } from "./sound";
import type { ActionMeta, ExternalModeStatus, SettingsState } from "./types";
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
};

export default function App() {
  return (
    <ToastProvider>
      <ConfirmProvider>
        <AppInner />
      </ConfirmProvider>
    </ToastProvider>
  );
}

function AppInner() {
  const toast = useToast();
  const { connected, snapshot, modeStartTs } = useWs();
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

  const toggleSelect = useCallback((id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );
  }, []);

  const clearSelection = useCallback(() => setSelectedIds([]), []);

  const handlePause = useCallback(async () => {
    try {
      await api.pause();
      toast.push("info", "已急停 — 从臂保持当前位姿");
    } catch (e) {
      toast.push("err", `急停失败：${e instanceof Error ? e.message : String(e)}`);
    }
  }, [toast]);

  const handleResume = useCallback(async () => {
    try {
      await api.resume();
      toast.push("ok", "已解除锁定，回到待机");
    } catch (e) {
      toast.push("err", `解除失败：${e instanceof Error ? e.message : String(e)}`);
    }
  }, [toast]);

  const handleCancelAutoPlay = useCallback(async () => {
    try {
      await api.standby();
      toast.push("info", "已取消开机自动播放");
    } catch (e) {
      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
    }
  }, [toast]);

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
    void refresh();
  }, [refresh]);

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
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;

      const m = snapshot?.mode;
      const isMoving =
        snapshot?.recovering ||
        m === "playback" ||
        m === "transition" ||
        m === "follow" ||
        m === "record" ||
        m === "return_to_follow";

      // Escape: emergency stop when moving or recovering (takes priority unless modal open)
      if (e.key === "Escape") {
        if (pickerOpen || drawerOpen) return;
        if (isMoving) {
          e.preventDefault();
          void handlePause();
        }
        return;
      }

      if (pickerOpen || drawerOpen || !snapshot) return;

      if (e.code === "Space") {
        if (m === "playback") {
          e.preventDefault();
          void api
            .stopPlay()
            .then(() => toast.push("info", "已停止执行"))
            .catch((err) => toast.push("err", String(err)));
        } else if (m === "record") {
          e.preventDefault();
          void api
            .stopRecord()
            .then((a) => {
              playCue("record-stop");
              setRecentSavedAction(a);
              toast.push("ok", `已保存「${a.name}」`);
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
            .then(() => toast.push("info", m === "follow" ? "开始录制" : "平滑对齐主臂后开始录制..."))
            .catch((err) => toast.push("err", String(err)));
        } else if (m === "record") {
          e.preventDefault();
          void api
            .stopRecord()
            .then((a) => {
              playCue("record-stop");
              setRecentSavedAction(a);
              toast.push("ok", `已保存「${a.name}」`);
              void refresh();
            })
            .catch((err) => toast.push("err", String(err)));
        }
      } else if (key === "t" && canTeleop) {
        if (m === "standby") {
          e.preventDefault();
          void api
            .follow()
            .then(() => toast.push("ok", "正在平滑对齐主臂进入遥操..."))
            .catch((err) => toast.push("err", String(err)));
        } else if (m === "follow") {
          e.preventDefault();
          void api
            .standby()
            .then(() => toast.push("info", "已退出遥操，回到待机"))
            .catch((err) => toast.push("err", String(err)));
        }
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [snapshot, pickerOpen, drawerOpen, handlePause, toast, refresh]);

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
        toast.push(
          "ok",
          !exists
            ? `已将「${act?.name ?? actionId}」加入开机自动循环`
            : `已从开机自动循环移除「${act?.name ?? actionId}」`,
        );
      } catch (e) {
        toast.push("err", `设置失败：${e instanceof Error ? e.message : String(e)}`);
      }
    },
    [settings, actions, toast],
  );

  const mode = snapshot?.mode ?? "offline";
  // Play is enabled whenever slave is online and controller is in standby or follow (master NOT required)
  const playDisabled = !(snapshot?.slave_connected && (mode === "standby" || mode === "follow"));

  return (
    <>
      {!connected && (
        <div className="conn-overlay">
          <div className="conn-card">
            <div className="conn-card__spinner" />
            <div className="conn-card__title">正在连接到机器人服务...</div>
            <div className="conn-card__hint">如果一直无法连接，请检查后端是否在运行</div>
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
                aria-label="关闭"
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
