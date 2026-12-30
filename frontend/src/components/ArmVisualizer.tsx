import type { ControllerMode } from "../types";

interface ArmVisualizerProps {
  joints: Record<string, number> | undefined;
  /** Optional ghost pose (e.g. leader arm pose or keyframe draft target). */
  ghostJoints?: Record<string, number> | null;
  ghostLabel?: string;
  mode: ControllerMode;
  slaveConnected?: boolean;
  size?: "compact" | "hero";
}

interface ArmPoints {
  baseX: number;
  baseY: number;
  j2X: number;
  j2Y: number;
  j3X: number;
  j3Y: number;
  j4X: number;
  j4Y: number;
  tipX: number;
  tipY: number;
  jawAngle: number;
  jawGap: number;
  j1Rad: number;
  j5Rad: number;
  j6Rad: number;
  valid: boolean;
}

const LIMITS: Record<string, [number, number]> = {
  joint1: [-2.53, 2.53],
  joint2: [-2.97, 0.0],
  joint3: [-3.49, 0.0],
  joint4: [-1.4, 1.57],
  joint5: [-1.57, 1.57],
  joint6: [-1.57, 1.57],
  gripper: [-4.71, 0.0],
};

function nearLimit(key: string, v: number | undefined): boolean {
  if (typeof v !== "number" || !Number.isFinite(v)) return false;
  const lim = LIMITS[key];
  if (!lim) return false;
  const [lo, hi] = lim;
  const norm = Math.max(0, Math.min(1, (v - lo) / (hi - lo)));
  if (hi === 0) return norm <= 0.08;
  return norm <= 0.08 || norm >= 0.92;
}

/**
 * Simple 2D side-elevation forward kinematics for the B601-DM 7-axis arm.
 * At home (0, 0, 0, 0): arm stands compactly upright/folded in a recognizable profile.
 * J2 (-2.97..0) pitches shoulder forward/down; J3 (-3.49..0) pitches elbow;
 * J4 (-1.4..1.57) pitches wrist; gripper (-4.71..0) opens jaws.
 */
function computeKinematics(js: Record<string, number> | undefined | null): ArmPoints {
  const baseX = 72;
  const baseY = 98;
  const j2X = baseX;
  const j2Y = 76;

  if (!js) {
    return {
      baseX,
      baseY,
      j2X,
      j2Y,
      j3X: j2X + 12,
      j3Y: j2Y - 34,
      j4X: j2X + 46,
      j4Y: j2Y - 40,
      tipX: j2X + 64,
      tipY: j2Y - 35,
      jawAngle: 0.2,
      jawGap: 4,
      j1Rad: 0,
      j5Rad: 0,
      j6Rad: 0,
      valid: false,
    };
  }

  const j1 = Number.isFinite(js.joint1) ? js.joint1 : 0;
  const j2 = Number.isFinite(js.joint2) ? js.joint2 : 0;
  const j3 = Number.isFinite(js.joint3) ? js.joint3 : 0;
  const j4 = Number.isFinite(js.joint4) ? js.joint4 : 0;
  const j5 = Number.isFinite(js.joint5) ? js.joint5 : 0;
  const j6 = Number.isFinite(js.joint6) ? js.joint6 : 0;
  const grip = Number.isFinite(js.gripper) ? js.gripper : 0;

  // Map B601-DM joint radians to pleasant 2D elevation angles (screen coords: +x right, +y down)
  // Upper arm length L1=36, Forearm L2=32, Wrist L3=16
  const L1 = 36;
  const L2 = 32;
  const L3 = 16;

  // At home (j2=0, j3=0, j4=0): shoulder leans slightly up-back, elbow folds forward nicely
  const a1 = -Math.PI / 2 - 0.18 - j2 * 0.52;
  const j3X = j2X + Math.cos(a1) * L1;
  const j3Y = j2Y + Math.sin(a1) * L1;

  const a2 = a1 + 1.25 + j3 * 0.48;
  const j4X = j3X + Math.cos(a2) * L2;
  const j4Y = j3Y + Math.sin(a2) * L2;

  const a3 = a2 + 0.15 + j4 * 0.65;
  const tipX = j4X + Math.cos(a3) * L3;
  const tipY = j4Y + Math.sin(a3) * L3;

  // Gripper: -4.71 rad = fully open, 0 rad = closed
  const gripOpen = Math.max(0, Math.min(1, -grip / 4.71));
  const jawGap = 2.2 + gripOpen * 7.5;

  return {
    baseX,
    baseY,
    j2X,
    j2Y,
    j3X,
    j3Y,
    j4X,
    j4Y,
    tipX,
    tipY,
    jawAngle: a3,
    jawGap,
    j1Rad: j1,
    j5Rad: j5,
    j6Rad: j6,
    valid: true,
  };
}

function modeStroke(mode: ControllerMode, connected: boolean): string {
  if (!connected) return "var(--sc-color-text-tertiary)";
  switch (mode) {
    case "record":
    case "paused":
      return "var(--sc-status-danger-fg)";
    case "transition":
    case "return_to_follow":
      return "var(--sc-color-warning)";
    case "playback":
      return "var(--accent-play)";
    case "released":
      return "var(--accent-released)";
    case "follow":
      return "var(--sc-status-normal-fg)";
    default:
      return "var(--sc-color-primary-dark)";
  }
}

function GripperJaws({
  tipX,
  tipY,
  angle,
  gap,
  stroke,
  dashed = false,
}: {
  tipX: number;
  tipY: number;
  angle: number;
  gap: number;
  stroke: string;
  dashed?: boolean;
}) {
  const cos = Math.cos(angle);
  const sin = Math.sin(angle);
  const px = -sin;
  const py = cos;
  const jawLen = 9;
  const half = gap / 2;

  const lx0 = tipX + px * half;
  const ly0 = tipY + py * half;
  const lx1 = lx0 + cos * jawLen;
  const ly1 = ly0 + sin * jawLen;

  const rx0 = tipX - px * half;
  const ry0 = tipY - py * half;
  const rx1 = rx0 + cos * jawLen;
  const ry1 = ry0 + sin * jawLen;

  return (
    <g
      stroke={stroke}
      strokeWidth={dashed ? 1.6 : 2.1}
      strokeLinecap="round"
      strokeDasharray={dashed ? "2.5 2" : undefined}
    >
      <line x1={lx0} y1={ly0} x2={rx0} y2={ry0} />
      <line x1={lx0} y1={ly0} x2={lx1} y2={ly1} />
      <line x1={rx0} y1={ry0} x2={rx1} y2={ry1} />
    </g>
  );
}

export function ArmVisualizer({
  joints,
  ghostJoints,
  mode,
  slaveConnected = false,
  size = "compact",
}: ArmVisualizerProps) {
  const arm = computeKinematics(slaveConnected ? joints : null);
  const ghost = ghostJoints ? computeKinematics(ghostJoints) : null;
  const stroke = modeStroke(mode, slaveConnected);

  const warnJ2 = slaveConnected && nearLimit("joint2", joints?.joint2);
  const warnJ3 = slaveConnected && nearLimit("joint3", joints?.joint3);
  const warnJ4 = slaveConnected && nearLimit("joint4", joints?.joint4);
  const warnJ1 = slaveConnected && nearLimit("joint1", joints?.joint1);

  // J1 base yaw needle angle on mini compass (-2.53..+2.53 rad mapped to -135..+135 deg)
  const j1AngleDeg = (arm.j1Rad * 180) / Math.PI;
  const ghostJ1Deg = ghost ? (ghost.j1Rad * 180) / Math.PI : null;

  return (
    <div
      className={`arm-viz arm-viz--${size}${!slaveConnected ? " is-offline" : ""}`}
      aria-hidden="true"
    >
      <svg
        viewBox="0 0 180 114"
        className="arm-viz__svg"
        fill="none"
        xmlns="http://www.w3.org/2000/svg"
      >
        {/* Subtle workbench floor & grid */}
        <line
          x1="12"
          y1="102"
          x2="168"
          y2="102"
          stroke="var(--sc-color-border)"
          strokeWidth="1.2"
          strokeLinecap="round"
        />
        <line
          x1="34"
          y1="102"
          x2="110"
          y2="102"
          stroke={slaveConnected ? "var(--sc-color-primary)" : "var(--sc-color-border)"}
          strokeWidth="2"
          strokeLinecap="round"
          opacity="0.55"
        />

        {/* Mini J1 Base Yaw Compass (top-left) */}
        <g transform="translate(24, 24)">
          <circle
            cx="0"
            cy="0"
            r="14"
            fill="var(--sc-color-bg-container)"
            stroke={warnJ1 ? "var(--sc-color-warning)" : "var(--sc-color-border)"}
            strokeWidth="1.2"
          />
          <line x1="0" y1="-11" x2="0" y2="-14" stroke="var(--sc-color-text-tertiary)" strokeWidth="1" />
          <line x1="-11" y1="0" x2="-14" y2="0" stroke="var(--sc-color-text-tertiary)" strokeWidth="1" />
          <line x1="11" y1="0" x2="14" y2="0" stroke="var(--sc-color-text-tertiary)" strokeWidth="1" />
          {ghost && ghostJ1Deg != null && (
            <g transform={`rotate(${ghostJ1Deg})`}>
              <line
                x1="0"
                y1="0"
                x2="0"
                y2="-10"
                stroke="var(--sc-color-primary)"
                strokeWidth="1.6"
                strokeDasharray="2 1.5"
                strokeLinecap="round"
              />
            </g>
          )}
          <g transform={`rotate(${j1AngleDeg})`}>
            <line
              x1="0"
              y1="2"
              x2="0"
              y2="-10.5"
              stroke={warnJ1 ? "var(--sc-color-warning)" : stroke}
              strokeWidth="2"
              strokeLinecap="round"
            />
            <circle cx="0" cy="-10.5" r="2" fill={warnJ1 ? "var(--sc-color-warning)" : stroke} />
          </g>
          <circle cx="0" cy="0" r="2" fill="var(--sc-color-text-secondary)" />
          <text
            x="0"
            y="24"
            textAnchor="middle"
            fontSize="8"
            fontWeight="700"
            fill="var(--sc-color-text-tertiary)"
            fontFamily="var(--font-mono)"
          >
            J1
          </text>
        </g>

        {/* Ghost arm overlay (leader arm pose or keyframe draft target) */}
        {ghost && ghost.valid && (
          <g opacity="0.58">
            <polyline
              points={`${ghost.j2X},${ghost.j2Y} ${ghost.j3X},${ghost.j3Y} ${ghost.j4X},${ghost.j4Y} ${ghost.tipX},${ghost.tipY}`}
              stroke="var(--sc-color-primary)"
              strokeWidth="3.5"
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeDasharray="4 3"
            />
            <GripperJaws
              tipX={ghost.tipX}
              tipY={ghost.tipY}
              angle={ghost.jawAngle}
              gap={ghost.jawGap}
              stroke="var(--sc-color-primary)"
              dashed
            />
            <circle cx={ghost.j3X} cy={ghost.j3Y} r="3" fill="var(--sc-color-active-bg)" stroke="var(--sc-color-primary)" strokeWidth="1.5" />
            <circle cx={ghost.j4X} cy={ghost.j4Y} r="2.6" fill="var(--sc-color-active-bg)" stroke="var(--sc-color-primary)" strokeWidth="1.5" />
          </g>
        )}

        {/* Base pedestal */}
        <path
          d={`M ${arm.baseX - 18} 102 L ${arm.baseX - 13} 86 L ${arm.baseX + 13} 86 L ${arm.baseX + 18} 102 Z`}
          fill="var(--sc-color-bg-layout)"
          stroke="var(--sc-color-border)"
          strokeWidth="1.4"
        />
        <rect
          x={arm.baseX - 9}
          y={arm.j2Y}
          width="18"
          height="10"
          rx="3"
          fill="var(--sc-color-bg-container)"
          stroke={stroke}
          strokeWidth="1.5"
        />

        {/* Follower arm kinematic links */}
        <g
          opacity={slaveConnected ? 1 : 0.45}
          strokeDasharray={slaveConnected ? undefined : "4 3"}
        >
          {/* Upper arm (J2 -> J3) */}
          <line
            x1={arm.j2X}
            y1={arm.j2Y}
            x2={arm.j3X}
            y2={arm.j3Y}
            stroke={stroke}
            strokeWidth="5.5"
            strokeLinecap="round"
          />
          <line
            x1={arm.j2X}
            y1={arm.j2Y}
            x2={arm.j3X}
            y2={arm.j3Y}
            stroke="var(--sc-color-bg-container)"
            strokeWidth="1.6"
            strokeLinecap="round"
            opacity="0.45"
          />

          {/* Forearm (J3 -> J4) */}
          <line
            x1={arm.j3X}
            y1={arm.j3Y}
            x2={arm.j4X}
            y2={arm.j4Y}
            stroke={stroke}
            strokeWidth="4.4"
            strokeLinecap="round"
          />

          {/* Wrist (J4 -> Tip) */}
          <line
            x1={arm.j4X}
            y1={arm.j4Y}
            x2={arm.tipX}
            y2={arm.tipY}
            stroke={stroke}
            strokeWidth="3.2"
            strokeLinecap="round"
          />

          {/* Gripper jaws */}
          <GripperJaws
            tipX={arm.tipX}
            tipY={arm.tipY}
            angle={arm.jawAngle}
            gap={arm.jawGap}
            stroke={stroke}
          />

          {/* Joint pivot hubs */}
          <circle
            cx={arm.j2X}
            cy={arm.j2Y}
            r="5"
            fill="var(--sc-color-bg-container)"
            stroke={warnJ2 ? "var(--sc-color-warning)" : stroke}
            strokeWidth="2.2"
          />
          <circle
            cx={arm.j2X}
            cy={arm.j2Y}
            r="2"
            fill={warnJ2 ? "var(--sc-color-warning)" : "var(--sc-color-primary)"}
          />

          <circle
            cx={arm.j3X}
            cy={arm.j3Y}
            r="4.4"
            fill="var(--sc-color-bg-container)"
            stroke={warnJ3 ? "var(--sc-color-warning)" : stroke}
            strokeWidth="2"
          />
          <circle
            cx={arm.j3X}
            cy={arm.j3Y}
            r="1.7"
            fill={warnJ3 ? "var(--sc-color-warning)" : "var(--sc-color-primary)"}
          />

          <circle
            cx={arm.j4X}
            cy={arm.j4Y}
            r="3.6"
            fill="var(--sc-color-bg-container)"
            stroke={warnJ4 ? "var(--sc-color-warning)" : stroke}
            strokeWidth="1.8"
          />
        </g>

        {/* Hero-only wrist roll mini-indicator (J6) */}
        {size === "hero" && (
          <g transform="translate(154, 24)">
            <circle
              cx="0"
              cy="0"
              r="14"
              fill="var(--sc-color-bg-container)"
              stroke="var(--sc-color-border)"
              strokeWidth="1.2"
            />
            <g transform={`rotate(${(arm.j6Rad * 180) / Math.PI})`}>
              <line x1="-8" y1="0" x2="8" y2="0" stroke={stroke} strokeWidth="2" strokeLinecap="round" />
              <line x1="0" y1="-8" x2="0" y2="3" stroke="var(--sc-color-primary)" strokeWidth="2" strokeLinecap="round" />
            </g>
            <text
              x="0"
              y="24"
              textAnchor="middle"
              fontSize="8"
              fontWeight="700"
              fill="var(--sc-color-text-tertiary)"
              fontFamily="var(--font-mono)"
            >
              J6
            </text>
          </g>
        )}
      </svg>
    </div>
  );
}
