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
  logout: async () => {},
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
  const [verifiedAgentId, setVerifiedAgentId] = useState("");
  const [agentIdPassword, setAgentIdPassword] = useState("");
  const [agentIdConfirmation, setAgentIdConfirmation] = useState("");
  const [registrationId, setRegistrationId] = useState("");
  const [payerAddress, setPayerAddress] = useState("");
  const [registrationQuote, setRegistrationQuote] = useState<Record<string, unknown> | null>(null);
  const [registrationTx, setRegistrationTx] = useState("");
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

  async function handleAgentIdLookup(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setAgentIdBusy(true);
    setAgentIdStatus("");
    try {
      const response = await fetch("/api/v1/auth/agent-id/lookup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: agentId.trim() }),
      });
      const result = await response.json();
      if (!response.ok) {
        throw new Error(
          extractErrorMessage(result, tr("Agent ID 查询失败。", "Agent ID lookup failed."), locale),
        );
      }
      setVerifiedAgentId(result.exists ? result.name : "");
      setAgentIdStatus(
        result.exists
          ? tr(
              `已查到 ${result.name}，请设置 Vault 密码。`,
              `Found ${result.name}. Please set a Vault password.`,
            )
          : tr(
              `未查到 ${result.name} 的有效 Agent ID 记录。`,
              `No valid Agent ID record found for ${result.name}.`,
            ),
      );
    } catch (reason) {
      setAgentIdStatus(
        reason instanceof Error
          ? localizeServerText(reason.message, locale)
          : tr("Agent ID 查询失败。", "Agent ID lookup failed."),
      );
    } finally {
      setAgentIdBusy(false);
    }
  }

  async function handleAgentIdRegister(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (agentIdPassword !== agentIdConfirmation) {
      setAgentIdStatus(tr("两次输入的密码不一致。", "Passwords do not match."));
      return;
    }
    setAgentIdBusy(true);
    setAgentIdStatus("");
    try {
      const response = await fetch("/api/v1/auth/agent-id/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: verifiedAgentId, password: agentIdPassword }),
      });
      const result = await response.json();
      if (!response.ok) {
        throw new Error(
          extractErrorMessage(result, tr("注册申请失败。", "Registration request failed."), locale),
        );
      }
      setRegistrationId(result.registration_id);
      setRegistrationQuote(null);
      setRegistrationTx("");
      setAgentIdConfirmation("");
      setAgentIdStatus(
        tr(
          "注册申请已保存。填写 Agent ID 所属钱包地址获取付款账单。",
          "Registration saved. Enter the wallet address holding your Agent ID to get a payment invoice.",
        ),
      );
    } catch (reason) {
      setAgentIdStatus(
        reason instanceof Error
          ? localizeServerText(reason.message, locale)
          : tr("注册申请失败。", "Registration request failed."),
      );
    } finally {
      setAgentIdBusy(false);
    }
  }

  async function handleRegistrationPayment(complete: boolean) {
    setAgentIdBusy(true);
    setAgentIdStatus("");
    try {
      const response = await fetch(
        complete ? "/api/v1/auth/agent-id/complete" : "/api/v1/auth/agent-id/payment",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            registration_id: registrationId,
            password: agentIdPassword,
            payer_address: payerAddress,
            ...(complete ? { tx_hash: registrationTx } : {}),
          }),
        },
      );
      const result = await response.json();
      if (!response.ok) {
        throw new Error(
          extractErrorMessage(
            result,
            tr("付款确认失败，请检查账单和交易。", "Payment verification failed. Check the invoice and transaction."),
            locale,
          ),
        );
      }
      if (complete) {
        setOwnerCsrf(result.csrf_token ?? "", result.user?.id ?? "");
        setUser(result.user ?? null);
        setAgentIdPassword("");
        setReady(true);
      } else {
        setRegistrationQuote(result.payment);
        setAgentIdStatus(
          tr(
            "请将账单交给已连接钱包的 Agent，在钱包中确认付款，然后提交交易哈希。",
            "Pass this invoice to your wallet-connected Agent, confirm payment in your wallet, and submit the transaction hash.",
          ),
        );
      }
    } catch (reason) {
      setAgentIdStatus(
        reason instanceof Error
          ? localizeServerText(reason.message, locale)
          : tr("付款确认失败。", "Payment verification failed."),
      );
    } finally {
      setAgentIdBusy(false);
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
              <h2 id="auth-agent-id-title">{tr("使用 Agent ID 注册", "Sign Up with Agent ID")}</h2>
              <p>
                {tr(
                  "验证 Agent ID 后设置 Vault 密码。首次注册费为 0.0001 USDT。",
                  "Verify your Agent ID and set a Vault password. One-time registration fee: 0.0001 USDT.",
                )}
              </p>
            </div>
            {registrationId ? (
              <div className="auth-agent-id-receipt">
                <strong>{verifiedAgentId}</strong>
                <span>
                  {tr("申请编号", "Registration ID")} <code>{registrationId}</code>
                </span>
                <label>
                  {tr("付款钱包地址", "Payer Wallet Address")}
                  <input
                    value={payerAddress}
                    onChange={(event) => setPayerAddress(event.target.value)}
                    placeholder="0x…"
                    disabled={agentIdBusy || !!registrationQuote}
                  />
                </label>
                <button
                  type="button"
                  disabled={agentIdBusy || !payerAddress}
                  onClick={() => void handleRegistrationPayment(false)}
                >
                  {tr("获取付款账单", "Get Payment Invoice")}
                </button>
                {registrationQuote && (
                  <>
                    <p>
                      {tr(
                        "请核对链、金额和合约地址，再由钱包确认付款。",
                        "Verify the chain, amount, and contract address before confirming payment in your wallet.",
                      )}
                    </p>
                    <textarea
                      aria-label={tr("注册付款账单", "Registration payment invoice")}
                      readOnly
                      rows={8}
                      value={JSON.stringify(registrationQuote, null, 2)}
                    />
                    <label>
                      {tr("付款交易哈希", "Payment Transaction Hash")}
                      <input
                        value={registrationTx}
                        onChange={(event) => setRegistrationTx(event.target.value)}
                        placeholder="0x…"
                      />
                    </label>
                    <button
                      type="button"
                      disabled={agentIdBusy || !registrationTx}
                      onClick={() => void handleRegistrationPayment(true)}
                    >
                      {tr("验单并完成注册", "Verify & Complete Registration")}
                    </button>
                  </>
                )}
              </div>
            ) : (
              <form
                className="auth-form"
                onSubmit={verifiedAgentId ? handleAgentIdRegister : handleAgentIdLookup}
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
                    pattern="[A-Za-z0-9]{3,15}([.][Aa][Ii])?"
                    title={tr(
                      "请输入 3–15 位英文字母或数字，可带 .ai 后缀",
                      "Enter 3–15 alphanumeric characters, optionally with .ai",
                    )}
                    onChange={(event) => {
                      setAgentId(event.target.value);
                      setAgentIdStatus("");
                      setVerifiedAgentId("");
                      setAgentIdPassword("");
                      setAgentIdConfirmation("");
                    }}
                    required
                  />
                </label>
                {verifiedAgentId && (
                  <>
                    <label>
                      <span>{tr("设置密码", "Set Password")}</span>
                      <input
                        type="password"
                        autoComplete="new-password"
                        minLength={8}
                        maxLength={128}
                        value={agentIdPassword}
                        disabled={agentIdBusy}
                        onChange={(event) => setAgentIdPassword(event.target.value)}
                        required
                      />
                    </label>
                    <label>
                      <span>{tr("确认密码", "Confirm Password")}</span>
                      <input
                        type="password"
                        autoComplete="new-password"
                        minLength={8}
                        maxLength={128}
                        value={agentIdConfirmation}
                        disabled={agentIdBusy}
                        onChange={(event) => setAgentIdConfirmation(event.target.value)}
                        required
                      />
                    </label>
                  </>
                )}
                <button
                  type="submit"
                  className="primary-button auth-submit"
                  disabled={agentIdBusy || !agentId}
                >
                  {verifiedAgentId
                    ? agentIdBusy
                      ? tr("正在保存…", "Saving…")
                      : tr("提交注册申请", "Submit Registration")
                    : agentIdBusy
                      ? tr("正在查询…", "Looking up…")
                      : tr("查验 Agent ID", "Verify Agent ID")}
                </button>
              </form>
            )}
            <p className="auth-agent-id-status" role="status">
              {agentIdStatus ||
                tr(
                  "请输入 Agent ID，例如 amber123 或 amber123.ai。",
                  "Enter your Agent ID, e.g. amber123 or amber123.ai.",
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
