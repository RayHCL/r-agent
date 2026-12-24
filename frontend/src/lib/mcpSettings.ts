import { ApiError, fetchApi, isRecord, responseError } from './api';

export type MCPTransport = 'stdio' | 'streamable_http' | 'sse';
export interface MCPTool { name: string; remote_name: string; description: string; parameters: Record<string, unknown> }
export interface MCPFields {
  name: string; transport: MCPTransport; url: string | null; command: string | null;
  args: string[]; timeout_seconds: number; enabled: boolean;
}
export interface MCPServer extends MCPFields {
  id: string; header_names: string[]; env_names: string[]; tools: MCPTool[]; tool_count: number;
}
export interface MCPSecrets { headers?: Record<string, string> | null; env?: Record<string, string> | null }
export type MCPServerInput = MCPFields & MCPSecrets & { id: string };
export type MCPServerPatch = Partial<MCPFields> & MCPSecrets;
export type MCPTestInput = MCPFields & MCPSecrets & { saved_server_id?: string };
export interface MCPTestResult { ok: true; latency_ms: number; tools: MCPTool[] }
export interface MCPImportResult { servers: MCPServer[]; warnings: string[] }
export interface MCPImportPreview extends MCPImportResult { conflicts: string[] }
const transports = new Set(['stdio', 'streamable_http', 'sse']);
function invalid(): never { throw new ApiError('MCP 响应格式不正确，请重试。', 502, 'invalid_response'); }
function strings(value: unknown): value is string[] { return Array.isArray(value) && value.every(item => typeof item === 'string'); }
function tool(value: unknown): MCPTool {
  if (!isRecord(value) || typeof value.name !== 'string' || typeof value.remote_name !== 'string'
    || typeof value.description !== 'string' || !isRecord(value.parameters)) invalid();
  return { name: value.name, remote_name: value.remote_name, description: value.description, parameters: value.parameters };
}
function tools(value: unknown): MCPTool[] { if (!Array.isArray(value)) invalid(); return value.map(tool); }
function server(value: unknown): MCPServer {
  if (!isRecord(value) || typeof value.id !== 'string' || typeof value.name !== 'string'
    || typeof value.transport !== 'string' || !transports.has(value.transport)
    || (value.url !== null && typeof value.url !== 'string') || (value.command !== null && typeof value.command !== 'string')
    || !strings(value.args) || typeof value.timeout_seconds !== 'number' || !Number.isFinite(value.timeout_seconds) || value.timeout_seconds <= 0
    || typeof value.enabled !== 'boolean' || !strings(value.header_names) || !strings(value.env_names)
    || !Number.isSafeInteger(value.tool_count) || Number(value.tool_count) < 0) invalid();
  const catalog = tools(value.tools);
  if (catalog.length !== value.tool_count) invalid();
  // Copy public fields only. Credential values never enter frontend state.
  return { id: value.id, name: value.name, transport: value.transport as MCPTransport,
    url: value.url as string | null, command: value.command as string | null, args: value.args,
    timeout_seconds: value.timeout_seconds, enabled: value.enabled, header_names: value.header_names,
    env_names: value.env_names, tools: catalog, tool_count: value.tool_count as number };
}
function imported(value: unknown): MCPImportResult {
  if (!isRecord(value) || !Array.isArray(value.servers) || !value.servers.length || !strings(value.warnings)) invalid();
  const servers = value.servers.map(server);
  if (servers.some(item => item.enabled || item.tool_count !== 0) || new Set(servers.map(item => item.id)).size !== servers.length) invalid();
  return { servers, warnings: value.warnings };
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
const path = (id: string) => `/mcp-servers/${encodeURIComponent(id)}`;
export const mcpSettingsApi = {
  async list(signal?: AbortSignal): Promise<MCPServer[]> {
    const result = await data('/mcp-servers', { signal });
    if (!Array.isArray(result)) invalid();
    return result.map(server);
  },
  async previewImport(configuration: string): Promise<MCPImportPreview> {
    const result = await data('/mcp-servers/import/preview', write('POST', { configuration }));
    const preview = imported(result);
    if (!isRecord(result) || !strings(result.conflicts)) invalid();
    return { ...preview, conflicts: result.conflicts };
  },
  async importConfiguration(configuration: string): Promise<MCPImportResult> {
    return imported(await data('/mcp-servers/import', write('POST', { configuration })));
  },
  async create(body: MCPServerInput): Promise<MCPServer> { return server(await data('/mcp-servers', write('POST', body))); },
  async update(id: string, body: MCPServerPatch): Promise<MCPServer> { return server(await data(path(id), write('PATCH', body))); },
  async refresh(id: string): Promise<MCPServer> { return server(await data(`${path(id)}/refresh`, write('POST', {}))); },
  async tools(id: string): Promise<MCPTool[]> { return tools(await data(`${path(id)}/tools`)); },
  async testConnection(body: MCPTestInput): Promise<MCPTestResult> {
    const result = await data('/mcp-servers/test', write('POST', body));
    if (!isRecord(result) || result.ok !== true || !Number.isSafeInteger(result.latency_ms) || Number(result.latency_ms) < 0) invalid();
    return { ok: true, latency_ms: result.latency_ms as number, tools: tools(result.tools) };
  },
  async remove(id: string): Promise<void> {
    const result = await data(path(id), { method: 'DELETE', headers: { 'Content-Type': 'application/json' } });
    if (!isRecord(result) || result.id !== id || result.deleted !== true) invalid();
  },
};
const importDetailMessages: Record<string, string> = {
  'each server must be a JSON object.': '服务配置必须是 JSON 对象。',
  'unsupported configuration fields; cwd and OAuth are unsupported.': '包含不支持的字段；暂不支持 cwd 或 OAuth。',
  'variable placeholders are unsupported; provide literal values.': '不支持变量占位符，请填写具体值。',
  'enabled and disabled must be JSON booleans.': 'enabled 和 disabled 必须是 JSON 布尔值。',
  'id must be 1–32 ASCII letters, digits, underscores or hyphens.': 'id 需符合 1–32 个英文字母、数字、下划线或连字符的标识规则。',
  'a single server must have an id or name.': '单服务配置必须提供 id 或 name。',
  'multiple entries resolve to the same server ID.': '多个配置生成了同一服务标识，请修改后重试。',
  'type/transport must be stdio, http, streamable_http or sse.': 'type/transport 需为 stdio、http、streamable_http 或 sse。',
  'type and transport disagree.': 'type 与 transport 指定的传输方式不一致。',
  'command and url cannot be combined.': '不能同时填写 command 与 url。',
  'stdio requires command and supports env, not url or headers.': 'stdio 需要 command，可使用 env，不能包含 url 或 headers。',
  'HTTP/SSE requires url and supports headers, not command, args or env.': 'HTTP/SSE 需要 url，可使用 headers，不能包含 command、args 或 env。',
};
function importInvalidError(message: string): string {
  const general: Record<string, string> = {
    'Import between 1 and 20 MCP servers at a time.': '每批需导入 1–20 个 MCP 服务，请调整数量后重试。',
    'Use valid UTF-8 JSON without duplicate keys, non-finite numbers or excessive nesting.': '请使用有效的 UTF-8 JSON；不允许重复键、非法数字或过深的嵌套。',
    'Credential values cannot also appear in public server configuration fields.': '凭据值不能同时出现在名称、命令、地址或参数等公开字段中，请仅放入 headers 或 env。',
    'The MCP import must contain valid JSON configuration.': 'JSON 配置语法不正确，请检查引号、逗号和括号。',
    'Provide an MCP server object, server map, or mcpServers object.': '请提供单个服务对象、服务名称映射或 mcpServers 对象。',
    'The mcpServers wrapper must contain only a server map.': 'mcpServers 外层只能包含服务名称映射，不能混入其他字段。',
    'The configuration must contain valid Unicode text.': '配置需包含有效的 Unicode 文本。',
  };
  if (general[message]) return general[message];
  const match = /^Server ([1-9][0-9]{0,2}): (.+)$/.exec(message);
  if (match) {
    let detail = importDetailMessages[match[2]];
    const fields = /^invalid ((?:id|name|type|transport|url|command|args|env|headers|timeout_seconds|enabled|disabled)(?:, (?:id|name|type|transport|url|command|args|env|headers|timeout_seconds|enabled|disabled))*)\.$/.exec(match[2]);
    if (fields) detail = `以下字段未通过校验：${fields[1]}。`;
    if (match[2] === 'invalid endpoint or parameters.') detail = '服务地址或参数未通过校验。';
    if (detail) return `第 ${match[1]} 个服务：${detail}`;
  }
  return 'JSON 配置未通过校验。请检查服务结构、字段类型和传输方式；不支持未知字段或变量占位符，请填写具体值。';
}
export function mcpImportWarning(warning: string): string {
  if (warning === 'Imported servers are saved disabled. Test and enable them separately.') return '导入的服务均保持禁用，请逐个测试并启用。';
  const managed = /^Server ([1-9][0-9]{0,2}): standard HTTP negotiation headers were omitted; the MCP client sets them automatically\.$/.exec(warning);
  if (managed) return `第 ${managed[1]} 个服务中的标准 Accept / Content-Type 已忽略，由 MCP 客户端自动设置；身份验证请求头会保留。`;
  const generated = /^Server ([1-9][0-9]{0,2}): a stable server ID was generated from its name\.$/.exec(warning);
  return generated ? `第 ${generated[1]} 个服务已根据名称生成稳定的服务标识。` : '请检查服务预览，确认配置后再导入。';
}
export function mcpSettingsError(error: unknown): string {
  if (!(error instanceof ApiError)) return 'MCP 操作未能完成，请稍后重试。';
  switch (error.code) {
    case 'mcp_import_invalid': return importInvalidError(error.message);
    case 'mcp_import_too_large': return 'JSON 配置超过导入限制（256 KiB），请缩小后分批导入。';
    case 'mcp_server_in_use': return '这个 MCP 服务正在被任务使用，请先停止任务或等待任务结束。';
    case 'mcp_auth_error': return 'MCP 服务拒绝了身份验证，请检查请求头中的凭据。';
    case 'mcp_timeout': return '连接 MCP 服务超时，请检查服务状态或调高超时时间。';
    case 'mcp_protocol_error': return '服务未返回有效的 MCP 响应或工具定义，请检查传输方式与服务地址。';
    case 'mcp_connection_error': return '无法连接 MCP 服务，请检查地址、启动命令及后端网络。';
    case 'mcp_server_not_found': return 'MCP 服务已不存在，请重新加载列表。';
    case 'mcp_server_exists': return '这个服务标识已存在，请使用其他标识。';
    case 'origin_not_allowed': return '当前页面没有管理 MCP 服务的权限，请检查后端允许访问的来源。';
    case 'invalid_request': return 'MCP 配置未通过校验，请检查字段和 JSON 格式。';
    case 'network_error': return '无法连接后端。保存结果可能尚未确认，请重新加载列表检查。';
    case 'invalid_response': return 'MCP 响应格式不正确，请检查后端服务。';
  }
  if (error.status === 409) return 'MCP 配置发生冲突，请重新加载后检查，或等待相关任务结束。';
  if (error.status === 404) return 'MCP 服务或管理接口不存在，请重新加载后重试。';
  if (error.status === 422 || error.status === 400) return 'MCP 配置未通过校验，请检查字段和 JSON 格式。';
  return 'MCP 操作失败，请检查配置后重试。';
}
