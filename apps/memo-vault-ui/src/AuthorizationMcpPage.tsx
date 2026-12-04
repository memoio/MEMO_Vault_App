import RemoteMcpGuide from './RemoteMcpGuide';
import { useEffect, useRef, useState } from 'react';
import type { PackKind, ProjectSpace } from './api';
import { getAuthorizationText } from './authorizationText';
import { checkQrPayment, createX402SimQuote, executeX402SimOrder, getUsageOrders, getWalletStatus, preparePackPayment, prepareQrPayment, settlePackPayment, type AgentPaymentIdentity, type QrPaymentOrder, type UsagePaymentOrder, type WalletStatusInfo, type X402SimQuote, type X402SimScenario } from './billingApi';
import { callGateway, createGrant, deleteGrant, gatewayStatus, getGrantAudit, getGrantCredential, listGrants, pauseGateway, revokeGrant, rotateGrant, verifyGrantToken, type AuditRow, type FixedDraft, type GatewayOperation, type GatewayStatus, type Grant, type GrantInput, type GrantPaymentReceipt } from './gatewayApi';
import { formatOrderStatusLabel, localizeServerText, useI18n } from './i18n';

type EthereumProvider = {
  request: (args: { method: string; params?: unknown[] }) => Promise<unknown>;
};
const SANDBOX_TEST_WALLET = '0x71C95911E9a5D330f4D621842EC243EE134389A2';
// Pre-grant checkout UI disabled in user interaction (preserved in codebase for future reuse).
const ENABLE_PRE_GRANT_UI_PAYMENT: boolean = false;
const formatFee = (amount: number) => String(Number(amount.toFixed(6)));
const formatPerCallPrice = (amount: number, currency: string) => `${Number(amount).toFixed(6).replace(/0+$/, "").replace(/\.$/, "")} ${currency}`;

const AG_INSTALL_CMD = 'npx skills add binance/binance-skills-hub --skill binance-agentic-wallet';
const AG_LOGIN_PROMPT = 'Sign in to my Agentic Wallet';

const liveOps: GatewayOperation[] = ['search_memory', 'get_memory', 'build_context', 'get_evidence'];
const kinds: PackKind[] = ['episode', 'profile'];
const pageSize = 20;
const initial: GrantInput = { subject: '', purpose: '', mode: 'live_scope', project_ids: [], kinds,
  operations: ['search_memory', 'get_memory', 'build_context'], expires_in_hours: 24, token_budget: 4000,
  evidence_mode: 'none', requests_per_minute: 30, confirm_transfer: false, confirm_future_allow: false };
const message = (reason: unknown) => reason instanceof Error ? reason.message : String(reason);

export default function AuthorizationMcpPage({ projects, draft, onOpenPack, onDraftUsed, onOpenBilling }: {
  projects: ProjectSpace[]; draft: FixedDraft | null; onOpenPack: () => void; onDraftUsed: () => void; onOpenBilling?: () => void;
}) {
  const { locale, dateLocale, tr } = useI18n();
  const t = getAuthorizationText(locale);
  const [grants, setGrants] = useState<Grant[]>([]);
  const [grantTotal, setGrantTotal] = useState(0);
  const [grantBucket, setGrantBucket] = useState<'all' | 'active' | 'history'>('all');
  const [grantOffset, setGrantOffset] = useState(0);
  const [status, setStatus] = useState<GatewayStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [connectionError, setConnectionError] = useState('');
  const [selectedId, setSelectedId] = useState('');
  const [configSelections, setConfigSelections] = useState<Record<'mcp' | 'mcp-local' | 'api', string>>({ mcp: '', 'mcp-local': '', api: '' });
  const [grantCache, setGrantCache] = useState<Record<string, Grant>>({});
  const selectionInitialized = useRef(false);
  const [showForm, setShowForm] = useState(false);
  const [form, setForm] = useState<GrantInput>(initial);
  const [tab, setTab] = useState<'api' | 'mcp' | 'mcp-local'>('mcp');
  const [sessionTokens, setSessionTokens] = useState<Record<string, string>>({});
  const [tokenInputs, setTokenInputs] = useState<Record<string, string>>({});
  const token = tokenInputs[selectedId] ?? sessionTokens[selectedId] ?? '';
  const setToken = (value: string) => setTokenInputs(current => ({ ...current, [selectedId]: value }));
  const tokenRef = useRef(token);
  tokenRef.current = token;
  const selectedIdRef = useRef(selectedId);
  selectedIdRef.current = selectedId;
  const [revealed, setRevealed] = useState<{ grantId: string; token: string; payment?: GrantPaymentReceipt } | null>(null);
  const [walletInfo, setWalletInfo] = useState<WalletStatusInfo | null>(null);
  const [walletSource, setWalletSource] = useState<'injected' | 'sandbox' | null>(null);
  const [walletBusy, setWalletBusy] = useState(false);
  const [paymentStep, setPaymentStep] = useState('');
  const [qrOrder, setQrOrder] = useState<QrPaymentOrder | null>(null);
  const [qrLoading, setQrLoading] = useState(false);
  const [qrChecking, setQrChecking] = useState(false);
  const [manualTxHash, setManualTxHash] = useState('');
  const [copiedField, setCopiedField] = useState<'amount' | 'address' | ''>('');
  const [operation, setOperation] = useState<GatewayOperation>('search_memory');
  const [project, setProject] = useState('');
  const [query, setQuery] = useState('');
  const [memoryId, setMemoryId] = useState('');
  const [evidenceId, setEvidenceId] = useState('');
  const [result, setResult] = useState<{ status: number; ok: boolean; elapsed: number; receipt: string | null; data: unknown } | null>(null);
  const [audit, setAudit] = useState<{ grantId: string; rows: AuditRow[]; loading: boolean } | null>(null);
  const [pricePerCall, setPricePerCall] = useState<number | null>(null);
  const [priceCurrency, setPriceCurrency] = useState('USDT');
  const [sandboxBadge, setSandboxBadge] = useState(false);
  const [identities, setIdentities] = useState<AgentPaymentIdentity[]>([]);
  const [showOnboardingGuide, setShowOnboardingGuide] = useState(false);
  const [guideCopiedKey, setGuideCopiedKey] = useState('');
  const [simQuote, setSimQuote] = useState<X402SimQuote | null>(null);
  const [simStage, setSimStage] = useState<'quote' | 'test' | null>(null);
  const [simScenario, setSimScenario] = useState<X402SimScenario>('ok');
  const [simOrderDetail, setSimOrderDetail] = useState<UsagePaymentOrder | null>(null);
  const [simBusy, setSimBusy] = useState(false);
  const mcpPanelRef = useRef<HTMLElement | null>(null);
  const testRequest = useRef<AbortController | null>(null);
  const sequence = useRef(0);
  const creationRequest = useRef({ payload: '', key: '' });
  const previousPause = useRef<boolean | undefined>(undefined);
  const selected = grantCache[selectedId];
  const configSelectedId = configSelections[tab];
  const configSelected = grantCache[configSelectedId];
  const optionsFor = (id: string) => {
    const cached = grantCache[id];
    return cached && !grants.some(grant => grant.id === id) ? [cached, ...grants] : grants;
  };

  const agCheckWalletPrompt = tr(
    '请查询当前 Agentic Wallet 登录状态、BNB Smart Chain 钱包地址、Agent ID、支付币种余额及 x402 剩余支付额度。仅查询，不执行交易。',
    'Check my current Agentic Wallet sign-in status, BNB Smart Chain wallet address, Agent ID, payment token balance, and remaining x402 spending allowance. Read-only check—do not execute any transaction.',
  );
  const agFirstTaskPrompt = tr(
    '请使用已配置的 MEMO Vault MCP，检索与当前项目相关的历史记忆，构建任务上下文。若需要付费，请先向我展示服务价格、网络、币种及收款方，获得我的同意后再支付。',
    'Use the configured MEMO Vault MCP to retrieve historical memories relevant to this project and build task context. If payment is required, show me the service fee, network, currency, and recipient first, and wait for my approval before paying.',
  );

  async function refresh(offset = grantOffset, bucket = grantBucket) {
    setLoading(true); setError('');
    try {
      const [page, state, usageData] = await Promise.all([
        listGrants(bucket, pageSize, offset),
        gatewayStatus(),
        getUsageOrders({ page: 1, page_size: 10 }).catch(() => null),
      ]);
      let items = page.items;
      let actualOffset = offset;
      if (!items.length && offset > 0 && offset >= page.total) {
        actualOffset = Math.max(0, Math.ceil(page.total / pageSize) - 1) * pageSize;
        items = (await listGrants(bucket, pageSize, actualOffset)).items;
      }
      setGrantOffset(actualOffset); setGrantTotal(page.total); setGrants(items); setStatus(state);
      setPricePerCall(usageData?.pricing?.price_per_call ?? null);
      if (usageData?.pricing) {
        setPriceCurrency(usageData.pricing.currency);
        setSandboxBadge(usageData.pricing.sandbox_mode);
        setIdentities(usageData.identities);
      }
      setGrantCache(current => ({ ...current, ...Object.fromEntries(items.map(grant => [grant.id, grant])) }));
      if (!selectionInitialized.current && items.length) {
        selectionInitialized.current = true;
        const first = items[0].id;
        setSelectedId(first);
        setConfigSelections({ mcp: first, 'mcp-local': first, api: first });
      }
    } catch (reason) { setError(message(reason)); }
    finally { setLoading(false); }
  }
  useEffect(() => { void refresh(); return () => { testRequest.current?.abort(); sequence.current++; }; }, []);
  useEffect(() => {
    testRequest.current?.abort(); sequence.current++; setBusy(false); setRevealed(current => current?.grantId === selectedId ? current : null); setResult(null); setConnectionError(''); setAudit(null);
    const current = grantCache[selectedId];
    setProject(current?.project_ids[0] ?? ''); setOperation(current?.operations[0] ?? 'search_memory');
  }, [selectedId]);
  useEffect(() => {
    let active = true;
    const ids = [...new Set([selectedId, configSelectedId])].filter(Boolean);
    for (const id of ids) {
      const grant = grantCache[id];
      if (!grant || grant.status !== 'active' || sessionTokens[id]) continue;
      void getGrantCredential(id).then(({ token: restored }) => {
        if (!active) return;
        setSessionTokens(current => ({ ...current, [id]: restored }));
        setTokenInputs(current => {
          const entered = current[id]?.trim();
          if (entered?.startsWith('mv_')) return current;
          const next = { ...current }; delete next[id]; return next;
        });
      }).catch(() => { /* Older grants need their saved token or rotation. */ });
    }
    return () => { active = false; };
  }, [selectedId, configSelectedId, selected?.version, selected?.status, configSelected?.version, configSelected?.status, sessionTokens]);
  useEffect(() => {
    if (!draft) return;
    setForm({ ...initial, mode: 'approved_pack', project_ids: draft.project_ids, kinds: draft.kinds,
      operations: ['get_pack_info', 'read_memory_pack'], token_budget: draft.token_budget,
      evidence_mode: draft.evidence_mode, draft_id: draft.draft_id });
    setShowForm(true);
  }, [draft]);

  useEffect(() => {
    if (previousPause.current === false && status?.paused === true) {
      clearSecrets(); setBusy(false);
    }
    previousPause.current = status?.paused;
  }, [status?.paused]);
  useEffect(() => {
    if (selected && ['revoked', 'expired', 'stale'].includes(selected.status)) {
      testRequest.current?.abort(); sequence.current++; setBusy(false);
      setSessionTokens(current => { const next = { ...current }; delete next[selected.id]; return next; });
      setTokenInputs(current => { const next = { ...current }; delete next[selected.id]; return next; });
      setRevealed(null); setResult(null); setConnectionError('');
    }
  }, [selectedId, selected?.status]);

  function clearSecrets() { testRequest.current?.abort(); sequence.current++; setTokenInputs({}); setRevealed(null); setSessionTokens({}); setResult(null); setConnectionError(''); }
  async function copy(value: string) {
    try { await navigator.clipboard.writeText(value); }
    catch { setError(tr('剪贴板不可用，请手动选中文本复制。', 'Clipboard unavailable. Select and copy the text manually.')); }
  }
  function beginCreate(previous?: Grant) {
    if (previous?.status === 'active' && !window.confirm(t.duplicateConfirm)) return;
    setForm(previous ? { ...initial, mode: previous.mode, subject: previous.subject, purpose: previous.purpose,
      project_ids: previous.project_ids, kinds: previous.kinds, operations: previous.mode === 'live_scope' ? previous.operations : initial.operations,
      evidence_mode: previous.evidence_mode, token_budget: previous.token_budget, expires_in_hours: 24 } : initial);
    creationRequest.current = { payload: '', key: '' };
    setShowForm(true); setError('');
  }
  async function connectInjectedWallet() {
    setWalletBusy(true); setError('');
    try {
      const win = window as unknown as { BinanceChain?: EthereumProvider; ethereum?: EthereumProvider };
      const provider = win.BinanceChain ?? win.ethereum;
      if (!provider) {
        throw new Error(tr('未检测到币安钱包或 MetaMask 浏览器插件。沙盒模式下可直接点击右侧「使用沙盒测试钱包」。', 'No Binance Wallet or MetaMask browser extension detected. In sandbox mode, use the sandbox test wallet instead.'));
      }
      const accounts = (await provider.request({ method: 'eth_requestAccounts' })) as string[];
      const first = accounts?.[0];
      if (!first) throw new Error(tr('未获取到钱包账户地址。', 'Could not retrieve wallet account address.'));
      const info = await getWalletStatus(first);
      setWalletInfo(info);
      setWalletSource('injected');
    } catch (reason) { setError(message(reason)); }
    finally { setWalletBusy(false); }
  }
  async function connectSandboxWallet() {
    setWalletBusy(true); setError('');
    try {
      const info = await getWalletStatus(SANDBOX_TEST_WALLET);
      setWalletInfo(info);
      setWalletSource('sandbox');
    } catch (reason) { setError(message(reason)); }
    finally { setWalletBusy(false); }
  }
  const needsPackPayment = ENABLE_PRE_GRANT_UI_PAYMENT && form.mode === 'approved_pack' && Boolean(form.draft_id) && draft?.require_payment !== false && (draft?.amount_usdc ?? 0) > 0;

  useEffect(() => {
    if (!showForm || !needsPackPayment || !form.draft_id) {
      setQrOrder(null);
      setPaymentStep('');
      return;
    }
    let active = true;
    setQrLoading(true);
    setWalletInfo(null);
    setWalletSource(null);
    setManualTxHash('');
    setCopiedField('');
    setPaymentStep('');
    void prepareQrPayment(form.draft_id)
      .then(order => {
        if (active) setQrOrder(order);
      })
      .catch(reason => {
        if (active) setError(message(reason));
      })
      .finally(() => {
        if (active) setQrLoading(false);
      });
    return () => { active = false; };
  }, [showForm, needsPackPayment, form.draft_id]);

  useEffect(() => {
    if (!showForm || !needsPackPayment || !qrOrder || qrOrder.status !== 'pending' || qrOrder.sandbox_mode || walletInfo) {
      return;
    }
    let cancelled = false;
    const timer = window.setInterval(() => {
      void checkQrPayment({ order_id: qrOrder.order_id })
        .then(res => {
          if (cancelled || res.status !== 'settled') return;
          setQrOrder(current => current ? {
            ...current,
            status: 'settled',
            tx_hash: res.tx_hash,
            payer_wallet: res.payer_wallet,
            agent_id_name: res.agent_id_name,
          } : current);
          setPaymentStep('');
        })
        .catch(() => { /* Keep silent during background polling */ });
    }, 3200);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [showForm, needsPackPayment, qrOrder?.order_id, qrOrder?.status, qrOrder?.sandbox_mode, walletInfo]);

  async function copyPayField(field: 'amount' | 'address', value: string) {
    await copy(value);
    setCopiedField(field);
    window.setTimeout(() => setCopiedField(current => (current === field ? '' : current)), 1800);
  }

  async function triggerQrCheck(opts?: { txHash?: string; simulateSandbox?: boolean }) {
    if (!qrOrder) return;
    setQrChecking(true); setError('');
    try {
      const res = await checkQrPayment({
        order_id: qrOrder.order_id,
        tx_hash: opts?.txHash?.trim() || undefined,
        simulate_sandbox: opts?.simulateSandbox,
      });
      if (res.status === 'settled') {
        setQrOrder(current => current ? {
          ...current,
          status: 'settled',
          tx_hash: res.tx_hash,
          payer_wallet: res.payer_wallet,
          agent_id_name: res.agent_id_name,
        } : current);
        setPaymentStep('');
      } else {
        setPaymentStep(tr('暂未检测到链上到账（BNB Chain 区块确认约 3–6 秒），系统仍在每 3 秒自动查账…', 'On-chain transfer not detected yet (BNB Chain takes ~3–6s). Auto-checking every 3 seconds…'));
      }
    } catch (reason) {
      setError(message(reason));
    } finally {
      setQrChecking(false);
    }
  }

  async function submit() {
    setBusy(true); setError(''); setPaymentStep('');
    try {
      let grantBody: GrantInput = form;
      if (needsPackPayment && form.draft_id) {
        if (qrOrder?.status === 'settled') {
          grantBody = { ...form, payment_order_id: qrOrder.order_id };
        } else if (walletInfo) {
          setPaymentStep(tr('正在生成按 Token 计费订单…', 'Creating token-metered payment order…'));
          const prepared = await preparePackPayment(form.draft_id, walletInfo.address);
          let signature = '';
          if (walletSource === 'injected') {
            const win = window as unknown as { BinanceChain?: EthereumProvider; ethereum?: EthereumProvider };
            const provider = win.BinanceChain ?? win.ethereum;
            if (!provider) throw new Error(tr('钱包连接已断开，请重新连接。', 'Wallet disconnected. Please reconnect.'));
            if (prepared.payment_requirements.mode === 'bsc_erc20_transfer' && prepared.payment_requirements.erc20TransferTx) {
              setPaymentStep(tr('正在切换至 BNB Smart Chain 并唤起 USDC 支付…', 'Switching to BNB Smart Chain and requesting USDC transfer…'));
              const txReq = prepared.payment_requirements.erc20TransferTx;
              try {
                await provider.request({ method: 'wallet_switchEthereumChain', params: [{ chainId: txReq.chainId }] });
              } catch {
                // Ignore if wallet is already on BSC or handles chain switching internally.
              }
              signature = String(await provider.request({
                method: 'eth_sendTransaction',
                params: [{ from: walletInfo.address, to: txReq.to, value: txReq.value, data: txReq.data }],
              }));
              setPaymentStep(tr('交易已发出，正在等待链上确认…', 'Transaction broadcast. Waiting for on-chain confirmation…'));
            } else {
              setPaymentStep(tr('请在钱包弹窗中确认签名支付…', 'Please confirm payment signature in your wallet…'));
              signature = String(await provider.request({
                method: 'personal_sign',
                params: [prepared.payment_requirements.signMessage, walletInfo.address],
              }));
            }
          } else {
            setPaymentStep(tr('正在执行本地沙盒签名确认…', 'Confirming local sandbox signature…'));
            signature = `0xsandbox_sig_${prepared.order_id}_${Date.now().toString(16)}`;
          }
          setPaymentStep(tr('正在完成支付结算并签发授权凭证…', 'Finalizing settlement and issuing grant token…'));
          const settled = await settlePackPayment({
            order_id: prepared.order_id,
            payer_address: walletInfo.address,
            signature,
          });
          grantBody = { ...form, payment_order_id: settled.order_id };
        } else {
          throw new Error(tr('请先使用手机币安 App 扫码完成 USDC 转账（或连接钱包支付）后再创建授权。', 'Please scan with the Binance App to complete transfer (or pay via connected wallet) before creating the grant.'));
        }
      }
      const payload = JSON.stringify(grantBody);
      if (creationRequest.current.payload !== payload) creationRequest.current = { payload, key: crypto.randomUUID() };
      const created = await createGrant(grantBody, creationRequest.current.key);
      await refresh();
      const { token: createdToken, ...createdGrant } = created;
      setGrantCache(current => ({ ...current, [created.id]: createdGrant }));
      setSelectedId(created.id);
      setConfigSelections(current => ({ ...current, mcp: created.id }));
      setTab('mcp');
      setRevealed(createdToken ? { grantId: created.id, token: createdToken, payment: created.payment } : null);
      if (createdToken) { setSessionTokens(current => ({ ...current, [created.id]: createdToken })); setTokenInputs(current => { const next = { ...current }; delete next[created.id]; return next; }); }
      setShowForm(false); onDraftUsed();
    } catch (reason) { setError(message(reason)); }
    finally { setBusy(false); setPaymentStep(''); }
  }
  async function mutate(action: 'revoke' | 'rotate' | 'delete', grant: Grant) {
    const confirmation = action === 'revoke' ? t.revokeConfirm : action === 'delete' ? t.deleteConfirm : t.rotateConfirm;
    if (!window.confirm(confirmation)) return;
    setBusy(true); setError('');
    testRequest.current?.abort(); sequence.current++; setResult(null); setConnectionError('');
    setSessionTokens(current => { const next = { ...current }; delete next[grant.id]; return next; });
    setTokenInputs(current => { const next = { ...current }; delete next[grant.id]; return next; });
    setRevealed(null);
    try {
      if (action === 'revoke') await revokeGrant(grant.id);
      else if (action === 'delete') {
        await deleteGrant(grant.id);
        if (selectedId === grant.id) setSelectedId('');
        setConfigSelections(current => ({ mcp: current.mcp === grant.id ? '' : current.mcp, 'mcp-local': current['mcp-local'] === grant.id ? '' : current['mcp-local'], api: current.api === grant.id ? '' : current.api }));
        setGrantCache(current => { const next = { ...current }; delete next[grant.id]; return next; });
      } else { const rotated = await rotateGrant(grant.id); setSelectedId(grant.id); setRevealed({ grantId: grant.id, token: rotated.token! }); setSessionTokens(current => ({ ...current, [grant.id]: rotated.token! })); }
      await refresh();
    } catch (reason) { setError(message(reason)); }
    finally { setBusy(false); }
  }
  async function togglePause() {
    if (!status) return; setBusy(true); if (!status.paused) clearSecrets();
    try { await pauseGateway(!status.paused); await refresh(); }
    catch (reason) { setError(message(reason)); }
    finally { setBusy(false); }
  }
  async function showAudit(grant: Grant) {
    setAudit({ grantId: grant.id, rows: [], loading: true });
    try { setAudit({ grantId: grant.id, rows: await getGrantAudit(grant.id), loading: false }); }
    catch (reason) { setAudit(null); setError(message(reason)); }
  }
  useEffect(() => {
    if (!audit) return;
    const closeOnEscape = (event: KeyboardEvent) => { if (event.key === 'Escape') setAudit(null); };
    window.addEventListener('keydown', closeOnEscape);
    return () => window.removeEventListener('keydown', closeOnEscape);
  }, [audit]);
  async function runTest() {
    if (!selected || !status || !token) return;
    const normalizedToken = token.trim();
    if (!normalizedToken.startsWith('mv_')) {
      setConnectionError(tr('请输入所选授权的外部访问凭证（以 mv_ 开头），而非 Vault 登录凭证。', 'Enter the external access token for the selected grant (starts with mv_), not your Vault login password.'));
      return;
    }
    if (operation === 'read_memory_pack' && !window.confirm(t.consumeConfirm)) return;
    testRequest.current?.abort(); const controller = new AbortController(); testRequest.current = controller;
    const serial = ++sequence.current; setBusy(true); setError(''); setResult(null); setConnectionError('');
    const started = performance.now();
    try {
      if (sessionTokens[selected.id] !== normalizedToken) {
        const verification = await verifyGrantToken(selected.id, normalizedToken);
        if (serial !== sequence.current) return;
        if (!verification.matches) {
          setConnectionError(tr('凭证与所选授权不匹配，请使用该授权的外部访问凭证。', 'Token does not match the selected grant. Please use the token issued for this grant.'));
          return;
        }
        setSessionTokens(current => ({ ...current, [selected.id]: normalizedToken }));
        setToken(normalizedToken);
      }
      const body: Record<string, unknown> = selected.mode === 'approved_pack' ? { pack_id: selected.pack_id } : { project_ids: [project] };
      if (operation === 'search_memory' || operation === 'build_context') body.query = query;
      if (operation === 'get_memory' || operation === 'get_evidence') body.memory_id = memoryId;
      if (operation === 'get_evidence') body.evidence_id = evidenceId;
      const response = await callGateway(normalizedToken, operation, body, controller.signal);
      if (serial !== sequence.current) return;
      setResult({ status: response.status, ok: response.ok, elapsed: Math.round(performance.now() - started), receipt: response.receipt, data: response.result });
      await refresh();
    } catch (reason) {
      if (serial === sequence.current && !controller.signal.aborted) {
        setConnectionError(message(reason));
      }
    }
    finally { if (serial === sequence.current) setBusy(false); }
  }

  async function copyGuideSnippet(key: string, value: string) {
    await copy(value);
    setGuideCopiedKey(key);
    window.setTimeout(() => setGuideCopiedKey(cur => (cur === key ? '' : cur)), 1500);
  }

  async function startSimulateX402() {
    if (!selected) {
      setConnectionError(tr('请先在上方选择一条有效授权。', 'Please select an active grant above first.'));
      return;
    }
    if (selected.mode === 'live_scope' && operation !== 'build_context') {
      setOperation('build_context');
    }
    setSimBusy(true); setConnectionError(''); setError('');
    try {
      const quote = await createX402SimQuote({
        grant_id: selected.id,
        operation: selected.mode === 'approved_pack' ? 'read_memory_pack' : 'build_context',
        project_id: project || selected.project_ids[0],
        query: query.trim() || undefined,
      });
      setSimQuote(quote);
      setSimScenario('ok');
      setSimStage('quote');
    } catch (reason) {
      setConnectionError(message(reason));
    } finally {
      setSimBusy(false);
    }
  }

  async function cancelSimulateX402() {
    const currentQuote = simQuote;
    setSimStage(null);
    setSimQuote(null);
    if (!currentQuote) return;
    try {
      await executeX402SimOrder({ order_id: currentQuote.order_id, scenario: 'cancel' });
      await refresh();
    } catch {
      // Ignore cancellation error
    }
  }

  async function runSimulateX402Scenario(orderId: string, scenario: X402SimScenario) {
    setSimBusy(true); setError('');
    const started = performance.now();
    try {
      const res = await executeX402SimOrder({
        order_id: orderId,
        scenario,
        query: query.trim() || undefined,
      });
      setSimStage(null);
      setSimQuote(null);
      setSimOrderDetail(res.order);
      if (res.delivered_preview) {
        setResult({
          status: 200,
          ok: true,
          elapsed: Math.round(performance.now() - started),
          receipt: res.order.order_id,
          data: res.delivered_preview,
        });
      }
      await refresh();
    } catch (reason) {
      setError(message(reason));
    } finally {
      setSimBusy(false);
    }
  }

  const identityRows: AgentPaymentIdentity[] = (() => {
    const map = new Map(identities.map(item => [item.subject, item]));
    for (const g of grants) {
      if (g.subject && !map.has(g.subject)) {
        map.set(g.subject, {
          subject: g.subject,
          agent_id_name: '',
          payer_wallet: '',
          is_sandbox: false,
          verified: false,
          last_verified_at: null,
        });
      }
    }
    return [...map.values()];
  })();
  const paymentPolicyPrompt = pricePerCall === null
    ? ""
    : tr(
        `请使用已配置的 MEMO Vault MCP。付款前展示服务、BSC 网络、币种、金额和收款地址，并等待我确认。单次最高 ${formatPerCallPrice(pricePerCall, priceCurrency)}，超过上限就停止。付款成功后使用原订单继续交付，避免重复扣费。`,
        `Use the configured MEMO Vault MCP. Before paying, display the operation, BSC network, currency, amount, and recipient address and wait for my confirmation. Cap each call at ${formatPerCallPrice(pricePerCall, priceCurrency)}—stop if exceeded. After settlement, reuse the original order for delivery to avoid duplicate charges.`,
      );
  const mcpUrl = 'https://memo-vault-app-test-gpu.memolabs.net/mcp';
  const template = configSelected && status ? (tab === 'mcp' ? JSON.stringify({ url: mcpUrl, transport: 'streamable-http', headers: { Authorization: 'Bearer <YOUR_TOKEN>' } }, null, 2) : tab === 'mcp-local' ? JSON.stringify({ mcpServers: { 'memo-vault': {
    command: 'everos', args: ['vault-mcp', '--gateway', status.gateway_url], env: { MEMO_VAULT_TOKEN: '<YOUR_TOKEN>' },
  } } }, null, 2) : `curl -X POST '${status.gateway_url}/api/v1/external/${configSelected.mode === 'approved_pack' ? `packs/${configSelected.pack_id}/deliver` : 'context/build'}' \\\n  -H 'Authorization: Bearer <YOUR_TOKEN>' \\\n  -H 'Content-Type: application/json' \\\n  -d '${JSON.stringify(configSelected.mode === 'approved_pack' ? {} : { project_ids: configSelected.project_ids, query: '<KEYWORD>', token_budget: Math.min(4000, configSelected.token_budget) })}'`) : '';

  const isCredentialError = connectionError.includes('凭证') || connectionError.toLowerCase().includes('token');

  return <section className="authorization-page">
    <div className="panel service-price-banner">
      <div className="service-price-banner-info">
        <strong>{tr('Agent 记忆服务价格', 'Agent Memory Service Pricing')}</strong>
        <span>{tr('网页管理记忆免费 · Agent 上下文构建按次收费 · 示例定价', 'Free web memory management · Per-call billing for Agent context build · Sample pricing')}</span>
      </div>
      <div className="service-price-banner-right">
        <div className="service-price-banner-amount">
          <strong>{pricePerCall === null ? tr("价格暂不可用", "Pricing unavailable") : formatPerCallPrice(pricePerCall, priceCurrency)}</strong>
          {pricePerCall !== null && <span>{tr(' / 次', ' / call')}</span>}
        </div>
        {onOpenBilling && (
          <button type="button" className="secondary-button" onClick={onOpenBilling}>
            {tr('查看服务价格与计费规则', 'View Pricing & Billing Rules')}
          </button>
        )}
      </div>
    </div>
    <div className="panel authorization-toolbar">
      <div className="authorization-gateway">
        <div className="authorization-gateway-status">
          {status && <span className={`status-chip ${status.gateway_online === undefined ? 'muted-chip' : status.gateway_online ? '' : 'offline-chip'}`}>{status.gateway_online === undefined ? t.gatewayUnknown : status.gateway_online ? t.running : t.gatewayStopped}</span>}
          {status && <span className={`status-chip ${status.paused ? 'offline-chip' : 'muted-chip'}`}>{status.paused ? t.paused : t.accessAllowed}</span>}
        </div>
        {status && <code className="authorization-gateway-url">{status.gateway_url}</code>}
        <p>{t.intro}</p>
      </div>
      <div className="actions">
        <button className="secondary-button" disabled={busy || !status} onClick={() => void togglePause()}>{status?.paused ? t.resume : t.pause}</button>
        <button className="primary-button" disabled={busy} onClick={() => beginCreate()}>{t.newGrant}</button>
      </div>
    </div>
    {error && <p className="error-banner" role="alert">{error}</p>}
    <div className="grant-list-toolbar"><div className="actions" role="group" aria-label={t.status}>
      {(['all', 'active', 'history'] as const).map(bucket => <button key={bucket} className={grantBucket === bucket ? 'primary-button' : 'secondary-button'} aria-pressed={grantBucket === bucket} onClick={() => { setGrantBucket(bucket); setGrantOffset(0); void refresh(0, bucket); }}>{bucket === 'all' ? t.allGrants : bucket === 'active' ? t.activeGrants : t.historyGrants}</button>)}
    </div><span className="muted">{t.pageSummary(grantTotal ? grantOffset + 1 : 0, Math.min(grantOffset + grants.length, grantTotal), grantTotal)}</span></div>
    <div className="panel grant-table-scroll"><table className="grant-table"><thead><tr>
      {[t.subject,t.projects,t.operations,t.expires,t.purpose,t.status,''].map((label, i) => <th key={i}>{label}</th>)}
    </tr></thead><tbody>
      {grants.map(grant => <tr key={grant.id} className={grant.id === selectedId ? 'grant-selected' : ''}>
        <td><button className="grant-subject" onClick={() => setSelectedId(grant.id)}>{grant.subject}</button><small>{grant.mode === 'live_scope' ? t.live : t.fixed}</small><code>{grant.fingerprint}</code>{grant.last_used_at && <small>{t.lastUsed}: {new Date(grant.last_used_at).toLocaleString(dateLocale)}</small>}</td>
        <td>{grant.project_ids.map(id => <div key={id}>{projects.find(p => p.project_id === id)?.name ?? id}</div>)}</td>
        <td>{grant.operations.map(op => <div key={op}><code>{op}</code></div>)}</td>
        <td>{new Date(grant.expires_at).toLocaleString(dateLocale)}<small>{grant.status === 'active' && new Date(grant.expires_at).getTime() - Date.now() < 86400000 ? '< 24h' : ''}</small></td>
        <td>{grant.purpose}</td><td><span className="status-chip muted-chip">{t[grant.status]}</span></td>
        <td><div className="actions grant-actions">
          {grant.status === 'active' && <><button disabled={busy} className="grant-action grant-action-danger" onClick={() => void mutate('revoke',grant)}>{t.revoke}</button><button disabled={busy} className="grant-action" onClick={() => void mutate('rotate',grant)}>{t.rotate}</button></>}
          {grant.status !== 'active' && <button disabled={busy} className="grant-action grant-action-danger" onClick={() => void mutate('delete',grant)}>{t.deleteGrant}</button>}
          <button disabled={busy} className="grant-action" onClick={() => beginCreate(grant)}>{t.recreate}</button>
          <button className="grant-action" onClick={() => void showAudit(grant)}>{t.audit}</button>
        </div></td>
      </tr>)}
      {!grants.length && <tr><td colSpan={7}>{loading ? t.loading : t.empty}</td></tr>}
    </tbody></table><div className="grant-pagination"><button className="secondary-button" disabled={loading || grantOffset === 0} onClick={() => void refresh(Math.max(0, grantOffset - pageSize))}>{t.previousPage}</button><button className="secondary-button" disabled={loading || grantOffset + grants.length >= grantTotal} onClick={() => void refresh(grantOffset + pageSize)}>{t.nextPage}</button><button className="secondary-button" disabled={loading} onClick={() => void refresh()}>{t.refresh}</button></div></div>

    {revealed?.grantId === selectedId && <div className="panel secret-reveal"><div><strong>{tr('授权凭证已生成', 'Grant Token Issued')}</strong><code className="issued-token">{revealed.token}</code><small>{revealed.payment ? tr(`已完成按 Token 支付 ${formatFee(revealed.payment.amount_usdc)} ${revealed.payment.currency}（${revealed.payment.sandbox_mode ? '沙盒回执' : '链上 Tx'}：${revealed.payment.tx_hash.slice(0, 14)}…）· 凭证已记入「用量与支付」。`, `Paid ${formatFee(revealed.payment.amount_usdc)} ${revealed.payment.currency} (${revealed.payment.sandbox_mode ? 'Sandbox Receipt' : 'On-chain Tx'}: ${revealed.payment.tx_hash.slice(0, 14)}…) · Recorded in Usage & Billing.`) : tr('凭证已加密保存，可在授权有效期内再次使用。', 'Token is stored encrypted and reusable throughout the grant validity period.')}</small></div><div className="actions"><button className="secondary-button" onClick={() => void copy(revealed.token)}>{t.revealCopy}</button><button className="secondary-button" onClick={() => { setToken(revealed.token); setRevealed(null); }}>{t.connection}</button></div></div>}

    <section className="panel agent-identity-card">
      <div className="agent-identity-header">
        <div>
          <h2>{tr('Agent 支付身份', 'Agent Payment Identities')}</h2>
          <p className="muted">{tr('根据实际付费调用自动记录付款身份，无需手动配置钱包。Vault Token 决定数据访问权限，支付不扩大授权。', 'Payer identities are automatically recorded from verified paid calls—no manual wallet binding needed. Vault Tokens govern data access; payment never expands scope.')}</p>
        </div>
        <span className="agent-stage-tag">{sandboxBadge || identities.some(i => i.is_sandbox) ? tr('Hackathon · 模拟', 'Hackathon · Sandbox') : 'BNB Smart Chain'}</span>
      </div>
      <div className="grant-table-scroll">
        <table className="grant-table agent-identity-table">
          <thead>
            <tr>
              <th>{tr('Vault 主体', 'Vault Subject')}</th>
              <th>Agent ID</th>
              <th>{tr('付款钱包', 'Payer Wallet')}</th>
              <th>{tr('验证状态', 'Verification Status')}</th>
            </tr>
          </thead>
          <tbody>
            {identityRows.length > 0 ? identityRows.map(item => (
              <tr key={item.subject}>
                <td><span className="agent-subject">{item.subject}</span></td>
                <td>{item.agent_id_name || '—'}</td>
                <td><code className="agent-wallet-cell">{item.payer_wallet || '—'}</code></td>
                <td>
                  <span className={item.verified ? 'billing-status-badge delivered' : 'billing-status-badge idle'}>
                    {item.verified
                      ? (item.is_sandbox ? tr('已验证（模拟）', 'Verified (Sim)') : tr('已验证', 'Verified'))
                      : tr('尚未付费调用', 'No Paid Calls Yet')}
                  </span>
                </td>
              </tr>
            )) : (
              <tr><td colSpan={4} className="muted">{tr('暂无授权主体，点击上方「新建授权」创建后将在此自动汇总付款身份。', 'No subjects yet. Click "+ New Grant" above—verified payer identities will appear here automatically.')}</td></tr>
            )}
          </tbody>
        </table>
      </div>
      <div className="agent-identity-footer">
        <button type="button" className="secondary-button" onClick={() => setShowOnboardingGuide(true)}>
          {tr('接入指引', 'Onboarding Guide')}
        </button>
        <span className="muted">{tr('钱包登录、支付授权及安全规则由 Agent 与 Binance 官方工具管理。', 'Wallet sign-in, spending limits, and security rules are managed by your Agent & official Binance skills.')}</span>
      </div>
    </section>

    <div className="authorization-cards">
      <section className="panel integration-panel" ref={mcpPanelRef}><div className="actions" role="tablist">
        <button role="tab" aria-selected={tab === 'mcp'} className={tab === 'mcp' ? 'primary-button' : 'secondary-button'} onClick={() => setTab('mcp')}>{t.mcpConfig}</button>
        <button role="tab" aria-selected={tab === 'mcp-local'} className={tab === 'mcp-local' ? 'primary-button' : 'secondary-button'} onClick={() => setTab('mcp-local')}>{tr('本地 STDIO', 'Local STDIO')}</button>
        <button role="tab" aria-selected={tab === 'api'} className={tab === 'api' ? 'primary-button' : 'secondary-button'} onClick={() => setTab('api')}>{t.apiConfig}</button>
      </div><label>{t.choose}<select value={configSelectedId} onChange={e => setConfigSelections(current => ({ ...current, [tab]: e.target.value }))}><option value="">—</option>{optionsFor(configSelectedId).map(g => <option key={g.id} value={g.id}>{g.subject}</option>)}</select></label>
        {tab === 'mcp' ? <RemoteMcpGuide grant={configSelected} url={mcpUrl} revealedToken={sessionTokens[configSelectedId]} /> : <>
          {template ? <pre tabIndex={0}>{template}</pre> : <p>{t.noSelection}</p>}
          <button className="secondary-button" disabled={!template} onClick={() => void copy(template)}>{t.copy}</button><p className="muted">{t.templateHint}</p>{tab === 'mcp-local' && <p className="muted">{t.install}</p>}
        </>}
      </section>
      <section className="panel connection-panel"><h2>{t.connection}</h2><p className="muted">{t.testHint}</p>
        <label>{t.subject}<select value={selectedId} onChange={e => setSelectedId(e.target.value)}><option value="">—</option>{optionsFor(selectedId).map(g => <option key={g.id} value={g.id}>{g.subject}</option>)}</select></label>
        <label>{t.token}<input key={selectedId} disabled={busy} type="password" value={token} autoComplete="new-password" placeholder="mv_…" onChange={e => { setToken(e.target.value); setResult(null); setConnectionError(''); }} onBlur={e => { const value = e.target.value.trim(); const id = selectedId; if (!id || !value || sessionTokens[id] === value) return; void verifyGrantToken(id, value).then(result => { if (result.matches && selectedIdRef.current === id && tokenRef.current.trim() === value) setSessionTokens(current => ({ ...current, [id]: value })); else if (!result.matches && selectedIdRef.current === id && tokenRef.current.trim() === value) setConnectionError(tr('凭证与所选授权不匹配。', 'Token does not match the selected grant.')); }).catch(() => { if (selectedIdRef.current === id) setConnectionError(tr('无法验证凭证，请检查 Vault 服务。', 'Unable to verify token. Please check Vault service.')); }); }} /></label><small>{t.tokenHint}</small>
        <label>{t.tool}<select aria-label={t.tool} disabled={busy} value={operation} onChange={e => { setOperation(e.target.value as GatewayOperation); setResult(null); setConnectionError(''); }}>{(selected?.operations ?? ['search_memory']).map(op => <option key={op} value={op}>{op === 'get_pack_info' ? t.checkingAccess : op === 'read_memory_pack' ? t.actualDelivery : op}</option>)}</select></label>
        {selected?.mode === 'live_scope' && <label>{t.projects}<select aria-label={t.projects} disabled={busy} value={project} onChange={e => { setProject(e.target.value); setResult(null); setConnectionError(''); }}>{selected.project_ids.map(id => <option key={id} value={id}>{projects.find(p => p.project_id === id)?.full_path ?? id}</option>)}</select></label>}
        {['search_memory','build_context'].includes(operation) && <label>{t.query}<input disabled={busy} value={query} onChange={e => { setQuery(e.target.value); setResult(null); setConnectionError(''); }} /></label>}
        {['get_memory','get_evidence'].includes(operation) && <label>{t.memory}<input disabled={busy} value={memoryId} onChange={e => { setMemoryId(e.target.value); setResult(null); setConnectionError(''); }} /></label>}
        {operation === 'get_evidence' && <label>{t.evidence}<input disabled={busy} value={evidenceId} onChange={e => { setEvidenceId(e.target.value); setResult(null); setConnectionError(''); }} /></label>}
        <div className="actions">
          <button className="primary-button" disabled={busy || simBusy || !selected || !token || !status || !status.gateway_online || status.paused || selected.status !== 'active' || (['search_memory','build_context'].includes(operation) && !query.trim()) || (['get_memory','get_evidence'].includes(operation) && !memoryId) || (operation === 'get_evidence' && !evidenceId)} onClick={() => void runTest()}>{t.run}</button>
          <button type="button" className="secondary-button" disabled={busy || simBusy || !selected} onClick={() => void startSimulateX402()}>
            {simBusy ? tr('准备中…', 'Preparing…') : tr('模拟 x402 调用', 'Simulate x402 Call')}
          </button>
        </div>
        {connectionError && <div className="connection-error" role="alert"><strong>{isCredentialError ? tr('请检查授权凭证', 'Check Grant Token') : t.connectionFailed}</strong><p>{connectionError}</p></div>}
        <p className="muted">{t.deniedHint}</p>{result && <div className={`connection-result ${result.ok ? 'is-success' : 'is-error'}`} role="status">
          <div className="connection-result-heading"><strong>{result.ok ? tr('调用成功', 'Call Succeeded') : tr('调用未成功', 'Call Failed')}</strong><span>HTTP {result.status} · {result.elapsed} ms</span></div>
          {!result.ok && <p>{result.status === 401 ? tr('网关未接受此凭证。请检查是否使用了此授权的外部访问凭证，以及网关和 Vault 是否连接同一数据目录。', 'Gateway rejected this token. Check that you pasted the external access token for this grant and that Gateway & Vault share the same data directory.') : result.status === 403 ? tr('访问被拒绝。请检查授权状态、项目空间和操作权限。', 'Access denied. Check grant status, project spaces, and allowed operations.') : tr('请检查请求内容与服务状态，或展开详情查看响应。', 'Check the request parameters and service status, or expand details below to inspect the response.')}</p>}
          {result.receipt && <small>{tr('调用回执：', 'Receipt: ')}{result.receipt}</small>}
          <details open={result.ok}><summary>{tr('查看返回内容', 'View Response Payload')}</summary><pre>{JSON.stringify(result.data, null, 2).slice(0, 20000)}</pre></details>
        </div>}
      </section>
    </div>
    {audit && <div className="modal-backdrop audit-backdrop" onMouseDown={event => { if (event.target === event.currentTarget) setAudit(null); }}><section className="panel grant-audit-dialog" role="dialog" aria-modal="true" aria-labelledby="audit-title">
      <div className="grant-audit-heading"><div><h2 id="audit-title">{t.auditTitle}</h2><span className="muted">{grants.find(grant => grant.id === audit.grantId)?.subject ?? audit.grantId}</span></div><button className="secondary-button" aria-label={t.close} onClick={() => setAudit(null)}>{t.close}</button></div>
      {audit.loading ? <p>{t.loading}</p> : audit.rows.length ? <div className="grant-audit-scroll"><table className="grant-table"><thead><tr><th>{t.auditOperation}</th><th>{t.auditTransport}</th><th>{t.auditTime}</th><th>{t.auditOutcome}</th><th>{t.auditReason}</th></tr></thead><tbody>{audit.rows.map(row => <tr key={row.id}><td><code>{row.operation}</code></td><td>{row.transport}</td><td>{new Date(row.created_at).toLocaleString(dateLocale)}</td><td>{row.outcome}</td><td>{row.reason || '—'}{row.metadata_json && row.metadata_json !== '{}' && <details><summary>{t.auditDetails}</summary><pre>{row.metadata_json}</pre></details>}</td></tr>)}</tbody></table></div> : <p>{t.auditEmpty}</p>}
    </section></div>}

    {showOnboardingGuide && (
      <div className="modal-backdrop" onMouseDown={e => { if (e.target === e.currentTarget) setShowOnboardingGuide(false); }}>
        <section className="panel ag-guide-dialog" role="dialog" aria-modal="true" aria-labelledby="ag-guide-title">
          <div className="ag-guide-head">
            <div>
              <h2 id="ag-guide-title">{tr('Agent 接入指引', 'Agent Onboarding Guide')}</h2>
              <p className="muted">{tr('在您自己的 AI Agent 中配置钱包与 MEMO Vault，完成记忆服务调用。', 'Configure Agentic Wallet and MEMO Vault in your own AI Agent to invoke memory services.')}</p>
            </div>
            <button type="button" className="secondary-button" onClick={() => setShowOnboardingGuide(false)}>{tr('关闭', 'Close')}</button>
          </div>
          <div className="ag-guide-intro">
            {tr('已完成钱包配置？可直接从第 5 步开始。', 'Already configured your wallet? Jump straight to Step 5.')}{' '}
            <a href={locale === 'zh' ? 'https://web3.binance.com/zh-CN/dev-docs/products/agentic-wallet/agent-setup' : 'https://web3.binance.com/en/dev-docs/products/agentic-wallet/agent-setup'} target="_blank" rel="noopener noreferrer">
              {tr('Binance 官方教程 ↗', 'Official Binance Docs ↗')}
            </a>
          </div>
          <ol className="ag-guide-steps">
            <li>
              <h4>{tr('在 Binance App 创建 Agentic Wallet 并申领 Agent ID', 'Create Agentic Wallet & Claim Agent ID in Binance App')}</h4>
              <p>{tr(<>打开 Binance App，进入 Agentic Wallet，完成钱包创建并申领 Agent ID（例如 <code>name.ai</code>）。</>, <>Open the Binance App, enter Agentic Wallet, create your wallet, and claim your Agent ID (e.g. <code>name.ai</code>).</>)}</p>
            </li>
            <li>
              <h4>{tr('在 WorkBuddy 等兼容 Agent 环境安装官方 Skill', 'Install Official Skill in a Compatible Agent Environment')}</h4>
              <p>{tr('使用 WorkBuddy、OpenClaw、Claude Code、Codex 等兼容环境。在终端运行以下命令，或直接发送给 AI Agent 请其完成安装。', 'Use WorkBuddy, OpenClaw, Claude Code, Codex, or another compatible Agent. Run this command in your terminal or ask your Agent to install it.')}</p>
              <div className="ag-copy-box">
                <div className="ag-copy-box-head">
                  <span>{tr('复制内容', 'Snippet')}</span>
                  <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyGuideSnippet('install', AG_INSTALL_CMD)}>
                    {guideCopiedKey === 'install' ? tr('已复制', 'Copied') : tr('复制', 'Copy')}
                  </button>
                </div>
                <pre>{AG_INSTALL_CMD}</pre>
              </div>
            </li>
            <li>
              <h4>{tr('登录 Agentic Wallet', 'Sign In to Agentic Wallet')}</h4>
              <p>{tr('将以下官方登录提示词发送给同一个 AI Agent，启动钱包登录程序。', 'Send the official sign-in prompt below to the same AI Agent to start wallet authentication.')}</p>
              <div className="ag-copy-box">
                <div className="ag-copy-box-head">
                  <span>{tr('复制内容', 'Snippet')}</span>
                  <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyGuideSnippet('login', AG_LOGIN_PROMPT)}>
                    {guideCopiedKey === 'login' ? tr('已复制', 'Copied') : tr('复制', 'Copy')}
                  </button>
                </div>
                <pre>{AG_LOGIN_PROMPT}</pre>
              </div>
            </li>
            <li>
              <h4>{tr('扫描二维码确认登录', 'Scan QR Code to Confirm Sign-In')}</h4>
              <p>{tr('在 Binance App 中进入 Agentic Wallet，扫描 Agent 环境显示的登录二维码，并在 App 中确认登录。', 'Open Agentic Wallet in the Binance App, scan the QR code displayed by your Agent terminal, and approve sign-in.')}</p>
              <div className="ag-guide-tip">{tr('二维码由 Agentic Wallet 官方工具生成，Vault 不生成登录二维码，也不接管钱包登录。登录后可复制以下指令检查钱包状态。', 'The QR code is generated by the official Agentic Wallet CLI—Vault never generates wallet login QR codes or takes custody of your wallet. Copy the prompt below to verify status.')}</div>
              <div className="ag-copy-box">
                <div className="ag-copy-box-head">
                  <span>{tr('复制内容', 'Snippet')}</span>
                  <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyGuideSnippet('check', agCheckWalletPrompt)}>
                    {guideCopiedKey === 'check' ? tr('已复制', 'Copied') : tr('复制', 'Copy')}
                  </button>
                </div>
                <pre>{agCheckWalletPrompt}</pre>
              </div>
            </li>
            <li>
              <h4>{tr('配置 MEMO Vault MCP', 'Configure MEMO Vault MCP')}</h4>
              <p>{tr('在「授权与 MCP」中创建 Agent 访问授权，选择对应主体并复制专属 MCP 配置，将其添加到同一个 Agent 环境中。请勿公开 Token。', 'Create an Agent access grant in Auth & MCP, select the subject, copy its dedicated MCP config, and add it to the same Agent environment. Keep your token private.')}</p>
              <div className="actions">
                <button type="button" className="secondary-button" onClick={() => { setShowOnboardingGuide(false); mcpPanelRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' }); }}>
                  {tr('前往 MCP 客户端配置', 'Go to MCP Client Config')}
                </button>
                {onOpenBilling && (
                  <button type="button" className="secondary-button" onClick={() => { setShowOnboardingGuide(false); onOpenBilling(); }}>
                    {tr('查看服务价格', 'View Service Pricing')}
                  </button>
                )}
              </div>
            </li>
            <li>
              <h4>{tr('开始使用记忆服务', 'Start Using Memory Services')}</h4>
              <p>{tr('将以下示例任务发送给 Agent。Agent 根据访问授权调用记忆，并按用户同意及钱包安全规则完成支付。', 'Send the sample task prompt below to your Agent. It will call MEMO Vault within the authorized scope and settle payments according to your approval and wallet limits.')}</p>
              <div className="ag-copy-box">
                <div className="ag-copy-box-head">
                  <span>{tr('复制内容', 'Snippet')}</span>
                  <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyGuideSnippet('task', agFirstTaskPrompt)}>
                    {guideCopiedKey === 'task' ? tr('已复制', 'Copied') : tr('复制', 'Copy')}
                  </button>
                </div>
                <pre>{agFirstTaskPrompt}</pre>
              </div>
              <details className="ag-optional-box">
                <summary>{tr('可选：设置限定范围内的支付授权', 'Optional: Pre-approve Bounded Payment Policy')}</summary>
                <p>{tr('仅在您希望免逐次确认时使用。实际收款方、服务和消费限制须经过核验及程序化执行。', 'Use only if you want to skip per-call prompts within a strict cap. Always verify the recipient, service, and spending limits.')}</p>
                <div className="ag-copy-box">
                  <div className="ag-copy-box-head">
                    <span>{tr('复制内容', 'Snippet')}</span>
                    <button type="button" className="secondary-button grant-copy-mini" disabled={!paymentPolicyPrompt} onClick={() => void copyGuideSnippet('pay', paymentPolicyPrompt)}>
                      {guideCopiedKey === 'pay' ? tr('已复制', 'Copied') : tr('复制', 'Copy')}
                    </button>
                  </div>
                  <pre>{paymentPolicyPrompt || tr("读取到服务价格后可复制支付指引。", "Payment policy prompt becomes available once pricing loads.")}</pre>
                </div>
              </details>
            </li>
          </ol>
          <div className="actions right">
            <button type="button" className="primary-button" onClick={() => setShowOnboardingGuide(false)}>{tr('完成', 'Done')}</button>
          </div>
        </section>
      </div>
    )}

    {simStage === 'quote' && simQuote && (
      <div className="modal-backdrop" onMouseDown={e => { if (e.target === e.currentTarget && !simBusy) void cancelSimulateX402(); }}>
        <section className="panel x402-sim-dialog" role="dialog" aria-modal="true">
          <h2>{tr('记忆服务报价', 'Memory Service Quote')}</h2>
          <div className="ag-guide-intro">{tr('权限预检通过 · 报价不代表已支付', 'Permission pre-check passed · Quote does not charge funds yet')}</div>
          <div className="x402-kv-grid">
            <span>{tr('订单', 'Order')}</span><code>{simQuote.order_id}</code>
            <span>{tr('主体', 'Subject')}</span><code>{simQuote.subject}</code>
            <span>{tr('付款身份', 'Payer Identity')}</span><span>{tr('支付验证时自动识别', 'Detected automatically upon payment verification')}</span>
            <span>{tr('协议', 'Protocol')}</span><span>{simQuote.protocol}</span>
            <span>{tr('服务', 'Operation')}</span><code>{simQuote.operation}</code>
            <span>{tr('命名空间', 'Namespace')}</span><code>{simQuote.namespace_display}</code>
            <span>{tr('服务费', 'Service Fee')}</span><strong>{formatPerCallPrice(simQuote.amount, simQuote.currency)}{tr(' / 次', ' / call')}</strong>
            <span>{tr('网络', 'Network')}</span><span>{simQuote.network}</span>
          </div>
          <p className="muted">{tr('支付后仍需复核授权；服务暂时失败可使用原订单免重复扣费重试。', 'Grant validity is re-checked after settlement; transient service errors can be retried idempotently without extra charges.')}</p>
          <div className="actions right">
            <button type="button" className="secondary-button" disabled={simBusy} onClick={() => void cancelSimulateX402()}>{tr('取消', 'Cancel')}</button>
            <button type="button" className="primary-button" disabled={simBusy} onClick={() => setSimStage('test')}>{tr('模拟 Agent 支付', 'Simulate Agent Payment')}</button>
          </div>
        </section>
      </div>
    )}

    {simStage === 'test' && simQuote && (
      <div className="modal-backdrop" onMouseDown={e => { if (e.target === e.currentTarget && !simBusy) void cancelSimulateX402(); }}>
        <section className="panel x402-sim-dialog" role="dialog" aria-modal="true">
          <h2>{tr('Agent 支付结果测试', 'Test Agent Payment Outcome')}</h2>
          <div className="ag-guide-tip">{tr('模拟外部 Agent 侧 x402 流程与服务端核验状态机（写入订单与审计记录，不扣取真实链上资金）。', 'Simulate the external Agent x402 flow and server verification state machine (writes order & audit logs without spending real on-chain funds).')}</div>
          <div className="x402-kv-grid">
            <span>{tr('订单', 'Order')}</span><code>{simQuote.order_id}</code>
            <span>{tr('协议', 'Protocol')}</span><span>x402 v2 · BNB Smart Chain</span>
            <span>{tr('服务费', 'Service Fee')}</span><strong>{formatPerCallPrice(simQuote.amount, simQuote.currency)}</strong>
          </div>
          <label>
            {tr('模拟场景', 'Simulation Scenario')}
            <select value={simScenario} disabled={simBusy} onChange={e => setSimScenario(e.target.value as X402SimScenario)}>
              <option value="ok">{tr('已获明确授权，自动支付并交付成功（已完成）', 'Approved, paid & delivered successfully (Completed)')}</option>
              <option value="service_retry">{tr('支付成功，服务暂时受阻（待重试）', 'Paid, transient delivery failure (Retry Pending)')}</option>
              <option value="revoked_after_pay">{tr('支付成功，授权已撤销（待退款）', 'Paid, grant revoked before delivery (Refund Pending)')}</option>
              <option value="identity_failed">{tr('付款身份或 Agent ID 验证未通过（支付失败 · 未扣费）', 'Payer or Agent ID verification failed (Failed · Not Charged)')}</option>
              <option value="payment_failed">{tr('钱包余额或 x402 额度不足（支付失败 · 未扣费）', 'Insufficient balance or x402 allowance (Failed · Not Charged)')}</option>
              <option value="cancel">{tr('用户取消支付（已取消）', 'User cancelled payment (Cancelled)')}</option>
            </select>
          </label>
          <div className="actions right">
            <button type="button" className="secondary-button" disabled={simBusy} onClick={() => void cancelSimulateX402()}>{tr('取消测试', 'Cancel Test')}</button>
            <button type="button" className="primary-button" disabled={simBusy} onClick={() => void runSimulateX402Scenario(simQuote.order_id, simScenario)}>
              {simBusy ? tr('运行中…', 'Running…') : tr('运行模拟', 'Run Simulation')}
            </button>
          </div>
        </section>
      </div>
    )}

    {simOrderDetail && (
      <div className="modal-backdrop" onMouseDown={e => { if (e.target === e.currentTarget && !simBusy) setSimOrderDetail(null); }}>
        <section className="panel x402-sim-dialog" role="dialog" aria-modal="true">
          <h2>{tr('调用订单', 'Call Order')} · {simOrderDetail.order_id}</h2>
          <div className="x402-kv-grid">
            <span>{tr('状态', 'Status')}</span>
            <span>
              <span className={`billing-status-badge ${simOrderDetail.status}`}>{formatOrderStatusLabel(simOrderDetail.status, simOrderDetail.status_label, locale)}</span>
            </span>
            <span>Agent</span><code>{simOrderDetail.subject}</code>
            <span>Agent ID</span><span>{simOrderDetail.agent_id_name || '—'}</span>
            <span>{tr('付款钱包', 'Payer Wallet')}</span><code className="agent-wallet-cell">{simOrderDetail.payer_wallet || '—'}</code>
            <span>{tr('服务', 'Operation')}</span><code>{simOrderDetail.operation}</code>
            <span>{tr('报价服务费', 'Quoted Fee')}</span><span>{formatPerCallPrice(simOrderDetail.amount, simOrderDetail.currency)}</span>
            <span>{tr('实际净支付', 'Net Settled')}</span><span>{formatPerCallPrice(simOrderDetail.net_amount, simOrderDetail.currency)}{simOrderDetail.is_sandbox ? tr('（模拟）', ' (Sim)') : ''}</span>
            <span>{tr('交易 Hash', 'Tx Hash')}</span><code className="agent-wallet-cell">{simOrderDetail.tx_hash || '—'}</code>
          </div>
          {simOrderDetail.failure_reason && <p className="ag-guide-tip">{tr('原因说明：', 'Reason: ')}{localizeServerText(simOrderDetail.failure_reason, locale)}</p>}
          {simOrderDetail.status === 'delivered' && (
            <p className="muted">{tr(`已交付 ${simOrderDetail.delivered_count} 条授权记忆。历史订单不再展示正文。`, `Delivered ${simOrderDetail.delivered_count} authorized memories. Historical order logs omit memory content.`)}</p>
          )}
          {simOrderDetail.status === 'settled' && (
            <div className="ag-guide-intro">{tr('已支付，无需再次付款，可直接使用原订单幂等重试交付。', 'Payment settled—no second payment needed. Retry delivery idempotently with this order.')}</div>
          )}
          {simOrderDetail.status === 'settled_undelivered' && (
            <div className="ag-guide-tip">{tr('访问权限已失效，拒绝交付记忆上下文，已进入待退款处置。', 'Access grant expired or revoked; delivery refused and marked for refund handling.')}</div>
          )}
          <div className="actions right">
            {simOrderDetail.status === 'settled' && (
              <button type="button" className="primary-button" disabled={simBusy} onClick={() => void runSimulateX402Scenario(simOrderDetail.order_id, 'retry_deliver')}>
                {simBusy ? tr('重试中…', 'Retrying…') : tr('重试交付', 'Retry Delivery')}
              </button>
            )}
            {onOpenBilling && (
              <button type="button" className="secondary-button" onClick={() => { setSimOrderDetail(null); onOpenBilling(); }}>
                {tr('前往用量与支付查看', 'Open Usage & Billing')}
              </button>
            )}
            <button type="button" className="secondary-button" onClick={() => setSimOrderDetail(null)}>{tr('关闭', 'Close')}</button>
          </div>
        </section>
      </div>
    )}
    {showForm && <div className="modal-backdrop"><form className="panel grant-dialog" role="dialog" aria-modal="true" aria-labelledby="grant-title" onSubmit={e => { e.preventDefault(); void submit(); }}>
      <h2 id="grant-title">{t.newGrant}</h2>
      <label>{t.subject}<input required maxLength={120} value={form.subject} onChange={e => setForm({ ...form, subject:e.target.value })} placeholder="agent:dev-assistant" /></label>
      <label>{t.purpose}<input required maxLength={500} value={form.purpose} onChange={e => setForm({...form,purpose:e.target.value})} /></label>
      <label>{t.mode}<select value={form.mode} disabled={!!draft} onChange={e => setForm({...form,mode:e.target.value as GrantInput['mode']})}><option value="live_scope">{t.live}</option><option value="approved_pack">{t.fixed}</option></select></label>
      {form.mode === 'approved_pack' && !form.draft_id ? <div><p>{t.fixedHint}</p><button type="button" className="secondary-button" onClick={onOpenPack}>{t.openPack}</button></div> : <>
        {form.mode === 'approved_pack' && <p role="status" className="muted">{t.draftReady}{tr(`（含 ${draft?.included_count ?? 0} 条记忆，2 小时内有效）`, ` (${draft?.included_count ?? 0} memories included, valid for 2 hours)`)}</p>}
        <fieldset disabled={form.mode === 'approved_pack'}><legend>{t.projects}</legend>{projects.map(p => <label className="grant-check" key={p.project_id}><input type="checkbox" checked={form.project_ids.includes(p.project_id)} onChange={e => setForm({...form,project_ids:e.target.checked ? [...form.project_ids,p.project_id] : form.project_ids.filter(id => id !== p.project_id)})} />{p.name}</label>)}</fieldset>
        <fieldset disabled={form.mode === 'approved_pack'}><legend>{t.kinds}</legend>{kinds.map(kind => <label className="grant-check" key={kind}><input type="checkbox" checked={form.kinds.includes(kind)} onChange={e => setForm({...form,kinds:e.target.checked ? [...form.kinds,kind] : form.kinds.filter(k => k !== kind)})} />{t[kind]}</label>)}</fieldset>
        {form.mode === 'live_scope' && <fieldset><legend>{t.operations}</legend>{liveOps.map(op => <label className="grant-check" key={op}><input type="checkbox" checked={form.operations.includes(op)} onChange={e => setForm({...form,operations:e.target.checked ? [...form.operations,op] : form.operations.filter(o => o !== op), ...(e.target.checked && op === 'get_evidence' ? {evidence_mode:'snippet' as const} : {})})} />{op}</label>)}<small>{t.planned}</small></fieldset>}
        <div className="grant-form-row"><label>{t.hours}<input required type="number" min={1} max={720} value={form.expires_in_hours} onChange={e => setForm({...form,expires_in_hours:Number(e.target.value)})} /></label><label>{t.budget}<input required type="number" min={100} max={32000} disabled={form.mode === 'approved_pack'} value={form.token_budget} onChange={e => setForm({...form,token_budget:Number(e.target.value)})} /></label></div>
        <label>{t.rate}<input type="number" required min={1} max={120} value={form.requests_per_minute} onChange={e => setForm({...form,requests_per_minute:Number(e.target.value)})} /></label>
        <label>{t.evidencePermission}<select value={form.evidence_mode} disabled={form.mode === 'approved_pack'} onChange={e => setForm({...form,evidence_mode:e.target.value as GrantInput['evidence_mode'],operations:e.target.value === 'snippet' ? form.operations : form.operations.filter(o => o !== 'get_evidence')})}><option value="none">{t.none}</option><option value="id">{t.ids}</option><option value="snippet">{t.snippets}</option></select></label>
        {form.mode === 'live_scope' && <label className="grant-check"><input type="checkbox" checked={form.confirm_future_allow} onChange={e => setForm({...form,confirm_future_allow:e.target.checked})} />{t.future}</label>}
        <label className="grant-check"><input type="checkbox" checked={form.confirm_transfer} onChange={e => setForm({...form,confirm_transfer:e.target.checked})} />{t.transfer}</label>
        {needsPackPayment && draft && (
          <div className="grant-payment-card">
            <div className="grant-payment-header">
              <div>
                <strong>{tr('Memory Pack 按 Token 扫码结算', 'Memory Pack QR Token Settlement')}</strong>
                <span className="grant-payment-sub">
                  {draft.included_count} {tr('条记忆', 'memories')} · {(draft.estimated_tokens ?? 0).toLocaleString()} Tokens × {draft.unit_price_per_1k ?? 0.002} {draft.currency ?? 'USDC'} / 1K
                </span>
              </div>
              <span className={(qrOrder ? qrOrder.sandbox_mode : draft.sandbox_mode !== false) ? 'grant-pay-badge sandbox' : 'grant-pay-badge live'}>
                {(qrOrder ? qrOrder.sandbox_mode : draft.sandbox_mode !== false) ? tr('本地沙盒 · 免扣真币', 'Local Sandbox · No Real Funds') : 'BNB Smart Chain (BEP20)'}
              </span>
            </div>

            {qrLoading && <p className="grant-payment-step">{tr('正在生成收款二维码与链上对账订单…', 'Generating payment QR code and reconciliation order…')}</p>}

            {!qrLoading && qrOrder?.status === 'settled' && (
              <div className="grant-qr-settled" role="status">
                <div>
                  <strong>{tr(`已确认链上收款 ${formatFee(qrOrder.amount_usdc)} ${qrOrder.currency}`, `Confirmed on-chain payment: ${formatFee(qrOrder.amount_usdc)} ${qrOrder.currency}`)}</strong>
                  <small>
                    {tr('付款地址：', 'Payer: ')}{qrOrder.payer_wallet ? `${qrOrder.payer_wallet.slice(0, 6)}…${qrOrder.payer_wallet.slice(-4)}` : '—'}
                    {qrOrder.agent_id_name ? ` · ${qrOrder.agent_id_name}` : ''}
                    {qrOrder.tx_hash ? ` · Tx: ${qrOrder.tx_hash.slice(0, 12)}…${qrOrder.tx_hash.slice(-6)}` : ''}
                  </small>
                </div>
                <span className="billing-status-badge delivered">{tr('已核销', 'Verified')}</span>
              </div>
            )}

            {!qrLoading && qrOrder && qrOrder.status !== 'settled' && !walletInfo && (
              <div className="grant-qr-box">
                <div className="grant-qr-visual">
                  <img src={qrOrder.qr_svg_data_url} alt={tr('BNB Smart Chain USDC 收款二维码', 'BNB Smart Chain USDC payment QR code')} className="grant-qr-img" />
                </div>
                <div className="grant-qr-details">
                  <div className="grant-qr-row">
                    <span className="grant-qr-label">{tr('应付精确金额', 'Exact Amount Due')}</span>
                    <div className="grant-qr-val-group">
                      <strong className="grant-qr-exact-amount">{formatFee(qrOrder.amount_usdc)} {qrOrder.currency}</strong>
                      <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyPayField('amount', formatFee(qrOrder.amount_usdc))}>
                        {copiedField === 'amount' ? tr('已复制', 'Copied') : tr('复制金额', 'Copy Amount')}
                      </button>
                    </div>
                  </div>
                  <div className="grant-qr-row">
                    <span className="grant-qr-label">{tr('收款地址', 'Payee Address')}</span>
                    <div className="grant-qr-val-group">
                      <code className="grant-qr-addr" title={qrOrder.payee_address}>
                        {qrOrder.payee_address.slice(0, 10)}…{qrOrder.payee_address.slice(-8)}
                      </code>
                      <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyPayField('address', qrOrder.payee_address)}>
                        {copiedField === 'address' ? tr('已复制', 'Copied') : tr('复制地址', 'Copy Address')}
                      </button>
                    </div>
                  </div>
                  <p className="grant-qr-hint">
                    {tr(
                      <>使用手机<strong>币安 Web3 钱包</strong>扫码，选择 <strong>USDC (BEP20)</strong> 并输入上方金额，到账后自动核销。</>,
                      <>Scan with your mobile <strong>Binance Web3 Wallet</strong>, choose <strong>USDC (BEP20)</strong>, and send the exact amount above.</>,
                    )}
                  </p>
                  <div className="grant-qr-actions">
                    {qrOrder.sandbox_mode ? (
                      <button type="button" className="primary-button" disabled={busy || qrChecking} onClick={() => void triggerQrCheck({ simulateSandbox: true })}>
                        {qrChecking ? tr('核销中…', 'Verifying…') : tr('模拟手机扫码付款成功（沙盒）', 'Simulate Mobile QR Payment (Sandbox)')}
                      </button>
                    ) : (
                      <>
                        <span className="grant-qr-polling">
                          <span className="grant-qr-dot" aria-hidden="true" />
                          {tr('每 3 秒自动查账', 'Auto-checking every 3s')}
                        </span>
                        <button type="button" className="secondary-button grant-copy-mini" disabled={busy || qrChecking} onClick={() => void triggerQrCheck()}>
                          {qrChecking ? tr('查账中…', 'Checking…') : tr('立即查账', 'Check Now')}
                        </button>
                      </>
                    )}
                  </div>
                  <details className="grant-qr-more">
                    <summary>{tr('其他方式：粘贴 TxHash 或连接浏览器钱包', 'Other options: Paste TxHash or connect browser wallet')}</summary>
                    <div className="grant-qr-more-body">
                      <div className="grant-tx-verify-row">
                        <input
                          type="text"
                          value={manualTxHash}
                          onChange={e => setManualTxHash(e.target.value)}
                          placeholder={tr('粘贴 BNB Chain 交易哈希 0x…', 'Paste BNB Chain TxHash 0x…')}
                          disabled={busy || qrChecking}
                        />
                        <button
                          type="button"
                          className="secondary-button"
                          disabled={busy || qrChecking || manualTxHash.trim().length < 10}
                          onClick={() => void triggerQrCheck({ txHash: manualTxHash })}
                        >
                          {tr('核验哈希', 'Verify Hash')}
                        </button>
                      </div>
                      <div className="grant-wallet-actions">
                        <button type="button" className="secondary-button" disabled={busy || walletBusy} onClick={() => void connectInjectedWallet()}>
                          {walletBusy ? tr('连接中…', 'Connecting…') : tr('改用浏览器 Web3 钱包插件直接支付', 'Pay with Browser Web3 Wallet Extension')}
                        </button>
                        {qrOrder.sandbox_mode && (
                          <button type="button" className="secondary-button" disabled={busy || walletBusy} onClick={() => void connectSandboxWallet()}>
                            {tr('改用沙盒插件钱包签名', 'Use Sandbox Extension Wallet')}
                          </button>
                        )}
                      </div>
                    </div>
                  </details>
                </div>
              </div>
            )}

            {walletInfo && qrOrder?.status !== 'settled' && (
              <div className="grant-wallet-connected">
                <div className="grant-wallet-meta">
                  <strong>{formatFee(draft.amount_usdc ?? 0)} {draft.currency ?? 'USDC'}</strong>
                  <code>{walletInfo.address.slice(0, 6)}…{walletInfo.address.slice(-4)}</code>
                  {walletInfo.has_agent_id && <span className="grant-agent-chip">{walletInfo.agent_id_name || '.ai Verified'}</span>}
                  <span>{tr('余额：', 'Balance: ')}{walletInfo.usdc_balance} {draft.currency ?? 'USDC'}</span>
                </div>
                <button type="button" className="secondary-button grant-wallet-switch" disabled={busy || walletBusy} onClick={() => { setWalletInfo(null); setWalletSource(null); }}>{tr('返回扫码支付', 'Back to QR Payment')}</button>
              </div>
            )}

            {paymentStep && <p className="grant-payment-step">{paymentStep}</p>}
          </div>
        )}
      </>}
      <div className="actions right"><button type="button" className="secondary-button" disabled={busy} onClick={() => { setShowForm(false); onDraftUsed(); }}>{t.cancel}</button><button className="primary-button" disabled={busy || !form.confirm_transfer || !form.project_ids.length || !form.kinds.length || !form.operations.length || (form.mode === 'live_scope' && !form.confirm_future_allow) || (form.mode === 'approved_pack' && !form.draft_id) || (needsPackPayment && qrOrder?.status !== 'settled' && !walletInfo)}>{busy ? (paymentStep || tr('处理中…', 'Processing…')) : needsPackPayment ? (qrOrder?.status === 'settled' ? tr('已收款 · 立即生成授权凭证', 'Paid · Issue Grant Token Now') : walletInfo ? tr(`钱包支付 ${formatFee(draft?.amount_usdc ?? 0)} ${draft?.currency ?? 'USDC'} 并创建授权`, `Pay ${formatFee(draft?.amount_usdc ?? 0)} ${draft?.currency ?? 'USDC'} & Create Grant`) : tr('等待扫码付款完成后创建授权', 'Awaiting QR Payment to Create Grant')) : t.create}</button></div>
      {error && <p className="error-banner" role="alert">{error}</p>}
    </form></div>}
  </section>;
}
