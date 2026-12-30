import { useCallback, useEffect, useState } from "react";
import ChatSelect, { type SelectOption } from "./ChatSelect";
import type { ProjectSpace } from "./api";
import {
  executeX402SimOrder,
  getUsageOrders,
  type UsageOrdersResponse,
  type UsagePaymentOrder,
} from "./billingApi";
import { formatOrderStatusLabel, localizeServerText, useI18n } from "./i18n";
import { isActiveGatewayMode } from "./ownerSession";
import GatewayCompatCard from "./GatewayCompatCard";

type BillingPageProps = {
  projects: ProjectSpace[];
  onOpenGrants?: () => void;
};

function formatDateTime(iso: string, dateLocale: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(dateLocale, {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function formatServicePrice(amount: number, currency: string): string {
  return `${Number(amount).toFixed(6).replace(/0+$/, "").replace(/\.$/, "")} ${currency}`;
}

export default function BillingPage({ projects: _projects, onOpenGrants }: BillingPageProps) {
  const { locale, dateLocale, tr } = useI18n();
  const gatewayActive = isActiveGatewayMode();
  const [data, setData] = useState<UsageOrdersResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [page, setPage] = useState(1);
  const [selectedOrder, setSelectedOrder] = useState<UsagePaymentOrder | null>(null);
  const [retryBusy, setRetryBusy] = useState(false);

  const pageSize = 20;

  const statusOptions: SelectOption[] = [
    { value: "", label: tr("全部状态", "All Statuses"), dotColor: "#64748b" },
    { value: "pending", label: tr("待支付", "Pending"), dotColor: "#d97706" },
    { value: "delivered", label: tr("已完成", "Completed"), dotColor: "#16a34a" },
    { value: "settled", label: tr("待重试", "Retry Pending"), dotColor: "#0079f2" },
    { value: "failed", label: tr("支付失败", "Payment Failed"), dotColor: "#dc2626" },
    { value: "settled_undelivered", label: tr("待退款", "Refund Pending"), dotColor: "#ea580c" },
    { value: "cancelled", label: tr("已取消", "Cancelled"), dotColor: "#94a3b8" },
  ];

  const loadOrders = useCallback(async () => {
    if (gatewayActive) {
      setLoading(false);
      setError("");
      return;
    }
    setLoading(true);
    setError("");
    try {
      const result = await getUsageOrders({
        status: statusFilter || undefined,
        page,
        page_size: pageSize,
      });
      setData(result);
    } catch (reason) {
      setError(
        reason instanceof Error
          ? reason.message
          : tr("加载用量与支付数据失败", "Failed to load usage and billing data"),
      );
    } finally {
      setLoading(false);
    }
  }, [statusFilter, page, tr, gatewayActive]);

  useEffect(() => {
    void loadOrders();
  }, [loadOrders]);

  async function handleRetryDeliver(order: UsagePaymentOrder) {
    setRetryBusy(true);
    setError("");
    try {
      const res = await executeX402SimOrder({
        order_id: order.order_id,
        scenario: "retry_deliver",
      });
      setSelectedOrder(res.order);
      await loadOrders();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : tr("重试交付失败", "Delivery retry failed"));
    } finally {
      setRetryBusy(false);
    }
  }

  const pricing = data?.pricing;
  const currency = pricing?.currency ?? "USDT";
  const pricePerCall = pricing?.price_per_call;
  const perCallPrice =
    pricePerCall == null
      ? tr("价格暂不可用", "Pricing unavailable")
      : formatServicePrice(pricePerCall, currency);
  const stats = data?.stats ?? {
    total_orders: 0,
    delivered_orders: 0,
    paid_orders: 0,
    revenue_by_currency: {},
    verified_wallets: 0,
    currency,
  };
  const orders = data?.orders ?? [];
  const pagination = data?.pagination ?? {
    page: 1,
    page_size: pageSize,
    total: 0,
    total_pages: 0,
  };

  if (gatewayActive) {
    return (
      <GatewayCompatCard
        title={tr("用量与支付请在 Gateway 工作台查看", "View usage and billing in the Gateway workspace")}
        description={tr(
          "Gateway 统一模式已在 Gateway Web 提供 /gateway/usage 与 /gateway/billing 页面，本旧直连页面不再请求 /api/v1/billing/* 接口。",
          "Gateway unified mode serves usage and billing at /gateway/usage and /gateway/billing; this legacy direct page no longer requests /api/v1/billing/* endpoints.",
        )}
      />
    );
  }

  return (
    <section className="billing-page">
      {error && (
        <p className="error-banner" role="alert">
          {error}
        </p>
      )}

      <div className="billing-summary-grid">
        <div className="billing-kpi-card">
          <span className="billing-kpi-label">{tr("调用订单", "Call Orders")}</span>
          <strong className="billing-kpi-value">{stats.total_orders.toLocaleString()}</strong>
        </div>
        <div className="billing-kpi-card">
          <span className="billing-kpi-label">{tr("成功交付", "Delivered")}</span>
          <strong className="billing-kpi-value">{stats.delivered_orders.toLocaleString()}</strong>
        </div>
        <div className="billing-kpi-card billing-kpi-accent">
          <span className="billing-kpi-label">{tr("真实收款金额", "Real Payments Collected")}</span>
          <strong className="billing-kpi-value">
            {stats.revenue_by_currency
              ? Object.entries(stats.revenue_by_currency)
                  .sort(([left], [right]) => left.localeCompare(right))
                  .map(([unit, amount]) => formatServicePrice(amount, unit))
                  .join(" / ") || formatServicePrice(0, stats.currency || currency)
              : "—"}
          </strong>
          <small className="billing-kpi-sub">
            {tr("真实支付笔数", "Real Payments")}{" · "}{stats.paid_orders?.toLocaleString() ?? "—"}
          </small>
        </div>
        <div className="billing-kpi-card">
          <span className="billing-kpi-label">{tr("剩余免费调用次数", "Remaining Free Calls")}</span>
          <strong className="billing-kpi-value">10</strong>
        </div>
      </div>

      <section className="billing-panel service-pricing-card" id="service-pricing">
        <div className="service-pricing-heading">
          <h2>{tr("服务价格", "Service Pricing")}</h2>
        </div>
        <p className="service-pricing-intro">
          {tr(
            "您可以免费上传、审核、管理及手动导出自己的记忆。Agent 通过 MCP 自动调用记忆服务时，按服务规则计费。",
            "Uploading, reviewing, managing, and manually exporting your memories on the web is free. Automated Agent calls via MCP are billed according to the service rules below.",
          )}
        </p>

        <div className="service-pricing-plans">
          <div className="service-plan-box">
            <div className="service-plan-label">
              <span className="service-plan-icon" aria-hidden="true">
                <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                  <circle cx="12" cy="8" r="4" />
                  <path d="M4 21v-2a8 8 0 0 1 16 0v2" />
                </svg>
              </span>
              <span>{tr("用户端 · 记忆管理", "User · Memory Management")}</span>
            </div>
            <div className="service-plan-price free">{tr("免费", "Free")}</div>
            <p className="service-plan-desc">
              {tr(
                "数据导入、记忆审核与管理、Memory Pack 手动导出、访问授权与 MCP 配置。",
                "Data imports, memory review & management, manual Memory Pack exports, access grants, and MCP setup.",
              )}
            </p>
          </div>

          <div className="service-plan-box paid">
            <div className="service-plan-label">
              <span className="service-plan-icon paid" aria-hidden="true">
                <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                  <rect x="4" y="7" width="16" height="13" rx="3" />
                  <path d="M12 3v4M8 12h1m6 0h1M9 16h6" />
                </svg>
              </span>
              <span>{tr("Agent 端 · 记忆上下文构建", "Agent · Memory Context Build")}</span>
              <span className="service-paid-unit">{tr("按次计费", "Per-Call")}</span>
            </div>
            <div className="service-plan-price paid">
              {perCallPrice} {pricePerCall != null && <small>{tr("/ 次", "/ call")}</small>}
            </div>
            <p className="service-plan-desc">
              {tr(
                `按次付费 · 每次最多 ${(pricing?.max_tokens_per_call ?? 4000).toLocaleString()} tokens · 价格不含可能产生的额外网络费用。`,
                `Pay per call · Up to ${(pricing?.max_tokens_per_call ?? 4000).toLocaleString()} tokens per call · Excludes potential network gas fees.`,
              )}
            </p>
          </div>
        </div>

        <h3 className="service-section-subtitle">{tr("服务明细", "Service Breakdown")}</h3>
        <div className="service-table-wrap">
          <table className="service-detail-table">
            <thead>
              <tr>
                <th style={{ width: "30%" }}>{tr("服务 / MCP 工具", "Service / MCP Tool")}</th>
                <th style={{ width: "28%" }}>{tr("服务说明", "Description")}</th>
                <th style={{ width: "12%" }}>{tr("计费方式", "Billing Mode")}</th>
                <th style={{ width: "15%" }}>{tr("服务价格", "Price")}</th>
                <th style={{ width: "15%" }}>{tr("开放状态", "Availability")}</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td>
                  <strong>{tr("记忆上下文构建", "Memory Context Build")}</strong>
                  <div className="service-tool-code">build_context</div>
                </td>
                <td>{tr("根据任务构建已授权的记忆上下文", "Build authorized memory context for a task")}</td>
                <td>{tr("按次", "Per call")}</td>
                <td>
                  <strong>
                    {perCallPrice}
                    {pricePerCall != null && tr(" / 次", " / call")}
                  </strong>
                </td>
                <td>
                  <span className="billing-status-badge delivered">
                    {tr("正式计费", "Live Billing")}
                  </span>
                </td>
              </tr>
              <tr>
                <td>
                  <strong>{tr("命名空间查询", "Namespace Discovery")}</strong>
                  <div className="service-tool-code">list_namespaces</div>
                </td>
                <td>{tr("查询可访问的命名空间", "List accessible project namespaces")}</td>
                <td>{tr("免费", "Free")}</td>
                <td>0 {currency}</td>
                <td>
                  <span className="billing-status-badge idle">{tr("免费方案", "Free Tier")}</span>
                </td>
              </tr>
              <tr>
                <td>
                  <strong>{tr("候选记忆提交", "Candidate Memory Proposal")}</strong>
                  <div className="service-tool-code">propose_memory</div>
                </td>
                <td>{tr("提交待用户审核的候选记忆", "Submit candidate memories for user review")}</td>
                <td>{tr("免费（限频）", "Free (Rate-limited)")}</td>
                <td>0 {currency}</td>
                <td>
                  <span className="billing-status-badge idle">{tr("免费方案", "Free Tier")}</span>
                </td>
              </tr>
              <tr>
                <td>
                  <strong>{tr("其他记忆读取服务", "Other Memory Read Tools")}</strong>
                  <div className="service-tool-code">
                    search_memory / get_memory / get_evidence / export_context_pack
                  </div>
                </td>
                <td>{tr("检索、读取、证据查询及自动导出", "Search, direct read, evidence lookup & export")}</td>
                <td>{tr("待定", "TBD")}</td>
                <td>—</td>
                <td>
                  <span className="billing-status-badge idle">
                    {tr("暂未开放正式计费", "Billing Not Enabled")}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div className="service-rules-section">
          <h3 className="service-section-subtitle">{tr("计费规则", "Billing Rules")}</h3>
          <div className="service-rule-meta-grid">
            <div>
              <span>{tr("支付协议", "Payment Protocol")}</span>
              <strong>x402 v2 / Contract</strong>
            </div>
            <div>
              <span>{tr("支付网络", "Network")}</span>
              <strong>BNB Smart Chain</strong>
            </div>
            <div>
              <span>{tr("支付方式", "Payment Wallet")}</span>
              <strong>Binance Agentic Wallet</strong>
            </div>
          </div>
          <div className="service-rule-text-grid">
            <div>
              <strong>{tr("扣费规则", "Charging Policy")}</strong>
              <p>
                {tr(
                  "按有效报价支付；权限预检失败不收费。实际网络及结算费用以支付结果为准。",
                  "Charged per valid quote; failed permission pre-checks incur zero cost. Actual network and settlement fees follow the on-chain receipt.",
                )}
              </p>
            </div>
            <div>
              <strong>{tr("交付异常", "Delivery Exceptions")}</strong>
              <p>
                {tr(
                  "已支付但交付失败，使用原订单重试或按规则退款，不重复收费。",
                  "If delivery fails after settlement, retry idempotently with the original order or request a refund—never double-charged.",
                )}
              </p>
            </div>
          </div>
        </div>

        {onOpenGrants && (
          <div className="service-pricing-footer">
            <button type="button" className="primary-button" onClick={onOpenGrants}>
              {tr("前往配置 Agent", "Configure Agent")}
            </button>
          </div>
        )}
      </section>

      <section className="billing-panel billing-table-panel">
        <div className="billing-table-header">
          <h2>{tr("调用与支付订单", "Usage & Payment Orders")}</h2>
          <div className="actions">
            <button
              type="button"
              className="secondary-button"
              disabled={loading}
              onClick={() => void loadOrders()}
            >
              {tr("刷新", "Refresh")}
            </button>
            {onOpenGrants && (
              <button type="button" className="secondary-button" onClick={onOpenGrants}>
                {tr("前往授权与 MCP", "Go to Auth & MCP")}
              </button>
            )}
          </div>
        </div>

        <div className="usage-order-toolbar">
          <ChatSelect
            label={tr("按订单状态筛选", "Filter by order status")}
            value={statusFilter}
            options={statusOptions}
            placement="below"
            variant="filter"
            placeholder={tr("请选择", "Select")}
            emptyLabel={tr("暂无选项", "No options")}
            icon={
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3" />
              </svg>
            }
            onChange={(next) => {
              setStatusFilter(next);
              setPage(1);
            }}
          />
          {pagination.total > 0 && (
            <span className="usage-order-count-pill">
              {tr(
                `共 ${pagination.total} 条订单`,
                `${pagination.total} ${pagination.total === 1 ? "order" : "orders"}`,
              )}
            </span>
          )}
        </div>

        <div className="billing-table-scroll">
          <table className="billing-table">
            <thead>
              <tr>
                <th>{tr("订单号 / 创建时间", "Order ID / Created At")}</th>
                <th>{tr("授权主体 / Agent ID", "Grant Subject / Agent ID")}</th>
                <th>{tr("服务", "Operation")}</th>
                <th>{tr("报价服务费", "Quoted Fee")}</th>
                <th>{tr("状态", "Status")}</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {loading && orders.length === 0 ? (
                <tr>
                  <td colSpan={6} className="billing-empty-cell">
                    {tr("正在加载调用与支付订单…", "Loading usage & payment orders…")}
                  </td>
                </tr>
              ) : orders.length === 0 ? (
                <tr>
                  <td colSpan={6} className="usage-empty-cell">
                    <div className="usage-empty-box">
                      <span className="usage-empty-icon" aria-hidden="true">
                        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                          <line x1="8" y1="6" x2="21" y2="6" />
                          <line x1="8" y1="12" x2="21" y2="12" />
                          <line x1="8" y1="18" x2="21" y2="18" />
                          <line x1="3" y1="6" x2="3.01" y2="6" />
                          <line x1="3" y1="12" x2="3.01" y2="12" />
                          <line x1="3" y1="18" x2="3.01" y2="18" />
                        </svg>
                      </span>
                      <strong>{tr("暂无订单", "No orders yet")}</strong>
                      <p>
                        {tr(
                          "在授权与 MCP 页面发起 x402 调用，支付验证后自动记录身份。",
                          "Trigger an x402 call from Auth & MCP; verified payer identities are recorded automatically.",
                        )}
                      </p>
                    </div>
                  </td>
                </tr>
              ) : (
                orders.map((ord) => (
                  <tr key={ord.order_id}>
                    <td>
                      <code className="usage-order-id">{ord.order_id}</code>
                      <small className="usage-order-sub">{formatDateTime(ord.created_at, dateLocale)}</small>
                    </td>
                    <td>
                      <strong>{ord.subject}</strong>
                      <small className="usage-order-sub">{ord.agent_id_name || "—"}</small>
                    </td>
                    <td>
                      <code>{ord.operation}</code>
                    </td>
                    <td className="billing-col-cost">
                      <span>{formatServicePrice(ord.amount, ord.currency)}</span>
                    </td>
                    <td>
                      <span className={`billing-status-badge ${ord.status}`}>
                        {formatOrderStatusLabel(ord.status, ord.status_label, locale)}
                      </span>
                      {ord.is_sandbox && (
                        <small className="usage-order-sub">{tr("模拟订单", "Simulated Order")}</small>
                      )}
                    </td>
                    <td>
                      <button
                        type="button"
                        className="secondary-button grant-copy-mini"
                        onClick={() => setSelectedOrder(ord)}
                      >
                        {tr("查看详情", "View Details")}
                      </button>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        {pagination.total_pages > 1 && (
          <div className="billing-pagination">
            <span className="muted">
              {tr(
                `第 ${pagination.page} / ${pagination.total_pages} 页`,
                `Page ${pagination.page} of ${pagination.total_pages}`,
              )}
            </span>
            <div className="actions">
              <button
                type="button"
                className="secondary-button"
                disabled={loading || page <= 1}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
              >
                {tr("上一页", "Previous")}
              </button>
              <button
                type="button"
                className="secondary-button"
                disabled={loading || page >= pagination.total_pages}
                onClick={() => setPage((p) => Math.min(pagination.total_pages, p + 1))}
              >
                {tr("下一页", "Next")}
              </button>
            </div>
          </div>
        )}
      </section>

      {selectedOrder && (
        <div
          className="modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget && !retryBusy) setSelectedOrder(null);
          }}
        >
          <section className="panel x402-sim-dialog" role="dialog" aria-modal="true">
            <h2>
              {tr("调用订单", "Call Order")} · {selectedOrder.order_id}
            </h2>
            <div className="x402-kv-grid">
              <span>{tr("状态", "Status")}</span>
              <span>
                <span className={`billing-status-badge ${selectedOrder.status}`}>
                  {formatOrderStatusLabel(selectedOrder.status, selectedOrder.status_label, locale)}
                </span>
                {selectedOrder.is_sandbox && (
                  <small className="usage-order-sub">{tr("模拟订单", "Simulated Order")}</small>
                )}
              </span>
              <span>{tr("时间", "Time")}</span>
              <span>{formatDateTime(selectedOrder.created_at, dateLocale)}</span>
              <span>Agent</span>
              <code>{selectedOrder.subject}</code>
              <span>Agent ID</span>
              <span>{selectedOrder.agent_id_name || "—"}</span>
              <span>{tr("付款钱包", "Payer Wallet")}</span>
              <code className="agent-wallet-cell">{selectedOrder.payer_wallet || "—"}</code>
              <span>{tr("服务", "Operation")}</span>
              <code>{selectedOrder.operation}</code>
              <span>{tr("命名空间", "Namespace")}</span>
              <code>{selectedOrder.namespace_display || selectedOrder.namespace}</code>
              <span>{tr("报价服务费", "Quoted Fee")}</span>
              <span>{formatServicePrice(selectedOrder.amount, selectedOrder.currency)}</span>
              <span>{tr("实际净支付", "Net Settled")}</span>
              <span>
                {formatServicePrice(selectedOrder.net_amount, selectedOrder.currency)}
              </span>
              <span>{tr("交易 Hash", "Tx Hash")}</span>
              <span className="agent-wallet-cell">
                {selectedOrder.tx_hash ? (
                  selectedOrder.is_sandbox ? (
                    <code>
                      {selectedOrder.tx_hash}
                    </code>
                  ) : (
                    <a
                      href={`https://bscscan.com/tx/${selectedOrder.tx_hash}`}
                      target="_blank"
                      rel="noreferrer"
                      className="billing-tx-link"
                    >
                      {selectedOrder.tx_hash} ↗
                    </a>
                  )
                ) : (
                  "—"
                )}
              </span>
            </div>
            {selectedOrder.failure_reason && (
              <div className="ag-guide-tip">
                {tr("原因说明：", "Reason: ")}
                {localizeServerText(selectedOrder.failure_reason, locale)}
              </div>
            )}
            {selectedOrder.status === "delivered" && (
              <p className="muted">
                {tr(
                  `已交付 ${selectedOrder.delivered_count} 条授权记忆。历史订单不再展示正文。`,
                  `Delivered ${selectedOrder.delivered_count} authorized memories. Historical order logs omit memory content.`,
                )}
              </p>
            )}
            {selectedOrder.status === "settled" && (
              <div className="ag-guide-intro">
                {tr(
                  "已支付，无需再次付款，可使用原订单幂等重试交付。",
                  "Payment settled—no second payment needed. Retry delivery idempotently with this order.",
                )}
              </div>
            )}
            {selectedOrder.status === "settled_undelivered" && (
              <div className="ag-guide-tip">
                {tr(
                  "访问权限失效，拒绝返回记忆上下文；已标记进入待退款处置。",
                  "Access grant is no longer active; memory context delivery refused and marked for refund handling.",
                )}
              </div>
            )}
            <div className="actions right">
              {selectedOrder.status === "settled" && selectedOrder.is_sandbox && (
                <button
                  type="button"
                  className="primary-button"
                  disabled={retryBusy}
                  onClick={() => void handleRetryDeliver(selectedOrder)}
                >
                  {retryBusy ? tr("重试中…", "Retrying…") : tr("重试交付", "Retry Delivery")}
                </button>
              )}
              <button
                type="button"
                className="secondary-button"
                disabled={retryBusy}
                onClick={() => setSelectedOrder(null)}
              >
                {tr("关闭", "Close")}
              </button>
            </div>
          </section>
        </div>
      )}
    </section>
  );
}
