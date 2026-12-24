import { ApiError, fetchApi, isRecord, responseError } from './api';
import type { PersistentEvent } from './types';

const terminalEvents = new Set(['agent.completed', 'agent.error', 'agent.cancelled', 'agent.interrupted']);

function invalidEvent(): never {
  throw new ApiError('收到不完整或无法识别的执行事件，请重新加载执行记录。', 0, 'invalid_event');
}
const identifier = (value: unknown): value is string => typeof value === 'string' && value.length > 0;
const integer = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
const nullableId = (value: unknown) => value === null || identifier(value);
const usage = (value: unknown) => isRecord(value) && ['input_tokens', 'output_tokens', 'total_tokens'].every(key => value[key] === null || integer(value[key]));
const errorDetail = (value: unknown) => isRecord(value) && typeof value.code === 'string' && typeof value.message === 'string' && typeof value.retryable === 'boolean';
const protocol = (value: unknown) => ['openai_chat', 'openai_responses', 'anthropic_messages'].includes(String(value));

function contentPart(value: unknown): boolean {
  if (!isRecord(value)) return false;
  if (value.type === 'text') return typeof value.text === 'string';
  if (value.type === 'tool_call') return identifier(value.id) && identifier(value.name) && isRecord(value.arguments);
  if (value.type === 'tool_result') return identifier(value.tool_call_id) && typeof value.content === 'string' && typeof value.is_error === 'boolean';
  return false;
}

function message(value: unknown): boolean {
  if (!isRecord(value) || !identifier(value.id) || !identifier(value.run_id) || !identifier(value.session_id) || !integer(value.sequence) || value.sequence < 1 || !nullableId(value.step_id)) return false;
  if (!['user', 'assistant', 'tool'].includes(String(value.role)) || !['user', 'model', 'tool', 'runtime'].includes(String(value.origin)) || typeof value.context_eligible !== 'boolean') return false;
  if (typeof value.created_at !== 'string' || typeof value.updated_at !== 'string' || !Array.isArray(value.content) || !value.content.every(contentPart)) return false;
  if (value.status === 'completed') return value.content.length > 0 && value.draft === null && typeof value.completed_at === 'string';
  if (value.status !== 'streaming' && value.status !== 'partial') return false;
  if (value.role !== 'assistant' || value.content.length !== 0 || value.context_eligible !== false || !isRecord(value.draft)) return false;
  if ((value.status === 'streaming' && value.completed_at !== null) || (value.status === 'partial' && typeof value.completed_at !== 'string')) return false;
  const { text_blocks: text, tool_calls: calls } = value.draft;
  return Array.isArray(text) && text.every(block => isRecord(block) && integer(block.index) && typeof block.text === 'string') &&
    Array.isArray(calls) && calls.every(call => isRecord(call) && integer(call.index) && (call.id === null || typeof call.id === 'string') && (call.name === null || typeof call.name === 'string') && typeof call.arguments_text === 'string');
}

function output(value: unknown): boolean {
  return isRecord(value) && isRecord(value.message) && value.message.role === 'assistant' && Array.isArray(value.message.content) && value.message.content.length > 0 && value.message.content.every(contentPart) &&
    ['stop', 'tool_calls', 'length', 'content_filter', 'other'].includes(String(value.finish_reason)) && usage(value.usage);
}

function validPayload(value: Record<string, unknown>): boolean {
  const step = integer(value.step_index) && value.step_index >= 1;
  const duration = integer(value.duration_ms);
  const tool = identifier(value.tool_call_id) && identifier(value.name);
  const summary = integer(value.steps) && integer(value.tool_calls) && usage(value.usage) && duration;
  switch (value.type) {
    case 'sandbox.status': return identifier(value.lease_id) && nullableId(value.sandbox_id)
      && ['creating', 'running', 'releasing', 'released', 'failed', 'unknown'].includes(String(value.status))
      && duration && (value.error === null || errorDetail(value.error));
    case 'agent.queued': return identifier(value.input_message_id);
    case 'agent.started': return identifier(value.model) && protocol(value.protocol) && (value.max_steps === null || (integer(value.max_steps) && value.max_steps >= 1));
    case 'message.created': return message(value.message);
    case 'message.updated': return message(value.message) && isRecord(value.message) && value.message.status !== 'streaming';
    case 'agent.step.started': return step;
    case 'text.delta': return integer(value.index) && typeof value.delta === 'string';
    case 'tool_call.delta': return integer(value.index) && (value.id === null || typeof value.id === 'string') && (value.name === null || typeof value.name === 'string') && typeof value.arguments_delta === 'string';
    case 'tool.started': return tool && isRecord(value.arguments);
    case 'tool.completed': return tool && ['success', 'error'].includes(String(value.status)) && isRecord(value.result) && value.result.type === 'tool_result' && contentPart(value.result) && value.result.tool_call_id === value.tool_call_id && duration && (value.error === null || errorDetail(value.error));
    case 'tool.skipped': return tool && ['run_cancelled', 'run_failed', 'executor_lost'].includes(String(value.reason));
    case 'tool.interrupted': return tool && value.outcome === 'unknown' && ['run_cancelled', 'run_failed', 'executor_lost'].includes(String(value.reason));
    case 'agent.step.completed': return step && output(value.output) && identifier(value.assistant_message_id) && Array.isArray(value.tool_result_message_ids) && value.tool_result_message_ids.every(identifier) && duration;
    case 'agent.step.failed':
    case 'agent.step.interrupted': return step && errorDetail(value.error) && duration;
    case 'agent.step.cancelled': return step && duration;
    case 'agent.cancel_requested': return value.reason === 'user_requested';
    case 'agent.completed': return summary && value.steps !== 0 && identifier(value.output_message_id) && output(value.output);
    case 'agent.error':
    case 'agent.interrupted': return summary && errorDetail(value.error);
    case 'agent.cancelled': return summary && value.reason === 'user_requested';
    default: return false;
  }
}

function decodeEvent(data: string, id: string | undefined, name: string | undefined, runId: string): PersistentEvent {
  let value: unknown;
  try { value = JSON.parse(data); } catch { return invalidEvent(); }
  if (!isRecord(value) || value.run_id !== runId || !identifier(value.request_id) || !identifier(value.session_id) || !integer(value.sequence) || typeof value.created_at !== 'string' || !nullableId(value.step_id) || !nullableId(value.message_id) || !isRecord(value.event)) return invalidEvent();
  if (id !== `${runId}:${value.sequence}` || name !== value.event.type || !validPayload(value.event)) return invalidEvent();
  const type = String(value.event.type);
  if (type.startsWith('message.')) {
    const record = value.event.message;
    if (!isRecord(record) || record.id !== value.message_id || record.run_id !== runId || record.session_id !== value.session_id || record.step_id !== value.step_id) return invalidEvent();
  } else {
    const isRunEvent = type === 'sandbox.status' || type.startsWith('agent.') && !type.startsWith('agent.step.');
    const needsMessage = ['text.delta', 'tool_call.delta', 'tool.completed', 'tool.skipped', 'tool.interrupted'].includes(type);
    if ((value.step_id === null) !== isRunEvent || (value.message_id !== null) !== needsMessage) return invalidEvent();
  }
  return value as unknown as PersistentEvent;
}

export interface StreamRunOptions {
  after?: number;
  signal: AbortSignal;
  onEvent: (event: PersistentEvent) => void;
  onOpen?: () => void;
}

/** One read-only SSE connection. Retry and projection cursor ownership stay with the caller. */
export async function streamRun(runId: string, options: StreamRunOptions): Promise<'terminal' | 'consumed' | 'disconnected'> {
  const { after, signal, onEvent, onOpen } = options;
  if (after !== undefined && (!Number.isSafeInteger(after) || after < -1)) throw new ApiError('重连事件序号无效。', 0, 'invalid_event_cursor');
  const headers: Record<string, string> = { Accept: 'text/event-stream' };
  if (after !== undefined && after >= 0) headers['Last-Event-ID'] = `${runId}:${after}`;
  const response = await fetchApi(`/runs/${encodeURIComponent(runId)}/events`, { headers, signal, cache: 'no-store' });
  if (!response.ok) throw await responseError(response);
  if (response.status === 204) { onOpen?.(); return 'consumed'; }
  if (!response.headers.get('content-type')?.toLowerCase().startsWith('text/event-stream') || !response.body) {
    throw new ApiError('后端未返回事件流，请检查 API 地址和代理配置。', response.status, 'invalid_response');
  }
  onOpen?.();
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let line = '';
  let skipLf = false;
  let lines: string[] = [];
  let frameId: string | undefined;
  let frameName: string | undefined;
  let terminal = false;

  function processLine() {
    if (line === '') {
      if (lines.length > 0) {
        const event = decodeEvent(lines.join('\n'), frameId, frameName, runId);
        signal.throwIfAborted();
        onEvent(event);
        terminal = terminalEvents.has(event.event.type);
      }
      lines = []; frameId = undefined; frameName = undefined;
      return;
    }
    if (line.startsWith(':')) return;
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? '' : line.slice(colon + 1);
    if (value.startsWith(' ')) value = value.slice(1);
    if (field === 'data') lines.push(value);
    if (field === 'id') frameId = value;
    if (field === 'event') frameName = value;
  }

  function consume(chunk: string) {
    for (const character of chunk) {
      if (terminal) break;
      if (skipLf) { skipLf = false; if (character === '\n') continue; }
      if (character === '\r' || character === '\n') {
        processLine(); line = ''; skipLf = character === '\r';
      } else {
        line += character;
      }
    }
  }

  try {
    while (!terminal) {
      signal.throwIfAborted();
      let result: ReadableStreamReadResult<Uint8Array>;
      try { result = await reader.read(); } catch (error) {
        if (signal.aborted || (error instanceof Error && error.name === 'AbortError')) throw error;
        throw new ApiError('流式连接已中断，正在等待重新连接。', 0, 'network_error', null, true);
      }
      if (result.done) {
        consume(decoder.decode());
        // A frame must end with a blank line. Never promote EOF into a dispatch.
        return terminal ? 'terminal' : 'disconnected';
      }
      consume(decoder.decode(result.value, { stream: true }));
    }
    return 'terminal';
  } finally {
    // Closing the subscription does not call /cancel or change run execution.
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
