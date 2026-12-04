import { useEffect, useState } from "react";
import { claudeRequest, type ClaudeContent } from "./api";
import { useI18n } from "./i18n";
import { useKnowledgeDeliveryPolling } from "./useKnowledgeDeliveryPolling";

export default function ChatGPTReview({ batchId }: { batchId: string }) {
  const { dateLocale, tr } = useI18n();
  const [content, setContent] = useState<ClaudeContent | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  useKnowledgeDeliveryPolling(batchId, content, setContent, setError);

  useEffect(() => {
    let active = true;
    void claudeRequest<ClaudeContent>(`imports/${batchId}/claude-content`)
      .then((result) => { if (active) setContent(result); })
      .catch((reason: unknown) => { if (active) setError(String(reason)); });
    return () => { active = false; };
  }, [batchId]);

  async function approve(recordId: string, status: string) {
    setBusyId(recordId);
    setError(null);
    try {
      if (status === "submitting" || status === "delivery_unknown") {
        await claudeRequest(`imports/${batchId}/documents/${recordId}/reconcile/start`, "POST");
      } else {
        await claudeRequest(`imports/${batchId}/documents/${recordId}/review`, "POST", JSON.stringify({ decision: "knowledge" }));
        await claudeRequest(`imports/${batchId}/documents/${recordId}/deliver/start`, "POST", JSON.stringify({ confirmed: true }));
      }
      setContent(await claudeRequest<ClaudeContent>(`imports/${batchId}/claude-content`));
      setNotice(tr("Knowledge 投递状态已更新。", "Knowledge delivery status updated."));
    } catch (reason) {
      setError(String(reason));
      setContent(await claudeRequest<ClaudeContent>(`imports/${batchId}/claude-content`).catch(() => content));
    } finally {
      setBusyId(null);
    }
  }

  return <section>
    <h3>{tr("Agent 轨迹", "Agent Trajectories")}</h3>
    {content?.agent_events.length ? <div className="table-wrap"><table><thead><tr><th>{tr("事件", "Event")}</th><th>{tr("工具 / 调用 ID", "Tool / Call ID")}</th><th>{tr("时间", "Time")}</th><th>{tr("参数或结果", "Arguments / Result")}</th></tr></thead><tbody>
      {content.agent_events.map(event => <tr key={event.record_id}><td>{event.record_type}</td><td>{event.tool_name ?? tr("结果", "Result")}<br /><code>{event.call_id ?? tr("无调用 ID", "No Call ID")}</code></td><td>{event.timestamp_ms == null ? tr("未提供", "N/A") : new Date(event.timestamp_ms).toLocaleString(dateLocale)}</td><td><pre className="trace-preview">{event.preview}</pre></td></tr>)}
    </tbody></table></div> : <p className="subtle">{tr("本次导出没有可识别的工具调用。", "No recognizable tool calls in this export.")}</p>}
    <h3>{tr("项目文档与附件", "Project Documents & Attachments")}</h3>
    {content?.documents.length ? <><p className="subtle">{tr("原文件已保留在 Vault。仅批准的文档会进入项目 Knowledge。", "Raw files remain archived in Vault. Only approved documents are delivered into project Knowledge.")}</p>
      {content.documents.map(record => <article className="claude-content-card" key={record.record_id}>
        <strong>{record.title ?? tr("未命名文档", "Untitled Document")}</strong>
        <p>{record.status === "delivered" ? tr("已进入 Knowledge", "Delivered to Knowledge") : record.status === "delivery_queued" ? tr("后台排队中", "Queued in Background") : record.status === "delivery_running" ? tr("投递中", "Delivering") : record.status === "delivery_reconciling" ? tr("后台核对中", "Reconciling") : record.status === "delivery_unknown" ? tr("待核对投递结果", "Delivery Status Pending") : tr("保留在 Vault", "Archived in Vault")}</p>
        <details><summary>{tr("查看文档", "Inspect Document")}</summary><div className="claude-document-text">{record.text || tr("此文件没有可显示的纯文本。", "No displayable plain text in this file.")}</div></details>
        <button className="primary-button" disabled={busyId !== null || ["delivered", "delivery_queued", "delivery_running", "delivery_reconciling"].includes(record.status)} onClick={() => void approve(record.record_id, record.status)}>{record.status === "delivered" ? tr("已进入 Knowledge", "Delivered to Knowledge") : record.status === "submitting" || record.status === "delivery_unknown" ? tr("核对投递结果", "Reconcile Delivery") : busyId === record.record_id ? tr("处理中…", "Processing…") : tr("批准进入 Knowledge", "Approve for Knowledge")}</button>
      </article>)}
    </> : <p className="subtle">{tr("本次导出没有可投递的项目附件或文档。", "No deliverable project documents or attachments in this export.")}</p>}
    {notice ? <p className="notice success" role="status">{notice}</p> : null}
    {error ? <p className="notice error" role="alert">{error}</p> : null}
  </section>;
}
