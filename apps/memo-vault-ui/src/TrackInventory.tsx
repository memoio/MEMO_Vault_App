import { useEffect, useState } from 'react';
import { claudeRequest } from './api';
import { useI18n } from './i18n';

interface Inventory {
  batch_id: string; package_id: string; tracks: Record<string, number>;
  agent_events_stored: number; total: number; page: number; page_size: number;
  items: { record_id: string; record_type: string; track: string; status: string;
    target_id?: string | null; name?: string; source_member?: string }[];
  source_files: { name: string; bytes?: number; status: string; container?: string }[];
}

export default function TrackInventory({ batchId }: { batchId: string }) {
  const { tr } = useI18n();
  const [inventory, setInventory] = useState<Inventory | null>(null);
  const [error, setError] = useState<string | null>(null);
  const labels: Record<string, string> = {
    conversation: tr('用户对话', 'Conversations'),
    agent: tr('Agent 轨迹', 'Agent Trajectories'),
    knowledge: tr('Knowledge 文件', 'Knowledge Files'),
    assertion: tr('平台记忆声明', 'Platform Memory Assertions'),
    other: tr('其他 UMIF 记录', 'Other UMIF Records'),
  };
  useEffect(() => {
    let current = true;
    void claudeRequest<Inventory>(`imports/${batchId}/content-inventory?page=1&page_size=30`)
      .then(result => { if (current) { setInventory(result); setError(null); } })
      .catch(reason => { if (current) setError(String(reason)); });
    return () => { current = false; };
  }, [batchId]);
  return <section className="track-inventory"><h3>{tr('归档内容轨道', 'Archived Content Tracks')}</h3>
    {error && <p className="notice error">{tr('读取内容清单失败：', 'Failed to load content inventory: ')}{error}</p>}
    {!inventory && !error && <p>{tr('正在读取 UMIF 清单…', 'Loading UMIF inventory…')}</p>}
    {inventory && <><div className="track-counts">{Object.entries(inventory.tracks).map(([track, count]) =>
      <span key={track}><strong>{count}</strong> {labels[track] ?? track}</span>)}</div>
      <p className="subtle">{tr(
        `UMIF 中有 ${inventory.tracks.agent ?? 0} 条 Agent 轨迹；Vault 独立工具事件表保留 ${inventory.agent_events_stored} 条。工具参数和结果不进入用户记忆抽取。`,
        `${inventory.tracks.agent ?? 0} Agent trajectory records in UMIF; ${inventory.agent_events_stored} stored in Vault's isolated tool-event table. Tool arguments and outputs are excluded from user memory extraction.`,
      )}</p>
    </>}
  </section>;
}
