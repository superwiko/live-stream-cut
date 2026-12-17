import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { enUS } from "./en-US";
import { zhCN, type I18nKey } from "./zh-CN";

export type { I18nKey };
export type UiLanguageSetting = "auto" | "zh-CN" | "en-US";
export type ResolvedLocale = "zh-CN" | "en-US";
export type I18nVars = Record<string, string | number>;

const UI_LANGUAGE_STORAGE_KEY = "livecut.uiLanguage";

export function isValidUiLanguageSetting(value: unknown): value is UiLanguageSetting {
  return value === "auto" || value === "zh-CN" || value === "en-US";
}

export function resolveLocale(setting: UiLanguageSetting): ResolvedLocale {
  if (setting === "zh-CN") return "zh-CN";
  if (setting === "en-US") return "en-US";
  const lang =
    typeof navigator !== "undefined" ? navigator.language || navigator.languages?.[0] || "" : "";
  return /^zh\b/i.test(lang) ? "zh-CN" : "en-US";
}

function readStoredLanguageSetting(): UiLanguageSetting {
  if (typeof window === "undefined") return "auto";
  try {
    const raw = window.localStorage.getItem(UI_LANGUAGE_STORAGE_KEY);
    if (isValidUiLanguageSetting(raw)) {
      return raw;
    }
  } catch {
    // ignore storage errors
  }
  return "auto";
}

function writeStoredLanguageSetting(setting: UiLanguageSetting): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, setting);
  } catch {
    // ignore storage errors
  }
}

function syncDocumentLang(locale: ResolvedLocale): void {
  if (typeof document !== "undefined") {
    document.documentElement.lang = locale;
  }
}

function interpolate(template: string, vars?: I18nVars): string {
  if (!vars) return template;
  return template.replace(/\{(\w+)\}/g, (match, name: string) =>
    Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : match
  );
}

let activeSetting: UiLanguageSetting = readStoredLanguageSetting();
let activeLocale: ResolvedLocale = resolveLocale(activeSetting);
syncDocumentLang(activeLocale);

export function getActiveLocale(): ResolvedLocale {
  return activeLocale;
}

export function translate(
  key: I18nKey,
  vars?: I18nVars,
  localeOverride?: ResolvedLocale
): string {
  const locale = localeOverride ?? activeLocale;
  const dict = locale === "en-US" ? enUS : zhCN;
  const template = dict[key] ?? zhCN[key];
  return interpolate(template, vars);
}

export interface I18nContextValue {
  t: (key: I18nKey, vars?: I18nVars) => string;
  locale: ResolvedLocale;
  languageSetting: UiLanguageSetting;
  setLanguageSetting: (next: UiLanguageSetting) => void;
  syncFromServerLanguage: (next: UiLanguageSetting) => void;
}

const I18nContext = createContext<I18nContextValue | null>(null);

export function I18nProvider({ children }: { children: ReactNode }) {
  const [languageSetting, setLanguageSettingState] = useState<UiLanguageSetting>(() => {
    const initial = readStoredLanguageSetting();
    activeSetting = initial;
    activeLocale = resolveLocale(initial);
    syncDocumentLang(activeLocale);
    return initial;
  });
  const [locale, setLocaleState] = useState<ResolvedLocale>(() => resolveLocale(languageSetting));
  const userChangedRef = useRef(false);

  const applySetting = useCallback((next: UiLanguageSetting) => {
    const resolved = resolveLocale(next);
    activeSetting = next;
    activeLocale = resolved;
    writeStoredLanguageSetting(next);
    syncDocumentLang(resolved);
    if (typeof window !== "undefined") {
      window.livecutDesktop?.setLanguage(next);
    }
    setLanguageSettingState(next);
    setLocaleState(resolved);
  }, []);

  const setLanguageSetting = useCallback(
    (next: UiLanguageSetting) => {
      if (!isValidUiLanguageSetting(next)) return;
      userChangedRef.current = true;
      applySetting(next);
    },
    [applySetting]
  );

  const syncFromServerLanguage = useCallback(
    (next: UiLanguageSetting) => {
      if (!isValidUiLanguageSetting(next) || userChangedRef.current) return;
      applySetting(next);
    },
    [applySetting]
  );

  // Sync initial language setting to Electron bridge & HTML lang attribute on mount.
  useEffect(() => {
    syncDocumentLang(locale);
    window.livecutDesktop?.setLanguage(languageSetting);
  }, [languageSetting, locale]);

  // React to OS/browser language changes when in "auto" mode.
  useEffect(() => {
    if (languageSetting !== "auto") return;
    const handleLanguageChange = () => {
      const nextLocale = resolveLocale("auto");
      activeLocale = nextLocale;
      syncDocumentLang(nextLocale);
      setLocaleState(nextLocale);
    };
    window.addEventListener("languagechange", handleLanguageChange);
    return () => window.removeEventListener("languagechange", handleLanguageChange);
  }, [languageSetting]);

  const t = useCallback(
    (key: I18nKey, vars?: I18nVars) => translate(key, vars, locale),
    [locale]
  );

  const value = useMemo<I18nContextValue>(
    () => ({
      t,
      locale,
      languageSetting,
      setLanguageSetting,
      syncFromServerLanguage,
    }),
    [t, locale, languageSetting, setLanguageSetting, syncFromServerLanguage]
  );

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n(): I18nContextValue {
  const ctx = useContext(I18nContext);
  if (!ctx) {
    throw new Error("useI18n must be used within an I18nProvider");
  }
  return ctx;
}
