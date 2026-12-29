import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import type { ReactNode } from "react";
import { zh, type Messages, type TranslationKey } from "./locales/zh";
import { en } from "./locales/en";

export type Lang = "zh" | "en";
export type { TranslationKey, Messages };

export const LANG_STORAGE_KEY = "rebot_lang";

export const DICTIONARIES: Record<Lang, Messages> = { zh, en };

function readInitialLang(): Lang {
  try {
    const stored = window.localStorage.getItem(LANG_STORAGE_KEY);
    if (stored === "en" || stored === "zh") return stored;
  } catch {
    /* ignore storage failures */
  }
  return "zh";
}

let activeLang: Lang = typeof window !== "undefined" ? readInitialLang() : "zh";

export function getCurrentLang(): Lang {
  return activeLang;
}

export type TranslateVars = Record<string, string | number>;

export function translate(
  key: TranslationKey,
  vars?: TranslateVars,
  lang: Lang = activeLang,
): string {
  const dict = DICTIONARIES[lang] ?? DICTIONARIES.zh;
  const template = dict[key];
  if (!vars) return template;
  return template.replace(/\{(\w+)\}/g, (_, name: string) =>
    name in vars ? String(vars[name]) : `{${name}}`,
  );
}

/**
 * Translate known backend hardware_status_hint strings when UI is in English.
 * Preserves exact backend strings in Chinese and falls back cleanly for custom hints.
 */
const HINT_KEY_BY_ZH: Record<string, TranslationKey> = {
  "硬件串口已让出给外部程序": "workspace.hintReleased",
  "等待从臂上线（请检查从臂 24V 电源与 USB 连接）": "workspace.hintOffline",
  "从臂已回零卸力（点任意动作将自动重新使能并平滑起步）": "workspace.hintTorqueOff",
  "主臂未连接（可直接执行动作回放与回零；插上主臂后自动解锁遥操与录制）":
    "workspace.hintNoMaster",
};

export function localizeHardwareHint(
  hint: string | null | undefined,
  lang: Lang,
): string | null {
  if (!hint) return null;
  if (lang === "zh") return hint;
  const mappedKey = HINT_KEY_BY_ZH[hint];
  return mappedKey ? translate(mappedKey, undefined, lang) : hint;
}

export type TranslateFn = (key: TranslationKey, vars?: TranslateVars) => string;

interface I18nContextValue {
  lang: Lang;
  setLang: (next: Lang) => void;
  toggleLang: () => void;
  t: TranslateFn;
}

const I18nCtx = createContext<I18nContextValue>({
  lang: "zh",
  setLang: () => {},
  toggleLang: () => {},
  t: (key, vars) => translate(key, vars, "zh"),
});

export function I18nProvider({ children }: { children: ReactNode }) {
  const [lang, setLangState] = useState<Lang>(readInitialLang);

  const setLang = useCallback((next: Lang) => {
    activeLang = next;
    setLangState(next);
    try {
      window.localStorage.setItem(LANG_STORAGE_KEY, next);
    } catch {
      /* ignore */
    }
  }, []);

  const toggleLang = useCallback(() => {
    setLang(activeLang === "zh" ? "en" : "zh");
  }, [setLang]);

  useEffect(() => {
    activeLang = lang;
    document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
    document.title = translate("doc.title", undefined, lang);
  }, [lang]);

  const t = useCallback<TranslateFn>(
    (key, vars) => translate(key, vars, lang),
    [lang],
  );

  const value = useMemo(
    () => ({ lang, setLang, toggleLang, t }),
    [lang, setLang, toggleLang, t],
  );

  return <I18nCtx.Provider value={value}>{children}</I18nCtx.Provider>;
}

export function useI18n(): I18nContextValue {
  return useContext(I18nCtx);
}

export function LangToggle({ className = "" }: { className?: string }) {
  const { lang, setLang, t } = useI18n();
  return (
    <div
      className={`lang-toggle${className ? ` ${className}` : ""}`}
      role="group"
      aria-label={t("lang.switchAria")}
    >
      <button
        type="button"
        className={`lang-toggle__btn${lang === "zh" ? " is-active" : ""}`}
        aria-pressed={lang === "zh"}
        onClick={() => setLang("zh")}
      >
        {t("lang.zh")}
      </button>
      <span className="lang-toggle__sep" aria-hidden="true">
        /
      </span>
      <button
        type="button"
        className={`lang-toggle__btn${lang === "en" ? " is-active" : ""}`}
        aria-pressed={lang === "en"}
        onClick={() => setLang("en")}
      >
        {t("lang.en")}
      </button>
    </div>
  );
}
