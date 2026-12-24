import { ApiError, fetchApi, isRecord, responseError } from './api';

export type ModelProtocol = 'openai_chat' | 'openai_responses' | 'anthropic_messages';
export type ModelOption = 'max_output_tokens' | 'temperature' | 'top_p' | 'stop';
export type ModelAuthMode = 'api_key' | 'none';
export type TokenLimitField = 'max_completion_tokens' | 'max_tokens';
export interface ModelConfiguration {
  id: string; protocol: ModelProtocol; model: string; base_url: string;
  supported_options: ModelOption[]; supports_tools: boolean; supports_streaming: boolean;
  chat_max_tokens_field: TokenLimitField; auth_mode: ModelAuthMode; api_key_configured: boolean;
  context_window_tokens?: number | null;
  default_max_output_tokens?: number | null;
}
export type ModelConfigurationInput = Omit<ModelConfiguration, 'api_key_configured'> & { api_key?: string | null };
export type ModelConfigurationPatch = Partial<Omit<ModelConfigurationInput, 'id'>>;
export type ModelConnectionInput = Omit<ModelConfigurationInput, 'id'> & { saved_model_id?: string; test_tools?: boolean; max_output_tokens?: number };
export interface ModelConnectionResult {
  ok: true; latency_ms: number; protocol: ModelProtocol; model: string; stream: boolean;
  usage: { input_tokens: number | null; output_tokens: number | null; total_tokens: number | null };
}
const protocols = new Set(['openai_chat', 'openai_responses', 'anthropic_messages']);
const options = new Set(['max_output_tokens', 'temperature', 'top_p', 'stop']);
function invalid(): never { throw new ApiError('模型配置响应格式不正确，请重试。', 502, 'invalid_response'); }

// Copy only public fields; accidental credential fields never enter UI state.
function configuration(value: unknown): ModelConfiguration {
  if (!isRecord(value) || typeof value.id !== 'string' || typeof value.protocol !== 'string' || !protocols.has(value.protocol)
    || typeof value.model !== 'string' || typeof value.base_url !== 'string'
    || !Array.isArray(value.supported_options) || !value.supported_options.every(item => typeof item === 'string' && options.has(item))
    || typeof value.supports_tools !== 'boolean' || typeof value.supports_streaming !== 'boolean'
    || !['max_completion_tokens', 'max_tokens'].includes(String(value.chat_max_tokens_field))
    || !['api_key', 'none'].includes(String(value.auth_mode)) || typeof value.api_key_configured !== 'boolean'
    || (value.context_window_tokens != null && (!Number.isSafeInteger(value.context_window_tokens) || Number(value.context_window_tokens) < 1 || Number(value.context_window_tokens) > 100_000_000))) invalid();
  if (value.default_max_output_tokens != null && (!Number.isSafeInteger(value.default_max_output_tokens) || Number(value.default_max_output_tokens) < 1 || Number(value.default_max_output_tokens) > 131072)) invalid();
  return {
    id: value.id, protocol: value.protocol as ModelProtocol, model: value.model, base_url: value.base_url,
    supported_options: value.supported_options as ModelOption[], supports_tools: value.supports_tools,
    supports_streaming: value.supports_streaming, chat_max_tokens_field: value.chat_max_tokens_field as TokenLimitField,
    auth_mode: value.auth_mode as ModelAuthMode, api_key_configured: value.api_key_configured,
    ...(value.context_window_tokens !== undefined ? { context_window_tokens: value.context_window_tokens as number | null } : {}),
    ...(value.default_max_output_tokens !== undefined ? { default_max_output_tokens: value.default_max_output_tokens as number | null } : {}),
  };
}
function connectionResult(value: unknown): ModelConnectionResult {
  if (!isRecord(value) || value.ok !== true || !Number.isSafeInteger(value.latency_ms) || Number(value.latency_ms) < 0
    || typeof value.protocol !== 'string' || !protocols.has(value.protocol) || typeof value.model !== 'string' || !value.model
    || typeof value.stream !== 'boolean' || !isRecord(value.usage)) invalid();
  const usage = value.usage;
  for (const field of ['input_tokens', 'output_tokens', 'total_tokens']) {
    if (usage[field] !== null && (!Number.isSafeInteger(usage[field]) || Number(usage[field]) < 0)) invalid();
  }
  return { ok: true, latency_ms: value.latency_ms as number, protocol: value.protocol as ModelProtocol,
    model: value.model, stream: value.stream,
    usage: { input_tokens: usage.input_tokens as number | null, output_tokens: usage.output_tokens as number | null, total_tokens: usage.total_tokens as number | null },
  };
}
async function data(path: string, init: RequestInit = {}): Promise<unknown> {
  const response = await fetchApi(path, init);
  if (!response.ok) throw await responseError(response);
  let body: unknown;
  try { body = await response.json(); } catch { invalid(); }
  if (!isRecord(body) || !Object.hasOwn(body, 'data')) invalid();
  return body.data;
}
function write(method: 'POST' | 'PATCH', body: unknown): RequestInit {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
}
export interface TitleConfiguration { model: string | null; max_output_tokens: number; timeout_seconds: number }
function titleConfiguration(value: unknown): TitleConfiguration {
  if (!isRecord(value) || (value.model !== null && (typeof value.model !== 'string' || !value.model))
    || !Number.isInteger(value.max_output_tokens) || Number(value.max_output_tokens) < 16 || Number(value.max_output_tokens) > 4096
    || typeof value.timeout_seconds !== 'number' || !Number.isFinite(value.timeout_seconds) || value.timeout_seconds <= 0 || value.timeout_seconds > 120) invalid();
  return { model: value.model as string | null, max_output_tokens: value.max_output_tokens as number, timeout_seconds: value.timeout_seconds };
}
export const titleSettingsApi = {
  async get(signal?: AbortSignal): Promise<TitleConfiguration> {
    return titleConfiguration(await data('/title-config', { signal }));
  },
  async save(config: TitleConfiguration): Promise<TitleConfiguration> {
    return titleConfiguration(await data('/title-config', write('PATCH', config)));
  },
};
export const modelSettingsApi = {
  async testConnection(body: ModelConnectionInput): Promise<ModelConnectionResult> {
    return connectionResult(await data('/model-configs/test', write('POST', body)));
  },
  async list(signal?: AbortSignal): Promise<ModelConfiguration[]> {
    const result = await data('/model-configs', { signal });
    if (!Array.isArray(result)) invalid();
    return result.map(configuration);
  },
  async create(body: ModelConfigurationInput): Promise<ModelConfiguration> {
    return configuration(await data('/model-configs', write('POST', body)));
  },
  async update(id: string, body: ModelConfigurationPatch): Promise<ModelConfiguration> {
    return configuration(await data(`/model-configs/${encodeURIComponent(id)}`, write('PATCH', body)));
  },
  async remove(id: string): Promise<void> {
    const result = await data(`/model-configs/${encodeURIComponent(id)}`, { method: 'DELETE', headers: { 'Content-Type': 'application/json' } });
    if (!isRecord(result) || result.id !== id || result.deleted !== true) invalid();
  },
};
export function modelConnectionError(error: unknown): string {
  if (!(error instanceof ApiError)) return '连接测试未能完成，请稍后重试。';
  switch (error.code) {
    case 'missing_api_key': case 'model_unavailable': return '请填写 API Key，或选择无需 API Key 的验证方式。';
    case 'model_not_found': return '原模型配置已不存在，请重新加载列表或添加模型后测试。';
    case 'model_destination_blocked': return '请使用公网 HTTPS 地址。本机服务需在后端配置允许的地址，HTTP 仅支持无密钥的本机服务。';
    case 'upstream_auth_error': return '模型服务拒绝了身份验证，请检查 API Key 是否正确且具有调用权限。';
    case 'upstream_rate_limited': return '模型服务触发限流或额度限制，请检查账户额度，稍后重试。';
    case 'upstream_rejected': return '模型服务拒绝了请求，请检查模型名称、接入协议、API 地址和高级设置。';
    case 'upstream_unavailable': return '无法连接模型服务，请检查 API 地址和网络，或稍后重试。';
    case 'upstream_timeout': case 'connection_test_timeout': return '连接测试超时，请检查网络或稍后重试。';
    case 'upstream_protocol_error': case 'invalid_response': return '模型响应格式与所选协议不匹配，请检查接入协议和 API 地址。';
    case 'connection_test_tool_call': return '模型未按要求调用一次测试工具，请检查工具调用能力和协议。';
    case 'connection_test_tool_result': return '模型发起了调用，但未正确读回测试值，请检查多轮工具续接能力。';
    case 'connection_test_key_required': return 'API 地址或协议已变更，请重新输入 API Key 后测试。';
    case 'connection_test_unexpected_output': return '模型返回了非预期内容，请检查模型能力和接入协议后重试。';
    case 'connection_test_output_limit': return '模型已响应，但在生成正文前达到测试输出上限，额度可能已用于推理。请调高“测试输出上限”后重试。';
    case 'connection_test_empty_output': return '模型未返回有效文本，请检查模型是否支持文本输出，以及接入协议是否正确。';
    case 'origin_not_allowed': return '当前页面没有测试模型连接的权限，请检查后端允许访问的来源。';
    case 'invalid_request': return '测试配置未通过校验，请检查模型名称、API 地址和参数设置。';
    case 'network_error': return '无法连接后端，请检查服务或网络后重试。';
  }
  if (error.status === 404) return '测试连接接口或模型配置不存在，请重新加载页面后重试。';
  if (error.status === 400 || error.status === 422) return '测试配置未通过校验，请检查模型名称、API 地址和参数设置。';
  if (error.status === 403) return '当前页面没有测试模型连接的权限，请检查后端允许访问的来源。';
  return '连接测试失败，请检查模型配置或稍后重试。';
}
/** Never show a server-provided message in a credential-handling form. */
export function modelSettingsError(error: unknown): string {
  if (!(error instanceof ApiError)) return '操作未能完成，请稍后重试。';
  if (error.code === 'connection_test_key_required') return 'API 地址或协议已变更，请重新输入 API Key 或清除已保存的密钥。';
  if (error.code === 'model_in_use') return '这个模型正在被任务使用，请等待任务结束或先停止任务，再修改配置。';
  if (error.status === 409) return '配置发生冲突，模型标识可能已存在。请重新加载后检查。';
  if (error.status === 404) return '模型配置不存在，或当前后端尚未提供模型配置接口。请重新加载。';
  if (error.status === 403) return '当前页面没有修改模型配置的权限，请检查后端允许访问的来源。';
  if (error.status === 422 || error.status === 400) return '配置未通过校验，请检查模型标识、协议、API 地址和参数设置。';
  if (error.code === 'network_error' || error.status === 0) return '无法连接后端。保存结果可能尚未确认，请重新加载列表检查后再重试。';
  return '操作未能完成。请重新加载列表检查保存结果，或稍后重试。';
}
