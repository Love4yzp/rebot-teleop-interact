import type { TranslationKey } from "./i18n";
import type { ControllerMode } from "./types";

/** Single source of truth for per-mode visual and i18n properties. */
export const MODE_STYLE: Record<
  ControllerMode,
  {
    labelKey: TranslationKey;
    descriptionKey: TranslationKey;
    accent: string;
    pulse: boolean;
  }
> = {
  offline: {
    labelKey: "mode.offline.label",
    descriptionKey: "mode.offline.desc",
    accent: "var(--accent-return)",
    pulse: true,
  },
  standby: {
    labelKey: "mode.standby.label",
    descriptionKey: "mode.standby.desc",
    accent: "var(--accent-standby)",
    pulse: false,
  },
  follow: {
    labelKey: "mode.follow.label",
    descriptionKey: "mode.follow.desc",
    accent: "var(--accent-idle)",
    pulse: false,
  },
  record: {
    labelKey: "mode.record.label",
    descriptionKey: "mode.record.desc",
    accent: "var(--accent-rec)",
    pulse: true,
  },
  transition: {
    labelKey: "mode.transition.label",
    descriptionKey: "mode.transition.desc",
    accent: "var(--accent-trans)",
    pulse: true,
  },
  playback: {
    labelKey: "mode.playback.label",
    descriptionKey: "mode.playback.desc",
    accent: "var(--accent-play)",
    pulse: false,
  },
  return_to_follow: {
    labelKey: "mode.return_to_follow.label",
    descriptionKey: "mode.return_to_follow.desc",
    accent: "var(--accent-return)",
    pulse: true,
  },
  paused: {
    labelKey: "mode.paused.label",
    descriptionKey: "mode.paused.desc",
    accent: "var(--accent-paused)",
    pulse: true,
  },
  released: {
    labelKey: "mode.released.label",
    descriptionKey: "mode.released.desc",
    accent: "var(--accent-released)",
    pulse: false,
  },
};
