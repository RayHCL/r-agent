import { ApiError, fetchApi, isRecord, responseError } from './api';
import type { ModelAuthMode, ModelProtocol } from './modelSettings';

export interface DiscoveryInput {
  base_url: string; protocol: ModelProtocol; auth_mode: ModelAuthMode;
  api_key?: string | null; saved_model_id?: string;
}
export interface DiscoveredModel {
  id: string; name: string; chat_supported: boolean | null; supports_tools: boolean | null;
  supports_streaming: boolean | null; context_window_tokens: number | null; already_configured: boolean;
}
export interface DiscoveryResult { discovery_id: string; models: DiscoveredModel[]; expires_in_seconds: number }
export interface ImportResult { added: string[]; skipped: string[] }

function invalid(): never { throw new ApiError('模型列表响应格式不正确，请重新获取。', 502, 'invalid_response'); }
async function post(path: string, body: unknown): Promise<unknown> {
  const response = await fetchApi(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  if (!response.ok) throw await responseError(response);
  let result: unknown;
  try { result = await response.json(); } catch { invalid(); }
  if (!isRecord(result) || !Object.hasOwn(result, 'data')) invalid();
  return result.data;
}
export const modelDiscoveryApi = {
  async discover(input: DiscoveryInput): Promise<DiscoveryResult> {
    const result = await post('/model-discovery', input);
    if (!isRecord(result) || typeof result.discovery_id !== 'string' || !result.discovery_id
      || !Array.isArray(result.models) || !Number.isInteger(result.expires_in_seconds) || Number(result.expires_in_seconds) <= 0) invalid();
    const models = result.models.map((item): DiscoveredModel => {
      if (!isRecord(item) || typeof item.id !== 'string' || !item.id || typeof item.name !== 'string'
        || typeof item.already_configured !== 'boolean') invalid();
      for (const field of ['chat_supported', 'supports_tools', 'supports_streaming']) {
        if (item[field] !== null && typeof item[field] !== 'boolean') invalid();
      }
      if (item.context_window_tokens !== null && (!Number.isInteger(item.context_window_tokens) || Number(item.context_window_tokens) <= 0)) invalid();
      return { id: item.id, name: item.name, already_configured: item.already_configured,
        chat_supported: item.chat_supported as boolean | null, supports_tools: item.supports_tools as boolean | null,
        supports_streaming: item.supports_streaming as boolean | null, context_window_tokens: item.context_window_tokens as number | null };
    });
    return { discovery_id: result.discovery_id, models, expires_in_seconds: result.expires_in_seconds as number };
  },
  async importModels(discoveryId: string, ids: string[]): Promise<ImportResult> {
    const result = await post('/model-discovery/import', { discovery_id: discoveryId, model_ids: ids });
    if (!isRecord(result) || !Array.isArray(result.added) || !Array.isArray(result.skipped)
      || !result.added.every(id => typeof id === 'string') || !result.skipped.every(id => typeof id === 'string')) invalid();
    return { added: result.added, skipped: result.skipped };
  },
};

export function modelDiscoveryError(cause: unknown): string {
  if (!(cause instanceof ApiError)) return '操作未能完成，请稍后重试。';
  switch (cause.code) {
    case 'missing_api_key': return '请填写 API Key，或在高级设置中选择无需密钥。';
    case 'discovery_credentials_required': return '服务地址或协议已更改，请重新输入 API Key 后获取模型。';
    case 'model_not_found': return '原连接已不存在，请选择其他连接或重新输入 API Key。';
    case 'model_destination_blocked': return '请使用公网 HTTPS 地址。本机服务需在后端配置允许的地址，HTTP 仅支持无密钥的本机服务。';
    case 'upstream_auth_error': return '服务商拒绝了身份验证，请检查 API Key、地域和模型列表访问权限。';
    case 'model_discovery_unsupported': return '此地址不提供模型列表接口。请确认 Base URL；仍不支持时，可使用“添加模型”手动配置。';
    case 'model_discovery_timeout': case 'upstream_timeout': return '获取模型列表超时，请稍后重试。';
    case 'upstream_rate_limited': return '服务商暂时限流，请稍后重新获取。';
    case 'model_catalog_too_large': return '服务商返回的模型列表超过处理上限，请使用范围更小的接入地址。';
    case 'invalid_model_catalog': case 'invalid_response': return '模型列表格式不受支持，请检查 Base URL 和接入协议。';
    case 'model_discovery_expired': return '模型列表已过期或服务已重启，请重新获取后再添加。';
    case 'invalid_model_selection': return '所选模型不在本次可添加的列表中，请重新获取。';
    case 'origin_not_allowed': return '当前页面没有管理模型的权限，请检查后端允许访问的来源。';
    case 'upstream_unavailable': return '无法连接模型服务，请检查 Base URL 和网络。';
    case 'network_error': return '无法连接后端。若正在添加模型，可直接重试，已有模型会自动跳过。';
    case 'invalid_request': return '连接信息未通过校验，请检查 Base URL、API Key 和接入协议。';
  }
  return '操作未能完成，请检查连接信息后重试。';
}
