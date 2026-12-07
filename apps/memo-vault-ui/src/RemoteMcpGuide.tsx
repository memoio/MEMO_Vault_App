import { useState } from 'react';
import type { Grant } from './gatewayApi';
import { useI18n } from './i18n';

type Client = 'claude' | 'codex' | 'cursor' | 'vscode' | 'desktop' | 'other';

function configuration(client: Client, url: string, token: string): string {
  if (client === 'claude') return `claude mcp add --transport http memo-vault ${url} \\\n  --header "Authorization: Bearer ${token}"`;
  if (client === 'codex') return `[mcp_servers.memo-vault]\nurl = ${JSON.stringify(url)}\nhttp_headers = { Authorization = ${JSON.stringify(`Bearer ${token}`)} }`;
  if (client === 'desktop') return JSON.stringify({ mcpServers: { 'memo-vault': { command: 'npx', args: ['-y', 'mcp-remote', url, '--header', 'Authorization:${MEMO_VAULT_AUTH}'], env: { MEMO_VAULT_AUTH: `Bearer ${token}` } } } }, null, 2);
  const server = { url, headers: { Authorization: `Bearer ${token}` } };
  return JSON.stringify(client === 'vscode' ? { servers: { 'memo-vault': { type: 'http', ...server } } } : { mcpServers: { 'memo-vault': server } }, null, 2);
}

export default function RemoteMcpGuide({ grant, url, revealedToken }: { grant: Grant | undefined; url: string; revealedToken?: string }) {
  const { tr } = useI18n();
  const [client, setClient] = useState<Client>('claude');
  const [copyError, setCopyError] = useState('');
  const clients: { id: Client; name: string }[] = [
    { id: 'claude', name: 'Claude Code' }, { id: 'codex', name: 'Codex' },
    { id: 'cursor', name: 'Cursor' }, { id: 'vscode', name: 'VS Code' },
    { id: 'desktop', name: 'Claude Desktop' }, { id: 'other', name: tr('其他客户端', 'Other Clients') },
  ];
  async function copy(value: string) {
    try { await navigator.clipboard.writeText(value); setCopyError(''); }
    catch { setCopyError(tr('复制失败，请检查浏览器剪贴板权限。', 'Copy failed. Please check clipboard permissions.')); }
  }
  const credential = revealedToken ?? '';
  const display = configuration(client, url, credential ? `mv_••••••••••••${credential.slice(-4)}` : '<YOUR_TOKEN>');
  const full = configuration(client, url, credential);
  const copyReady = !!grant && grant.status === 'active' && !!credential;
  const example = grant?.mode === 'approved_pack'
    ? tr(
        '读取我已授权的 Memory Agent Vault 记忆包并整理关键上下文；如触发 x402 计费，请先告知我金额，获我同意后调用 Agentic Wallet 完成支付。',
        'Read my authorized Memory Agent Vault Memory Pack and summarize key context. If x402 payment is required, show me the fee first and pay via Agentic Wallet after my approval.',
      )
    : tr(
        '请使用已配置的 Memory Agent Vault MCP，构建与当前项目相关的记忆上下文；若需要付费，请先展示价格与收款方，获得我同意后再支付。',
        'Use the configured Memory Agent Vault MCP to build memory context relevant to the current project. If payment is required, display the price and recipient first and pay after my approval.',
      );
  const clientName = clients.find(item => item.id === client)?.name ?? tr('客户端', 'Client');
  const details: Record<Client, { title: string; intro: string; steps: string[]; verify: string }> = {
    claude: {
      title: tr('确认授权与 Token', 'Confirm Grant & Token'),
      intro: tr('无需浏览器登录；Token 已写入请求头。', 'No browser login required; the token is passed in the request header.'),
      steps: [
        tr('在 Claude Code 会话中输入 /mcp', 'Type /mcp inside a Claude Code session'),
        tr('列表中找到 memo-vault，检查连接状态', 'Find memo-vault in the list and verify connection status'),
        tr('如使用项目级配置，按提示批准该服务器', 'Approve the server when prompted for project-scoped config'),
      ],
      verify: tr('在终端运行命令检查服务器；若连接失败，请检查 Vault、网关及 MCP 服务。', 'Run the command in your terminal to inspect servers; if connection fails, check Vault, Gateway, and MCP services.'),
    },
    codex: {
      title: tr('重启会话并确认', 'Restart Session & Verify'),
      intro: tr('保存配置后重新打开 Codex 会话。', 'Reopen your Codex session after saving the configuration.'),
      steps: [
        tr('重新打开 Codex CLI 或 IDE 插件会话', 'Reopen Codex CLI or IDE extension session'),
        tr('在会话中输入 /mcp，检查 memo-vault', 'Type /mcp in the session and inspect memo-vault'),
        tr('查看工具列表中该授权允许的操作', 'Verify the allowed operations listed for this grant'),
      ],
      verify: tr('在终端运行命令，确认 memo-vault 已列出并启用。', 'Run the CLI command to confirm memo-vault is listed and enabled.'),
    },
    cursor: {
      title: tr('在 Cursor 中启用', 'Enable in Cursor'),
      intro: tr('保存配置后，在 Cursor 中检查服务器状态。', 'Check the MCP server status in Cursor after saving.'),
      steps: [
        tr('打开 Cursor 设置 → MCP（Tools & MCP）', 'Open Cursor Settings → Tools & MCP'),
        tr('找到并启用 memo-vault', 'Locate and enable memo-vault'),
        tr('确认连接状态及可用工具', 'Verify connection status and available tools'),
      ],
      verify: tr('在 Agent 对话中提问；首次调用工具时按客户端提示确认。', 'Ask a question in Agent chat and approve the first tool call when prompted.'),
    },
    vscode: {
      title: tr('启动服务器并确认', 'Start Server & Verify'),
      intro: tr('在 VS Code 中启动 MCP 服务器。', 'Start the MCP server inside VS Code.'),
      steps: [
        tr('打开 mcp.json，点击 memo-vault 上方的“启动”', 'Open mcp.json and click "Start" above memo-vault'),
        tr('或通过命令面板运行 MCP: List Servers 查看状态', 'Or run "MCP: List Servers" from the Command Palette'),
        tr('在 Copilot Chat 中切到 Agent 模式，检查工具列表', 'Switch Copilot Chat to Agent mode and inspect the tools list'),
      ],
      verify: tr('在 Agent 模式下提问；首次调用工具时按提示确认。', 'Send a prompt in Agent mode and confirm the tool call when asked.'),
    },
    desktop: {
      title: tr('重启并确认', 'Restart & Verify'),
      intro: tr('保存后完全退出并重新打开 Claude Desktop。', 'Quit Claude Desktop completely and relaunch after saving.'),
      steps: [
        tr('完全退出 Claude Desktop（包括托盘或菜单栏）后重新打开', 'Fully quit Claude Desktop (including tray/menu bar) and reopen'),
        tr('在设置中查看 memo-vault 的运行状态', 'Check memo-vault status in Settings'),
        tr('检查对话输入框的工具菜单', 'Inspect the tools menu in the chat input bar'),
      ],
      verify: tr('在新对话中提问；首次调用工具时按提示允许。', 'Start a new chat and allow the tool call when prompted.'),
    },
    other: {
      title: tr('填入服务地址与 Token', 'Configure Endpoint & Token'),
      intro: tr('服务地址和认证请求头均需配置，Token 不要放入 URL。', 'Configure both endpoint URL and Authorization header—never put the token in the URL.'),
      steps: [
        tr('传输方式：Streamable HTTP', 'Transport: Streamable HTTP'),
        `${tr('服务地址：', 'Endpoint URL: ')}${url}`,
        tr('请求头：Authorization: Bearer 加上该授权的 Token', 'Header: Authorization: Bearer <grant_token>'),
      ],
      verify: tr('刷新客户端工具列表，检查 memo-vault 提供的工具。', 'Refresh your client tool list and check the tools exposed by memo-vault.'),
    },
  };
  const detail = details[client];
  return <div className="remote-mcp-guide">
    <p className="muted">{tr('选择客户端，按步骤添加服务并验证连接。凭证决定实际授权范围。', 'Choose your AI client and follow the steps to add and verify the MCP server. The token determines the authorized scope.')}</p>
    <div className="remote-client-tabs" role="group" aria-label={tr('选择 MCP 客户端', 'Select MCP client')}>{clients.map(item => <button key={item.id} type="button" aria-pressed={client === item.id} className={client === item.id ? 'primary-button' : 'secondary-button'} onClick={() => setClient(item.id)}>{item.name}</button>)}</div>
    {!grant ? <p>{tr('请先选择授权。', 'Select a grant first.')}</p> : <>
      {grant.status !== 'active' && <p className="notice warning">{tr('当前授权未生效，请选择有效授权。', 'Selected grant is not active. Please choose an active grant.')}</p>}
      {!credential && grant.status === 'active' && <p className="remote-token-hint">{tr('此授权创建于旧版本。请在连接测试中输入已保存的凭证，或更换凭证；验证后即可自动使用。', 'This grant was created in an earlier version. Paste your saved token in Connection Test or rotate the token to auto-fill.')}</p>}
      {copyError && <p className="remote-copy-error" role="alert">{copyError}</p>}
      <ol className="remote-mcp-steps">
        <li><h3>{tr('添加 MCP Server', 'Add MCP Server')}</h3><p>{client === 'claude' ? tr('在终端运行命令，通过 HTTP 连接远程 MCP 服务。默认仅当前项目生效；可加 --scope user 对所有项目生效。', 'Run this command in your terminal to connect via HTTP. Scoped to the current project by default; add --scope user for global access.') : client === 'codex' ? tr('将以下配置追加到 ~/.codex/config.toml（项目级为 .codex/config.toml）；CLI 和 IDE 插件共用该配置。', 'Append the snippet below to ~/.codex/config.toml (or .codex/config.toml per project); shared by CLI and IDE extension.') : client === 'cursor' ? tr('将以下配置合并到 ~/.cursor/mcp.json 或项目的 .cursor/mcp.json。', 'Merge the configuration below into ~/.cursor/mcp.json or .cursor/mcp.json.') : client === 'vscode' ? tr('将以下配置合并到项目的 .vscode/mcp.json。', 'Merge the configuration below into .vscode/mcp.json in your workspace.') : client === 'desktop' ? tr('安装 Node.js，并将以下配置合并到 Claude Desktop 配置文件；这里使用 mcp-remote 桥接。', 'Ensure Node.js is installed and merge the config below into your Claude Desktop config file (bridged via mcp-remote).') : tr('在支持 Streamable HTTP 和自定义请求头的客户端中填写以下配置。', 'Use the configuration below in any MCP client supporting Streamable HTTP and custom headers.')}</p>
          <div className="remote-mcp-code"><pre>{display}</pre><button className="secondary-button" disabled={!copyReady} onClick={() => void copy(full)}>{tr('复制', 'Copy')}</button></div>
          <small className="muted">{tr('复制内容包含完整凭证，请保存在私密位置，勿提交到代码仓库。', 'Copied config contains your full secret token—store it privately and never commit it to git.')}</small>
        </li>
        <li><h3>{detail.title}</h3><p>{detail.intro}</p><strong>{tr('你将看到', 'What to expect')}</strong><ol>{detail.steps.map(step => <li key={step}>{step}</li>)}</ol></li>
        <li><h3>{tr('验证连接', 'Verify Connection')}</h3><p>{detail.verify}</p>{(client === 'claude' || client === 'codex') && <div className="remote-mcp-code"><pre>{client === 'claude' ? 'claude mcp list' : 'codex mcp list'}</pre><button className="secondary-button" onClick={() => void copy(client === 'claude' ? 'claude mcp list' : 'codex mcp list')}>{tr('复制', 'Copy')}</button></div>}
          <div className="remote-mcp-example"><strong>{tr(`在 ${clientName} 中试试`, `Try in ${clientName}`)}</strong><p>{example}</p><button className="secondary-button" onClick={() => void copy(example)}>{tr('复制', 'Copy')}</button></div>
        </li>
      </ol>
    </>}
  </div>;
}
