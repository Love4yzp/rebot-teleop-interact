import {
  forwardRef,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
  type ClipboardEvent,
  type KeyboardEvent,
} from "react";
import { useI18n } from "../i18n";

export function normalizeTerm(text: string): string {
  return text
    .toLowerCase()
    .replace(/[\s\p{P}\p{S}\p{C}]/gu, "");
}

export interface TagInputHandle {
  /** Validate and commit any active inline edit or trailing draft. Returns updated items or null if invalid. */
  commitPending: () => string[] | null;
  /** Focus the trailing add input (or active inline editor). */
  focus: () => void;
}

interface Props {
  fieldId: string;
  items: string[];
  maxItems: number;
  maxTermLen: number;
  variant: "phrase" | "object";
  ariaLabel: string;
  emptyPlaceholder: string;
  addPlaceholder: string;
  /** Controlled trailing text so parent tracks dirty state cleanly. */
  trailing: string;
  onTrailingChange: (next: string) => void;
  onItemsChange: (next: string[]) => void;
  /** Global single-active-editor mutual exclusion across the trigger panel. */
  editingIndex: number | null;
  anyOtherEditing: boolean;
  onRequestEdit: (index: number) => boolean;
  onEndEdit: () => void;
  /** Optional index to highlight in red (e.g. backend PHRASE_CONFLICT). */
  conflictIndex?: number | null;
  /** Optional static hint shown below the box when idle & error-free. */
  idleHint?: string;
  disabled?: boolean;
}

export const TagInput = forwardRef<TagInputHandle, Props>(function TagInput(
  {
    fieldId,
    items,
    maxItems,
    maxTermLen,
    variant,
    ariaLabel,
    emptyPlaceholder,
    addPlaceholder,
    trailing,
    onTrailingChange,
    onItemsChange,
    editingIndex,
    anyOtherEditing,
    onRequestEdit,
    onEndEdit,
    conflictIndex = null,
    idleHint,
    disabled = false,
  },
  ref,
) {
  const { t } = useI18n();
  const [editDraft, setEditDraft] = useState("");
  const [armedIndex, setArmedIndex] = useState<number | null>(null);
  const [localError, setLocalError] = useState<string | null>(null);
  const composingRef = useRef(false);
  const trailingInputRef = useRef<HTMLInputElement>(null);
  const inlineInputRef = useRef<HTMLInputElement>(null);
  const editDraftRef = useRef(editDraft);
  editDraftRef.current = editDraft;

  // Sync inline edit draft when entering edit mode for a pill
  useEffect(() => {
    if (editingIndex != null && editingIndex >= 0 && editingIndex < items.length) {
      setEditDraft(items[editingIndex]);
      setArmedIndex(null);
      setLocalError(null);
      requestAnimationFrame(() => {
        inlineInputRef.current?.focus();
        inlineInputRef.current?.select();
      });
    }
  }, [editingIndex, items]);

  // Clear armed state if items shrink or another editor becomes active
  useEffect(() => {
    if (armedIndex != null && (armedIndex >= items.length || anyOtherEditing || editingIndex != null)) {
      setArmedIndex(null);
    }
  }, [items.length, armedIndex, anyOtherEditing, editingIndex]);

  function validateSingle(
    raw: string,
    list: string[],
    excludeIndex: number,
  ): { ok: true; text: string } | { ok: false; empty?: boolean; msg: string } {
    const text = raw.trim();
    if (!text) return { ok: false, empty: true, msg: "" };
    if (text.length > maxTermLen) {
      return {
        ok: false,
        msg: t("pill.errMaxLen", { max: maxTermLen, len: text.length }),
      };
    }
    const norm = normalizeTerm(text);
    if (!norm) {
      return { ok: false, msg: t("pill.errEmptyNormalized") };
    }
    if (excludeIndex === -1 && list.length >= maxItems) {
      return { ok: false, msg: t("pill.errMaxCount", { max: maxItems }) };
    }
    const dupIdx = list.findIndex(
      (existing, idx) => idx !== excludeIndex && normalizeTerm(existing) === norm,
    );
    if (dupIdx !== -1) {
      return {
        ok: false,
        msg: t("pill.errDuplicate", { existing: list[dupIdx] }),
      };
    }
    return { ok: true, text };
  }

  function commitInlineEdit(reason: "enter" | "blur" | "save"): string[] | null {
    if (editingIndex == null || editingIndex < 0 || editingIndex >= items.length) {
      return items;
    }
    const raw = editDraftRef.current;
    const trimmed = raw.trim();
    if (!trimmed) {
      if (reason === "enter") {
        const next = items.filter((_, i) => i !== editingIndex);
        onItemsChange(next);
        setLocalError(null);
        onEndEdit();
        return next;
      }
      // On blur/save with cleared text, safely revert to original value
      setLocalError(null);
      onEndEdit();
      return items;
    }
    const res = validateSingle(trimmed, items, editingIndex);
    if (!res.ok) {
      setLocalError(res.msg);
      requestAnimationFrame(() => inlineInputRef.current?.focus());
      return null;
    }
    const next = items.slice();
    next[editingIndex] = res.text;
    onItemsChange(next);
    setLocalError(null);
    onEndEdit();
    return next;
  }

  function commitTrailing(baseItems: string[]): string[] | null {
    const raw = trailing;
    if (!raw.trim()) return baseItems;
    // Support newline-separated input (e.g. programmatic fill or paste fallback)
    const lines = raw.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const next = baseItems.slice();
    for (const line of lines) {
      const res = validateSingle(line, next, -1);
      if (!res.ok) {
        setLocalError(res.msg);
        requestAnimationFrame(() => trailingInputRef.current?.focus());
        return null;
      }
      next.push(res.text);
    }
    onItemsChange(next);
    onTrailingChange("");
    setLocalError(null);
    setArmedIndex(null);
    return next;
  }

  useImperativeHandle(ref, () => ({
    commitPending() {
      const afterEdit = commitInlineEdit("save");
      if (afterEdit === null) return null;
      return commitTrailing(afterEdit);
    },
    focus() {
      if (editingIndex != null) {
        inlineInputRef.current?.focus();
      } else {
        trailingInputRef.current?.focus();
      }
    },
  }));

  function handleInlineKeyDown(e: KeyboardEvent<HTMLInputElement>) {
    if (composingRef.current || e.nativeEvent.isComposing) return;
    if (e.key === "Enter") {
      e.preventDefault();
      e.stopPropagation();
      commitInlineEdit("enter");
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      setLocalError(null);
      onEndEdit();
    }
  }

  function handleTrailingKeyDown(e: KeyboardEvent<HTMLInputElement>) {
    if (composingRef.current || e.nativeEvent.isComposing) return;
    if (e.key === "Enter") {
      e.preventDefault();
      e.stopPropagation();
      if (trailing.trim()) {
        commitTrailing(items);
      }
    } else if (e.key === "Backspace" && trailing === "") {
      if (items.length === 0) return;
      e.preventDefault();
      const lastIdx = items.length - 1;
      if (armedIndex === lastIdx) {
        const next = items.slice(0, -1);
        onItemsChange(next);
        setArmedIndex(null);
        setLocalError(null);
      } else {
        setArmedIndex(lastIdx);
        setLocalError(null);
      }
    } else if (e.key === "Escape" && armedIndex != null) {
      e.preventDefault();
      e.stopPropagation();
      setArmedIndex(null);
    }
  }

  function handleTrailingPaste(e: ClipboardEvent<HTMLInputElement>) {
    const pasted = e.clipboardData?.getData("text") ?? "";
    if (!pasted.includes("\n")) return;
    e.preventDefault();
    const lines = pasted.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    if (lines.length === 0) return;
    const next = items.slice();
    let lastErr: string | null = null;
    for (const line of lines) {
      const res = validateSingle(line, next, -1);
      if (res.ok) {
        next.push(res.text);
      } else {
        lastErr = `${line}: ${res.msg}`;
      }
    }
    onItemsChange(next);
    onTrailingChange("");
    setLocalError(lastErr);
    setArmedIndex(null);
  }

  function handleRemovePill(idx: number) {
    if (disabled) return;
    if (editingIndex === idx) {
      onEndEdit();
    } else if (anyOtherEditing) {
      // Request releasing other editor first
      if (!onRequestEdit(-1)) return;
    }
    const next = items.filter((_, i) => i !== idx);
    onItemsChange(next);
    setArmedIndex(null);
    setLocalError(null);
  }

  function handlePillKeyDown(e: KeyboardEvent<HTMLSpanElement>, idx: number) {
    if (disabled) return;
    if (e.key === "Enter" || e.key === "F2") {
      e.preventDefault();
      onRequestEdit(idx);
    } else if (e.key === "Backspace" || e.key === "Delete") {
      e.preventDefault();
      handleRemovePill(idx);
    }
  }

  const isEditingHere = editingIndex != null;
  const isTrailingLocked = disabled || isEditingHere || anyOtherEditing;
  const canAddMore = items.length < maxItems;

  return (
    <div className="tag-field" data-tag-field={fieldId}>
      <div
        className={`tag-box${localError ? " has-error" : ""}${disabled ? " is-disabled" : ""}`}
        onClick={() => {
          if (disabled) return;
          if (isEditingHere) {
            if (commitInlineEdit("blur") === null) return;
          } else if (anyOtherEditing) {
            if (!onRequestEdit(-1)) return;
          }
          trailingInputRef.current?.focus();
        }}
      >
        {items.map((item, idx) => {
          if (editingIndex === idx) {
            const ch = Math.max(5, Math.min(26, editDraft.length + 2));
            return (
              <span
                key={`edit-${idx}`}
                className={`pill-editor${localError ? " is-invalid" : ""}`}
                onClick={(e) => e.stopPropagation()}
              >
                <input
                  ref={inlineInputRef}
                  data-testid="pill-editor-input"
                  className="pill-editor__input"
                  style={{ width: `${ch}ch` }}
                  value={editDraft}
                  maxLength={maxTermLen + 4}
                  aria-label={t("pill.editAria", { label: ariaLabel, item })}
                  onCompositionStart={() => {
                    composingRef.current = true;
                  }}
                  onCompositionEnd={() => {
                    composingRef.current = false;
                  }}
                  onChange={(e) => {
                    setEditDraft(e.target.value);
                    setLocalError(null);
                  }}
                  onKeyDown={handleInlineKeyDown}
                  onBlur={() => {
                    commitInlineEdit("blur");
                  }}
                />
              </span>
            );
          }

          const isArmed = armedIndex === idx;
          const isConflict = conflictIndex === idx;
          const variantCls = variant === "phrase" ? "pill--phrase" : "pill--object";
          return (
            <span
              key={`${item}-${idx}`}
              data-testid={variant === "phrase" ? "pill-phrase" : "pill-object"}
              data-armed={isArmed ? "true" : "false"}
              className={`pill ${variantCls}${isArmed ? " is-armed" : ""}${isConflict ? " is-conflict" : ""}`}
              tabIndex={disabled ? -1 : 0}
              title={t("pill.tooltip")}
              onClick={(e) => {
                e.stopPropagation();
                if (armedIndex != null) setArmedIndex(null);
              }}
              onDoubleClick={(e) => {
                e.stopPropagation();
                if (!disabled) onRequestEdit(idx);
              }}
              onKeyDown={(e) => handlePillKeyDown(e, idx)}
            >
              <span data-testid="pill-text" className="pill__text">{item}</span>
              <button
                type="button"
                className="pill__x"
                disabled={disabled}
                aria-label={t("pill.removeAria", { item })}
                onMouseDown={(e) => e.stopPropagation()}
                onClick={(e) => {
                  e.stopPropagation();
                  handleRemovePill(idx);
                }}
                onDoubleClick={(e) => e.stopPropagation()}
              >
                ×
              </button>
            </span>
          );
        })}

        {canAddMore ? (
          <span
            className={`tag-add-wrap${isTrailingLocked ? " is-locked" : ""}`}
            onClick={(e) => e.stopPropagation()}
          >
            <input
              ref={trailingInputRef}
              className="tag-add-input"
              aria-label={ariaLabel}
              placeholder={items.length === 0 ? emptyPlaceholder : addPlaceholder}
              value={trailing}
              disabled={isTrailingLocked}
              onCompositionStart={() => {
                composingRef.current = true;
              }}
              onCompositionEnd={() => {
                composingRef.current = false;
              }}
              onChange={(e) => {
                onTrailingChange(e.target.value);
                setLocalError(null);
                if (armedIndex != null) setArmedIndex(null);
              }}
              onKeyDown={handleTrailingKeyDown}
              onPaste={handleTrailingPaste}
            />
            {trailing.trim().length > 0 && !isTrailingLocked && (
              <button
                type="button"
                className="tag-add-btn"
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => {
                  commitTrailing(items);
                }}
              >
                {t("pill.addBtn")}
              </button>
            )}
          </span>
        ) : (
          <span className="tag-limit-note">{t("pill.limitReached", { max: maxItems })}</span>
        )}
      </div>

      {localError ? (
        <div className="field-msg field-msg--err" role="alert">
          {localError}
        </div>
      ) : armedIndex != null && items[armedIndex] ? (
        <div className="field-msg field-msg--warn">
          {t("pill.armedHint", { item: items[armedIndex] })}
        </div>
      ) : isEditingHere ? (
        <div className="field-msg field-msg--hint">{t("pill.editingHint")}</div>
      ) : idleHint ? (
        <div className="field-msg field-msg--hint">{idleHint}</div>
      ) : null}
    </div>
  );
});
