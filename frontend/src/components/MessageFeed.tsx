import { Fragment, useLayoutEffect, useRef, useState } from 'react';
import { ArrowDown, Check, ChevronDown, Copy, ListTree, Pencil, RefreshCw, Sparkles, UserRound, Wrench } from 'lucide-react';
import Markdown from 'react-markdown';
import remarkBreaks from 'remark-breaks';
import remarkGfm from 'remark-gfm';
import { fileResultNote, stopReason } from '../lib/runFeedback';
import { SavedAttachments } from './AttachmentChips';
import type { MessageRecord, RunRecord, RunStatus, RunView } from '../lib/types';
import '../message-feed.css';

export function messageText(message: MessageRecord): string {
  if (message.draft) return [...message.draft.text_blocks].sort((a, b) => a.index - b.index).map(b => b.text).join('\n\n');
  return message.content.filter(part => part.type === 'text').map(part => part.text).join('\n\n');
}

function callsIn(message: MessageRecord) {
  return message.draft?.tool_calls ?? message.content.filter(part => part.type === 'tool_call');
}

interface ConversationTurn { key: string; sessionId: string; runId: string; messages: MessageRecord[] }
function conversationTurns(messages: MessageRecord[]): ConversationTurn[] {
  // Draft updates and replayed records replace the same message, then each Run
  // becomes one visible answer even when it contains many model/tool turns.
  const unique = new Map(messages.map(message => [`${message.session_id}:${message.id}`, message]));
  const turns = new Map<string, ConversationTurn>();
  for (const message of [...unique.values()].sort((a, b) => a.sequence - b.sequence)) {
    const key = `${message.session_id}:${message.run_id}`;
    let turn = turns.get(key);
    if (!turn) {
      turn = { key, sessionId: message.session_id, runId: message.run_id, messages: [] };
      turns.set(key, turn);
    }
    turn.messages.push(message);
  }
  return [...turns.values()];
}

function MessageHeader({ user, createdAt, label }: { user?: boolean; createdAt: string; label?: string }) {
  return <div className="message-meta"><strong>{user ? '你' : 'R-Agent'}</strong>
    <time dateTime={createdAt}>{new Date(createdAt).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}</time>
    {label && <span className="partial-label">{label}</span>}
  </div>;
}

function MarkdownBody({ message }: { message: MessageRecord }) {
  const text = messageText(message);
  return text ? <div className={`message-text markdown ${message.status === 'streaming' ? 'streaming-text' : ''}`}>
    <Markdown remarkPlugins={[remarkGfm, remarkBreaks]} components={{
      a: props => <a {...props} target="_blank" rel="noopener noreferrer" />,
      img: ({ alt }) => <span className="image-placeholder">[图片：{alt || '外部图片'}]</span>,
    }}>{text}</Markdown>
  </div> : null;
}

function UserMessage({ message, availableFileIds, onRevise }: { message: MessageRecord; availableFileIds?: ReadonlySet<string>; onRevise?: (message: MessageRecord, edit: boolean) => void }) {
  return <article className="message message-user" data-message-id={message.id}>
    <div className="avatar"><UserRound size={16} /></div>
    <div className="message-body"><MessageHeader user createdAt={message.created_at} />
      <div className="message-text"><p className="user-text">{messageText(message)}</p></div>
      {!!message.attachments?.length && <SavedAttachments availableFileIds={availableFileIds} files={message.attachments} />}
      {onRevise && <div className="message-actions"><button type="button" className="text-icon-button" onClick={() => onRevise(message, true)}><Pencil size={13} />编辑问题</button></div>}
    </div>
  </article>;
}

const terminalLabels: Partial<Record<RunStatus, string>> = {
  cancelled: '已停止', failed: '执行失败', interrupted: '运行中断', cancelling: '正在停止',
};
const toolLabels: Record<string, string> = {
  running: '执行中', success: '成功', error: '失败', skipped: '未执行', interrupted: '结果未确认',
};

function AgentReply({ turn, run, view, active, status, onInspect, onRevise }: {
  turn: ConversationTurn; run?: RunRecord; view?: RunView | null;
  active: boolean; status?: RunStatus; onInspect: (runId: string) => void;
  onRevise?: (message: MessageRecord, edit: boolean) => void;
}) {
  const [copiedText, setCopiedText] = useState<string | null>(null);
  const assistants = turn.messages.filter(message => message.role === 'assistant');
  const last = assistants.at(-1);
  // A completed tool-call message is an intermediate turn, not the final answer.
  // Partial text stays visible if generation was stopped, even with a draft call.
  const answer = assistants.find(message => message.id === run?.output_message_id)
    ?? (last && (last.status === 'partial' || !callsIn(last).length) ? last : undefined);
  const process = assistants.filter(message => message.id !== answer?.id || callsIn(message).length > 0);
  const callCount = process.reduce((count, message) => count + callsIn(message).length, 0);
  const text = answer ? messageText(answer) : '';
  const createdAt = assistants[0]?.created_at ?? run?.created_at ?? turn.messages[0].created_at;
  const label = (status && terminalLabels[status]) || (answer?.status === 'partial' ? '未完成' : undefined);
  const results = new Map(turn.messages.filter(message => message.role === 'tool').flatMap(message =>
    message.content.filter(part => part.type === 'tool_result').map(part => [part.tool_call_id, { part, origin: message.origin }] as const)));

  const reason = stopReason(view?.error?.code ?? run?.error?.code);
  const note = status === 'completed' && fileResultNote(assistants.flatMap(message =>
    message.content.filter(part => part.type === 'tool_call').map(call => {
      const result = results.get(call.id);
      return {
        name: call.name,
        status: view?.tools[call.id]?.status ?? (result && !result.part.is_error ? 'success' : 'error'),
        path: typeof call.arguments.path === 'string' ? call.arguments.path : undefined,
      };
    })));

  function callStatus(message: MessageRecord, id: string | null) {
    const projected = id ? view?.tools[id]?.status : undefined;
    if (projected) return toolLabels[projected] ?? projected;
    const result = id ? results.get(id) : undefined;
    if (result?.origin === 'runtime') {
      try {
        const code = JSON.parse(result.part.content).code;
        if (code === 'tool_not_started') return '未执行';
      } catch { /* Older runtime results may contain plain text. */ }
      return '结果未确认';
    }
    if (result) return result.part.is_error ? '失败' : '成功';
    if (message.status === 'streaming') return '准备调用';
    return active ? '等待执行' : '结果未确认';
  }

  async function copy() {
    try { await navigator.clipboard.writeText(text); setCopiedText(text); } catch { setCopiedText(null); }
  }

  return <article className="message message-assistant" data-run-id={turn.runId} data-session-id={turn.sessionId}>
    <div className="avatar agent-avatar"><Sparkles size={16} /></div>
    <div className="message-body">
      <MessageHeader createdAt={createdAt} label={label} />
      {run?.revision_of && <p className="revision-label">重新生成的版本 · 后续对话沿用此版本所在的上下文</p>}
      {process.length > 0 && <details className="run-process" open={active}>
        <summary><ListTree size={14} /><span>执行过程</span>{callCount > 0 && <small>{callCount} 次工具调用</small>}<ChevronDown size={13} /></summary>
        <div className="run-process-content">{process.map(message => <div className="run-process-step" key={message.id}
          data-message-id={message.id !== answer?.id ? message.id : undefined}>
          {message.id !== answer?.id && <MarkdownBody message={message} />}
          {callsIn(message).map((call, index) => <button className="run-process-tool" key={call.id ?? `draft-${index}`}
            aria-label={`查看 ${call.name || '工具'} 执行详情`} onClick={() => onInspect(turn.runId)}>
            <Wrench size={13} /><span>{call.name || '解析中'}</span><small>{callStatus(message, call.id)}</small>
          </button>)}
        </div>)}</div>
      </details>}
      {answer && <div data-message-id={answer.id}><MarkdownBody message={answer} /></div>}
      {active && (!text || callsIn(last ?? turn.messages[0]).length > 0) && <p className="generating" role="status">
        <span className="typing-dots"><i /><i /><i /></span>{status === 'cancelling' ? '正在停止任务…' : 'Agent 正在执行任务'}
      </p>}
      {!active && (note || reason) && <p className="tool-result-note" role="status">{reason || note}</p>}
      {!active && !text && !reason && <p className="run-empty-reply">{run?.error?.code === 'tool_approval_denied' ? '已拒绝本次外部工具调用，运行已停止。该调用没有执行。'
        : run?.error?.code === 'tool_approval_expired' ? '等待工具确认超时，运行已停止。该调用没有执行。'
        : status === 'cancelled' ? '本次执行已停止，尚未生成最终回答。'
        : status === 'failed' ? '本次执行失败，尚未生成最终回答。'
        : status === 'interrupted' ? '本次执行已中断，尚未生成最终回答。' : '暂无最终回答，可查看执行记录。'}</p>}
      <div className="message-actions">
        {onRevise && !active && turn.messages.some(item => item.role === 'user') && <button type="button" className="text-icon-button" onClick={() => onRevise(turn.messages.find(item => item.role === 'user')!, false)}><RefreshCw size={13} />重新生成</button>}
        {text && answer?.status !== 'streaming' && <button className="text-icon-button" aria-label={copiedText === text ? '已复制回复' : '复制回复'} onClick={() => void copy()}>
          {copiedText === text ? <Check size={13} /> : <Copy size={13} />}{copiedText === text ? '已复制' : '复制'}
        </button>}
        <button className="text-icon-button" onClick={() => onInspect(turn.runId)}><ListTree size={13} />查看执行</button>
      </div>
    </div>
  </article>;
}

export function MessageFeed({ searchTarget, availableFileIds, messages, sessionId, running, onInspect, runs = [], currentRun, view, activeRunId, onRevise }: {
  searchTarget?: { id: string; token: number };
  availableFileIds?: ReadonlySet<string>; messages: MessageRecord[]; sessionId: string | null; running: boolean; onInspect: (runId: string) => void;
  runs?: RunRecord[]; currentRun?: RunRecord | null; view?: RunView | null; activeRunId?: string | null;
  onRevise?: (message: MessageRecord, edit: boolean) => void;
}) {
  const scroll = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const focused = useRef<string | null>(null);
  const [atBottom, setAtBottom] = useState(true);
  useLayoutEffect(() => { stick.current = true; setAtBottom(true); }, [sessionId]);
  useLayoutEffect(() => { if (stick.current && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight; }, [messages, running]);
  useLayoutEffect(() => {
    if (!searchTarget) { focused.current = null; return; }
    const key = `${sessionId}:${searchTarget.id}:${searchTarget.token}`;
    if (focused.current === key) return;
    const target = [...(scroll.current?.querySelectorAll<HTMLElement>('[data-message-id]') ?? [])].find(element => element.dataset.messageId === searchTarget.id);
    if (!target) return;
    const process = target.closest('details');
    if (process) process.open = true;
    scroll.current?.querySelectorAll('[data-search-match]').forEach(element => element.removeAttribute('data-search-match'));
    target.dataset.searchMatch = 'true';
    target.scrollIntoView?.({ block: 'center' });
    focused.current = key; stick.current = false; setAtBottom(false);
  }, [searchTarget, sessionId, messages]);
  const turns = conversationTurns(messages);
  const activeId = activeRunId ?? turns.at(-1)?.runId;
  return <div className="feed-wrap">
    <div className="message-feed" ref={scroll} role="log" aria-label="聊天记录" aria-live="off" onScroll={() => {
      const el = scroll.current; if (!el) return;
      stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 100;
      setAtBottom(stick.current);
    }}>
      <div className="message-feed-inner">
        <div className="conversation-divider"><span />这段对话，从这里开始<span /></div>
        {turns.map(turn => {
          const sameRun = (item: RunRecord) => item.id === turn.runId && item.session_id === turn.sessionId;
          const run = currentRun && sameRun(currentRun) ? currentRun : runs.find(sameRun);
          const runView = view?.runId === turn.runId && turn.sessionId === sessionId ? view : undefined;
          const status = runView?.status ?? run?.status;
          const active = status ? ['queued', 'running', 'cancelling'].includes(status)
            : running && activeId === turn.runId && turn.sessionId === sessionId;
          return <Fragment key={turn.key}>
            {turn.messages.filter(message => message.role === 'user').map(message => <UserMessage key={message.id} message={message} availableFileIds={availableFileIds} onRevise={onRevise} />)}
            {(turn.messages.some(message => message.role === 'assistant') || run || runView || active) &&
              <AgentReply turn={turn} run={run} view={runView} active={active} status={status} onInspect={onInspect} onRevise={onRevise} />}
          </Fragment>;
        })}
      </div>
    </div>
    {!atBottom && <button className="jump-bottom" onClick={() => { if (scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight; stick.current = true; setAtBottom(true); }}><ArrowDown size={14} />回到最新消息</button>}
  </div>;
}
