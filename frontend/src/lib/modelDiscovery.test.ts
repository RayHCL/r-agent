import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError } from './api';
import { modelDiscoveryApi, modelDiscoveryError } from './modelDiscovery';

const fetchMock = vi.fn<typeof fetch>();
const connection = { base_url: 'https://provider.test/v1', protocol: 'openai_chat' as const, auth_mode: 'api_key' as const, api_key: 'secret' };
const result = { discovery_id: 'token', expires_in_seconds: 600, models: [{ id: 'small', name: 'Small', chat_supported: true, supports_tools: null, supports_streaming: null, context_window_tokens: null, already_configured: false }] };
function response(data: unknown) { return new Response(JSON.stringify({ data })); }
beforeEach(() => { fetchMock.mockReset(); vi.stubGlobal('fetch', fetchMock); });
afterEach(() => vi.unstubAllGlobals());

it('uses the backend for discovery and strips unexpected fields from responses', async () => {
  fetchMock.mockResolvedValue(response({ ...result, api_key: 'secret', models: [{ ...result.models[0], api_key: 'secret' }] }));
  expect(await modelDiscoveryApi.discover(connection)).toEqual(result);
  expect(fetchMock).toHaveBeenCalledWith('/api/model-discovery', expect.objectContaining({ method: 'POST', body: JSON.stringify(connection) }));
  expect(fetchMock.mock.calls[0][1]?.headers).not.toHaveProperty('Authorization');
});
it('imports using the preview token without sending the credentials again', async () => {
  fetchMock.mockResolvedValue(response({ added: ['small'], skipped: [], api_key: 'secret' }));
  expect(await modelDiscoveryApi.importModels('token', ['small'])).toEqual({ added: ['small'], skipped: [] });
  expect(fetchMock).toHaveBeenCalledWith('/api/model-discovery/import', expect.objectContaining({ body: '{"discovery_id":"token","model_ids":["small"]}' }));
});
it.each([{ models: null }, { discovery_id: null }, { models: [{ ...result.models[0], chat_supported: 'yes' }] }, { models: [{ ...result.models[0], context_window_tokens: -1 }] }])('rejects malformed discovery responses %j', async patch => {
  fetchMock.mockResolvedValue(response({ ...result, ...patch }));
  await expect(modelDiscoveryApi.discover(connection)).rejects.toMatchObject({ code: 'invalid_response' });
});
it('never renders provider errors or keys', () => {
  for (const code of ['invalid_model_catalog', 'upstream_auth_error', 'model_discovery_expired', 'unknown']) {
    expect(modelDiscoveryError(new ApiError('secret', 502, code))).not.toContain('secret');
  }
});
