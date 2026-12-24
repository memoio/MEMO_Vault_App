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
  ["项目不存在", "Project not found."],
  ["会话不存在", "Session not found."],
  ["消息不存在", "Message not found."],
  ["当前会话正在生成，请等待完成后再删除", "The current session is generating; wait for it to complete before deleting."],
  ["当前会话正在生成", "The current session is still generating. Please wait."],
  ["会话名称须为 1 到 100 个字符且不能换行", "Session title must be 1–100 characters and cannot contain line breaks."],
  ["消息为空或超过长度限制", "Message is empty or exceeds the length limit."],
  ["单轮提问最多支持附带 4 张图片。", "A single message can include at most 4 images."],
  ["图片附件格式无效。", "Invalid image attachment format."],
  ["所选材料与问题超出当前模型上下文上限，请删减部分条目后重试。", "Selected materials and question exceed the current model context limit. Remove some items and try again."],
  ["服务重启导致请求中断，请重试。", "The service restarted and interrupted this request. Please retry."],
  ["服务关闭导致请求中断，请重试。", "The service shut down and interrupted this request. Please retry."],
  ["已停止生成。", "Generation stopped."],
  ["项目记忆检索失败，请重试。", "Project memory retrieval failed. Please retry."],
  ["未知模型或 Agent", "Unknown model or Agent."],
];

export function localizeServerText(text: string, locale: Locale): string {
  if (!text || locale === "zh") return text;
  for (const [zhSub, enText] of BACKEND_MSG_EN_MAP) {
    if (text.includes(zhSub)) return enText;
  }
  return text;
}

type CaptureScopePart =
  | { kind: "headings"; count: number }
  | { kind: "paragraphs"; count: number }
  | { kind: "lists"; count: number; items: number }
  | { kind: "tables"; count: number; rows: number }
  | { kind: "cards"; count: number }
  | { kind: "images"; count: number }
  | { kind: "codeBlocks"; count: number }
  | { kind: "quotes"; count: number }
  | { kind: "rawFallback" };

function parseCaptureScopePart(part: string): CaptureScopePart | null {
  const value = part.trim();
  if (value === "未能识别结构，已保留页面原文" || value === "Structure not recognized; kept raw page text") {
    return { kind: "rawFallback" };
  }
  let match = /^(\d+) 个标题$/.exec(value) ?? /^(\d+) headings?$/.exec(value);
  if (match) return { kind: "headings", count: Number(match[1]) };
  match = /^(\d+) 段落$/.exec(value) ?? /^(\d+) paragraphs?$/.exec(value);
  if (match) return { kind: "paragraphs", count: Number(match[1]) };
  match = /^(\d+) 个列表（(\d+) 项）$/.exec(value) ?? /^(\d+) lists? \((\d+) items?\)$/.exec(value);
  if (match) return { kind: "lists", count: Number(match[1]), items: Number(match[2]) };
  match = /^(\d+) 个表格（(\d+) 行）$/.exec(value) ?? /^(\d+) tables? \((\d+) rows?\)$/.exec(value);
  if (match) return { kind: "tables", count: Number(match[1]), rows: Number(match[2]) };
  match = /^(\d+) 张卡片$/.exec(value) ?? /^(\d+) cards?$/.exec(value);
  if (match) return { kind: "cards", count: Number(match[1]) };
  match = /^(\d+) 张图片$/.exec(value) ?? /^(\d+) images?$/.exec(value);
  if (match) return { kind: "images", count: Number(match[1]) };
  match = /^(\d+) 个代码块$/.exec(value) ?? /^(\d+) code blocks?$/.exec(value);
  if (match) return { kind: "codeBlocks", count: Number(match[1]) };
  match = /^(\d+) 段引用$/.exec(value) ?? /^(\d+) quotes?$/.exec(value);
  if (match) return { kind: "quotes", count: Number(match[1]) };
  return null;
}

function formatCountEn(count: number, singular: string, plural = `${singular}s`): string {
  return `${count} ${count === 1 ? singular : plural}`;
}

function renderCaptureScopePart(part: CaptureScopePart, locale: Locale): string {
  if (locale === "zh") {
    switch (part.kind) {
      case "headings":
        return `${part.count} 个标题`;
      case "paragraphs":
        return `${part.count} 段落`;
      case "lists":
        return `${part.count} 个列表（${part.items} 项）`;
      case "tables":
        return `${part.count} 个表格（${part.rows} 行）`;
      case "cards":
        return `${part.count} 张卡片`;
      case "images":
        return `${part.count} 张图片`;
      case "codeBlocks":
        return `${part.count} 个代码块`;
      case "quotes":
        return `${part.count} 段引用`;
      case "rawFallback":
        return "未能识别结构，已保留页面原文";
    }
  }
  switch (part.kind) {
    case "headings":
      return formatCountEn(part.count, "heading");
    case "paragraphs":
      return formatCountEn(part.count, "paragraph");
    case "lists":
      return `${formatCountEn(part.count, "list")} (${formatCountEn(part.items, "item")})`;
    case "tables":
      return `${formatCountEn(part.count, "table")} (${formatCountEn(part.rows, "row")})`;
    case "cards":
      return formatCountEn(part.count, "card");
    case "images":
      return formatCountEn(part.count, "image");
    case "codeBlocks":
      return formatCountEn(part.count, "code block");
    case "quotes":
      return formatCountEn(part.count, "quote");
    case "rawFallback":
      return "Structure not recognized; kept raw page text";
  }
}

const CAPTURE_SCOPE_MESSAGES: ReadonlyArray<readonly [string, string]> = [
  ["页面已关闭或已切换，请重新采集", "The page was closed or switched. Please capture again."],
  ["浏览器内部页面、扩展商店、PDF 或本地文件无法采集", "Internal browser pages, the extension store, PDFs, and local files cannot be captured."],
  ["当前页面没有可读取的正文内容", "This page has no readable body content."],
  ["采集失败", "Capture failed"],
  ["未读取到对话消息", "No conversation messages were read"],
  ["未读取到消息", "No messages were read"],
  ["用户已停止", "Stopped by user"],
  ["页面或会话已切换", "Page or conversation switched"],
  ["达到采集时间或滚动次数上限", "Reached the capture time or scroll step limit"],
  ["部分消息缺少稳定标识，无法安全合并滚动结果", "Some messages lack stable identifiers and cannot be safely merged across scrolls"],
  ["部分正文未加载或回复仍在生成", "Some content is not loaded or the reply is still generating"],
  ["页面读取中断", "Page reading was interrupted"],
  ["已停止，尚未读取到对话消息", "Stopped before any conversation messages were read"],
  ["等待消息加载超时，请确认当前页面有对话后重试", "Timed out waiting for messages to load. Confirm the current page has a conversation and try again."],
  ["采集已停止或会话已切换", "Capture stopped or the conversation switched"],
  ["向上滚动被页面位置限制，已保留当前可及范围消息", "Upward scrolling was limited by the page position; messages within the current reach were kept"],
  ["向下滚动被页面位置限制，已保留已读取消息", "Downward scrolling was limited by the page position; the messages already read were kept"],
];

const CAPTURE_SCOPE_MESSAGE_EN = new Map(CAPTURE_SCOPE_MESSAGES.map(([zh, en]) => [zh, en]));
const CAPTURE_SCOPE_MESSAGE_REVERSE = new Map(CAPTURE_SCOPE_MESSAGES.map(([zh, en]) => [en, zh]));

function localizeCaptureScopeReason(reason: string, locale: Locale): string {
  if (!reason) return reason;
  if (locale === "en") return CAPTURE_SCOPE_MESSAGE_EN.get(reason) ?? reason;
  return CAPTURE_SCOPE_MESSAGE_REVERSE.get(reason) ?? reason;
}

export function localizeCaptureScope(scope: string, locale: Locale): string {
  if (!scope) return scope;

  let match = /^本次读取 (\d+) 条已渲染消息，不保证包含完整历史$/.exec(scope);
  if (match) {
    const count = Number(match[1]);
    return locale === "zh"
      ? `本次读取 ${count} 条已渲染消息，不保证包含完整历史`
      : `Read ${formatCountEn(count, "rendered message")}; full history is not guaranteed`;
  }
  match = /^Read (\d+) rendered messages?; full history is not guaranteed$/.exec(scope);
  if (match) {
    const count = Number(match[1]);
    return locale === "zh"
      ? `本次读取 ${count} 条已渲染消息，不保证包含完整历史`
      : `Read ${formatCountEn(count, "rendered message")}; full history is not guaranteed`;
  }

  match = /^已自动遍历当前可加载范围，共 (\d+) 条；不保证完整服务器历史$/.exec(scope);
  if (match) {
    const count = Number(match[1]);
    return locale === "zh"
      ? `已自动遍历当前可加载范围，共 ${count} 条；不保证完整服务器历史`
      : `Auto-traversed loaded range (${formatCountEn(count, "message")}); full server history is not guaranteed`;
  }
  match = /^Auto-traversed loaded range \((\d+) messages?\); full server history is not guaranteed$/.exec(scope);
  if (match) {
    const count = Number(match[1]);
    return locale === "zh"
      ? `已自动遍历当前可加载范围，共 ${count} 条；不保证完整服务器历史`
      : `Auto-traversed loaded range (${formatCountEn(count, "message")}); full server history is not guaranteed`;
  }

  match = /^部分采集 (\d+) 条：(.*)$/s.exec(scope);
  if (match) {
    const count = Number(match[1]);
    const reason = localizeCaptureScopeReason(match[2].trim(), locale);
    return locale === "zh"
      ? `部分采集 ${count} 条：${reason}`
      : `Partially captured ${formatCountEn(count, "message")}: ${reason}`;
  }
  match = /^Partially captured (\d+) messages?: (.*)$/s.exec(scope);
  if (match) {
    const count = Number(match[1]);
    const reason = localizeCaptureScopeReason(match[2].trim(), locale);
    return locale === "zh"
      ? `部分采集 ${count} 条：${reason}`
      : `Partially captured ${formatCountEn(count, "message")}: ${reason}`;
  }

  let mode: "page" | "selection" | null = null;
  let body = "";
  if (scope.startsWith("当前页已加载内容：")) {
    mode = "page";
    body = scope.slice("当前页已加载内容：".length);
  } else if (scope.startsWith("Loaded on current page: ")) {
    mode = "page";
    body = scope.slice("Loaded on current page: ".length);
  } else if (scope.startsWith("用户选区：")) {
    mode = "selection";
    body = scope.slice("用户选区：".length);
  } else if (scope.startsWith("User selection: ")) {
    mode = "selection";
    body = scope.slice("User selection: ".length);
  } else {
    return scope;
  }

  let hasTail = false;
  const zhTail = "；不包含未加载的分页或滚动内容，加载更多后可重新采集";
  const enTail = "; unloaded pagination or scrolled content is excluded — load more and recapture";
  if (body.endsWith(zhTail)) {
    hasTail = true;
    body = body.slice(0, -zhTail.length);
  } else if (body.endsWith(enTail)) {
    hasTail = true;
    body = body.slice(0, -enTail.length);
  }

  let truncated = false;
  const zhTruncated = "；内容过多已截断";
  const enTruncated = "; truncated due to length";
  if (body.endsWith(zhTruncated)) {
    truncated = true;
    body = body.slice(0, -zhTruncated.length);
  } else if (body.endsWith(enTruncated)) {
    truncated = true;
    body = body.slice(0, -enTruncated.length);
  }

  let parts: CaptureScopePart[];
  const rawBody = parseCaptureScopePart(body);
  if (rawBody) {
    parts = [rawBody];
  } else {
    const parsed = body.split(" · ").map((piece) => parseCaptureScopePart(piece));
    if (!parsed.length || parsed.some((piece) => !piece)) return scope;
    parts = parsed as CaptureScopePart[];
  }

  const head =
    locale === "zh"
      ? mode === "selection"
        ? "用户选区"
        : "当前页已加载内容"
      : mode === "selection"
        ? "User selection"
        : "Loaded on current page";
  const separator = locale === "zh" ? "：" : ": ";
  const renderedBody = parts.map((part) => renderCaptureScopePart(part, locale)).join(" · ");
  const renderedTruncated = truncated
    ? locale === "zh"
      ? "；内容过多已截断"
      : "; truncated due to length"
    : "";
  const renderedTail = hasTail
    ? locale === "zh"
      ? "；不包含未加载的分页或滚动内容，加载更多后可重新采集"
      : "; unloaded pagination or scrolled content is excluded — load more and recapture"
    : "";
  return `${head}${separator}${renderedBody}${renderedTruncated}${renderedTail}`;
}

export function localizeProjectLabel(label: string, locale: Locale): string {
  if (!label) return label;
  return label.replace(
    /^(\/?)(个人空间|Personal Space|Personal Vault)(?=\s*\/|$)/,
    locale === "zh" ? "$1个人空间" : "$1Personal Space",
  );
}

export function localizeKnownTemplateText(text: string | undefined, locale: Locale): string {
  if (text === undefined) return "";
  const promptZh = "总结这个网页的核心观点。";
  const promptEn = "Summarize the key ideas on this web page.";
  const memoryZh = "你有哪些关于我的项目记忆？";
  const memoryEn = "What project memories do you have about me?";
  const newChatZh = "新对话";
  const newChatEn = "New Chat";

  if (locale === "zh") {
    if (text === promptEn) return promptZh;
    if (text === memoryEn) return memoryZh;
    if (text === newChatEn) return newChatZh;
    return text;
  }

  if (text === promptZh) return promptEn;
  if (text === memoryZh) return memoryEn;
  if (text === newChatZh) return newChatEn;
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
          ? "Memo Agent Vault · 本地记忆保险箱"
          : "Memo Agent Vault · Local Memo Agent Vault";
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
