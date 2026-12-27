import { useEffect, useRef, useState } from "react";
import { api, ApiError, type ActionPatchPayload } from "../api";
import type { ActionMeta, PlayMode } from "../types";
import { useConfirm } from "./ConfirmDialog";
import { LoopIcon, MoreIcon, PlayIcon } from "./Icons";
import { useToast } from "./Toaster";

interface Props {
  action: ActionMeta;
  variant?: "quick" | "picker";
  /** Disable play/loop (e.g., slave offline or busy). */
  playDisabled?: boolean;
  /** Disable destructive actions while playing. */
  editDisabled?: boolean;
  /** Show delete inside the overflow menu. */
  showDelete?: boolean;
  /** Multi-select checkbox for sequence queue playback. */
  selectable?: boolean;
  selected?: boolean;
  queueOrder?: number;
  onToggleSelect?: (id: string) => void;
  /** Boot auto-play badge/toggle. */
  isAutoPlay?: boolean;
  onToggleAutoPlay?: (id: string) => void;
  /** Called after a successful rename or delete so parent can refresh list. */
  onChange?: () => void;
  /** Called after a successful play start (e.g., to close the picker). */
  onPlayed?: () => void;
}

function parseLines(raw: string): string[] {
  return raw
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

export function fmtDur(s: number): string {
  if (!isFinite(s) || s <= 0) return "0s";
  const m = Math.floor(s / 60);
  const r = (s - m * 60).toFixed(1);
  return m > 0 ? `${m}m ${r}s` : `${r}s`;
}

function fmtCreatedAt(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  const now = new Date();
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  if (
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  ) {
    return `今天 ${hh}:${mm}`;
  }
  return `${d.getMonth() + 1}/${d.getDate()} ${hh}:${mm}`;
}

export function RecordingRow({
  action,
  variant = "quick",
  playDisabled = false,
  editDisabled = false,
  showDelete = false,
  selectable = false,
  selected = false,
  queueOrder,
  onToggleSelect,
  isAutoPlay = false,
  onToggleAutoPlay,
  onChange,
  onPlayed,
}: Props) {
  const toast = useToast();
  const confirm = useConfirm();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(action.name);
  const [editingSetup, setEditingSetup] = useState(false);
  const [syncedAction, setSyncedAction] = useState<ActionMeta>(action);
  const [keyDraft, setKeyDraft] = useState(action.key ?? "");
  const [phrasesDraft, setPhrasesDraft] = useState(
    (action.invocation?.phrases ?? []).join("\n"),
  );
  const [objectsDraft, setObjectsDraft] = useState(
    (action.invocation?.objects ?? []).join("\n"),
  );
  const [startDraft, setStartDraft] = useState(action.invocation?.start ?? "");
  const [formError, setFormError] = useState<string | null>(null);
  const [savingSetup, setSavingSetup] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const keyInputRef = useRef<HTMLInputElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const editingSetupRef = useRef(false);
  editingSetupRef.current = editingSetup;

  useEffect(() => {
    editingSetupRef.current = false;
    setEditing(false);
    setEditingSetup(false);
    setMenuOpen(false);
    setFormError(null);
    setSavingSetup(false);
    setSyncedAction(action);
    setDraft(action.name);
    setKeyDraft(action.key ?? "");
    setPhrasesDraft((action.invocation?.phrases ?? []).join("\n"));
    setObjectsDraft((action.invocation?.objects ?? []).join("\n"));
    setStartDraft(action.invocation?.start ?? "");
  }, [action.id]);

  useEffect(() => {
    setSyncedAction(action);
    if (editingSetupRef.current) return;
    setEditing(false);
    setDraft(action.name);
    setKeyDraft(action.key ?? "");
    setPhrasesDraft((action.invocation?.phrases ?? []).join("\n"));
    setObjectsDraft((action.invocation?.objects ?? []).join("\n"));
    setStartDraft(action.invocation?.start ?? "");
  }, [action.name, action.key, action.invocation, action.updated_at]);

  useEffect(() => {
    if (editing) {
      inputRef.current?.focus();
      inputRef.current?.select();
    }
  }, [editing]);

  useEffect(() => {
    if (editingSetup) {
      keyInputRef.current?.focus();
      keyInputRef.current?.select();
    }
  }, [editingSetup]);

  useEffect(() => {
    if (!menuOpen) return;
    function onDocClick(e: MouseEvent) {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setMenuOpen(false);
      }
    }
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") setMenuOpen(false);
    }
    document.addEventListener("mousedown", onDocClick);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      window.removeEventListener("keydown", onKey);
    };
  }, [menuOpen]);

  async function commitName() {
    const nextName = draft.trim();
    if (!nextName || nextName === action.name) {
      setDraft(action.name);
      setEditing(false);
      return;
    }
    try {
      await api.rename(action.id, nextName);
      toast.push("ok", `已重命名为「${nextName}」`);
      onChange?.();
    } catch (e) {
      setDraft(action.name);
      toast.push("err", `重命名失败：${e instanceof Error ? e.message : String(e)}`);
    }
    setEditing(false);
  }

  function openSetup() {
    setFormError(null);
    setKeyDraft(syncedAction.key ?? "");
    setPhrasesDraft((syncedAction.invocation?.phrases ?? []).join("\n"));
    setObjectsDraft((syncedAction.invocation?.objects ?? []).join("\n"));
    setStartDraft(syncedAction.invocation?.start ?? "");
    setMenuOpen(false);
    editingSetupRef.current = true;
    setEditingSetup(true);
  }

  function closeSetup() {
    editingSetupRef.current = false;
    setEditingSetup(false);
    setFormError(null);
    setKeyDraft(syncedAction.key ?? "");
    setPhrasesDraft((syncedAction.invocation?.phrases ?? []).join("\n"));
    setObjectsDraft((syncedAction.invocation?.objects ?? []).join("\n"));
    setStartDraft(syncedAction.invocation?.start ?? "");
  }

  function buildSetupPatch(): ActionPatchPayload {
    const patch: ActionPatchPayload = {};
    const trimmedKey = keyDraft.trim();
    const nextKey = trimmedKey === "" ? null : trimmedKey;
    if (nextKey !== (syncedAction.key ?? null)) {
      patch.key = nextKey;
    }

    const current = syncedAction.invocation ?? null;
    const phrases = parseLines(phrasesDraft);
    const objects = parseLines(objectsDraft);
    const start = startDraft.trim();
    const invocationChanged =
      JSON.stringify(phrases) !== JSON.stringify(current?.phrases ?? []) ||
      JSON.stringify(objects) !== JSON.stringify(current?.objects ?? []) ||
      start !== (current?.start ?? "");
    if (invocationChanged) {
      if (phrases.length === 0 && objects.length === 0 && start === "") {
        patch.invocation = null;
      } else {
        patch.invocation = { phrases, objects, start };
      }
    }
    return patch;
  }

  async function saveSetup() {
    if (savingSetup) return;
    const patch = buildSetupPatch();
    if (Object.keys(patch).length === 0) {
      closeSetup();
      return;
    }
    const nextKey = patch.key !== undefined ? patch.key : syncedAction.key;
    setSavingSetup(true);
    setFormError(null);
    try {
      const updated = await api.updateAction(action.id, patch);
      setSyncedAction(updated);
      setDraft(updated.name);
      setKeyDraft(updated.key ?? "");
      setPhrasesDraft((updated.invocation?.phrases ?? []).join("\n"));
      setObjectsDraft((updated.invocation?.objects ?? []).join("\n"));
      setStartDraft(updated.invocation?.start ?? "");
      const touchedInvocation = "invocation" in patch;
      const messageParts: string[] = [];
      if (patch.key !== undefined) {
        messageParts.push(nextKey ? `触发 key「${nextKey}」` : "清除触发 key");
      }
      if (touchedInvocation) {
        messageParts.push(patch.invocation ? "口令与开场白" : "清除口令与开场白");
      }
      toast.push("ok", `已保存${messageParts.length ? "：" + messageParts.join("、") : ""}`);
      setSavingSetup(false);
      closeSetup();
      onChange?.();
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      setFormError(message);
      if (e instanceof ApiError && e.code === "KEY_CONFLICT") {
        setSavingSetup(false);
        const confirmed = await confirm({
          title: "触发 Key 已被占用",
          description: `${message}。确认从原动作接管这个 Key 吗？接管后原动作会失去该 Key，其口令与开场白也会被清除。`,
          confirmLabel: "确认接管",
          danger: true,
        });
        if (confirmed) {
          setSavingSetup(true);
          try {
            const updated = await api.updateAction(action.id, { ...patch, take_over: true });
            setSyncedAction(updated);
            setDraft(updated.name);
            setKeyDraft(updated.key ?? "");
            setPhrasesDraft((updated.invocation?.phrases ?? []).join("\n"));
            setObjectsDraft((updated.invocation?.objects ?? []).join("\n"));
            setStartDraft(updated.invocation?.start ?? "");
            toast.push("ok", `已接管触发 Key「${nextKey ?? ""}」`);
            setSavingSetup(false);
            closeSetup();
            onChange?.();
          } catch (retryErr) {
            const retryMessage =
              retryErr instanceof Error ? retryErr.message : String(retryErr);
            setFormError(retryMessage);
            toast.push("err", `接管失败：${retryMessage}`);
            setSavingSetup(false);
          }
        } else {
          toast.push("err", message);
        }
        return;
      }
      toast.push("err", `保存失败：${message}`);
      setSavingSetup(false);
    }
  }

  async function handlePlay(mode: PlayMode) {
    if (playDisabled) return;
    try {
      await api.play(action.id, mode);
      toast.push("ok", `平滑启动「${action.name}」${mode === "loop" ? "（循环）" : ""}`);
      onPlayed?.();
    } catch (e) {
      toast.push("err", `执行失败：${e instanceof Error ? e.message : String(e)}`);
    }
  }

  async function handleDelete() {
    if (editDisabled) return;
    setMenuOpen(false);
    const ok = await confirm({
      title: `删除动作「${action.name}」？`,
      description: "删除后将无法恢复，如在开机自播列表中也会一并移除。",
      confirmLabel: "确认删除",
      danger: true,
    });
    if (!ok) return;
    try {
      await api.remove(action.id);
      toast.push("ok", `已删除「${action.name}」`);
      onChange?.();
    } catch (e) {
      toast.push("err", `删除失败：${e instanceof Error ? e.message : String(e)}`);
    }
  }

  const timeTag = fmtCreatedAt(action.created_at);

  return (
    <div className={`rec-row rec-row--${variant}${selected ? " is-selected" : ""}`}>
      {selectable && onToggleSelect && (
        <button
          type="button"
          className={`rec-row__check${selected ? " is-checked" : ""}`}
          onClick={() => onToggleSelect(action.id)}
          title={selected ? "从串联队列移除" : "加入串联播放队列"}
          aria-pressed={selected}
          aria-label={selected ? `已选第 ${queueOrder} 位` : `勾选 ${action.name}`}
        >
          {selected && queueOrder != null ? queueOrder : ""}
        </button>
      )}

      <div className="rec-row__main">
        {editing ? (
          <input
            ref={inputRef}
            className="rec-row__name-input"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onBlur={() => void commitName()}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                void commitName();
              } else if (e.key === "Escape") {
                e.preventDefault();
                setDraft(action.name);
                setEditing(false);
              }
            }}
            aria-label="动作名称"
          />
        ) : (
          <div className="rec-row__title-line">
            <span className="rec-row__name" title={action.name}>
              {action.name}
            </span>
            {action.key && (
              <span className="key-badge mono" title={`触发 key: ${action.key}`}>
                {action.key}
              </span>
            )}
            {isAutoPlay && <span className="auto-badge">开机自播</span>}
          </div>
        )}
        {editingSetup && (
          <div
            className="rec-row__key-edit rec-row__setup-form"
            onKeyDown={(e) => {
              if (e.key === "Escape" && !savingSetup) {
                e.preventDefault();
                closeSetup();
              }
            }}
          >
            <label className="rec-row__field">
              <span className="rec-row__field-label">触发 Key</span>
              <input
                ref={keyInputRef}
                className="rec-row__setup-input mono"
                placeholder="如 dance（留空清除）"
                value={keyDraft}
                onChange={(e) => setKeyDraft(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    void saveSetup();
                  }
                }}
                aria-label="触发 Key"
              />
            </label>
            <label className="rec-row__field">
              <span className="rec-row__field-label">口令（每行一条，1–10 条）</span>
              <textarea
                className="rec-row__setup-input"
                placeholder={"如：\n跳个舞\n跳舞"}
                rows={2}
                value={phrasesDraft}
                onChange={(e) => setPhrasesDraft(e.target.value)}
                aria-label="口令"
              />
            </label>
            <label className="rec-row__field">
              <span className="rec-row__field-label">对象词（可选，每行一条）</span>
              <textarea
                className="rec-row__setup-input"
                placeholder="可选，如：机器人"
                rows={2}
                value={objectsDraft}
                onChange={(e) => setObjectsDraft(e.target.value)}
                aria-label="对象词"
              />
            </label>
            <label className="rec-row__field">
              <span className="rec-row__field-label">开场白</span>
              <input
                className="rec-row__setup-input"
                placeholder="如 好，看我跳。"
                value={startDraft}
                onChange={(e) => setStartDraft(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    void saveSetup();
                  }
                }}
                aria-label="开场白"
              />
            </label>
            {formError && (
              <div className="rec-row__form-error" role="alert">
                {formError}
              </div>
            )}
            <div className="rec-row__form-actions">
              <button
                type="button"
                className="btn btn--primary btn--sm"
                disabled={savingSetup}
                onClick={() => void saveSetup()}
              >
                保存
              </button>
              <button
                type="button"
                className="btn btn--ghost btn--sm"
                disabled={savingSetup}
                onClick={closeSetup}
              >
                取消
              </button>
            </div>
          </div>
        )}
        <div className="rec-row__meta">
          {fmtDur(action.duration_s)} · {action.frame_count} 帧
          {timeTag ? ` · ${timeTag}` : ""}
        </div>
      </div>

      <div className="rec-row__actions">
        <button
          type="button"
          className="rec-row__btn rec-row__btn--play"
          onClick={() => void handlePlay("once")}
          disabled={playDisabled}
          title={playDisabled ? "请先连接从臂" : "平滑过渡并执行一次（无需主臂）"}
        >
          <PlayIcon size={11} />
          <span>执行</span>
        </button>
        <button
          type="button"
          className="rec-row__btn rec-row__btn--loop"
          onClick={() => void handlePlay("loop")}
          disabled={playDisabled}
          aria-label="循环"
          title={playDisabled ? "请先连接从臂" : "平滑过渡并循环执行（无需主臂）"}
        >
          <LoopIcon size={12} />
          <span className="rec-row__btn-label">循环</span>
        </button>

        <div className="rec-row__more-wrap" ref={menuRef}>
          <button
            type="button"
            className="rec-row__more"
            onClick={() => setMenuOpen((v) => !v)}
            aria-label={`更多操作：${action.name}`}
            aria-expanded={menuOpen}
            title="更多操作（重命名 / 开机自播 / 删除）"
          >
            <MoreIcon size={15} />
          </button>
          {menuOpen && (
            <div className="row-menu" role="menu">
              <button
                type="button"
                role="menuitem"
                className="row-menu__item"
                disabled={editDisabled}
                onClick={() => {
                  setMenuOpen(false);
                  setEditing(true);
                }}
              >
                重命名动作
              </button>
              <button
                type="button"
                role="menuitem"
                className="row-menu__item"
                disabled={editDisabled}
                onClick={openSetup}
              >
                设置触发 Key
              </button>
              {onToggleAutoPlay && (
                <button
                  type="button"
                  role="menuitem"
                  className="row-menu__item"
                  onClick={() => {
                    setMenuOpen(false);
                    onToggleAutoPlay(action.id);
                  }}
                >
                  {isAutoPlay ? "移出开机自播" : "加入开机自播"}
                </button>
              )}
              {showDelete && (
                <button
                  type="button"
                  role="menuitem"
                  className="row-menu__item row-menu__item--danger"
                  disabled={editDisabled}
                  onClick={() => void handleDelete()}
                >
                  删除动作...
                </button>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
