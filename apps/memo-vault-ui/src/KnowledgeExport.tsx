import { useEffect, useState } from 'react';
import type { ProjectSpace } from './api';
import { localizeProjectLabel, pickLocale, useI18n } from './i18n';
import { ownerFetch } from './ownerSession';

interface DocumentRow {
  doc_id: string; title: string; category_id: string; topic_count: number;
  source_name: string | null; source_type: string | null; created_at: string;
  original_available: boolean; original_bytes: number;
  derived_bytes?: number;
  import_status?: string; review_status?: string;
  project_id?: string; project_full_path?: string;
}
interface DocumentPage { documents: DocumentRow[]; total: number; page: number; page_size: number }
interface Envelope<T> { data: T }

async function jsonData<T>(url: string): Promise<T> {
  const response = await ownerFetch(url);
  if (!response.ok) throw new Error(pickLocale(`Knowledge 请求失败：HTTP ${response.status}`, `Knowledge request failed: HTTP ${response.status}`));
  return (await response.json() as Envelope<T>).data;
}
async function saveDownload(response: Response, fallback: string) {
  if (!response.ok) throw new Error(pickLocale(`下载失败：HTTP ${response.status}`, `Download failed: HTTP ${response.status}`));
  const blob = await response.blob();
  const match = response.headers.get('content-disposition')?.match(/filename\*?=(?:UTF-8''|\")?([^\";]+)/i);
  const filename = match ? decodeURIComponent(match[1].replace(/\"$/, '')) : fallback;
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob); link.download = filename;
  link.click(); window.setTimeout(() => URL.revokeObjectURL(link.href), 60_000);
}

export default function KnowledgeExport({ projects }: { projects: ProjectSpace[] }) {
  const { dateLocale, locale, tr } = useI18n();
  const [projectId, setProjectId] = useState('personal');
  const [category, setCategory] = useState('');
  const [titleInput, setTitleInput] = useState('');
  const [titleQuery, setTitleQuery] = useState('');
  const [sourceType, setSourceType] = useState('');
  const [fileType, setFileType] = useState('');
  const [createdFrom, setCreatedFrom] = useState('');
  const [createdTo, setCreatedTo] = useState('');
  const [page, setPage] = useState(1);
  const [result, setResult] = useState<DocumentPage | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [includeDerived, setIncludeDerived] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (projects.length && !projects.some(item => item.project_id === projectId)) setProjectId(projects[0].project_id);
  }, [projects, projectId]);
  useEffect(() => {
    if (!projectId || !projects.some(item => item.project_id === projectId)) return;
    const controller = new AbortController();
    const params = new URLSearchParams({ project_id: projectId, page: String(page), page_size: '20' });
    if (category) params.set('category_id', category);
    if (titleQuery) params.set('title_query', titleQuery);
    if (sourceType) params.set('source_type', sourceType);
    if (fileType) params.set('file_type', fileType);
    if (createdFrom) params.set('created_from', createdFrom);
    if (createdTo) params.set('created_to', createdTo);
    setError(null); setResult(null);
    void jsonData<DocumentPage>(`/api/v1/knowledge-export/documents?${params}`).then(data => {
      if (!controller.signal.aborted) setResult(data);
    }).catch(reason => { if (!controller.signal.aborted) setError(String(reason)); });
    return () => controller.abort();
  }, [projectId, category, titleQuery, sourceType, fileType, createdFrom, createdTo, page, projects]);

  async function download(path: string, filename: string, body?: object) {
    if (busy) return;
    setBusy(true); setError(null);
    try {
      const response = await ownerFetch(path, body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : undefined);
      await saveDownload(response, filename);
    } catch (reason) { setError(String(reason)); }
    finally { setBusy(false); }
  }
  async function prepareArchive() {
    if (busy) return;
    setBusy(true); setError(null);
    try {
      const response = await ownerFetch('/api/v1/knowledge-export/zip/start', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ project_id: projectId, doc_ids: selected, include_derived: includeDerived }),
      });
      if (!response.ok) throw new Error(tr(`无法启动 ZIP 导出：HTTP ${response.status}`, `Failed to start ZIP export: HTTP ${response.status}`));
      const job = (await response.json() as Envelope<{ job_id: string }>).data;
      for (;;) {
        await new Promise<void>(resolve => setTimeout(resolve, 3000));
        const status = await jsonData<{ status: string; error_message?: string | null }>(`/api/v1/knowledge-export/zip/jobs/${job.job_id}`);
        if (status.status === 'completed') {
          await saveDownload(await ownerFetch(`/api/v1/knowledge-export/zip/jobs/${job.job_id}/download`), 'knowledge-export.zip');
          break;
        }
        if (status.status === 'failed') throw new Error(status.error_message || tr('ZIP 准备失败。', 'ZIP preparation failed.'));
        if (!['queued', 'running'].includes(status.status)) throw new Error(tr(`未知 ZIP 导出状态：${status.status}`, `Unknown ZIP export status: ${status.status}`));
      }
    } catch (reason) { setError(String(reason)); }
    finally { setBusy(false); }
  }
  const chosen = result?.documents.filter(item => selected.includes(item.doc_id)) ?? [];
  const missing = chosen.filter(item => !item.original_available).length;
  const size = chosen.reduce((total, item) => total + item.original_bytes + (includeDerived ? item.derived_bytes ?? 0 : 0), 0);
  function changeProject(value: string) { setProjectId(value); setSelected([]); setPage(1); }
  function changeFilter(setter: (value: string) => void, value: string) { setter(value); setSelected([]); setPage(1); }

  return <section className="knowledge-export">
    <div className="card-heading"><div><h2>{tr('Knowledge 文档', 'Knowledge Documents')}</h2><p className="subtle">{tr('按项目空间（含子项目）选择已进入 Knowledge 的原始文件。Vault 中仅归档的文件不会混入下载。', 'Select original files delivered to Knowledge by project space (including subprojects). Vault-only archived files are excluded.')}</p></div></div>
    <div className="knowledge-filters">
      <label>{tr('项目空间', 'Project Space')}<select value={projectId} onChange={event => changeProject(event.target.value)}>{projects.map(item => <option key={item.project_id} value={item.project_id}>{localizeProjectLabel(item.full_path, locale)}</option>)}</select></label>
      <label>{tr('分类', 'Category')}<input value={category} onChange={event => changeFilter(setCategory, event.target.value)} placeholder={tr('全部分类', 'All categories')} /></label>
      <label>{tr('来源', 'Source')}<input value={sourceType} onChange={event => changeFilter(setSourceType, event.target.value)} placeholder={tr('例如 claude', 'e.g. claude')} /></label>
      <label>{tr('文件类型', 'File Type')}<input value={fileType} onChange={event => changeFilter(setFileType, event.target.value)} placeholder={tr('例如 pdf', 'e.g. pdf')} /></label>
      <label>{tr('创建日期起', 'Created From')}<input type="date" value={createdFrom} onChange={event => changeFilter(setCreatedFrom, event.target.value)} /></label>
      <label>{tr('创建日期止', 'Created To')}<input type="date" value={createdTo} onChange={event => changeFilter(setCreatedTo, event.target.value)} /></label>
      <label>{tr('标题搜索', 'Title Search')}<div className="knowledge-search"><input value={titleInput} onChange={event => setTitleInput(event.target.value)} onKeyDown={event => { if (event.key === 'Enter') changeFilter(setTitleQuery, titleInput.trim()); }} placeholder={tr('输入关键词', 'Enter keywords')} /><button className="secondary-button" onClick={() => changeFilter(setTitleQuery, titleInput.trim())}>{tr('搜索', 'Search')}</button></div></label>
    </div>
    {error && <p className="notice error" role="alert">{error}</p>}
    {!result && !error && <p>{tr('正在读取项目文档…', 'Loading project documents…')}</p>}
    {result && <><p className="subtle">{tr(`共 ${result.total} 篇 · 第 ${page} 页`, `${result.total} documents · Page ${page}`)}</p>
      <div className="knowledge-document-list">{result.documents.map(item => <article className="knowledge-document-row" key={item.doc_id}>
        <label><input type="checkbox" disabled={!item.original_available} checked={selected.includes(item.doc_id)} onChange={event => setSelected(event.target.checked ? [...selected, item.doc_id] : selected.filter(id => id !== item.doc_id))} /><span><strong>{item.title}</strong><small>{item.project_full_path ? `${localizeProjectLabel(item.project_full_path, locale)} · ` : ''}{item.source_name || tr('无原文件名', 'No original filename')} · {item.category_id} · {tr(`${item.topic_count} 个 Topic`, `${item.topic_count} topics`)} · {item.source_type || tr('未知来源', 'Unknown source')} · {new Date(item.created_at).toLocaleDateString(dateLocale)}</small><small>{tr('入库：', 'Ingest: ')}{item.import_status === 'delivered' ? tr('Vault 已投递', 'Delivered by Vault') : tr('Knowledge 现有文档', 'Existing Knowledge Doc')} · {tr('审核：', 'Review: ')}{item.review_status === 'knowledge' ? tr('已批准', 'Approved') : tr('非 Vault 导入', 'External Import')}</small></span></label>
        <span>{item.original_available ? `${(item.original_bytes / 1024).toFixed(1)} KB` : tr('原件缺失', 'Original missing')}</span>
        <button className="secondary-button" disabled={!item.original_available || busy} onClick={() => void download(`/api/v1/knowledge-export/documents/${item.doc_id}/original?project_id=${encodeURIComponent(item.project_id || projectId)}`, item.source_name || `${item.doc_id}.bin`)}>{tr('下载原件', 'Download Original')}</button>
      </article>)}</div>
      {!result.documents.length && <p className="subtle">{tr('此范围暂无 Knowledge 文档。', 'No Knowledge documents in this scope.')}</p>}
      <div className="actions"><button className="secondary-button" disabled={page <= 1} onClick={() => { setSelected([]); setPage(page - 1); }}>{tr('上一页', 'Previous')}</button><button className="secondary-button" disabled={page * result.page_size >= result.total} onClick={() => { setSelected([]); setPage(page + 1); }}>{tr('下一页', 'Next')}</button></div>
    </>}
    <div className="knowledge-export-summary"><h3>{tr('ZIP 导出预览', 'ZIP Export Preview')}</h3><p>{tr(`${chosen.length} 篇原件 · 文件约 ${(size / 1024 / 1024).toFixed(2)} MB · ${missing} 篇缺失 · 包含 manifest.json${includeDerived ? '、摘要和 Topic Markdown' : ''}`, `${chosen.length} originals · ~${(size / 1024 / 1024).toFixed(2)} MB · ${missing} missing · Includes manifest.json${includeDerived ? ', summaries & Topic Markdown' : ''}`)}</p>
      <label><input type="checkbox" checked={includeDerived} onChange={event => setIncludeDerived(event.target.checked)} /> {tr('附带 EverOS 生成的摘要与 Topic Markdown', 'Include EverOS-generated summaries & Topic Markdown')}</label>
      <p className="subtle">{tr('一次最多 100 篇、512 MiB。此处仅选择当前页中的文档。', 'Up to 100 documents / 512 MiB per export. Selection applies to the current page.')}</p>
      <button className="primary-button" disabled={busy || !chosen.length || missing > 0} onClick={() => void prepareArchive()}>{busy ? tr('后台准备中…', 'Preparing in background…') : tr('下载所选 ZIP', 'Download Selected ZIP')}</button>
    </div>
  </section>;
}
