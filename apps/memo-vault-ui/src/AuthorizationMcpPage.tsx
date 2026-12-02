import RemoteMcpGuide from './RemoteMcpGuide';
import { useEffect, useRef, useState } from 'react';
import type { PackKind, ProjectSpace } from './api';
import { text as t } from './authorization.zh';
import { checkQrPayment, createX402SimQuote, executeX402SimOrder, getUsageOrders, getWalletStatus, preparePackPayment, prepareQrPayment, settlePackPayment, type AgentPaymentIdentity, type QrPaymentOrder, type UsagePaymentOrder, type WalletStatusInfo, type X402SimQuote, type X402SimScenario } from './billingApi';
import { callGateway, createGrant, deleteGrant, gatewayStatus, getGrantAudit, getGrantCredential, listGrants, pauseGateway, revokeGrant, rotateGrant, verifyGrantToken, type AuditRow, type FixedDraft, type GatewayOperation, type GatewayStatus, type Grant, type GrantInput, type GrantPaymentReceipt } from './gatewayApi';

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
const AG_CHECK_WALLET_PROMPT = '请查询当前 Agentic Wallet 登录状态、BNB Smart Chain 钱包地址、Agent ID、支付币种余额及 x402 剩余支付额度。仅查询，不执行交易。';
const AG_FIRST_TASK_PROMPT = '请使用已配置的 MEMO Vault MCP，检索与当前项目相关的历史记忆，构建任务上下文。若需要付费，请先向我展示服务价格、网络、币种及收款方，获得我的同意后再支付。';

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
  async function copy(value: string) { try { await navigator.clipboard.writeText(value); } catch { setError('Clipboard unavailable. Select and copy the text manually.'); } }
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
        throw new Error('未检测到币安钱包或 MetaMask 浏览器插件。沙盒模式下可直接点击右侧「使用沙盒测试钱包」。');
      }
      const accounts = (await provider.request({ method: 'eth_requestAccounts' })) as string[];
      const first = accounts?.[0];
      if (!first) throw new Error('未获取到钱包账户地址。');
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
        setPaymentStep('暂未检测到链上到账（BNB Chain 区块确认约 3–6 秒），系统仍在每 3 秒自动查账…');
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
          setPaymentStep('正在生成按 Token 计费订单…');
          const prepared = await preparePackPayment(form.draft_id, walletInfo.address);
          let signature = '';
          if (walletSource === 'injected') {
            const win = window as unknown as { BinanceChain?: EthereumProvider; ethereum?: EthereumProvider };
            const provider = win.BinanceChain ?? win.ethereum;
            if (!provider) throw new Error('钱包连接已断开，请重新连接。');
            if (prepared.payment_requirements.mode === 'bsc_erc20_transfer' && prepared.payment_requirements.erc20TransferTx) {
              setPaymentStep('正在切换至 BNB Smart Chain 并唤起 USDC 支付…');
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
              setPaymentStep('交易已发出，正在等待链上确认…');
            } else {
              setPaymentStep('请在钱包弹窗中确认签名支付…');
              signature = String(await provider.request({
                method: 'personal_sign',
                params: [prepared.payment_requirements.signMessage, walletInfo.address],
              }));
            }
          } else {
            setPaymentStep('正在执行本地沙盒签名确认…');
            signature = `0xsandbox_sig_${prepared.order_id}_${Date.now().toString(16)}`;
          }
          setPaymentStep('正在完成支付结算并签发授权凭证…');
          const settled = await settlePackPayment({
            order_id: prepared.order_id,
            payer_address: walletInfo.address,
            signature,
          });
          grantBody = { ...form, payment_order_id: settled.order_id };
        } else {
          throw new Error('请先使用手机币安 App 扫码完成 USDC 转账（或连接钱包支付）后再创建授权。');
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
      setConnectionError('请输入所选授权的外部访问凭证（以 mv_ 开头），而非 Vault 登录凭证。');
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
          setConnectionError('凭证与所选授权不匹配，请使用该授权的外部访问凭证。');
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
      setConnectionError('请先在上方选择一条有效授权。');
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
  const paymentPolicyPrompt = pricePerCall === null ? "" : `请使用已配置的 MEMO Vault MCP。付款前展示服务、BSC 网络、币种、金额和收款地址，并等待我确认。单次最高 ${formatPerCallPrice(pricePerCall, priceCurrency)}，超过上限就停止。付款成功后使用原订单继续交付，避免重复扣费。`;
  const mcpUrl = 'https://memo-vault-app-test-gpu.memolabs.net/mcp';
  const template = configSelected && status ? (tab === 'mcp' ? JSON.stringify({ url: mcpUrl, transport: 'streamable-http', headers: { Authorization: 'Bearer <YOUR_TOKEN>' } }, null, 2) : tab === 'mcp-local' ? JSON.stringify({ mcpServers: { 'memo-vault': {
    command: 'everos', args: ['vault-mcp', '--gateway', status.gateway_url], env: { MEMO_VAULT_TOKEN: '<YOUR_TOKEN>' },
  } } }, null, 2) : `curl -X POST '${status.gateway_url}/api/v1/external/${configSelected.mode === 'approved_pack' ? `packs/${configSelected.pack_id}/deliver` : 'context/build'}' \\\n  -H 'Authorization: Bearer <YOUR_TOKEN>' \\\n  -H 'Content-Type: application/json' \\\n  -d '${JSON.stringify(configSelected.mode === 'approved_pack' ? {} : { project_ids: configSelected.project_ids, query: '<KEYWORD>', token_budget: Math.min(4000, configSelected.token_budget) })}'`) : '';

  return <section className="authorization-page">
    <div className="panel service-price-banner">
      <div className="service-price-banner-info">
        <strong>Agent 记忆服务价格</strong>
        <span>网页管理记忆免费 · Agent 上下文构建按次收费 · 示例定价</span>
      </div>
      <div className="service-price-banner-right">
        <div className="service-price-banner-amount">
          <strong>{pricePerCall === null ? "价格暂不可用" : formatPerCallPrice(pricePerCall, priceCurrency)}</strong>
          {pricePerCall !== null && <span> / 次</span>}
        </div>
        {onOpenBilling && (
          <button type="button" className="secondary-button" onClick={onOpenBilling}>
            查看服务价格与计费规则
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
        <td><button className="grant-subject" onClick={() => setSelectedId(grant.id)}>{grant.subject}</button><small>{grant.mode === 'live_scope' ? t.live : t.fixed}</small><code>{grant.fingerprint}</code>{grant.last_used_at && <small>{t.lastUsed}: {new Date(grant.last_used_at).toLocaleString()}</small>}</td>
        <td>{grant.project_ids.map(id => <div key={id}>{projects.find(p => p.project_id === id)?.name ?? id}</div>)}</td>
        <td>{grant.operations.map(op => <div key={op}><code>{op}</code></div>)}</td>
        <td>{new Date(grant.expires_at).toLocaleString()}<small>{grant.status === 'active' && new Date(grant.expires_at).getTime() - Date.now() < 86400000 ? '< 24h' : ''}</small></td>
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

    {revealed?.grantId === selectedId && <div className="panel secret-reveal"><div><strong>授权凭证已生成</strong><code className="issued-token">{revealed.token}</code><small>{revealed.payment ? `已完成按 Token 支付 ${formatFee(revealed.payment.amount_usdc)} ${revealed.payment.currency}（${revealed.payment.sandbox_mode ? '沙盒回执' : '链上 Tx'}：${revealed.payment.tx_hash.slice(0, 14)}…）· 凭证已记入「用量与支付」。` : '凭证已加密保存，可在授权有效期内再次使用。'}</small></div><div className="actions"><button className="secondary-button" onClick={() => void copy(revealed.token)}>{t.revealCopy}</button><button className="secondary-button" onClick={() => { setToken(revealed.token); setRevealed(null); }}>{t.connection}</button></div></div>}

    <section className="panel agent-identity-card">
      <div className="agent-identity-header">
        <div>
          <h2>Agent 支付身份</h2>
          <p className="muted">根据实际付费调用自动记录付款身份，无需手动配置钱包。Vault Token 决定数据访问权限，支付不扩大授权。</p>
        </div>
        <span className="agent-stage-tag">{sandboxBadge || identities.some(i => i.is_sandbox) ? 'Hackathon · 模拟' : 'BNB Smart Chain'}</span>
      </div>
      <div className="grant-table-scroll">
        <table className="grant-table agent-identity-table">
          <thead>
            <tr>
              <th>Vault 主体</th>
              <th>Agent ID</th>
              <th>付款钱包</th>
              <th>验证状态</th>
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
                    {item.verified ? (item.is_sandbox ? '已验证（模拟）' : '已验证') : '尚未付费调用'}
                  </span>
                </td>
              </tr>
            )) : (
              <tr><td colSpan={4} className="muted">暂无授权主体，点击上方「新建授权」创建后将在此自动汇总付款身份。</td></tr>
            )}
          </tbody>
        </table>
      </div>
      <div className="agent-identity-footer">
        <button type="button" className="secondary-button" onClick={() => setShowOnboardingGuide(true)}>
          接入指引
        </button>
        <span className="muted">钱包登录、支付授权及安全规则由 Agent 与 Binance 官方工具管理。</span>
      </div>
    </section>

    <div className="authorization-cards">
      <section className="panel integration-panel" ref={mcpPanelRef}><div className="actions" role="tablist">
        <button role="tab" aria-selected={tab === 'mcp'} className={tab === 'mcp' ? 'primary-button' : 'secondary-button'} onClick={() => setTab('mcp')}>{t.mcpConfig}</button>
        <button role="tab" aria-selected={tab === 'mcp-local'} className={tab === 'mcp-local' ? 'primary-button' : 'secondary-button'} onClick={() => setTab('mcp-local')}>本地 STDIO</button>
        <button role="tab" aria-selected={tab === 'api'} className={tab === 'api' ? 'primary-button' : 'secondary-button'} onClick={() => setTab('api')}>{t.apiConfig}</button>
      </div><label>{t.choose}<select value={configSelectedId} onChange={e => setConfigSelections(current => ({ ...current, [tab]: e.target.value }))}><option value="">—</option>{optionsFor(configSelectedId).map(g => <option key={g.id} value={g.id}>{g.subject}</option>)}</select></label>
        {tab === 'mcp' ? <RemoteMcpGuide grant={configSelected} url={mcpUrl} revealedToken={sessionTokens[configSelectedId]} /> : <>
          {template ? <pre tabIndex={0}>{template}</pre> : <p>{t.noSelection}</p>}
          <button className="secondary-button" disabled={!template} onClick={() => void copy(template)}>{t.copy}</button><p className="muted">{t.templateHint}</p>{tab === 'mcp-local' && <p className="muted">{t.install}</p>}
        </>}
      </section>
      <section className="panel connection-panel"><h2>{t.connection}</h2><p className="muted">{t.testHint}</p>
        <label>{t.subject}<select value={selectedId} onChange={e => setSelectedId(e.target.value)}><option value="">—</option>{optionsFor(selectedId).map(g => <option key={g.id} value={g.id}>{g.subject}</option>)}</select></label>
        <label>{t.token}<input key={selectedId} disabled={busy} type="password" value={token} autoComplete="new-password" placeholder="mv_…" onChange={e => { setToken(e.target.value); setResult(null); setConnectionError(''); }} onBlur={e => { const value = e.target.value.trim(); const id = selectedId; if (!id || !value || sessionTokens[id] === value) return; void verifyGrantToken(id, value).then(result => { if (result.matches && selectedIdRef.current === id && tokenRef.current.trim() === value) setSessionTokens(current => ({ ...current, [id]: value })); else if (!result.matches && selectedIdRef.current === id && tokenRef.current.trim() === value) setConnectionError('凭证与所选授权不匹配。'); }).catch(() => { if (selectedIdRef.current === id) setConnectionError('无法验证凭证，请检查 Vault 服务。'); }); }} /></label><small>{t.tokenHint}</small>
        <label>{t.tool}<select aria-label={t.tool} disabled={busy} value={operation} onChange={e => { setOperation(e.target.value as GatewayOperation); setResult(null); setConnectionError(''); }}>{(selected?.operations ?? ['search_memory']).map(op => <option key={op} value={op}>{op === 'get_pack_info' ? t.checkingAccess : op === 'read_memory_pack' ? t.actualDelivery : op}</option>)}</select></label>
        {selected?.mode === 'live_scope' && <label>{t.projects}<select aria-label={t.projects} disabled={busy} value={project} onChange={e => { setProject(e.target.value); setResult(null); setConnectionError(''); }}>{selected.project_ids.map(id => <option key={id} value={id}>{projects.find(p => p.project_id === id)?.full_path ?? id}</option>)}</select></label>}
        {['search_memory','build_context'].includes(operation) && <label>{t.query}<input disabled={busy} value={query} onChange={e => { setQuery(e.target.value); setResult(null); setConnectionError(''); }} /></label>}
        {['get_memory','get_evidence'].includes(operation) && <label>{t.memory}<input disabled={busy} value={memoryId} onChange={e => { setMemoryId(e.target.value); setResult(null); setConnectionError(''); }} /></label>}
        {operation === 'get_evidence' && <label>{t.evidence}<input disabled={busy} value={evidenceId} onChange={e => { setEvidenceId(e.target.value); setResult(null); setConnectionError(''); }} /></label>}
        <div className="actions">
          <button className="primary-button" disabled={busy || simBusy || !selected || !token || !status || !status.gateway_online || status.paused || selected.status !== 'active' || (['search_memory','build_context'].includes(operation) && !query.trim()) || (['get_memory','get_evidence'].includes(operation) && !memoryId) || (operation === 'get_evidence' && !evidenceId)} onClick={() => void runTest()}>{t.run}</button>
          <button type="button" className="secondary-button" disabled={busy || simBusy || !selected} onClick={() => void startSimulateX402()}>
            {simBusy ? '准备中…' : '模拟 x402 调用'}
          </button>
        </div>
        {connectionError && <div className="connection-error" role="alert"><strong>{connectionError.includes('凭证') ? '请检查授权凭证' : t.connectionFailed}</strong><p>{connectionError}</p></div>}
        <p className="muted">{t.deniedHint}</p>{result && <div className={`connection-result ${result.ok ? 'is-success' : 'is-error'}`} role="status">
          <div className="connection-result-heading"><strong>{result.ok ? '调用成功' : '调用未成功'}</strong><span>HTTP {result.status} · {result.elapsed} ms</span></div>
          {!result.ok && <p>{result.status === 401 ? '网关未接受此凭证。请检查是否使用了此授权的外部访问凭证，以及网关和 Vault 是否连接同一数据目录。' : result.status === 403 ? '访问被拒绝。请检查授权状态、项目空间和操作权限。' : '请检查请求内容与服务状态，或展开详情查看响应。'}</p>}
          {result.receipt && <small>调用回执：{result.receipt}</small>}
          <details open={result.ok}><summary>查看返回内容</summary><pre>{JSON.stringify(result.data, null, 2).slice(0, 20000)}</pre></details>
        </div>}
      </section>
    </div>
    {audit && <div className="modal-backdrop audit-backdrop" onMouseDown={event => { if (event.target === event.currentTarget) setAudit(null); }}><section className="panel grant-audit-dialog" role="dialog" aria-modal="true" aria-labelledby="audit-title">
      <div className="grant-audit-heading"><div><h2 id="audit-title">{t.auditTitle}</h2><span className="muted">{grants.find(grant => grant.id === audit.grantId)?.subject ?? audit.grantId}</span></div><button className="secondary-button" aria-label={t.close} onClick={() => setAudit(null)}>{t.close}</button></div>
      {audit.loading ? <p>{t.loading}</p> : audit.rows.length ? <div className="grant-audit-scroll"><table className="grant-table"><thead><tr><th>{t.auditOperation}</th><th>{t.auditTransport}</th><th>{t.auditTime}</th><th>{t.auditOutcome}</th><th>{t.auditReason}</th></tr></thead><tbody>{audit.rows.map(row => <tr key={row.id}><td><code>{row.operation}</code></td><td>{row.transport}</td><td>{new Date(row.created_at).toLocaleString()}</td><td>{row.outcome}</td><td>{row.reason || '—'}{row.metadata_json && row.metadata_json !== '{}' && <details><summary>{t.auditDetails}</summary><pre>{row.metadata_json}</pre></details>}</td></tr>)}</tbody></table></div> : <p>{t.auditEmpty}</p>}
    </section></div>}

    {showOnboardingGuide && (
      <div className="modal-backdrop" onMouseDown={e => { if (e.target === e.currentTarget) setShowOnboardingGuide(false); }}>
        <section className="panel ag-guide-dialog" role="dialog" aria-modal="true" aria-labelledby="ag-guide-title">
          <div className="ag-guide-head">
            <div>
              <h2 id="ag-guide-title">Agent 接入指引</h2>
              <p className="muted">在您自己的 AI Agent 中配置钱包与 MEMO Vault，完成记忆服务调用。</p>
            </div>
            <button type="button" className="secondary-button" onClick={() => setShowOnboardingGuide(false)}>关闭</button>
          </div>
          <div className="ag-guide-intro">
            已完成钱包配置？可直接从第 5 步开始。{' '}
            <a href="https://web3.binance.com/zh-CN/dev-docs/products/agentic-wallet/agent-setup" target="_blank" rel="noopener noreferrer">
              Binance 官方教程 ↗
            </a>
          </div>
          <ol className="ag-guide-steps">
            <li>
              <h4>在 Binance App 创建 Agentic Wallet 并申领 Agent ID</h4>
              <p>打开 Binance App，进入 Agentic Wallet，完成钱包创建并申领 Agent ID（例如 <code>name.ai</code>）。</p>
            </li>
            <li>
              <h4>在 WorkBuddy 等兼容 Agent 环境安装官方 Skill</h4>
              <p>使用 WorkBuddy、OpenClaw、Claude Code、Codex 等兼容环境。在终端运行以下命令，或直接发送给 AI Agent 请其完成安装。</p>
              <div className="ag-copy-box">
                <div className="ag-copy-box-head">
                  <span>复制内容</span>
                  <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyGuideSnippet('install', AG_INSTALL_CMD)}>
                    {guideCopiedKey === 'install' ? '已复制' : '复制'}
                  </button>
                </div>
                <pre>{AG_INSTALL_CMD}</pre>
              </div>
            </li>
            <li>
              <h4>登录 Agentic Wallet</h4>
              <p>将以下官方登录提示词发送给同一个 AI Agent，启动钱包登录程序。</p>
              <div className="ag-copy-box">
                <div className="ag-copy-box-head">
                  <span>复制内容</span>
                  <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyGuideSnippet('login', AG_LOGIN_PROMPT)}>
                    {guideCopiedKey === 'login' ? '已复制' : '复制'}
                  </button>
                </div>
                <pre>{AG_LOGIN_PROMPT}</pre>
              </div>
            </li>
            <li>
              <h4>扫描二维码确认登录</h4>
              <p>在 Binance App 中进入 Agentic Wallet，扫描 Agent 环境显示的登录二维码，并在 App 中确认登录。</p>
              <div className="ag-guide-tip">二维码由 Agentic Wallet 官方工具生成，Vault 不生成登录二维码，也不接管钱包登录。登录后可复制以下指令检查钱包状态。</div>
              <div className="ag-copy-box">
                <div className="ag-copy-box-head">
                  <span>复制内容</span>
                  <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyGuideSnippet('check', AG_CHECK_WALLET_PROMPT)}>
                    {guideCopiedKey === 'check' ? '已复制' : '复制'}
                  </button>
                </div>
                <pre>{AG_CHECK_WALLET_PROMPT}</pre>
              </div>
            </li>
            <li>
              <h4>配置 MEMO Vault MCP</h4>
              <p>在「授权与 MCP」中创建 Agent 访问授权，选择对应主体并复制专属 MCP 配置，将其添加到同一个 Agent 环境中。请勿公开 Token。</p>
              <div className="actions">
                <button type="button" className="secondary-button" onClick={() => { setShowOnboardingGuide(false); mcpPanelRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' }); }}>
                  前往 MCP 客户端配置
                </button>
                {onOpenBilling && (
                  <button type="button" className="secondary-button" onClick={() => { setShowOnboardingGuide(false); onOpenBilling(); }}>
                    查看服务价格
                  </button>
                )}
              </div>
            </li>
            <li>
              <h4>开始使用记忆服务</h4>
              <p>将以下示例任务发送给 Agent。Agent 根据访问授权调用记忆，并按用户同意及钱包安全规则完成支付。</p>
              <div className="ag-copy-box">
                <div className="ag-copy-box-head">
                  <span>复制内容</span>
                  <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyGuideSnippet('task', AG_FIRST_TASK_PROMPT)}>
                    {guideCopiedKey === 'task' ? '已复制' : '复制'}
                  </button>
                </div>
                <pre>{AG_FIRST_TASK_PROMPT}</pre>
              </div>
              <details className="ag-optional-box">
                <summary>可选：设置限定范围内的支付授权</summary>
                <p>仅在您希望免逐次确认时使用。实际收款方、服务和消费限制须经过核验及程序化执行。</p>
                <div className="ag-copy-box">
                  <div className="ag-copy-box-head">
                    <span>复制内容</span>
                    <button type="button" className="secondary-button grant-copy-mini" disabled={!paymentPolicyPrompt} onClick={() => void copyGuideSnippet('pay', paymentPolicyPrompt)}>
                      {guideCopiedKey === 'pay' ? '已复制' : '复制'}
                    </button>
                  </div>
                  <pre>{paymentPolicyPrompt || "读取到服务价格后可复制支付指引。"}</pre>
                </div>
              </details>
            </li>
          </ol>
          <div className="actions right">
            <button type="button" className="primary-button" onClick={() => setShowOnboardingGuide(false)}>完成</button>
          </div>
        </section>
      </div>
    )}

    {simStage === 'quote' && simQuote && (
      <div className="modal-backdrop" onMouseDown={e => { if (e.target === e.currentTarget && !simBusy) void cancelSimulateX402(); }}>
        <section className="panel x402-sim-dialog" role="dialog" aria-modal="true">
          <h2>记忆服务报价</h2>
          <div className="ag-guide-intro">权限预检通过 · 报价不代表已支付</div>
          <div className="x402-kv-grid">
            <span>订单</span><code>{simQuote.order_id}</code>
            <span>主体</span><code>{simQuote.subject}</code>
            <span>付款身份</span><span>支付验证时自动识别</span>
            <span>协议</span><span>{simQuote.protocol}</span>
            <span>服务</span><code>{simQuote.operation}</code>
            <span>命名空间</span><code>{simQuote.namespace_display}</code>
            <span>服务费</span><strong>{formatPerCallPrice(simQuote.amount, simQuote.currency)} / 次</strong>
            <span>网络</span><span>{simQuote.network}</span>
          </div>
          <p className="muted">支付后仍需复核授权；服务暂时失败可使用原订单免重复扣费重试。</p>
          <div className="actions right">
            <button type="button" className="secondary-button" disabled={simBusy} onClick={() => void cancelSimulateX402()}>取消</button>
            <button type="button" className="primary-button" disabled={simBusy} onClick={() => setSimStage('test')}>模拟 Agent 支付</button>
          </div>
        </section>
      </div>
    )}

    {simStage === 'test' && simQuote && (
      <div className="modal-backdrop" onMouseDown={e => { if (e.target === e.currentTarget && !simBusy) void cancelSimulateX402(); }}>
        <section className="panel x402-sim-dialog" role="dialog" aria-modal="true">
          <h2>Agent 支付结果测试</h2>
          <div className="ag-guide-tip">模拟外部 Agent 侧 x402 流程与服务端核验状态机（写入订单与审计记录，不扣取真实链上资金）。</div>
          <div className="x402-kv-grid">
            <span>订单</span><code>{simQuote.order_id}</code>
            <span>协议</span><span>x402 v2 · BNB Smart Chain</span>
            <span>服务费</span><strong>{formatPerCallPrice(simQuote.amount, simQuote.currency)}</strong>
          </div>
          <label>
            模拟场景
            <select value={simScenario} disabled={simBusy} onChange={e => setSimScenario(e.target.value as X402SimScenario)}>
              <option value="ok">已获明确授权，自动支付并交付成功（已完成）</option>
              <option value="service_retry">支付成功，服务暂时受阻（待重试）</option>
              <option value="revoked_after_pay">支付成功，授权已撤销（待退款）</option>
              <option value="identity_failed">付款身份或 Agent ID 验证未通过（支付失败 · 未扣费）</option>
              <option value="payment_failed">钱包余额或 x402 额度不足（支付失败 · 未扣费）</option>
              <option value="cancel">用户取消支付（已取消）</option>
            </select>
          </label>
          <div className="actions right">
            <button type="button" className="secondary-button" disabled={simBusy} onClick={() => void cancelSimulateX402()}>取消测试</button>
            <button type="button" className="primary-button" disabled={simBusy} onClick={() => void runSimulateX402Scenario(simQuote.order_id, simScenario)}>
              {simBusy ? '运行中…' : '运行模拟'}
            </button>
          </div>
        </section>
      </div>
    )}

    {simOrderDetail && (
      <div className="modal-backdrop" onMouseDown={e => { if (e.target === e.currentTarget && !simBusy) setSimOrderDetail(null); }}>
        <section className="panel x402-sim-dialog" role="dialog" aria-modal="true">
          <h2>调用订单 · {simOrderDetail.order_id}</h2>
          <div className="x402-kv-grid">
            <span>状态</span>
            <span>
              <span className={`billing-status-badge ${simOrderDetail.status}`}>{simOrderDetail.status_label}</span>
            </span>
            <span>Agent</span><code>{simOrderDetail.subject}</code>
            <span>Agent ID</span><span>{simOrderDetail.agent_id_name || '—'}</span>
            <span>付款钱包</span><code className="agent-wallet-cell">{simOrderDetail.payer_wallet || '—'}</code>
            <span>服务</span><code>{simOrderDetail.operation}</code>
            <span>报价服务费</span><span>{formatPerCallPrice(simOrderDetail.amount, simOrderDetail.currency)}</span>
            <span>实际净支付</span><span>{formatPerCallPrice(simOrderDetail.net_amount, simOrderDetail.currency)}{simOrderDetail.is_sandbox ? '（模拟）' : ''}</span>
            <span>交易 Hash</span><code className="agent-wallet-cell">{simOrderDetail.tx_hash || '—'}</code>
          </div>
          {simOrderDetail.failure_reason && <p className="ag-guide-tip">原因说明：{simOrderDetail.failure_reason}</p>}
          {simOrderDetail.status === 'delivered' && (
            <p className="muted">已交付 {simOrderDetail.delivered_count} 条授权记忆。历史订单不再展示正文。</p>
          )}
          {simOrderDetail.status === 'settled' && (
            <div className="ag-guide-intro">已支付，无需再次付款，可直接使用原订单幂等重试交付。</div>
          )}
          {simOrderDetail.status === 'settled_undelivered' && (
            <div className="ag-guide-tip">访问权限已失效，拒绝交付记忆上下文，已进入待退款处置。</div>
          )}
          <div className="actions right">
            {simOrderDetail.status === 'settled' && (
              <button type="button" className="primary-button" disabled={simBusy} onClick={() => void runSimulateX402Scenario(simOrderDetail.order_id, 'retry_deliver')}>
                {simBusy ? '重试中…' : '重试交付'}
              </button>
            )}
            {onOpenBilling && (
              <button type="button" className="secondary-button" onClick={() => { setSimOrderDetail(null); onOpenBilling(); }}>
                前往用量与支付查看
              </button>
            )}
            <button type="button" className="secondary-button" onClick={() => setSimOrderDetail(null)}>关闭</button>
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
        {form.mode === 'approved_pack' && <p role="status" className="muted">{t.draftReady}（含 {draft?.included_count ?? 0} 条记忆，2 小时内有效）</p>}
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
                <strong>Memory Pack 按 Token 扫码结算</strong>
                <span className="grant-payment-sub">
                  {draft.included_count} 条记忆 · {(draft.estimated_tokens ?? 0).toLocaleString()} Tokens × {draft.unit_price_per_1k ?? 0.002} {draft.currency ?? 'USDC'} / 1K
                </span>
              </div>
              <span className={(qrOrder ? qrOrder.sandbox_mode : draft.sandbox_mode !== false) ? 'grant-pay-badge sandbox' : 'grant-pay-badge live'}>
                {(qrOrder ? qrOrder.sandbox_mode : draft.sandbox_mode !== false) ? '本地沙盒 · 免扣真币' : 'BNB Smart Chain (BEP20)'}
              </span>
            </div>

            {qrLoading && <p className="grant-payment-step">正在生成收款二维码与链上对账订单…</p>}

            {!qrLoading && qrOrder?.status === 'settled' && (
              <div className="grant-qr-settled" role="status">
                <div>
                  <strong>已确认链上收款 {formatFee(qrOrder.amount_usdc)} {qrOrder.currency}</strong>
                  <small>
                    付款地址：{qrOrder.payer_wallet ? `${qrOrder.payer_wallet.slice(0, 6)}…${qrOrder.payer_wallet.slice(-4)}` : '—'}
                    {qrOrder.agent_id_name ? ` · ${qrOrder.agent_id_name}` : ''}
                    {qrOrder.tx_hash ? ` · Tx: ${qrOrder.tx_hash.slice(0, 12)}…${qrOrder.tx_hash.slice(-6)}` : ''}
                  </small>
                </div>
                <span className="billing-status-badge delivered">已核销</span>
              </div>
            )}

            {!qrLoading && qrOrder && qrOrder.status !== 'settled' && !walletInfo && (
              <div className="grant-qr-box">
                <div className="grant-qr-visual">
                  <img src={qrOrder.qr_svg_data_url} alt="BNB Smart Chain USDC 收款二维码" className="grant-qr-img" />
                </div>
                <div className="grant-qr-details">
                  <div className="grant-qr-row">
                    <span className="grant-qr-label">应付精确金额</span>
                    <div className="grant-qr-val-group">
                      <strong className="grant-qr-exact-amount">{formatFee(qrOrder.amount_usdc)} {qrOrder.currency}</strong>
                      <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyPayField('amount', formatFee(qrOrder.amount_usdc))}>
                        {copiedField === 'amount' ? '已复制' : '复制金额'}
                      </button>
                    </div>
                  </div>
                  <div className="grant-qr-row">
                    <span className="grant-qr-label">收款地址</span>
                    <div className="grant-qr-val-group">
                      <code className="grant-qr-addr" title={qrOrder.payee_address}>
                        {qrOrder.payee_address.slice(0, 10)}…{qrOrder.payee_address.slice(-8)}
                      </code>
                      <button type="button" className="secondary-button grant-copy-mini" onClick={() => void copyPayField('address', qrOrder.payee_address)}>
                        {copiedField === 'address' ? '已复制' : '复制地址'}
                      </button>
                    </div>
                  </div>
                  <p className="grant-qr-hint">
                    使用手机<strong>币安 Web3 钱包</strong>扫码，选择 <strong>USDC (BEP20)</strong> 并输入上方金额，到账后自动核销。
                  </p>
                  <div className="grant-qr-actions">
                    {qrOrder.sandbox_mode ? (
                      <button type="button" className="primary-button" disabled={busy || qrChecking} onClick={() => void triggerQrCheck({ simulateSandbox: true })}>
                        {qrChecking ? '核销中…' : '模拟手机扫码付款成功（沙盒）'}
                      </button>
                    ) : (
                      <>
                        <span className="grant-qr-polling">
                          <span className="grant-qr-dot" aria-hidden="true" />
                          每 3 秒自动查账
                        </span>
                        <button type="button" className="secondary-button grant-copy-mini" disabled={busy || qrChecking} onClick={() => void triggerQrCheck()}>
                          {qrChecking ? '查账中…' : '立即查账'}
                        </button>
                      </>
                    )}
                  </div>
                  <details className="grant-qr-more">
                    <summary>其他方式：粘贴 TxHash 或连接浏览器钱包</summary>
                    <div className="grant-qr-more-body">
                      <div className="grant-tx-verify-row">
                        <input
                          type="text"
                          value={manualTxHash}
                          onChange={e => setManualTxHash(e.target.value)}
                          placeholder="粘贴 BNB Chain 交易哈希 0x…"
                          disabled={busy || qrChecking}
                        />
                        <button
                          type="button"
                          className="secondary-button"
                          disabled={busy || qrChecking || manualTxHash.trim().length < 10}
                          onClick={() => void triggerQrCheck({ txHash: manualTxHash })}
                        >
                          核验哈希
                        </button>
                      </div>
                      <div className="grant-wallet-actions">
                        <button type="button" className="secondary-button" disabled={busy || walletBusy} onClick={() => void connectInjectedWallet()}>
                          {walletBusy ? '连接中…' : '改用浏览器 Web3 钱包插件直接支付'}
                        </button>
                        {qrOrder.sandbox_mode && (
                          <button type="button" className="secondary-button" disabled={busy || walletBusy} onClick={() => void connectSandboxWallet()}>
                            改用沙盒插件钱包签名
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
                  <span>余额：{walletInfo.usdc_balance} {draft.currency ?? 'USDC'}</span>
                </div>
                <button type="button" className="secondary-button grant-wallet-switch" disabled={busy || walletBusy} onClick={() => { setWalletInfo(null); setWalletSource(null); }}>返回扫码支付</button>
              </div>
            )}

            {paymentStep && <p className="grant-payment-step">{paymentStep}</p>}
          </div>
        )}
      </>}
      <div className="actions right"><button type="button" className="secondary-button" disabled={busy} onClick={() => { setShowForm(false); onDraftUsed(); }}>{t.cancel}</button><button className="primary-button" disabled={busy || !form.confirm_transfer || !form.project_ids.length || !form.kinds.length || !form.operations.length || (form.mode === 'live_scope' && !form.confirm_future_allow) || (form.mode === 'approved_pack' && !form.draft_id) || (needsPackPayment && qrOrder?.status !== 'settled' && !walletInfo)}>{busy ? (paymentStep || '处理中…') : needsPackPayment ? (qrOrder?.status === 'settled' ? '已收款 · 立即生成授权凭证' : walletInfo ? `钱包支付 ${formatFee(draft?.amount_usdc ?? 0)} ${draft?.currency ?? 'USDC'} 并创建授权` : '等待扫码付款完成后创建授权') : t.create}</button></div>
      {error && <p className="error-banner" role="alert">{error}</p>}
    </form></div>}
  </section>;
}
