/**
 * Opt-in replay of an actual, already completed API run. This suite only reads
 * the capture file and renders React in jsdom: it never calls a model or opens
 * a browser, and is not a browser layout/visual check.
 *
 * R_AGENT_LIVE_CAPTURE=/absolute/path/capture.json npm test -- tests/live-skill-capture.test.tsx
 */
import { readFileSync } from 'node:fs';
import { fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeAll, describe, expect, it, vi } from 'vitest';
import { ExecutionPanel } from '../src/components/ExecutionPanel';
import { MessageFeed, messageText } from '../src/components/MessageFeed';
import { applyRunEvent, createRunView } from '../src/lib/projection';
import type { MessageRecord, PersistentEvent, RunRecord, RunView } from '../src/lib/types';

interface Capture {
  run: RunRecord;
  events: PersistentEvent[];
  messages: MessageRecord[];
  snapshot_checks: Record<string, boolean>;
  expected: { skill_id: string; instructions: string; resource_path: string; resource_content: string };
}
const capturePath = process.env.R_AGENT_LIVE_CAPTURE;
let capture: Capture;
function project(events: PersistentEvent[], initial?: RunView) {
  return events.reduce(applyRunEvent, initial ?? createRunView(capture.run.id));
}
function orderedMessages(view: RunView) { return Object.values(view.messages).sort((a, b) => a.sequence - b.sequence); }
function panel(view: RunView) {
  return <ExecutionPanel run={capture.run} view={view} runs={[capture.run]} hasMore={false} onLoadMore={vi.fn()} onSelect={vi.fn()} onClose={vi.fn()} />;
}

describe.skipIf(!capturePath)('captured real-model progressive Skill run (component replay)', () => {
  beforeAll(() => { capture = JSON.parse(readFileSync(capturePath!, 'utf8')) as Capture; });

  it('projects the complete three-step run, both tool results, saved messages and usage', () => {
    expect(capture.run.status).toBe('completed'); expect(capture.run.steps).toBe(3); expect(capture.run.tool_calls).toBe(2);
    expect(capture.snapshot_checks).toEqual({ catalog_has_name: true, catalog_has_description: true, no_body_in_system: true, no_resource_path_in_system: true });
    expect(capture.events.map(event => event.sequence)).toEqual(Array.from({ length: capture.events.length }, (_, index) => index));
    expect(capture.events.every(event => event.run_id === capture.run.id && event.session_id === capture.run.session_id)).toBe(true);
    const view = project(capture.events);
    expect(view.status).toBe('completed'); expect(view.lastSequence).toBe(capture.run.last_event_sequence); expect(view.usage).toEqual(capture.run.usage);
    expect(Object.values(view.steps).map(step => [step.index, step.status])).toEqual([[1, 'completed'], [2, 'completed'], [3, 'completed']]);
    const tools = Object.values(view.tools); expect(tools.map(tool => [tool.name, tool.status])).toEqual([['skill_load', 'success'], ['skill_read_resource', 'success']]);
    expect(tools[0].arguments).toEqual({ skill_id: capture.expected.skill_id });
    const loaded = JSON.parse(tools[0].result!.content);
    expect(loaded.instructions).toBe(capture.expected.instructions); expect(loaded.files).toContainEqual(expect.objectContaining({ path: capture.expected.resource_path, kind: 'text' }));
    expect(tools[1].arguments).toEqual({ skill_id: capture.expected.skill_id, path: capture.expected.resource_path }); expect(tools[1].result?.content).toBe(capture.expected.resource_content);
    expect(orderedMessages(view).map(message => [message.id, message.role, message.content])).toEqual(capture.messages.map(message => [message.id, message.role, message.content]));
  });

  it('renders actual tool start/completion states, expandable parameters/results and final counters', () => {
    const toolStarts = capture.events.filter(event => event.event.type === 'tool.started');
    expect(toolStarts).toHaveLength(2);
    const loadStarted = project(capture.events.slice(0, toolStarts[0].sequence + 1));
    const { container, rerender } = render(panel(loadStarted));
    const loadCard = screen.getByText('skill_load').closest('details')!;
    expect(loadCard).toHaveAttribute('open'); expect(within(loadCard).getByText('执行中')).toBeVisible();
    expect(within(loadCard).getByText(JSON.stringify({ skill_id: capture.expected.skill_id }, null, 2), { normalizer: value => value })).toBeVisible();

    const readStarted = project(capture.events.slice(0, toolStarts[1].sequence + 1)); rerender(panel(readStarted));
    const readCard = screen.getByText('skill_read_resource').closest('details')!;
    expect(readCard).toHaveAttribute('open'); expect(within(readCard).getByText('执行中')).toBeVisible();
    expect(within(readCard).getByText(JSON.stringify({ skill_id: capture.expected.skill_id, path: capture.expected.resource_path }, null, 2), { normalizer: value => value })).toBeVisible();

    const finished = project(capture.events); rerender(panel(finished));
    expect(container.querySelector('.run-overview .status-pill')).toHaveTextContent('已完成');
    expect([...container.querySelectorAll('.step-title strong')].map(node => node.textContent)).toEqual(['步骤 1', '步骤 2', '步骤 3']);
    expect([...container.querySelectorAll('.step-title span')].every(node => node.textContent === '已完成')).toBe(true);
    expect([...container.querySelectorAll('.run-metrics strong')].map(node => node.textContent)).toEqual(['3', '2', capture.run.usage.total_tokens!.toLocaleString()]);
    expect(screen.getByText('本次运行选择的 Skill')).toBeInTheDocument(); expect(screen.getByText('结果已生成')).toBeInTheDocument();
    for (const tool of Object.values(finished.tools)) {
      const card = screen.getByText(tool.name).closest('details')!;
      if (!card.open) fireEvent.click(within(card).getByText(tool.name));
      expect(within(card).getByText('成功')).toBeVisible();
      const sections = card.querySelectorAll('pre'); expect(sections).toHaveLength(2);
      expect(sections[0].textContent).toBe(JSON.stringify(tool.arguments, null, 2)); expect(sections[1].textContent).toBe(tool.result!.content);
      expect(sections[0]).toBeVisible(); expect(sections[1]).toBeVisible();
    }
  });

  it('keeps one assistant reply from tool execution through final Markdown and duplicate/reconnect replays', async () => {
    const user = userEvent.setup(); const copy = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined); const inspect = vi.fn();
    const finalView = project(capture.events); const cut = Math.floor(capture.events.length / 2);
    const prefix = project(capture.events.slice(0, cut));
    const resumed = project(capture.events.slice(cut - 5), prefix);
    expect(resumed).toEqual(finalView);
    const duplicateReplay = project(capture.events, finalView); expect(duplicateReplay).toBe(finalView);
    expect(project(capture.events.flatMap(event => [event, event]))).toEqual(finalView);
    const finalMessage = finalView.messages[capture.run.output_message_id!];
    expect(finalMessage.status).toBe('completed'); expect(finalMessage.draft).toBeNull();
    expect(messageText(finalMessage)).toBe(capture.run.output!.message.content.filter(part => part.type === 'text').map(part => part.text).join('\n\n'));
    const content = (view: RunView) => {
      const current = { ...capture.run, status: view.status, ...(view.status === 'completed' ? {} : { output_message_id: null, output: null }) };
      return <>{panel(view)}<MessageFeed messages={orderedMessages(view)} sessionId={capture.run.session_id} running={view.status === 'running'} activeRunId={view.status === 'running' ? capture.run.id : null} currentRun={current} runs={[current]} view={view} onInspect={inspect} /></>;
    };
    const starts = capture.events.filter(event => event.event.type === 'tool.started');
    const { container, rerender } = render(content(project(capture.events.slice(0, starts[0].sequence + 1))));
    const originalReply = container.querySelector('article.message-assistant'); expect(originalReply).not.toBeNull();
    expect(container.querySelectorAll('article.message-assistant')).toHaveLength(1);
    expect(originalReply?.querySelector('details.run-process')).toHaveAttribute('open');
    rerender(content(project(capture.events.slice(0, starts[1].sequence + 1))));
    expect(container.querySelectorAll('article.message-assistant')).toHaveLength(1); expect(container.querySelector('article.message-assistant')).toBe(originalReply);
    rerender(content(finalView));
    const reply = container.querySelector('article.message-assistant') as HTMLElement;
    expect(reply).toBe(originalReply); expect(reply).toHaveAttribute('data-run-id', capture.run.id);
    expect(reply.querySelectorAll('.agent-avatar')).toHaveLength(1); expect(reply.querySelectorAll('.message-meta time')).toHaveLength(1);
    const process = reply.querySelector('details.run-process') as HTMLDetailsElement; expect(process.open).toBe(false);
    expect(process).toHaveTextContent('skill_load'); expect(process).toHaveTextContent('skill_read_resource');
    expect(within(reply).getAllByRole('button', { name: '复制回复' })).toHaveLength(1);
    await user.click(within(reply).getByRole('button', { name: '复制回复' })); expect(copy).toHaveBeenCalledWith(messageText(finalMessage));
    await user.click(within(reply).getByRole('button', { name: '查看执行' })); expect(inspect).toHaveBeenCalledWith(capture.run.id);
    const bodyForFinal = () => {
      const block = container.querySelector(`[data-message-id="${finalMessage.id}"]`)!;
      return block.matches('.markdown') ? block : block.querySelector('.markdown')!;
    };
    const body = bodyForFinal();
    expect(body.querySelector('strong')).toHaveTextContent('结论：'); expect(body.querySelectorAll('ol > li')).toHaveLength(3);
    expect([...body.querySelectorAll('ol > li > p > strong:first-child, ol > li > strong:first-child')].map(node => node.textContent)).toEqual(expect.arrayContaining(['验证会话持久化', '验证工具调用', '验证主动停止']));
    expect(body.textContent).not.toContain('**');
    const markup = body.innerHTML;
    const renderedIds = [...container.querySelectorAll('[data-message-id]')].map(node => node.getAttribute('data-message-id'));
    expect(new Set(renderedIds).size).toBe(renderedIds.length); expect(renderedIds).toHaveLength(orderedMessages(finalView).filter(message => message.role !== 'tool').length);
    rerender(content(resumed)); rerender(content(duplicateReplay));
    expect(bodyForFinal().innerHTML).toBe(markup);
    expect(container.querySelectorAll('article.message-assistant')).toHaveLength(1); expect(container.querySelector('article.message-assistant')).toBe(originalReply);
    expect(container.querySelectorAll('[data-message-id]')).toHaveLength(renderedIds.length); expect(container.querySelectorAll('.tool-card')).toHaveLength(2);
  });
});
