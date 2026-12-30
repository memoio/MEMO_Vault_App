import { useI18n } from "./i18n";
import { gatewayBaseUrl, switchToDirectVault } from "./ownerSession";

export default function GatewayCompatCard({
  title,
  description,
}: {
  title: string;
  description: string;
}) {
  const { tr } = useI18n();
  const base = gatewayBaseUrl();
  const links = [
    { href: `${base}/vault`, label: tr("Gateway 记忆工作台", "Gateway Memory Workspace") },
    { href: `${base}/gateway/usage`, label: tr("Gateway 用量", "Gateway Usage") },
    { href: `${base}/gateway/billing`, label: tr("Gateway 支付与账单", "Gateway Billing") },
  ];
  return (
    <section className="workspace gateway-compat-card" style={{ padding: "24px" }}>
      <div
        className="panel"
        style={{
          maxWidth: 760,
          margin: "0 auto",
          padding: "24px",
          borderRadius: 12,
          border: "1px solid #dce3ec",
          background: "#ffffff",
        }}
      >
        <h2 style={{ marginTop: 0 }}>{title}</h2>
        <p>{description}</p>
        <p style={{ color: "#4a5568", lineHeight: 1.7 }}>
          {tr(
            "当前处于 Gateway 统一访问模式。该旧版页面没有对应的 Gateway 协议，因此不会向直连 Vault 发送请求。请前往 Gateway 对应工作台页面，或切换到直连 Vault 使用旧版功能。",
            "You are running in Gateway unified access mode. This legacy page has no matching Gateway protocol, so no request is sent to direct Vault. Use the Gateway workspace pages below, or switch to direct Vault to use the legacy feature.",
          )}
        </p>
        <ul style={{ paddingLeft: 20, lineHeight: 2 }}>
          {links.map((link) => (
            <li key={link.href}>
              <a href={link.href} target="_blank" rel="noreferrer">
                {link.label} ↗
              </a>
            </li>
          ))}
        </ul>
        <div className="actions" style={{ marginTop: 16 }}>
          <button type="button" className="primary-button" onClick={() => switchToDirectVault()}>
            {tr("切换到直连 Vault 使用旧版功能", "Switch to direct Vault to use the legacy feature")}
          </button>
        </div>
      </div>
    </section>
  );
}
