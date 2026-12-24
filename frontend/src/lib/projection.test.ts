import { describe, expect, it } from 'vitest';
import { applyRunEvent, createRunView } from './projection';
import type { MessageRecord, ModelOutput, PersistentEvent, PersistentEventPayload, RunView, ToolResultPart } from './types';

const time = '2026-10-26T00:00:00Z';
const usage = { input_tokens: 5, output_tokens: 3, total_tokens: 8 };
const error = { code: 'test_failure', message: 'A failure occurred.', retryable: false };
function message(id = 'assistant'): MessageRecord {
  return { id, session_id: 'session', run_id: 'run', sequence: 2, step_id: 'step', role: 'assistant', status: 'streaming', origin: 'model', content: [], draft: { text_blocks: [], tool_calls: [] }, context_eligible: false, created_at: time, updated_at: time, completed_at: null };
}
function event(sequence: number, payload: PersistentEventPayload, step_id: string | null = null, message_id: string | null = null): PersistentEvent {
  return { run_id: 'run', session_id: 'session', request_id: 'req', sequence, step_id, message_id, created_at: time, event: payload };
}
function apply(view: RunView, payload: PersistentEventPayload, stepId: string | null = null, messageId: string | null = null): RunView {
  return applyRunEvent(view, event(view.lastSequence + 1, payload, stepId, messageId));
}
function started(): RunView {
  let view = apply(createRunView('run'), { type: 'agent.queued', input_message_id: 'input' });
  view = apply(view, { type: 'agent.started', model: 'test', protocol: 'openai_chat', max_steps: 8 });
  view = apply(view, { type: 'agent.step.started', step_index: 1 }, 'step');
  return apply(view, { type: 'message.created', message: message() }, 'step', 'assistant');
}
const output: ModelOutput = { provider_response_id: null, message: { role: 'assistant', content: [{ type: 'text', text: '最终答案' }] }, finish_reason: 'stop', usage };

describe('event projection', () => {
  it('applies text once and replaces a streamed draft with the authoritative final message', () => {
    const initial = started();
    const delta = event(4, { type: 'text.delta', index: 0, delta: '中间内容' }, 'step', 'assistant');
    const streamed = applyRunEvent(initial, delta);
    expect(streamed.messages.assistant.draft?.text_blocks).toEqual([{ index: 0, text: '中间内容' }]);
    expect(initial.messages.assistant.draft?.text_blocks).toEqual([]);
    expect(applyRunEvent(streamed, delta)).toBe(streamed);
    const complete: MessageRecord = { ...message(), status: 'completed', draft: null, content: output.message.content, completed_at: time, context_eligible: true };
    const final = apply(streamed, { type: 'message.updated', message: complete }, 'step', 'assistant');
    expect(final.messages.assistant.content).toEqual([{ type: 'text', text: '最终答案' }]);
    expect(final.messages.assistant.draft).toBeNull();
    expect(streamed.messages.assistant.draft?.text_blocks[0].text).toBe('中间内容');
  });

  it('rejects gaps and wrong run IDs without advancing the applied cursor', () => {
    const view = started();
    expect(() => applyRunEvent(view, event(5, { type: 'agent.cancel_requested', reason: 'user_requested' }))).toThrow(expect.objectContaining({ code: 'event_sequence_gap' }));
    expect(() => applyRunEvent(view, { ...event(0, { type: 'agent.queued', input_message_id: 'input' }), run_id: 'other' })).toThrow(expect.objectContaining({ code: 'invalid_event' }));
    expect(view.lastSequence).toBe(3);
    expect(view.status).toBe('running');
  });

  it('treats replay duplicates as no-ops, including after terminal state', () => {
    const initial = createRunView('run');
    const queued = event(0, { type: 'agent.queued', input_message_id: 'input' });
    const cancelled = event(1, { type: 'agent.cancelled', reason: 'user_requested', steps: 0, tool_calls: 0, usage, duration_ms: 0 });
    const view = [queued, cancelled].reduce(applyRunEvent, initial);
    expect([queued, cancelled].reduce(applyRunEvent, view)).toBe(view);
    expect(view.status).toBe('cancelled');
  });

  it('assembles tool argument fragments and replaces id/name values', () => {
    let view = started();
    view = apply(view, { type: 'tool_call.delta', index: 0, id: '', name: '', arguments_delta: '{"text":' }, 'step', 'assistant');
    view = apply(view, { type: 'tool_call.delta', index: 0, id: 'call', name: 'echo', arguments_delta: '"hello"}' }, 'step', 'assistant');
    view = apply(view, { type: 'tool_call.delta', index: 0, id: null, name: null, arguments_delta: '' }, 'step', 'assistant');
    expect(view.messages.assistant.draft?.tool_calls).toEqual([{ index: 0, id: 'call', name: 'echo', arguments_text: '{"text":"hello"}' }]);
  });

  it('rejects content-index type changes and preserves previous draft', () => {
    const view = apply(started(), { type: 'text.delta', index: 0, delta: 'hello' }, 'step', 'assistant');
    expect(() => apply(view, { type: 'tool_call.delta', index: 0, id: 'call', name: 'echo', arguments_delta: '' }, 'step', 'assistant')).toThrow();
    expect(view.lastSequence).toBe(4);
    expect(view.messages.assistant.draft?.text_blocks[0].text).toBe('hello');
  });

  it('projects step and successful tool outcomes, then terminal usage', () => {
    let view = started();
    view = apply(view, { type: 'tool.started', tool_call_id: 'call', name: 'echo', arguments: { text: 'hello' } }, 'step');
    const result: ToolResultPart = { type: 'tool_result', tool_call_id: 'call', content: 'hello', is_error: false };
    view = apply(view, { type: 'tool.completed', tool_call_id: 'call', name: 'echo', status: 'success', result, error: null, duration_ms: 10 }, 'step', 'tool-message');
    view = apply(view, { type: 'agent.step.completed', step_index: 1, output, assistant_message_id: 'assistant', tool_result_message_ids: ['tool-message'], duration_ms: 100 }, 'step');
    view = apply(view, { type: 'agent.completed', output_message_id: 'assistant', output, steps: 1, tool_calls: 1, usage, duration_ms: 110 });
    expect(view.tools.call).toMatchObject({ status: 'success', arguments: { text: 'hello' }, result, durationMs: 10 });
    expect(view.steps.step).toMatchObject({ status: 'completed', durationMs: 100 });
    expect(view.status).toBe('completed');
    expect(view.usage).toEqual(usage);
    expect(view.messages.assistant.content).toEqual(output.message.content);
  });

  it('marks skipped and unknown tool outcomes distinctly, preserving canonical arguments', () => {
    let view = started();
    const calls: MessageRecord = { ...message(), status: 'completed', draft: null, context_eligible: true, completed_at: time, content: [
      { type: 'tool_call', id: 'first', name: 'write', arguments: { path: 'a.txt' } },
      { type: 'tool_call', id: 'second', name: 'echo', arguments: { text: 'hello' } },
    ] };
    view = apply(view, { type: 'message.updated', message: calls }, 'step', 'assistant');
    view = apply(view, { type: 'tool.started', tool_call_id: 'first', name: 'write', arguments: { path: 'a.txt' } }, 'step');
    view = apply(view, { type: 'agent.cancel_requested', reason: 'user_requested' });
    view = apply(view, { type: 'tool.interrupted', tool_call_id: 'first', name: 'write', outcome: 'unknown', reason: 'run_cancelled' }, 'step', 'result1');
    view = apply(view, { type: 'tool.skipped', tool_call_id: 'second', name: 'echo', reason: 'run_cancelled' }, 'step', 'result2');
    view = apply(view, { type: 'agent.step.cancelled', step_index: 1, duration_ms: 30 }, 'step');
    view = apply(view, { type: 'agent.cancelled', reason: 'user_requested', steps: 1, tool_calls: 1, usage, duration_ms: 40 });
    expect(view.tools.first).toMatchObject({ status: 'interrupted', error: { code: 'tool_outcome_unknown', retryable: false } });
    expect(view.tools.second).toMatchObject({ status: 'skipped', arguments: { text: 'hello' }, error: { code: 'tool_not_started' } });
    expect(view.status).toBe('cancelled');
    expect(view.steps.step.status).toBe('cancelled');
  });

  it('keeps cancelled partial draft visible and excluded from context', () => {
    let view = apply(started(), { type: 'text.delta', index: 0, delta: '尚未完成' }, 'step', 'assistant');
    const partial: MessageRecord = { ...view.messages.assistant, status: 'partial', completed_at: time };
    view = apply(view, { type: 'message.updated', message: partial }, 'step', 'assistant');
    expect(view.messages.assistant).toMatchObject({ status: 'partial', context_eligible: false, draft: { text_blocks: [{ index: 0, text: '尚未完成' }] } });
    expect(() => apply(view, { type: 'text.delta', index: 0, delta: 'bad' }, 'step', 'assistant')).toThrow();
  });

  it.each(['failed', 'interrupted'] as const)('projects %s step and run errors', status => {
    let view = started();
    view = apply(view, { type: status === 'failed' ? 'agent.step.failed' : 'agent.step.interrupted', step_index: 1, error, duration_ms: 12 }, 'step');
    view = apply(view, { type: status === 'failed' ? 'agent.error' : 'agent.interrupted', error, steps: 1, tool_calls: 0, usage, duration_ms: 15 });
    expect(view.status).toBe(status);
    expect(view.error).toEqual(error);
    expect(view.steps.step).toMatchObject({ status, error });
  });

  it('full replay and disconnect/reconnect replay produce the same state', () => {
    const events = [
      event(0, { type: 'agent.queued', input_message_id: 'input' }),
      event(1, { type: 'agent.started', model: 'test', protocol: 'openai_chat', max_steps: null }),
      event(2, { type: 'agent.step.started', step_index: 1 }, 'step'),
      event(3, { type: 'message.created', message: message() }, 'step', 'assistant'),
      event(4, { type: 'text.delta', index: 0, delta: '第一段' }, 'step', 'assistant'),
      event(5, { type: 'text.delta', index: 0, delta: '第二段' }, 'step', 'assistant'),
      event(6, { type: 'agent.completed', output_message_id: 'assistant', output, steps: 1, tool_calls: 0, usage, duration_ms: 100 }),
    ];
    const uninterrupted = events.reduce(applyRunEvent, createRunView('run'));
    const disconnected = events.slice(0, 5).reduce(applyRunEvent, createRunView('run'));
    const reconnected = events.slice(4).reduce(applyRunEvent, disconnected);
    expect(reconnected).toEqual(uninterrupted);
    expect(reconnected.messages.assistant.draft).toBeNull();
  });
});
