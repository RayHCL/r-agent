import { useEffect, useRef, useState } from 'react';
import { ShieldCheck } from 'lucide-react';
import { api, ApiError } from '../lib/api';
import type { ToolApproval } from '../lib/types';
import '../prompt-settings.css';

/** Mounted with the run ID as its key, so decisions never migrate between runs. */
export function ToolApprovals({ runId, disabled = false }: { runId: string; disabled?: boolean }) {
  const [approvals, setApprovals] = useState<ToolApproval[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);
  const mounted = useRef(true);
  const decided = useRef(new Set<string>());
  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const result = await api.listToolApprovals(runId, controller.signal);
        if (!controller.signal.aborted) {
          setApprovals(result.filter(item => item.status === 'pending' && !decided.current.has(item.id)));
          setLoadError(null);
        }
      } catch (cause) {
        if (!controller.signal.aborted) setLoadError(cause instanceof ApiError ? cause.message : '无法读取工具确认，请检查连接。');
      } finally { if (!controller.signal.aborted) timer = setTimeout(() => void refresh(), 1000); }
    }
    void refresh();
    return () => { mounted.current = false; controller.abort(); clearTimeout(timer); };
  }, [runId]);

  async function decide(item: ToolApproval, decision: 'approved' | 'denied') {
    if (inFlight.current || disabled) return;
    inFlight.current = true; setBusy(true); setError(null);
    try {
      await api.decideToolApproval(runId, item.id, decision);
      decided.current.add(item.id);
      if (mounted.current) setApprovals(previous => previous.filter(value => value.id !== item.id));
    } catch (cause) {
      if (mounted.current) setError(cause instanceof ApiError ? cause.message : '确认结果未收到，请重试；同一次确认不会重复执行。');
    } finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  }

  if (!approvals.length && !error && !loadError) return null;
  return <section className="tool-approvals" aria-label="外部工具确认">
    {(error || loadError) && <p className="field-error" role="alert">{error || loadError}</p>}
    {approvals.map(item => <div key={item.id} className="tool-approval">
      <h3><ShieldCheck size={17} />等待你确认外部工具调用</h3>
      <p>核对工具和完整参数是否符合你的要求。确认仅授权这一次调用；等待超过 10 分钟将停止运行。</p>
      <strong className="approval-tool-name">{item.name}</strong>
      <pre tabIndex={0} aria-label="待确认的工具参数">{JSON.stringify(item.arguments, null, 2).replace(/[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]/g, character => `\\u${character.charCodeAt(0).toString(16).padStart(4, '0')}`)}</pre>
      <div className="dialog-actions"><button className="secondary-button" disabled={busy || disabled} onClick={() => void decide(item, 'denied')}>拒绝并停止</button><button className="primary-button" disabled={busy || disabled} onClick={() => void decide(item, 'approved')}>{busy ? '正在提交…' : '允许本次调用'}</button></div>
    </div>)}
  </section>;
}
