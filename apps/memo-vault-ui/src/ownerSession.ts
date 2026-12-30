// Owner credentials remain in memory; the session cookie is HTTP-only.
let csrfToken = "";
let accountId = "";
let gatewayDirectFallback = false;
let gatewaySpaces: GatewaySpace[] = [];
let gatewaySpaceId = "";
type GatewaySpaceChangeListener = (spaceId: string) => void;
const gatewaySpaceListeners = new Set<GatewaySpaceChangeListener>();

export interface GatewaySpace {
  space_id: string;
  display_name: string;
  platform: string;
  project_ids: string[];
  status: string;
  revision: number;
  agent_did: string | null;
}

const AUTH_SYNC_CHANNEL = "memo-vault-auth-sync";
const AUTH_SYNC_STORAGE_KEY = "memo_vault_auth_sync_event";
const tabInstanceId = Math.random().toString(36).slice(2);

export function setOwnerCsrf(token: string, userId = "") {
  csrfToken = token;
  accountId = userId;
}

export function getOwnerAccountId(): string {
  return accountId;
}

// Gateway unified mode is an opt-in build flag; the default remains direct Vault.
export function isGatewayMode(): boolean {
  const raw = String(import.meta.env.VITE_VAULT_GATEWAY_MODE ?? "")
    .trim()
    .toLowerCase();
  return raw === "gateway";
}

export function gatewayBaseUrl(): string {
  const configured = String(import.meta.env.VITE_GATEWAY_BASE_URL ?? "").trim();
  if (configured) {
    return configured.replace(/\/+$/, "");
  }
  if (typeof window !== "undefined" && window.location?.origin) {
    return window.location.origin.replace(/\/+$/, "");
  }
  return "";
}

// Active gateway mode means the build opted into Gateway and the user has not
// explicitly switched to the direct-Vault fallback.
export function isActiveGatewayMode(): boolean {
  return isGatewayMode() && !gatewayDirectFallback;
}

export function setGatewayDirectFallback(active: boolean) {
  gatewayDirectFallback = active;
}

export function switchToDirectVault() {
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent("memo-vault-switch-direct"));
  }
}

export function getGatewaySpaces(): GatewaySpace[] {
  return gatewaySpaces;
}

export function setGatewaySpaces(spaces: GatewaySpace[]) {
  gatewaySpaces = spaces;
}

export function getGatewaySpaceId(): string {
  return gatewaySpaceId;
}

export function setGatewaySpaceId(spaceId: string) {
  const next = String(spaceId ?? "");
  if (next === gatewaySpaceId) return;
  gatewaySpaceId = next;
  for (const listener of [...gatewaySpaceListeners]) {
    try {
      listener(next);
    } catch {
      // ignore listener failures
    }
  }
}

export function subscribeGatewaySpaceChange(listener: GatewaySpaceChangeListener): () => void {
  gatewaySpaceListeners.add(listener);
  return () => {
    gatewaySpaceListeners.delete(listener);
  };
}

function resolveGatewayUrl(input: RequestInfo | URL): RequestInfo | URL {
  if (typeof input === "string") {
    if (/^https?:\/\//i.test(input)) return input;
    const base = gatewayBaseUrl();
    return `${base}${input.startsWith("/") ? input : `/${input}`}`;
  }
  if (typeof URL !== "undefined" && input instanceof URL) {
    return input;
  }
  return input;
}

export async function gatewayFetch(
  input: RequestInfo | URL,
  init: RequestInit = {},
): Promise<Response> {
  const headers = new Headers(init.headers);
  return fetch(resolveGatewayUrl(input), {
    ...init,
    headers,
    credentials: "include",
  });
}

export function broadcastOwnerSessionChange(userId: string) {
  const payload = { userId, source: tabInstanceId, at: Date.now() };
  try {
    if (typeof BroadcastChannel !== "undefined") {
      const ch = new BroadcastChannel(AUTH_SYNC_CHANNEL);
      ch.postMessage(payload);
      ch.close();
    }
  } catch {
    // ignore BroadcastChannel failures in restricted environments
  }
  try {
    window.localStorage.setItem(AUTH_SYNC_STORAGE_KEY, JSON.stringify(payload));
  } catch {
    // ignore storage quota / privacy mode errors
  }
}

export function subscribeOwnerSessionChange(listener: (userId: string) => void): () => void {
  const onMessage = (raw: unknown) => {
    if (!raw || typeof raw !== "object") return;
    const data = raw as { userId?: unknown; source?: unknown };
    if (data.source === tabInstanceId) return;
    if (typeof data.userId === "string") {
      listener(data.userId);
    }
  };

  let channel: BroadcastChannel | null = null;
  const onChannel = (event: MessageEvent) => onMessage(event.data);
  try {
    if (typeof BroadcastChannel !== "undefined") {
      channel = new BroadcastChannel(AUTH_SYNC_CHANNEL);
      channel.addEventListener("message", onChannel);
    }
  } catch {
    channel = null;
  }

  const onStorage = (event: StorageEvent) => {
    if (event.key !== AUTH_SYNC_STORAGE_KEY || !event.newValue) return;
    try {
      onMessage(JSON.parse(event.newValue));
    } catch {
      // ignore malformed payload
    }
  };
  window.addEventListener("storage", onStorage);

  return () => {
    window.removeEventListener("storage", onStorage);
    if (channel) {
      channel.removeEventListener("message", onChannel);
      channel.close();
    }
  };
}

export async function ownerFetch(input: RequestInfo | URL, init: RequestInit = {}) {
  const headers = new Headers(init.headers);
  if (accountId) headers.set("X-Vault-User", accountId);
  if (!["GET", "HEAD", "OPTIONS"].includes((init.method ?? "GET").toUpperCase())) {
    headers.set("X-Vault-CSRF", csrfToken);
  }
  const response = await fetch(input, { ...init, headers, credentials: "same-origin" });
  if (response.status === 401) {
    window.dispatchEvent(new CustomEvent("vault-session-expired"));
  }
  return response;
}
