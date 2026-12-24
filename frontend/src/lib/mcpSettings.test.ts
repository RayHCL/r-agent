import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from './api';
import { mcpImportWarning, mcpSettingsApi, mcpSettingsError, type MCPServer, type MCPTestInput } from './mcpSettings';

const tool = { name: 'mcp_demo_read', remote_name: 'read', description: 'Read a record', parameters: { type: 'object', properties: {} } };
const server: MCPServer = { id: 'demo', name: 'Demo', transport: 'streamable_http', url: 'https://example.test/mcp', command: null, args: [], timeout_seconds: 30, enabled: false, header_names: ['Authorization'], env_names: [], tools: [tool], tool_count: 1 };
const draft: MCPTestInput = { name: server.name, transport: server.transport, url: server.url, command: null, args: [], timeout_seconds: 30, enabled: false };
let fetchMock = vi.fn<typeof fetch>();
function response(data: unknown) { return new Response(JSON.stringify({ request_id: 'req', data }), { status: 200 }); }
beforeEach(() => { fetchMock = vi.fn<typeof fetch>(); vi.stubGlobal('fetch', fetchMock); });
afterEach(() => vi.unstubAllGlobals());

describe('MCP settings API', () => {
  it('accepts only public server fields and strips credential values', async () => {
    fetchMock.mockResolvedValue(response([{ ...server, headers: { Authorization: 'must-not-leak' }, env: { KEY: 'must-not-leak' } }]));
    expect(await mcpSettingsApi.list()).toEqual([server]);
    expect(fetchMock).toHaveBeenCalledWith('/api/mcp-servers', expect.objectContaining({ signal: undefined }));
  });
  it.each([{ transport: 'unknown' }, { tool_count: 7 }, { header_names: [8] }, { enabled: 'true' }, { tools: [{ ...tool, parameters: null }] }])('rejects malformed saved configuration %j', async patch => {
    fetchMock.mockResolvedValue(response([{ ...server, ...patch }]));
    await expect(mcpSettingsApi.list()).rejects.toMatchObject({ code: 'invalid_response' });
  });
  it('writes credentials only in JSON body and preserves omit/clear distinctions', async () => {
    fetchMock.mockImplementation(async () => response(server));
    await mcpSettingsApi.create({ id: 'demo', ...draft, headers: { Authorization: 'test-secret' } });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/mcp-servers'); expect(init?.headers).not.toHaveProperty('Authorization');
    expect(JSON.parse(String(init?.body)).headers).toEqual({ Authorization: 'test-secret' });
    await mcpSettingsApi.update('demo/space here', { name: 'changed' });
    expect(fetchMock.mock.calls[1][0]).toBe('/api/mcp-servers/demo%2Fspace%20here');
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).not.toHaveProperty('headers');
    await mcpSettingsApi.update('demo', { headers: null });
    expect(JSON.parse(String(fetchMock.mock.calls[2][1]?.body))).toEqual({ headers: null });
  });
  it('tests drafts without persisting them and strips unexpected response metadata', async () => {
    const result = { ok: true, latency_ms: 12, tools: [tool] };
    fetchMock.mockResolvedValue(response({ ...result, headers: { Authorization: 'secret' }, output: 'secret' }));
    expect(await mcpSettingsApi.testConnection({ ...draft, saved_server_id: 'demo' })).toEqual(result);
    expect(fetchMock).toHaveBeenCalledWith('/api/mcp-servers/test', expect.objectContaining({ method: 'POST', body: JSON.stringify({ ...draft, saved_server_id: 'demo' }) }));
  });
  it('refreshes and reads tool catalogs at the server-specific endpoint', async () => {
    fetchMock.mockResolvedValueOnce(response(server)).mockResolvedValueOnce(response([tool]));
    expect(await mcpSettingsApi.refresh('demo')).toEqual(server);
    expect(fetchMock).toHaveBeenLastCalledWith('/api/mcp-servers/demo/refresh', expect.objectContaining({ method: 'POST', body: '{}' }));
    expect(await mcpSettingsApi.tools('demo')).toEqual([tool]);
  });
  it('checks the delete acknowledgement matches the selected server', async () => {
    fetchMock.mockResolvedValueOnce(response({ id: 'demo', deleted: true })).mockResolvedValueOnce(response({ id: 'other', deleted: true }));
    await mcpSettingsApi.remove('demo');
    expect(fetchMock.mock.calls[0][1]?.method).toBe('DELETE');
    await expect(mcpSettingsApi.remove('demo')).rejects.toMatchObject({ code: 'invalid_response' });
  });
  it.each([
    ['mcp_server_in_use', '正在被任务使用'], ['mcp_timeout', '超时'], ['mcp_connection_error', '无法连接'],
    ['mcp_auth_error', '身份验证'], ['mcp_protocol_error', '有效的 MCP 响应'], ['mcp_server_not_found', '已不存在'],
    ['mcp_server_exists', '已存在'], ['origin_not_allowed', '权限'], ['invalid_request', '未通过校验'], ['network_error', '无法连接后端'],
  ])('shows a safe explanation for %s', (code, expected) => {
    const text = mcpSettingsError(new ApiError('secret-echoed-in-command', 502, code));
    expect(text).toContain(expected); expect(text).not.toContain('secret-echoed');
  });
  it('does not expose unknown server or JavaScript exceptions', () => {
    expect(mcpSettingsError(new Error('secret'))).not.toContain('secret');
    expect(mcpSettingsError(new ApiError('secret', 500, 'unrecognized'))).not.toContain('secret');
  });
});

describe('MCP JSON import API', () => {
  const importedServer = { ...server, tool_count: 0, tools: [] };
  it('explains SDK-managed headers without echoing unrecognized warning content', () => {
    const warning = mcpImportWarning('Server 1: standard HTTP negotiation headers were omitted; the MCP client sets them automatically.');
    expect(warning).toContain('第 1 个服务');
    expect(warning).toContain('Accept / Content-Type');
    expect(warning).toContain('身份验证请求头会保留');
    expect(mcpImportWarning('Server 1: private-header-value')).not.toContain('private-header-value');
  });
  it('previews and imports the exact configuration in the request body while retaining only public result fields', async () => {
    const configuration = '{"mcpServers":{"demo":{"url":"https://example.test/mcp","headers":{"Authorization":"Bearer private-value"}}}}';
    const warning = 'Imported servers are saved disabled. Test and enable them separately.';
    fetchMock.mockResolvedValueOnce(response({ servers: [{ ...importedServer, headers: { Authorization: 'private-value' }, env: { TOKEN: 'secret-env' } }], warnings: [warning], conflicts: [], configuration, ignored: 'private-value' }));
    const preview = await mcpSettingsApi.previewImport(configuration);
    expect(preview).toEqual({ servers: [importedServer], warnings: [warning], conflicts: [] }); expect(JSON.stringify(preview)).not.toContain('private-value'); expect(JSON.stringify(preview)).not.toContain('secret-env');
    expect(fetchMock).toHaveBeenNthCalledWith(1, '/api/mcp-servers/import/preview', expect.objectContaining({ method: 'POST', body: JSON.stringify({ configuration }) }));
    expect(fetchMock.mock.calls[0][1]?.headers).not.toHaveProperty('Authorization');
    fetchMock.mockResolvedValueOnce(response({ servers: [importedServer], warnings: [warning] }));
    expect(await mcpSettingsApi.importConfiguration(configuration)).toEqual({ servers: [importedServer], warnings: [warning] });
    expect(fetchMock).toHaveBeenNthCalledWith(2, '/api/mcp-servers/import', expect.objectContaining({ method: 'POST', body: JSON.stringify({ configuration }) }));
  });
  it.each([
    { servers: [], conflicts: [], warnings: [] },
    { servers: [{ ...server, enabled: true }], conflicts: [], warnings: [] },
    { servers: [server], conflicts: [], warnings: [] },
    { servers: [importedServer], conflicts: [4], warnings: [] },
    { servers: [importedServer], conflicts: [], warnings: [false] },
    { servers: [importedServer, importedServer], conflicts: [], warnings: [] },
  ])('rejects malformed or unexpectedly enabled import previews', async value => {
    fetchMock.mockResolvedValue(response(value)); await expect(mcpSettingsApi.previewImport('{}')).rejects.toMatchObject({ code: 'invalid_response' });
  });
  it('keeps conflict/size codes and exposes only safe field-level validation guidance', async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ error: { code: 'mcp_server_exists', message: 'Already exists', retryable: false } }), { status: 409 }));
    await expect(mcpSettingsApi.importConfiguration('{}')).rejects.toMatchObject({ status: 409, code: 'mcp_server_exists' });
    expect(mcpSettingsError(new ApiError('Server 2: invalid args, env.', 422, 'mcp_import_invalid'))).toBe('第 2 个服务：以下字段未通过校验：args, env。');
    expect(mcpSettingsError(new ApiError('Server 1: variable placeholders are unsupported; provide literal values.', 422, 'mcp_import_invalid'))).toContain('第 1 个服务：不支持变量占位符');
    expect(mcpSettingsError(new ApiError('Server 1: secret-token-value', 422, 'mcp_import_invalid'))).not.toContain('secret-token-value');
    expect(mcpSettingsError(new ApiError('private-value', 413, 'mcp_import_too_large'))).toContain('超过导入限制');
  });
});

it.each([
  ['Import between 1 and 20 MCP servers at a time.', '1–20'],
  ['Use valid UTF-8 JSON without duplicate keys, non-finite numbers or excessive nesting.', '重复键'],
  ['Credential values cannot also appear in public server configuration fields.', '公开字段'],
])('translates fixed import validation guidance: %s', (message, expected) => {
  expect(mcpSettingsError(new ApiError(message, 422, 'mcp_import_invalid'))).toContain(expected);
});
