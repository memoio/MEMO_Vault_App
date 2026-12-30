import ChatSelect from './ChatSelect';
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from 'react';
import type { ProjectSpace } from './api';
import {
  getCurrentLocale,
  localizeKnownTemplateText,
  localizeProjectLabel,
  localizeServerText,
  pickLocale,
  useI18n,
} from './i18n';
import { isActiveGatewayMode, ownerFetch } from './ownerSession';
import { gatewayChatRequest, gatewayUploadChatAttachment } from './gatewayAdapter';
import './agentChat.css';

type Model = { id: string; name: string; agent_id: string; agent_name: string };
type Session = { id: string; project_id: string; title: string; updated_at: string; generating?: boolean | number };
type ContextSource = {
  id: string;
  source_type: 'memory' | 'knowledge';
  title: string;
  snippet: string;
  project_id: string;
  project_name: string;
  score: number;
  kind?: string;
  memory_type?: string | null;
  revision?: number | null;
  doc_id?: string | null;
  topic_id?: string | null;
  available?: boolean;
};
type ContextMeta = {
  status: 'disabled' | 'ready' | 'empty' | 'partial_failure' | 'failed';
  project_id: string;
  subtree_project_ids: string[];
  query: string;
  memory_status: string;
  knowledge_status: string;
  sources: ContextSource[];
  trimmed: boolean;
  error_message?: string | null;
};
type Message = {
  id: string;
  role: string;
  content: string;
  status: string;
  model_id: string | null;
  agent_id?: string | null;
  framework_version?: string | null;
  use_project_context?: boolean;
  context_status?: string | null;
  context_meta?: ContextMeta | null;
  events?: { type: string; content: string }[];
};
type Detail = Session & { messages: Message[] };
type Selection = { model: string; agent: string };
type UploadedAttachment = {
  attachment_id: string;
  transfer_id?: string;
  filename: string;
  kind?: 'document' | 'image';
  width?: number | null;
  height?: number | null;
  image_data_url?: string;
  char_count: number;
  truncated: boolean;
  content: string;
  snippet: string;
};

const defaultSelection: Selection = { model: 'qwen', agent: 'default' };
const validModels = new Set(['qwen', 'qwen-1', 'qwen-2', 'qwen-3']);
const validAgents = new Set(['default', 'openhands', 'swe', 'agentlab']);
const selectionKey = (id: string) => `everos.agent-chat.selection.${id}`;
const USE_CONTEXT_KEY = 'everos.agent-chat.use-project-context';
const RAG_NOTICE_DISMISSED_KEY = 'everos.agent-chat.rag-notice-dismissed';

const modelLabels: Record<string, string> = {
  qwen: 'Qwen3.5-0.8B',
  'qwen-1': 'Qwen3.5-0.8B-o',
  'qwen-2': 'Qwen3.5-0.8B-s',
  'qwen-3': 'Qwen3.5-0.8B-a',
};

function saveSelection(id: string, selection: Selection) {
  try {
    localStorage.setItem(selectionKey(id), JSON.stringify(selection));
  } catch {
    /* Storage may be unavailable. */
  }
}

function readSelection(session: Detail): Selection {
  try {
    const raw = localStorage.getItem(selectionKey(session.id));
    if (raw) {
      const saved = JSON.parse(raw);
      if (validModels.has(saved.model) && validAgents.has(saved.agent)) return saved;
    }
  } catch {
    /* Fall back to message history. */
  }
  const last = [...session.messages]
    .reverse()
    .find((m) => m.model_id && m.agent_id && validModels.has(m.model_id) && validAgents.has(m.agent_id));
  return last ? { model: last.model_id!, agent: last.agent_id! } : defaultSelection;
}

function readBoolStorage(key: string, fallback: boolean): boolean {
  try {
    const val = localStorage.getItem(key);
    if (val === 'true') return true;
    if (val === 'false') return false;
  } catch {
    /* ignore */
  }
  return fallback;
}

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  if (isActiveGatewayMode()) return gatewayChatRequest<T>(path, init);
  const r = await ownerFetch(`/api/v1/agent-chat${path}`, init);
  const b = await r.json();
  if (!r.ok) {
    const detail =
      typeof b?.detail === 'string'
        ? b.detail
        : typeof b?.detail?.message === 'string'
          ? b.detail.message
          : pickLocale('请求失败', 'Request failed');
    throw new Error(localizeServerText(detail, getCurrentLocale()));
  }
  return b.data as T;
}

export default function AgentChatPage({ projects }: { projects: ProjectSpace[] }) {
  const { locale, tr } = useI18n();
  const [project, setProject] = useState('');
  const [models, setModels] = useState<Model[]>([]);
  const [model, setModel] = useState('qwen');
  const [agent, setAgent] = useState('default');
  const [useProjectContext, setUseProjectContext] = useState<boolean>(() =>
    readBoolStorage(USE_CONTEXT_KEY, true),
  );
  const [showRagNotice, setShowRagNotice] = useState<boolean>(
    () => !readBoolStorage(RAG_NOTICE_DISMISSED_KEY, false),
  );
  const [retrievalAlert, setRetrievalAlert] = useState('');
  const [sessions, setSessions] = useState<Session[]>([]);
  const [detail, setDetail] = useState<Detail | null>(null);
  const [text, setText] = useState('');
  const [search, setSearch] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [renaming, setRenaming] = useState(false);
  const [titleDraft, setTitleDraft] = useState('');
  const [renameBusy, setRenameBusy] = useState(false);
  const [deleteBusy, setDeleteBusy] = useState<string | null>(null);
  const [attachments, setAttachments] = useState<UploadedAttachment[]>([]);
  const [uploadingFile, setUploadingFile] = useState(false);

  const eventLabels: Record<string, string> = {
    retrieving_context: tr('检索项目记忆', 'Retrieving Context'),
    context_ready: tr('参考资料就绪', 'Context Ready'),
    context_partial: tr('部分来源降级', 'Partial Context'),
    context_failed: tr('项目检索失败', 'Retrieval Failed'),
    framework_started: tr('框架已启动', 'Framework Started'),
    model_request: tr('请求本地模型', 'Querying Local Model'),
    framework_completed: tr('运行完成', 'Completed'),
  };

  function messageName(m: Message): string {
    const version = m.framework_version;
    if (version) {
      if (version.startsWith('OpenHands')) return 'OpenHands';
      if (version.startsWith('SWE-agent')) return 'SWE-agent';
      if (version.startsWith('AgentLab')) return 'AgentLab';
      return version;
    }
    return m.agent_id === 'openhands'
      ? tr('OpenHands（历史模型调用）', 'OpenHands (Legacy Run)')
      : m.agent_id === 'swe'
        ? tr('SWE（历史模型调用）', 'SWE (Legacy Run)')
        : m.agent_id === 'agentlab'
          ? tr('AgentLab（历史模型调用）', 'AgentLab (Legacy Run)')
          : 'Default Agent';
  }

  function pendingStageText(m: Message): string {
    const last = m.events?.[m.events.length - 1];
    if (!last) return tr('任务已提交，正在后台处理或等待排队…', 'Task submitted; queued or running in background…');
    if (last.type === 'retrieving_context') return tr('正在检索当前项目及子项目的正式记忆与 Knowledge…', 'Retrieving canonical memories and Knowledge in project subtree…');
    if (last.type === 'context_ready' || last.type === 'context_partial') return tr('已整理项目参考资料，正在等待本地模型回复…', 'Project references assembled; awaiting local model response…');
    if (last.type === 'model_request') return tr('正在等待本地模型生成回复…', 'Generating response from local model…');
    return tr('后台生成中或等待排队，可切换会话或页面…', 'Generating in background; safe to switch sessions or pages…');
  }

  function contextSummaryLabel(meta: ContextMeta): string {
    if (meta.status === 'disabled') return tr('未启用项目记忆', 'Project Memory Off');
    if (meta.status === 'failed') return tr('项目记忆检索失败', 'Retrieval Failed');
    const available = meta.sources.filter((s) => s.available !== false);
    const memCount = available.filter((s) => s.source_type === 'memory').length;
    const knCount = available.filter((s) => s.source_type === 'knowledge').length;
    if (meta.status === 'partial_failure') {
      return available.length > 0
        ? tr(`部分来源失败 · 已参考 ${available.length} 条`, `Partial failure · ${available.length} refs used`)
        : tr('部分来源检索失败 · 无可用参考', 'Partial failure · No refs available');
    }
    if (available.length === 0) return tr('未命中相关项目资料', 'No matching project refs');
    const parts: string[] = [];
    if (memCount > 0) parts.push(tr(`${memCount} 条正式记忆`, `${memCount} memories`));
    if (knCount > 0) parts.push(tr(`${knCount} 条 Knowledge`, `${knCount} Knowledge docs`));
    return tr(`已参考 ${parts.join(' · ')}`, `Referenced ${parts.join(' · ')}`);
  }

  const textAreaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const listSequence = useRef(0);
  const selectionSequence = useRef(0);
  const activeProject = useRef(project);
  activeProject.current = project;
  const lastAlertedMessageId = useRef<string | null>(null);

  useLayoutEffect(() => {
    const el = textAreaRef.current;
    if (el) {
      el.style.height = 'auto';
      el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
    }
  }, [text]);

  const current = models.find((m) => m.id === model);
  const pending = !!detail?.messages.some((m) => m.status === 'pending');
  const activeSession = useRef<string | null>(null);
  activeSession.current = detail?.id ?? null;

  const refresh = useCallback(async () => {
    const sequence = ++listSequence.current;
    if (!project) {
      setSessions([]);
      return;
    }
    const q = new URLSearchParams({ project_id: project });
    if (search) q.set('q', search);
    const result = await api<{ sessions: Session[] }>(`/sessions?${q}`);
    if (sequence === listSequence.current && activeProject.current === project) setSessions(result.sessions);
  }, [project, search]);

  useEffect(() => {
    if (!project && projects.length) {
      setProject(projects.find((p) => p.project_id === 'personal')?.project_id ?? projects[0].project_id);
    }
  }, [projects, project]);

  useEffect(() => {
    api<{ models: Model[] }>('/models')
      .then((x) => setModels(x.models))
      .catch((e) => setError(e.message));
  }, []);

  useEffect(() => {
    if (models.length && !models.some((item) => item.id === model)) {
      setModel(models[0].id);
    }
  }, [models, model]);

  useEffect(() => {
    refresh().catch((e) => setError(e.message));
  }, [refresh]);

  useEffect(() => {
    const timer = window.setInterval(() => {
      void refresh().catch(() => {});
    }, 3000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  useEffect(() => {
    if (!pending || !detail?.id) return;
    const id = detail.id;
    let cancelled = false;
    const timer = window.setInterval(() => {
      void api<Detail>(`/sessions/${id}`)
        .then((result) => {
          if (!cancelled && activeSession.current === id) {
            setDetail(result);
            const last = result.messages[result.messages.length - 1];
            if (
              last &&
              last.role === 'assistant' &&
              last.status === 'failed' &&
              last.context_status === 'failed' &&
              lastAlertedMessageId.current !== last.id
            ) {
              lastAlertedMessageId.current = last.id;
              setRetrievalAlert(
                localizeServerText(
                  last.context_meta?.error_message ||
                    last.content ||
                    pickLocale(
                      '项目记忆检索失败，已中止本轮回答。可重试或关闭「使用项目记忆」后继续。',
                      'Project memory retrieval failed; response aborted. Retry or turn off "Use Project Memory".',
                    ),
                  getCurrentLocale(),
                ),
              );
            }
          }
        })
        .catch(() => {});
    }, 2000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [detail?.id, pending]);

  function toggleProjectContext() {
    setUseProjectContext((prev) => {
      const next = !prev;
      try {
        localStorage.setItem(USE_CONTEXT_KEY, String(next));
      } catch {
        /* ignore */
      }
      return next;
    });
  }

  function dismissRagNotice() {
    setShowRagNotice(false);
    try {
      localStorage.setItem(RAG_NOTICE_DISMISSED_KEY, 'true');
    } catch {
      /* ignore */
    }
  }

  async function create() {
    if (!project || busy) return;
    const sequence = ++selectionSequence.current;
    try {
      const created = await api<Detail>('/sessions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ project_id: project }),
      });
      if (sequence === selectionSequence.current) {
        setRenaming(false);
        setModel(defaultSelection.model);
        setAgent(defaultSelection.agent);
        setDetail(created);
        setRetrievalAlert('');
      }
      await refresh();
      setError('');
    } catch (e) {
      setError(String(e));
    }
  }

  async function select(id: string) {
    if (busy) return;
    const sequence = ++selectionSequence.current;
    try {
      const s = await api<Detail>(`/sessions/${id}`);
      if (sequence !== selectionSequence.current) return;
      const selection = readSelection(s);
      setModel(selection.model);
      setAgent(selection.agent);
      setDetail(s);
      setProject(s.project_id);
      setRenaming(false);
      setRetrievalAlert('');
      setError('');
    } catch (e) {
      if (sequence === selectionSequence.current) setError(String(e));
    }
  }

  async function removeSession(session: Session) {
    if (busy || deleteBusy) return;
    const displayTitle = localizeKnownTemplateText(session.title, locale);
    if (!window.confirm(tr(`确定删除会话“${displayTitle}”吗？该会话的所有消息也将删除，无法撤销。`, `Delete session "${displayTitle}" and all its messages? This cannot be undone.`))) return;
    setDeleteBusy(session.id);
    setError('');
    try {
      await api(`/sessions/${session.id}`, { method: 'DELETE' });
      setSessions((previous) => previous.filter((item) => item.id !== session.id));
      try {
        localStorage.removeItem(selectionKey(session.id));
      } catch {
        /* Storage may be unavailable. */
      }
      if (detail?.id === session.id) {
        setDetail(null);
        setRenaming(false);
        setRetrievalAlert('');
      }
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : tr('删除会话失败', 'Failed to delete session'));
    } finally {
      setDeleteBusy(null);
    }
  }

  async function rename() {
    if (!detail || renameBusy) return;
    const title = titleDraft.trim();
    if (!title || title.length > 100) {
      setError(tr('会话名称须为 1 到 100 个字符', 'Session title must be 1–100 characters'));
      return;
    }
    setRenameBusy(true);
    try {
      const result = await api<Detail>(`/sessions/${detail.id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title }),
      });
      setDetail(result);
      setRenaming(false);
      setError('');
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : tr('重命名失败', 'Failed to rename session'));
    } finally {
      setRenameBusy(false);
    }
  }

  async function handleFileSelect(file: File | undefined) {
    if (!file) return;
    setError('');
    setUploadingFile(true);
    try {
      if (isActiveGatewayMode()) {
        const uploaded = await gatewayUploadChatAttachment(file);
        setAttachments((prev) => [...prev, uploaded]);
        return;
      }
      const form = new FormData();
      form.append('file', file);
      const res = await ownerFetch('/api/v1/agent-chat/attachments', {
        method: 'POST',
        body: form,
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        const detailObj = typeof body.detail === 'object' ? body.detail : undefined;
        throw new Error(detailObj?.message || (typeof body.detail === 'string' ? body.detail : tr('附件解析失败', 'Failed to parse attachment')));
      }
      setAttachments((prev) => [...prev, body.data as UploadedAttachment]);
    } catch (e) {
      setError(e instanceof Error ? e.message : tr('附件上传失败', 'Attachment upload failed'));
    } finally {
      setUploadingFile(false);
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  }

  async function send() {
    if (!text.trim() || !current || !project || busy || pending) return;
    const value = text;
    const currentAttachments = attachments;
    setBusy(true);
    setError('');
    setRetrievalAlert('');
    setText('');
    let s = detail;
    try {
      if (!s || s.project_id !== project) {
        s = await api<Detail>('/sessions', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ project_id: project }),
        });
      }
      saveSelection(s.id, { model, agent });
      setDetail({
        ...s,
        messages: [
          ...s.messages,
          { id: 'user-pending', role: 'user', content: value, status: 'completed', model_id: model },
          {
            id: 'assistant-pending',
            role: 'assistant',
            content: useProjectContext
              ? tr('正在检索当前项目及子项目的正式记忆与 Knowledge…', 'Retrieving canonical memories and Knowledge in project subtree…')
              : tr('任务已提交，正在后台生成或等待排队…', 'Task submitted; generating in background…'),
            status: 'pending',
            model_id: model,
            use_project_context: useProjectContext,
          },
        ],
      });
      const result = await api<Detail>(`/sessions/${s.id}/messages`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          content: value,
          model_id: model,
          agent_id: agent,
          request_id: crypto.randomUUID(),
          use_project_context: useProjectContext,
          attached_materials: currentAttachments.map((att, idx) => {
            const isImage = att.kind === 'image' || Boolean(att.image_data_url);
            return {
              ref_id: `M${idx + 1}`,
              source_type: isImage ? 'image_attachment' : 'file_attachment',
              title: att.filename,
              source_url: '',
              content: att.content,
              ...(att.image_data_url ? { image_data_url: att.image_data_url } : {}),
            };
          }),
          ...(isActiveGatewayMode()
            ? { gateway_attachment_transfers: currentAttachments.map((att) => att.transfer_id).filter(Boolean) }
            : {}),
        }),
      });
      setDetail(result);
      setAttachments([]);
      await refresh();
    } catch (e) {
      setError(String(e));
      setText(value);
      if (s) {
        try {
          setDetail(await api<Detail>(`/sessions/${s.id}`));
        } catch {
          /* retain visible error */
        }
      }
    } finally {
      setBusy(false);
    }
  }

  function key(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void send();
    }
  }

  return (
    <section className="agent-chat-workspace">
      <div className="agent-chat-toolbar">
        <strong>{tr('对话空间', 'Workspace')}</strong>
        <ChatSelect
          label={tr('选择项目空间', 'Select project space')}
          prefix="Chat in"
          placement="below"
          placeholder={tr('请选择', 'Select')}
          emptyLabel={tr('暂无选项', 'No options')}
          value={project}
          disabled={busy || !projects.length}
          options={projects.map((p) => ({ value: p.project_id, label: localizeProjectLabel(p.name, locale) }))}
          onChange={(value) => {
            selectionSequence.current++;
            setSessions([]);
            setProject(value);
            setDetail(null);
            setModel(defaultSelection.model);
            setAgent(defaultSelection.agent);
            setRenaming(false);
            setRetrievalAlert('');
          }}
        />
        <span>{tr('本地模型 · 文本对话 · 支持项目记忆 RAG', 'Local Models · Text Chat · Project Memory RAG')}</span>
      </div>
      {error && (
        <div className="notice error" role="alert">
          {error}
        </div>
      )}
      <div className="agent-chat-grid">
        <aside className="agent-chat-sessions">
          <div className="agent-sessions-heading">
            <strong>Sessions</strong>
            <small>{tr('对话记录', 'History')}</small>
          </div>
          <button className="agent-new" disabled={!project || busy} onClick={() => void create()}>
            {tr('＋ 新建对话', '+ New Chat')}
          </button>
          <input
            aria-label={tr('搜索会话标题', 'Search session titles')}
            placeholder={tr('搜索会话标题', 'Search sessions…')}
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
          <div className="agent-session-list">
            {sessions.length === 0 ? (
              <p>{tr('暂无对话记录', 'No sessions yet')}</p>
            ) : (
              sessions.map((s) => (
                <div className={`agent-session-row ${detail?.id === s.id ? 'active' : ''}`} key={s.id}>
                  <button
                    className="agent-session-open"
                    onClick={() => void select(s.id)}
                    disabled={!!deleteBusy}
                  >
                    <strong>{localizeKnownTemplateText(s.title, locale)}</strong>
                    <small>
                      {localizeProjectLabel(projects.find((p) => p.project_id === s.project_id)?.name ?? s.project_id, locale)} · {s.updated_at}
                      {!!s.generating && <span className="agent-session-running">{tr(' · 后台生成中', ' · Generating')}</span>}
                    </small>
                  </button>
                  <button
                    className="agent-session-delete"
                    aria-label={tr(`删除会话 ${localizeKnownTemplateText(s.title, locale)}`, `Delete session ${localizeKnownTemplateText(s.title, locale)}`)}
                    title={s.generating ? tr('会话正在生成，完成后可删除', 'Wait for generation to finish before deleting') : tr('删除会话', 'Delete session')}
                    disabled={busy || !!deleteBusy || !!s.generating}
                    onClick={() => void removeSession(s)}
                  >
                    <svg
                      width="16"
                      height="16"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="1.8"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      aria-hidden="true"
                    >
                      <path d="M4 7h16M10 11v6m4-6v6M5.5 7l1 13h11l1-13M9 7V4h6v3" />
                    </svg>
                  </button>
                </div>
              ))
            )}
          </div>
        </aside>
        <div className="agent-chat-main">
          <div className="agent-conversation-heading">
            <div className="agent-title-group">
              {renaming && detail ? (
                <form
                  className="agent-rename-form"
                  onSubmit={(e) => {
                    e.preventDefault();
                    void rename();
                  }}
                >
                  <input
                    aria-label={tr('会话名称', 'Session title')}
                    autoFocus
                    maxLength={100}
                    value={titleDraft}
                    onChange={(e) => setTitleDraft(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Escape') setRenaming(false);
                    }}
                  />
                  <button type="submit" disabled={renameBusy}>
                    {tr('保存', 'Save')}
                  </button>
                  <button type="button" onClick={() => setRenaming(false)}>
                    {tr('取消', 'Cancel')}
                  </button>
                </form>
              ) : (
                <>
                  <strong>{localizeKnownTemplateText(detail?.title, locale) || tr('新对话', 'New Chat')}</strong>
                  {detail && (
                    <button
                      className="agent-rename"
                      aria-label={tr('重命名会话', 'Rename session')}
                      title={tr('重命名会话', 'Rename session')}
                      disabled={busy}
                      onClick={() => {
                        setTitleDraft(detail.title);
                        setRenaming(true);
                        setError('');
                      }}
                    >
                      <svg
                        width="15"
                        height="15"
                        viewBox="0 0 24 24"
                        fill="none"
                        stroke="currentColor"
                        strokeWidth="1.8"
                        strokeLinecap="round"
                        strokeLinejoin="round"
                        aria-hidden="true"
                      >
                        <path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L8 18l-4 1 1-4z" />
                      </svg>
                    </button>
                  )}
                </>
              )}
            </div>
            <span>{tr('会话保存在本机', 'Stored locally')}</span>
          </div>
          <div className="agent-messages">
            {!detail?.messages.length ? (
              <div className="agent-welcome">
                <div className="agent-welcome-icon">✦</div>
                <h2>{tr('对话 Agent', 'Chat Agent')}</h2>
                <p>{tr('选择项目和模型，开始一段结合项目记忆的本地对话。', 'Select a project and local model to chat with your personal memory context.')}</p>
                <small>{tr('开启「使用项目记忆」后，将自动检索当前项目及子项目下已确认的正式记忆与 Knowledge。', 'When "Use Project Memory" is enabled, canonical memories and Knowledge docs in the current project subtree are retrieved automatically.')}</small>
              </div>
            ) : (
              detail.messages.map((m, index) => {
                const meta = m.context_meta;
                const memorySources = meta?.sources.filter((s) => s.source_type === 'memory') ?? [];
                const knowledgeSources = meta?.sources.filter((s) => s.source_type === 'knowledge') ?? [];
                return (
                  <article key={m.id} className={`agent-message ${m.role}`}>
                    {m.role !== 'user' && <div className="agent-message-name">{messageName(m)}</div>}
                    <div className={`agent-message-body ${m.status}`}>
                      {(m.role === 'assistant' && (m.status === 'failed' || m.status === 'stopped')
                        ? localizeServerText(m.content, locale)
                        : m.content) || (m.status === 'pending' ? pendingStageText(m) : '')}
                    </div>
                    {m.role === 'assistant' && m.status !== 'pending' && meta && (
                      <details className={`agent-context-details status-${meta.status}`}>
                        <summary>
                          <span className="agent-context-icon" aria-hidden="true">
                            ◈
                          </span>
                          <span>{tr('本次提供给模型的参考内容', 'Context Provided to Model')}</span>
                          <span className="agent-context-badge">{contextSummaryLabel(meta)}</span>
                          <svg className="agent-run-chevron" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                            <path
                              d="m4 6 4 4 4-4"
                              stroke="currentColor"
                              strokeWidth="1.6"
                              strokeLinecap="round"
                              strokeLinejoin="round"
                            />
                          </svg>
                        </summary>
                        <div className="agent-context-body">
                          {meta.error_message && <p className="agent-context-note warn">{meta.error_message}</p>}
                          {meta.status === 'disabled' && (
                            <p className="agent-context-note">{tr('本轮未启用项目记忆，模型仅基于对话内容回答。', 'Project memory was disabled for this turn; answered from chat context only.')}</p>
                          )}
                          {meta.status === 'empty' && (
                            <p className="agent-context-note">
                              {tr('在当前项目及子项目空间中未命中相关正式记忆或 Knowledge。', 'No matching canonical memories or Knowledge found in this project subtree.')}
                            </p>
                          )}
                          {memorySources.length > 0 && (
                            <div className="agent-context-group">
                              <div className="agent-context-group-title">{tr(`正式记忆（${memorySources.length}）`, `Canonical Memories (${memorySources.length})`)}</div>
                              {memorySources.map((src) => (
                                <div
                                  className={`agent-context-item ${src.available === false ? 'unavailable' : ''}`}
                                  key={`mem-${src.id}`}
                                >
                                  <div className="agent-context-item-head">
                                    <strong>{src.title}</strong>
                                    <span className="agent-context-project">{localizeProjectLabel(src.project_name, locale)}</span>
                                    {src.available === false && (
                                      <span className="agent-context-unavailable">{tr('来源已变更或不可用', 'Source changed or unavailable')}</span>
                                    )}
                                  </div>
                                  <p>{src.snippet}</p>
                                </div>
                              ))}
                            </div>
                          )}
                          {knowledgeSources.length > 0 && (
                            <div className="agent-context-group">
                              <div className="agent-context-group-title">
                                {tr(`Knowledge 文档（${knowledgeSources.length}）`, `Knowledge Docs (${knowledgeSources.length})`)}
                              </div>
                              {knowledgeSources.map((src) => (
                                <div
                                  className={`agent-context-item ${src.available === false ? 'unavailable' : ''}`}
                                  key={`kn-${src.id}`}
                                >
                                  <div className="agent-context-item-head">
                                    <strong>{src.title}</strong>
                                    <span className="agent-context-project">{localizeProjectLabel(src.project_name, locale)}</span>
                                    {src.available === false && (
                                      <span className="agent-context-unavailable">{tr('来源已变更或不可用', 'Source changed or unavailable')}</span>
                                    )}
                                  </div>
                                  <p>{src.snippet}</p>
                                </div>
                              ))}
                            </div>
                          )}
                          {meta.trimmed && (
                            <p className="agent-context-footnote">{tr('部分低优先级参考片段已按模型上下文预算裁剪。', 'Lower-priority reference snippets were trimmed to fit the context budget.')}</p>
                          )}
                        </div>
                      </details>
                    )}
                    {!!m.events?.some((event) => event.type !== 'model_output') && (
                      <details className="agent-run-details">
                        <summary>
                          <span className="agent-run-icon" aria-hidden="true">
                            ⌁
                          </span>
                          <span>{tr('运行详情', 'Run Details')}</span>
                          <svg className="agent-run-chevron" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                            <path
                              d="m4 6 4 4 4-4"
                              stroke="currentColor"
                              strokeWidth="1.6"
                              strokeLinecap="round"
                              strokeLinejoin="round"
                            />
                          </svg>
                        </summary>
                        <div className="agent-run-events">
                          {m.events
                            .filter((event) => event.type !== 'model_output')
                            .map((event, i) => (
                              <div className="agent-run-event" key={i}>
                                <span className="agent-run-dot" aria-hidden="true" />
                                <span className="agent-run-label">{eventLabels[event.type] ?? event.type}</span>
                                <span className="agent-run-value">{event.content}</span>
                              </div>
                            ))}
                        </div>
                      </details>
                    )}
                    {m.status === 'failed' && m.context_status !== 'failed' && (
                      <button
                        className="agent-retry"
                        onClick={() =>
                          setText(
                            detail.messages
                              .slice(0, index)
                              .reverse()
                              .find((item) => item.role === 'user')?.content ?? '',
                          )
                        }
                      >
                        {tr('重新编辑并发送', 'Edit & Resend')}
                      </button>
                    )}
                  </article>
                );
              })
            )}
          </div>
          {showRagNotice && (
            <div className="agent-rag-banner" role="note">
              <div className="agent-rag-banner-text">
                {tr(
                  <>
                    <strong>项目记忆已默认开启：</strong>
                    对话时会自动检索当前项目及其子项目下<strong>已确认的正式记忆</strong>与{' '}
                    <strong>Knowledge 文档</strong>作为参考，不会读取未审核候选、其他无关项目或 Web
                    归档；可随时点击下方开关关闭。
                  </>,
                  <>
                    <strong>Project Memory is enabled by default:</strong> Chats automatically retrieve{' '}
                    <strong>confirmed canonical memories</strong> and <strong>Knowledge docs</strong> from the
                    current project subtree—excluding unreviewed candidates, unrelated projects, and Web
                    archives. Toggle off anytime below.
                  </>,
                )}
              </div>
              <button type="button" className="agent-rag-banner-close" onClick={dismissRagNotice}>
                {tr('我知道了', 'Got it')}
              </button>
            </div>
          )}
          {retrievalAlert && (
            <div className="agent-rag-alert" role="alert">
              <span>{retrievalAlert}</span>
            </div>
          )}
          <div className="agent-composer">
            {attachments.length > 0 && (
              <div className="agent-attachment-chips">
                {attachments.map((att) => {
                  const isImage = att.kind === 'image' || Boolean(att.image_data_url);
                  return (
                    <span key={att.attachment_id} className="agent-attachment-chip">
                      {isImage && att.image_data_url && (
                        <img
                          className="agent-attachment-thumb"
                          src={att.image_data_url}
                          alt={att.filename}
                        />
                      )}
                      <span>
                        {!isImage && '📎 '}
                        {att.filename} (
                        {isImage
                          ? att.width && att.height
                            ? `${att.width}×${att.height}`
                            : tr('图片', 'image')
                          : tr(`${att.char_count} 字${att.truncated ? '，已截断' : ''}`, `${att.char_count} chars${att.truncated ? ', truncated' : ''}`)}
                        )
                      </span>
                      <button
                        type="button"
                        aria-label={tr(`移除附件 ${att.filename}`, `Remove attachment ${att.filename}`)}
                        onClick={() =>
                          setAttachments((prev) => prev.filter((item) => item.attachment_id !== att.attachment_id))
                        }
                      >
                        ×
                      </button>
                    </span>
                  );
                })}
              </div>
            )}
            <textarea
              ref={textAreaRef}
              rows={2}
              aria-label={tr('输入消息', 'Message input')}
              placeholder={tr('输入消息…（Enter 发送，Shift + Enter 换行，支持粘贴图片）', 'Type a message… (Enter to send, Shift + Enter for newline, paste image supported)')}
              value={text}
              disabled={busy}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={key}
              onPaste={(e) => {
                const items = Array.from(e.clipboardData?.items ?? []);
                const imgItem = items.find((it) => it.type.startsWith('image/'));
                const file = imgItem?.getAsFile();
                if (file) {
                  e.preventDefault();
                  void handleFileSelect(file);
                }
              }}
            />
            <div className="agent-composer-actions">
              <ChatSelect
                label={tr('选择模型', 'Select model')}
                icon="✦"
                placeholder={tr('请选择', 'Select')}
                emptyLabel={tr('暂无选项', 'No options')}
                value={model}
                disabled={busy}
                options={models.map((m) => ({ value: m.id, label: modelLabels[m.id] ?? m.name }))}
                onChange={(value) => {
                  setModel(value);
                  if (detail) saveSelection(detail.id, { model: value, agent });
                }}
              />
              <ChatSelect
                label={tr('选择 Agent', 'Select Agent')}
                icon="◇"
                placeholder={tr('请选择', 'Select')}
                emptyLabel={tr('暂无选项', 'No options')}
                value={agent}
                disabled={busy}
                options={[
                  { value: 'default', label: 'Default Agent' },
                  { value: 'openhands', label: 'OpenHands' },
                  { value: 'swe', label: 'SWE' },
                  { value: 'agentlab', label: 'AgentLab' },
                ]}
                onChange={(value) => {
                  setAgent(value);
                  if (detail) saveSelection(detail.id, { model, agent: value });
                }}
              />
              <div className="agent-rag-toggle-group">
                <button
                  type="button"
                  role="switch"
                  aria-checked={useProjectContext}
                  className={`agent-rag-switch ${useProjectContext ? 'is-on' : 'is-off'}`}
                  disabled={busy}
                  onClick={toggleProjectContext}
                  title={useProjectContext ? tr('已开启：检索当前项目及子项目记忆与 Knowledge', 'Enabled: Retrieve memories & Knowledge in current project subtree') : tr('已关闭：仅使用普通对话', 'Disabled: Standard chat without project memory')}
                >
                  <span className="agent-rag-switch-track" aria-hidden="true">
                    <span className="agent-rag-switch-thumb" />
                  </span>
                  <span className="agent-rag-switch-label">{tr('使用项目记忆', 'Use Project Memory')}</span>
                </button>
                <button
                  type="button"
                  className="agent-rag-help"
                  aria-label={tr('查看项目记忆说明', 'About Project Memory')}
                  title={tr('查看项目记忆说明', 'About Project Memory')}
                  onClick={() => setShowRagNotice((v) => !v)}
                >
                  ?
                </button>
              </div>
              <input
                ref={fileInputRef}
                type="file"
                hidden
                accept=".png,.jpg,.jpeg,.webp,.gif,image/png,image/jpeg,image/webp,image/gif,.txt,.md,.markdown,.json,.csv,.tsv,.yaml,.yml,.toml,.xml,.log,.html,.htm,.docx,.pdf,.py,.ts,.tsx,.js,.jsx,.java,.go,.rs,.c,.cpp,.sql,.sh,.css"
                onChange={(e) => void handleFileSelect(e.target.files?.[0])}
              />
              <button
                type="button"
                className="agent-attachment"
                title={uploadingFile ? tr('正在解析附件…', 'Parsing attachment…') : tr('上传图片或文档（支持 png / jpg / webp / gif / txt / md / docx / pdf / 代码文件）', 'Attach image or file (png / jpg / webp / gif / txt / md / docx / pdf / code)')}
                aria-label={tr('上传附件', 'Upload attachment')}
                disabled={busy || uploadingFile}
                onClick={() => fileInputRef.current?.click()}
              >
                <svg
                  width="17"
                  height="17"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.8"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  aria-hidden="true"
                >
                  <path d="M21 11.5 12 20.4a5.5 5.5 0 0 1-7.8-7.8l9.2-9.2a3.7 3.7 0 0 1 5.2 5.2l-9.2 9.2a1.9 1.9 0 0 1-2.7-2.7l8.5-8.5" />
                </svg>
              </button>
              <button
                className="agent-send"
                aria-label={tr('发送消息', 'Send message')}
                disabled={busy || pending || !text.trim() || !current}
                title={pending ? tr('当前会话正在生成，可切换到其他会话', 'Current session is generating; switch to another session if needed') : tr('发送消息', 'Send message')}
                onClick={() => void send()}
              >
                ➤
              </button>
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}
