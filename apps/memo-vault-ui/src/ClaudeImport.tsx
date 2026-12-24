import { useEffect, useState } from 'react';
import {
  claudeRequest, commitImport, extractImport, getImportStatus, type ClaudeContent, type ClaudeJob,
  type ImportBatch, type ImportPreview, type ProjectSpace,
} from './api';
import { localizeProjectLabel, useI18n } from './i18n';
import { useKnowledgeDeliveryPolling } from './useKnowledgeDeliveryPolling';

const activeStates = new Set(['queued', 'downloading', 'decoding', 'validating']);

function fileSize(bytes: number): string {
  if (bytes === 0) return '—';
  return bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : bytes >= 1024 ? `${Math.round(bytes / 1024)} KB` : `${bytes} B`;
}

export default function ClaudeImport({ projects, projectId: project, onProjectChange: setProject, onCreateProject, onBack, onReview, step, onStepChange }: {
  projects: ProjectSpace[]; projectId: string; onProjectChange: (projectId: string) => void; onCreateProject: () => void; onBack: () => void; onReview: () => void;
  step: number; onStepChange: (step: number) => void;
}) {
  const { dateLocale, locale, tr } = useI18n();
  const [jobs, setJobs] = useState<ClaudeJob[]>([]);
  const [job, setJob] = useState<ClaudeJob | null>(null);
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [batch, setBatch] = useState<Pick<ImportBatch, 'batch_id' | 'project_id'> | null>(null);
  const [content, setContent] = useState<ClaudeContent | null>(null);
  const [extractionStatus, setExtractionStatus] = useState<string>('not_started');
  const [edits, setEdits] = useState<Record<string, string>>({});
  const [documentText, setDocumentText] = useState<Record<string, { text: string; nextOffset: number; hasMore: boolean }>>({});
  const [merge, setMerge] = useState(false);
  const [busy, setBusy] = useState(false);
  const [reviewingAssertionId, setReviewingAssertionId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [mode, setMode] = useState<'local' | 'manifest'>('local');
  const [localFiles, setLocalFiles] = useState<File[]>([]);
  const [localManifestFile, setLocalManifestFile] = useState<File | null>(null);
  const [manifestFile, setManifestFile] = useState<File | null>(null);
  const [dragging, setDragging] = useState(false);
  const [showAllJobs, setShowAllJobs] = useState(false);
  const jobPath = job ? `import-jobs/${job.id}` : '';
  const batchPath = batch ? `imports/${batch.batch_id}` : '';
  useKnowledgeDeliveryPolling(batch?.batch_id, content, setContent, setError);

  const stageNames: Record<string, string> = {
    queued: tr('排队中', 'Queued'),
    downloading: tr('准备导出文件', 'Preparing Files'),
    decoding: tr('解析 Claude 数据', 'Decoding Claude Data'),
    validating: tr('校验 UMIF 包', 'Validating UMIF'),
    ready_for_preview: tr('待预览', 'Ready for Preview'),
    committed: tr('已归档', 'Archived'),
    failed: tr('需要处理', 'Action Needed'),
    cancelled: tr('已取消', 'Cancelled'),
  };

  function jobTitle(item: ClaudeJob): string {
    if (item.input_kind === 'local_bundle' || item.filename === 'local-bundle.json') {
      const count = item.part_count ?? Object.keys(item.progress).filter(key => key !== 'report').length;
      return tr(`本地 ZIP 合集 · ${count} 个文件`, `Local ZIP Bundle · ${count} files`);
    }
    if (item.input_kind === 'manifest' || item.filename === 'manifest.json') return 'Claude Manifest';
    return item.filename;
  }

  function jobTime(value?: string): string {
    if (!value) return '';
    const time = new Date(value.includes('T') ? value : `${value.replace(' ', 'T')}Z`);
    return Number.isNaN(time.getTime()) ? value : time.toLocaleString(dateLocale);
  }

  function eventTime(value: number | null): string {
    return value === null ? tr('未提供', 'N/A') : new Date(value).toLocaleString(dateLocale);
  }

  function documentStatus(status: string): string {
    if (status === 'delivered') return tr('已进入 Knowledge', 'Delivered to Knowledge');
    if (status === 'approved') return tr('已批准，待投递', 'Approved, Pending Delivery');
    if (status === 'delivery_queued') return tr('后台排队中', 'Queued in Background');
    if (status === 'delivery_reconciling') return tr('后台核对中', 'Reconciling');
    if (status === 'delivery_running' || status === 'submitting') return tr('投递中', 'Delivering');
    if (status === 'delivery_unknown') return tr('待核对投递结果', 'Delivery Status Pending');
    if (status === 'delivery_rejected') return tr('上次投递失败，可重试', 'Last Delivery Failed (Retryable)');
    return tr('保留在 Vault', 'Archived in Vault');
  }

  useEffect(() => { void claudeRequest<ClaudeJob[]>('import-jobs').then(setJobs).catch(e => setError(String(e))); }, []);
  useEffect(() => {
    if (!job || !activeStates.has(job.status)) return;
    let disposed = false;
    const timer = window.setInterval(() => {
      void claudeRequest<ClaudeJob>(`import-jobs/${job.id}`).then(value => { if (!disposed) setJob(value); })
        .catch(e => { if (!disposed) setError(String(e)); });
    }, 1000);
    return () => { disposed = true; window.clearInterval(timer); };
  }, [job?.id, job?.status]);

  useEffect(() => {
    if (job?.status === 'committed' && job.batch_id) {
      setBatch({ batch_id: job.batch_id, project_id: job.project_id });
      void claudeRequest<ClaudeContent>(`imports/${job.batch_id}/claude-content`).then(setContent).catch(e => setError(String(e)));
      void getImportStatus(job.batch_id).then(value => setExtractionStatus(value.extraction_status)).catch(e => setError(String(e)));
    }
  }, [job?.id, job?.status]);
  useEffect(() => {
    if (job?.status === 'ready_for_preview') onStepChange(2);
    if (job?.status === 'committed' && job.batch_id) onStepChange(3);
  }, [job?.id, job?.status, job?.batch_id]);

  async function action(work: () => Promise<void>) {
    if (busy) return;
    setBusy(true); setError(null); setNotice(null);
    try { await work(); } catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  }
  function addLocalFiles(files: FileList | File[]) {
    const incoming = Array.from(files);
    const invalid = incoming.find(file => !file.name.toLowerCase().endsWith('.zip'));
    if (invalid) { setError(tr(`请选择 ZIP 文件：${invalid.name}`, `Please choose a ZIP file: ${invalid.name}`)); return; }
    const merged = [...localFiles];
    for (const file of incoming) {
      if (merged.some(item => item.name.toLowerCase() === file.name.toLowerCase())) {
        setError(tr(`文件名重复：${file.name}。同一份导出中的 ZIP 文件名必须唯一。`, `Duplicate filename: ${file.name}. ZIP filenames in a bundle must be unique.`));
        return;
      }
      merged.push(file);
    }
    setError(null); setLocalFiles(merged);
  }
  async function uploadPart(file: File) {
    const form = new FormData(); form.append('file', file);
    setJob(await claudeRequest<ClaudeJob>(`${jobPath}/parts`, 'POST', form));
  }
  async function startImport() {
    setExtractionStatus('not_started');
    const form = new FormData(); form.append('project_id', project);
    if (mode === 'local') {
      if (!localFiles.length) return;
      localFiles.forEach(file => form.append('files', file, file.name));
      if (localManifestFile) form.append('manifest', localManifestFile, localManifestFile.name);
      setJob(await claudeRequest<ClaudeJob>('import-jobs/local', 'POST', form));
    } else {
      if (!manifestFile) return;
      form.append('file', manifestFile, manifestFile.name);
      setJob(await claudeRequest<ClaudeJob>('import-jobs', 'POST', form));
    }
    setLocalFiles([]); setLocalManifestFile(null); setManifestFile(null);
  }
  async function refreshContent() { setContent(await claudeRequest<ClaudeContent>(`${batchPath}/claude-content`)); }
  async function loadDocumentText(recordId: string, offset: number) {
    const result = await claudeRequest<{ text: string; next_offset: number; has_more: boolean }>(
      `${batchPath}/documents/${recordId}/text?offset=${offset}&limit=4000`
    );
    setDocumentText(previous => ({ ...previous, [recordId]: {
      text: offset === 0 ? result.text : (previous[recordId]?.text ?? '') + result.text,
      nextOffset: result.next_offset, hasMore: result.has_more,
    } }));
  }

  return <div className="import-card claude-page">
    <div className="card-heading"><div><h2>{step === 1 ? tr('上传与检查', 'Upload & Inspect') : step === 2 ? tr('解析预览', 'Parse Preview') : step === 3 ? tr('抽取与审核', 'Extract & Review') : tr('完成', 'Done')}</h2>
      <p className="subtle">{tr('Claude 导出', 'Claude Export')} · {step === 1 ? tr('同一次导出的多个 ZIP 将合并为一个导入任务', 'Multiple ZIPs from the same export are merged into one import job') : tr(`目标项目 ${job?.project_id ?? batch?.project_id ?? project}`, `Target project: ${job?.project_id ?? batch?.project_id ?? project}`)}</p></div></div>
    <div className="claude-workspace">
    <section className="claude-primary">
    {step === 1 && !job && <>
      <div className="claude-section-heading"><h3>{tr('选择导入方式', 'Choose Import Method')}</h3><span className="claude-recommended">{tr('推荐 · 本地 ZIP', 'Recommended · Local ZIPs')}</span></div>
      <div className="claude-mode-switch" role="group" aria-label={tr('导入方式', 'Import method')}>
        <button type="button" aria-pressed={mode === 'local'} className={mode === 'local' ? 'selected' : ''} onClick={() => setMode('local')}><strong>{tr('上传多个 ZIP', 'Upload Multiple ZIPs')}</strong><small>{tr('无需 Claude 下载链接', 'No Claude download URLs needed')}</small></button>
        <button type="button" aria-pressed={mode === 'manifest'} className={mode === 'manifest' ? 'selected' : ''} onClick={() => setMode('manifest')}><strong>{tr('上传 Manifest', 'Upload Manifest')}</strong><small>{tr('由服务端按链接下载', 'Server downloads via URLs')}</small></button>
      </div>
      <div className="claude-project-picker"><label htmlFor="claude-project-space">{tr('目标项目空间', 'Target Project Space')}</label><div className="project-picker"><select id="claude-project-space" disabled={busy} value={project} onChange={e => setProject(e.target.value)}>
        {!project && <option value="">{tr('请选择项目空间', 'Select a project space')}</option>}{projects.map(p => <option key={p.project_id} value={p.project_id}>{localizeProjectLabel(p.full_path, locale)}</option>)}
      </select><button type="button" className="secondary-button" disabled={busy} onClick={onCreateProject}>{tr('新建项目', 'New Project')}</button></div><small>{tr('本次所有 ZIP 将进入同一个目标项目与导入批次。', 'All ZIPs in this job are archived into the same project and import batch.')}</small></div>
      {mode === 'local' ? <>
        <div className={`claude-dropzone ${dragging ? 'dragging' : ''}`} onDragOver={e => { e.preventDefault(); setDragging(true); }} onDragLeave={e => { e.preventDefault(); setDragging(false); }} onDrop={e => { e.preventDefault(); setDragging(false); addLocalFiles(e.dataTransfer.files); }}>
          <span className="claude-upload-symbol" aria-hidden="true">↑</span><strong>{tr('拖入同一份导出的全部 ZIP', 'Drop all ZIPs from the same Claude export here')}</strong>
          <p>{tr('也可以一次选择多个文件；文件会先列在下方，确认后才开始上传。', 'Or select multiple files at once; review the list below before uploading.')}</p>
          <label className="secondary-button claude-file-button">{tr('选择 ZIP 文件', 'Select ZIP Files')}<input className="visually-hidden" type="file" accept=".zip" multiple disabled={busy} onChange={e => { if (e.target.files) addLocalFiles(e.target.files); e.target.value = ''; }} /></label>
        </div>
        {localFiles.length > 0 && <div className="claude-selected-files"><div className="claude-file-list-heading"><strong>{tr('待上传文件', 'Queued Files')}</strong><span>{tr(`${localFiles.length} 个 ZIP`, `${localFiles.length} ZIPs`)} · {fileSize(localFiles.reduce((sum, file) => sum + file.size, 0))}</span></div>
          {localFiles.map(file => <div className="claude-selected-row" key={file.name}><span className="claude-zip-icon">ZIP</span><span className="claude-filename">{file.name}</span><small>{fileSize(file.size)}</small><button type="button" aria-label={tr(`移除 ${file.name}`, `Remove ${file.name}`)} onClick={() => setLocalFiles(localFiles.filter(item => item.name !== file.name))}>{tr('移除', 'Remove')}</button></div>)}
        </div>}
        <div className="claude-optional-manifest"><div><strong>{tr('可选：使用 Manifest 核对 ZIP 是否齐全', 'Optional: Verify Completeness with Manifest')}</strong><p>{tr('只比较文件名清单，不会访问 Claude 下载链接。', 'Compares filenames only without contacting Claude download URLs.')}</p></div><label className="secondary-button claude-file-button">{localManifestFile ? localManifestFile.name : tr('选择 JSON', 'Choose JSON')}<input className="visually-hidden" type="file" accept=".json" disabled={busy} onChange={e => { setLocalManifestFile(e.target.files?.[0] ?? null); e.target.value = ''; }} /></label>{localManifestFile && <button className="claude-text-button" onClick={() => setLocalManifestFile(null)}>{tr('移除', 'Remove')}</button>}</div>
        <p className="claude-helper">{tr('请选齐同一次 Claude 导出中的 conversations、projects、memories、metadata 等 ZIP。系统会合并为一个 UMIF 包。', 'Include all ZIP parts (conversations, projects, memories, metadata, etc.) from the same Claude export so they merge into a single UMIF package.')}</p>
      </> : <div className="claude-manifest-panel"><strong>{tr('上传 Claude Manifest JSON', 'Upload Claude Manifest JSON')}</strong><p>{tr('适用于下载链接仍可访问的情况。链接若失效，可在该任务中逐个补交原文件名的 ZIP。', 'Use when download links are still valid. If links expire, you can upload missing ZIP parts manually.')}</p>
        <label className="secondary-button claude-file-button">{manifestFile ? manifestFile.name : tr('选择 Manifest JSON', 'Choose Manifest JSON')}<input className="visually-hidden" type="file" accept=".json" disabled={busy} onChange={e => { setManifestFile(e.target.files?.[0] ?? null); e.target.value = ''; }} /></label>
      </div>}
      <button className="primary-button claude-start-button" disabled={busy || !project || (mode === 'local' ? localFiles.length === 0 : !manifestFile)} onClick={() => void action(startImport)}>{busy ? tr('正在上传…', 'Uploading…') : mode === 'local' ? tr(`上传并检查 ${localFiles.length} 个 ZIP`, `Upload & Inspect ${localFiles.length} ZIP(s)`) : tr('上传并检查 Manifest', 'Upload & Inspect Manifest')}</button>
    </>}
    {job && step <= 2 && <>
      <div className="claude-section-heading"><h3>{jobTitle(job)}</h3><span className={`claude-job-state state-${job.status}`}>{stageNames[job.status] ?? job.status}</span></div>
      <p className="claude-job-meta">{tr('目标项目', 'Target project')} {localizeProjectLabel(projects.find(p => p.project_id === job.project_id)?.full_path ?? tr('未知项目', 'Unknown project'), locale)} · {tr(`${job.part_count ?? 1} 个 ZIP`, `${job.part_count ?? 1} ZIP(s)`)} · {tr('任务', 'Job')} {job.id.slice(0, 8)}{job.manifest_verified ? tr(' · 已按 Manifest 核对齐全', ' · Verified against Manifest') : ''}</p>
      <div className="claude-progress" role="status" aria-label={tr('文件处理进度', 'File progress')}><strong>{tr('文件进度', 'File Progress')}</strong>{Object.entries(job.progress).filter(([name]) => name !== 'report').map(([name, value]) => {
        const part = value as { status?: string; bytes?: number };
        return <div className="claude-progress-row" key={name}><span className="claude-zip-icon">ZIP</span><span className="claude-filename">{name}</span><small>{part.status === 'failed' ? tr('下载失败', 'Failed') : part.status === 'downloaded' || part.status === 'uploaded' ? tr('已保存', 'Saved') : part.status === 'downloading' ? tr('下载中', 'Downloading') : tr('等待处理', 'Pending')}</small><small>{fileSize(part.bytes ?? 0)}</small></div>;
      })}</div>
      {job.error_message && <p className="notice error" role="alert">{job.error_message} ({job.error_code})</p>}
      {activeStates.has(job.status) && <button className="secondary-button" disabled={busy} onClick={() => void action(async () => setJob(await claudeRequest<ClaudeJob>(`${jobPath}/cancel`, 'POST')))}>{tr('取消此任务', 'Cancel Job')}</button>}
      {['failed', 'cancelled'].includes(job.status) && <div className="actions">
        <button className="secondary-button" disabled={busy} onClick={() => void action(async () => setJob(await claudeRequest<ClaudeJob>(`${jobPath}/retry`, 'POST')))}>{tr('使用已保存文件重试', 'Retry with Saved Files')}</button>
        {(job.input_kind === 'manifest' || job.filename === 'manifest.json') && <label className="secondary-button claude-file-button">{tr('补交缺失 ZIP', 'Upload Missing ZIP')}<input className="visually-hidden" type="file" accept=".zip" disabled={busy} onChange={e => {
          const file = e.target.files?.[0]; e.target.value = '';
          if (file) void action(() => uploadPart(file));
        }} /></label>}
      </div>}
      {job.status === 'ready_for_preview' && !batch && step === 2 && <>
        <label className="claude-merge-choice"><input type="checkbox" checked={merge} onChange={e => setMerge(e.target.checked)} /> {tr(`若导出中包含多个 Claude 项目，将它们都映射到 ${localizeProjectLabel(projects.find(p => p.project_id === job.project_id)?.full_path ?? '未知项目', locale)}`, `Map all Claude projects in this export to ${localizeProjectLabel(projects.find(p => p.project_id === job.project_id)?.full_path ?? 'target project', locale)}`)}</label>
        <button className="primary-button" disabled={busy} onClick={() => void action(async () => setPreview(await claudeRequest<ImportPreview>(`${jobPath}/preview`, 'POST', JSON.stringify({ confirm_project_merge: merge }))))}>{tr('生成解析预览', 'Generate Parse Preview')}</button>
      </>}
    </>}
    {preview && !batch && step === 2 && <>
      <div className="claude-section-heading"><h3>{tr('解析结果', 'Parse Summary')}</h3></div>
      <div className="stats-grid claude-preview-stats"><div><strong>{preview.conversation_count}</strong><span>{tr('会话', 'Conversations')}</span></div><div><strong>{preview.message_count}</strong><span>{tr('消息', 'Messages')}</span></div><div><strong>{preview.tool_call_count}</strong><span>{tr('工具调用', 'Tool Calls')}</span></div><div><strong>{preview.tool_result_count}</strong><span>{tr('工具结果', 'Tool Results')}</span></div><div><strong>{preview.umif_record_count}</strong><span>{tr('UMIF 记录', 'UMIF Records')}</span></div><div><strong>{preview.duplicate_message_count}</strong><span>{tr('重复消息', 'Duplicates')}</span></div>
        {Object.entries(((job?.progress.report as { counts?: Record<string, number> } | undefined)?.counts) ?? {}).filter(([name]) => ['assets', 'documents', 'assertions'].includes(name)).map(([name, count]) => <div key={name}><strong>{count}</strong><span>{name === 'assets' ? tr('附件', 'Assets') : name === 'documents' ? tr('文档', 'Documents') : tr('平台记忆', 'Platform Memories')}</span></div>)}
      </div>
      {preview.warnings.map(w => <p className="notice warning" key={w}>{w}</p>)}
      {Object.entries(preview.skipped_event_counts).map(([kind, count]) => <p className="claude-helper" key={kind}>{tr('未转换：', 'Skipped: ')}{kind} · {count}</p>)}
      <h3>{tr('消息预览', 'Message Preview')} <span className="subtle">{tr('最多展示前 20 条', 'Showing up to first 20')}</span></h3>
      <div className="table-wrap"><table><thead><tr><th>{tr('角色', 'Role')}</th><th>{tr('时间', 'Time')}</th><th>{tr('内容', 'Content')}</th></tr></thead><tbody>{preview.messages.map(m => <tr key={`${m.conversation_id}:${m.ordinal}`}><td><span className="role-tag">{m.role}</span></td><td>{eventTime(m.timestamp_ms)}</td><td><textarea className="message-content" readOnly rows={4} value={m.content} aria-label={`${m.role} ${tr('消息内容', 'message content')}`} /></td></tr>)}</tbody></table></div>
      <h3>{tr('工具调用预览', 'Tool Trace Preview')} <span className="subtle">{tr(`共 ${preview.tool_call_count + preview.tool_result_count} 条，最多展示前 20 条；参数和结果已脱敏并截断`, `${preview.tool_call_count + preview.tool_result_count} total, showing up to 20; redacted & truncated`)}</span></h3>
      <p className="subtle">{tr('工具调用与结果独立归档，不进入用户记忆抽取，也不会自动生成 Case / Skill。', 'Tool calls and results are archived separately; they are excluded from user memory extraction.')}</p>
      {preview.tool_events.length ? <div className="table-wrap"><table><thead><tr><th>{tr('事件', 'Event')}</th><th>{tr('工具 / 调用 ID', 'Tool / Call ID')}</th><th>{tr('时间', 'Time')}</th><th>{tr('参数或结果', 'Arguments / Result')}</th></tr></thead><tbody>{preview.tool_events.map(event => <tr key={event.source_event_id}>
        <td>{event.event_type} · #{event.source_event_seq}</td>
        <td>{event.tool_name ?? tr('结果', 'Result')}<br /><code>{event.call_id ?? tr('无调用 ID', 'No Call ID')}</code>{event.is_error && <small className="duplicate-label">{tr('调用失败', 'Error')}</small>}</td>
        <td>{eventTime(event.timestamp_ms)}</td><td><pre className="trace-preview">{JSON.stringify(event.event_type === 'tool/call' ? event.arguments : (event.result_content ?? event.result_text), null, 2)}</pre></td>
      </tr>)}</tbody></table></div> : <p className="subtle">{tr('本次解析没有工具调用。', 'No tool calls in this export.')}</p>}
      {preview.duplicate_batch_id && <div className="notice warning">{tr(`当前项目已有这份文件，批次 ${preview.duplicate_batch_id}。`, `This file is already archived in the current project (Batch ${preview.duplicate_batch_id}).`)} <button type="button" className="secondary-button" disabled={busy} onClick={() => void action(async () => {
        const existing = await getImportStatus(preview.duplicate_batch_id!);
        setBatch({ batch_id: existing.batch_id, project_id: existing.project_id });
        setExtractionStatus(existing.extraction_status);
        setContent(await claudeRequest<ClaudeContent>(`imports/${existing.batch_id}/claude-content`));
        onStepChange(3);
      })}>{tr('查看已有批次', 'Open Existing Batch')}</button></div>}
      <button className="primary-button" disabled={busy || Boolean(preview.duplicate_batch_id) || preview.source_event_conflict_count > 0} onClick={() => void action(async () => {
        const saved = await commitImport(preview.preview_id, job!.project_id);
        setBatch(saved); setJob({ ...job!, status: 'committed', batch_id: saved.batch_id }); onStepChange(3); setContent(await claudeRequest<ClaudeContent>(`imports/${saved.batch_id}/claude-content`));
        setNotice(tr('归档完成。你可以继续抽取对话候选、审核保存的记忆和投递项目文档。', 'Archive saved. You can now extract conversation candidates, review saved memories, and deliver project documents.'));
      })}>{tr('确认归档', 'Confirm Archive')}</button>
    </>}
    {batch && step === 3 && <>
      <div className="notice success">{tr('原文已归档，关闭页面也不会丢失。候选记忆仍需人工审核。', 'Raw files are safely archived. Candidate memories still require human review.')}</div><p className="claude-job-meta">{tr('批次', 'Batch')} {batch.batch_id} · {tr('项目', 'Project')} {localizeProjectLabel(projects.find(p => p.project_id === batch.project_id)?.full_path ?? tr('未知项目', 'Unknown project'), locale)}</p>
      <button className="primary-button" disabled={busy || extractionStatus === 'extracted'} onClick={() => void action(async () => {
        const result = await extractImport(batch.batch_id);
        setExtractionStatus((await getImportStatus(batch.batch_id)).extraction_status);
        setNotice(tr(`对话抽取状态：${result.status}。候选仍需人工审核后才能发布。`, `Extraction status: ${result.status}. Candidates require review before publishing.`));
      })}>{extractionStatus === 'extracted' ? tr('此批次已抽取，请前往候选审核', 'Batch Extracted · Go to Review') : tr('抽取对话候选', 'Extract Conversation Candidates')}</button>
      <h3>{tr('Claude 保存的记忆', 'Claude Saved Memories')}</h3><p className="claude-helper">{tr('这些是 Claude 平台摘要，需要作为来源声明单独审核。', 'These platform summaries from Claude require individual review before entering candidate review.')}</p>
      {content?.assertions.map(r => <article className="claude-content-card" key={r.record_id}><textarea aria-label={tr(`审核 Claude 记忆摘要 ${r.record_id}`, `Review Claude memory summary ${r.record_id}`)} rows={5} value={edits[r.record_id] ?? r.text} onChange={e => setEdits({ ...edits, [r.record_id]: e.target.value })} />
        <small>{tr('审核文本需为 1–4000 字符；原始摘要仍会保留。', '1–4000 characters required; original summary remains preserved.')}</small>
        <small>{tr('来源项目：', 'Source project: ')}{r.source_project_id ?? tr('账号级', 'Account-level')}</small>
        {r.status === 'review_pending' && <div className="notice success" role="status">{tr('已加入候选审核，请前往「候选审核」查看处理结果。', 'Added to Candidate Review. Open the Review page to confirm.')}</div>}
        <button className="primary-button" disabled={busy || r.status === 'review_pending' || !(edits[r.record_id] ?? r.text).trim() || (edits[r.record_id] ?? r.text).length > 4000} onClick={() => void action(async () => {
          setReviewingAssertionId(r.record_id);
          try {
            await claudeRequest(`${batchPath}/assertions/${r.record_id}/review`, 'POST', JSON.stringify({ content: edits[r.record_id] ?? r.text }));
            setContent(current => current ? { ...current, assertions: current.assertions.map(item => item.record_id === r.record_id ? { ...item, status: 'review_pending' } : item) } : current);
            await refreshContent();
          } finally { setReviewingAssertionId(null); }
        })}>{reviewingAssertionId === r.record_id ? tr('正在加入…', 'Adding…') : r.status === 'review_pending' ? tr('已加入候选审核', 'Added to Review') : tr('加入候选审核', 'Add to Candidate Review')}</button></article>)}
      <h3>{tr('项目知识文档', 'Project Knowledge Documents')}</h3>
      <p className="subtle">{tr('原文件已保留在 Vault。按需选择文档进入项目 Knowledge；未操作的文档继续保留在 Vault。', 'Raw files remain archived in Vault. Approve selected documents for Knowledge delivery.')}</p>
      {content?.documents.map(r => <article className="claude-content-card" key={r.record_id}><strong>{r.title}</strong><p>{documentStatus(r.status)}</p>
        <details><summary>{tr('查看文档', 'Inspect Document')}</summary><div className="claude-document-text">{(documentText[r.record_id]?.text ?? r.text) || tr('此文件没有可显示的纯文本，投递后由 Knowledge 解析器处理。', 'No plain text preview available; processed by Knowledge parser upon delivery.')}</div>
          {(documentText[r.record_id]?.hasMore ?? r.text_truncated) && <button className="secondary-button" disabled={busy} onClick={() => void action(() => loadDocumentText(r.record_id, documentText[r.record_id]?.nextOffset ?? 4000))}>{tr('继续加载正文', 'Load More Text')}</button>}</details>
        <button className="primary-button" disabled={busy || ['delivered', 'delivery_queued', 'delivery_running', 'delivery_reconciling'].includes(r.status)} onClick={() => void action(async () => {
          try {
            if (['submitting', 'delivery_unknown'].includes(r.status)) {
              await claudeRequest(`${batchPath}/documents/${r.record_id}/reconcile/start`, 'POST');
              setNotice(tr('正在后台核对投递结果。', 'Reconciling delivery status in background.'));
            } else {
              await claudeRequest(`${batchPath}/documents/${r.record_id}/review`, 'POST', JSON.stringify({ decision: 'knowledge' }));
              await claudeRequest(`${batchPath}/documents/${r.record_id}/deliver/start`, 'POST', JSON.stringify({ confirmed: true }));
              setNotice(tr('Knowledge 投递已在后台启动，关闭页面不会取消任务。', 'Knowledge delivery started in background.'));
            }
          } finally { await refreshContent(); }
        })}>{r.status === 'delivered' ? tr('已进入 Knowledge', 'Delivered to Knowledge') : ['submitting', 'delivery_unknown'].includes(r.status) ? tr('核对投递结果', 'Reconcile Delivery') : tr('批准进入 Knowledge', 'Approve for Knowledge')}</button>
      </article>)}
      <div className="actions right"><button className="primary-button" onClick={() => onStepChange(4)}>{tr('查看完成状态', 'View Completion Summary')}</button></div>
    </>}
    {batch && step === 4 && <><h3>{tr('导入处理状态', 'Import Summary')}</h3><p>{tr(`批次 ${batch.batch_id} 已归档至 ${localizeProjectLabel(projects.find(p => p.project_id === batch.project_id)?.full_path ?? '未知项目', locale)}。候选记忆仍需在「候选审核」中确认。`, `Batch ${batch.batch_id} archived to ${localizeProjectLabel(projects.find(p => p.project_id === batch.project_id)?.full_path ?? 'target project', locale)}. Confirm candidate memories in Review.`)}</p>
      <p>{tr(`项目文档：${content?.documents.filter(item => item.status === 'delivered').length ?? 0} 已进入 Knowledge · ${content?.documents.filter(item => item.status !== 'delivered').length ?? 0} 保留在 Vault，仍可返回选择投递。`, `Project documents: ${content?.documents.filter(item => item.status === 'delivered').length ?? 0} delivered to Knowledge · ${content?.documents.filter(item => item.status !== 'delivered').length ?? 0} archived in Vault.`)}</p>
      <div className="actions"><button className="secondary-button" onClick={() => onStepChange(3)}>{tr('返回抽取与审核', 'Back to Extract & Review')}</button><button className="primary-button" onClick={onReview}>{tr('去审核候选', 'Go to Candidate Review')}</button></div></>}
    </section>
      {step === 1 && !job ? <section className="claude-history"><h3>{tr('恢复已有导入任务', 'Resume Existing Import Jobs')}</h3><p className="subtle">{tr('选择一个任务可继续预览、重试，或查看已归档内容。', 'Select a job to continue previewing, retry, or inspect archived content.')}</p>
        {jobs.length ? <div className="claude-job-list">{(showAllJobs ? jobs : jobs.slice(0, 6)).map(item => <button type="button" className="claude-history-item" key={item.id} onClick={() => { setJob(item); setProject(item.project_id); setPreview(null); setBatch(null); setContent(null); setDocumentText({}); setMerge(false); setError(null); onStepChange(item.status === 'committed' ? 3 : item.status === 'ready_for_preview' ? 2 : 1); }}><span className="claude-history-main"><strong>{jobTitle(item)}</strong><em className={`claude-job-state state-${item.status}`}>{stageNames[item.status] ?? item.status}</em></span><span>{localizeProjectLabel(projects.find(p => p.project_id === item.project_id)?.full_path ?? tr('未知项目', 'Unknown project'), locale)} · {jobTime(item.created_at)} · #{item.id.slice(0, 8)}</span></button>)}</div> : <p className="claude-empty-history">{tr('尚无导入任务', 'No import jobs yet')}</p>}
        {jobs.length > 6 && <button className="claude-text-button" onClick={() => setShowAllJobs(!showAllJobs)}>{showAllJobs ? tr('收起任务', 'Show Less') : tr(`查看全部 ${jobs.length} 个任务`, `View All ${jobs.length} Jobs`)}</button>}
      </section> : null}
    </div>
    {notice && <p className="notice success" role="status">{notice}</p>}
    {error && <p className="notice error" role="alert">{error}</p>}
    <div className="actions claude-footer"><button className="secondary-button" disabled={busy} onClick={(step === 3 && Boolean(batch)) || step === 1 ? onBack : () => onStepChange(step - 1)}>{(step === 3 && Boolean(batch)) || step === 1 ? tr('返回选择来源', 'Back to Sources') : tr('上一步', 'Back')}</button>
      {job && <button className="secondary-button" disabled={busy} onClick={() => {
        setJob(null); setPreview(null); setBatch(null); setContent(null); setExtractionStatus('not_started'); setDocumentText({}); setMerge(false); onStepChange(1); void claudeRequest<ClaudeJob[]>('import-jobs').then(setJobs).catch(e => setError(String(e)));
      }}>{tr('开始新导入 / 查看其他任务', 'New Import / Other Jobs')}</button>}</div>
  </div>;
}
