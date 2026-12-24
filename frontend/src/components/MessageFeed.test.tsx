import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { MessageFeed } from './MessageFeed';
import type { MessageRecord } from '../lib/types';

const time = '2026-10-27T00:00:00Z';
const reply = '我可以帮助你：\n📚 **学习相关**：理解知识。\n💼 **工作创作**：整理思路。\n🏠 **生活日常**：制定计划。\n❓ **答疑解惑**：讨论问题。\n\n有什么想聊的？';

function message(text: string, streaming = false): MessageRecord {
  return {
    id: 'assistant', session_id: 'session', run_id: 'run', sequence: 2, step_id: 'step',
    role: 'assistant', status: streaming ? 'streaming' : 'completed', origin: 'model',
    content: streaming ? [] : [{ type: 'text', text }],
    draft: streaming ? { text_blocks: [{ index: 0, text }], tool_calls: [] } : null,
    context_eligible: !streaming, created_at: time, updated_at: time,
    completed_at: streaming ? null : time,
  };
}

function feed(item: MessageRecord) {
  return <MessageFeed messages={[item]} sessionId="session" running={item.status === 'streaming'} onInspect={vi.fn()} />;
}

describe('assistant Markdown', () => {
  it('restores downloadable user attachments with binary parsing limitations', () => {
    const item = { ...message('请查看文件'), role: 'user' as const, origin: 'user' as const, attachments: [{
      id: 'f/1', session_id: 's/1', name: '报告.pdf', path: 'uploads/f1/报告.pdf', size_bytes: 2048,
      content_type: 'application/pdf', sha256: 'hash', readable_text: false, created_at: time,
    }] };
    render(feed(item));
    expect(screen.getByRole('link', { name: '报告.pdf' })).toHaveAttribute('href', '/api/sessions/s%2F1/files/f%2F1/content');
    expect(screen.getByRole('link', { name: '报告.pdf' })).toHaveAttribute('download', '报告.pdf');
    expect(screen.getByText(/支持读取 PDF 文字层 · 扫描页可使用 OCR 工具/)).toBeInTheDocument();
    expect(screen.getByRole('list', { name: '消息附件' })).toBeInTheDocument();
  });
  it('preserves deleted attachment history without offering a broken download', () => {
    const item = { ...message('请查看文件'), role: 'user' as const, origin: 'user' as const, attachments: [{
      id: 'file-deleted', session_id: 'session', name: 'notes.txt', path: 'uploads/file-deleted/notes.txt', size_bytes: 5,
      content_type: 'text/plain', sha256: 'hash', readable_text: true, created_at: time,
    }] };
    render(<MessageFeed messages={[item]} sessionId="session" running={false} onInspect={vi.fn()} availableFileIds={new Set()} />);
    expect(screen.getByText('notes.txt')).toBeInTheDocument();
    expect(screen.getByText('原文件已删除或不可用 · 历史记录保留')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'notes.txt' })).not.toBeInTheDocument();
    expect(item.attachments).toHaveLength(1);
  });

  it('keeps line-by-line chat content separate while retaining emphasis and paragraphs', () => {
    const { container } = render(feed(message(reply)));
    const body = container.querySelector('.markdown')!;
    const paragraphs = body.querySelectorAll('p');
    expect(paragraphs).toHaveLength(2);
    expect(paragraphs[0].querySelectorAll('br')).toHaveLength(4);
    expect([...paragraphs[0].querySelectorAll('strong')].map(node => node.textContent))
      .toEqual(['学习相关', '工作创作', '生活日常', '答疑解惑']);
    expect(paragraphs[1]).toHaveTextContent('有什么想聊的？');
  });

  it('preserves the same line breaks when a streamed draft becomes a completed message', () => {
    const { container, rerender } = render(feed(message(reply, true)));
    const streamedBody = container.querySelector('.markdown')!;
    expect(streamedBody.querySelectorAll('br')).toHaveLength(4);
    const streamedMarkup = streamedBody.innerHTML;

    rerender(feed(message(reply)));

    expect(container.querySelector('.markdown')!.innerHTML).toBe(streamedMarkup);
    expect(screen.getByRole('button', { name: '复制回复' })).toBeInTheDocument();
  });

  it('retains code indentation and GFM lists and tables without adding breaks inside them', () => {
    const text = '```python\nif ready:\n    print("hello")\n```\n\n- 第一项\n- 第二项\n\n| 名称 | 数量 |\n| :--- | ---: |\n| 示例 | 2 |';
    const { container } = render(feed(message(text)));
    const code = container.querySelector('pre code')!;
    expect(code.textContent).toBe('if ready:\n    print("hello")\n');
    expect(code.querySelector('br')).toBeNull();
    expect(within(screen.getByRole('list')).getAllByRole('listitem')).toHaveLength(2);
    const table = screen.getByRole('table');
    expect(within(table).getAllByRole('columnheader').map(cell => cell.textContent)).toEqual(['名称', '数量']);
    expect(within(table).getByRole('cell', { name: '2' })).toHaveStyle({ textAlign: 'right' });
    expect(table.querySelector('br')).toBeNull();
  });

  it('copies the original Markdown including its single line breaks', async () => {
    const user = userEvent.setup();
    const write = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined);
    render(feed(message(reply)));

    await user.click(screen.getByRole('button', { name: '复制回复' }));

    expect(write).toHaveBeenCalledWith(reply);
    expect(screen.getByRole('button', { name: '已复制回复' })).toBeInTheDocument();
  });
});

function runRecord(id: string, status: import('../lib/types').RunStatus = 'completed', finalMessage?: MessageRecord, sessionId = 'session'): import('../lib/types').RunRecord {
  return {
    id, session_id: sessionId, request_id: `req-${id}`, input_message_id: `input-${id}`, context_cutoff_sequence: 1,
    status, config: { model: 'test', protocol: 'openai_chat', tools: [], options: {}, max_steps: null },
    output_message_id: finalMessage?.id ?? null,
    output: finalMessage ? { provider_response_id: null, message: { role: 'assistant', content: finalMessage.content }, finish_reason: 'stop', usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 } } : null,
    steps: 3, tool_calls: 2, usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 }, error: null,
    last_event_sequence: 100, first_available_event_sequence: 0, created_at: time, started_at: time, cancel_requested_at: status === 'cancelled' ? time : null,
    finished_at: status === 'running' ? null : time,
  };
}
function userMessage(runId = 'run', sessionId = 'session'): MessageRecord {
  return { ...message('请帮我完成任务'), id: `user-${sessionId}-${runId}`, session_id: sessionId, run_id: runId, sequence: 1, role: 'user', origin: 'user', step_id: null };
}
function toolCall(id: string, name: string, sequence: number, text = '先读取必要信息', runId = 'run', sessionId = 'session'): MessageRecord {
  return { ...message(text), id, session_id: sessionId, run_id: runId, sequence, step_id: `step-${id}`, content: [
    ...(text ? [{ type: 'text' as const, text }] : []),
    { type: 'tool_call', id: `call-${id}`, name, arguments: { skill_id: 'research' } },
  ] };
}
function toolResult(source: MessageRecord): MessageRecord {
  return { ...source, id: `result-${source.id}`, sequence: source.sequence + 1, role: 'tool', origin: 'tool', content: [{ type: 'tool_result', tool_call_id: `call-${source.id}`, content: '内部工具结果，仅在执行面板查看', is_error: false }] };
}
function finalAnswer(text = '**结论：** 任务已完成。', runId = 'run', sessionId = 'session'): MessageRecord {
  return { ...message(text), id: `final-${sessionId}-${runId}`, session_id: sessionId, run_id: runId, sequence: 6, step_id: 'final-step' };
}
function markdownFor(container: HTMLElement, id: string) {
  const block = container.querySelector(`[data-message-id="${id}"]`)!;
  return block.matches('.markdown') ? block : block.querySelector('.markdown')!;
}

describe('one assistant reply per run', () => {
  it('keeps generated text but warns when file reads failed, clearing the warning after OCR', () => {
    const read = toolCall('read', 'read_file', 2);
    const scan = toolCall('scan', 'ocr_file', 4);
    for (const item of [read, scan]) {
      const call = item.content.find(part => part.type === 'tool_call')!;
      call.arguments = { path: 'bill.pdf' };
    }
    const failure = toolResult(read);
    const part = failure.content.find(entry => entry.type === 'tool_result')!;
    part.is_error = true;
    const answer = finalAnswer('已生成回复');
    const props = { sessionId: 'session', running: false, runs: [runRecord('run', 'completed', answer)], onInspect: vi.fn() };
    const { rerender } = render(<MessageFeed {...props} messages={[userMessage(), read, failure, answer]} />);
    expect(screen.getByText('已生成回复')).toBeInTheDocument();
    expect(screen.getByText(/未成功读取文件/)).toBeInTheDocument();
    rerender(<MessageFeed {...props} messages={[userMessage(), read, failure, scan, toolResult(scan), answer]} />);
    expect(screen.queryByText(/未成功读取文件/)).not.toBeInTheDocument();
  });

  it('explains budget termination even without a completed response', () => {
    const run = runRecord('run', 'failed');
    run.error = { code: 'tool_limit_exceeded', message: 'limit reached', retryable: false, details: null };
    render(<MessageFeed runs={[run]} sessionId="session" messages={[userMessage()]} running={false} onInspect={vi.fn()} />);
    expect(screen.getByText(/整批均未执行/)).toBeInTheDocument();
  });

  it('groups intermediate explanations and two tool calls into a collapsible process beside one final answer', async () => {
    const user = userEvent.setup(); const copy = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined); const inspect = vi.fn();
    const load = toolCall('load', 'skill_load', 2, '我先加载 Skill 说明。'); const read = toolCall('read', 'skill_read_resource', 4, '接下来读取参考资料。'); const answer = finalAnswer();
    const run = runRecord('run', 'completed', answer);
    const { container } = render(<MessageFeed messages={[userMessage(), load, toolResult(load), read, toolResult(read), answer]} sessionId="session" running={false} runs={[run]} onInspect={inspect} />);
    const replies = container.querySelectorAll('article.message-assistant'); expect(replies).toHaveLength(1);
    const reply = replies[0] as HTMLElement; expect(reply).toHaveAttribute('data-run-id', 'run'); expect(reply.querySelectorAll('.agent-avatar')).toHaveLength(1); expect(reply.querySelectorAll('.message-meta time')).toHaveLength(1);
    const process = reply.querySelector('details.run-process') as HTMLDetailsElement; expect(process).not.toBeNull(); expect(process.open).toBe(false);
    expect(within(process).getByText('我先加载 Skill 说明。')).not.toBeVisible(); expect(within(process).getByText('接下来读取参考资料。')).not.toBeVisible();
    expect(markdownFor(container, answer.id)).toBeVisible(); expect(within(reply).getAllByRole('button', { name: '复制回复' })).toHaveLength(1);
    await user.click(screen.getByRole('button', { name: '复制回复' })); expect(copy).toHaveBeenCalledWith('**结论：** 任务已完成。');
    expect(copy.mock.calls[0][0]).not.toContain('加载 Skill'); expect(copy.mock.calls[0][0]).not.toContain('参考资料');
    await user.click(process.querySelector('summary')!); expect(within(process).getByText(/skill_load/)).toBeVisible(); expect(within(process).getByText(/skill_read_resource/)).toBeVisible();
    expect(reply).not.toHaveTextContent('内部工具结果，仅在执行面板查看');
    await user.click(within(reply).getByRole('button', { name: '查看执行' })); expect(inspect).toHaveBeenLastCalledWith('run');
  });

  it('keeps separate runs and session/run identities from being mixed together', async () => {
    const user = userEvent.setup(); const inspect = vi.fn(); const first = finalAnswer('第一轮回答', 'run-one'); const second = finalAnswer('第二轮回答', 'run-two');
    const otherSession = finalAnswer('另一会话的回答', 'run-one', 'another-session');
    const { container } = render(<MessageFeed messages={[userMessage('run-one'), first, userMessage('run-two'), second, otherSession]} sessionId={null} running={false}
      runs={[runRecord('run-one', 'completed', first), runRecord('run-two', 'completed', second), runRecord('run-one', 'completed', otherSession, 'another-session')]} onInspect={inspect} />);
    const replies = [...container.querySelectorAll('article.message-assistant')] as HTMLElement[]; expect(replies).toHaveLength(3);
    expect(replies.map(reply => reply.textContent)).toEqual([expect.stringContaining('第一轮回答'), expect.stringContaining('第二轮回答'), expect.stringContaining('另一会话的回答')]);
    expect(replies[0]).not.toHaveTextContent('第二轮回答'); expect(replies[0]).not.toHaveTextContent('另一会话的回答');
    await user.click(within(replies[1]).getByRole('button', { name: '查看执行' })); expect(inspect).toHaveBeenLastCalledWith('run-two');
    await user.click(within(replies[0]).getByRole('button', { name: '查看执行' })); expect(inspect).toHaveBeenLastCalledWith('run-one');
  });

  it('keeps one stable assistant container as streamed explanations become tools and then a final answer', () => {
    const inspect = vi.fn(); const active = runRecord('run', 'running'); const prompt = userMessage();
    const streamed = { ...message('先读取', true), id: 'load', sequence: 2 };
    const renderFeed = (messages: MessageRecord[], run = active) => <MessageFeed messages={[prompt, ...messages]} sessionId="session" running={run.status === 'running'} activeRunId={run.status === 'running' ? run.id : null} currentRun={run} runs={[run]} onInspect={inspect} />;
    const { container, rerender } = render(renderFeed([streamed])); const original = container.querySelector('article.message-assistant'); expect(original).not.toBeNull();
    const load = toolCall('load', 'skill_load', 2, '先读取说明'); const read = toolCall('read', 'skill_read_resource', 4, '读取参考资料');
    rerender(renderFeed([load, toolResult(load), { ...message('正在继续', true), id: 'read', sequence: 4 }]));
    expect(container.querySelectorAll('article.message-assistant')).toHaveLength(1); expect(container.querySelector('article.message-assistant')).toBe(original);
    expect(container.querySelector('details.run-process')).toHaveAttribute('open');
    const answer = finalAnswer('**结论：** 完成'); const streamingAnswer = { ...answer, content: [], status: 'streaming' as const, draft: { text_blocks: [{ index: 0, text: '**结论：** 完成' }], tool_calls: [] } };
    rerender(renderFeed([load, toolResult(load), read, toolResult(read), streamingAnswer])); expect(container.querySelector('article.message-assistant')).toBe(original);
    expect(markdownFor(container, answer.id)).toHaveTextContent('结论： 完成');
    rerender(renderFeed([load, toolResult(load), read, toolResult(read), answer], runRecord('run', 'completed', answer)));
    expect(container.querySelectorAll('article.message-assistant')).toHaveLength(1); expect(container.querySelector('article.message-assistant')).toBe(original);
    expect(container.querySelector('details.run-process')).not.toHaveAttribute('open'); expect(screen.getAllByRole('button', { name: '复制回复' })).toHaveLength(1);
  });

  it('retains a partial answer after cancellation and copies only that answer', async () => {
    const user = userEvent.setup(); const copy = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined);
    const load = toolCall('load', 'skill_load', 2, '准备分析'); const partial: MessageRecord = { ...finalAnswer(), content: [], draft: { text_blocks: [{ index: 0, text: '只生成了一半' }], tool_calls: [] }, status: 'partial', context_eligible: false, completed_at: null };
    const cancelled = runRecord('run', 'cancelled');
    const { container } = render(<MessageFeed messages={[userMessage(), load, toolResult(load), partial]} sessionId="session" running={false} currentRun={cancelled} runs={[cancelled]} onInspect={vi.fn()} />);
    expect(container.querySelectorAll('article.message-assistant')).toHaveLength(1); expect(screen.getByText('只生成了一半')).toBeVisible();
    expect(container.querySelector('article.message-assistant')).toHaveTextContent(/未完成|已停止/);
    await user.click(screen.getByRole('button', { name: '复制回复' })); expect(copy).toHaveBeenCalledWith('只生成了一半');
  });

  it.each([['tool_not_started', '未执行'], ['tool_outcome_unknown', '结果未确认']])('keeps a tool-only cancelled run with runtime %s distinct from a successful answer', async (code, label) => {
    const user = userEvent.setup(); const load = toolCall('load', 'skill_load', 2, ''); const cancelled = runRecord('run', 'cancelled');
    const result: MessageRecord = { ...toolResult(load), origin: 'runtime', content: [{ type: 'tool_result', tool_call_id: 'call-load', content: JSON.stringify({ code, message: '任务停止' }), is_error: true }] };
    const { container } = render(<MessageFeed messages={[userMessage(), load, result]} sessionId="session" running={false} currentRun={cancelled} runs={[cancelled]} onInspect={vi.fn()} />);
    const reply = container.querySelector('article.message-assistant')!; expect(reply).toHaveTextContent(/已停止|未完成/);
    expect(reply).not.toHaveTextContent('已完成'); expect(reply).not.toHaveTextContent('结果已生成'); expect(reply).not.toHaveTextContent('成功');
    expect(screen.queryByRole('button', { name: '复制回复' })).not.toBeInTheDocument();
    const process = reply.querySelector('details.run-process')!; await user.click(process.querySelector('summary')!);
    expect(within(process as HTMLElement).getByText(label)).toBeVisible();
    expect(screen.getByRole('button', { name: '查看执行' })).toBeInTheDocument();
  });
});

it('groups historical runs when run metadata has not been paginated into the workspace yet', () => {
  const load = toolCall('load', 'skill_load', 2, '历史中的加载说明'); const answer = finalAnswer('可回看的历史回答');
  const { container } = render(<MessageFeed messages={[userMessage(), load, toolResult(load), answer]} sessionId="session" running={false} onInspect={vi.fn()} />);
  expect(container.querySelectorAll('article.message-assistant')).toHaveLength(1);
  expect(screen.getByText('可回看的历史回答')).toBeVisible(); expect(screen.getAllByRole('button', { name: '复制回复' })).toHaveLength(1);
  expect(container.querySelector('details.run-process')).not.toHaveAttribute('open');
});

it('keeps one placeholder when a queued run is cancelled before any assistant message exists', () => {
  const queued = runRecord('run', 'queued'); const cancelled = { ...queued, status: 'cancelled' as const, finished_at: time, cancel_requested_at: time };
  const { container, rerender } = render(<MessageFeed messages={[userMessage()]} sessionId="session" running currentRun={queued} activeRunId="run" onInspect={vi.fn()} />);
  const placeholder = container.querySelector('article.message-assistant'); expect(placeholder).not.toBeNull(); expect(placeholder).toHaveTextContent('Agent 正在执行任务');
  expect(screen.queryByRole('button', { name: '复制回复' })).not.toBeInTheDocument();
  rerender(<MessageFeed messages={[userMessage()]} sessionId="session" running={false} currentRun={cancelled} activeRunId={null} onInspect={vi.fn()} />);
  expect(container.querySelectorAll('article.message-assistant')).toHaveLength(1); expect(container.querySelector('article.message-assistant')).toBe(placeholder);
  expect(placeholder).toHaveTextContent('已停止'); expect(placeholder).toHaveTextContent('尚未生成最终回答'); expect(placeholder).not.toHaveTextContent('已完成');
  expect(screen.queryByRole('button', { name: '复制回复' })).not.toBeInTheDocument();
});

it('locates a searched message inside a collapsed execution process', () => {
  const scroll = vi.fn();
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: scroll });
  const intermediate = { ...message('检索关键词'), id: 'intermediate', content: [{ type: 'text' as const, text: '检索关键词' }, { type: 'tool_call' as const, id: 'call', name: 'echo', arguments: {} }] };
  const final = { ...message('最终结论'), id: 'final', sequence: 3 };
  const { container } = render(<MessageFeed messages={[intermediate, final]} sessionId="session" running={false} onInspect={vi.fn()} searchTarget={{ id: 'intermediate', token: 1 }} />);
  expect(container.querySelector('details')).toHaveAttribute('open');
  expect(container.querySelector('[data-search-match]')).toHaveAttribute('data-message-id', 'intermediate');
  expect(scroll).toHaveBeenCalledWith({ block: 'center' });
});
