import { pickLocale } from './i18n';
import { isActiveGatewayMode, ownerFetch } from './ownerSession';
import {
  gatewayCallGateway,
  gatewayCreateGrant,
  gatewayCreatePackDraft,
  gatewayDeleteGrant,
  gatewayGatewayStatus,
  gatewayGetGrantAudit,
  gatewayGetGrantCredential,
  gatewayListGrants,
  gatewayPauseGateway,
  gatewayRevokeGrant,
  gatewayRotateGrant,
  gatewayVerifyGrantToken,
} from './gatewayAdapter';
import type { PackKind, PackExportRequest } from './api';

export type GrantMode = 'live_scope' | 'approved_pack';
export type GatewayOperation = 'search_memory' | 'get_memory' | 'get_evidence' | 'build_context' | 'get_pack_info' | 'read_memory_pack';
export interface GrantInput {
  subject: string; purpose: string; mode: GrantMode; project_ids: string[]; kinds: PackKind[];
  operations: GatewayOperation[]; expires_in_hours: number; token_budget: number;
  evidence_mode: 'none' | 'id' | 'snippet'; requests_per_minute: number;
  confirm_transfer: boolean; confirm_future_allow: boolean; draft_id?: string; payment_order_id?: string;
}
export interface GrantPaymentReceipt {
  order_id: string; tx_hash: string; amount_usdc: number; currency: string; payer_wallet: string; sandbox_mode: boolean;
}
export interface Grant extends GrantInput {
  id: string; last_used_at?: string | null; version: number; fingerprint: string; created_at: string; expires_at: string;
  status: 'active' | 'revoked' | 'expired' | 'consumed' | 'stale'; pack_id: string | null; token?: string;
  payment?: GrantPaymentReceipt;
}
export interface FixedDraft {
  draft_id: string; project_ids: string[]; kinds: PackKind[]; token_budget: number; evidence_mode: 'none' | 'id';
  included_count: number; estimated_tokens?: number; unit_price_per_1k?: number; amount_usdc?: number;
  currency?: string; require_payment?: boolean; sandbox_mode?: boolean;
}
export interface GatewayStatus { paused: boolean; gateway_url: string; everos_online: boolean; gateway_online?: boolean; }
export interface GatewayGrantPage { items: Grant[]; total: number; limit: number; offset: number; }
export interface AuditRow { id: string; operation: string; transport: string; created_at: string; outcome: string; reason: string | null; metadata_json?: string; }
async function request<T>(path: string, method = 'GET', body?: unknown, requestKey?: string): Promise<T> {
  const response = await ownerFetch(`/api/v1${path}`, { method, headers: { 'Content-Type': 'application/json', ...(requestKey ? { 'Idempotency-Key': requestKey } : {}) }, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
  const contentType = response.headers.get('content-type') ?? '';
  if (!contentType.includes('json')) throw new Error(pickLocale(`Vault API 返回了非 JSON 响应（HTTP ${response.status}），请检查服务日志或代理。`, `Vault API returned a non-JSON response (HTTP ${response.status}). Check service logs or proxy.`));
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : result.detail?.message ?? `HTTP ${response.status}`);
  return result.data as T;
}
export async function listGrants(bucket: 'all' | 'active' | 'history', limit: number, offset: number): Promise<GatewayGrantPage> {
  if (isActiveGatewayMode()) return gatewayListGrants(bucket, limit, offset);
  const response = await request<unknown>(`/grants?bucket=${bucket}&limit=${limit}&offset=${offset}`);
  // Older Vault processes return a bare array and ignore pagination parameters.
  if (Array.isArray(response)) {
    const all = response as Grant[];
    const matching = bucket === 'all' ? all : all.filter(grant => bucket === 'active'
      ? grant.status === 'active' : grant.status !== 'active');
    return { items: matching.slice(offset, offset + limit), total: matching.length, limit, offset };
  }
  if (response && typeof response === 'object') {
    const page = response as Partial<GatewayGrantPage>;
    if (Array.isArray(page.items) && Number.isFinite(page.total)) {
      return { items: page.items, total: page.total!, limit: page.limit ?? limit, offset: page.offset ?? offset };
    }
  }
  throw new Error(pickLocale('授权列表响应格式无效，请刷新 Vault 服务后重试。', 'Invalid grant list response format. Restart Vault service and retry.'));
}
export const getGrantCredential = (id: string) => isActiveGatewayMode() ? gatewayGetGrantCredential(id) : request<{ token: string }>(`/grants/${encodeURIComponent(id)}/credential`, 'POST');
export const verifyGrantToken = (id: string, token: string) => isActiveGatewayMode() ? gatewayVerifyGrantToken(id, token) : request<{ matches: boolean }>(`/grants/${encodeURIComponent(id)}/verify-token`, 'POST', { token });
export const gatewayStatus = () => isActiveGatewayMode() ? gatewayGatewayStatus() : request<GatewayStatus>('/gateway/status');
export const pauseGateway = (paused: boolean) => isActiveGatewayMode() ? gatewayPauseGateway(paused) : request<{ paused: boolean }>(`/gateway/${paused ? 'pause' : 'resume'}`, 'POST');
export const createGrant = (body: GrantInput, requestKey: string) => isActiveGatewayMode() ? gatewayCreateGrant(body, requestKey) : request<Grant>('/grants', 'POST', body, requestKey);
export const revokeGrant = (id: string) => isActiveGatewayMode() ? gatewayRevokeGrant(id) : request(`/grants/${encodeURIComponent(id)}`, 'DELETE');
export const deleteGrant = (id: string) => isActiveGatewayMode() ? gatewayDeleteGrant(id) : request(`/grants/${encodeURIComponent(id)}/permanent`, 'DELETE');
export const rotateGrant = (id: string) => isActiveGatewayMode() ? gatewayRotateGrant(id) : request<Grant>(`/grants/${encodeURIComponent(id)}/rotate`, 'POST');
export const getGrantAudit = (id: string) => isActiveGatewayMode() ? gatewayGetGrantAudit(id) : request<AuditRow[]>(`/grants/${encodeURIComponent(id)}/audit`);
export async function createPackDraft(body: PackExportRequest): Promise<FixedDraft> {
  if (isActiveGatewayMode()) return gatewayCreatePackDraft(body);
  const result = await request<{
    draft_id: string; included_count: number; project_ids: string[];
    estimated_tokens?: number; unit_price_per_1k?: number; amount_usdc?: number;
    currency?: string; require_payment?: boolean; sandbox_mode?: boolean;
  }>('/grants/pack-drafts', 'POST', body);
  if (body.evidence_mode !== 'none' && body.evidence_mode !== 'id') throw new Error('Unsupported evidence mode');
  return { ...result, kinds: body.kinds, token_budget: body.token_budget, evidence_mode: body.evidence_mode };
}
export async function callGateway(token: string, operation: GatewayOperation, body: Record<string, unknown>, signal?: AbortSignal, grantId?: string) {
  if (isActiveGatewayMode()) return gatewayCallGateway(token, operation, body, signal, grantId);
  const response = await ownerFetch('/api/v1/gateway/test', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
    body: JSON.stringify({ token, operation, body }),
  });
  const envelope = await response.json();
  if (!response.ok) throw new Error(envelope?.detail?.message ?? envelope?.detail ?? pickLocale(`请求失败 (${response.status})`, `Request failed (${response.status})`));
  return envelope.data as { ok: boolean; status: number; receipt: string | null; result: unknown };
}
