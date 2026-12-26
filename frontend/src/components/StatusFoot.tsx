import type { StateSnapshot } from "../types";
import { AlertIcon, ShieldIcon } from "./Icons";

interface Props {
  connected: boolean;
  snapshot: StateSnapshot | null;
  onOpenDrawer: () => void;
  onLogout?: () => void;
}

export function StatusFoot({ connected, snapshot, onOpenDrawer, onLogout }: Props) {
  const wsClass = connected ? "foot-bar__dot--ok" : "foot-bar__dot--warn";
  const slaveOn = snapshot?.slave_connected ?? false;
  const masterOn = snapshot?.master_connected ?? false;
  const safety = snapshot?.safety_enabled ?? true;

  return (
    <footer className={`foot-bar${!safety ? " foot-bar--unsafe" : ""}`}>
      <div className="foot-bar__telemetry">
        <span className="foot-bar__item">
          <span className={`foot-bar__dot ${wsClass}`} />
          <span>{connected ? "WS" : "重连中"}</span>
        </span>
        <span
          className="foot-bar__item foot-bar__port"
          title={snapshot?.slave_port ?? "从臂未连接"}
        >
          <span
            className={`foot-bar__dot ${slaveOn ? "foot-bar__dot--ok" : "foot-bar__dot--off"}`}
          />
          <span>从 {slaveOn ? (snapshot?.slave_port ?? "OK") : "离线"}</span>
        </span>
        <span
          className="foot-bar__item foot-bar__port foot-bar__hide-sm"
          title={snapshot?.master_port ?? "主臂未连接"}
        >
          <span
            className={`foot-bar__dot ${masterOn ? "foot-bar__dot--ok" : "foot-bar__dot--off"}`}
          />
          <span>主 {masterOn ? (snapshot?.master_port ?? "OK") : "离线"}</span>
        </span>
        {snapshot && (
          <span className="foot-bar__item foot-bar__hide-sm">
            {snapshot.frame_count.toLocaleString()} ticks
          </span>
        )}
      </div>

      <div className="foot-bar__right">
        {snapshot?.last_error && (
          <span
            className="foot-bar__err"
            title={snapshot.last_error}
          >
            <AlertIcon size={12} />
            <span>{snapshot.last_error}</span>
          </span>
        )}
        {onLogout && (
          <button
            type="button"
            className="foot-bar__logout"
            onClick={onLogout}
            title="退出管理员登录"
          >
            退出
          </button>
        )}
        <button
          type="button"
          className={`foot-bar__safety-badge${safety ? " is-safe" : " is-off"}`}
          onClick={onOpenDrawer}
          title="点击打开「设备与设置」抽屉管理安全策略"
        >
          <ShieldIcon size={12} />
          <span>{safety ? "安全保护开启" : "限速保护已关"}</span>
        </button>
      </div>
    </footer>
  );
}
