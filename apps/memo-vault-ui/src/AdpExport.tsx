import { useCallback, useEffect, useState } from "react";
import { pickLocale, useI18n } from "./i18n";
import { isActiveGatewayMode, ownerFetch } from "./ownerSession";
import GatewayCompatCard from "./GatewayCompatCard";

type Trace = { id: string; session_id: string; title: string; source: string; project_id: string; tool_call_count: number; tool_result_count: number; consent: boolean; eligible: boolean };
type Redaction = { category: string; path: string; snippet: string };
type Result = { id: string; valid: boolean; error?: string; redaction_count?: number; redactions?: Redaction[]; trajectory?: unknown };
type ExportFormat = "adp" | "atif";
type Validation = { valid: boolean; format: ExportFormat; traces: Result[]; preview_sha256: string | null };

function MaskedSnippet({ text }: { text: string }) {
  return <>{text.split("[REDACTED]").map((part, index) => <span key={index}>{index > 0 && <mark>[REDACTED]</mark>}{part}</span>)}</>;
}

function RedactionDetails({ redactions }: { redactions: Redaction[] }) {
  const { tr } = useI18n();
  const redactionGroups = [
    { id: "message", label: tr("消息", "Messages") },
    { id: "tool_arguments", label: tr("工具参数", "Tool Arguments") },
    { id: "tool_result", label: tr("工具结果", "Tool Results") },
    { id: "metadata", label: tr("元数据", "Metadata") },
  ];
  if (!redactions.length) return <p>{tr("未发现规则匹配的敏感信息，请仍检查完整内容。", "No rule-matched sensitive strings found. Please still review the full payload.")}</p>;
  return <div className="adp-redactions">
    <p>{tr("以下仅展示替换后的内容。同一信息可能同时存在于正文和元数据中，因此会分别计数。", "Only redacted snippets are shown below. Repeated occurrences across body and metadata are counted separately.")}</p>
    {redactionGroups.map(group => {
      const entries = redactions.filter(item => item.category === group.id);
      if (!entries.length) return null;
      return <details key={group.id} open><summary>{group.label} · {tr(`${entries.length} 处`, `${entries.length} matches`)}</summary>
        <ol>{entries.map((item, index) => <li key={`${item.path}-${index}`}>
          <code className="adp-redaction-path">{item.path}</code>
          <div className="adp-redaction-snippet"><MaskedSnippet text={item.snippet} /></div>
        </li>)}</ol>
      </details>;
    })}
    <small>{tr("位置以 JSON 路径表示；$json 表示字符串内解析出的 JSON 内容。", "Locations are shown as JSON paths; $json denotes parsed JSON embedded inside strings.")}</small>
  </div>;
}

async function request<T>(path: string, body?: unknown): Promise<T> {
  const response = await ownerFetch(`/api/v1/adp/${path}`, body === undefined ? undefined : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data?.detail?.message ?? pickLocale(`请求失败 (${response.status})`, `Request failed (${response.status})`));
  return data.data as T;
}

export default function AdpExport() {
  const { tr } = useI18n();
  const gatewayActive = isActiveGatewayMode();
  const [traces, setTraces] = useState<Trace[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [format, setFormat] = useState<ExportFormat>("adp");
  const [result, setResult] = useState<Validation | null>(null);
  const [previewId, setPreviewId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const refresh = useCallback(async () => {
    if (gatewayActive) {
      setLoading(false);
      setError("");
      return;
    }
    setLoading(true);
    try {
      const available = (await request<Trace[]>("traces"))
        .filter(trace => trace.eligible && trace.tool_call_count > 0);
      setTraces(available);
      setSelected(current => current.filter(id => available.some(trace => trace.id === id)));
      setResult(null); setPreviewId(null); setError("");
    }
    catch (e) { setError(e instanceof Error ? e.message : pickLocale("读取轨迹失败", "Failed to load traces")); }
    finally { setLoading(false); }
  }, [gatewayActive]);
  useEffect(() => { void refresh(); }, [refresh]);

  async function consent(ids: string[], value: boolean) {
    setBusy(true); setError(""); setResult(null);
    try { await request("consent", { trace_ids: ids, consent: value }); await refresh(); }
    catch (e) { setError(e instanceof Error ? e.message : tr("更新授权失败", "Failed to update consent")); }
    finally { setBusy(false); }
  }
  async function validate(ids: string[], showPreview = false) {
    setBusy(true); setError(""); setResult(null);
    try {
      const data = await request<Validation>("validate", { trace_ids: ids, format });
      if (showPreview) setPreviewId(ids[0]);
      else { setPreviewId(null); setResult(data); }
      if (showPreview) setResult(data);
    } catch (e) { setError(e instanceof Error ? e.message : tr("校验失败", "Validation failed")); }
    finally { setBusy(false); }
  }
  async function download(target: ExportFormat) {
    if (!result?.valid || !result.preview_sha256 || previewId || result.format !== target) return;
    setBusy(true); setError("");
    try {
      const response = await ownerFetch("/api/v1/adp/export", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ trace_ids: selected, format: target, preview_sha256: result.preview_sha256 }) });
      if (!response.ok) { const data = await response.json(); throw new Error(data?.detail?.message ?? tr("下载失败", "Download failed")); }
      const url = URL.createObjectURL(await response.blob());
      const a = document.createElement("a"); a.href = url; a.download = `${target}-candidates.jsonl`; a.click(); window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (e) { setResult(null); setError(e instanceof Error ? e.message : tr("下载失败", "Download failed")); }
    finally { setBusy(false); }
  }
  function toggle(id: string) { setSelected(old => old.includes(id) ? old.filter(x => x !== id) : [...old, id]); setResult(null); setPreviewId(null); }

  if (gatewayActive) {
    return <GatewayCompatCard
      title={tr("ADP / ATIF 导出 Beta 在 Gateway 模式下不可用", "ADP / ATIF Export Beta is unavailable in Gateway mode")}
      description={tr("该页面属于旧直连 Vault 专属功能，Gateway 模式下不会请求 /api/v1/adp/* 接口。", "This page is a legacy direct-Vault feature; Gateway mode never requests /api/v1/adp/* endpoints.")}
    />;
  }

  return <section className="adp-workspace">
    <div className="adp-notice">{tr("Beta：导出 ADP 或 ATIF-v1.7 候选 JSONL 并进行本地子集 Schema 校验，不执行训练。每个完整会话对应一条轨迹。", "Beta: Export ADP or ATIF-v1.7 candidate JSONL with local subset schema validation (no model training executed). Each full session maps to one trajectory.")}</div>
    <div className="adp-notice adp-info">{tr("训练授权仅代表你本人的意愿。轨迹可能包含他人信息，请检查脱敏预览；自动脱敏不能保证发现全部敏感信息。", "Training consent reflects your own authorization only. Trajectories may include third-party data—always inspect the redaction preview, as automated redaction is best-effort.")}</div>
    <div className="adp-actions"><button className="secondary-button" disabled={!selected.length || busy} onClick={() => void consent(selected, true)}>{tr("对所选轨迹允许训练", "Allow Training for Selected")}</button><button className="secondary-button" disabled={!selected.length || busy} onClick={() => void consent(selected, false)}>{tr("撤销所选授权", "Revoke Selected Consent")}</button><button className="secondary-button" disabled={busy || loading} onClick={() => void refresh()}>{tr("刷新", "Refresh")}</button><span>{tr("仅将授权写入 training_consent 字段，不代表已进行训练。", "Writes to the training_consent field only; no training is started.")}</span></div>
    {error && <p role="alert" className="adp-error">{error}</p>}
    <div className="adp-table-wrap"><table className="adp-table"><thead><tr><th>{tr("选择", "Select")}</th><th>{tr("轨迹", "Trajectory")}</th><th>{tr("来源 / 项目", "Source / Project")}</th><th>{tr("工具调用", "Tool Calls")}</th><th>{tr("观察结果", "Observations")}</th><th>{tr("训练授权", "Training Consent")}</th><th>{tr("脱敏预览", "Redaction Preview")}</th></tr></thead><tbody>
      {traces.map(t => <tr key={t.id} className={!t.eligible ? "adp-disabled" : ""}><td><input aria-label={tr(`选择 ${t.title}`, `Select ${t.title}`)} type="checkbox" disabled={!t.eligible || busy} checked={selected.includes(t.id)} onChange={() => toggle(t.id)} /></td><td><strong>{t.title}</strong><br/><small>{t.session_id}</small>{!t.eligible && <div>{tr("无真实工具调用，不能导出", "No real tool calls; ineligible for export")}</div>}</td><td>{t.source === "deepseek_harness" ? "DeepSeek Harness" : "Claude"}<br/><small>{t.project_id}</small></td><td>{t.tool_call_count}</td><td>{tr(`${t.tool_result_count} 条`, `${t.tool_result_count}`)}</td><td>{t.eligible ? <label><input type="checkbox" checked={t.consent} disabled={busy} onChange={e => void consent([t.id], e.target.checked)} /> {tr("允许", "Allow")}</label> : "—"}</td><td>{t.eligible ? <button className="secondary-button" disabled={busy} onClick={() => void validate([t.id], true)}>{tr("预览", "Preview")}</button> : "—"}</td></tr>)}
    </tbody></table>{!loading && !traces.length && <p className="adp-empty">{tr("暂无包含真实工具调用的可导出轨迹。", "No exportable trajectories with real tool calls yet.")}</p>}{loading && <p className="adp-empty">{tr("正在读取轨迹…", "Loading trajectories…")}</p>}</div>
    <div className="adp-actions"><label className="adp-format-select">{tr("预览与校验格式", "Preview & Schema Format")} <select value={format} disabled={busy} onChange={e => { setFormat(e.target.value as ExportFormat); setResult(null); setPreviewId(null); }}><option value="adp">ADP</option><option value="atif">ATIF-v1.7</option></select></label><button className="secondary-button" disabled={!selected.length || busy} onClick={() => void validate(selected)}>{tr("Schema 校验", "Validate Schema")}</button><button className="primary-button" disabled={!result?.valid || result.format !== "adp" || !!previewId || busy} onClick={() => void download("adp")}>{tr("下载 ADP JSONL", "Download ADP JSONL")}</button><button className="primary-button" disabled={!result?.valid || result.format !== "atif" || !!previewId || busy} onClick={() => void download("atif")}>{tr("下载 ATIF JSONL", "Download ATIF JSONL")}</button><small>{tr("请选择格式并校验后下载。", "Select a format and pass validation before downloading.")}</small></div>
    {result && <div className="adp-results" aria-live="polite"><strong>{previewId ? tr("脱敏预览", "Redaction Preview") : result.valid ? tr("校验通过", "Validation Passed") : tr("校验未通过", "Validation Failed")}</strong>{result.traces.map(r => <div key={r.id}><p>{traces.find(t => t.id === r.id)?.title ?? r.id}：{r.valid ? tr(`校验通过，脱敏 ${r.redaction_count} 处`, `Passed (${r.redaction_count} redactions)`) : r.error}</p>{r.valid && <><RedactionDetails redactions={r.redactions ?? []} /><details><summary>{tr("查看脱敏后的完整候选内容", "View Full Redacted Candidate Payload")}</summary><pre>{JSON.stringify(r.trajectory, null, 2)}</pre></details></>}</div>)}</div>}
  </section>;
}
