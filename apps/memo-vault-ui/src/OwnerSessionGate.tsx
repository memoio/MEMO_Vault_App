import {
  createContext,
  useContext,
  useEffect,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
import { LanguageSwitch, localizeServerText, useI18n, type Locale } from "./i18n";
import { ownerFetch, setOwnerCsrf } from "./ownerSession";

export type AuthUser = {
  id: string;
  email: string;
  display_name: string;
};

type AuthContextValue = {
  user: AuthUser | null;
  logout: () => Promise<void>;
};

const AuthSessionContext = createContext<AuthContextValue>({
  user: null,
  logout: async () => { },
});

export function useAuthSession() {
  return useContext(AuthSessionContext);
}

function extractErrorMessage(payload: unknown, fallback: string, locale: Locale): string {
  if (!payload || typeof payload !== "object") return fallback;
  const detail = (payload as { detail?: unknown }).detail;
  if (typeof detail === "string" && detail.trim()) return localizeServerText(detail, locale);
  if (detail && typeof detail === "object") {
    const message = (detail as { message?: unknown }).message;
    if (typeof message === "string" && message.trim()) return localizeServerText(message, locale);
  }
  if (Array.isArray(detail) && detail.length > 0) {
    const first = detail[0] as { msg?: unknown };
    if (typeof first?.msg === "string") return localizeServerText(first.msg, locale);
  }
  return fallback;
}

const AGENT_CLAIM_PROMPT =
  "Use my signed-in Binance Agentic Wallet to claim MEMO Agent Vault. Follow https://access.memolabs.net/step5-agent.md to call the MEMO API. Return my existing ID if already claimed. For a first claim, wait for my confirmation before each required USDT approval and registration payment. Verify the receipt and return my MEMO Agent ID, wallet address, and transaction hash.";

function normalizeAgentIdSuffix(raw: string): string {
  const trimmed = raw.trim().toLowerCase();
  if (!trimmed) return "";
  return trimmed.endsWith(".ai") ? trimmed : `${trimmed}.ai`;
}

export default function OwnerSessionGate({ children }: { children: ReactNode }) {
  const { locale, tr } = useI18n();
  const [ready, setReady] = useState(false);
  const [checking, setChecking] = useState(true);
  const [user, setUser] = useState<AuthUser | null>(null);
  const [mode, setMode] = useState<"login" | "register" | "agent-id">("login");
  const [email, setEmail] = useState("");
  const [agentId, setAgentId] = useState("");
  const [agentIdStatus, setAgentIdStatus] = useState("");
  const [agentIdBusy, setAgentIdBusy] = useState(false);
  const [agentIdCheckState, setAgentIdCheckState] = useState<"idle" | "registered" | "unregistered">("idle");
  const [checkedAgentId, setCheckedAgentId] = useState("");
  const [claimAgentId, setClaimAgentId] = useState("");
  const [agentIdPassword, setAgentIdPassword] = useState("");
  const [promptCopied, setPromptCopied] = useState(false);
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const response = await fetch("/api/v1/auth/session", {
          credentials: "same-origin",
        });
        if (!response.ok) throw new Error(tr("Vault API 暂不可用", "Vault API is currently unavailable"));
        const session = await response.json();
        if (!active) return;
        setOwnerCsrf(session.csrf_token ?? "", session.user?.id ?? "");
        setUser(session.user ?? null);
        setReady(session.authenticated === true);
      } catch {
        if (active) {
          setError(
            tr(
              "无法连接到 Vault API，请确认后端服务已启动。",
              "Unable to reach Vault API. Please ensure the backend service is running.",
            ),
          );
        }
      } finally {
        if (active) setChecking(false);
      }
    })();

    const expire = () => {
      setReady(false);
      setUser(null);
      setOwnerCsrf("");
    };
    window.addEventListener("vault-session-expired", expire);
    return () => {
      active = false;
      window.removeEventListener("vault-session-expired", expire);
    };
  }, []);

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    setError("");
    const trimmedEmail = email.trim();
    if (!trimmedEmail || (mode === "register" && !trimmedEmail.includes("@"))) {
      setError(tr("请输入有效的邮箱地址。", "Please enter a valid email address."));
      return;
    }
    if (password.length < 8) {
      setError(tr("密码长度至少需要 8 位。", "Password must be at least 8 characters."));
      return;
    }
    if (mode === "register" && password !== confirmPassword) {
      setError(tr("两次输入的密码不一致，请重新确认。", "Passwords do not match. Please double-check."));
      return;
    }

    setBusy(true);
    try {
      const endpoint =
        mode === "register" ? "/api/v1/auth/register" : "/api/v1/auth/login";
      const response = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ email: trimmedEmail, password }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        throw new Error(
          extractErrorMessage(
            payload,
            mode === "register"
              ? tr("注册失败，请稍后重试。", "Sign-up failed. Please try again later.")
              : tr("账号或密码错误。", "Incorrect email/account or password."),
            locale,
          ),
        );
      }
      setOwnerCsrf(payload?.csrf_token ?? "", payload?.user?.id ?? "");
      setUser(payload?.user ?? null);
      setPassword("");
      setConfirmPassword("");
      setReady(true);
    } catch (reason) {
      setError(
        reason instanceof Error
          ? localizeServerText(reason.message, locale)
          : tr("认证失败，请重试。", "Authentication failed. Please try again."),
      );
    } finally {
      setBusy(false);
    }
  }

  async function logout() {
    try {
      await ownerFetch("/api/v1/auth/logout", { method: "POST" });
    } catch {
      // Even if the network call fails, clear local session state.
    }
    setOwnerCsrf("");
    setUser(null);
    setReady(false);
  }

  async function handleAgentIdCheck(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const normalized = normalizeAgentIdSuffix(agentId);
    if (!normalized) return;
    setAgentId(normalized);
    setAgentIdBusy(true);
    setAgentIdStatus("");
    setPromptCopied(false);
    try {
      const response = await fetch("/api/v1/auth/agent-id/check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: normalized }),
      });
      const result = await response.json().catch(() => null);
      if (!response.ok) {
        throw new Error(
          extractErrorMessage(result, tr("Agent ID 查验失败。", "Agent ID check failed."), locale),
        );
      }
      const resolvedName = typeof result?.name === "string" ? result.name : normalized;
      setAgentId(resolvedName);
      setCheckedAgentId(resolvedName);
      setClaimAgentId(resolvedName);
      setAgentIdPassword("");
      if (result?.registered) {
        setAgentIdCheckState("registered");
        setAgentIdStatus(
          tr(
            `已查到 ${resolvedName}，请直接输入密码登录。`,
            `Found ${resolvedName}. Enter your password to sign in.`,
          ),
        );
      } else {
        setAgentIdCheckState("unregistered");
        setAgentIdStatus(
          tr(
            `数据库中未查到 ${resolvedName}，请先在 Agent 模型中发送上方提示语完成注册，再填写 Agent ID 和密码登录。`,
            `${resolvedName} is not in the database yet. Send the prompt above to your Agent to claim it, then enter your Agent ID and password to sign in.`,
          ),
        );
      }
    } catch (reason) {
      setAgentIdStatus(
        reason instanceof Error
          ? localizeServerText(reason.message, locale)
          : tr("Agent ID 查验失败。", "Agent ID check failed."),
      );
    } finally {
      setAgentIdBusy(false);
    }
  }

  async function handleAgentIdLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (agentIdPassword.length < 8) {
      setAgentIdStatus(tr("密码长度至少需要 8 位。", "Password must be at least 8 characters."));
      return;
    }
    setAgentIdBusy(true);
    setAgentIdStatus("");
    try {
      const response = await fetch("/api/v1/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ email: checkedAgentId, password: agentIdPassword }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        throw new Error(
          extractErrorMessage(
            payload,
            tr("Agent ID 或密码错误。", "Incorrect Agent ID or password."),
            locale,
          ),
        );
      }
      setOwnerCsrf(payload?.csrf_token ?? "", payload?.user?.id ?? "");
      setUser(payload?.user ?? null);
      setAgentIdPassword("");
      setReady(true);
    } catch (reason) {
      setAgentIdStatus(
        reason instanceof Error
          ? localizeServerText(reason.message, locale)
          : tr("登录失败，请重试。", "Sign-in failed. Please try again."),
      );
    } finally {
      setAgentIdBusy(false);
    }
  }

  async function handleAgentIdQuickRegister(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const normalized = normalizeAgentIdSuffix(claimAgentId);
    if (!normalized) return;
    if (agentIdPassword.length < 8) {
      setAgentIdStatus(tr("密码长度至少需要 8 位。", "Password must be at least 8 characters."));
      return;
    }
    setClaimAgentId(normalized);
    setAgentIdBusy(true);
    setAgentIdStatus("");
    try {
      const response = await fetch("/api/v1/auth/agent-id/quick-register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ name: normalized, password: agentIdPassword }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        throw new Error(
          extractErrorMessage(
            payload,
            tr("Agent ID 注册失败，请重试。", "Agent ID registration failed. Please try again."),
            locale,
          ),
        );
      }
      setOwnerCsrf(payload?.csrf_token ?? "", payload?.user?.id ?? "");
      setUser(payload?.user ?? null);
      setAgentIdPassword("");
      setReady(true);
    } catch (reason) {
      setAgentIdStatus(
        reason instanceof Error
          ? localizeServerText(reason.message, locale)
          : tr("Agent ID 注册失败，请重试。", "Agent ID registration failed. Please try again."),
      );
    } finally {
      setAgentIdBusy(false);
    }
  }

  async function copyClaimPrompt() {
    try {
      await navigator.clipboard.writeText(AGENT_CLAIM_PROMPT);
      setPromptCopied(true);
      window.setTimeout(() => setPromptCopied(false), 2000);
    } catch {
      setAgentIdStatus(tr("复制失败，请手动选中复制。", "Copy failed. Please select and copy manually."));
    }
  }

  if (checking) {
    return (
      <main className="owner-login">
        <div className="auth-lang-corner">
          <LanguageSwitch />
        </div>
        <div className="auth-card auth-checking">
          <div className="auth-brand-mark">MV</div>
          <p className="subtle">{tr("正在检查登录状态…", "Checking session status…")}</p>
        </div>
      </main>
    );
  }

  if (ready) {
    return (
      <AuthSessionContext.Provider key={user?.id ?? "demo"} value={{ user, logout }}>
        {children}
      </AuthSessionContext.Provider>
    );
  }

  return (
    <main className="owner-login">
      <div className="auth-lang-corner">
        <LanguageSwitch />
      </div>
      <div className="auth-card">
        <div className="auth-header">
          <div className="auth-brand-mark">MV</div>
          <div>
            <h1>Memory Agent Vault</h1>
            <p className="subtle">
              {tr("本地优先的个人记忆保险箱与 MCP 控制台", "Local-first Personal Memory Agent Vault & MCP Console")}
            </p>
          </div>
        </div>

        <div className="auth-tabs" role="tablist" aria-label={tr("账号认证方式", "Authentication methods")}>
          <button
            type="button"
            role="tab"
            aria-selected={mode === "login"}
            className={mode === "login" ? "auth-tab active" : "auth-tab"}
            onClick={() => {
              setMode("login");
              setError("");
            }}
          >
            {tr("登录", "Sign In")}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === "register"}
            className={mode === "register" ? "auth-tab active" : "auth-tab"}
            onClick={() => {
              setMode("register");
              setError("");
            }}
          >
            {tr("邮箱注册", "Email Sign Up")}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === "agent-id"}
            className={mode === "agent-id" ? "auth-tab active" : "auth-tab"}
            onClick={() => {
              setMode("agent-id");
              setError("");
              setPassword("");
              setConfirmPassword("");
            }}
          >
            Agent ID
          </button>
        </div>

        {mode === "agent-id" ? (
          <section className="auth-agent-id" aria-labelledby="auth-agent-id-title">
            <div>
              <h2 id="auth-agent-id-title">{tr("使用 Agent ID 登录 / 注册", "Sign In / Sign Up with Agent ID")}</h2>
              <p>
                {tr(
                  "输入您的 Agent ID（默认后缀 .ai）进行查验：已有账号直接输入密码登录，未注册可按提示在 Agent 模型完成申领后设置密码登录。",
                  "Enter your Agent ID (default suffix .ai) to check your account. Sign in with your password if registered, or follow the Agent prompt to claim and set a password.",
                )}
              </p>
            </div>
            {agentIdCheckState === "unregistered" ? (
              <div className="auth-agent-id-receipt">
                <div className="auth-agent-id-prompt-head">
                  <strong>{tr("尚未注册，请在 Agent 模型中发送以下提示语完成申领：", "Not registered yet. Send this prompt to your AI Agent:")}</strong>
                  <button
                    type="button"
                    className="secondary-button grant-copy-mini"
                    onClick={() => void copyClaimPrompt()}
                  >
                    {promptCopied ? tr("已复制", "Copied") : tr("复制提示语", "Copy Prompt")}
                  </button>
                </div>
                <textarea
                  aria-label={tr("Agent 注册提示语", "Agent registration prompt")}
                  readOnly
                  rows={5}
                  value={AGENT_CLAIM_PROMPT}
                />
                <form className="auth-form" onSubmit={handleAgentIdQuickRegister}>
                  <label>
                    <span>{tr("Agent 模型返回的 Agent ID（默认后缀 .ai）", "Agent ID returned by your Agent (default .ai)")}</span>
                    <input
                      type="text"
                      value={claimAgentId}
                      disabled={agentIdBusy}
                      autoCapitalize="none"
                      spellCheck={false}
                      placeholder="amber123.ai"
                      onChange={(event) => setClaimAgentId(event.target.value)}
                      required
                    />
                  </label>
                  <label>
                    <span>{tr("设置登录密码", "Set Password")}</span>
                    <input
                      type="password"
                      autoComplete="new-password"
                      minLength={8}
                      maxLength={128}
                      value={agentIdPassword}
                      disabled={agentIdBusy}
                      placeholder={tr("设置至少 8 位密码，注册后直接登录", "At least 8 characters to register & sign in")}
                      onChange={(event) => setAgentIdPassword(event.target.value)}
                      required
                    />
                  </label>
                  <button
                    type="submit"
                    className="primary-button auth-submit"
                    disabled={agentIdBusy || !claimAgentId.trim() || !agentIdPassword}
                  >
                    {agentIdBusy
                      ? tr("正在注册并登录…", "Registering & signing in…")
                      : tr("注册并直接登录", "Register & Sign In")}
                  </button>
                  <button
                    type="button"
                    className="secondary-button"
                    disabled={agentIdBusy}
                    onClick={() => {
                      setAgentIdCheckState("idle");
                      setCheckedAgentId("");
                      setAgentIdPassword("");
                      setAgentIdStatus("");
                    }}
                  >
                    {tr("返回重新查验 Agent ID", "Back to Check Another Agent ID")}
                  </button>
                </form>
              </div>
            ) : (
              <form
                className="auth-form"
                onSubmit={agentIdCheckState === "registered" ? handleAgentIdLogin : handleAgentIdCheck}
              >
                <label>
                  <span>Agent ID</span>
                  <input
                    type="text"
                    value={agentId}
                    disabled={agentIdBusy}
                    autoCapitalize="none"
                    spellCheck={false}
                    placeholder="amber123.ai"
                    pattern="[A-Za-z0-9_-]{3,32}([.][Aa][Ii])?"
                    title={tr(
                      "请输入有效的 Agent ID，默认后缀为 .ai",
                      "Enter a valid Agent ID (default suffix .ai)",
                    )}
                    onChange={(event) => {
                      setAgentId(event.target.value);
                      setAgentIdStatus("");
                      setAgentIdCheckState("idle");
                      setCheckedAgentId("");
                      setAgentIdPassword("");
                    }}
                    required
                  />
                </label>
                {agentIdCheckState === "registered" && (
                  <label>
                    <span>{tr("密码", "Password")}</span>
                    <input
                      type="password"
                      autoComplete="current-password"
                      minLength={8}
                      maxLength={128}
                      value={agentIdPassword}
                      disabled={agentIdBusy}
                      placeholder={tr("请输入密码", "Enter your password")}
                      onChange={(event) => setAgentIdPassword(event.target.value)}
                      required
                    />
                  </label>
                )}
                <button
                  type="submit"
                  className="primary-button auth-submit"
                  disabled={agentIdBusy || !agentId.trim() || (agentIdCheckState === "registered" && !agentIdPassword)}
                >
                  {agentIdCheckState === "registered"
                    ? agentIdBusy
                      ? tr("正在登录…", "Signing in…")
                      : tr("登录", "Sign In")
                    : agentIdBusy
                      ? tr("正在查验…", "Checking…")
                      : tr("查验 Agent ID", "Verify Agent ID")}
                </button>
              </form>
            )}
            <p className="auth-agent-id-status" role="status">
              {agentIdStatus ||
                tr(
                  "请输入 Agent ID，例如 amber123.ai。",
                  "Enter your Agent ID, e.g. amber123.ai.",
                )}
            </p>
          </section>
        ) : (
          <>
            <form className="auth-form" onSubmit={handleSubmit}>
              <label>
                <span>{mode === "register" ? tr("邮箱地址", "Email Address") : tr("邮箱或 Agent ID", "Email or Agent ID")}</span>
                <input
                  type={mode === "register" ? "email" : "text"}
                  value={email}
                  autoComplete="email"
                  placeholder={mode === "register" ? "name@example.com" : tr("name@example.com 或 amber123.ai", "name@example.com or amber123.ai")}
                  onChange={(e) => setEmail(e.target.value)}
                  required
                />
              </label>

              <label>
                <span>{tr("密码", "Password")}</span>
                <input
                  type="password"
                  value={password}
                  autoComplete={mode === "register" ? "new-password" : "current-password"}
                  placeholder={
                    mode === "register"
                      ? tr("设置至少 8 位登录密码", "At least 8 characters")
                      : tr("请输入密码", "Enter your password")
                  }
                  minLength={8}
                  onChange={(e) => setPassword(e.target.value)}
                  required
                />
              </label>

              {mode === "register" && (
                <label>
                  <span>{tr("确认密码", "Confirm Password")}</span>
                  <input
                    type="password"
                    value={confirmPassword}
                    autoComplete="new-password"
                    placeholder={tr("再次输入密码", "Re-enter your password")}
                    minLength={8}
                    onChange={(e) => setConfirmPassword(e.target.value)}
                    required
                  />
                </label>
              )}

              {error && (
                <p role="alert" className="notice error auth-error">
                  {error}
                </p>
              )}

              <button
                type="submit"
                className="primary-button auth-submit"
                disabled={busy || !email.trim() || !password}
              >
                {busy
                  ? mode === "register"
                    ? tr("正在注册…", "Signing up…")
                    : tr("正在登录…", "Signing in…")
                  : mode === "register"
                    ? tr("注册并进入 Vault", "Sign Up & Enter Vault")
                    : tr("登录", "Sign In")}
              </button>
            </form>

            <p className="auth-footnote">
              {mode === "login"
                ? tr(
                  "还没有账号？切换到「邮箱注册」即可快速创建。",
                  "Don't have an account? Switch to Email Sign Up to create one instantly.",
                )
                : tr(
                  "注册即自动登录，无需邮箱验证码。",
                  "Signing up logs you in automatically—no email verification code required.",
                )}
            </p>
          </>
        )}
      </div>
    </main>
  );
}
