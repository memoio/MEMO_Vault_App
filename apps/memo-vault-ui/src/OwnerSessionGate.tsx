import {
  createContext,
  useContext,
  useEffect,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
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

function extractErrorMessage(payload: unknown, fallback: string): string {
  if (!payload || typeof payload !== "object") return fallback;
  const detail = (payload as { detail?: unknown }).detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (detail && typeof detail === "object") {
    const message = (detail as { message?: unknown }).message;
    if (typeof message === "string" && message.trim()) return message;
  }
  if (Array.isArray(detail) && detail.length > 0) {
    const first = detail[0] as { msg?: unknown };
    if (typeof first?.msg === "string") return first.msg;
  }
  return fallback;
}

export default function OwnerSessionGate({ children }: { children: ReactNode }) {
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
        if (!response.ok) throw new Error("Vault API 暂不可用");
        const session = await response.json();
        if (!active) return;
        setOwnerCsrf(session.csrf_token ?? "", session.user?.id ?? "");
        setUser(session.user ?? null);
        setReady(session.authenticated === true);
      } catch {
        if (active) setError("无法连接到 Vault API，请确认后端服务已启动。");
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
      setError("请输入有效的邮箱地址。");
      return;
    }
    if (password.length < 8) {
      setError("密码长度至少需要 8 位。");
      return;
    }
    if (mode === "register" && password !== confirmPassword) {
      setError("两次输入的密码不一致，请重新确认。");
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
            mode === "register" ? "注册失败，请稍后重试。" : "账号或密码错误。"
          )
        );
      }
      setOwnerCsrf(payload?.csrf_token ?? "", payload?.user?.id ?? "");
      setUser(payload?.user ?? null);
      setPassword("");
      setConfirmPassword("");
      setReady(true);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "认证失败，请重试。");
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
      if (!response.ok) throw new Error(extractErrorMessage(result, "Agent ID 查询失败。"));
      setVerifiedAgentId(result.exists ? result.name : "");
      setAgentIdStatus(result.exists
        ? `已查到 ${result.name}，请设置 Vault 密码。`
        : `未查到 ${result.name} 的有效 Agent ID 记录。`);
    } catch (reason) {
      setAgentIdStatus(reason instanceof Error ? reason.message : "Agent ID 查询失败。");
    } finally {
      setAgentIdBusy(false);
    }
  }

  async function handleAgentIdRegister(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (agentIdPassword !== agentIdConfirmation) {
      setAgentIdStatus("两次输入的密码不一致。");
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
      if (!response.ok) throw new Error(extractErrorMessage(result, "注册申请失败。"));
      setRegistrationId(result.registration_id);
      setRegistrationQuote(null);
      setRegistrationTx("");
      setAgentIdConfirmation("");
      setAgentIdStatus("注册申请已保存。填写 Agent ID 所属钱包地址获取付款账单。");
    } catch (reason) {
      setAgentIdStatus(reason instanceof Error ? reason.message : "注册申请失败。");
    } finally {
      setAgentIdBusy(false);
    }
  }

  async function handleRegistrationPayment(complete: boolean) {
    setAgentIdBusy(true);
    setAgentIdStatus("");
    try {
      const response = await fetch(complete ? "/api/v1/auth/agent-id/complete" : "/api/v1/auth/agent-id/payment", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ registration_id: registrationId, password: agentIdPassword,
          payer_address: payerAddress, ...(complete ? { tx_hash: registrationTx } : {}) }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(extractErrorMessage(result, "付款确认失败，请检查账单和交易。"));
      if (complete) {
        setOwnerCsrf(result.csrf_token ?? "", result.user?.id ?? "");
        setUser(result.user ?? null);
        setAgentIdPassword("");
        setReady(true);
      } else {
        setRegistrationQuote(result.payment);
        setAgentIdStatus("请将账单交给已连接钱包的 Agent，在钱包中确认付款，然后提交交易哈希。");
      }
    } catch (reason) {
      setAgentIdStatus(reason instanceof Error ? reason.message : "付款确认失败。");
    } finally {
      setAgentIdBusy(false);
    }
  }

  if (checking) {
    return (
      <main className="owner-login">
        <div className="auth-card auth-checking">
          <div className="auth-brand-mark">MV</div>
          <p className="subtle">正在检查登录状态…</p>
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
      <div className="auth-card">
        <div className="auth-header">
          <div className="auth-brand-mark">MV</div>
          <div>
            <h1>MEMO Vault</h1>
            <p className="subtle">本地优先的个人记忆保险箱与 MCP 控制台</p>
          </div>
        </div>

        <div className="auth-tabs" role="tablist" aria-label="账号认证方式">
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
            登录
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
            邮箱注册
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
              <h2 id="auth-agent-id-title">使用 Agent ID 注册</h2>
              <p>验证 Agent ID 后设置 Vault 密码。首次注册费为 0.0001 USDT。</p>
            </div>
            {registrationId ? (
              <div className="auth-agent-id-receipt">
                <strong>{verifiedAgentId}</strong>
                <span>申请编号 <code>{registrationId}</code></span>
                <label>付款钱包地址<input value={payerAddress} onChange={event => setPayerAddress(event.target.value)} placeholder="0x…" disabled={agentIdBusy || !!registrationQuote} /></label>
                <button type="button" disabled={agentIdBusy || !payerAddress} onClick={() => handleRegistrationPayment(false)}>获取付款账单</button>
                {registrationQuote && <>
                  <p>请核对链、金额和合约地址，再由钱包确认付款。</p>
                  <textarea aria-label="注册付款账单" readOnly rows={8} value={JSON.stringify(registrationQuote, null, 2)} />
                  <label>付款交易哈希<input value={registrationTx} onChange={event => setRegistrationTx(event.target.value)} placeholder="0x…" /></label>
                  <button type="button" disabled={agentIdBusy || !registrationTx} onClick={() => handleRegistrationPayment(true)}>验单并完成注册</button>
                </>}
              </div>
            ) : (
              <form className="auth-form" onSubmit={verifiedAgentId ? handleAgentIdRegister : handleAgentIdLookup}>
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
                  title="请输入 3–15 位英文字母或数字，可带 .ai 后缀"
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
                    <span>设置密码</span>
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
                    <span>确认密码</span>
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
              <button type="submit" className="primary-button auth-submit" disabled={agentIdBusy || !agentId}>
                {verifiedAgentId
                  ? agentIdBusy ? "正在保存…" : "提交注册申请"
                  : agentIdBusy ? "正在查询…" : "查验 Agent ID"}
              </button>
              </form>
            )}
            <p className="auth-agent-id-status" role="status">
              {agentIdStatus || "请输入 Agent ID，例如 amber123 或 amber123.ai。"}
            </p>
          </section>
        ) : (
          <>
            <form className="auth-form" onSubmit={handleSubmit}>
              <label>
                <span>邮箱地址</span>
                <input
                  type={mode === "register" ? "email" : "text"}
                  value={email}
                  autoComplete="email"
                  placeholder="name@example.com"
                  onChange={(e) => setEmail(e.target.value)}
                  required
                />
              </label>

              <label>
                <span>密码</span>
                <input
                  type="password"
                  value={password}
                  autoComplete={mode === "register" ? "new-password" : "current-password"}
                  placeholder={mode === "register" ? "设置至少 8 位登录密码" : "请输入密码"}
                  minLength={8}
                  onChange={(e) => setPassword(e.target.value)}
                  required
                />
              </label>

              {mode === "register" && (
                <label>
                  <span>确认密码</span>
                  <input
                    type="password"
                    value={confirmPassword}
                    autoComplete="new-password"
                    placeholder="再次输入密码"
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
                    ? "正在注册…"
                    : "正在登录…"
                  : mode === "register"
                    ? "注册并进入 Vault"
                    : "登录"}
              </button>
            </form>

            <p className="auth-footnote">
              {mode === "login"
                ? "还没有账号？切换到「邮箱注册」即可快速创建。"
                : "注册即自动登录，无需邮箱验证码。"}
            </p>
          </>
        )}

        {mode !== "agent-id" && (
          <section className="auth-wallet-card" aria-labelledby="auth-wallet-title">
            <div className="auth-wallet-card-header">
              <h2 id="auth-wallet-title">Agentic Wallet</h2>
              <span className="auth-wallet-badge">Agent ID</span>
            </div>
            <p>
              首次激活领取 <strong>100 次免费记忆调用</strong>。仅承担首次网络 Gas；
              不激活也可按次付费使用。
            </p>
            <button
              type="button"
              className="auth-wallet-activate"
              onClick={() => {
                setMode("agent-id");
                setError("");
                setPassword("");
                setConfirmPassword("");
              }}
            >
              立即激活，领取免费额度 <span aria-hidden="true">→</span>
            </button>
          </section>
        )}
      </div>
    </main>
  );
}
