import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { api, ApiError, type ActionPatchPayload } from "../api";
import { useI18n } from "../i18n";
import type { ActionMeta } from "../types";
import { useConfirm } from "./ConfirmDialog";
import { KeyRouteIcon, MicIcon, PlayIcon } from "./Icons";
import { fmtDur } from "./RecordingRow";
import { normalizeTerm, TagInput, type TagInputHandle } from "./TagInput";
import { useToast } from "./Toaster";

const ACTION_KEY_RE = /^[a-z][a-z0-9_-]{0,31}$/;
const MAX_KEY_LEN = 32;
const MAX_PHRASES_COUNT = 10;
const MAX_OBJECTS_COUNT = 20;
const MAX_TERM_LEN = 32;
const MAX_START_LEN = 60;

type ActiveEditor =
  | { kind: "none" }
  | { kind: "key" }
  | { kind: "phrases"; index: number }
  | { kind: "objects"; index: number };

interface Props {
  action: ActionMeta | null;
  disabled?: boolean;
  /** Incrementing signal from parent when user clicks "Configure Trigger" to focus key input. */
  focusSignal?: number;
  onChange: () => void;
}

export function ActionTriggerPanel({
  action,
  disabled = false,
  focusSignal = 0,
  onChange,
}: Props) {
  const { lang, t } = useI18n();
  const toast = useToast();
  const confirm = useConfirm();

  const [syncedAction, setSyncedAction] = useState<ActionMeta | null>(action);
  const [keyValue, setKeyValue] = useState(action?.key ?? "");
  const [keyEditDraft, setKeyEditDraft] = useState(action?.key ?? "");
  const [phrases, setPhrases] = useState<string[]>(action?.invocation?.phrases ?? []);
  const [objects, setObjects] = useState<string[]>(action?.invocation?.objects ?? []);
  const [startValue, setStartValue] = useState(action?.invocation?.start ?? "");
  const [phrasesTrailing, setPhrasesTrailing] = useState("");
  const [objectsTrailing, setObjectsTrailing] = useState("");
  const [objectsExpanded, setObjectsExpanded] = useState(
    (action?.invocation?.objects?.length ?? 0) > 0,
  );

  const [activeEditor, setActiveEditor] = useState<ActiveEditor>({ kind: "none" });
  const [keyError, setKeyError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [conflictPhraseIdx, setConflictPhraseIdx] = useState<number | null>(null);
  const [saving, setSaving] = useState(false);

  const keyInputRef = useRef<HTMLInputElement>(null);
  const phrasesRef = useRef<TagInputHandle>(null);
  const objectsRef = useRef<TagInputHandle>(null);
  const keyComposingRef = useRef(false);

  const isDirty = useMemo(() => {
    if (!syncedAction) return false;
    const savedKey = syncedAction.key ?? "";
    const savedPhrases = syncedAction.invocation?.phrases ?? [];
    const savedObjects = syncedAction.invocation?.objects ?? [];
    const savedStart = syncedAction.invocation?.start ?? "";
    return (
      keyValue.trim() !== savedKey ||
      (activeEditor.kind === "key" && keyEditDraft.trim() !== savedKey) ||
      phrasesTrailing.trim() !== "" ||
      objectsTrailing.trim() !== "" ||
      JSON.stringify(phrases) !== JSON.stringify(savedPhrases) ||
      JSON.stringify(objects) !== JSON.stringify(savedObjects) ||
      startValue.trim() !== savedStart
    );
  }, [
    syncedAction,
    keyValue,
    activeEditor.kind,
    keyEditDraft,
    phrasesTrailing,
    objectsTrailing,
    phrases,
    objects,
    startValue,
  ]);

  const isDirtyRef = useRef(isDirty);
  isDirtyRef.current = isDirty;

  function resetDraftTo(next: ActionMeta | null) {
    setSyncedAction(next);
    setKeyValue(next?.key ?? "");
    setKeyEditDraft(next?.key ?? "");
    setPhrases(next?.invocation?.phrases ?? []);
    setObjects(next?.invocation?.objects ?? []);
    setStartValue(next?.invocation?.start ?? "");
    setPhrasesTrailing("");
    setObjectsTrailing("");
    setObjectsExpanded((next?.invocation?.objects?.length ?? 0) > 0);
    setActiveEditor({ kind: "none" });
    setKeyError(null);
    setFormError(null);
    setConflictPhraseIdx(null);
    setSaving(false);
  }

  // Switching to a different action always loads its state fresh
  const actionId = action?.id ?? null;
  const prevActionIdRef = useRef<string | null>(actionId);
  useEffect(() => {
    if (prevActionIdRef.current !== actionId) {
      prevActionIdRef.current = actionId;
      resetDraftTo(action);
      return;
    }
    setSyncedAction(action);
    // Preserve in-progress user drafts across background action-list refreshes
    if (isDirtyRef.current || activeEditor.kind !== "none") return;
    setKeyValue(action?.key ?? "");
    setKeyEditDraft(action?.key ?? "");
    setPhrases(action?.invocation?.phrases ?? []);
    setObjects(action?.invocation?.objects ?? []);
    setStartValue(action?.invocation?.start ?? "");
    setObjectsExpanded((action?.invocation?.objects?.length ?? 0) > 0);
  }, [
    actionId,
    action?.name,
    action?.key,
    action?.invocation,
    action?.updated_at,
    activeEditor.kind,
  ]);

  // Explicit focus request (e.g. clicking "Set Trigger" from row menu)
  useEffect(() => {
    if (!focusSignal || !action) return;
    if (activeEditor.kind === "none") {
      setKeyEditDraft(keyValue);
      setActiveEditor({ kind: "key" });
    }
  }, [focusSignal]);

  useEffect(() => {
    if (activeEditor.kind === "key") {
      requestAnimationFrame(() => {
        keyInputRef.current?.focus();
        keyInputRef.current?.select();
      });
    }
  }, [activeEditor.kind]);

  function commitKeyEdit(): string | null {
    const trimmed = keyEditDraft.trim();
    if (trimmed && !ACTION_KEY_RE.test(trimmed)) {
      setKeyError(t("row.fieldKeyInvalid"));
      requestAnimationFrame(() => keyInputRef.current?.focus());
      return null;
    }
    setKeyValue(trimmed);
    setKeyError(null);
    setActiveEditor({ kind: "none" });
    return trimmed;
  }

  /** Enforce global single-active-editor mutual exclusion before switching editor target. */
  function releaseCurrentEditor(): boolean {
    if (activeEditor.kind === "none") return true;
    if (activeEditor.kind === "key") {
      return commitKeyEdit() !== null;
    }
    if (activeEditor.kind === "phrases") {
      return phrasesRef.current?.commitPending() !== null;
    }
    if (activeEditor.kind === "objects") {
      return objectsRef.current?.commitPending() !== null;
    }
    return true;
  }

  function enterEditKey() {
    if (disabled || activeEditor.kind === "key") return;
    if (!releaseCurrentEditor()) return;
    setKeyEditDraft(keyValue);
    setKeyError(null);
    setFormError(null);
    setActiveEditor({ kind: "key" });
  }

  function handleClearKey() {
    if (disabled) return;
    if (activeEditor.kind !== "none" && activeEditor.kind !== "key") {
      if (!releaseCurrentEditor()) return;
    }
    setKeyValue("");
    setKeyEditDraft("");
    setKeyError(null);
    setFormError(null);
    setActiveEditor({ kind: "none" });
  }

  function handleKeyInputKeyDown(e: KeyboardEvent<HTMLInputElement>) {
    if (keyComposingRef.current || e.nativeEvent.isComposing) return;
    if (e.key === "Enter") {
      e.preventDefault();
      e.stopPropagation();
      commitKeyEdit();
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      setKeyEditDraft(keyValue);
      setKeyError(null);
      setActiveEditor({ kind: "none" });
    }
  }

  function requestFieldEdit(field: "phrases" | "objects", index: number): boolean {
    if (disabled) return false;
    if (index === -1) {
      // Caller just wants to release any other active editor
      return releaseCurrentEditor();
    }
    if (activeEditor.kind === field && activeEditor.index === index) return true;
    if (!releaseCurrentEditor()) return false;
    setFormError(null);
    setConflictPhraseIdx(null);
    setActiveEditor({ kind: field, index });
    return true;
  }

  function buildPatch(
    finalKey: string,
    finalPhrases: string[],
    finalObjects: string[],
    finalStart: string,
  ): ActionPatchPayload {
    const patch: ActionPatchPayload = {};
    const nextKey = finalKey === "" ? null : finalKey;
    if (nextKey !== (syncedAction?.key ?? null)) {
      patch.key = nextKey;
    }

    const current = syncedAction?.invocation ?? null;
    const invocationChanged =
      JSON.stringify(finalPhrases) !== JSON.stringify(current?.phrases ?? []) ||
      JSON.stringify(finalObjects) !== JSON.stringify(current?.objects ?? []) ||
      finalStart !== (current?.start ?? "");
    if (invocationChanged) {
      if (finalPhrases.length === 0 && finalObjects.length === 0 && finalStart === "") {
        patch.invocation = null;
      } else {
        patch.invocation = {
          phrases: finalPhrases,
          objects: finalObjects,
          start: finalStart,
        };
      }
    }
    return patch;
  }

  function applySavedAction(updated: ActionMeta) {
    setSyncedAction(updated);
    setKeyValue(updated.key ?? "");
    setKeyEditDraft(updated.key ?? "");
    setPhrases(updated.invocation?.phrases ?? []);
    setObjects(updated.invocation?.objects ?? []);
    setStartValue(updated.invocation?.start ?? "");
    setPhrasesTrailing("");
    setObjectsTrailing("");
    setObjectsExpanded((updated.invocation?.objects?.length ?? 0) > 0);
    setActiveEditor({ kind: "none" });
    setKeyError(null);
    setFormError(null);
    setConflictPhraseIdx(null);
  }

  async function handleSave() {
    if (!action || saving || disabled) return;

    // 1. Flush any active key edit or pending pill/trailing text
    let finalKey = keyValue.trim();
    if (activeEditor.kind === "key") {
      const committed = commitKeyEdit();
      if (committed === null) return;
      finalKey = committed;
    }
    const committedPhrases = phrasesRef.current?.commitPending();
    if (committedPhrases === null || committedPhrases === undefined) return;
    const committedObjects = objectsRef.current?.commitPending();
    if (committedObjects === null || committedObjects === undefined) return;
    const finalStart = startValue.trim();

    // 2. Client-side guard matching backend contract §10.1
    if (finalKey && !ACTION_KEY_RE.test(finalKey)) {
      setKeyError(t("row.fieldKeyInvalid"));
      return;
    }
    if ((committedObjects.length > 0 || finalStart.length > 0) && committedPhrases.length === 0) {
      setFormError(t("row.fieldPhrasesRequired"));
      phrasesRef.current?.focus();
      return;
    }
    if (committedPhrases.length > MAX_PHRASES_COUNT) {
      setFormError(t("row.fieldPhrasesMaxCount", { count: committedPhrases.length }));
      return;
    }
    if (committedObjects.length > MAX_OBJECTS_COUNT) {
      setFormError(t("row.fieldObjectsMaxCount", { count: committedObjects.length }));
      return;
    }
    if (finalStart.length > MAX_START_LEN) {
      setFormError(t("row.fieldStartMaxLen", { len: finalStart.length }));
      return;
    }

    const patch = buildPatch(finalKey, committedPhrases, committedObjects, finalStart);
    if (Object.keys(patch).length === 0) {
      setFormError(null);
      return;
    }

    const nextKey = patch.key !== undefined ? patch.key : syncedAction?.key ?? null;
    setSaving(true);
    setFormError(null);
    setConflictPhraseIdx(null);

    try {
      const updated = await api.updateAction(action.id, patch);
      applySavedAction(updated);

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
      setSaving(false);
      onChange();
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      setFormError(message);

      if (e instanceof ApiError && e.code === "PHRASE_CONFLICT") {
        // Highlight whichever phrase appears in the conflict message
        const hitIdx = committedPhrases.findIndex((p) => {
          const normP = normalizeTerm(p);
          return normP.length > 0 && (message.includes(p) || normalizeTerm(message).includes(normP));
        });
        if (hitIdx >= 0) setConflictPhraseIdx(hitIdx);
      }

      if (e instanceof ApiError && e.code === "KEY_CONFLICT") {
        setSaving(false);
        const confirmed = await confirm({
          title: t("row.keyConflictTitle"),
          description: t("row.keyConflictDesc", { message }),
          confirmLabel: t("row.keyConflictConfirm"),
          danger: true,
        });
        if (confirmed) {
          setSaving(true);
          try {
            const updated = await api.updateAction(action.id, { ...patch, take_over: true });
            applySavedAction(updated);
            toast.push("ok", t("row.tookOverKeyToast", { key: nextKey ?? "" }));
            setSaving(false);
            onChange();
          } catch (retryErr) {
            const retryMsg = retryErr instanceof Error ? retryErr.message : String(retryErr);
            setFormError(retryMsg);
            toast.push("err", t("row.takeOverFailed", { err: retryMsg }));
            setSaving(false);
          }
        } else {
          toast.push("err", message);
        }
        return;
      }

      toast.push("err", t("row.saveFailed", { err: message }));
      setSaving(false);
    }
  }

  const effectiveKey = activeEditor.kind === "key" ? keyEditDraft.trim() : keyValue.trim();
  const hasValidKey = effectiveKey.length > 0 && ACTION_KEY_RE.test(effectiveKey);

  const matchExamples = useMemo(() => {
    if (phrases.length === 0) return [];
    const p0 = phrases[0];
    const out: string[] = [];
    if (lang === "zh") {
      out.push(`「${p0}」`);
      if (phrases[1]) out.push(`「${phrases[1]}」`);
      out.push(`「请${p0}吧」`);
      if (objects.length > 0) {
        out.push(`「${objects[0]}${p0}」`);
        out.push(`「请${objects[0]}${p0}」`);
      }
    } else {
      out.push(`"${p0}"`);
      if (phrases[1]) out.push(`"${phrases[1]}"`);
      out.push(`"please ${p0}"`);
      if (objects.length > 0) {
        out.push(`"${objects[0]} ${p0}"`);
      }
    }
    return out;
  }, [phrases, objects, lang]);

  if (!action) {
    return (
      <aside data-testid="trigger-panel" className="trigger-panel trigger-panel--empty" aria-label={t("trigger.panelAria")}>
        <div className="trigger-panel__empty-title">{t("trigger.emptyTitle")}</div>
        <div className="trigger-panel__empty-sub">{t("trigger.emptySub")}</div>
      </aside>
    );
  }

  const isEditingKey = activeEditor.kind === "key";

  return (
    <aside
      data-testid="trigger-panel"
      className="trigger-panel"
      aria-label={t("trigger.panelAria")}
      data-action-id={action.id}
    >
      <div className="trigger-panel__head">
        <div className="trigger-panel__title-wrap">
          <div className="trigger-panel__title">
            <span>{t("trigger.panelTitle", { name: action.name })}</span>
            {isDirty && <span className="dirty-badge">{t("trigger.unsavedBadge")}</span>}
          </div>
          <div className="trigger-panel__sub">
            {fmtDur(action.duration_s)} · {t("common.frames", { count: action.frame_count })}
          </div>
        </div>
      </div>

      <div className="trigger-panel__body">
        {/* Unit 1: External API / Button Key (single-value routing key) */}
        <section className="unit-block">
          <div className="unit-block__head">
            <span className="unit-block__title">
              <KeyRouteIcon size={13} />
              <span>{t("trigger.keySectionTitle")}</span>
            </span>
            <span className={`unit-status-chip${hasValidKey ? " is-live" : ""}`}>
              <span className="unit-status-chip__dot" />
              {hasValidKey ? t("row.keyStatusReady") : t("row.keyStatusLocal")}
            </span>
          </div>
          <p className="unit-block__desc">{t("trigger.keySectionDesc")}</p>

          <div
            className={`key-slot${isEditingKey ? " is-editing" : ""}${keyError ? " is-error" : ""}`}
            onClick={() => {
              if (!isEditingKey) enterEditKey();
            }}
          >
            {isEditingKey ? (
              <input
                ref={keyInputRef}
                className="key-slot__input mono"
                maxLength={MAX_KEY_LEN}
                placeholder={t("row.fieldKeyPlaceholder")}
                value={keyEditDraft}
                disabled={disabled}
                aria-label={t("row.fieldKeyAria")}
                onCompositionStart={() => {
                  keyComposingRef.current = true;
                }}
                onCompositionEnd={() => {
                  keyComposingRef.current = false;
                }}
                onChange={(e) => {
                  setKeyEditDraft(e.target.value);
                  setKeyError(null);
                  setFormError(null);
                }}
                onKeyDown={handleKeyInputKeyDown}
                onBlur={() => {
                  commitKeyEdit();
                }}
              />
            ) : keyValue ? (
              <>
                <span
                  data-testid="key-pill"
                  className="key-pill mono"
                  tabIndex={disabled ? -1 : 0}
                  title={t("trigger.keyPillTooltip")}
                  onDoubleClick={(e) => {
                    e.stopPropagation();
                    enterEditKey();
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === "F2") {
                      e.preventDefault();
                      enterEditKey();
                    } else if (e.key === "Backspace" || e.key === "Delete") {
                      e.preventDefault();
                      handleClearKey();
                    }
                  }}
                >
                  <span>{keyValue}</span>
                  <button
                    type="button"
                    className="pill__x"
                    disabled={disabled}
                    aria-label={t("trigger.clearKeyAria")}
                    onMouseDown={(e) => e.stopPropagation()}
                    onClick={(e) => {
                      e.stopPropagation();
                      handleClearKey();
                    }}
                    onDoubleClick={(e) => e.stopPropagation()}
                  >
                    ×
                  </button>
                </span>
                <span className="key-slot__hint">{t("trigger.keySlotHint")}</span>
              </>
            ) : (
              <span className="key-slot__placeholder">{t("trigger.keyEmptyPrompt")}</span>
            )}
          </div>
          {keyError && (
            <div className="field-msg field-msg--err" role="alert">
              {keyError}
            </div>
          )}
        </section>

        {/* Unit 2: Voice Trigger Unit */}
        <section
          className={`unit-block${!hasValidKey && phrases.length > 0 ? " unit-block--warn" : ""}`}
        >
          <div className="unit-block__head">
            <span className="unit-block__title">
              <MicIcon size={13} />
              <span>{t("trigger.voiceSectionTitle")}</span>
            </span>
            <span className={`unit-status-chip${hasValidKey && phrases.length > 0 ? " is-live" : ""}`}>
              <span className="unit-status-chip__dot" />
              {hasValidKey && phrases.length > 0
                ? t("trigger.voiceActiveCount", { count: phrases.length })
                : t("trigger.voiceInactive")}
            </span>
          </div>

          {!hasValidKey && phrases.length > 0 && (
            <div className="trigger-notice-amber">{t("trigger.noKeyLocalNotice")}</div>
          )}

          <div>
            <div className="trigger-field-head">
              <span className="trigger-field-label">{t("trigger.phrasesLabel")}</span>
              <span className="trigger-field-counter mono">
                {phrases.length} / {MAX_PHRASES_COUNT}
              </span>
            </div>
            <TagInput
              ref={phrasesRef}
              fieldId="phrases"
              items={phrases}
              maxItems={MAX_PHRASES_COUNT}
              maxTermLen={MAX_TERM_LEN}
              variant="phrase"
              ariaLabel={t("row.fieldPhrasesAria")}
              emptyPlaceholder={t("trigger.phrasesEmptyPlaceholder")}
              addPlaceholder={t("trigger.pillAddPlaceholder")}
              trailing={phrasesTrailing}
              onTrailingChange={setPhrasesTrailing}
              onItemsChange={(next) => {
                setPhrases(next);
                setConflictPhraseIdx(null);
                setFormError(null);
              }}
              editingIndex={activeEditor.kind === "phrases" ? activeEditor.index : null}
              anyOtherEditing={activeEditor.kind !== "none" && activeEditor.kind !== "phrases"}
              onRequestEdit={(idx) => requestFieldEdit("phrases", idx)}
              onEndEdit={() => setActiveEditor({ kind: "none" })}
              conflictIndex={conflictPhraseIdx}
              idleHint={t("trigger.pillIdleHint")}
              disabled={disabled}
            />
          </div>

          <div>
            <div className="trigger-field-head">
              <label className="trigger-field-label" htmlFor={`start-input-${action.id}`}>
                {t("row.fieldStart")}
              </label>
              <span className="trigger-field-counter mono">
                {startValue.trim().length} / {MAX_START_LEN}
              </span>
            </div>
            <input
              id={`start-input-${action.id}`}
              className="trigger-text-input"
              maxLength={MAX_START_LEN}
              placeholder={t("row.fieldStartPlaceholder")}
              value={startValue}
              disabled={disabled}
              aria-label={t("row.fieldStartAria")}
              onChange={(e) => {
                setStartValue(e.target.value);
                setFormError(null);
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void handleSave();
                }
              }}
            />
          </div>

          <details className="rec-row__advanced" open={objectsExpanded}>
            <summary
              data-testid="trigger-advanced-summary"
              className="rec-row__advanced-summary"
              onClick={(e) => {
                e.preventDefault();
                setObjectsExpanded((v) => !v);
              }}
            >
              <span>{t("row.fieldObjectsToggle")}</span>
              <span className="trigger-field-counter mono">
                {objects.length} / {MAX_OBJECTS_COUNT}
              </span>
            </summary>
            <div className="rec-row__advanced-body">
              <p className="unit-block__desc" style={{ marginBottom: 6 }}>
                {t("trigger.objectsDesc")}
              </p>
              <TagInput
                ref={objectsRef}
                fieldId="objects"
                items={objects}
                maxItems={MAX_OBJECTS_COUNT}
                maxTermLen={MAX_TERM_LEN}
                variant="object"
                ariaLabel={t("row.fieldObjectsAria")}
                emptyPlaceholder={t("trigger.objectsEmptyPlaceholder")}
                addPlaceholder={t("trigger.pillAddPlaceholder")}
                trailing={objectsTrailing}
                onTrailingChange={setObjectsTrailing}
                onItemsChange={(next) => {
                  setObjects(next);
                  setFormError(null);
                }}
                editingIndex={activeEditor.kind === "objects" ? activeEditor.index : null}
                anyOtherEditing={activeEditor.kind !== "none" && activeEditor.kind !== "objects"}
                onRequestEdit={(idx) => requestFieldEdit("objects", idx)}
                onEndEdit={() => setActiveEditor({ kind: "none" })}
                disabled={disabled}
              />
            </div>
          </details>

          {matchExamples.length > 0 && (
            <div className="trigger-preview">
              <div className="trigger-preview__head">{t("trigger.previewTitle")}</div>
              <div className="trigger-preview__quotes">
                {matchExamples.map((q) => (
                  <span key={q} className="trigger-preview__quote">
                    {q}
                  </span>
                ))}
              </div>
              <div className="trigger-preview__tts">
                <PlayIcon size={10} />
                <span>
                  {startValue.trim()
                    ? t("trigger.previewSpeak", { text: startValue.trim() })
                    : t("trigger.previewSilent")}
                </span>
              </div>
            </div>
          )}
        </section>

        {formError && (
          <div data-testid="trigger-form-error" className="rec-row__form-error" role="alert">
            {formError}
          </div>
        )}
      </div>

      <div className="trigger-panel__foot">
        <button
          type="button"
          className="btn btn--ghost btn--sm"
          disabled={saving || (!isDirty && activeEditor.kind === "none")}
          onClick={() => resetDraftTo(syncedAction)}
        >
          {t("trigger.resetBtn")}
        </button>
        <button
          type="button"
          className="btn btn--primary btn--sm"
          disabled={saving || disabled || (!isDirty && activeEditor.kind === "none")}
          onClick={() => void handleSave()}
        >
          {t("common.save")}
        </button>
      </div>
    </aside>
  );
}
