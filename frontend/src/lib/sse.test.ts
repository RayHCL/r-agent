import { afterEach, describe, expect, it, vi } from 'vitest';
import { streamRun } from './sse';
import type { PersistentEvent, PersistentEventPayload } from './types';

afterEach(() => vi.unstubAllGlobals());
const usage = { input_tokens: null, output_tokens: null, total_tokens: null };
function event(sequence = 0, payload: PersistentEventPayload = { type: 'agent.queued', input_message_id: 'input' }): PersistentEvent {
  return { run_id: 'run', session_id: 'session', request_id: 'req', sequence, step_id: null, message_id: null, created_at: '2026-10-26T00:00:00Z', event: payload };
}
function frame(value: PersistentEvent, newline = '\n') {
  return [`id: ${value.run_id}:${value.sequence}`, `event: ${value.event.type}`, `data: ${JSON.stringify(value)}`, '', ''].join(newline);
}
function response(chunks: Uint8Array[]) {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(new ReadableStream({ start(controller) { chunks.forEach(chunk => controller.enqueue(chunk)); controller.close(); } }), { headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } })));
}
const encode = (text: string) => new TextEncoder().encode(text);
function options() { return { signal: new AbortController().signal, onEvent: vi.fn(), onOpen: vi.fn() }; }

describe('SSE transport', () => {
  it('decodes run-scoped sandbox status and rejects invalid lifecycle payloads', async () => {
    const value = event(0, { type: 'sandbox.status', lease_id: 'lease', sandbox_id: 'sandbox', status: 'released', duration_ms: 2500, error: null });
    response([encode(frame(value))]);
    const callbacks = options();
    await expect(streamRun('run', callbacks)).resolves.toBe('disconnected');
    expect(callbacks.onEvent).toHaveBeenCalledExactlyOnceWith(value);
    for (const invalid of [
      { ...value, step_id: 'step' },
      { ...value, event: { ...value.event, duration_ms: -1 } },
      { ...value, event: { ...value.event, status: 'deleted-maybe' } },
    ]) {
      response([encode(frame(invalid as PersistentEvent))]);
      await expect(streamRun('run', options())).rejects.toMatchObject({ code: 'invalid_event' });
    }
  });
  it('handles individual UTF-8 bytes, split CRLF, comments and multiple events', async () => {
    const first = event();
    const second = event(1, { type: 'agent.started', model: '中文模型', protocol: 'openai_chat', max_steps: null });
    const terminal = event(2, { type: 'agent.cancelled', reason: 'user_requested', steps: 0, tool_calls: 0, usage, duration_ms: 1 });
    const bytes = encode(': heartbeat\r\n\r\n' + frame(first, '\r\n') + frame(second, '\r\n') + frame(terminal, '\r\n'));
    response(Array.from(bytes, byte => Uint8Array.of(byte)));
    const callbacks = options();
    await expect(streamRun('run', callbacks)).resolves.toBe('terminal');
    expect(callbacks.onEvent.mock.calls.map(([value]) => value)).toEqual([first, second, terminal]);
    expect(callbacks.onOpen).toHaveBeenCalledOnce();
  });

  it('combines multiline data fields with newline separators', async () => {
    const value = event();
    response([encode(`id: run:0\nevent: agent.queued\n${JSON.stringify(value, null, 2).split('\n').map(line => `data: ${line}`).join('\n')}\n\n`)]);
    const callbacks = options();
    await expect(streamRun('run', callbacks)).resolves.toBe('disconnected');
    expect(callbacks.onEvent).toHaveBeenCalledExactlyOnceWith(value);
  });

  it.each(['', '\n'])('never delivers a partial frame at EOF (suffix %j)', async suffix => {
    response([encode(frame(event()) + frame(event(1)).trimEnd() + suffix)]);
    const callbacks = options();
    await expect(streamRun('run', callbacks)).resolves.toBe('disconnected');
    expect(callbacks.onEvent).toHaveBeenCalledExactlyOnceWith(event());
  });

  it('reconnects with Last-Event-ID and handles already consumed terminal stream', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(null, { status: 204 })));
    const callbacks = options();
    await expect(streamRun('run', { ...callbacks, after: 17 })).resolves.toBe('consumed');
    expect(fetch).toHaveBeenCalledWith('/api/runs/run/events', expect.objectContaining({ headers: expect.objectContaining({ 'Last-Event-ID': 'run:17', Accept: 'text/event-stream' }) }));
    expect(callbacks.onEvent).not.toHaveBeenCalled();
    expect(callbacks.onOpen).toHaveBeenCalledOnce();
  });

  it('omits cursor on complete replay', async () => {
    response([]);
    await streamRun('run', { ...options(), after: -1 });
    expect(vi.mocked(fetch).mock.calls[0][1]?.headers).not.toHaveProperty('Last-Event-ID');
  });

  it.each([
    ['other run', frame({ ...event(), run_id: 'other' })],
    ['mismatched id', frame(event()).replace('id: run:0', 'id: run:1')],
    ['mismatched event name', frame(event()).replace('event: agent.queued', 'event: agent.completed')],
    ['unsafe sequence', frame({ ...event(), sequence: Number.MAX_SAFE_INTEGER + 1 })],
    ['missing required scope', frame({ ...event(), step_id: undefined } as unknown as PersistentEvent)],
    ['unknown event', frame({ ...event(), event: { type: 'surprise' } } as unknown as PersistentEvent)],
    ['bad JSON', 'id: run:0\nevent: agent.queued\ndata: nope\n\n'],
    ['missing data field', frame({ ...event(), event: { type: 'agent.queued' } } as unknown as PersistentEvent)],
  ])('rejects %s without notifying the projection', async (_name, text) => {
    response([encode(text)]);
    const callbacks = options();
    await expect(streamRun('run', callbacks)).rejects.toMatchObject({ code: 'invalid_event' });
    expect(callbacks.onEvent).not.toHaveBeenCalled();
  });

  it('preserves HTTP replay error metadata', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ error: { code: 'event_history_expired', message: 'History expired.', retryable: false } }), { status: 410 })));
    await expect(streamRun('run', options())).rejects.toMatchObject({ status: 410, code: 'event_history_expired' });
  });

  it('rejects an HTML success response instead of treating it as a disconnected stream', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('<html>SPA fallback</html>', { headers: { 'Content-Type': 'text/html' } })));
    await expect(streamRun('run', options())).rejects.toMatchObject({ code: 'invalid_response' });
  });

  it('does not issue a backend cancellation when local reading is aborted', async () => {
    const controller = new AbortController();
    response([encode(frame(event()) + frame(event(1)))]);
    const onEvent = vi.fn(() => controller.abort());
    await expect(streamRun('run', { signal: controller.signal, onEvent })).rejects.toMatchObject({ name: 'AbortError' });
    expect(fetch).toHaveBeenCalledOnce();
    expect(onEvent).toHaveBeenCalledOnce();
  });

  it('does not swallow projection errors or deliver later events', async () => {
    response([encode(frame(event()) + frame(event(1)))]);
    const failure = new Error('cannot apply');
    const onEvent = vi.fn(() => { throw failure; });
    await expect(streamRun('run', { ...options(), onEvent })).rejects.toBe(failure);
    expect(onEvent).toHaveBeenCalledOnce();
  });

  it('keeps only fully dispatched events when the connection fails mid-frame', async () => {
    let pulls = 0;
    const stream = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (pulls++ === 0) controller.enqueue(encode(frame(event()) + 'id: run:1\nevent: agent.started\ndata: {'));
        else controller.error(new Error('private upstream socket details'));
      },
    });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(stream, { headers: { 'Content-Type': 'text/event-stream' } })));
    const callbacks = options();
    await expect(streamRun('run', callbacks)).rejects.toMatchObject({ code: 'network_error', retryable: true });
    expect(callbacks.onEvent).toHaveBeenCalledExactlyOnceWith(event());
    // The retry cursor belongs to the applied view, never the incomplete id: line.
    response([encode(frame(event(1, { type: 'agent.started', model: 'test', protocol: 'openai_chat', max_steps: 8 })))]);
    await expect(streamRun('run', { ...callbacks, after: 0 })).resolves.toBe('disconnected');
    expect(callbacks.onEvent.mock.calls.map(([value]) => value.sequence)).toEqual([0, 1]);
  });
});
