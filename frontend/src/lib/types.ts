/** Public contracts from backend/app/contracts.py and session_contracts.py. */
export type JsonValue = string | number | boolean | null | JsonValue[] | { [key: string]: JsonValue };
export type Protocol = 'openai_chat' | 'openai_responses' | 'anthropic_messages';
export type SessionStatus = 'active' | 'archived';
export type RunStatus = 'queued' | 'running' | 'cancelling' | 'completed' | 'failed' | 'cancelled' | 'interrupted';

export interface Usage {
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
}

export interface ContextUsage {
  session_id: string;
  model: string;
  active_run_id: string | null;
  estimated: true;
  input_tokens: number;
  context_window_tokens: number | null;
  output_reserved_tokens: number;
  message_count: number;
  breakdown: { instructions: number; messages: number; tool_results: number; tool_definitions: number };
  budget?: {
    input_limit_tokens: number | null; safety_margin_tokens: number | null;
    remaining_tokens: number | null; warning_threshold_tokens: number | null;
    status: 'unknown' | 'within_budget' | 'near_limit' | 'window_exceeded';
  };
  window_source?: 'preset' | 'override' | 'unknown';
  compaction?: 'disabled' | 'automatic' | 'compacting' | 'compacted';
  compressed_messages?: number;
  summary?: string | null;
}

export interface ErrorDetail {
  code: string;
  message: string;
  retryable: boolean;
  details?: Record<string, JsonValue> | null;
}

export interface TextPart { type: 'text'; text: string }
export interface ToolCallPart { type: 'tool_call'; id: string; name: string; arguments: Record<string, JsonValue> }
export interface ToolResultPart { type: 'tool_result'; tool_call_id: string; content: string; is_error: boolean }
export type ContentPart = TextPart | ToolCallPart | ToolResultPart;
export interface Message { role: 'system' | 'user' | 'assistant' | 'tool'; content: ContentPart[] }
export interface MessageDraft {
  text_blocks: { index: number; text: string }[];
  tool_calls: { index: number; id: string | null; name: string | null; arguments_text: string }[];
}

export interface SessionFile {
  id: string;
  session_id: string;
  name: string;
  path: string;
  size_bytes: number;
  content_type: string;
  sha256: string;
  readable_text: boolean;
  created_at: string;
}

export interface SessionFiles {
  items: SessionFile[];
  deleting_ids: string[];
  uploading_ids?: string[];
  unmanaged_files?: { path: string; size_bytes: number }[];
  unmanaged_scan_incomplete?: boolean;
  usage: { used_bytes: number; file_count: number; max_bytes: number; max_files: number };
}

export interface MessageRecord {
  id: string;
  session_id: string;
  run_id: string;
  sequence: number;
  step_id: string | null;
  role: 'user' | 'assistant' | 'tool';
  status: 'streaming' | 'completed' | 'partial';
  origin: 'user' | 'model' | 'tool' | 'runtime';
  content: ContentPart[];
  attachments?: SessionFile[];
  draft: MessageDraft | null;
  context_eligible: boolean;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
}

export interface SessionRecord {
  id: string;
  title: string;
  pinned?: boolean;
  title_status?: 'default' | 'pending' | 'generated' | 'fallback' | 'manual';
  status: SessionStatus;
  active_run_id: string | null;
  skill_ids?: string[];
  /** null inherits the global default; an empty string disables custom instructions. */
  system_prompt?: string | null;
  last_message_sequence: number;
  created_at: string;
  updated_at: string;
}

export interface ToolApproval {
  id: string;
  run_id: string;
  tool_call_id: string;
  name: string;
  arguments: Record<string, JsonValue>;
  status: 'pending' | 'approved' | 'denied' | 'consumed';
  created_at: string;
  decided_at: string | null;
}

export interface SessionSearchHit {
  session: SessionRecord;
  snippet: string;
  message_id: string | null;
  run_id: string | null;
}

export interface GenerationOptions {
  max_output_tokens?: number;
  temperature?: number | null;
  top_p?: number | null;
  stop?: string[] | null;
}

export interface ModelOutput {
  provider_response_id: string | null;
  message: Message;
  finish_reason: 'stop' | 'tool_calls' | 'length' | 'content_filter' | 'other';
  usage: Usage;
}

export interface RunBudget {
  max_tool_calls: number;
  max_active_seconds: number;
  max_total_tokens: number | null;
}

export interface RunRecord {
  id: string;
  revision_of?: string | null;
  session_id: string;
  request_id: string;
  input_message_id: string;
  context_cutoff_sequence: number;
  status: RunStatus;
  config: { budget?: RunBudget | null; model: string; protocol: Protocol; tools: string[]; skills?: { id: string; name: string; digest: string }[]; options: GenerationOptions; max_steps: number | null };
  output_message_id: string | null;
  output: ModelOutput | null;
  steps: number;
  tool_calls: number;
  usage: Usage;
  error: ErrorDetail | null;
  last_event_sequence: number;
  first_available_event_sequence: number;
  created_at: string;
  started_at: string | null;
  cancel_requested_at: string | null;
  finished_at: string | null;
}

export interface CreateRun {
  budget?: Partial<RunBudget>;
  revision_of?: string;
  input: Message & { role: 'user' };
  expected_last_message_sequence: number;
  model: string;
  tools?: string[];
  skills?: string[];
  attachments?: string[];
  options?: GenerationOptions;
  /** Omit to use the server default, null to allow unlimited model turns. */
  max_steps?: number | null;
}

export interface ModelInfo {
  context_window_tokens?: number | null;
  default_max_output_tokens?: number;
  id: string;
  protocol: Protocol;
  available: boolean;
  supports_tools: boolean;
  supports_streaming: boolean;
  supported_options: string[];
}

export interface ToolDefinition {
  name: string;
  description: string;
  parameters: Record<string, JsonValue>;
}

export interface Page<T> { items: T[]; next_cursor: string | null }
export interface MessagesPage { items: MessageRecord[]; next_after_sequence: number | null }
export interface MessageQuery { after_sequence?: number; before_sequence?: number; limit?: number }

type RunSummary = { steps: number; tool_calls: number; usage: Usage; duration_ms: number };
type ToolReason = 'run_cancelled' | 'run_failed' | 'executor_lost';
export type SandboxStatus = 'creating' | 'running' | 'releasing' | 'released' | 'failed' | 'unknown';
export interface SandboxStatusEvent {
  type: 'sandbox.status'; lease_id: string; sandbox_id: string | null;
  status: SandboxStatus; duration_ms: number; error: ErrorDetail | null;
}
export type PersistentEventPayload =
  | SandboxStatusEvent
  | { type: 'agent.queued'; input_message_id: string }
  | { type: 'agent.started'; model: string; protocol: Protocol; max_steps: number | null }
  | { type: 'message.created' | 'message.updated'; message: MessageRecord }
  | { type: 'agent.step.started'; step_index: number }
  | { type: 'text.delta'; index: number; delta: string }
  | { type: 'tool_call.delta'; index: number; id: string | null; name: string | null; arguments_delta: string }
  | { type: 'tool.started'; tool_call_id: string; name: string; arguments: Record<string, JsonValue> }
  | { type: 'tool.completed'; tool_call_id: string; name: string; status: 'success' | 'error'; result: ToolResultPart; error: ErrorDetail | null; duration_ms: number }
  | { type: 'tool.skipped'; tool_call_id: string; name: string; reason: ToolReason }
  | { type: 'tool.interrupted'; tool_call_id: string; name: string; outcome: 'unknown'; reason: ToolReason }
  | { type: 'agent.step.completed'; step_index: number; output: ModelOutput; assistant_message_id: string; tool_result_message_ids: string[]; duration_ms: number }
  | { type: 'agent.step.failed' | 'agent.step.interrupted'; step_index: number; error: ErrorDetail; duration_ms: number }
  | { type: 'agent.step.cancelled'; step_index: number; duration_ms: number }
  | { type: 'agent.cancel_requested'; reason: 'user_requested' }
  | ({ type: 'agent.completed'; output_message_id: string; output: ModelOutput } & RunSummary)
  | ({ type: 'agent.error' | 'agent.interrupted'; error: ErrorDetail } & RunSummary)
  | ({ type: 'agent.cancelled'; reason: 'user_requested' } & RunSummary);

export interface PersistentEvent {
  request_id: string;
  session_id: string;
  run_id: string;
  sequence: number;
  step_id: string | null;
  message_id: string | null;
  created_at: string;
  event: PersistentEventPayload;
}

export interface StepView {
  id: string;
  index: number;
  status: 'running' | 'completed' | 'failed' | 'cancelled' | 'interrupted';
  durationMs?: number;
  error?: ErrorDetail;
}

export interface ToolView {
  id: string;
  stepId: string;
  name: string;
  status: 'running' | 'success' | 'error' | 'skipped' | 'interrupted';
  arguments?: Record<string, JsonValue>;
  result?: ToolResultPart;
  error?: ErrorDetail;
  durationMs?: number;
}

export interface RunView {
  runId: string;
  status: RunStatus;
  lastSequence: number;
  messages: Record<string, MessageRecord>;
  steps: Record<string, StepView>;
  tools: Record<string, ToolView>;
  sandboxes?: Record<string, SandboxStatusEvent & { updatedAt: string }>;
  usage: Usage | null;
  error: ErrorDetail | null;
}

export const TERMINAL_RUN_STATUSES: ReadonlySet<RunStatus> = new Set(['completed', 'failed', 'cancelled', 'interrupted']);
export const ACTIVE_RUN_STATUSES: ReadonlySet<RunStatus> = new Set(['queued', 'running', 'cancelling']);
