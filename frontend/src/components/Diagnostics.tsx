import { useEffect, useRef, useState } from 'react';
import { Check, CircleAlert, LoaderCircle, RefreshCw } from 'lucide-react';
import { api } from '../lib/api';
import { Dialog } from './Dialog';
import '../diagnostics.css';

export interface DiagnosticReport { checked_at: string; checks: { id: string; status: 'ok' | 'error' | 'warning' | 'unchecked' | 'configured'; message: string; action: string; code: string }[] }
const names: Record<string, string> = { backend: '应用后端', database: '会话数据库', docker: 'Docker 与工具镜像', sandbox: '沙箱服务', models: '模型', mcp: 'MCP 服务' };
const labels = { ok: '正常', error: '需要处理', warning: '待检查', unchecked: '未检查', configured: '已配置' };

export function Diagnostics({ onClose, onModels, onMCP }: { onClose: () => void; onModels: () => void; onMCP: () => void }) {
  const [report, setReport] = useState<DiagnosticReport | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const controller = useRef<AbortController | null>(null);
  async function refresh() {
    controller.current?.abort();
    const request = new AbortController(); controller.current = request;
    setLoading(true); setError('');
    try { const result = await api.diagnostics(request.signal); if (!request.signal.aborted) setReport(result); }
    catch { if (!request.signal.aborted) setError('无法连接应用后端。请在项目目录运行 ./start.sh，再重新检查。'); }
    finally { if (!request.signal.aborted) setLoading(false); }
  }
  useEffect(() => { void refresh(); return () => controller.current?.abort(); }, []);
  return <Dialog title="服务诊断" className="diagnostics-dialog" onClose={onClose}>
    <p className="dialog-description">检查工作台依赖。模型与 MCP 显示配置状态，连接测试可在各自管理页执行。</p>
    <div className="diagnostics-toolbar"><span>{report ? `检查于 ${new Date(report.checked_at).toLocaleTimeString('zh-CN')}` : '尚未完成检查'}{loading && ' · 正在更新'}</span><button type="button" className="secondary-button" disabled={loading} onClick={() => void refresh()}>{loading ? <LoaderCircle size={15} className="spin" /> : <RefreshCw size={15} />}重新检查</button></div>
    {error && <p role="alert" className="field-error">{error}</p>}
    <div className="diagnostics-list" aria-busy={loading}>{report?.checks.map(item => <article key={item.id} className={`diagnostic diagnostic-${item.status}`}>
      <div className="diagnostic-heading"><strong>{names[item.id] ?? item.id}</strong><span>{item.status === 'ok' ? <Check size={14} /> : <CircleAlert size={14} />}{labels[item.status]}</span></div>
      <p>{item.message}</p>{item.action && <small>{item.action}</small>}
      {item.id === 'models' && <button type="button" className="text-icon-button" onClick={onModels}>打开模型配置</button>}
      {item.id === 'mcp' && <button type="button" className="text-icon-button" onClick={onMCP}>打开 MCP 管理</button>}
      {item.code === 'docker_unavailable' && <details><summary>macOS 恢复命令</summary><p>确认其他容器任务可以中断后，在终端执行：</p><code>docker desktop restart --timeout 60</code></details>}
      {item.code === 'sandbox_image_missing' && <code>docker build -f sandbox/Dockerfile -t r-agent-tools:latest .</code>}
    </article>)}</div>
  </Dialog>;
}
