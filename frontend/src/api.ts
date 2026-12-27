import type {
  ActionInvocation,
  ActionMeta,
  AuthStatus,
  ExternalModeActionResponse,
  ExternalModeStatus,
  PlayMode,
  SettingsState,
  StateSnapshot,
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

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    ...init,
  });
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
    throw new ApiError(msg || `${res.status} ${res.statusText}`, res.status, code);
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
  login: (token: string) =>
    req<AuthStatus>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ token }),
    }),
  logout: () => req<{ ok: boolean }>("/api/auth/logout", { method: "POST" }),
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
