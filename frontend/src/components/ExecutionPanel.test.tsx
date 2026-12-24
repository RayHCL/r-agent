import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ExecutionPanel } from './ExecutionPanel';
import type { PersistentEvent, RunRecord, RunView, ToolView } from '../lib/types';
import { applyRunEvent, createRunView } from '../lib/projection';

describe('progressive Skill execution details', () => {
  it('distinguishes selected snapshots from load/read tool executions and displays their inputs/results', () => {
    const run: RunRecord = {
      id: 'run', session_id: 'session', request_id: 'request', input_message_id: 'input', context_cutoff_sequence: 1,
      status: 'running', config: { model: 'model', protocol: 'openai_chat', tools: [], skills: [{ id: 'research', name: 'research', digest: 'snapshot-digest' }], options: {}, max_steps: null },
      output_message_id: null, output: null, steps: 2, tool_calls: 2, usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 }, error: null,
      last_event_sequence: 10, first_available_event_sequence: 0, created_at: '2026-10-27T00:00:00Z', started_at: null, cancel_requested_at: null, finished_at: null,
    };
    const view: RunView = {
      runId: run.id, status: 'running', lastSequence: 10, messages: {}, usage: null, error: null,
      steps: { one: { id: 'one', index: 1, status: 'completed' }, two: { id: 'two', index: 2, status: 'running' } },
      tools: {
        load: { id: 'load', stepId: 'one', name: 'skill_load', status: 'success', arguments: { skill_id: 'research' },
          result: { type: 'tool_result', tool_call_id: 'load', content: '{"instructions":"先核对引用","files":[{"path":"references/guide.md"}]}', is_error: false } },
        read: { id: 'read', stepId: 'two', name: 'skill_read_resource', status: 'running', arguments: { skill_id: 'research', path: 'references/guide.md' } },
      },
    };
    const props = { run, view, runs: [run], hasMore: false, onLoadMore: vi.fn(), onSelect: vi.fn(), onClose: vi.fn() };
    const { rerender } = render(<ExecutionPanel {...props} />);
    expect(screen.getByText('本次运行选择的 Skill')).toBeInTheDocument(); expect(screen.getByTitle('snapshot-digest')).toHaveTextContent('research');
    fireEvent.click(screen.getByText('skill_load')); expect(screen.getByText(/"instructions":"先核对引用"/)).toBeVisible();
    expect(screen.getByText('skill_read_resource')).toBeInTheDocument(); expect(screen.getByText(/"path": "references\/guide.md"/)).toBeVisible();
    const completed: RunView = { ...view, tools: { ...view.tools, read: { ...view.tools.read, status: 'success', result: { type: 'tool_result', tool_call_id: 'read', content: '参考资源的完整内容', is_error: false } } } };
    rerender(<ExecutionPanel {...props} view={completed} />); fireEvent.click(screen.getByText('skill_read_resource'));
    expect(screen.getByText('参考资源的完整内容')).toBeVisible();
  });
});

const fileRun: RunRecord = {
  id: 'file-run', session_id: 'file-session', request_id: 'request', input_message_id: 'input', context_cutoff_sequence: 1,
  status: 'running', config: { model: 'model', protocol: 'openai_chat', tools: ['list_files', 'read_file', 'search_text'], options: {}, max_steps: null },
  output_message_id: null, output: null, steps: 1, tool_calls: 1, usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 }, error: null,
  last_event_sequence: 0, first_available_event_sequence: 0, created_at: '2026-10-27T00:00:00Z', started_at: null, cancel_requested_at: null, finished_at: null,
};
function filePanel(view: RunView) {
  return <ExecutionPanel run={fileRun} view={view} runs={[fileRun]} hasMore={false} onLoadMore={vi.fn()} onSelect={vi.fn()} onClose={vi.fn()} />;
}
function singleTool(name: string, content: string, error?: { code: string; message: string; retryable: boolean }): RunView {
  const tool: ToolView = { id: 'call', stepId: 'step', name, status: error ? 'error' : 'success', arguments: { path: 'notes.md' },
    result: { type: 'tool_result', tool_call_id: 'call', content, is_error: !!error }, ...(error ? { error } : {}) };
  return { ...createRunView(fileRun.id), status: 'running', steps: { step: { id: 'step', index: 1, status: 'running' } }, tools: { call: tool } };
}
function openTool(name: string) {
  const card = screen.getByText(name).closest('details')!; if (!card.open) fireEvent.click(screen.getByText(name)); return card;
}

describe('workspace file tool results', () => {
  it.each([
    { name: 'list_files', data: { entries: [{ path: 'notes.md', type: 'file', size_bytes: 64 }], next_cursor: 'next-page' } },
    { name: 'read_file', data: { path: 'notes.md', content: 'first line\nsecond line', size_bytes: 64, byte_offset: 0, next_offset: 22, bytes_read: 22, eof: false, truncation_reasons: ['byte_limit'] } },
    { name: 'ocr_file', data: { path: 'scan.pdf', content: '识别文字', page: 1, page_count: 2, eof: false, next_offset: 12, document_eof: false } },
    { name: 'search_text', data: { matches: [{ path: 'notes.md', line: 2, column: 1, byte_offset: 11, text: 'second line', text_truncated: false }], next_cursor: 'next-page', scanned_files: 1, scanned_bytes: 64, scanned_entries: 1 } },
  ])('formats the $name success envelope and marks partial output explicitly', ({ name, data }) => {
    const payload = { ok: true, data, truncated: true };
    render(filePanel(singleTool(name, JSON.stringify(payload)))); const card = openTool(name);
    expect(within(card).getByText('成功')).toBeVisible();
    expect(card.querySelectorAll('pre')[1].textContent).toBe(JSON.stringify(payload, null, 2));
    expect(within(card).getByRole('status')).toHaveTextContent('结果已截断'); expect(within(card).getByRole('status')).toHaveTextContent('缩小范围或分段读取');
  });
  it.each(['file_not_found', 'path_not_allowed'])('preserves %s in structured error data and shows its readable explanation', code => {
    const error = { code, message: code === 'file_not_found' ? '文件不存在。' : '无法访问工作目录之外的路径。', retryable: false };
    const payload = { ok: false, error, truncated: false };
    let view = createRunView(fileRun.id);
    const append = (event: PersistentEvent['event'], stepId: string | null = null) => { view = applyRunEvent(view, {
      run_id: fileRun.id, session_id: fileRun.session_id, request_id: 'request', sequence: view.lastSequence + 1, step_id: stepId, message_id: null, created_at: fileRun.created_at, event,
    }); };
    append({ type: 'agent.started', model: 'model', protocol: 'openai_chat', max_steps: null }); append({ type: 'agent.step.started', step_index: 1 }, 'step');
    append({ type: 'tool.started', tool_call_id: 'call', name: 'read_file', arguments: { path: 'missing.md' } }, 'step');
    append({ type: 'tool.completed', tool_call_id: 'call', name: 'read_file', status: 'error', result: { type: 'tool_result', tool_call_id: 'call', content: JSON.stringify(payload), is_error: true }, error, duration_ms: 3 }, 'step');
    expect(view.tools.call.error?.code).toBe(code); expect(view.tools.call.result?.is_error).toBe(true); render(filePanel(view));
    const card = openTool('read_file'); expect(within(card).getByText('失败')).toBeVisible(); expect(within(card).getByText(error.message)).toBeVisible();
    expect(card.querySelectorAll('pre')[1].textContent).toBe(JSON.stringify(payload, null, 2)); expect(card).toHaveTextContent(code); expect(within(card).queryByRole('status')).not.toBeInTheDocument();
  });
  it.each([
    ['mcp_files_read', '{"ok":true,"data":{"content":"remote"},"truncated":true}'],
    ['skill_load', '{"ok":true,"data":{"instructions":"skill"},"truncated":true}'],
    ['echo', 'ordinary text\n<script>not executed</script>'],
    ['read_file', '{"message":"unrecognized JSON","truncated":true}'],
    ['read_file', 'legacy plain text output'],
    ['search_text', '{"ok":false,"error":"unstructured error","truncated":false}'],
  ])('keeps unrelated/legacy output unchanged for %s', (name, content) => {
    render(filePanel(singleTool(name, content))); const card = openTool(name);
    expect(card.querySelectorAll('pre')[1].textContent).toBe(content); expect(card.querySelector('script')).toBeNull(); expect(within(card).queryByRole('status')).not.toBeInTheDocument();
  });
  it('keeps completed file results after another tool is interrupted and deduplicates resumed SSE events', () => {
    const success = JSON.stringify({ ok: true, data: { path: '.', entries: [{ path: 'notes.md', type: 'file' }] }, truncated: false });
    const event = (sequence: number, payload: PersistentEvent['event'], stepId: string | null = null): PersistentEvent => ({
      run_id: fileRun.id, session_id: fileRun.session_id, request_id: 'request', sequence, step_id: stepId, message_id: null, created_at: fileRun.created_at, event: payload,
    });
    const events: PersistentEvent[] = [
      event(0, { type: 'agent.queued', input_message_id: 'input' }),
      event(1, { type: 'agent.started', model: 'model', protocol: 'openai_chat', max_steps: null }),
      event(2, { type: 'agent.step.started', step_index: 1 }, 'step'),
      event(3, { type: 'tool.started', tool_call_id: 'listed', name: 'list_files', arguments: { path: '.' } }, 'step'),
      event(4, { type: 'tool.completed', tool_call_id: 'listed', name: 'list_files', status: 'success', result: { type: 'tool_result', tool_call_id: 'listed', content: success, is_error: false }, error: null, duration_ms: 4 }, 'step'),
      event(5, { type: 'tool.started', tool_call_id: 'reading', name: 'read_file', arguments: { path: 'notes.md' } }, 'step'),
      event(6, { type: 'agent.cancel_requested', reason: 'user_requested' }),
      event(7, { type: 'tool.interrupted', tool_call_id: 'reading', name: 'read_file', outcome: 'unknown', reason: 'run_cancelled' }, 'step'),
      event(8, { type: 'agent.step.cancelled', step_index: 1, duration_ms: 10 }, 'step'),
      event(9, { type: 'agent.cancelled', reason: 'user_requested', steps: 1, tool_calls: 2, usage: fileRun.usage, duration_ms: 10 }),
    ];
    const active = events.slice(0, 6).reduce(applyRunEvent, createRunView(fileRun.id)); const finished = events.reduce(applyRunEvent, createRunView(fileRun.id));
    const resumed = events.slice(4).reduce(applyRunEvent, active); expect(resumed).toEqual(finished); expect(events.reduce(applyRunEvent, finished)).toBe(finished);
    expect(finished.tools.listed.result?.content).toBe(success); expect(finished.tools.reading.status).toBe('interrupted');
    const { container, rerender } = render(filePanel(active)); const listed = openTool('list_files'); const previousText = listed.querySelectorAll('pre')[1].textContent;
    rerender(filePanel(resumed)); expect(container.querySelectorAll('.tool-card')).toHaveLength(2); expect(openTool('list_files').querySelectorAll('pre')[1].textContent).toBe(previousText);
    expect(within(openTool('list_files')).getByText('成功')).toBeVisible(); const interrupted = openTool('read_file'); expect(interrupted).toHaveTextContent('读取已中断，未获得完整结果。'); expect(interrupted).not.toHaveTextContent('外部操作可能已发生'); expect(interrupted).not.toHaveTextContent('成功');
    expect(container.querySelector('.run-overview .status-pill')).toHaveTextContent('已停止');
    rerender(filePanel(events.reduce(applyRunEvent, resumed))); expect(container.querySelectorAll('.tool-card')).toHaveLength(2); expect(openTool('list_files').querySelectorAll('pre')[1].textContent).toBe(previousText);
  });
});


it('keeps the uncertain external-effect notice for interrupted non-file tools', () => {
  const view = singleTool('mcp_service_update', ''); view.tools.call = { ...view.tools.call, status: 'interrupted', result: undefined };
  render(filePanel(view)); const card = openTool('mcp_service_update');
  expect(card).toHaveTextContent('执行结果未知，外部操作可能已发生。'); expect(card).not.toHaveTextContent('读取已中断');
});
