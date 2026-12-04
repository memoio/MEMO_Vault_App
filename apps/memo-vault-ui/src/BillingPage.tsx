import { useCallback, useEffect, useState } from "react";
import ChatSelect, { type SelectOption } from "./ChatSelect";
import type { ProjectSpace } from "./api";
import {
  executeX402SimOrder,
  getUsageOrders,
  type UsageOrdersResponse,
  type UsagePaymentOrder,
} from "./billingApi";

type BillingPageProps = {
  projects: ProjectSpace[];
  onOpenGrants?: () => void;
};

const COMMON_ORDER_STATUSES: SelectOption[] = [
  { value: "", label: "全部状态", dotColor: "#64748b" },
  { value: "pending", label: "待支付", dotColor: "#d97706" },
  { value: "delivered", label: "已完成", dotColor: "#16a34a" },
  { value: "settled", label: "待重试", dotColor: "#2563eb" },
  { value: "failed", label: "支付失败", dotColor: "#dc2626" },
  { value: "settled_undelivered", label: "待退款", dotColor: "#ea580c" },
  { value: "cancelled", label: "已取消", dotColor: "#94a3b8" },
];

function formatDateTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("zh-CN", {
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
  const [data, setData] = useState<UsageOrdersResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [page, setPage] = useState(1);
  const [selectedOrder, setSelectedOrder] = useState<UsagePaymentOrder | null>(null);
  const [retryBusy, setRetryBusy] = useState(false);

  const pageSize = 20;

  const loadOrders = useCallback(async () => {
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
      setError(reason instanceof Error ? reason.message : "加载用量与支付数据失败");
    } finally {
      setLoading(false);
    }
  }, [statusFilter, page]);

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
      setError(reason instanceof Error ? reason.message : "重试交付失败");
    } finally {
      setRetryBusy(false);
    }
  }

  const pricing = data?.pricing;
  const currency = pricing?.currency ?? "USDT";
  const pricePerCall = pricing?.price_per_call;
  const perCallPrice = pricePerCall == null ? "价格暂不可用" : formatServicePrice(pricePerCall, currency);
  const sandboxMode = pricing?.sandbox_mode ?? false;
  const stats = data?.stats ?? {
    total_orders: 0,
    delivered_orders: 0,
    total_revenue: 0,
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

  return (
    <section className="billing-page">
      {sandboxMode && (
        <div className="usage-info-banner">
          当前处于本地沙盒演示模式 · 身份核验、报价与结算均在本地模拟执行，不扣取真实链上资金。
        </div>
      )}

      {error && (
        <p className="error-banner" role="alert">
          {error}
        </p>
      )}

      {/* 顶部 4 个核心汇总卡片（对照图 3） */}
      <div className="billing-summary-grid">
        <div className="billing-kpi-card">
          <span className="billing-kpi-label">调用订单</span>
          <strong className="billing-kpi-value">{stats.total_orders.toLocaleString()}</strong>
        </div>
        <div className="billing-kpi-card">
          <span className="billing-kpi-label">成功交付</span>
          <strong className="billing-kpi-value">{stats.delivered_orders.toLocaleString()}</strong>
        </div>
        <div className="billing-kpi-card billing-kpi-accent">
          <span className="billing-kpi-label">{sandboxMode ? "已收服务费（模拟）" : "已收服务费"}</span>
          <strong className="billing-kpi-value">{formatServicePrice(stats.total_revenue, stats.currency || currency)}</strong>
        </div>
        <div className="billing-kpi-card">
          <span className="billing-kpi-label">已验证付款地址</span>
          <strong className="billing-kpi-value">{stats.verified_wallets.toLocaleString()}</strong>
        </div>
      </div>

      {/* 中部：完整服务价格与计费规则说明卡片（对照图 3 & 图 4） */}
      <section className="billing-panel service-pricing-card" id="service-pricing">
        <div className="service-pricing-heading">
          <h2>服务价格</h2>
          <span className="service-pricing-tag">Hackathon · 示例定价</span>
        </div>
        <p className="service-pricing-intro">
          您可以免费上传、审核、管理及手动导出自己的记忆。Agent 通过 MCP 自动调用记忆服务时，按服务规则计费。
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
              <span>用户端 · 网页操作</span>
            </div>
            <div className="service-plan-price free">免费</div>
            <p className="service-plan-desc">
              数据导入、记忆审核与管理、Memory Pack 手动导出、访问授权与 MCP 配置。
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
              <span>Agent 端 · 记忆上下文构建</span>
              <span className="service-paid-unit">按次计费</span>
            </div>
            <div className="service-plan-price paid">
              {perCallPrice} {pricePerCall != null && <small>/ 次</small>}
            </div>
            <p className="service-plan-desc">
              按次付费 · 每次最多 {(pricing?.max_tokens_per_call ?? 4000).toLocaleString()} tokens · 价格不含可能产生的额外网络费用。
            </p>
          </div>
        </div>

        <h3 className="service-section-subtitle">服务明细</h3>
        <div className="service-table-wrap">
          <table className="service-detail-table">
            <thead>
              <tr>
                <th style={{ width: "30%" }}>服务 / MCP 工具</th>
                <th style={{ width: "28%" }}>服务说明</th>
                <th style={{ width: "12%" }}>计费方式</th>
                <th style={{ width: "15%" }}>服务价格</th>
                <th style={{ width: "15%" }}>开放状态</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td>
                  <strong>记忆上下文构建</strong>
                  <div className="service-tool-code">build_context</div>
                </td>
                <td>根据任务构建已授权的记忆上下文</td>
                <td>按次</td>
                <td>
                  <strong>{perCallPrice}{pricePerCall != null && " / 次"}</strong>
                </td>
                <td>
                  <span className="billing-status-badge delivered">付费演示</span>
                </td>
              </tr>
              <tr>
                <td>
                  <strong>命名空间查询</strong>
                  <div className="service-tool-code">list_namespaces</div>
                </td>
                <td>查询可访问的命名空间</td>
                <td>免费</td>
                <td>0 {currency}</td>
                <td>
                  <span className="billing-status-badge idle">免费方案</span>
                </td>
              </tr>
              <tr>
                <td>
                  <strong>候选记忆提交</strong>
                  <div className="service-tool-code">propose_memory</div>
                </td>
                <td>提交待用户审核的候选记忆</td>
                <td>免费（限频）</td>
                <td>0 {currency}</td>
                <td>
                  <span className="billing-status-badge idle">免费方案</span>
                </td>
              </tr>
              <tr>
                <td>
                  <strong>其他记忆读取服务</strong>
                  <div className="service-tool-code">
                    search_memory / get_memory / get_evidence / export_context_pack
                  </div>
                </td>
                <td>检索、读取、证据查询及自动导出</td>
                <td>待定</td>
                <td>—</td>
                <td>
                  <span className="billing-status-badge idle">暂未开放正式计费</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div className="service-rules-section">
          <h3 className="service-section-subtitle">计费规则</h3>
          <div className="service-rule-meta-grid">
            <div>
              <span>支付协议</span>
              <strong>{sandboxMode ? "x402 v2（模拟）" : "x402 v2"}</strong>
            </div>
            <div>
              <span>支付网络</span>
              <strong>BNB Smart Chain</strong>
            </div>
            <div>
              <span>支付方式</span>
              <strong>Binance Agentic Wallet</strong>
            </div>
          </div>
          <div className="service-rule-text-grid">
            <div>
              <strong>扣费规则</strong>
              <p>按有效报价支付；权限预检失败不收费。实际网络及结算费用以支付结果为准。</p>
            </div>
            <div>
              <strong>交付异常</strong>
              <p>已支付但交付失败，使用原订单重试或按规则退款，不重复收费。</p>
            </div>
          </div>
        </div>

        <div className="service-pricing-footer">
          <p>
            当前为演示价格，正式服务以服务端有效报价为准。其他读取工具保留原有连接测试，不代表正式免费开放。支付不扩大数据访问授权。
          </p>
          {onOpenGrants && (
            <button type="button" className="primary-button" onClick={onOpenGrants}>
              前往配置 Agent
            </button>
          )}
        </div>
      </section>

      {/* 底部：调用与支付订单卡片（对照图 4 & 图 5 精简状态） */}
      <section className="billing-panel billing-table-panel">
        <div className="billing-table-header">
          <h2>调用与支付订单</h2>
          <div className="actions">
            <button
              type="button"
              className="secondary-button"
              disabled={loading}
              onClick={() => void loadOrders()}
            >
              刷新
            </button>
            {onOpenGrants && (
              <button type="button" className="secondary-button" onClick={onOpenGrants}>
                前往授权与 MCP
              </button>
            )}
          </div>
        </div>

        <div className="usage-order-toolbar">
          <ChatSelect
            label="按订单状态筛选"
            value={statusFilter}
            options={COMMON_ORDER_STATUSES}
            placement="below"
            variant="filter"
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
            <span className="usage-order-count-pill">共 {pagination.total} 条订单</span>
          )}
        </div>

        <div className="billing-table-scroll">
          <table className="billing-table">
            <thead>
              <tr>
                <th>订单 / 时间</th>
                <th>Agent / Agent ID</th>
                <th>服务</th>
                <th>报价服务费</th>
                <th>状态</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {loading && orders.length === 0 ? (
                <tr>
                  <td colSpan={6} className="billing-empty-cell">
                    正在加载调用与支付订单…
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
                      <strong>暂无订单</strong>
                      <p>在授权与 MCP 页面发起模拟 x402 调用，支付验证后自动记录身份。</p>
                    </div>
                  </td>
                </tr>
              ) : (
                orders.map((ord) => (
                  <tr key={ord.order_id}>
                    <td>
                      <code className="usage-order-id">{ord.order_id}</code>
                      <small className="usage-order-sub">{formatDateTime(ord.created_at)}</small>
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
                        {ord.status_label}
                      </span>
                    </td>
                    <td>
                      <button
                        type="button"
                        className="secondary-button grant-copy-mini"
                        onClick={() => setSelectedOrder(ord)}
                      >
                        查看详情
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
              第 {pagination.page} / {pagination.total_pages} 页
            </span>
            <div className="actions">
              <button
                type="button"
                className="secondary-button"
                disabled={loading || page <= 1}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
              >
                上一页
              </button>
              <button
                type="button"
                className="secondary-button"
                disabled={loading || page >= pagination.total_pages}
                onClick={() => setPage((p) => Math.min(pagination.total_pages, p + 1))}
              >
                下一页
              </button>
            </div>
          </div>
        )}
      </section>

      {/* 订单详情弹窗 */}
      {selectedOrder && (
        <div
          className="modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget && !retryBusy) setSelectedOrder(null);
          }}
        >
          <section className="panel x402-sim-dialog" role="dialog" aria-modal="true">
            <h2>调用订单 · {selectedOrder.order_id}</h2>
            <div className="x402-kv-grid">
              <span>状态</span>
              <span>
                <span className={`billing-status-badge ${selectedOrder.status}`}>
                  {selectedOrder.status_label}
                </span>
              </span>
              <span>时间</span>
              <span>{formatDateTime(selectedOrder.created_at)}</span>
              <span>Agent</span>
              <code>{selectedOrder.subject}</code>
              <span>Agent ID</span>
              <span>{selectedOrder.agent_id_name || "—"}</span>
              <span>付款钱包</span>
              <code className="agent-wallet-cell">{selectedOrder.payer_wallet || "—"}</code>
              <span>服务</span>
              <code>{selectedOrder.operation}</code>
              <span>命名空间</span>
              <code>{selectedOrder.namespace_display || selectedOrder.namespace}</code>
              <span>报价服务费</span>
              <span>{formatServicePrice(selectedOrder.amount, selectedOrder.currency)}</span>
              <span>实际净支付</span>
              <span>
                {formatServicePrice(selectedOrder.net_amount, selectedOrder.currency)}
                {selectedOrder.is_sandbox ? "（模拟）" : ""}
              </span>
              <span>交易 Hash</span>
              <span className="agent-wallet-cell">
                {selectedOrder.tx_hash ? (
                  selectedOrder.is_sandbox ? (
                    <code>{selectedOrder.tx_hash}（模拟）</code>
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
              <div className="ag-guide-tip">原因说明：{selectedOrder.failure_reason}</div>
            )}
            {selectedOrder.status === "delivered" && (
              <p className="muted">
                已交付 {selectedOrder.delivered_count} 条授权记忆。历史订单不再展示正文。
              </p>
            )}
            {selectedOrder.status === "settled" && (
              <div className="ag-guide-intro">
                已支付，无需再次付款，可使用原订单幂等重试交付。
              </div>
            )}
            {selectedOrder.status === "settled_undelivered" && (
              <div className="ag-guide-tip">
                访问权限失效，拒绝返回记忆上下文；已标记进入待退款处置。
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
                  {retryBusy ? "重试中…" : "重试交付"}
                </button>
              )}
              <button
                type="button"
                className="secondary-button"
                disabled={retryBusy}
                onClick={() => setSelectedOrder(null)}
              >
                关闭
              </button>
            </div>
          </section>
        </div>
      )}
    </section>
  );
}
