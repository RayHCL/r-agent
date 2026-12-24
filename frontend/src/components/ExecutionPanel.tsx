import { Check, ChevronDown, Circle, CircleAlert, Clock3, GitBranch, LoaderCircle, Pause, Play, Terminal, Wrench, X } from 'lucide-react';
import type { RunRecord } from '../lib/types';
import type { RunView, ToolView } from '../lib/projection';
import { fileResultNote, fileToolNames, stopReason } from '../lib/runFeedback';
import { SandboxStatus } from './SandboxStatus';

export const statusLabels: Record<string, string> = {
  queued: '等待执行', running: '执行中', cancelling: '正在停止', completed: '已完成', failed: '执行失败', cancelled: '已停止', interrupted: '运行中断', success: '成功', error: '失败', skipped: '未执行',
};
function StateIcon({ status }: { status: string }) {
  if (status === 'running' || status === 'cancelling') return <LoaderCircle className="spin" size={14} />;
  if (status === 'completed' || status === 'success') return <Check size={14} />;
  if (status === 'failed' || status === 'error' || status === 'interrupted') return <CircleAlert size={14} />;
  if (status === 'cancelled' || status === 'skipped') return <Pause size={13} />;
  return <Circle size={13} />;
}

function runErrorMessage(error: { code: string; message: string } | null | undefined): string {
  if (error?.code === 'tool_approval_denied') return '已拒绝外部工具调用，运行已停止。该调用没有执行。';
  if (error?.code === 'tool_approval_expired') return '等待工具确认超时，运行已停止。该调用没有执行。';
  if (error?.code === 'context_compaction_failed') return '自动压缩未完成，原始历史已保留。可切换模型后重新生成，或新建会话继续。';
  return stopReason(error?.code) ?? error?.message ?? '';
}
function resultPresentation(tool: ToolView): { text: string; truncated: boolean } {
  const text = tool.result?.content ?? '';
  if (!fileToolNames.has(tool.name)) return { text, truncated: false };
  try {
    const value: unknown = JSON.parse(text);
    if (!value || typeof value !== 'object' || Array.isArray(value)) return { text, truncated: false };
    const result = value as Record<string, unknown>;
    const validData = result.data !== null && typeof result.data === 'object' && !Array.isArray(result.data);
    const error = result.error;
    const validError = error !== null && typeof error === 'object' && !Array.isArray(error)
      && typeof (error as Record<string, unknown>).code === 'string'
      && typeof (error as Record<string, unknown>).message === 'string'
      && typeof (error as Record<string, unknown>).retryable === 'boolean';
    if (typeof result.truncated !== 'boolean' || !(result.ok === true && validData || result.ok === false && validError && result.truncated === false)) return { text, truncated: false };
    return { text: JSON.stringify(result, null, 2), truncated: result.truncated };
  } catch { return { text, truncated: false }; }
}
function ToolCard({ tool }: { tool: ToolView }) {
  const result = resultPresentation(tool);
  return <details className={`tool-card status-${tool.status}`} open={tool.status === 'running'}>
    <summary><Wrench size={13} /><span className="tool-name">{tool.name}</span><span className="tool-state">{statusLabels[tool.status] || tool.status}</span><ChevronDown size={12} /></summary>
    <div className="tool-card-body">
      {tool.arguments && <><span className="detail-label">输入参数</span><pre>{JSON.stringify(tool.arguments, null, 2)}</pre></>}
      {tool.result && <><span className="detail-label">执行结果</span>{result.truncated && <p className="tool-result-note" role="status">结果已截断，仅展示部分内容。可缩小范围或分段读取。</p>}<pre>{result.text}</pre></>}
      {tool.error && <p className="tool-error">{tool.error.message}</p>}
      {tool.status === 'interrupted' && <p className="tool-error">{fileToolNames.has(tool.name) ? '读取已中断，未获得完整结果。' : '执行结果未知，外部操作可能已发生。'}</p>}
      {tool.status === 'skipped' && <p className="muted">本次运行结束前未执行此工具。</p>}
      {tool.durationMs !== undefined && <span className="tool-duration">耗时 {(tool.durationMs / 1000).toFixed(2)} 秒</span>}
    </div>
  </details>;
}

export function ExecutionPanel({ run, view, runs, hasMore, onLoadMore, onSelect, onClose }: {
  run: RunRecord | null; view: RunView | null; runs: RunRecord[]; hasMore: boolean;
  onLoadMore: () => void; onSelect: (id: string) => void; onClose: () => void;
}) {
  const selectableRuns = run && !runs.some(item => item.id === run.id) ? [...runs, run] : runs;
  const steps = Object.values(view?.steps || {}).sort((a, b) => a.index - b.index);
  const tools = Object.values(view?.tools || {});
  const status = view?.status || run?.status;
  const usage = view?.usage || run?.usage;
  const budget = run?.config.budget;
  const note = status === 'completed' && fileResultNote(tools.map(tool => ({
    name: tool.name, status: tool.status,
    path: typeof tool.arguments?.path === 'string' ? tool.arguments.path : undefined,
  })));
  return <aside className="execution-panel" aria-label="Agent 执行详情">
    <header className="panel-heading"><div><GitBranch size={17} /><h2>执行轨迹</h2></div><button className="icon-button" aria-label="收起执行详情" onClick={onClose}><X size={16} /></button></header>
    {run ? <>
      <div className="run-picker"><label htmlFor="run-select">运行记录</label><select id="run-select" value={run.id} onChange={event => onSelect(event.target.value)}>{selectableRuns.map((item, index) => <option key={item.id} value={item.id}>{new Date(item.created_at).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })} · {statusLabels[item.status]}{index === 0 ? ' · 最新' : ''}</option>)}</select>{hasMore && <button className="subtle-button" onClick={onLoadMore}>加载更早的运行</button>}</div>
      <div className="execution-scroll">
        <div className="run-overview"><span className={`status-pill status-${status}`}><StateIcon status={status || 'queued'} />{statusLabels[status || 'queued']}</span><span className="run-model">{run.config.model}</span><div className="run-metrics"><div><strong>{steps.length || run.steps}</strong><span>执行步骤</span></div><div><strong>{tools.filter(tool => tool.status !== 'skipped').length || run.tool_calls}</strong><span>工具调用</span></div><div><strong>{usage?.total_tokens?.toLocaleString() ?? '—'}</strong><span>Tokens</span></div></div></div>
        {budget && <p className="field-help">本次上限 · 工具 {budget.max_tool_calls} 次 · 执行 {budget.max_active_seconds} 秒{budget.max_total_tokens && ` · ${budget.max_total_tokens.toLocaleString()} Token`}</p>}
        {note && <p className="tool-result-note">{note}</p>}
        {!!run.config.skills?.length && <div className="run-skill-list"><strong>本次运行选择的 Skill</strong>{run.config.skills.map(skill => <span key={skill.id} title={skill.digest}>{skill.name} </span>)}</div>}
        {(run.config.tools.some(name => fileToolNames.has(name)) || Object.keys(view?.sandboxes ?? {}).length > 0) &&
          <SandboxStatus sandboxes={view?.sandboxes} runStatus={status} />}
        <div className="timeline">
          <div className="timeline-entry timeline-start"><div className="timeline-node"><Play size={11} /></div><div><strong>任务已接收</strong><p>已保存输入，等待 Agent 执行</p></div></div>
          {steps.map(step => <div className={`timeline-entry status-${step.status}`} key={step.id}><div className="timeline-node"><StateIcon status={step.status} /></div><div className="step-content"><div className="step-title"><strong>步骤 {step.index}</strong><span>{statusLabels[step.status]}</span></div><p>{step.status === 'running' ? '模型生成与工具执行' : '模型调用与执行记录'}</p>
            {tools.filter(tool => tool.stepId === step.id).map(tool => <ToolCard tool={tool} key={tool.id} />)}
            {step.error && <p className="tool-error">{runErrorMessage(step.error)}</p>}
            {step.durationMs !== undefined && <span className="step-duration"><Clock3 size={10} />{(step.durationMs / 1000).toFixed(1)} 秒</span>}
          </div></div>)}
          {status && ['completed', 'failed', 'cancelled', 'interrupted'].includes(status) && <div className={`timeline-entry timeline-end status-${status}`}><div className="timeline-node"><StateIcon status={status} /></div><div><strong>{status === 'completed' ? '结果已生成' : statusLabels[status]}</strong><p>{status === 'completed' ? '回答已保存至会话' : '已保存执行记录与现有结果'}</p></div></div>}
        </div>
        {(view?.error || run.error) && <div className="run-error"><CircleAlert size={15} /><span>{runErrorMessage(view?.error || run.error)}</span></div>}
      </div>
      <div className="panel-footer"><span className="tiny-dot" />执行记录自动保存</div>
    </> : <div className="execution-empty"><div className="empty-timeline-art"><div><Terminal size={18} /><i /></div><span /><div><Wrench size={18} /><i /></div><span /><div><Check size={18} /><i /></div></div><h3>每一步，都清晰可见</h3><p>发送消息后，在这里查看 Agent 的执行步骤、工具调用与结果。</p><div className="empty-panel-note"><span className="tiny-dot" />准备就绪，等待任务</div></div>}
  </aside>;
}
