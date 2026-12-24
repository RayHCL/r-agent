import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from './api';
import { modelConnectionError, modelSettingsApi, modelSettingsError, type ModelConfiguration } from './modelSettings';

const config: ModelConfiguration = {
  id: 'my-model', protocol: 'openai_chat', model: 'upstream-model', base_url: 'https://model.example/v1',
  supported_options: ['max_output_tokens'], supports_tools: true, supports_streaming: true,
  chat_max_tokens_field: 'max_completion_tokens', auth_mode: 'api_key', api_key_configured: true,
};
let fetchMock = vi.fn<typeof fetch>();
function response(data: unknown) { return new Response(JSON.stringify({ request_id: 'req-1', data }), { status: 200 }); }
beforeEach(() => { fetchMock = vi.fn<typeof fetch>(); vi.stubGlobal('fetch', fetchMock); });
afterEach(() => vi.unstubAllGlobals());

describe('model settings API', () => {
  it.each([null, 8192])('retains automatic or overridden output limit %s', async limit => {
    fetchMock.mockResolvedValue(response([{ ...config, default_max_output_tokens: limit }]));
    expect(await modelSettingsApi.list()).toEqual([{ ...config, default_max_output_tokens: limit }]);
  });
  it.each([0, 131073, '8192', -1, 1.5])('rejects invalid output override %j', async limit => {
    fetchMock.mockResolvedValue(response([{ ...config, default_max_output_tokens: limit }]));
    await expect(modelSettingsApi.list()).rejects.toMatchObject({ code: 'invalid_response' });
  });
  it('does not carry superseded budget fields into edit requests', async () => {
    fetchMock.mockResolvedValue(response([{ ...config, working_context_tokens: 131072, context_safety_margin_tokens: 1024 }]));
    expect(await modelSettingsApi.list()).toEqual([config]);
  });
  it('lists configurations while stripping any unexpected credential fields', async () => {
    fetchMock.mockResolvedValue(response([{ ...config, api_key: 'must-not-enter-ui-state', private_value: 'hidden' }]));
    const result = await modelSettingsApi.list();
    expect(result).toEqual([config]);
    expect(JSON.stringify(result)).not.toContain('must-not-enter-ui-state');
    expect(fetchMock).toHaveBeenCalledWith('/api/model-configs', expect.objectContaining({ signal: undefined }));
  });
  it('rejects malformed configuration lists instead of building an unsafe edit form', async () => {
    fetchMock.mockResolvedValue(response([{ ...config, api_key_configured: 'yes' }]));
    await expect(modelSettingsApi.list()).rejects.toMatchObject({ code: 'invalid_response' });
  });
  it('encodes model IDs and preserves omitted versus null key semantics', async () => {
    fetchMock.mockImplementation(async () => response(config));
    await modelSettingsApi.update('model/with space', { model: 'new-model' });
    expect(fetchMock).toHaveBeenLastCalledWith('/api/model-configs/model%2Fwith%20space', expect.objectContaining({
      method: 'PATCH', body: JSON.stringify({ model: 'new-model' }),
    }));
    await modelSettingsApi.update(config.id, { api_key: null });
    expect(JSON.parse(String(fetchMock.mock.calls.at(-1)?.[1]?.body))).toEqual({ api_key: null });
  });
  it('only writes the supplied key in the JSON request body', async () => {
    fetchMock.mockResolvedValue(response(config));
    const { api_key_configured: _key, ...body } = config;
    await modelSettingsApi.create({ ...body, api_key: 'test-secret' });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).not.toContain('test-secret');
    expect(init?.method).toBe('POST');
    expect(init?.headers).not.toHaveProperty('Authorization');
    expect(JSON.parse(String(init?.body)).api_key).toBe('test-secret');
  });
  it('verifies the deleted model acknowledgement', async () => {
    fetchMock.mockResolvedValueOnce(response({ id: config.id, deleted: true }));
    await modelSettingsApi.remove(config.id);
    expect(fetchMock.mock.calls[0][1]?.method).toBe('DELETE');
    fetchMock.mockResolvedValueOnce(response({ id: 'different', deleted: true }));
    await expect(modelSettingsApi.remove(config.id)).rejects.toMatchObject({ code: 'invalid_response' });
  });
  it('renders known errors without exposing server messages or secrets', () => {
    expect(modelSettingsError(new ApiError('sk-secret-value', 409, 'model_in_use'))).toContain('正在被任务使用');
    for (const error of [new ApiError('sk-secret-value', 500, 'oops'), new Error('sk-secret-value'), new ApiError('sk-secret-value', 422, 'invalid_request')]) {
      expect(modelSettingsError(error)).not.toContain('sk-secret-value');
    }
  });
});

const tested = { ok: true, latency_ms: 250, protocol: 'openai_chat', model: 'draft-model', stream: true,
  usage: { input_tokens: null, output_tokens: 1, total_tokens: null } };

describe('model connection API', () => {
  it('posts the current draft and strips any unexpected output or credential fields', async () => {
    fetchMock.mockResolvedValue(response({ ...tested, api_key: 'server-key', output: 'do not show', usage: { ...tested.usage, private: 'hidden' } }));
    const { id: _id, api_key_configured: _configured, ...fields } = config;
    const body = { ...fields, model: 'draft-model', api_key: 'new-key', saved_model_id: config.id, max_output_tokens: 8192 };
    expect(await modelSettingsApi.testConnection(body)).toEqual(tested);
    expect(fetchMock).toHaveBeenCalledWith('/api/model-configs/test', expect.objectContaining({ method: 'POST', body: JSON.stringify(body) }));
    expect(fetchMock.mock.calls[0][1]?.headers).not.toHaveProperty('Authorization');
    expect(fetchMock.mock.calls[0][0]).not.toContain('new-key');
  });
  it('preserves the difference between retaining and explicitly clearing a saved key', async () => {
    fetchMock.mockImplementation(async () => response(tested));
    const { id: _id, api_key_configured: _configured, ...fields } = config;
    await modelSettingsApi.testConnection({ ...fields, saved_model_id: config.id });
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).not.toHaveProperty('api_key');
    await modelSettingsApi.testConnection({ ...fields, saved_model_id: config.id, api_key: null });
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body)).api_key).toBeNull();
  });
  it.each([{ ok: false }, { latency_ms: -1 }, { stream: 'yes' }, { usage: { input_tokens: '1', output_tokens: 1, total_tokens: 2 } }])('rejects malformed test responses: %j', async patch => {
    fetchMock.mockResolvedValue(response({ ...tested, ...patch }));
    const { id: _id, api_key_configured: _configured, ...fields } = config;
    await expect(modelSettingsApi.testConnection(fields)).rejects.toMatchObject({ code: 'invalid_response' });
  });
  it.each([
    ['missing_api_key', '请填写 API Key'], ['model_not_found', '原模型配置已不存在'],
    ['upstream_auth_error', '身份验证'], ['upstream_rate_limited', '限流或额度限制'],
    ['upstream_rejected', '拒绝了请求'], ['upstream_unavailable', '无法连接模型服务'],
    ['upstream_timeout', '超时'], ['connection_test_timeout', '超时'],
    ['upstream_protocol_error', '响应格式'], ['connection_test_empty_output', '有效文本'],
    ['connection_test_output_limit', '调高“测试输出上限”'],
    ['connection_test_unexpected_output', '非预期内容'], ['invalid_request', '未通过校验'],
    ['origin_not_allowed', '权限'], ['network_error', '无法连接后端'],
  ])('uses a safe explanation for %s', (code, message) => {
    const explanation = modelConnectionError(new ApiError('provider leaked sk-secret https://private.example', 502, code));
    expect(explanation).toContain(message);
    expect(explanation).not.toContain('sk-secret'); expect(explanation).not.toContain('private.example');
  });
  it('never shows an unknown error message', () => {
    for (const error of [new Error('sk-secret'), new ApiError('sk-secret', 500, 'unknown')]) {
      expect(modelConnectionError(error)).not.toContain('sk-secret');
    }
  });
});
