import type {
  ContextUsage, CreateRun, ErrorDetail, JsonValue, MessageQuery, MessagesPage, ModelInfo,
  Page, RunRecord, SessionFile, SessionFiles, SessionRecord, SessionSearchHit, SessionStatus, ToolApproval, ToolDefinition,
} from './types';

const BASE_URL = (import.meta.env.VITE_API_BASE_URL || '/api').replace(/\/+$/, '');
const FILE_ERRORS: Record<string, string> = {
  approval_expired: '这次运行已结束，确认已失效。',
  approval_already_decided: '这项调用已确认或拒绝，请刷新查看最新状态。',
  approval_not_found: '这项调用确认不存在，请刷新后重试。',
  tool_approval_denied: '已拒绝外部工具调用，运行已停止，该调用没有执行。',
  tool_approval_expired: '等待确认超时，运行已停止，外部工具没有执行。',
  session_export_too_large: '此会话记录超过 32 MiB 导出上限，请使用本地数据备份保存。',
  context_compaction_failed: '自动压缩未能完成，完整历史已保留。请重试、切换模型或新建会话。',
  context_window_exceeded: '预计上下文加输出预留和安全余量超过模型窗口，请减少输入、降低输出上限或切换更大窗口的模型。',
  attachments_require_tools: '读取附件需要支持工具调用的模型，请切换模型或移除附件后发送。',
  invalid_file_upload: '文件上传请求无效，请重新选择普通文件后上传。',
  file_upload_timeout: '上传超时，请检查网络后重试。',
  file_upload_interrupted: '上传已中断，请重新上传文件。',
  file_too_large: '单个文件不能超过 10 MiB，请选择较小的文件。',
  file_quota_exceeded: '当前会话的文件存储额度已用完，请在“会话文件”中删除不需要的文件，或新建会话。',
  file_delete_failed: '删除尚未完成，请检查工作区存储后重试删除。完成前会保留占用额度。',
  session_files_pending_upload: '会话有未完成上传，请在“会话文件”中清理后重新上传。',
  session_files_pending_deletion: '会话有尚未完成的文件删除，请在“会话文件”中重试删除后发送。',
  file_storage_error: '文件暂时无法保存，请检查工作区存储或稍后重试。',
  file_changed: '文件在上传后已发生变化，请重新上传后再使用。',
  file_not_found: '文件不存在或已不可用，请重新上传。',
};

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, JsonValue> | null;
  readonly retryable: boolean;

  constructor(message: string, status: number, code: string, details: Record<string, JsonValue> | null = null, retryable = false) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details;
    this.retryable = retryable;
  }
}

export function apiUrl(path: string, query: Record<string, string | number | undefined> = {}): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined) params.set(key, String(value));
  }
  const suffix = params.toString();
  return `${BASE_URL}${path}${suffix ? `?${suffix}` : ''}`;
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** Never render proxy HTML, stack traces, or raw network exception messages. */
export async function responseError(response: Response): Promise<ApiError> {
  let body: unknown;
  try { body = await response.json(); } catch { /* An upstream proxy may send HTML. */ }
  if (isRecord(body) && isRecord(body.error)) {
    const error = body.error;
    if (typeof error.code === 'string' && typeof error.message === 'string') {
      return new ApiError(FILE_ERRORS[error.code] ?? error.message, response.status, error.code,
        isRecord(error.details) ? error.details as ErrorDetail['details'] ?? null : null,
        error.retryable === true);
    }
  }
  return new ApiError(`请求未能完成（HTTP ${response.status}），请稍后重试。`, response.status,
    'http_error', null, response.status >= 500 || response.status === 429);
}

export async function fetchApi(path: string, init: RequestInit = {}, query?: Record<string, string | number | undefined>): Promise<Response> {
  try {
    return await fetch(apiUrl(path, query), { ...init, headers: { Accept: 'application/json', ...init.headers } });
  } catch (error) {
    if (init.signal?.aborted || (error instanceof Error && error.name === 'AbortError')) throw error;
    throw new ApiError('无法连接后端，请检查服务或网络后重试。', 0, 'network_error', null, true);
  }
}

async function request<T>(path: string, init: RequestInit = {}, query?: Record<string, string | number | undefined>): Promise<T> {
  const response = await fetchApi(path, init, query);
  if (!response.ok) throw await responseError(response);
  let body: unknown;
  try { body = await response.json(); } catch {
    throw new ApiError('后端返回了无法识别的响应。', response.status, 'invalid_response');
  }
  if (!isRecord(body) || !Object.hasOwn(body, 'data')) {
    throw new ApiError('后端返回了不完整的响应。', response.status, 'invalid_response');
  }
  return body.data as T;
}

function json(method: 'POST' | 'PATCH' | 'PUT', body: unknown, signal?: AbortSignal, headers?: Record<string, string>): RequestInit {
  return { method, signal, headers: { 'Content-Type': 'application/json', ...headers }, body: JSON.stringify(body) };
}

const segment = encodeURIComponent;

export const api = {
  diagnostics: (signal?: AbortSignal) => request<import('../components/Diagnostics').DiagnosticReport>('/diagnostics', { signal }),
  listModels: (signal?: AbortSignal) => request<ModelInfo[]>('/models', { signal }),
  listTools: (signal?: AbortSignal) => request<ToolDefinition[]>('/tools', { signal }),
  listSessions: (status: SessionStatus, cursor?: string, signal?: AbortSignal) =>
    request<Page<SessionRecord>>('/sessions', { signal }, { status, cursor, limit: 50 }),
  searchSessions: (q: string, status: SessionStatus, cursor?: string, signal?: AbortSignal) =>
    request<Page<SessionSearchHit>>('/sessions/search', { signal }, { q, status, cursor, limit: 50 }),
  exportSession: async (id: string, format: 'markdown' | 'json', signal?: AbortSignal) => {
    const response = await fetchApi(`/sessions/${segment(id)}/export`, { signal }, { format });
    if (!response.ok) throw await responseError(response);
    return response.blob();
  },
  createSession: (title?: string, signal?: AbortSignal, skillIds?: string[]) =>
    request<SessionRecord>('/sessions', json('POST', { ...(title === undefined ? {} : { title }), ...(skillIds === undefined ? {} : { skill_ids: skillIds }) }, signal)),
  getSession: (id: string, signal?: AbortSignal) => request<SessionRecord>(`/sessions/${segment(id)}`, { signal }),
  contextUsage: (id: string, body: { model: string; tools: string[] }, signal?: AbortSignal) =>
    request<ContextUsage>(`/sessions/${segment(id)}/context-usage`, json('POST', body, signal)),
  updateSession: (id: string, patch: { title?: string; pinned?: boolean; status?: SessionStatus; skill_ids?: string[]; system_prompt?: string | null }, signal?: AbortSignal) =>
    request<SessionRecord>(`/sessions/${segment(id)}`, json('PATCH', patch, signal)),
  getPromptConfiguration: (signal?: AbortSignal) =>
    request<{ system_prompt: string }>('/settings/prompt', { signal }),
  savePromptConfiguration: (systemPrompt: string) =>
    request<{ system_prompt: string }>('/settings/prompt', json('PUT', { system_prompt: systemPrompt })),
  listMessages: (id: string, query: MessageQuery = {}, signal?: AbortSignal) =>
    request<MessagesPage>(`/sessions/${segment(id)}/messages`, { signal }, { ...query }),
  uploadSessionFile: (sessionId: string, file: File, signal?: AbortSignal) => {
    const body = new FormData();
    body.append('file', file);
    return request<SessionFile>(`/sessions/${segment(sessionId)}/files`, { method: 'POST', body, signal });
  },
  listSessionFiles: (sessionId: string, signal?: AbortSignal) =>
    request<SessionFiles>(`/sessions/${segment(sessionId)}/files`, { signal }),
  deleteSessionFile: (sessionId: string, fileId: string) =>
    request<SessionFiles>(`/sessions/${segment(sessionId)}/files/${segment(fileId)}`, { method: 'DELETE' }),
  sessionFileContent: async (sessionId: string, fileId: string, signal?: AbortSignal): Promise<Blob> => {
    const response = await fetchApi(`/sessions/${segment(sessionId)}/files/${segment(fileId)}/content`, { signal });
    if (!response.ok) throw await responseError(response);
    return response.blob();
  },
  listRuns: (sessionId: string, cursor?: string, signal?: AbortSignal) =>
    request<Page<RunRecord>>(`/sessions/${segment(sessionId)}/runs`, { signal }, { cursor, limit: 50 }),
  createRun: (sessionId: string, body: CreateRun, key: string, signal?: AbortSignal) =>
    request<RunRecord>(`/sessions/${segment(sessionId)}/runs`, json('POST', body, signal, { 'Idempotency-Key': key })),
  getRun: (id: string, signal?: AbortSignal) => request<RunRecord>(`/runs/${segment(id)}`, { signal }),
  cancelRun: (id: string, signal?: AbortSignal) => request<RunRecord>(`/runs/${segment(id)}/cancel`, { method: 'POST', signal }),
  listToolApprovals: (id: string, signal?: AbortSignal) =>
    request<ToolApproval[]>(`/runs/${segment(id)}/approvals`, { signal }),
  decideToolApproval: (runId: string, approvalId: string, decision: 'approved' | 'denied') =>
    request<ToolApproval>(`/runs/${segment(runId)}/approvals/${segment(approvalId)}`, json('POST', { decision })),
};
