import { pickLocale } from "./i18n";
import { isActiveGatewayMode, ownerFetch } from "./ownerSession";

function assertDirectBillingMode() {
  if (isActiveGatewayMode()) {
    throw new Error(
      pickLocale(
        "Gateway 统一模式下用量与支付由 Gateway Web（/gateway/usage 与 /gateway/billing）提供，旧直连计费接口不会在 Gateway 模式下请求。",
        "Usage and billing are provided by Gateway Web (/gateway/usage and /gateway/billing) in Gateway mode; legacy direct billing endpoints are not requested.",
      ),
    );
  }
}

export type McpBillingItem = {
  id: string;
  grant_id: string;
  grant_subject: string;
  project_ids: string[];
  project_names: string[];
  operation: string;
  transport: "mcp";
  pack_id: string;
  pack_format: string;
  item_count: number;
  estimated_tokens: number;
  byte_size: number;
  unit_price_per_1k: number;
  cost_amount: number;
  currency: string;
  content_sha256: string;
  payment_status: "paid" | "delivered" | string;
  payer_wallet: string;
  agent_id_name: string;
  tx_hash: string;
  is_sandbox: boolean;
  delivered_at: string | null;
  created_at: string;
};

export type McpBillingSummary = {
  total_calls: number;
  total_tokens: number;
  total_items: number;
  total_cost: number;
  distinct_grants: number;
  currency: string;
};

export type McpBillingResponse = {
  pricing: {
    unit_price_per_1k: number;
    currency: string;
    sandbox_mode?: boolean;
  };
  summary: McpBillingSummary;
  pagination: {
    page: number;
    page_size: number;
    total: number;
    total_pages: number;
  };
  items: McpBillingItem[];
};

export type McpBillingQuery = {
  page?: number;
  page_size?: number;
  project_id?: string;
  include_subprojects?: boolean;
  start_date?: string;
  end_date?: string;
  q?: string;
};

export type WalletStatusInfo = {
  address: string;
  chain_id: number;
  network: string;
  sandbox_mode: boolean;
  usdc_balance: number;
  has_agent_id: boolean;
  agent_id_name: string;
};

export type PreparedPaymentOrder = {
  order_id: string;
  draft_id: string;
  estimated_tokens: number;
  item_count: number;
  unit_price_per_1k: number;
  amount_usdc: number;
  currency: string;
  sandbox_mode: boolean;
  wallet_status: WalletStatusInfo;
  payment_requirements: {
    x402Version: number;
    mode?: "sandbox" | "bsc_erc20_transfer" | "b402";
    sandbox: boolean;
    orderId: string;
    signMessage: string;
    nonce: string;
    erc20TransferTx?: {
      chainId: string;
      to: string;
      value: string;
      data: string;
      weiAmount: string;
      payee: string;
    };
    accepts: Array<Record<string, unknown>>;
    payer: string;
  };
};

export type SettledPaymentOrder = {
  order_id: string;
  status: "settled";
  tx_hash: string;
  amount_usdc: number;
  currency: string;
  sandbox_mode: boolean;
};

export type QrPaymentOrder = {
  order_id: string;
  draft_id: string;
  payee_address: string;
  network: string;
  chain_id: number;
  token_contract: string;
  estimated_tokens: number;
  item_count: number;
  unit_price_per_1k: number;
  amount_usdc: number;
  currency: string;
  sandbox_mode: boolean;
  qr_svg_data_url: string;
  status: "pending" | "settled";
  tx_hash: string;
  payer_wallet: string;
  agent_id_name: string;
};

export type QrPaymentCheckResult = {
  order_id: string;
  status: "pending" | "settled";
  tx_hash: string;
  payer_wallet: string;
  agent_id_name: string;
  amount_usdc: number;
  currency: string;
  sandbox_mode: boolean;
};

function extractError(payload: unknown, fallback: string): string {
  if (payload && typeof payload === "object") {
    const detail = (payload as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail) return detail;
    if (detail && typeof detail === "object") {
      const msg = (detail as { message?: unknown }).message;
      if (typeof msg === "string" && msg) return msg;
    }
  }
  return fallback;
}

export async function getMcpExportBilling(
  query: McpBillingQuery = {}
): Promise<McpBillingResponse> {
  assertDirectBillingMode();
  const params = new URLSearchParams();
  if (query.page) params.set("page", String(query.page));
  if (query.page_size) params.set("page_size", String(query.page_size));
  if (query.project_id) {
    params.set("project_id", query.project_id);
    params.set(
      "include_subprojects",
      query.include_subprojects === false ? "false" : "true"
    );
  }
  if (query.start_date) params.set("start_date", query.start_date);
  if (query.end_date) params.set("end_date", query.end_date);
  if (query.q?.trim()) params.set("q", query.q.trim());

  const response = await ownerFetch(
    `/api/v1/billing/mcp-exports?${params.toString()}`
  );
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      extractError(payload, pickLocale(`加载调用计费数据失败 (${response.status})`, `Failed to load billing data (${response.status})`))
    );
  }
  return payload.data as McpBillingResponse;
}

export async function getWalletStatus(address: string): Promise<WalletStatusInfo> {
  assertDirectBillingMode();
  const response = await ownerFetch(
    `/api/v1/billing/wallet-status?address=${encodeURIComponent(address)}`
  );
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      extractError(payload, pickLocale(`查询钱包状态失败 (${response.status})`, `Failed to query wallet status (${response.status})`))
    );
  }
  return payload.data as WalletStatusInfo;
}

export async function preparePackPayment(
  draftId: string,
  payerAddress: string
): Promise<PreparedPaymentOrder> {
  assertDirectBillingMode();
  const response = await ownerFetch("/api/v1/billing/pay/prepare", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ draft_id: draftId, payer_address: payerAddress }),
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      extractError(payload, pickLocale(`创建支付订单失败 (${response.status})`, `Failed to create payment order (${response.status})`))
    );
  }
  return payload.data as PreparedPaymentOrder;
}

export async function settlePackPayment(params: {
  order_id: string;
  payer_address: string;
  signature: string;
}): Promise<SettledPaymentOrder> {
  assertDirectBillingMode();
  const response = await ownerFetch("/api/v1/billing/pay/settle", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(params),
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      extractError(payload, pickLocale(`支付结算失败 (${response.status})`, `Payment settlement failed (${response.status})`))
    );
  }
  return payload.data as SettledPaymentOrder;
}

export async function prepareQrPayment(draftId: string): Promise<QrPaymentOrder> {
  assertDirectBillingMode();
  const response = await ownerFetch("/api/v1/billing/pay/prepare-qr", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ draft_id: draftId }),
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      extractError(payload, pickLocale(`生成收款码失败 (${response.status})`, `Failed to generate payment QR (${response.status})`))
    );
  }
  return payload.data as QrPaymentOrder;
}

export async function checkQrPayment(params: {
  order_id: string;
  tx_hash?: string;
  simulate_sandbox?: boolean;
}): Promise<QrPaymentCheckResult> {
  assertDirectBillingMode();
  const response = await ownerFetch("/api/v1/billing/pay/check-qr", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(params),
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      extractError(payload, pickLocale(`查询扫码到账状态失败 (${response.status})`, `Failed to check QR payment status (${response.status})`))
    );
  }
  return payload.data as QrPaymentCheckResult;
}

export type OrderCanonicalStatus =
  | "pending"
  | "delivered"
  | "settled"
  | "failed"
  | "settled_undelivered"
  | "cancelled";

export type AgentPaymentIdentity = {
  subject: string;
  agent_id_name: string;
  payer_wallet: string;
  is_sandbox: boolean;
  verified: boolean;
  last_verified_at: string | null;
};

export type UsagePaymentOrder = {
  order_id: string;
  grant_id: string;
  subject: string;
  namespace: string;
  namespace_display?: string;
  operation: string;
  estimated_tokens?: number;
  item_count?: number;
  delivered_count: number;
  amount: number;
  net_amount: number;
  currency: string;
  status: OrderCanonicalStatus;
  status_label: string;
  agent_id_name: string;
  payer_wallet: string;
  tx_hash: string;
  is_sandbox: boolean;
  failure_reason: string;
  created_at: string;
  settled_at?: string | null;
};

export type UsageOrdersResponse = {
  pricing: {
    pricing_mode: "per_call" | "per_token";
    price_per_call: number;
    unit_price_per_1k: number;
    currency: string;
    max_tokens_per_call: number;
    network: string;
    protocol: string;
    sandbox_mode: boolean;
    payee_address: string;
  };
  stats: {
    total_orders: number;
    delivered_orders: number;
    paid_orders: number;
    total_revenue: number;
    revenue_by_currency: Record<string, number>;
    verified_wallets: number;
    currency: string;
  };
  identities: AgentPaymentIdentity[];
  pagination: {
    page: number;
    page_size: number;
    total: number;
    total_pages: number;
  };
  orders: UsagePaymentOrder[];
};

export type X402SimQuote = {
  order_id: string;
  grant_id: string;
  subject: string;
  operation: string;
  namespace: string;
  namespace_display: string;
  amount: number;
  currency: string;
  protocol: string;
  network: string;
  payee_address: string;
  status: "pending";
  status_label: string;
};

export type X402SimScenario =
  | "ok"
  | "service_retry"
  | "retry_deliver"
  | "revoked_after_pay"
  | "identity_failed"
  | "payment_failed"
  | "cancel";

export async function getUsageOrders(params?: {
  status?: string;
  page?: number;
  page_size?: number;
}): Promise<UsageOrdersResponse> {
  assertDirectBillingMode();
  const qs = new URLSearchParams();
  if (params?.status) qs.set("status", params.status);
  if (params?.page) qs.set("page", String(params.page));
  if (params?.page_size) qs.set("page_size", String(params.page_size));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const response = await ownerFetch(`/api/v1/billing/usage-orders${suffix}`);
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      extractError(payload, pickLocale(`加载用量与支付订单失败 (${response.status})`, `Failed to load usage & payment orders (${response.status})`))
    );
  }
  return payload.data as UsageOrdersResponse;
}

export async function createX402SimQuote(params: {
  grant_id: string;
  operation?: string;
  project_id?: string;
  query?: string;
}): Promise<X402SimQuote> {
  assertDirectBillingMode();
  const response = await ownerFetch("/api/v1/billing/x402-sim/quote", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(params),
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      extractError(payload, pickLocale(`调用预检未通过 (${response.status})`, `Call pre-check failed (${response.status})`))
    );
  }
  return payload.data as X402SimQuote;
}

export async function executeX402SimOrder(params: {
  order_id: string;
  scenario: X402SimScenario;
  query?: string;
}): Promise<{
  order: UsagePaymentOrder;
  delivered_preview: Record<string, unknown> | null;
}> {
  assertDirectBillingMode();
  const response = await ownerFetch("/api/v1/billing/x402-sim/execute", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(params),
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      extractError(payload, pickLocale(`执行模拟支付失败 (${response.status})`, `Simulated payment execution failed (${response.status})`))
    );
  }
  return payload.data as {
    order: UsagePaymentOrder;
    delivered_preview: Record<string, unknown> | null;
  };
}
