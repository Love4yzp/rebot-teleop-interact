import { useI18n } from "../i18n";
import type { StateSnapshot } from "../types";
import { AlertIcon, ShieldIcon } from "./Icons";

interface Props {
  connected: boolean;
  snapshot: StateSnapshot | null;
  onOpenDrawer: () => void;
  onLogout?: () => void;
}

export function StatusFoot({ connected, snapshot, onOpenDrawer, onLogout }: Props) {
  const { t } = useI18n();
  const wsClass = connected ? "foot-bar__dot--ok" : "foot-bar__dot--warn";
  const slaveOn = snapshot?.slave_connected ?? false;
  const masterOn = snapshot?.master_connected ?? false;
  const safety = snapshot?.safety_enabled ?? true;

  return (
    <footer className={`foot-bar${!safety ? " foot-bar--unsafe" : ""}`}>
      <div className="foot-bar__telemetry">
        <span className="foot-bar__item">
          <span className={`foot-bar__dot ${wsClass}`} />
          <span>{connected ? t("foot.wsOk") : t("foot.wsReconnecting")}</span>
        </span>
        <span
          className="foot-bar__item foot-bar__port"
          title={snapshot?.slave_port ?? t("banner.slaveDisconnected")}
        >
          <span
            className={`foot-bar__dot ${slaveOn ? "foot-bar__dot--ok" : "foot-bar__dot--off"}`}
          />
          <span>
            {t("foot.slaveShort")} {slaveOn ? (snapshot?.slave_port ?? "OK") : t("foot.offline")}
          </span>
        </span>
        <span
          className="foot-bar__item foot-bar__port foot-bar__hide-sm"
          title={snapshot?.master_port ?? t("banner.masterDisconnected")}
        >
          <span
            className={`foot-bar__dot ${masterOn ? "foot-bar__dot--ok" : "foot-bar__dot--off"}`}
          />
          <span>
            {t("foot.masterShort")} {masterOn ? (snapshot?.master_port ?? "OK") : t("foot.offline")}
          </span>
        </span>
        {snapshot && (
          <span className="foot-bar__item foot-bar__hide-sm">
            {t("foot.ticks", { count: snapshot.frame_count.toLocaleString() })}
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
            title={t("foot.logoutTitle")}
          >
            {t("foot.logout")}
          </button>
        )}
        <button
          type="button"
          className={`foot-bar__safety-badge${safety ? " is-safe" : " is-off"}`}
          onClick={onOpenDrawer}
          title={t("foot.safetyTitle")}
        >
          <ShieldIcon size={12} />
          <span>{safety ? t("foot.safetyOn") : t("foot.safetyOff")}</span>
        </button>
      </div>
    </footer>
  );
}
