import { getCurrentLang, translate, type Lang } from "./i18n";
import type {
  ActionInvocation,
  ActionMeta,
  AuthStatus,
  ExternalModeActionResponse,
  ExternalModeStatus,
  KeyframeSpec,
  PlayMode,
  SettingsState,
  StateSnapshot,
  TriggerKeyCreateResponse,
} from "./types";

let unauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(fn: (() => void) | null): void {
  unauthorizedHandler = fn;
}

export class ApiError extends Error {
  status: number;
  code?: string;

  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

/**
 * Localize known backend API error codes and messages for English UI while
 * keeping backend Chinese error messages intact in Chinese mode.
 */
export function localizeApiError(
  rawMsg: string,
  status: number,
  code?: string,
  lang: Lang = getCurrentLang(),
): string {
  const trimmed = rawMsg.trim();
  if (lang === "zh") {
    if (trimmed) return trimmed;
    if (status === 401) return translate("api.unauthorized", undefined, "zh");
    if (status === 403) return translate("api.forbidden", undefined, "zh");
    if (status === 404) return translate("api.notFound", undefined, "zh");
    if (status === 409) return translate("api.conflict", undefined, "zh");
    if (status === 422) return translate("api.invalidRequest", undefined, "zh");
    return translate("api.serverError", { status }, "zh");
  }

  // English mode: translate known error codes & backend Chinese message templates
  if (code === "UNAUTHORIZED") {
    if (trimmed === "管理员令牌无效") {
      return translate("api.invalidToken", undefined, "en");
    }
    if (trimmed === "管理员密码无效") {
      return translate("api.invalidPassword", undefined, "en");
    }
    return translate("api.unauthorized", undefined, "en");
  }
  if (code === "INVALID_CURRENT_PASSWORD") {
    return translate("api.invalidCurrentPassword", undefined, "en");
  }
  if (code === "INVALID_PASSWORD") {
    return translate("api.invalidPasswordFormat", undefined, "en");
  }
  if (code === "ALREADY_CONFIGURED") {
    return translate("api.alreadyConfigured", undefined, "en");
  }
  if (code === "RATE_LIMITED") {
    return translate("api.rateLimited", undefined, "en");
  }
  if (code === "FORBIDDEN") {
    if (trimmed === "不允许的跨源请求") {
      return translate("api.forbiddenOrigin", undefined, "en");
    }
    return translate("api.forbidden", undefined, "en");
  }
  if (code === "KEYFRAME_EDITOR_DISABLED") {
    return translate("api.keyframeDisabled", undefined, "en");
  }
  if (code === "KEYFRAME_EDITOR_LOCKED") {
    return translate("api.keyframeLocked", undefined, "en");
  }
  if (code === "INVALID_POSE") {
    return translate("api.invalidPose", undefined, "en");
  }
  if (code === "SEGMENT_TOO_FAST") {
    const m = trimmed.match(/第\s*(\d+)\s*段.*?≥\s*([0-9.]+)s.*?当前\s*([0-9.]+)s/);
    if (m) {
      return `Segment ${m[1]} exceeds speed limit: minimum safe duration is ${m[2]}s (current ${m[3]}s)`;
    }
  }
  if (code === "INVALID_KEY") {
    return translate("api.invalidKey", undefined, "en");
  }
  if (code === "KEY_CONFLICT") {
    const m = trimmed.match(/^动作 key '([^']+)' 已被「([^」]+)」使用$/);
    if (m) {
      return `Trigger key "${m[1]}" is already used by "${m[2]}"`;
    }
  }
  if (code === "PHRASE_CONFLICT") {
    const m = trimmed.match(/^口令「([^」]+)」已被「([^」]+)」使用$/);
    if (m) {
      return `Voice phrase "${m[1]}" is already used by "${m[2]}"`;
    }
  }
  if (code === "INVALID_INVOCATION" || code === "INVALID_REQUEST") {
    if (trimmed === "触发请求参数无效" || trimmed === "字段无效") {
      return translate("api.invalidRequest", undefined, "en");
    }
    const lenMatch = trimmed.match(/^(.+?)\s*长度必须为\s*(\d+)-(\d+)\s*字符$/);
    if (lenMatch) {
      return `${lenMatch[1]} must be ${lenMatch[2]}–${lenMatch[3]} characters`;
    }
    const ctrlMatch = trimmed.match(/^(.+?)\s*不得包含控制字符$/);
    if (ctrlMatch) {
      return `${ctrlMatch[1]} cannot contain control characters`;
    }
    const strMatch = trimmed.match(/^(.+?)\s*必须是字符串$/);
    if (strMatch) {
      return `${strMatch[1]} must be a string`;
    }
    const arrMatch = trimmed.match(/^(.+?)\s*必须是字符串数组$/);
    if (arrMatch) {
      return `${arrMatch[1]} must be a list of strings`;
    }
    const countMatch = trimmed.match(/^(.+?)\s*(?:条数|数量)必须为\s*(\d+)-(\d+)$/);
    if (countMatch) {
      return `${countMatch[1]} must have ${countMatch[2]}–${countMatch[3]} items`;
    }
    const emptyNormMatch = trimmed.match(/^(.+?)\s*去掉标点空白后不能为空$/);
    if (emptyNormMatch) {
      return `${emptyNormMatch[1]} cannot be empty after removing punctuation and whitespace`;
    }
    const dupMatch = trimmed.match(/^(.+?)\s*包含重复项$/);
    if (dupMatch) {
      return `${dupMatch[1]} contains duplicate entries`;
    }
  }

  if (trimmed) return trimmed;
  if (status === 401) return translate("api.unauthorized", undefined, "en");
  if (status === 403) return translate("api.forbidden", undefined, "en");
  if (status === 404) return translate("api.notFound", undefined, "en");
  if (status === 409) return translate("api.conflict", undefined, "en");
  if (status === 422) return translate("api.invalidRequest", undefined, "en");
  return translate("api.serverError", { status }, "en");
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      ...init,
    });
  } catch {
    throw new ApiError(translate("api.networkError"), 0, "NETWORK_ERROR");
  }
  if (!res.ok) {
    if (res.status === 401 && !path.startsWith("/api/auth/")) {
      unauthorizedHandler?.();
    }
    let msg = "";
    let code: string | undefined;
    try {
      const data = (await res.json()) as { detail?: string; message?: string; code?: string };
      msg = data.message || (typeof data.detail === "string" ? data.detail : "") || "";
      code = data.code;
    } catch {
      msg = await res.text().catch(() => "");
    }
    const localized = localizeApiError(msg, res.status, code);
    throw new ApiError(localized || `${res.status} ${res.statusText}`, res.status, code);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export interface ActionPatchPayload {
  name?: string;
  default_play_mode?: PlayMode;
  key?: string | null;
  invocation?: ActionInvocation | null;
  take_over?: boolean;
}

export const api = {
  authStatus: () => req<AuthStatus>("/api/auth/status"),
  setupPassword: (password: string) =>
    req<AuthStatus>("/api/auth/setup", {
      method: "POST",
      body: JSON.stringify({ password }),
    }),
  login: (secret: string, mode: "password" | "token" = "token") =>
    req<AuthStatus>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify(mode === "password" ? { password: secret } : { token: secret }),
    }),
  logout: () => req<{ ok: boolean }>("/api/auth/logout", { method: "POST" }),
  changePassword: (current_password: string, new_password: string) =>
    req<AuthStatus>("/api/auth/password", {
      method: "POST",
      body: JSON.stringify({ current_password, new_password }),
    }),
  createTriggerKey: () =>
    req<TriggerKeyCreateResponse>("/api/auth/trigger-key", { method: "POST" }),
  revokeTriggerKey: () =>
    req<AuthStatus>("/api/auth/trigger-key", { method: "DELETE" }),
  listActions: () => req<ActionMeta[]>("/api/actions"),
  startRecord: (name?: string) =>
    req<StateSnapshot>("/api/actions/record/start", {
      method: "POST",
      body: JSON.stringify({ name: name ?? null }),
    }),
  stopRecord: () => req<ActionMeta>("/api/actions/record/stop", { method: "POST" }),
  discardRecord: () => req<StateSnapshot>("/api/actions/record/discard", { method: "POST" }),
  play: (id: string, mode: PlayMode) =>
    req<StateSnapshot>(`/api/actions/${id}/play`, {
      method: "POST",
      body: JSON.stringify({ mode }),
    }),
  playQueue: (actionIds: string[], mode: PlayMode) =>
    req<StateSnapshot>("/api/actions/play", {
      method: "POST",
      body: JSON.stringify({ action_ids: actionIds, mode }),
    }),
  stopPlay: () => req<StateSnapshot>("/api/actions/stop", { method: "POST" }),
  standby: () => req<StateSnapshot>("/api/standby", { method: "POST" }),
  follow: () => req<StateSnapshot>("/api/follow", { method: "POST" }),
  homeDisable: () => req<StateSnapshot>("/api/arm/home-disable", { method: "POST" }),
  moveArmPose: (joint_states: Record<string, number>, max_vel_rad_s?: number) =>
    req<StateSnapshot>("/api/arm/pose", {
      method: "POST",
      body: JSON.stringify(
        max_vel_rad_s != null ? { joint_states, max_vel_rad_s } : { joint_states },
      ),
    }),
  createFromKeyframes: (payload: {
    name?: string | null;
    default_play_mode?: PlayMode;
    keyframes: KeyframeSpec[];
  }) =>
    req<ActionMeta>("/api/actions/from-keyframes", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  pause: () => req<StateSnapshot>("/api/pause", { method: "POST" }),
  resume: () => req<StateSnapshot>("/api/resume", { method: "POST" }),
  setSafety: (enabled: boolean) =>
    req<StateSnapshot>("/api/safety", {
      method: "POST",
      body: JSON.stringify({ enabled }),
    }),
  recover: () => req<StateSnapshot>("/api/recover", { method: "POST" }),
  releaseHardware: () => req<StateSnapshot>("/api/hardware/release", { method: "POST" }),
  claimHardware: (force = false) =>
    req<StateSnapshot>("/api/hardware/claim", {
      method: "POST",
      body: JSON.stringify({ force }),
    }),
  listExternalModes: (probe = true) =>
    req<ExternalModeStatus[]>(`/api/external-modes?probe=${probe ? "true" : "false"}`),
  startExternalMode: (id: string) =>
    req<ExternalModeActionResponse>(`/api/external-modes/${encodeURIComponent(id)}/start`, {
      method: "POST",
    }),
  stopExternalMode: (id: string, reclaim = true) =>
    req<ExternalModeActionResponse>(`/api/external-modes/${encodeURIComponent(id)}/stop`, {
      method: "POST",
      body: JSON.stringify({ reclaim }),
    }),
  getSettings: () => req<SettingsState>("/api/settings"),
  updateSettings: (patch: Partial<SettingsState>) =>
    req<SettingsState>("/api/settings", {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  setMockHardware: (patch: { slave?: boolean; master?: boolean }) =>
    req<StateSnapshot>("/api/mock/hardware", {
      method: "POST",
      body: JSON.stringify(patch),
    }),
  rename: (id: string, name: string) =>
    req<ActionMeta>(`/api/actions/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ name }),
    }),
  updateAction: (id: string, patch: ActionPatchPayload) =>
    req<ActionMeta>(`/api/actions/${id}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  setActionKey: (id: string, key: string | null) =>
    req<ActionMeta>(`/api/actions/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ key }),
    }),
  setDefaultMode: (id: string, mode: PlayMode) =>
    req<ActionMeta>(`/api/actions/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ default_play_mode: mode }),
    }),
  remove: (id: string) =>
    req(`/api/actions/${id}`, { method: "DELETE" }),
};
