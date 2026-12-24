import { ChevronDown, Gauge, RefreshCw } from 'lucide-react';
import type { ContextUsage as Usage } from '../lib/types';
import '../context-usage.css';

const number = (value: number) => value.toLocaleString('zh-CN');

export function ContextUsage({ data, loading, error, onRetry, onConfigure, hasSession, hasModel }: {
  data: Usage | null; loading: boolean; error: boolean; hasSession: boolean; hasModel: boolean;
  onRetry: () => void; onConfigure: () => void;
}) {
  if (!data) return <div className="context-placeholder" aria-label="当前会话上下文">
    <Gauge size={14} /><span>上下文 {error ? '暂不可用' : loading ? '正在统计…' : '—'}</span>
    {error ? <button type="button" onClick={onRetry}><RefreshCw size={12} />重试</button> : <small>{!hasSession ? '开始会话后显示' : !hasModel ? '请选择模型' : ''}</small>}
  </div>;
  const windowTokens = data.context_window_tokens;
  const percent = windowTokens ? data.input_tokens / windowTokens * 100 : null;
  const budget = data.budget;
  const full = budget ? budget.status === 'window_exceeded' : windowTokens !== null && data.input_tokens + data.output_reserved_tokens >= windowTokens;
  const nearLimit = budget ? budget.status === 'near_limit' : percent !== null && percent >= 85;
  const tone = full ? 'full' : nearLimit ? 'high' : 'normal';
  const automatic = data.compaction && data.compaction !== 'disabled';
  const compactionLabel = data.compaction === 'compacting' ? '正在压缩较早的上下文…' : data.compaction === 'compacted' ? `已压缩 ${data.compressed_messages ?? 0} 条较早消息` : automatic ? '自动压缩已启用' : '自动压缩尚未启用';
  return <details className={`context-usage context-${tone}`} aria-label="当前会话上下文">
    <summary>
      <Gauge size={14} /><span>上下文 <strong>约 {number(data.input_tokens)}</strong> tokens</span>
      {percent !== null && <><span className="context-capacity">/ {number(windowTokens!)}</span><span className="context-meter" aria-hidden="true"><span style={{ width: `${Math.min(100, percent)}%` }} /></span><strong>{percent.toFixed(1)}%</strong></>}
      <span className="context-state">{data.compaction === 'compacting' ? '正在压缩' : loading ? '更新中' : full ? '超出可用窗口' : nearLimit ? '接近窗口上限' : percent === null ? '窗口未知' : '估算'}</span><ChevronDown size={12} />
    </summary>
    <div className="context-detail">
      <p>{data.active_run_id ? '当前运行' : '下一轮对话'} · {data.model} · {data.message_count} 条有效消息</p>
      <p>{data.window_source === 'preset' ? '窗口已按模型识别' : data.window_source === 'override' ? '窗口使用自定义配置' : windowTokens === null ? '尚未识别模型窗口，可在高级设置中补充' : '使用已配置模型窗口'} · {compactionLabel}</p>
      {automatic && <p>接近容量上限时，用当前模型总结较早内容，完整历史仍保留。摘要调用计入本轮 token 用量；窗口未知时需先配置容量。</p>}
      {data.summary && <details className="context-summary"><summary>查看上下文摘要</summary><p>{data.summary}</p></details>}
      <dl><div><dt>规则与 Skill 目录</dt><dd>{number(data.breakdown.instructions)}</dd></div><div><dt>消息与工具调用</dt><dd>{number(data.breakdown.messages)}</dd></div><div><dt>工具结果</dt><dd>{number(data.breakdown.tool_results)}</dd></div><div><dt>工具定义</dt><dd>{number(data.breakdown.tool_definitions)}</dd></div><div><dt>单次输出上限</dt><dd>{number(data.output_reserved_tokens)}</dd></div></dl>
      {(full || nearLimit) && <p>{automatic ? '下一次调用前会尝试压缩较早内容。若最新问题、工具结果或工具定义仍超限，请缩小输入、调整输出上限或切换更大窗口的模型。' : full ? '已没有足够空间容纳本轮输入和输出预留。请新建会话、调整输出上限或切换更大窗口的模型。' : '上下文接近可用上限。当前不会自动压缩，可新建会话或切换更大窗口的模型。'}</p>}
      <p>统计完整会话中已保存的有效上下文，不是累计消耗。未发送草稿和正在流式生成的内容不计入。不同模型分词方式有差异，实际用量以模型服务返回为准。</p>
      <button type="button" onClick={onConfigure}>{windowTokens === null ? '设置模型上下文窗口' : '模型高级设置'}</button>
    </div>
  </details>;
}
