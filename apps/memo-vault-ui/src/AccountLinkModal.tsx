import { useState } from "react";
import type { VaultHealth } from "./api";
import { useI18n } from "./i18n";
import { isActiveGatewayMode, ownerFetch } from "./ownerSession";

interface AccountLinkModalProps {
  user: { id: string; email: string; display_name?: string };
  health: VaultHealth | null;
  onClose: () => void;
}

interface ApprovalResult {
  challenge_id: string;
  legacy_vault_user_id: string;
  legacy_approval_token: string;
  approved_at: string;
  expires_at: string;
  verification_method: string;
}

export default function AccountLinkModal({ user, health, onClose }: AccountLinkModalProps) {
  const { tr } = useI18n();
  const [copiedKey, setCopiedKey] = useState("");
  const [challengeId, setChallengeId] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [approval, setApproval] = useState<ApprovalResult | null>(null);
  const gatewayActive = isActiveGatewayMode();

  async function copyText(key: string, value: string) {
    if (!value) return;
    try {
      await navigator.clipboard.writeText(value);
      setCopiedKey(key);
      window.setTimeout(() => setCopiedKey((cur) => (cur === key ? "" : cur)), 1800);
    } catch {
      setError(tr("复制失败，请手动选中复制。", "Copy failed; please copy manually."));
    }
  }

  async function approveChallenge() {
    const cleanId = challengeId.trim();
    if (!cleanId || busy) return;
    setBusy(true);
    setError("");
    setApproval(null);
    try {
      const response = await ownerFetch("/api/v1/auth/account-link/approve", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ challenge_id: cleanId }),
      });
      const payload = (await response.json().catch(() => ({}))) as Partial<ApprovalResult> & {
        detail?: { message?: string; code?: string } | string;
      };
      if (!response.ok) {
        const detail = payload.detail;
        const msg =
          typeof detail === "string"
            ? detail
            : detail?.message || tr("关联批准失败，请检查 challenge_id 是否正确。", "Approval failed; please check the challenge_id.");
        throw new Error(msg);
      }
      if (!payload.legacy_approval_token) {
        throw new Error(tr("服务端未返回批准令牌。", "Server did not return an approval token."));
      }
      setApproval(payload as ApprovalResult);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      className="project-dialog-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget && !busy) onClose();
      }}
    >
      <section
        className="project-dialog"
        role="dialog"
        aria-modal="true"
        aria-label={tr("账号信息与关联批准", "Account & Gateway Link Approval")}
        style={{ maxWidth: 560 }}
      >
        <h2>{tr("账号信息与关联批准", "Account & Gateway Link Approval")}</h2>
        <p style={{ marginTop: 0, fontSize: 13, color: "var(--muted, #5f6f6a)" }}>
          {tr(
            "以下是当前登录账号与 Vault 租户的三类独立标识，请勿混用。关联到 Gateway 时请使用“登录账号 ID（vault_email_users.id）”。",
            "These are three distinct identifiers for the current session and Vault tenant. Use the Login Account ID (vault_email_users.id) when linking to Gateway.",
          )}
        </p>

        <dl className="receipt-grid" style={{ marginBottom: 16 }}>
          <dt>{tr("登录账号 ID（vault_email_users.id）", "Login Account ID (vault_email_users.id)")}</dt>
          <dd style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
            <code>{user.id}</code>
            <button
              type="button"
              className="secondary-button"
              style={{ padding: "2px 8px", fontSize: 12 }}
              onClick={() => void copyText("account-id", user.id)}
            >
              {copiedKey === "account-id" ? tr("已复制", "Copied") : tr("复制", "Copy")}
            </button>
          </dd>

          <dt>{tr("登录标识（邮箱 / 钱包）", "Login Identifier (Email / Wallet)")}</dt>
          <dd>
            <code style={{ wordBreak: "break-all" }}>{user.email || "—"}</code>
          </dd>

          <dt>{tr("Vault 应用 ID（app_id）", "Vault App ID (app_id)")}</dt>
          <dd>
            <code>{health?.app_id ?? tr("读取中", "Loading")}</code>
          </dd>

          <dt>{tr("内部租户用户 ID（user_id）", "Internal Tenant User ID (user_id)")}</dt>
          <dd>
            <code>{health?.user_id ?? tr("读取中", "Loading")}</code>
          </dd>
        </dl>

        {!gatewayActive ? (
          <div style={{ borderTop: "1px solid var(--border, #e2e8e5)", paddingTop: 14 }}>
            <h3 style={{ margin: "0 0 8px", fontSize: 14 }}>
              {tr("批准 Gateway 历史账号关联", "Approve Gateway Legacy Account Link")}
            </h3>
            <p style={{ margin: "0 0 10px", fontSize: 12, color: "var(--muted, #5f6f6a)" }}>
              {tr(
                "在 Gateway 发起“关联已有 Vault 账号”预览后，粘贴返回的一次性 challenge_id，由当前已登录的 Vault 账号（含纯钱包账号）本人批准生成 legacy_approval_token。",
                "After previewing a legacy account link in Gateway, paste the one-time challenge_id here to issue a legacy_approval_token as the signed-in Vault account holder (including wallet-only accounts).",
              )}
            </p>
            <label>
              {tr("关联挑战编号（challenge_id）", "Link Challenge ID (challenge_id)")}
              <input
                value={challengeId}
                disabled={busy}
                placeholder="alinkc_..."
                onChange={(event) => setChallengeId(event.target.value)}
              />
            </label>
            <div className="actions right" style={{ marginTop: 10 }}>
              <button
                type="button"
                className="primary-button"
                disabled={busy || !challengeId.trim()}
                onClick={() => void approveChallenge()}
              >
                {busy
                  ? tr("批准中…", "Approving…")
                  : tr("批准关联并生成令牌", "Approve & Issue Token")}
              </button>
            </div>
            {approval && (
              <div className="notice success" style={{ marginTop: 12 }}>
                <div style={{ marginBottom: 6 }}>
                  <strong>{tr("已生成一次性批准令牌", "One-time approval token issued")}</strong>
                </div>
                <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                  <code style={{ wordBreak: "break-all" }}>{approval.legacy_approval_token}</code>
                  <button
                    type="button"
                    className="secondary-button"
                    style={{ padding: "2px 8px", fontSize: 12 }}
                    onClick={() => void copyText("approval-token", approval.legacy_approval_token)}
                  >
                    {copiedKey === "approval-token" ? tr("已复制", "Copied") : tr("复制令牌", "Copy Token")}
                  </button>
                </div>
                <div style={{ fontSize: 12, marginTop: 6 }}>
                  {tr("过期时间：", "Expires at: ")}
                  <code>{approval.expires_at}</code>
                </div>
              </div>
            )}
          </div>
        ) : (
          <div className="notice" style={{ marginTop: 8 }}>
            {tr(
              "当前处于 Gateway 统一模式，关联批准请在独立 Vault 登录页面完成。",
              "Currently in Gateway unified mode; approve legacy links from the standalone Vault sign-in view.",
            )}
          </div>
        )}

        {error && (
          <div className="notice error" role="alert" style={{ marginTop: 10 }}>
            {error}
          </div>
        )}

        <div className="actions right" style={{ marginTop: 14 }}>
          <button type="button" className="secondary-button" disabled={busy} onClick={onClose}>
            {tr("关闭", "Close")}
          </button>
        </div>
      </section>
    </div>
  );
}
