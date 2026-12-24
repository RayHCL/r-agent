import { ApiError } from './api';
import type { MessageRecord, PersistentEvent, RunView, StepView, ToolCallPart, ToolView } from './types';
import { TERMINAL_RUN_STATUSES } from './types';

export type { RunView, StepView, ToolView } from './types';

function invalid(message: string): never {
  throw new ApiError(message, 0, 'invalid_event', null, false);
}

export function createRunView(runId: string): RunView {
  return { runId, status: 'queued', lastSequence: -1, messages: {}, steps: {}, tools: {}, sandboxes: {}, usage: null, error: null };
}

function own<T>(map: Record<string, T>, id: string): T | undefined {
  return Object.hasOwn(map, id) ? map[id] : undefined;
}

function messageForDelta(view: RunView, event: PersistentEvent): MessageRecord {
  const message = event.message_id ? own(view.messages, event.message_id) : undefined;
  if (!message || message.status !== 'streaming' || !message.draft || message.step_id !== event.step_id) {
    return invalid('流式内容缺少对应的消息，无法继续合并。');
  }
  return { ...message, updated_at: event.created_at, draft: {
    text_blocks: message.draft.text_blocks.map(block => ({ ...block })),
    tool_calls: message.draft.tool_calls.map(call => ({ ...call })),
  } };
}

function knownToolCall(view: RunView, stepId: string, callId: string): ToolCallPart | undefined {
  for (const message of Object.values(view.messages)) {
    if (message.step_id !== stepId || message.role !== 'assistant') continue;
    const call = message.content.find(part => part.type === 'tool_call' && part.id === callId);
    if (call?.type === 'tool_call') return call;
  }
  return undefined;
}

/** Pure replay projection. A rejected event never changes the view or its cursor. */
export function applyRunEvent(view: RunView, event: PersistentEvent): RunView {
  if (event.run_id !== view.runId) return invalid('收到其他任务的事件，已停止合并。');
  if (!Number.isSafeInteger(event.sequence) || event.sequence < 0) return invalid('事件序号无效。');
  if (event.sequence <= view.lastSequence) return view;
  if (event.sequence !== view.lastSequence + 1) {
    throw new ApiError('事件序列不连续，需要重新读取执行记录。', 0, 'event_sequence_gap');
  }
  if (TERMINAL_RUN_STATUSES.has(view.status)) return invalid('任务结束后收到了额外事件。');
  const next: RunView = { ...view };
  const data = event.event;
  const stepId = event.step_id;
  if ((data.type.startsWith('agent.step.') || data.type.startsWith('tool.') || data.type === 'text.delta' || data.type === 'tool_call.delta') && !stepId) {
    return invalid('执行事件缺少步骤标识。');
  }
  switch (data.type) {
    case 'sandbox.status':
      next.sandboxes = { ...view.sandboxes, [data.lease_id]: { ...data, updatedAt: event.created_at } };
      break;
    case 'agent.queued': next.status = 'queued'; break;
    case 'agent.started': next.status = 'running'; break;
    case 'agent.cancel_requested': next.status = 'cancelling'; break;
    case 'message.created':
    case 'message.updated': {
      const message = data.message;
      if (message.run_id !== event.run_id || message.session_id !== event.session_id || message.id !== event.message_id || message.step_id !== event.step_id) {
        return invalid('消息与事件所属任务不一致。');
      }
      // Final messages replace streamed drafts; never append final text to deltas.
      next.messages = { ...view.messages, [message.id]: structuredClone(message) };
      break;
    }
    case 'text.delta': {
      const message = messageForDelta(view, event);
      const draft = message.draft!;
      if (!Number.isSafeInteger(data.index) || data.index < 0 || typeof data.delta !== 'string' || draft.tool_calls.some(call => call.index === data.index)) return invalid('文本增量内容无效。');
      let block = draft.text_blocks.find(item => item.index === data.index);
      if (!block) { block = { index: data.index, text: '' }; draft.text_blocks.push(block); }
      block.text += data.delta;
      draft.text_blocks.sort((a, b) => a.index - b.index);
      next.messages = { ...view.messages, [message.id]: message };
      break;
    }
    case 'tool_call.delta': {
      const message = messageForDelta(view, event);
      const draft = message.draft!;
      if (!Number.isSafeInteger(data.index) || data.index < 0 || typeof data.arguments_delta !== 'string' || draft.text_blocks.some(block => block.index === data.index)) return invalid('工具参数增量内容无效。');
      let call = draft.tool_calls.find(item => item.index === data.index);
      if (!call) { call = { index: data.index, id: null, name: null, arguments_text: '' }; draft.tool_calls.push(call); }
      // The backend normalizes id/name as current values, not text fragments.
      if (data.id !== null) call.id = data.id;
      if (data.name !== null) call.name = data.name;
      call.arguments_text += data.arguments_delta;
      draft.tool_calls.sort((a, b) => a.index - b.index);
      next.messages = { ...view.messages, [message.id]: message };
      break;
    }
    case 'agent.step.started': {
      if (!Number.isSafeInteger(data.step_index) || data.step_index < 1) return invalid('执行步骤序号无效。');
      next.steps = { ...view.steps, [stepId!]: { id: stepId!, index: data.step_index, status: 'running' } };
      break;
    }
    case 'agent.step.completed':
    case 'agent.step.failed':
    case 'agent.step.cancelled':
    case 'agent.step.interrupted': {
      const step = own(view.steps, stepId!);
      if (!step || step.index !== data.step_index) return invalid('找不到对应的执行步骤。');
      next.steps = { ...view.steps, [stepId!]: { ...step,
        status: data.type.slice('agent.step.'.length) as StepView['status'],
        durationMs: data.duration_ms, ...('error' in data ? { error: data.error } : {}),
      } };
      break;
    }
    case 'tool.started': {
      if (!own(view.steps, stepId!)) return invalid('找不到工具所属的执行步骤。');
      next.tools = { ...view.tools, [data.tool_call_id]: { id: data.tool_call_id, stepId: stepId!, name: data.name, status: 'running', arguments: data.arguments } };
      break;
    }
    case 'tool.completed': {
      const previous = own(view.tools, data.tool_call_id);
      if (!previous || previous.stepId !== stepId || data.result.tool_call_id !== data.tool_call_id) return invalid('工具执行结果缺少对应的调用。');
      next.tools = { ...view.tools, [data.tool_call_id]: { ...previous, status: data.status,
        result: data.result, durationMs: data.duration_ms, ...(data.error ? { error: data.error } : {}),
      } };
      break;
    }
    case 'tool.skipped':
    case 'tool.interrupted': {
      if (!own(view.steps, stepId!)) return invalid('找不到工具所属的执行步骤。');
      const previous = own(view.tools, data.tool_call_id);
      if (previous && previous.stepId !== stepId) return invalid('工具所属的执行步骤不一致。');
      const call = knownToolCall(view, stepId!, data.tool_call_id);
      const resultMessage = event.message_id ? own(view.messages, event.message_id) : undefined;
      const result = resultMessage?.content.find(part => part.type === 'tool_result' && part.tool_call_id === data.tool_call_id);
      const interrupted = data.type === 'tool.interrupted';
      next.tools = { ...view.tools, [data.tool_call_id]: {
        ...previous, id: data.tool_call_id, name: data.name, stepId: stepId!, status: interrupted ? 'interrupted' : 'skipped',
        ...(call ? { arguments: call.arguments } : {}),
        ...(result?.type === 'tool_result' ? { result } : {}),
        error: { code: interrupted ? 'tool_outcome_unknown' : 'tool_not_started',
          message: interrupted ? '执行结果未确认，外部操作可能已经发生。' : '任务已结束，此工具尚未开始执行。', retryable: false },
      } };
      break;
    }
    case 'agent.completed': {
      const message = own(view.messages, data.output_message_id);
      if (!message || message.role !== 'assistant') return invalid('最终结果缺少对应的助手消息。');
      next.messages = { ...view.messages, [message.id]: { ...message, content: structuredClone(data.output.message.content),
        status: 'completed', draft: null, context_eligible: true, completed_at: message.completed_at ?? event.created_at } };
      next.status = 'completed'; next.usage = data.usage; next.error = null;
      break;
    }
    case 'agent.error':
    case 'agent.interrupted':
      next.status = data.type === 'agent.error' ? 'failed' : 'interrupted';
      next.usage = data.usage; next.error = data.error;
      break;
    case 'agent.cancelled':
      next.status = 'cancelled'; next.usage = data.usage; next.error = null;
      break;
    default: return invalid('无法识别后端执行事件。');
  }
  if (TERMINAL_RUN_STATUSES.has(next.status) && next.sandboxes) {
    next.sandboxes = Object.fromEntries(Object.entries(next.sandboxes).map(([id, sandbox]) => [id,
      ['creating', 'running', 'releasing'].includes(sandbox.status)
        ? { ...sandbox, status: 'unknown' as const } : sandbox,
    ]));
  }
  next.lastSequence = event.sequence;
  return next;
}
