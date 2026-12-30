import { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import { useI18n } from "../i18n";
import type { ActionMeta, PlayMode, StateSnapshot } from "../types";
import { ArmVisualizer } from "./ArmVisualizer";
import { ChevronDownIcon, ChevronUpIcon, PlayIcon, StopIcon, XIcon } from "./Icons";
import { fmtDur } from "./RecordingRow";
import { useToast } from "./Toaster";

export interface EditorKeyframe {
  id: string;
  joint_states: Record<string, number>;
  move_duration_s: number;
  hold_duration_s: number;
}

interface Props {
  snapshot: StateSnapshot;
  maxVelRadS?: number;
  keyframes: EditorKeyframe[];
  onKeyframesChange: React.Dispatch<React.SetStateAction<EditorKeyframe[]>>;
  onBack: () => void;
  onSavedAction: (action: ActionMeta) => void;
}

const DEG_TO_RAD = Math.PI / 180;
const RAD_TO_DEG = 180 / Math.PI;
const DEFAULT_MAX_VEL_RAD_S = 0.45;
const GRIPPER_RATIO = 6.0;
const S_CURVE_PEAK = 1.5;
const MIN_MOVE_S = 0.15;
const MAX_MOVE_S = 30.0;
const MAX_HOLD_S = 10.0;
const LIMIT_EPS = 1e-5;

interface JointDef {
  key: string;
  label: string;
  degRange: [number, number];
  radRange: [number, number];
  isGripper?: boolean;
}

export const KEYFRAME_JOINTS: JointDef[] = [
  { key: "joint1", label: "J1", degRange: [-145, 145], radRange: [-145 * DEG_TO_RAD, 145 * DEG_TO_RAD] },
  { key: "joint2", label: "J2", degRange: [-170, 0], radRange: [-170 * DEG_TO_RAD, 0] },
  { key: "joint3", label: "J3", degRange: [-200, 0], radRange: [-200 * DEG_TO_RAD, 0] },
  { key: "joint4", label: "J4", degRange: [-80, 90], radRange: [-80 * DEG_TO_RAD, 90 * DEG_TO_RAD] },
  { key: "joint5", label: "J5", degRange: [-90, 90], radRange: [-90 * DEG_TO_RAD, 90 * DEG_TO_RAD] },
  { key: "joint6", label: "J6", degRange: [-90, 90], radRange: [-90 * DEG_TO_RAD, 90 * DEG_TO_RAD] },
  { key: "gripper", label: "GRIP", degRange: [-270, 0], radRange: [-270 * DEG_TO_RAD, 0], isGripper: true },
];

const ARM_KEYS = KEYFRAME_JOINTS.slice(0, 6).map((j) => j.key);

function clampJointRad(def: JointDef, val: number): number {
  const safeVal = Number.isFinite(val) ? val : 0;
  const lo = def.radRange[0] === 0 ? 0 : def.radRange[0] + LIMIT_EPS;
  const hi = def.radRange[1] === 0 ? 0 : def.radRange[1] - LIMIT_EPS;
  return Math.max(lo, Math.min(hi, safeVal));
}

function readPoseFromSnapshot(js: Record<string, number> | undefined): Record<string, number> {
  const out: Record<string, number> = {};
  for (const j of KEYFRAME_JOINTS) {
    const raw = js?.[j.key];
    out[j.key] = clampJointRad(j, typeof raw === "number" && Number.isFinite(raw) ? raw : 0);
  }
  return out;
}

function zeroPose(): Record<string, number> {
  const out: Record<string, number> = {};
  for (const j of KEYFRAME_JOINTS) {
    out[j.key] = 0;
  }
  return out;
}

function computeMinSafeDuration(
  fromPose: Record<string, number>,
  toPose: Record<string, number>,
  maxVel = DEFAULT_MAX_VEL_RAD_S,
): number {
  let maxArmDelta = 0;
  for (const k of ARM_KEYS) {
    maxArmDelta = Math.max(maxArmDelta, Math.abs((toPose[k] ?? 0) - (fromPose[k] ?? 0)));
  }
  const gripDelta = Math.abs((toPose.gripper ?? 0) - (fromPose.gripper ?? 0));
  const raw = Math.max(
    MIN_MOVE_S,
    (S_CURVE_PEAK * maxArmDelta) / maxVel,
    (S_CURVE_PEAK * gripDelta) / (maxVel * GRIPPER_RATIO),
  );
  return Math.ceil(raw * 100) / 100;
}

function newFrameId(): string {
  return `kf-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`;
}

export function KeyframeEditor({
  snapshot,
  maxVelRadS,
  keyframes,
  onKeyframesChange,
  onBack,
  onSavedAction,
}: Props) {
  const { t } = useI18n();
  const toast = useToast();
  const maxVel =
    typeof maxVelRadS === "number" && Number.isFinite(maxVelRadS) && maxVelRadS > 0
      ? maxVelRadS
      : DEFAULT_MAX_VEL_RAD_S;
  const maxVelText = maxVel.toFixed(2);
  const [unit, setUnit] = useState<"deg" | "rad">("deg");
  const [draftPose, setDraftPose] = useState<Record<string, number>>(() =>
    readPoseFromSnapshot(snapshot.joint_states),
  );
  const [actionName, setActionName] = useState("");
  const [playMode, setPlayMode] = useState<PlayMode>("once");
  const [moveBusy, setMoveBusy] = useState(false);
  const [saveBusy, setSaveBusy] = useState(false);

  // Track last commanded pose while a to_pose transition is running so rapid jog clicks accumulate
  const activeTargetRef = useRef<Record<string, number> | null>(null);

  const isMovingPose =
    snapshot.mode === "transition" && snapshot.transition_kind === "to_pose";
  const canCommand =
    snapshot.slave_connected && (snapshot.mode === "standby" || isMovingPose);

  useEffect(() => {
    if (!isMovingPose) {
      activeTargetRef.current = null;
    }
  }, [isMovingPose]);

  const currentPose = useMemo(
    () => readPoseFromSnapshot(snapshot.joint_states),
    [snapshot.joint_states],
  );

  const draftEstDuration = useMemo(
    () => computeMinSafeDuration(currentPose, draftPose, maxVel),
    [currentPose, draftPose, maxVel],
  );

  const segmentChecks = useMemo(() => {
    return keyframes.map((kf, idx) => {
      if (idx === 0) {
        const invalidHold =
          !Number.isFinite(kf.hold_duration_s) ||
          kf.hold_duration_s < 0 ||
          kf.hold_duration_s > MAX_HOLD_S;
        return { minSafe: 0, tooFast: false, invalidRange: invalidHold };
      }
      const prev = keyframes[idx - 1];
      const minSafe = computeMinSafeDuration(prev.joint_states, kf.joint_states, maxVel);
      const invalidMove =
        !Number.isFinite(kf.move_duration_s) ||
        kf.move_duration_s < MIN_MOVE_S ||
        kf.move_duration_s > MAX_MOVE_S;
      const invalidHold =
        !Number.isFinite(kf.hold_duration_s) ||
        kf.hold_duration_s < 0 ||
        kf.hold_duration_s > MAX_HOLD_S;
      const tooFast = !invalidMove && kf.move_duration_s + 1e-6 < minSafe;
      return { minSafe, tooFast, invalidRange: invalidMove || invalidHold };
    });
  }, [keyframes, maxVel]);

  const totalEstDur = useMemo(() => {
    return keyframes.reduce((sum, kf, idx) => {
      const move = idx === 0 ? 0 : Number.isFinite(kf.move_duration_s) ? Math.max(0, kf.move_duration_s) : 0;
      const hold = Number.isFinite(kf.hold_duration_s) ? Math.max(0, kf.hold_duration_s) : 0;
      return sum + move + hold;
    }, 0);
  }, [keyframes]);

  const hasTooFast = segmentChecks.some((c) => c.tooFast);
  const hasInvalidRange = segmentChecks.some((c) => c.invalidRange);
  const canSave = keyframes.length >= 2 && !hasTooFast && !hasInvalidRange && !saveBusy;

  const saveDisableReason =
    keyframes.length < 2
      ? t("kf.needTwoFrames")
      : hasInvalidRange
        ? t("kf.hasInvalidDuration")
        : hasTooFast
          ? t("kf.hasTooFastSegment")
          : null;

  function fmtAngle(rad: number, signed = false): string {
    const val = unit === "deg" ? rad * RAD_TO_DEG : rad;
    const prefix = signed && val > 0.0005 ? "+" : "";
    return unit === "deg" ? `${prefix}${val.toFixed(1)}°` : `${prefix}${val.toFixed(2)}`;
  }

  async function sendPose(target: Record<string, number>, successToast?: string) {
    if (!canCommand) return;
    setMoveBusy(true);
    activeTargetRef.current = target;
    setDraftPose(target);
    try {
      await api.moveArmPose(target);
      if (successToast) {
        toast.push("info", successToast);
      }
    } catch (e) {
      activeTargetRef.current = null;
      toast.push(
        "err",
        t("kf.moveFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    } finally {
      setMoveBusy(false);
    }
  }

  function handleJog(def: JointDef, deltaDeg: number) {
    if (!canCommand) return;
    const base = isMovingPose && activeTargetRef.current ? activeTargetRef.current : currentPose;
    const nextVal = clampJointRad(def, (base[def.key] ?? 0) + deltaDeg * DEG_TO_RAD);
    const nextPose = { ...base, [def.key]: nextVal };
    void sendPose(nextPose);
  }

  function handleGripPreset(targetDeg: number) {
    if (!canCommand) return;
    const gripDef = KEYFRAME_JOINTS[6];
    const base = isMovingPose && activeTargetRef.current ? activeTargetRef.current : currentPose;
    const nextVal = clampJointRad(gripDef, targetDeg * DEG_TO_RAD);
    const nextPose = { ...base, gripper: nextVal };
    void sendPose(nextPose);
  }

  function handleSliderChange(def: JointDef, degVal: number) {
    const nextRad = clampJointRad(def, degVal * DEG_TO_RAD);
    setDraftPose((prev) => ({ ...prev, [def.key]: nextRad }));
  }

  function handleSyncCurrent() {
    setDraftPose(currentPose);
  }

  async function handleStopMotion() {
    try {
      await api.standby();
      activeTargetRef.current = null;
      toast.push("info", t("kf.stopMotionToast"));
    } catch (e) {
      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
    }
  }

  function appendKeyframe(pose: Record<string, number>, isHome: boolean) {
    onKeyframesChange((prev) => {
      const nextIndex = prev.length + 1;
      const moveDur =
        prev.length === 0
          ? 0
          : Math.max(1.5, computeMinSafeDuration(prev[prev.length - 1].joint_states, pose, maxVel));
      toast.push(
        "ok",
        isHome
          ? t("kf.insertedHomeToast", { index: nextIndex })
          : t("kf.capturedToast", { index: nextIndex }),
      );
      return [
        ...prev,
        {
          id: newFrameId(),
          joint_states: { ...pose },
          move_duration_s: Number(moveDur.toFixed(2)),
          hold_duration_s: 0.2,
        },
      ];
    });
  }

  function handleUpdateDuration(id: string, field: "move_duration_s" | "hold_duration_s", raw: string) {
    const parsed = Number(raw);
    onKeyframesChange((prev) =>
      prev.map((kf) => (kf.id === id ? { ...kf, [field]: parsed } : kf)),
    );
  }

  function handleMoveFrame(idx: number, delta: -1 | 1) {
    onKeyframesChange((prev) => {
      const target = idx + delta;
      if (target < 0 || target >= prev.length) return prev;
      const copy = prev.slice();
      [copy[idx], copy[target]] = [copy[target], copy[idx]];
      // Ensure frame 0 has move_duration_s = 0 and promoted frame 1 has valid move duration
      return copy.map((kf, i) => {
        if (i === 0) return { ...kf, move_duration_s: 0 };
        if (kf.move_duration_s < MIN_MOVE_S) {
          const safe = Math.max(1.5, computeMinSafeDuration(copy[i - 1].joint_states, kf.joint_states, maxVel));
          return { ...kf, move_duration_s: Number(safe.toFixed(2)) };
        }
        return kf;
      });
    });
  }

  function handleDeleteFrame(id: string) {
    onKeyframesChange((prev) => {
      const filtered = prev.filter((kf) => kf.id !== id);
      return filtered.map((kf, i) => (i === 0 ? { ...kf, move_duration_s: 0 } : kf));
    });
  }

  async function handleSave() {
    if (!canSave) return;
    setSaveBusy(true);
    try {
      const payload = {
        name: actionName.trim() || null,
        default_play_mode: playMode,
        keyframes: keyframes.map((kf, idx) => ({
          joint_states: kf.joint_states,
          move_duration_s: idx === 0 ? 0 : kf.move_duration_s,
          hold_duration_s: kf.hold_duration_s,
        })),
      };
      const saved = await api.createFromKeyframes(payload);
      toast.push(
        "ok",
        t("kf.savedToast", {
          name: saved.name,
          frames: saved.frame_count,
          duration: saved.duration_s.toFixed(1),
        }),
      );
      onKeyframesChange([]);
      setActionName("");
      onSavedAction(saved);
    } catch (e) {
      toast.push(
        "err",
        t("kf.saveFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    } finally {
      setSaveBusy(false);
    }
  }

  const movePct = Math.round((snapshot.transition_progress ?? 0) * 100);

  return (
    <div data-testid="keyframe-editor" className="stage-panel kf-editor">
      <div className="kf-editor__topbar">
        <div className="kf-editor__heading">
          <div className="kf-editor__title-row">
            <h2 className="kf-editor__title">{t("kf.title")}</h2>
            <span className="beta-badge">{t("workspace.betaBadge")}</span>
          </div>
          <p className="kf-editor__subtitle">{t("kf.subtitle", { vel: maxVelText })}</p>
        </div>
        <div className="kf-editor__topbar-actions">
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
          <button type="button" className="btn btn--ghost btn--sm" onClick={onBack}>
            {t("kf.backToLibrary")}
          </button>
        </div>
      </div>

      {isMovingPose && (
        <div className="kf-motion-bar" role="status">
          <div className="kf-motion-bar__left">
            <span className="kf-motion-bar__label">{t("kf.movingLabel", { pct: movePct })}</span>
            <div className="progress-bar progress-bar--trans kf-motion-bar__track">
              <div
                className="progress-bar__fill progress-bar__fill--trans"
                style={{ width: `${movePct}%` }}
              />
            </div>
          </div>
          <button
            type="button"
            className="btn btn--danger-outline btn--sm"
            onClick={() => void handleStopMotion()}
          >
            <StopIcon size={12} />
            <span>{t("kf.stopMotion")}</span>
          </button>
        </div>
      )}

      <div className="kf-editor__grid">
        {/* Left: 7-axis safe jog & draft target sliders */}
        <section className="kf-card">
          <div className="kf-card__head">
            <h3>{t("kf.jogSectionTitle")}</h3>
            <span className="kf-card__meta">
              {t("kf.estDuration", { sec: draftEstDuration.toFixed(2), vel: maxVelText })}
            </span>
          </div>
          <p className="kf-card__hint">{t("kf.jogHint")}</p>

          <div className="kf-pose-preview">
            <ArmVisualizer
              joints={currentPose}
              ghostJoints={draftPose}
              mode={snapshot.mode}
              slaveConnected={snapshot.slave_connected}
              size="hero"
            />
            <div className="kf-pose-preview__legend" aria-hidden="true">
              <span>
                <i className="kf-legend-solid" />
                {t("kf.colCurrent")}
              </span>
              <span>
                <i className="kf-legend-dashed" />
                {t("kf.colDraft")}
              </span>
            </div>
          </div>

          <div className="kf-axis-list">
            {KEYFRAME_JOINTS.map((j) => {
              const cur = currentPose[j.key] ?? 0;
              const draft = draftPose[j.key] ?? cur;
              const delta = draft - cur;
              const draftDeg = draft * RAD_TO_DEG;

              return (
                <div key={j.key} data-testid="keyframe-axis-row" className="kf-axis-row" data-joint={j.key}>
                  <div className="kf-axis-row__top">
                    <span className="kf-axis-row__label">{j.label}</span>
                    <div className="kf-axis-row__readout mono">
                      <span title={t("kf.colCurrent")}>{fmtAngle(cur)}</span>
                      <span className="kf-axis-row__arrow">→</span>
                      <span className="kf-axis-row__draft" title={t("kf.colDraft")}>
                        {fmtAngle(draft)}
                      </span>
                      <span
                        className={`kf-axis-row__delta${Math.abs(delta) > 0.005 ? " is-changed" : ""}`}
                        title={t("kf.colDelta")}
                      >
                        ({fmtAngle(delta, true)})
                      </span>
                    </div>
                  </div>

                  <div className="kf-axis-row__controls">
                    <input
                      type="range"
                      className="kf-slider"
                      min={j.degRange[0]}
                      max={j.degRange[1]}
                      step={0.5}
                      value={Number(draftDeg.toFixed(1))}
                      aria-label={`${j.label} ${t("kf.colDraft")}`}
                      onChange={(e) => handleSliderChange(j, Number(e.target.value))}
                    />
                    <div className="kf-jog-btns">
                      {j.isGripper ? (
                        <>
                          <button
                            type="button"
                            className="kf-jog-btn"
                            disabled={!canCommand || moveBusy}
                            onClick={() => handleJog(j, -30)}
                          >
                            -30°
                          </button>
                          <button
                            type="button"
                            className="kf-jog-btn"
                            disabled={!canCommand || moveBusy}
                            onClick={() => handleJog(j, 30)}
                          >
                            +30°
                          </button>
                          <button
                            type="button"
                            className="kf-jog-btn kf-jog-btn--preset"
                            disabled={!canCommand || moveBusy}
                            onClick={() => handleGripPreset(-270)}
                          >
                            {t("kf.gripOpen")}
                          </button>
                          <button
                            type="button"
                            className="kf-jog-btn kf-jog-btn--preset"
                            disabled={!canCommand || moveBusy}
                            onClick={() => handleGripPreset(-135)}
                          >
                            {t("kf.gripHalf")}
                          </button>
                          <button
                            type="button"
                            className="kf-jog-btn kf-jog-btn--preset"
                            disabled={!canCommand || moveBusy}
                            onClick={() => handleGripPreset(0)}
                          >
                            {t("kf.gripClose")}
                          </button>
                        </>
                      ) : (
                        <>
                          <button
                            type="button"
                            className="kf-jog-btn"
                            disabled={!canCommand || moveBusy}
                            onClick={() => handleJog(j, -10)}
                          >
                            -10°
                          </button>
                          <button
                            type="button"
                            className="kf-jog-btn"
                            disabled={!canCommand || moveBusy}
                            onClick={() => handleJog(j, -2)}
                          >
                            -2°
                          </button>
                          <button
                            type="button"
                            className="kf-jog-btn"
                            disabled={!canCommand || moveBusy}
                            onClick={() => handleJog(j, 2)}
                          >
                            +2°
                          </button>
                          <button
                            type="button"
                            className="kf-jog-btn"
                            disabled={!canCommand || moveBusy}
                            onClick={() => handleJog(j, 10)}
                          >
                            +10°
                          </button>
                        </>
                      )}
                    </div>
                  </div>
                </div>
              );
            })}
          </div>

          <div className="kf-card__footer-actions">
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              onClick={handleSyncCurrent}
            >
              {t("kf.syncCurrent")}
            </button>
            <button
              type="button"
              className="btn btn--primary btn--sm"
              disabled={!canCommand || moveBusy}
              onClick={() => void sendPose(draftPose, t("kf.moveStartedToast"))}
            >
              <PlayIcon size={11} />
              <span>{t("kf.moveToTarget")}</span>
            </button>
          </div>
        </section>

        {/* Right: Keyframe timeline & action export */}
        <section className="kf-card">
          <div className="kf-card__head">
            <h3>{t("kf.timelineTitle", { count: keyframes.length })}</h3>
            <div className="kf-card__head-btns">
              <button
                type="button"
                className="btn btn--primary btn--sm"
                disabled={!snapshot.slave_connected}
                onClick={() => appendKeyframe(currentPose, false)}
              >
                {t("kf.captureCurrent")}
              </button>
              <button
                type="button"
                className="btn btn--ghost btn--sm"
                onClick={() => appendKeyframe(zeroPose(), true)}
              >
                {t("kf.insertHome")}
              </button>
            </div>
          </div>

          {keyframes.length === 0 ? (
            <div className="kf-timeline-empty">{t("kf.timelineEmpty")}</div>
          ) : (
            <div className="kf-timeline-list">
              {keyframes.map((kf, idx) => {
                const check = segmentChecks[idx];
                const summary = KEYFRAME_JOINTS.map(
                  (j) => `${j.label}:${fmtAngle(kf.joint_states[j.key] ?? 0)}`,
                ).join("  ");

                return (
                  <div
                    key={kf.id}
                    data-testid="keyframe-card"
                    className={`kf-frame-card${check.tooFast || check.invalidRange ? " is-warn" : ""}`}
                  >
                    <div className="kf-frame-card__head">
                      <div className="kf-frame-card__id">
                        <span className="kf-frame-idx">#{idx + 1}</span>
                        {idx === 0 ? (
                          <span className="kf-frame-start-tag">{t("kf.startFrameTag")}</span>
                        ) : check.tooFast ? (
                          <span className="kf-frame-warn-tag">
                            {t("kf.tooFastWarn", { sec: check.minSafe.toFixed(2) })}
                          </span>
                        ) : (
                          <span className="kf-frame-safe-tag">
                            {t("kf.minSafeHint", { sec: check.minSafe.toFixed(2) })}
                          </span>
                        )}
                      </div>
                      <div className="kf-frame-card__ops">
                        <button
                          type="button"
                          className="btn btn--ghost btn--sm kf-preview-btn"
                          disabled={!canCommand || moveBusy}
                          onClick={() =>
                            void sendPose(
                              kf.joint_states,
                              t("kf.previewStartedToast", { index: idx + 1 }),
                            )
                          }
                        >
                          <PlayIcon size={10} />
                          <span>{t("kf.previewFrame")}</span>
                        </button>
                        <button
                          type="button"
                          className="mini-icon-btn"
                          disabled={idx === 0}
                          aria-label={t("kf.moveUpAria")}
                          onClick={() => handleMoveFrame(idx, -1)}
                        >
                          <ChevronUpIcon size={12} />
                        </button>
                        <button
                          type="button"
                          className="mini-icon-btn"
                          disabled={idx === keyframes.length - 1}
                          aria-label={t("kf.moveDownAria")}
                          onClick={() => handleMoveFrame(idx, 1)}
                        >
                          <ChevronDownIcon size={12} />
                        </button>
                        <button
                          type="button"
                          className="mini-icon-btn"
                          aria-label={t("kf.deleteFrameAria")}
                          onClick={() => handleDeleteFrame(kf.id)}
                        >
                          <XIcon size={12} />
                        </button>
                      </div>
                    </div>

                    <div className="kf-frame-card__pose mono" title={summary}>
                      {summary}
                    </div>

                    <div className="kf-frame-card__timing">
                      {idx > 0 && (
                        <label className="kf-num-field">
                          <span>{t("kf.moveDurLabel")}</span>
                          <input
                            type="number"
                            step={0.1}
                            min={MIN_MOVE_S}
                            max={MAX_MOVE_S}
                            value={Number.isFinite(kf.move_duration_s) ? kf.move_duration_s : ""}
                            onChange={(e) =>
                              handleUpdateDuration(kf.id, "move_duration_s", e.target.value)
                            }
                            className={`kf-num-input${check.tooFast ? " is-warn" : ""}`}
                          />
                        </label>
                      )}
                      <label className="kf-num-field">
                        <span>{t("kf.holdDurLabel")}</span>
                        <input
                          type="number"
                          step={0.1}
                          min={0}
                          max={MAX_HOLD_S}
                          value={Number.isFinite(kf.hold_duration_s) ? kf.hold_duration_s : ""}
                          onChange={(e) =>
                            handleUpdateDuration(kf.id, "hold_duration_s", e.target.value)
                          }
                          className="kf-num-input"
                        />
                      </label>
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          <div className="kf-save-box">
            <div className="kf-save-box__inputs">
              <input
                type="text"
                className="kf-name-input"
                placeholder={t("kf.namePlaceholder")}
                aria-label={t("kf.nameAria")}
                value={actionName}
                onChange={(e) => setActionName(e.target.value)}
              />
              <div className="unit-seg" role="group">
                <button
                  type="button"
                  className={`unit-seg__btn${playMode === "once" ? " is-active" : ""}`}
                  onClick={() => setPlayMode("once")}
                >
                  {t("kf.playModeOnce")}
                </button>
                <button
                  type="button"
                  className={`unit-seg__btn${playMode === "loop" ? " is-active" : ""}`}
                  onClick={() => setPlayMode("loop")}
                >
                  {t("kf.playModeLoop")}
                </button>
              </div>
            </div>

            <div className="kf-save-box__foot">
              <span className="kf-save-box__dur mono">
                {t("kf.totalDur", { dur: fmtDur(totalEstDur) })}
              </span>
              <button
                type="button"
                className="btn btn--primary"
                disabled={!canSave}
                onClick={() => void handleSave()}
              >
                {saveBusy ? t("kf.saving") : t("kf.saveAction")}
              </button>
            </div>
            {saveDisableReason && (
              <div className="kf-save-box__reason" role="note">
                {saveDisableReason}
              </div>
            )}
          </div>
        </section>
      </div>
    </div>
  );
}
