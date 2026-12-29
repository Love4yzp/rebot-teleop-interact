import { useEffect, useRef, useState } from "react";
import { api, ApiError, type ActionPatchPayload } from "../api";
import { useI18n } from "../i18n";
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

const ACTION_KEY_RE = /^[a-z][a-z0-9_-]{0,31}$/;
const MAX_KEY_LEN = 32;
const MAX_PHRASES_COUNT = 10;
const MAX_OBJECTS_COUNT = 20;
const MAX_TERM_LEN = 32;
const MAX_START_LEN = 60;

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
  const { lang, t } = useI18n();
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
  const [objectsExpanded, setObjectsExpanded] = useState(
    (action.invocation?.objects?.length ?? 0) > 0,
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
    setObjectsExpanded((action.invocation?.objects?.length ?? 0) > 0);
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
    setObjectsExpanded((action.invocation?.objects?.length ?? 0) > 0);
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

  function openSetup() {
    setFormError(null);
    setKeyDraft(syncedAction.key ?? "");
    setPhrasesDraft((syncedAction.invocation?.phrases ?? []).join("\n"));
    setObjectsDraft((syncedAction.invocation?.objects ?? []).join("\n"));
    setObjectsExpanded((syncedAction.invocation?.objects?.length ?? 0) > 0);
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
    setObjectsExpanded((syncedAction.invocation?.objects?.length ?? 0) > 0);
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
    if (patch.key !== undefined && patch.key !== null && !ACTION_KEY_RE.test(patch.key)) {
      setFormError(t("row.fieldKeyInvalid"));
      return;
    }
    if (patch.invocation) {
      const { phrases, objects, start } = patch.invocation;
      if (phrases.length === 0) {
        setFormError(t("row.fieldPhrasesRequired"));
        return;
      }
      if (phrases.length > MAX_PHRASES_COUNT) {
        setFormError(t("row.fieldPhrasesMaxCount", { count: phrases.length }));
        return;
      }
      const longPhraseIdx = phrases.findIndex((p) => p.length > MAX_TERM_LEN);
      if (longPhraseIdx !== -1) {
        setFormError(
          t("row.fieldPhrasesMaxLen", {
            index: longPhraseIdx + 1,
            len: phrases[longPhraseIdx].length,
          }),
        );
        return;
      }
      if (objects.length > MAX_OBJECTS_COUNT) {
        setFormError(t("row.fieldObjectsMaxCount", { count: objects.length }));
        return;
      }
      const longObjIdx = objects.findIndex((o) => o.length > MAX_TERM_LEN);
      if (longObjIdx !== -1) {
        setFormError(
          t("row.fieldObjectsMaxLen", {
            index: longObjIdx + 1,
            len: objects[longObjIdx].length,
          }),
        );
        return;
      }
      if (start.length > MAX_START_LEN) {
        setFormError(t("row.fieldStartMaxLen", { len: start.length }));
        return;
      }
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
        messageParts.push(
          nextKey ? t("row.savedKeyPart", { key: nextKey }) : t("row.clearedKeyPart"),
        );
      }
      if (touchedInvocation) {
        messageParts.push(patch.invocation ? t("row.savedInvPart") : t("row.clearedInvPart"));
      }
      const sep = lang === "zh" ? "、" : ", ";
      const colon = lang === "zh" ? "：" : ": ";
      toast.push(
        "ok",
        t("row.savedSetupToast", {
          parts: messageParts.length ? colon + messageParts.join(sep) : "",
        }),
      );
      setSavingSetup(false);
      closeSetup();
      onChange?.();
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      setFormError(message);
      if (e instanceof ApiError && e.code === "KEY_CONFLICT") {
        setSavingSetup(false);
        const confirmed = await confirm({
          title: t("row.keyConflictTitle"),
          description: t("row.keyConflictDesc", { message }),
          confirmLabel: t("row.keyConflictConfirm"),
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
            toast.push("ok", t("row.tookOverKeyToast", { key: nextKey ?? "" }));
            setSavingSetup(false);
            closeSetup();
            onChange?.();
          } catch (retryErr) {
            const retryMessage =
              retryErr instanceof Error ? retryErr.message : String(retryErr);
            setFormError(retryMessage);
            toast.push("err", t("row.takeOverFailed", { err: retryMessage }));
            setSavingSetup(false);
          }
        } else {
          toast.push("err", message);
        }
        return;
      }
      toast.push("err", t("row.saveFailed", { err: message }));
      setSavingSetup(false);
    }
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

  return (
    <div className={`rec-row rec-row--${variant}${selected ? " is-selected" : ""}`}>
      {selectable && onToggleSelect && (
        <button
          type="button"
          className={`rec-row__check${selected ? " is-checked" : ""}`}
          onClick={() => onToggleSelect(action.id)}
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
            {action.key && (
              <span
                className="key-badge mono"
                title={t("row.keyBadgeTitle", { key: action.key })}
              >
                {action.key}
              </span>
            )}
            {isAutoPlay && <span className="auto-badge">{t("row.autoBadge")}</span>}
          </div>
        )}
        {editingSetup && (() => {
          const trimmedKey = keyDraft.trim();
          const hasValidKey = trimmedKey.length > 0 && ACTION_KEY_RE.test(trimmedKey);
          const objectCount = parseLines(objectsDraft).length;
          return (
            <div
              className="rec-row__key-edit rec-row__setup-form"
              onKeyDown={(e) => {
                if (e.key === "Escape" && !savingSetup) {
                  e.preventDefault();
                  closeSetup();
                }
              }}
            >
              <div className="rec-row__setup-top">
                <label className="rec-row__field rec-row__field--grow">
                  <span className="rec-row__field-label">{t("row.fieldKey")}</span>
                  <input
                    ref={keyInputRef}
                    className="rec-row__setup-input mono"
                    maxLength={MAX_KEY_LEN}
                    placeholder={t("row.fieldKeyPlaceholder")}
                    value={keyDraft}
                    onChange={(e) => setKeyDraft(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") {
                        e.preventDefault();
                        void saveSetup();
                      }
                    }}
                    aria-label={t("row.fieldKeyAria")}
                  />
                </label>
                <span
                  className={`rec-row__key-status${hasValidKey ? " is-ready" : ""}`}
                >
                  <span className="rec-row__key-status-dot" />
                  {hasValidKey ? t("row.keyStatusReady") : t("row.keyStatusLocal")}
                </span>
              </div>

              <div className="rec-row__setup-grid">
                <label className="rec-row__field">
                  <span className="rec-row__field-label">{t("row.fieldPhrases")}</span>
                  <textarea
                    className="rec-row__setup-input"
                    placeholder={t("row.fieldPhrasesPlaceholder")}
                    rows={3}
                    value={phrasesDraft}
                    onChange={(e) => setPhrasesDraft(e.target.value)}
                    aria-label={t("row.fieldPhrasesAria")}
                  />
                </label>
                <div className="rec-row__field">
                  <label className="rec-row__field">
                    <span className="rec-row__field-label rec-row__field-label--row">
                      <span>{t("row.fieldStart")}</span>
                      <span className="rec-row__field-count mono">
                        ({startDraft.trim().length}/{MAX_START_LEN})
                      </span>
                    </span>
                    <input
                      className="rec-row__setup-input"
                      maxLength={MAX_START_LEN}
                      placeholder={t("row.fieldStartPlaceholder")}
                      value={startDraft}
                      onChange={(e) => setStartDraft(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") {
                          e.preventDefault();
                          void saveSetup();
                        }
                      }}
                      aria-label={t("row.fieldStartAria")}
                    />
                  </label>
                  <span className="rec-row__field-hint">{t("row.fieldStartHint")}</span>
                </div>
              </div>

              <details className="rec-row__advanced" open={objectsExpanded}>
                <summary
                  className="rec-row__advanced-summary"
                  onClick={(e) => {
                    e.preventDefault();
                    setObjectsExpanded((v) => !v);
                  }}
                >
                  <span>{t("row.fieldObjectsToggle")}</span>
                  {objectCount > 0 && (
                    <span className="rec-row__advanced-count mono">{objectCount}</span>
                  )}
                </summary>
                <label className="rec-row__field rec-row__advanced-body">
                  <span className="rec-row__field-label">{t("row.fieldObjects")}</span>
                  <textarea
                    className="rec-row__setup-input"
                    placeholder={t("row.fieldObjectsPlaceholder")}
                    rows={2}
                    value={objectsDraft}
                    onChange={(e) => setObjectsDraft(e.target.value)}
                    aria-label={t("row.fieldObjectsAria")}
                  />
                </label>
              </details>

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
                  {t("common.save")}
                </button>
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  disabled={savingSetup}
                  onClick={closeSetup}
                >
                  {t("common.cancel")}
                </button>
              </div>
            </div>
          );
        })()}
        <div className="rec-row__meta">
          {fmtDur(action.duration_s)} · {t("common.frames", { count: action.frame_count })}
          {timeTag ? ` · ${timeTag}` : ""}
        </div>
      </div>

      <div className="rec-row__actions">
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
              <button
                type="button"
                role="menuitem"
                className="row-menu__item"
                disabled={editDisabled}
                onClick={openSetup}
              >
                {t("row.menuSetKey")}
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
