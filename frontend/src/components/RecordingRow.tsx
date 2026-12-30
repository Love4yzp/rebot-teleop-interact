import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { useI18n } from "../i18n";
import type { ActionMeta, PlayMode } from "../types";
import { useConfirm } from "./ConfirmDialog";
import { LoopIcon, MoreIcon, PlayIcon } from "./Icons";
import { useToast } from "./Toaster";

interface Props {
  action: ActionMeta;
  variant?: "quick" | "picker";
  /** Highlight row when selected in the right-hand Trigger Inspector. */
  active?: boolean;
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
  /** Optional max duration across visible actions to render relative duration bar. */
  maxDuration?: number;
  /** Called when user clicks the row or chooses "Configure Trigger" to open it in the Inspector. */
  onInspect?: (action: ActionMeta, focusKey?: boolean) => void;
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

function fmtCreatedAt(iso: string, todayLabel: string): string {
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
    return `${todayLabel} ${hh}:${mm}`;
  }
  return `${d.getMonth() + 1}/${d.getDate()} ${hh}:${mm}`;
}

export function RecordingRow({
  action,
  variant = "quick",
  active = false,
  playDisabled = false,
  editDisabled = false,
  showDelete = false,
  selectable = false,
  selected = false,
  queueOrder,
  onToggleSelect,
  isAutoPlay = false,
  onToggleAutoPlay,
  maxDuration,
  onInspect,
  onChange,
  onPlayed,
}: Props) {
  const { t } = useI18n();
  const toast = useToast();
  const confirm = useConfirm();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(action.name);
  const [menuOpen, setMenuOpen] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setEditing(false);
    setMenuOpen(false);
    setDraft(action.name);
  }, [action.id]);

  useEffect(() => {
    setDraft(action.name);
  }, [action.name]);

  useEffect(() => {
    if (editing) {
      inputRef.current?.focus();
      inputRef.current?.select();
    }
  }, [editing]);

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
      toast.push("ok", t("row.renamedToast", { name: nextName }));
      onChange?.();
    } catch (e) {
      setDraft(action.name);
      toast.push(
        "err",
        t("row.renameFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    }
    setEditing(false);
  }

  async function handlePlay(mode: PlayMode) {
    if (playDisabled) return;
    try {
      await api.play(action.id, mode);
      toast.push(
        "ok",
        t("row.playStartedToast", {
          name: action.name,
          loopTag: mode === "loop" ? t("row.playLoopSuffix") : "",
        }),
      );
      onPlayed?.();
    } catch (e) {
      toast.push(
        "err",
        t("row.playFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    }
  }

  async function handleDelete() {
    if (editDisabled) return;
    setMenuOpen(false);
    const ok = await confirm({
      title: t("row.deleteConfirmTitle", { name: action.name }),
      description: t("row.deleteConfirmDesc"),
      confirmLabel: t("row.deleteConfirmBtn"),
      danger: true,
    });
    if (!ok) return;
    try {
      await api.remove(action.id);
      toast.push("ok", t("row.deletedToast", { name: action.name }));
      onChange?.();
    } catch (e) {
      toast.push(
        "err",
        t("row.deleteFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    }
  }

  const timeTag = fmtCreatedAt(action.created_at, t("common.today"));
  const phrases = action.invocation?.phrases ?? [];
  const durPct =
    maxDuration && maxDuration > 0
      ? Math.max(8, Math.min(100, Math.round((action.duration_s / maxDuration) * 100)))
      : null;

  return (
    <div
      data-testid="action-row"
      className={`rec-row ${variant === "picker" ? "rec-row--picker" : "rec-row--quick"}${selected ? " is-selected" : ""}${active ? " is-active" : ""}${onInspect ? " is-clickable" : ""}`}
      onClick={() => {
        if (!editing && onInspect) onInspect(action, false);
      }}
    >
      {selectable && onToggleSelect && (
        <button
          type="button"
          data-testid="action-checkbox"
          className={`rec-row__check${selected ? " is-checked" : ""}`}
          onClick={(e) => {
            e.stopPropagation();
            onToggleSelect(action.id);
          }}
          title={selected ? t("row.removeFromQueueTitle") : t("row.addToQueueTitle")}
          aria-pressed={selected}
          aria-label={
            selected
              ? t("row.selectedOrderAria", { order: queueOrder ?? 0 })
              : t("row.selectActionAria", { name: action.name })
          }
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
            onClick={(e) => e.stopPropagation()}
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
            aria-label={t("row.actionNameAria")}
          />
        ) : (
          <div className="rec-row__title-line">
            <span className="rec-row__name" title={action.name}>
              {action.name}
            </span>
            {action.key ? (
              <span
                data-testid="action-key-badge"
                className="key-badge mono"
                title={t("row.keyBadgeTitle", { key: action.key })}
              >
                {action.key}
              </span>
            ) : (
              <span className="local-badge">{t("row.keyStatusLocal")}</span>
            )}
            {isAutoPlay && <span className="auto-badge">{t("row.autoBadge")}</span>}
          </div>
        )}

        {phrases.length > 0 && (
          <div className="rec-row__pills">
            {phrases.slice(0, 4).map((p, i) => (
              <span key={`${p}-${i}`} className="row-pill">
                {p}
              </span>
            ))}
            {phrases.length > 4 && (
              <span className="row-pill row-pill--more">+{phrases.length - 4}</span>
            )}
          </div>
        )}

        <div className="rec-row__meta">
          {durPct != null && (
            <span className="rec-row__dur-meter" aria-hidden="true">
              <span className="rec-row__dur-fill" style={{ width: `${durPct}%` }} />
            </span>
          )}
          <span>
            {fmtDur(action.duration_s)} · {t("common.frames", { count: action.frame_count })}
            {timeTag ? ` · ${timeTag}` : ""}
          </span>
        </div>
      </div>

      <div className="rec-row__actions" onClick={(e) => e.stopPropagation()}>
        <button
          type="button"
          className="rec-row__btn rec-row__btn--play"
          onClick={() => void handlePlay("once")}
          disabled={playDisabled}
          title={playDisabled ? t("row.connectSlaveFirst") : t("row.playTitle")}
        >
          <PlayIcon size={11} />
          <span>{t("row.play")}</span>
        </button>
        <button
          type="button"
          className="rec-row__btn rec-row__btn--loop"
          onClick={() => void handlePlay("loop")}
          disabled={playDisabled}
          aria-label={t("row.loop")}
          title={playDisabled ? t("row.connectSlaveFirst") : t("row.loopTitle")}
        >
          <LoopIcon size={12} />
          <span className="rec-row__btn-label">{t("row.loop")}</span>
        </button>

        <div className="rec-row__more-wrap" ref={menuRef}>
          <button
            type="button"
            data-testid="action-more-btn"
            className="rec-row__more"
            onClick={() => setMenuOpen((v) => !v)}
            aria-label={t("row.moreAria", { name: action.name })}
            aria-expanded={menuOpen}
            title={t("row.moreTitle")}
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
                {t("row.menuRename")}
              </button>
              {onInspect && (
                <button
                  type="button"
                  role="menuitem"
                  className="row-menu__item"
                  disabled={editDisabled}
                  onClick={() => {
                    setMenuOpen(false);
                    onInspect(action, true);
                  }}
                >
                  {t("row.menuSetKey")}
                </button>
              )}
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
                  {isAutoPlay ? t("row.menuRemoveAutoPlay") : t("row.menuAddAutoPlay")}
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
                  {t("row.menuDelete")}
                </button>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
