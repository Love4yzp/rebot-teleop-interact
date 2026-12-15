import { useEffect, useState } from "react";
import { api } from "../api";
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
      title: "慢速回零并卸力？",
      description: "从臂将慢速回到零位并关闭电机力矩（收工防发热）。请确认周围无障碍物。",
      confirmLabel: "开始回零卸力",
    });
    if (!ok) return;
    setBusy(true);
    try {
      await api.homeDisable();
      toast.push("info", "正在慢速回零并失能...");
      onClose();
    } catch (e) {
      toast.push("err", `回零失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleRecover() {
    if (busy || !canRecover) return;
    const ok = await confirm({
      title: "执行电机复位回零？",
      description: "复位将慢速回零、重新使能并握手所有电机，完成后保持锁定等待确认。",
      confirmLabel: "开始复位",
    });
    if (!ok) return;
    setBusy(true);
    try {
      toast.push("info", "开始慢速回零并重新握手电机...");
      onClose();
      const after = await api.recover();
      if (after.mode === "paused" && !after.last_error?.includes("中止")) {
        toast.push("ok", "复位完成，请确认安全后解除锁定");
      }
    } catch (e) {
      toast.push("err", `复位失败：${e instanceof Error ? e.message : String(e)}`);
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
        title: "让出机械臂串口给外部程序？",
        description: "从臂将先慢速回零失能并关闭串口，后台自动探测暂停（供语音抓取、手眼标定等外部程序使用）。",
        confirmLabel: "确认让出串口",
      });
      if (!ok) return;
    } else if (extId) {
      const ok = await confirm({
        title: `停止「${extName ?? extId}」并收回串口？`,
        description: "将停止当前外挂模式并重新接管机械臂串口。",
        confirmLabel: "停止并收回",
      });
      if (!ok) return;
    }
    setBusy(true);
    try {
      if (isReleased && extId) {
        await api.stopExternalMode(extId, true);
        toast.push("ok", `已停止「${extName ?? extId}」并收回硬件控制权`);
      } else if (isReleased) {
        await api.claimHardware(false);
        toast.push("ok", "已收回硬件控制权，正在自动重连");
      } else {
        await api.releaseHardware();
        toast.push("info", "硬件串口已让出");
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
        title: "确认关闭速度限幅与跳变急停？",
        description:
          "关闭后机械臂将以原始指令速度运动（仅保留 7 轴软限位）。请确保工作半径内无人员与障碍物。",
        confirmLabel: "确认关闭保护",
        cancelLabel: "保持开启",
        danger: true,
      });
      if (!ok) return;
    }
    setBusy(true);
    try {
      await api.setSafety(!safety);
      toast.push(
        safety ? "warn" : "ok",
        safety ? "已关闭速度限幅与跳变急停（请注意现场安全）" : "已重新开启全部安全保护",
      );
    } catch (e) {
      toast.push("err", `切换安全保护失败：${e instanceof Error ? e.message : String(e)}`);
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
      toast.push("ok", next.auto_play_enabled ? "已开启冷启动自动巡展" : "已关闭开机自动巡展");
    } catch (e) {
      toast.push("err", `设置失败：${e instanceof Error ? e.message : String(e)}`);
    }
  }

  async function handleCommitDelay(val: number) {
    try {
      const next = await api.updateSettings({ auto_play_delay_s: val });
      onSettingsChange(next);
    } catch (e) {
      toast.push("err", `更新倒计时失败：${e instanceof Error ? e.message : String(e)}`);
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
      toast.push("err", `调整顺序失败：${e instanceof Error ? e.message : String(e)}`);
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
      toast.push("err", `移出失败：${e instanceof Error ? e.message : String(e)}`);
    }
  }

  async function handlePreviewAutoPlay() {
    if (!canPlayAuto || busy) return;
    const ids = validAutoActions.map((a) => a.id);
    if (ids.length === 0) return;
    setBusy(true);
    try {
      await api.playQueue(ids, "loop");
      toast.push("ok", `已开始试播开机巡展序列（${ids.length} 个动作 · 循环）`);
      onClose();
    } catch (e) {
      toast.push("err", `试播失败：${e instanceof Error ? e.message : String(e)}`);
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
      toast.push("err", `Mock 切换失败：${e instanceof Error ? e.message : String(e)}`);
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
        aria-label="设备控制与设置"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="drawer__head">
          <span className="drawer__title">设备控制与设置</span>
          <button
            type="button"
            className="icon-btn-sm"
            onClick={onClose}
            aria-label="关闭抽屉"
          >
            <XIcon size={15} />
          </button>
        </div>

        <div className="drawer__body">
          <section className="drawer-sec">
            <div className="drawer-sec__head">
              <h4>机械臂维护</h4>
              <span className="drawer-sec__sub">
                {slaveOn
                  ? snapshot?.slave_torque_enabled
                    ? "力矩使能"
                    : "已卸力"
                  : "从臂离线"}
              </span>
            </div>
            <button
              type="button"
              className="drawer-action"
              disabled={busy || !canHomeDisable}
              onClick={() => void handleHomeDisable()}
            >
              <span>慢速回零并卸力</span>
              <span className="drawer-action__hint">
                {snapshot?.slave_torque_enabled ? "收工防发热" : "当前已卸力"}
              </span>
            </button>
            <button
              type="button"
              className="drawer-action"
              disabled={busy || !canRecover}
              onClick={() => void handleRecover()}
            >
              <span>电机复位回零</span>
              <span className="drawer-action__hint">回零并重新握手</span>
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
                    ? "停止外挂并收回串口"
                    : "收回硬件串口"
                  : "让出硬件串口"}
              </span>
              <span className="drawer-action__hint">
                {isReleased ? "恢复自动重连" : "移交外部程序"}
              </span>
            </button>
          </section>

          <section className="drawer-sec">
            <div className="drawer-sec__head">
              <h4>开机自动巡展</h4>
              <button
                type="button"
                className={`toggle-pill${settings.auto_play_enabled ? " is-on" : ""}`}
                disabled={validAutoActions.length === 0}
                onClick={() => void handleToggleAutoMaster()}
              >
                {settings.auto_play_enabled ? "已开启" : "已关闭"}
              </button>
            </div>
            {validAutoActions.length === 0 ? (
              <p className="drawer-sec__note">
                暂无开机自播动作。在动作库行末点击「⋯」即可加入巡展序列。
              </p>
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
                          aria-label="上移"
                        >
                          <ChevronUpIcon size={12} />
                        </button>
                        <button
                          type="button"
                          className="mini-icon-btn"
                          disabled={i === validAutoActions.length - 1}
                          onClick={() => void handleMoveAutoItem(i, 1)}
                          aria-label="下移"
                        >
                          <ChevronDownIcon size={12} />
                        </button>
                        <button
                          type="button"
                          className="mini-icon-btn"
                          onClick={() => void handleRemoveAutoItem(a.id)}
                          aria-label="移出"
                        >
                          <XIcon size={12} />
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
                <div className="delay-row">
                  <span>冷启动倒计时</span>
                  <span className="mono">{delayDraft.toFixed(0)} 秒</span>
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
                  aria-label="冷启动倒计时秒数"
                />
                <button
                  type="button"
                  className="btn btn--loop btn--block"
                  disabled={busy || !canPlayAuto}
                  onClick={() => void handlePreviewAutoPlay()}
                >
                  <LoopIcon size={13} />
                  <span>一键试播开机巡展序列</span>
                </button>
              </>
            )}
          </section>

          <section className={`drawer-sec${!safety ? " drawer-sec--danger" : ""}`}>
            <div className="drawer-sec__head">
              <h4 className={!safety ? "text-danger" : ""}>安全保护策略</h4>
              <span className={`safety-tag${safety ? " is-safe" : " is-off"}`}>
                <ShieldIcon size={12} />
                {safety ? "保护开启" : "限速已关"}
              </span>
            </div>
            <p className="drawer-sec__note">
              开启时对全部运动模式启用 7 轴软限位、速度斜率限幅与异常跳变自动急停。
            </p>
            <button
              type="button"
              className={`btn btn--block ${safety ? "btn--danger-outline" : "btn--primary"}`}
              disabled={busy || !snapshot}
              onClick={() => void handleToggleSafety()}
            >
              {safety ? "关闭限速与跳变急停..." : "重新开启全部安全保护"}
            </button>
          </section>

          {snapshot?.mock_mode && (
            <section className="drawer-sec">
              <div className="drawer-sec__head">
                <h4>Mock 硬件仿真</h4>
                <span className="drawer-sec__sub">开发测试</span>
              </div>
              <div className="mock-row">
                <button
                  type="button"
                  className={`btn btn--sm ${slaveOn ? "btn--primary" : "btn--ghost"}`}
                  disabled={busy}
                  onClick={() => void handleToggleMock("slave")}
                >
                  Mock 从臂：{slaveOn ? "在线" : "离线"}
                </button>
                <button
                  type="button"
                  className={`btn btn--sm ${masterOn ? "btn--primary" : "btn--ghost"}`}
                  disabled={busy}
                  onClick={() => void handleToggleMock("master")}
                >
                  Mock 主臂：{masterOn ? "在线" : "离线"}
                </button>
              </div>
            </section>
          )}
        </div>
      </aside>
    </div>
  );
}
