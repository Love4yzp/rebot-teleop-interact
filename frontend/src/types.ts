export type PlayMode = "loop" | "once";

export type TransitionKind = "to_action" | "to_follow" | "to_record" | "to_home" | "to_pose";

export type RecoverPhase = "homing" | "handshake";

export type ControllerMode =
  | "offline"
  | "standby"
  | "follow"
  | "record"
  | "transition"
  | "playback"
  | "return_to_follow"
  | "paused"
  | "released";

export interface ExternalApiSummary {
  last_catalog_sync_ts: number | null;
  last_catalog_client: string | null;
  last_trigger_ts: number | null;
  last_trigger_client: string | null;
  last_trigger_action: string | null;
  last_trigger_status: number | null;
  last_stop_ts: number | null;
  last_stop_client: string | null;
}

export interface StateSnapshot {
  ts: number;
  mode: ControllerMode;
  slave_connected: boolean;
  master_connected: boolean;
  slave_port: string | null;
  master_port: string | null;
  slave_torque_enabled: boolean;
  safety_enabled: boolean;
  recovering: boolean;
  transition_kind: TransitionKind | null;
  active_action_id: string | null;
  active_queue_ids: string[];
  active_queue_index: number;
  active_play_mode: PlayMode | null;
  active_external_mode_id: string | null;
  active_external_mode_name: string | null;
  auto_play_countdown_s: number | null;
  hardware_status_hint: string | null;
  mock_mode: boolean;
  frame_count: number;
  recording_frames: number | null;
  playback_elapsed_s?: number | null;
  playback_duration_s?: number | null;
  playback_loop_count?: number;
  transition_progress?: number | null;
  recover_phase?: RecoverPhase | null;
  recover_progress?: number | null;
  joint_states: Record<string, number>;
  master_joint_states?: Record<string, number> | null;
  external_api?: ExternalApiSummary;
  last_error: string | null;
}

export type AuthMode = "open" | "setup_required" | "password" | "token";

export interface AuthStatus {
  auth_mode: AuthMode;
  authenticated: boolean;
  setup_required: boolean;
  password_configured: boolean;
  env_admin_token_active: boolean;
  trigger_key_configured: boolean;
  trigger_key_prefix: string | null;
  env_trigger_token_active: boolean;
}

export interface TriggerKeyCreateResponse {
  key: string;
  prefix: string;
  trigger_key_configured: boolean;
  trigger_key_prefix: string;
}

export interface ActionInvocation {
  phrases: string[];
  objects: string[];
  start: string;
}

export interface ActionMeta {
  id: string;
  name: string;
  key?: string | null;
  invocation?: ActionInvocation | null;
  created_at: string;
  updated_at: string;
  default_play_mode: PlayMode;
  duration_s: number;
  frame_count: number;
}

export interface SettingsState {
  auto_play_enabled: boolean;
  auto_play_action_ids: string[];
  auto_play_delay_s: number;
  keyframe_editor_enabled: boolean;
  keyframe_editor_locked: boolean;
  keyframe_max_vel_rad_s: number;
}

export interface KeyframeSpec {
  joint_states: Record<string, number>;
  move_duration_s: number;
  hold_duration_s: number;
}

export type ExternalModeKind = "webhook" | "command";

export interface ExternalModeStatus {
  id: string;
  name: string;
  description: string;
  kind: ExternalModeKind;
  requires_release: boolean;
  ui_url: string | null;
  active: boolean;
  running: boolean;
  detail: string | null;
  last_error: string | null;
}

export interface ExternalModeActionResponse {
  mode: ExternalModeStatus;
  snapshot: StateSnapshot;
}
