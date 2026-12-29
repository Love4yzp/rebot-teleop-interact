import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import { useI18n } from "../i18n";
import type { ActionMeta, PlayMode, SettingsState } from "../types";
import { LoopIcon, PlayIcon, XIcon } from "./Icons";
import { fmtDur, RecordingRow } from "./RecordingRow";
import { useToast } from "./Toaster";

type Sort = "recent" | "name" | "duration";

interface Props {
  actions: ActionMeta[];
  settings: SettingsState;
  selectedIds: string[];
  playDisabled: boolean;
  onToggleSelect: (id: string) => void;
  onClearSelection: () => void;
  onClose: () => void;
  onChange: () => void;
  onToggleAutoPlay: (id: string) => void;
  onInspectAction?: (action: ActionMeta, focusKey?: boolean) => void;
}

export function ActionPicker({
  actions,
  settings,
  selectedIds,
  playDisabled,
  onToggleSelect,
  onClearSelection,
  onClose,
  onChange,
  onToggleAutoPlay,
  onInspectAction,
}: Props) {
  const { t } = useI18n();
  const toast = useToast();
  const [q, setQ] = useState("");
  const [sort, setSort] = useState<Sort>("recent");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const visible = useMemo(() => {
    let xs = actions.slice();
    const ql = q.trim().toLowerCase();
    if (ql) xs = xs.filter((r) => r.name.toLowerCase().includes(ql));
    xs.sort((a, b) => {
      if (sort === "name") return a.name.localeCompare(b.name);
      if (sort === "duration") return b.duration_s - a.duration_s;
      return (b.created_at || "").localeCompare(a.created_at || "");
    });
    return xs;
  }, [actions, q, sort]);

  const selectedActions = useMemo(
    () =>
      selectedIds
        .map((id) => actions.find((a) => a.id === id))
        .filter((a): a is ActionMeta => a != null),
    [selectedIds, actions],
  );
  const totalDur = selectedActions.reduce((s, a) => s + a.duration_s, 0);

  async function handlePlayQueue(mode: PlayMode) {
    if (selectedActions.length === 0 || playDisabled || busy) return;
    setBusy(true);
    try {
      await api.playQueue(
        selectedActions.map((a) => a.id),
        mode,
      );
      toast.push(
        "ok",
        t("lib.queueStarted", {
          count: selectedActions.length,
          loopTag: mode === "loop" ? t("banner.loopTag") : "",
        }),
      );
      onClose();
    } catch (e) {
      toast.push(
        "err",
        t("lib.queueFailed", { err: e instanceof Error ? e.message : String(e) }),
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="picker-overlay" onClick={onClose} role="presentation">
      <div
        className="picker"
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label={t("picker.ariaLabel")}
      >
        <div className="picker__header">
          <span className="picker__title">{t("picker.title", { count: actions.length })}</span>
          <button
            type="button"
            className="picker__close"
            onClick={onClose}
            aria-label={t("common.close")}
          >
            <XIcon size={15} />
          </button>
        </div>

        <div className="picker__toolbar">
          <input
            className="picker__search"
            placeholder={t("picker.searchPlaceholder")}
            value={q}
            onChange={(e) => setQ(e.target.value)}
            autoFocus
          />
          <div className="picker__sort">
            {(["recent", "name", "duration"] as Sort[]).map((s) => (
              <button
                key={s}
                type="button"
                className={`picker__sort-btn${sort === s ? " is-active" : ""}`}
                onClick={() => setSort(s)}
              >
                {s === "recent"
                  ? t("picker.sortRecent")
                  : s === "name"
                    ? t("picker.sortName")
                    : t("picker.sortDuration")}
              </button>
            ))}
          </div>
        </div>

        {selectedActions.length > 0 && (
          <div data-testid="queue-bar" className="queue-bar queue-bar--picker">
            <div className="queue-bar__chips">
              {selectedActions.map((a, i) => (
                <span key={a.id} className="queue-chip-wrap">
                  <span className="queue-chip">
                    <b>{i + 1}</b>
                    <span>{a.name}</span>
                  </span>
                  {i < selectedActions.length - 1 && (
                    <span className="queue-chip__arrow">→</span>
                  )}
                </span>
              ))}
              <span className="queue-bar__dur">
                {t("lib.totalDur", { dur: fmtDur(totalDur) })}
              </span>
            </div>
            <div className="queue-bar__actions">
              <button
                type="button"
                className="rec-row__btn rec-row__btn--ghost"
                onClick={onClearSelection}
              >
                {t("lib.clearSelection")}
              </button>
              <button
                type="button"
                className="rec-row__btn rec-row__btn--loop"
                disabled={playDisabled || busy}
                onClick={() => void handlePlayQueue("loop")}
              >
                <LoopIcon size={12} />
                <span>{t("lib.loopQueue")}</span>
              </button>
              <button
                type="button"
                className="rec-row__btn rec-row__btn--play"
                disabled={playDisabled || busy}
                onClick={() => void handlePlayQueue("once")}
              >
                <PlayIcon size={11} />
                <span>{t("lib.playQueue")}</span>
              </button>
            </div>
          </div>
        )}

        <div className="picker__list">
          {visible.length === 0 ? (
            <div className="picker__empty">
              {q.trim() ? t("lib.noMatch", { query: q }) : t("picker.empty")}
            </div>
          ) : (
            visible.map((a) => {
              const idx = selectedIds.indexOf(a.id);
              return (
                <RecordingRow
                  key={a.id}
                  action={a}
                  variant="picker"
                  playDisabled={playDisabled}
                  showDelete
                  selectable
                  selected={idx >= 0}
                  queueOrder={idx >= 0 ? idx + 1 : undefined}
                  onToggleSelect={onToggleSelect}
                  isAutoPlay={settings.auto_play_action_ids.includes(a.id)}
                  onToggleAutoPlay={onToggleAutoPlay}
                  onInspect={onInspectAction}
                  onChange={onChange}
                  onPlayed={onClose}
                />
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}
