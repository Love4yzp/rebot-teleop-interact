import { useEffect, useRef, useState } from "react";
import { api } from "../api";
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
  const [editingKey, setEditingKey] = useState(false);
  const [keyDraft, setKeyDraft] = useState(action.key ?? "");
  const [menuOpen, setMenuOpen] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const keyInputRef = useRef<HTMLInputElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setEditing(false);
    setEditingKey(false);
    setMenuOpen(false);
    setDraft(action.name);
    setKeyDraft(action.key ?? "");
  }, [action.id, action.name, action.key]);

  useEffect(() => {
    if (editing) {
      inputRef.current?.focus();
      inputRef.current?.select();
    }
  }, [editing]);

  useEffect(() => {
    if (editingKey) {
      keyInputRef.current?.focus();
      keyInputRef.current?.select();
    }
  }, [editingKey]);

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

  async function commitKey() {
    const trimmed = keyDraft.trim();
    const nextKey = trimmed === "" ? null : trimmed;
    if (nextKey === (action.key ?? null)) {
      setKeyDraft(action.key ?? "");
      setEditingKey(false);
      return;
    }
    try {
      await api.setActionKey(action.id, nextKey);
      toast.push("ok", nextKey ? `已设置触发 key「${nextKey}」` : "已清除触发 key");
      onChange?.();
    } catch (e) {
      setKeyDraft(action.key ?? "");
      toast.push("err", `设置 key 失败：${e instanceof Error ? e.message : String(e)}`);
    }
    setEditingKey(false);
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
        {editingKey && (
          <div className="rec-row__key-edit">
            <input
              ref={keyInputRef}
              className="rec-row__name-input mono"
              placeholder="如 dance（留空清除）"
              value={keyDraft}
              onChange={(e) => setKeyDraft(e.target.value)}
              onBlur={() => void commitKey()}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  void commitKey();
                } else if (e.key === "Escape") {
                  e.preventDefault();
                  setKeyDraft(action.key ?? "");
                  setEditingKey(false);
                }
              }}
              aria-label="触发 Key"
            />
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
                onClick={() => {
                  setMenuOpen(false);
                  setEditingKey(true);
                }}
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
