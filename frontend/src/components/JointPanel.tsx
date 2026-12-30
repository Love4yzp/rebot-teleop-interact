import { useState } from "react";
import { useI18n } from "../i18n";
import { MODE_STYLE } from "../modeStyle";
import type { ControllerMode } from "../types";
import { ArmVisualizer } from "./ArmVisualizer";
import { ChevronDownIcon, ChevronUpIcon } from "./Icons";

interface Props {
  joints: Record<string, number> | undefined;
  masterJoints?: Record<string, number> | null;
  mode: ControllerMode;
  slaveConnected?: boolean;
  masterConnected?: boolean;
}

// Ranges match B601-DM follower radian limits
export const JOINTS: Array<{ key: string; label: string; range: [number, number] }> = [
  { key: "joint1", label: "J1", range: [-2.53, 2.53] },
  { key: "joint2", label: "J2", range: [-2.97, 0.0] },
  { key: "joint3", label: "J3", range: [-3.49, 0.0] },
  { key: "joint4", label: "J4", range: [-1.4, 1.57] },
  { key: "joint5", label: "J5", range: [-1.57, 1.57] },
  { key: "joint6", label: "J6", range: [-1.57, 1.57] },
  { key: "gripper", label: "GRIP", range: [-4.71, 0.0] },
];

const RAD_TO_DEG = 180 / Math.PI;

function normalise(v: number, [lo, hi]: [number, number]) {
  if (hi === lo) return 0;
  return Math.max(0, Math.min(1, (v - lo) / (hi - lo)));
}

function isNearSoftLimit(v: number, range: [number, number]): boolean {
  const norm = normalise(v, range);
  // For joints whose upper bound is 0.0 (home/rest pose: J2, J3, GRIP),
  // 0.0 rad is the normal stowed position rather than an over-travel warning.
  if (range[1] === 0) {
    return norm <= 0.08;
  }
  return norm <= 0.08 || norm >= 0.92;
}

export function computeMaxMasterDelta(
  slave: Record<string, number> | undefined,
  master: Record<string, number> | null | undefined,
): { label: string; deltaRad: number; deltaDeg: number; estAlignS: number } | null {
  if (!slave || !master) return null;
  let maxDelta = -1;
  let maxLabel = "";
  for (const j of JOINTS.slice(0, 6)) {
    const sv = slave[j.key];
    const mv = master[j.key];
    if (typeof sv === "number" && isFinite(sv) && typeof mv === "number" && isFinite(mv)) {
      const d = Math.abs(mv - sv);
      if (d > maxDelta) {
        maxDelta = d;
        maxLabel = j.label;
      }
    }
  }
  if (maxDelta < 0) return null;
  // Mirrors backend adaptive transition (min 1.5s, cap 0.9 rad/s)
  const estAlignS = Math.max(1.5, maxDelta / 0.9);
  return {
    label: maxLabel,
    deltaRad: maxDelta,
    deltaDeg: maxDelta * RAD_TO_DEG,
    estAlignS,
  };
}

export function JointPanel({
  joints,
  masterJoints,
  mode,
  slaveConnected = false,
  masterConnected = false,
}: Props) {
  const { t } = useI18n();
  const [unit, setUnit] = useState<"deg" | "rad">("deg");
  const [mobileOpen, setMobileOpen] = useState(false);

  const accent = MODE_STYLE[mode].accent;
  const js = joints ?? {};
  const mjs = masterConnected && masterJoints ? masterJoints : null;

  const warnings: string[] = [];
  for (const j of JOINTS) {
    const v = js[j.key];
    if (typeof v === "number" && isFinite(v) && isNearSoftLimit(v, j.range)) {
      warnings.push(j.label);
    }
  }

  function formatVal(rad: number): string {
    return unit === "deg" ? `${(rad * RAD_TO_DEG).toFixed(1)}°` : rad.toFixed(2);
  }

  return (
    <aside className={`joint-panel${mobileOpen ? " is-mobile-open" : ""}`}>
      <button
        type="button"
        className="joint-panel__mobile-summary"
        onClick={() => setMobileOpen((v) => !v)}
        aria-expanded={mobileOpen}
      >
        <span className="joint-panel__mobile-left">
          <span className="joint-panel__mobile-title">{t("joint.mobileTitle")}</span>
          {!slaveConnected ? (
            <span className="joint-panel__mobile-sub">{t("joint.waitingSlave")}</span>
          ) : warnings.length > 0 ? (
            <span className="joint-panel__mobile-warn">
              {t("joint.nearSoftLimit", { joints: warnings.join(" / ") })}
            </span>
          ) : (
            <span className="joint-panel__mobile-sub">{t("joint.allSafe")}</span>
          )}
        </span>
        <span className="joint-panel__mobile-toggle">
          {mobileOpen ? (
            <>
              <span>{t("joint.collapse")}</span>
              <ChevronUpIcon size={13} />
            </>
          ) : (
            <>
              <span>{t("joint.expand")}</span>
              <ChevronDownIcon size={13} />
            </>
          )}
        </span>
      </button>

      <div className="joint-panel__content">
        <div className="joint-panel__inner">
          <div className="joint-panel__viz-wrap">
            <ArmVisualizer
              joints={joints}
              ghostJoints={mjs && mode !== "follow" && mode !== "record" ? mjs : null}
              mode={mode}
              slaveConnected={slaveConnected}
              size="compact"
            />
          </div>
          <div className="joint-panel__top">
            <span className="joint-panel__header">{t("joint.header")}</span>
            <div className="unit-seg" role="group" aria-label={t("joint.unitAria")}>
              <button
                type="button"
                className={`unit-seg__btn${unit === "deg" ? " is-active" : ""}`}
                onClick={() => setUnit("deg")}
              >
                °
              </button>
              <button
                type="button"
                className={`unit-seg__btn${unit === "rad" ? " is-active" : ""}`}
                onClick={() => setUnit("rad")}
              >
                rad
              </button>
            </div>
          </div>

          <div className="joint-panel__bars">
            {JOINTS.map((j) => {
              const v = js[j.key];
              const present = typeof v === "number" && isFinite(v);
              const norm = present ? normalise(v, j.range) : 0;
              const nearLimit = present && isNearSoftLimit(v, j.range);
              const hasUpperLimitWarn = j.range[1] !== 0;

              const mv = mjs?.[j.key];
              const masterPresent = typeof mv === "number" && isFinite(mv);
              const masterNorm = masterPresent ? normalise(mv, j.range) : 0;

              return (
                <div
                  className={`joint-bar${nearLimit ? " is-near-limit" : ""}`}
                  key={j.key}
                  data-testid="joint-row"
                  data-joint={j.key}
                >
                  <div className="joint-bar__row">
                    <span className="joint-bar__label">{j.label}</span>
                    <span
                      data-testid="joint-value"
                      className={`joint-bar__value${nearLimit ? " is-warn" : ""}`}
                      title={
                        present
                          ? t("joint.rangeTitle", {
                              min: formatVal(j.range[0]),
                              max: formatVal(j.range[1]),
                            })
                          : t("joint.noData")
                      }
                    >
                      {present ? formatVal(v) : "—"}
                      {nearLimit ? " !" : ""}
                    </span>
                  </div>
                  <div className="joint-bar__track">
                    <div className="joint-bar__limit-zone joint-bar__limit-zone--lo" />
                    {hasUpperLimitWarn && (
                      <div className="joint-bar__limit-zone joint-bar__limit-zone--hi" />
                    )}
                    <div
                      className="joint-bar__fill"
                      style={{
                        width: `${norm * 100}%`,
                        background: !present
                          ? "var(--text-faint)"
                          : nearLimit
                            ? "var(--sc-color-warning)"
                            : accent,
                      }}
                    />
                    {j.range[0] < 0 && j.range[1] > 0 && (
                      <div className="joint-bar__center" />
                    )}
                    {masterPresent && mode !== "follow" && mode !== "record" && (
                      <div
                        className="joint-bar__ghost"
                        style={{ left: `calc(${masterNorm * 100}% - 1.5px)` }}
                        title={t("joint.masterPosTitle", { val: formatVal(mv) })}
                      />
                    )}
                  </div>
                </div>
              );
            })}
          </div>

          <div className="joint-panel__legend">
            <span>
              <i style={{ background: accent }} />
              {t("joint.legendSlave")}
            </span>
            {mjs && (
              <span>
                <i style={{ background: "var(--accent-idle)" }} />
                {t("joint.legendMaster")}
              </span>
            )}
            <span>
              <i style={{ background: "var(--accent-paused)" }} />
              {t("joint.legendLimit")}
            </span>
          </div>
        </div>
      </div>
    </aside>
  );
}
