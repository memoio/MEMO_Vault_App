import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
import { LanguageSwitch, localizeServerText, useI18n, type Locale } from "./i18n";
import {
  broadcastOwnerSessionChange,
  gatewayBaseUrl,
  gatewayFetch,
  getGatewaySpaceId,
  isGatewayMode,
  ownerFetch,
  setGatewayDirectFallback,
  setGatewaySpaceId,
  setGatewaySpaces,
  setOwnerCsrf,
  subscribeOwnerSessionChange,
  type GatewaySpace,
} from "./ownerSession";
import memoLogoBlue from "./assets/memo-logo-blue.png";

interface Eip1193Provider {
  request(args: { method: string; params?: unknown[] }): Promise<unknown>;
}

type HandoffExchangeOutcome =
  | { ok: true; payload: { csrf_token?: string | null; user?: AuthUser | null } }
  | { ok: false; message: string };

let activeHandoffExchange: Promise<HandoffExchangeOutcome> | null = null;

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

function MailIcon() {
  return (
    <svg className="auth-input-icon" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="3" y="5" width="18" height="14" rx="2.5" />
      <path d="m3.5 7 8.5 6 8.5-6" />
    </svg>
  );
}

function LockIcon() {
  return (
    <svg className="auth-input-icon" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="4" y="11" width="16" height="10" rx="2.5" />
      <path d="M8 11V7a4 4 0 0 1 8 0v4" />
    </svg>
  );
}

function EyeIcon({ open }: { open: boolean }) {
  return open ? (
    <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7Z" />
      <circle cx="12" cy="12" r="3" />
    </svg>
  ) : (
    <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M10.6 5.1A10.7 10.7 0 0 1 12 5c6.4 0 10 7 10 7a18.2 18.2 0 0 1-3.3 4.3" />
      <path d="M6.6 6.6A18 18 0 0 0 2 12s3.6 7 10 7a10.2 10.2 0 0 0 5.4-1.6" />
      <path d="M9.9 9.9a3 3 0 0 0 4.2 4.2" />
      <path d="m2 2 20 20" />
    </svg>
  );
}

function AuthBackgroundWaves() {
  return (
    <div className="auth-bg-waves" aria-hidden="true">
      <svg viewBox="0 0 1440 900" preserveAspectRatio="none" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <linearGradient id="authWaveGrad1" x1="0%" y1="0%" x2="100%" y2="100%">
            <stop offset="0%" stopColor="#93cbff" stopOpacity="0.45" />
            <stop offset="55%" stopColor="#cce7ff" stopOpacity="0.28" />
            <stop offset="100%" stopColor="#0079f2" stopOpacity="0.16" />
          </linearGradient>
          <linearGradient id="authWaveGrad2" x1="100%" y1="0%" x2="0%" y2="100%">
            <stop offset="0%" stopColor="#6eb8ff" stopOpacity="0.35" />
            <stop offset="100%" stopColor="#ffffff" stopOpacity="0.65" />
          </linearGradient>
        </defs>
        <path
          d="M0,620 C260,540 440,800 760,740 C1060,684 1240,470 1440,560 L1440,900 L0,900 Z"
          fill="url(#authWaveGrad1)"
        />
        <path
          d="M0,730 C320,660 540,860 880,790 C1160,732 1300,610 1440,670 L1440,900 L0,900 Z"
          fill="url(#authWaveGrad2)"
        />
        <path
          d="M0,690 C280,610 490,820 820,765 C1120,715 1290,540 1440,615"
          fill="none"
          stroke="#ffffff"
          strokeOpacity="0.72"
          strokeWidth="2.5"
        />
      </svg>
    </div>
  );
}

function normalizeAgentIdSuffix(raw: string): string {
  const trimmed = raw.trim().toLowerCase();
  if (!trimmed) return "";
  return trimmed.endsWith(".ai") ? trimmed : `${trimmed}.ai`;
}

export default function OwnerSessionGate({ children }: { children: ReactNode }) {
  const { locale, tr } = useI18n();
  const gatewayMode = isGatewayMode();
  const [ready, setReady] = useState(false);
  const [checking, setChecking] = useState(true);
  const [directFallback, setDirectFallback] = useState(false);
  const [gatewayView, setGatewayView] = useState<{
    authenticated: boolean;
    detail: string;
  } | null>(null);
  const [gatewaySpacesCount, setGatewaySpacesCount] = useState<number | null>(null);
  const [gatewaySpaces, setGatewaySpacesState] = useState<GatewaySpace[]>([]);
  const [gatewaySpaceId, setGatewaySpaceIdState] = useState("");
  const [gatewayError, setGatewayError] = useState("");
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
  const [showPassword, setShowPassword] = useState(false);
  const [keepSignedIn, setKeepSignedIn] = useState(true);
  const [forgotHint, setForgotHint] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [walletBusy, setWalletBusy] = useState(false);
  const userIdRef = useRef("");
  userIdRef.current = user?.id ?? "";
  const gatewayRefreshRef = useRef<() => void>(() => {});

  useEffect(() => {
    setGatewayDirectFallback(directFallback);
  }, [directFallback]);

  useEffect(() => {
    const onSwitchDirect = () => {
      setGatewayError("");
      setDirectFallback(true);
      setChecking(true);
    };
    window.addEventListener("memo-vault-switch-direct", onSwitchDirect);
    return () => window.removeEventListener("memo-vault-switch-direct", onSwitchDirect);
  }, []);

  const applyAuthenticatedSession = useCallback((payload: { csrf_token?: string | null; user?: AuthUser | null }) => {
    const nextUser = payload?.user ?? null;
    const nextUserId = nextUser?.id ?? "";
    setOwnerCsrf(payload?.csrf_token ?? "", nextUserId);
    setUser(nextUser);
    setReady(true);
    broadcastOwnerSessionChange(nextUserId);
  }, []);

  const syncSessionState = useCallback(async () => {
    try {
      const response = await fetch("/api/v1/auth/session", {
        credentials: "same-origin",
      });
      if (!response.ok) return;
      const session = await response.json();
      const nextUser: AuthUser | null = session.user ?? null;
      const isAuthed = session.authenticated === true;
      setOwnerCsrf(session.csrf_token ?? "", nextUser?.id ?? "");
      setUser(nextUser);
      setReady(isAuthed);
    } catch {
      // ignore transient poll failure
    }
  }, []);

  useEffect(() => {
    let active = true;
    if (gatewayMode && !directFallback) {
      const markGatewayUnauthenticated = () => {
        setOwnerCsrf("", "");
        setUser(null);
        setReady(false);
        setGatewaySpacesCount(null);
        setGatewaySpacesState([]);
        setGatewaySpaces([]);
        setGatewaySpaceIdState("");
        setGatewaySpaceId("");
        setGatewayView({
          authenticated: false,
          detail: tr(
            "Gateway 未检测到有效统一会话，请先在 Gateway 完成登录。",
            "No active Gateway session. Please sign in through the Gateway first.",
          ),
        });
      };
      const loadGatewaySession = async () => {
        if (!active) return;
        setGatewayError("");
        try {
          const statusResponse = await gatewayFetch("/v1/vault/status", {
            method: "GET",
          });
          const statusPayload = await statusResponse.json().catch(() => null);
          if (!statusResponse.ok) {
            if (statusResponse.status === 401 || statusResponse.status === 403) {
              if (!active) return;
              markGatewayUnauthenticated();
              return;
            }
            throw new Error(
              tr(
                `Gateway 状态检查失败（HTTP ${statusResponse.status}）。`,
                `Gateway status check failed (HTTP ${statusResponse.status}).`,
              ),
            );
          }
          const spacesResponse = await gatewayFetch("/v1/vault/spaces", {
            method: "GET",
          });
          const spacesPayload = await spacesResponse.json().catch(() => null);
          if (!spacesResponse.ok) {
            if (spacesResponse.status === 401 || spacesResponse.status === 403) {
              if (!active) return;
              markGatewayUnauthenticated();
              return;
            }
            throw new Error(
              tr(
                `Gateway 空间检查失败（HTTP ${spacesResponse.status}）。`,
                `Gateway spaces check failed (HTTP ${spacesResponse.status}).`,
              ),
            );
          }

          const statusRoot =
            statusPayload &&
            typeof statusPayload === "object" &&
            !Array.isArray(statusPayload)
              ? (statusPayload as Record<string, unknown>)
              : {};
          const statusData =
            statusRoot.data &&
            typeof statusRoot.data === "object" &&
            !Array.isArray(statusRoot.data)
              ? (statusRoot.data as Record<string, unknown>)
              : statusRoot;
          const statusSession =
            statusData.session &&
            typeof statusData.session === "object" &&
            !Array.isArray(statusData.session)
              ? (statusData.session as Record<string, unknown>)
              : null;
          const rootSession =
            statusRoot.session &&
            typeof statusRoot.session === "object" &&
            !Array.isArray(statusRoot.session)
              ? (statusRoot.session as Record<string, unknown>)
              : null;
          const authFlag = [
            statusData.authenticated,
            statusRoot.authenticated,
            statusSession?.authenticated,
            rootSession?.authenticated,
          ].find((value): value is boolean => typeof value === "boolean");
          const authenticated = authFlag === undefined ? true : authFlag === true;
          if (!authenticated) {
            if (!active) return;
            markGatewayUnauthenticated();
            return;
          }

          const rawUser =
            statusData.user ??
            statusRoot.user ??
            statusSession?.user ??
            rootSession?.user ??
            null;
          let nextUser: AuthUser | null = null;
          if (rawUser && typeof rawUser === "object" && !Array.isArray(rawUser)) {
            const candidate = rawUser as Record<string, unknown>;
            if (typeof candidate.id === "string" && candidate.id) {
              nextUser = {
                id: candidate.id,
                email:
                  typeof candidate.email === "string" ? candidate.email : "",
                display_name:
                  typeof candidate.display_name === "string"
                    ? candidate.display_name
                    : "",
              };
            }
          }
          if (!nextUser) {
            nextUser = {
              id: "gateway-session",
              email:
                typeof statusData.email === "string" ? statusData.email : "",
              display_name: tr("Gateway 统一会话", "Gateway Session"),
            };
          }

          const spaceRoot =
            spacesPayload &&
            typeof spacesPayload === "object" &&
            !Array.isArray(spacesPayload)
              ? (spacesPayload as Record<string, unknown>)
              : null;
          const spaceCandidate = spaceRoot?.data ?? spaceRoot;
          let spacesList: unknown[] | null = null;
          if (Array.isArray(spaceCandidate)) {
            spacesList = spaceCandidate;
          } else if (
            spaceCandidate &&
            typeof spaceCandidate === "object" &&
            !Array.isArray(spaceCandidate)
          ) {
            const record = spaceCandidate as Record<string, unknown>;
            if (Array.isArray(record.spaces)) spacesList = record.spaces;
            else if (Array.isArray(record.items)) spacesList = record.items;
          }
          const normalizedSpaces: GatewaySpace[] = (spacesList ?? []).flatMap((item) => {
            if (!item || typeof item !== "object" || Array.isArray(item)) return [];
            const record = item as Record<string, unknown>;
            const spaceId = typeof record.space_id === "string" ? record.space_id : "";
            if (!spaceId) return [];
            return [{
              space_id: spaceId,
              display_name:
                typeof record.display_name === "string" && record.display_name
                  ? record.display_name
                  : spaceId,
              platform: typeof record.platform === "string" ? record.platform : "",
              project_ids: Array.isArray(record.project_ids)
                ? record.project_ids.filter((value): value is string => typeof value === "string")
                : [],
              status: typeof record.status === "string" ? record.status : "active",
              revision: typeof record.revision === "number" ? record.revision : 1,
              agent_did: typeof record.agent_did === "string" ? record.agent_did : null,
            }];
          });
          const spacesCount = normalizedSpaces.length;
          const previousSpaceId = getGatewaySpaceId();
          const nextSpaceId =
            normalizedSpaces.find((space) => space.space_id === previousSpaceId)?.space_id ??
            normalizedSpaces.find((space) => space.platform === "memo_vault")?.space_id ??
            normalizedSpaces[0]?.space_id ??
            "";
          if (!active) return;
          setOwnerCsrf("", nextUser.id);
          setUser(nextUser);
          setReady(true);
          setGatewaySpacesCount(spacesCount);
          setGatewaySpaces(normalizedSpaces);
          setGatewaySpacesState(normalizedSpaces);
          setGatewaySpaceId(nextSpaceId);
          setGatewaySpaceIdState(nextSpaceId);
          setGatewayView({
            authenticated: true,
            detail: tr(
              `Gateway 统一会话已连接（${gatewayBaseUrl()}）。`,
              `Gateway unified session connected (${gatewayBaseUrl()}).`,
            ),
          });
        } catch (reason) {
          if (!active) return;
          setOwnerCsrf("", "");
          setUser(null);
          setReady(false);
          setGatewaySpacesState([]);
          setGatewaySpaces([]);
          setGatewaySpaceIdState("");
          setGatewaySpaceId("");
          setGatewayError(
            reason instanceof Error
              ? localizeServerText(reason.message, locale)
              : tr(
                  "无法连接到 Gateway 统一入口，请确认 Gateway 已启动。",
                  "Unable to reach the Gateway. Please ensure it is running.",
                ),
          );
          setGatewayView({
            authenticated: false,
            detail: tr(
              "Gateway 统一会话不可用。",
              "Gateway unified session is unavailable.",
            ),
          });
        } finally {
          if (active) setChecking(false);
        }
      };
      gatewayRefreshRef.current = () => {
        setChecking(true);
        void loadGatewaySession();
      };
      void loadGatewaySession();
      const expire = () => {
        setOwnerCsrf("", "");
        setUser(null);
        setReady(false);
        void loadGatewaySession();
      };
      const onFocus = () => {
        if (userIdRef.current) void loadGatewaySession();
      };
      window.addEventListener("vault-session-expired", expire);
      window.addEventListener("focus", onFocus);
      return () => {
        active = false;
        gatewayRefreshRef.current = () => {};
        window.removeEventListener("vault-session-expired", expire);
        window.removeEventListener("focus", onFocus);
      };
    }
    const url = new URL(window.location.href);
    const isHandoffRoute =
      url.pathname === "/auth/handoff" || url.searchParams.has("handoff_code");
    const handoffCode = (
      url.searchParams.get("handoff_code") ||
      (url.pathname === "/auth/handoff" ? url.searchParams.get("code") : "") ||
      ""
    ).trim();
    const handoffFlow = (
      url.searchParams.get("handoff_flow") ||
      url.searchParams.get("flow") ||
      "plugin_vault_login"
    ).trim();

    if (isHandoffRoute && !activeHandoffExchange) {
      url.searchParams.delete("handoff_code");
      url.searchParams.delete("handoff_flow");
      url.searchParams.delete("code");
      url.searchParams.delete("flow");
      const cleanPath = url.pathname === "/auth/handoff" ? "/" : url.pathname;
      const cleanSearch = url.searchParams.toString();
      window.history.replaceState({}, "", cleanSearch ? `${cleanPath}?${cleanSearch}` : cleanPath);

      activeHandoffExchange = (async (): Promise<HandoffExchangeOutcome> => {
        if (!handoffCode) {
          return {
            ok: false,
            message: tr("缺少一次性登录码，请从插件重新发起登录。", "Missing handoff login code. Please retry from MEMO Plugins."),
          };
        }
        try {
          const resp = await fetch("/api/v1/auth/handoff/exchange", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            credentials: "same-origin",
            body: JSON.stringify({ code: handoffCode, flow: handoffFlow }),
          });
          const payload = await resp.json().catch(() => null);
          if (!resp.ok || payload?.authenticated !== true) {
            return {
              ok: false,
              message: extractErrorMessage(
                payload,
                tr("登录交接失败或已过期，请从插件重试或使用下方方式登录。", "Handoff sign-in failed or expired. Please retry from the plugin or sign in below."),
                locale,
              ),
            };
          }
          return { ok: true, payload };
        } catch {
          return {
            ok: false,
            message: tr("无法连接到 Vault API，请确认后端服务已启动。", "Unable to reach Vault API. Please ensure the backend service is running."),
          };
        }
      })();
    }

    const handoffPromise = activeHandoffExchange;

    void (async () => {
      try {
        if (handoffPromise) {
          const outcome = await handoffPromise;
          if (!active) return;
          if (activeHandoffExchange === handoffPromise) {
            activeHandoffExchange = null;
          }
          if (!outcome.ok) {
            throw new Error(outcome.message);
          }
          applyAuthenticatedSession(outcome.payload);
          return;
        }

        const response = await fetch("/api/v1/auth/session", {
          credentials: "same-origin",
        });
        if (!response.ok) throw new Error(tr("Vault API 暂不可用", "Vault API is currently unavailable"));
        const session = await response.json();
        if (!active) return;
        setOwnerCsrf(session.csrf_token ?? "", session.user?.id ?? "");
        setUser(session.user ?? null);
        setReady(session.authenticated === true);
      } catch (reason) {
        if (active) {
          setOwnerCsrf("", "");
          setUser(null);
          setReady(false);
          setError(
            (isHandoffRoute || Boolean(handoffPromise)) && reason instanceof Error
              ? localizeServerText(reason.message, locale)
              : tr(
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
      setOwnerCsrf("", "");
      setUser(null);
      setReady(false);
      void syncSessionState();
    };
    const unsubscribeSync = subscribeOwnerSessionChange((nextUserId) => {
      if (nextUserId !== userIdRef.current) {
        void syncSessionState();
      }
    });
    const onFocus = () => {
      if (userIdRef.current) {
        void syncSessionState();
      }
    };
    window.addEventListener("vault-session-expired", expire);
    window.addEventListener("focus", onFocus);
    return () => {
      active = false;
      unsubscribeSync();
      window.removeEventListener("vault-session-expired", expire);
      window.removeEventListener("focus", onFocus);
    };
  }, [
    applyAuthenticatedSession,
    syncSessionState,
    gatewayMode,
    directFallback,
    locale,
    tr,
  ]);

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
      applyAuthenticatedSession(payload);
      setPassword("");
      setConfirmPassword("");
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
    broadcastOwnerSessionChange("");
  }

  async function handleWalletSignIn() {
    setError("");
    const ethereum = (window as Window & { ethereum?: Eip1193Provider }).ethereum;
    if (!ethereum || typeof ethereum.request !== "function") {
      setError(
        tr(
          "未检测到浏览器钱包扩展（如 MetaMask / Binance Wallet），请先安装并连接钱包。",
          "No browser wallet extension detected (e.g. MetaMask / Binance Wallet). Please install and connect one first.",
        ),
      );
      return;
    }
    setWalletBusy(true);
    try {
      const accounts = (await ethereum.request({ method: "eth_requestAccounts" })) as string[];
      const walletAddress = Array.isArray(accounts) && accounts[0] ? String(accounts[0]).trim() : "";
      if (!/^0x[a-fA-F0-9]{40}$/.test(walletAddress)) {
        throw new Error(tr("未能获取到有效的钱包地址。", "Failed to obtain a valid wallet address."));
      }
      const chResp = await fetch("/api/v1/auth/wallet/challenge", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ wallet_address: walletAddress }),
      });
      const chPayload = await chResp.json().catch(() => null);
      if (!chResp.ok || !chPayload?.nonce || !chPayload?.message) {
        throw new Error(
          extractErrorMessage(chPayload, tr("获取钱包签名挑战失败。", "Failed to request wallet challenge."), locale),
        );
      }
      const signature = (await ethereum.request({
        method: "personal_sign",
        params: [String(chPayload.message), walletAddress],
      })) as string;
      if (typeof signature !== "string" || !/^0x[a-fA-F0-9]{130}$/.test(signature.trim())) {
        throw new Error(tr("钱包签名格式无效。", "Invalid wallet signature format."));
      }
      const verifyResp = await fetch("/api/v1/auth/wallet/verify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({
          wallet_address: walletAddress,
          nonce: String(chPayload.nonce),
          signature: signature.trim(),
        }),
      });
      const verifyPayload = await verifyResp.json().catch(() => null);
      if (!verifyResp.ok || verifyPayload?.authenticated !== true) {
        throw new Error(
          extractErrorMessage(verifyPayload, tr("钱包签名登录失败。", "Wallet sign-in failed."), locale),
        );
      }
      applyAuthenticatedSession(verifyPayload);
    } catch (reason) {
      const maybeCode = (reason as { code?: unknown })?.code;
      if (maybeCode === 4001) {
        setError(tr("已取消钱包签名。", "Wallet signature request was cancelled."));
      } else {
        setError(
          reason instanceof Error
            ? localizeServerText(reason.message, locale)
            : tr("钱包签名登录失败，请重试。", "Wallet sign-in failed. Please try again."),
        );
      }
    } finally {
      setWalletBusy(false);
    }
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
      applyAuthenticatedSession(payload);
      setAgentIdPassword("");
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
      applyAuthenticatedSession(payload);
      setAgentIdPassword("");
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
        <AuthBackgroundWaves />
        <div className="auth-lang-corner">
          <LanguageSwitch />
        </div>
        <div className="auth-card auth-checking">
          <img className="auth-brand-logo" src={memoLogoBlue} alt="Memo Agent Vault" />
          <p className="subtle">
            {gatewayMode && !directFallback
              ? tr("正在检查 Gateway 统一会话…", "Checking Gateway unified session…")
              : tr("正在检查登录状态…", "Checking session status…")}
          </p>
        </div>
      </main>
    );
  }

  if (ready) {
    return (
      <AuthSessionContext.Provider key={user?.id ?? "demo"} value={{ user, logout }}>
        {gatewayMode && !directFallback && (
          <div
            role="status"
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              flexWrap: "wrap",
              gap: 12,
              padding: "8px 16px",
              fontSize: 13,
              background: "#eef6ff",
              borderBottom: "1px solid #cfe4fb",
              color: "#14508c",
            }}
          >
            <span>
              {tr(
                `Gateway 统一会话已连接：${gatewayBaseUrl()}`,
                `Gateway unified session connected: ${gatewayBaseUrl()}`,
              )}
              {gatewaySpacesCount !== null
                ? tr(
                    ` · 可访问空间 ${gatewaySpacesCount} 个`,
                    ` · ${gatewaySpacesCount} accessible space(s)`,
                  )
                : ""}
            </span>
            {gatewaySpaces.length > 0 && (
              <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                <span>{tr("空间", "Space")}</span>
                <select
                  aria-label={tr("选择 Gateway 记忆空间", "Select Gateway memory space")}
                  value={gatewaySpaceId}
                  disabled={gatewaySpaces.length <= 1}
                  onChange={(event) => {
                    const nextSpaceId = event.target.value;
                    setGatewaySpaceId(nextSpaceId);
                    setGatewaySpaceIdState(nextSpaceId);
                  }}
                  style={{
                    padding: "2px 6px",
                    borderRadius: 6,
                    border: "1px solid #b9d4f2",
                    background: "#ffffff",
                    color: "#14508c",
                    fontSize: 13,
                  }}
                >
                  {gatewaySpaces.map((space) => (
                    <option key={space.space_id} value={space.space_id}>
                      {space.display_name || space.space_id}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <button
              type="button"
              className="auth-inline-link"
              onClick={() => {
                setDirectFallback(true);
                setChecking(true);
              }}
            >
              {tr("切换到直连 Vault", "Switch to direct Vault")}
            </button>
          </div>
        )}
        {children}
      </AuthSessionContext.Provider>
    );
  }

  if (gatewayMode && !directFallback) {
    return (
      <main className="owner-login">
        <AuthBackgroundWaves />
        <div className="auth-lang-corner">
          <LanguageSwitch />
        </div>
        <div className="auth-card" role="region" aria-label={tr("Gateway 统一会话", "Gateway Unified Session")}>
          <div className="auth-card-accent" aria-hidden="true" />
          <div className="auth-header">
            <img className="auth-brand-logo" src={memoLogoBlue} alt="Memo Agent Vault" />
            <div className="auth-header-text">
              <h1>{tr("Gateway 统一会话", "Gateway Unified Session")}</h1>
              <p className="subtle">
                {tr(
                  "当前使用 Gateway 统一访问模式（VITE_VAULT_GATEWAY_MODE=gateway）",
                  "Running in Gateway unified access mode (VITE_VAULT_GATEWAY_MODE=gateway)",
                )}
              </p>
            </div>
          </div>
          <p className="subtle" style={{ wordBreak: "break-all" }}>
            Gateway Base URL: {gatewayBaseUrl() || "(same origin)"}
          </p>
          <p role="status">
            {gatewayError ||
              gatewayView?.detail ||
              tr(
                "正在确认 Gateway 统一会话状态。",
                "Verifying Gateway unified session status.",
              )}
          </p>
          {gatewayView?.authenticated === false && (
            <p className="subtle">
              {tr(
                "Gateway 模式不会向直连 Vault 发送未授权业务请求。请先在 Gateway 完成统一登录；如需使用历史直连 Vault 账号密码登录，请显式切换到直连模式。",
                "Gateway mode does not send unauthorized business requests to direct Vault. Sign in through the Gateway first, or explicitly switch to direct mode to use legacy Vault credentials.",
              )}
            </p>
          )}
          <div className="auth-form">
            <button
              type="button"
              className="primary-button auth-submit"
              onClick={() => {
                setChecking(true);
                gatewayRefreshRef.current();
              }}
            >
              {tr("重新检查 Gateway 会话", "Re-check Gateway session")}
            </button>
            <button
              type="button"
              className="secondary-button"
              onClick={() => {
                setGatewayError("");
                setDirectFallback(true);
                setChecking(true);
              }}
            >
              {tr("切换到直连 Vault 登录", "Switch to direct Vault sign-in")}
            </button>
          </div>
          <p className="auth-forgot-hint">
            {tr(
              "直连登录仅作为回退入口，切换后才会访问 /api/v1/auth/session 等直连 Vault 接口。",
              "Direct sign-in is a fallback only. Direct Vault endpoints such as /api/v1/auth/session are contacted only after you switch.",
            )}
          </p>
        </div>
      </main>
    );
  }

  return (
    <main className="owner-login">
      <AuthBackgroundWaves />
      <div className="auth-lang-corner">
        <LanguageSwitch />
      </div>
      <div className="auth-card">
        <div className="auth-card-accent" aria-hidden="true" />
        {gatewayMode && directFallback && (
          <div
            role="status"
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
              padding: "8px 12px",
              marginBottom: 12,
              borderRadius: 8,
              fontSize: 13,
              background: "#f5f7fa",
              border: "1px solid #dce3ec",
              color: "#4a5568",
            }}
          >
            <span>
              {tr(
                "当前为直连 Vault 登录回退模式。",
                "Using direct Vault sign-in fallback mode.",
              )}
            </span>
            <button
              type="button"
              className="auth-inline-link"
              onClick={() => {
                setError("");
                setDirectFallback(false);
                setChecking(true);
              }}
            >
              {tr("返回 Gateway 统一会话", "Back to Gateway session")}
            </button>
          </div>
        )}
        <div className="auth-header">
          <img className="auth-brand-logo" src={memoLogoBlue} alt="Memo Agent Vault" />
          <div className="auth-header-text">
            <h1>Memo Agent Vault</h1>
            <p className="subtle">
              {tr("AI Agent 的链上身份与长期记忆", "On-chain Identity & Memory for AI Agents")}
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
              setForgotHint(false);
              setPassword("");
              setConfirmPassword("");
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
              setForgotHint(false);
              setPassword("");
              setConfirmPassword("");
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
              setForgotHint(false);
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
                      placeholder="name.ai"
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
                    placeholder="name.ai"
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
                  "请输入 Agent ID，例如 name.ai。",
                  "Enter your Agent ID, e.g. name.ai.",
                )}
            </p>
          </section>
        ) : (
          <>
            <form key={mode} className="auth-form" onSubmit={handleSubmit}>
              <label>
                <span>{mode === "register" ? tr("邮箱地址", "Email Address") : tr("邮箱或 Agent ID", "Email or Agent ID")}</span>
                <div className="auth-input-wrap">
                  <MailIcon />
                  <input
                    type={mode === "register" ? "email" : "text"}
                    value={email}
                    autoComplete={mode === "register" ? "email" : "username"}
                    placeholder="name@example.com"
                    onChange={(e) => setEmail(e.target.value)}
                    required
                  />
                </div>
              </label>

              <label>
                <span>{tr("密码", "Password")}</span>
                <div className="auth-input-wrap has-toggle">
                  <LockIcon />
                  <input
                    type={showPassword ? "text" : "password"}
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
                  <button
                    type="button"
                    className="auth-eye-btn"
                    aria-label={showPassword ? tr("隐藏密码", "Hide password") : tr("显示密码", "Show password")}
                    onClick={() => setShowPassword((v) => !v)}
                  >
                    <EyeIcon open={showPassword} />
                  </button>
                </div>
              </label>

              {mode === "register" && (
                <label>
                  <span>{tr("确认密码", "Confirm Password")}</span>
                  <div className="auth-input-wrap has-toggle">
                    <LockIcon />
                    <input
                      type={showPassword ? "text" : "password"}
                      value={confirmPassword}
                      autoComplete="new-password"
                      placeholder={tr("再次输入密码", "Re-enter your password")}
                      minLength={8}
                      onChange={(e) => setConfirmPassword(e.target.value)}
                      required
                    />
                  </div>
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

              {mode === "login" && (
                <>
                  <div className="auth-divider" aria-hidden="true">
                    <span>{tr("或", "OR")}</span>
                  </div>
                  <button
                    type="button"
                    className="secondary-button auth-wallet-btn"
                    disabled={busy || walletBusy}
                    onClick={() => void handleWalletSignIn()}
                  >
                    {walletBusy
                      ? tr("正在签名验证…", "Verifying wallet signature…")
                      : tr("使用钱包签名登录", "Sign in with Wallet")}
                  </button>
                </>
              )}

              {mode === "login" && (
                <div className="auth-aux-row">
                  <label className="auth-remember">
                    <input
                      type="checkbox"
                      checked={keepSignedIn}
                      onChange={(e) => setKeepSignedIn(e.target.checked)}
                    />
                    <span>{tr("保持登录状态", "Keep me signed in")}</span>
                  </label>
                  <button
                    type="button"
                    className="auth-inline-link"
                    onClick={() => setForgotHint((v) => !v)}
                  >
                    {tr("忘记密码？", "Forgot password?")}
                  </button>
                </div>
              )}

              {forgotHint && mode === "login" && (
                <p className="auth-forgot-hint">
                  {tr(
                    "本地 Vault 密码保存在本机数据库，如需重置请联系本地管理员或使用新的 Agent ID 注册。",
                    "Vault credentials are stored locally. Contact your local administrator to reset, or register with a new Agent ID.",
                  )}
                </p>
              )}
            </form>

            <div className="auth-footnote">
              {mode === "login" ? (
                <>
                  <span>{tr("还没有账号？", "Don't have an account?")}</span>{" "}
                  <button
                    type="button"
                    className="auth-inline-link strong"
                    onClick={() => {
                      setMode("register");
                      setError("");
                      setForgotHint(false);
                      setPassword("");
                      setConfirmPassword("");
                    }}
                  >
                    {tr("立即创建", "Create one now")}
                  </button>
                </>
              ) : (
                <>
                  <span>{tr("已有账号？", "Already have an account?")}</span>{" "}
                  <button
                    type="button"
                    className="auth-inline-link strong"
                    onClick={() => {
                      setMode("login");
                      setError("");
                      setPassword("");
                      setConfirmPassword("");
                    }}
                  >
                    {tr("直接登录", "Sign in")}
                  </button>
                </>
              )}
            </div>
          </>
        )}
      </div>
    </main>
  );
}
