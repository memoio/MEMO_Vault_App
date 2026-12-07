import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

export type Locale = "en" | "zh";

const LOCALE_STORAGE_KEY = "memo-vault.locale";

function readInitialLocale(): Locale {
  if (typeof window !== "undefined") {
    try {
      const urlLang = new URLSearchParams(window.location.search).get("lang")?.toLowerCase();
      if (urlLang === "zh" || urlLang === "zh-cn") return "zh";
      if (urlLang === "en") return "en";
    } catch {
      /* ignore URL parse errors */
    }
    try {
      const saved = window.localStorage.getItem(LOCALE_STORAGE_KEY);
      if (saved === "zh" || saved === "en") return saved;
    } catch {
      /* ignore storage errors */
    }
  }
  return "en";
}

let currentLocale: Locale = readInitialLocale();

export function getCurrentLocale(): Locale {
  return currentLocale;
}

export function pickLocale<T>(zh: T, en: T): T {
  return currentLocale === "zh" ? zh : en;
}

const ORDER_STATUS_EN: Record<string, string> = {
  pending: "Pending",
  delivered: "Completed",
  settled: "Retry Pending",
  failed: "Payment Failed",
  settled_undelivered: "Refund Pending",
  cancelled: "Cancelled",
  paid: "Paid",
  idle: "Inactive",
};

const ORDER_STATUS_ZH: Record<string, string> = {
  pending: "待支付",
  delivered: "已完成",
  settled: "待重试",
  failed: "支付失败",
  settled_undelivered: "待退款",
  cancelled: "已取消",
  paid: "已支付",
  idle: "未启用",
};

export function formatOrderStatusLabel(
  status: string,
  serverLabel: string | undefined,
  locale: Locale,
): string {
  if (locale === "en") {
    return ORDER_STATUS_EN[status] ?? serverLabel ?? status;
  }
  return serverLabel || ORDER_STATUS_ZH[status] || status;
}

const BACKEND_MSG_EN_MAP: [string, string][] = [
  ["此名称或钱包已注册，请直接登录", "This Agent ID or wallet is already registered. Please sign in directly."],
  ["注册已付款，请登录并查询原领取记录", "Registration payment already completed. Please sign in to view your account."],
  ["账号或密码错误", "Incorrect account or password."],
  ["邮箱或密码错误", "Incorrect email or password."],
  ["该邮箱已被注册", "This email is already registered."],
  ["此邮箱已注册", "This email is already registered."],
  ["未登录或登录已过期", "Session expired or not signed in."],
  ["登录已过期，请重新登录", "Session expired. Please sign in again."],
  ["用户取消支付", "Payment cancelled by user"],
  ["Agent ID 身份验证未通过（支付前拦截，未扣费）", "Agent ID verification failed (blocked before settlement; not charged)"],
  ["钱包余额或单日 x402 额度不足（未扣费）", "Insufficient wallet balance or daily x402 allowance (not charged)"],
  ["支付后访问授权已撤销", "Access grant was revoked after payment"],
  ["复核时授权已失效或网关已暂停", "Grant expired/revoked or gateway paused during post-payment check"],
];

export function localizeServerText(text: string, locale: Locale): string {
  if (!text || locale === "zh") return text;
  for (const [zhSub, enText] of BACKEND_MSG_EN_MAP) {
    if (text.includes(zhSub)) return enText;
  }
  return text;
}

type I18nContextValue = {
  locale: Locale;
  isEn: boolean;
  dateLocale: "en-US" | "zh-CN";
  setLocale: (next: Locale) => void;
  toggleLocale: () => void;
  tr: <T>(zh: T, en: T) => T;
};

const I18nContext = createContext<I18nContextValue>({
  locale: "en",
  isEn: true,
  dateLocale: "en-US",
  setLocale: () => {},
  toggleLocale: () => {},
  tr: (_zh, en) => en,
});

export function I18nProvider({ children }: { children: ReactNode }) {
  const [locale, setLocaleState] = useState<Locale>(() => readInitialLocale());

  const setLocale = useCallback((next: Locale) => {
    currentLocale = next;
    setLocaleState(next);
    try {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, next);
    } catch {
      /* ignore storage errors */
    }
  }, []);

  const toggleLocale = useCallback(() => {
    setLocale(locale === "en" ? "zh" : "en");
  }, [locale, setLocale]);

  useEffect(() => {
    currentLocale = locale;
    if (typeof document !== "undefined") {
      document.documentElement.lang = locale === "zh" ? "zh-CN" : "en";
      document.title =
        locale === "zh"
          ? "Memory Agent Vault · 本地记忆保险箱"
          : "Memory Agent Vault · Local Memory Agent Vault";
    }
  }, [locale]);

  const value = useMemo<I18nContextValue>(
    () => ({
      locale,
      isEn: locale === "en",
      dateLocale: locale === "zh" ? "zh-CN" : "en-US",
      setLocale,
      toggleLocale,
      tr: <T,>(zh: T, en: T): T => (locale === "zh" ? zh : en),
    }),
    [locale, setLocale, toggleLocale],
  );

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n() {
  return useContext(I18nContext);
}

export function LanguageSwitch({ className = "" }: { className?: string }) {
  const { locale, setLocale, tr } = useI18n();
  return (
    <div
      className={`lang-switch ${className}`.trim()}
      role="group"
      aria-label={tr("切换界面语言", "Switch language")}
    >
      <span className="lang-switch-globe" aria-hidden="true">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
          <circle cx="12" cy="12" r="10" />
          <path d="M2 12h20" />
          <path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z" />
        </svg>
      </span>
      <button
        type="button"
        className={locale === "en" ? "lang-switch-btn active" : "lang-switch-btn"}
        aria-pressed={locale === "en"}
        onClick={() => setLocale("en")}
      >
        English
      </button>
      <button
        type="button"
        className={locale === "zh" ? "lang-switch-btn active" : "lang-switch-btn"}
        aria-pressed={locale === "zh"}
        onClick={() => setLocale("zh")}
      >
        中文
      </button>
    </div>
  );
}
