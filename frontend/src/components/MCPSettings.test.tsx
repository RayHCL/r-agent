import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { MCPSettings } from './MCPSettings';
import { ApiError } from '../lib/api';
import { mcpSettingsApi, type MCPServer, type MCPTestResult, type MCPImportPreview, type MCPImportResult } from '../lib/mcpSettings';

vi.mock('../lib/mcpSettings', async importOriginal => {
  const actual = await importOriginal<typeof import('../lib/mcpSettings')>();
  return { ...actual, mcpSettingsApi: { list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), refresh: vi.fn(), testConnection: vi.fn(), tools: vi.fn(), previewImport: vi.fn(), importConfiguration: vi.fn() } };
});
const api = vi.mocked(mcpSettingsApi);
const tool = { name: 'mcp_demo_read', remote_name: 'read', description: '读取知识库记录', parameters: { type: 'object', properties: { query: { type: 'string' } }, required: ['query'] } };
const saved: MCPServer = { id: 'demo', name: '知识库', transport: 'streamable_http', url: 'https://example.test/mcp', command: null, args: [], timeout_seconds: 30, enabled: false, header_names: ['Authorization'], env_names: [], tools: [tool], tool_count: 1 };
const tested: MCPTestResult = { ok: true, latency_ms: 15, tools: [tool] };
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>(done => { resolve = done; }); return { promise, resolve }; }
function mount() { const onClose = vi.fn(); const onSaved = vi.fn().mockResolvedValue(undefined); return { ...render(<MCPSettings onClose={onClose} onSaved={onSaved} />), onClose, onSaved }; }
async function ready() { await waitFor(() => expect(screen.getByRole('button', { name: '保存配置' })).toBeEnabled()); }
function change(label: string, value: string) { fireEvent.change(screen.getByLabelText(label, { exact: true }), { target: { value } }); }
beforeAll(() => Object.defineProperty(HTMLDialogElement.prototype, 'showModal', { configurable: true, value(this: HTMLDialogElement) { this.open = true; } }));
beforeEach(() => {
  vi.resetAllMocks();
  api.list.mockResolvedValue([saved]); api.create.mockResolvedValue(saved); api.update.mockResolvedValue(saved);
  api.refresh.mockResolvedValue(saved); api.remove.mockResolvedValue(undefined); api.testConnection.mockResolvedValue(tested);
});

describe('MCP management', () => {
  it('shows cached tools and masks saved credentials without assigning the mask as a value', async () => {
    mount(); await ready();
    const secret = screen.getByLabelText('请求头 JSON', { exact: true });
    expect(secret).toHaveAttribute('type', 'password'); expect(secret).toHaveValue(''); expect(secret).toHaveAttribute('placeholder', '********');
    expect(screen.getByText(/已保存：Authorization/)).toBeInTheDocument();
    const catalog = screen.getByRole('region', { name: '已保存的工具' });
    expect(within(catalog).getByText('read')).toBeInTheDocument();
    expect(within(catalog).getByLabelText('read 参数定义')).toHaveTextContent('query');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.update).toHaveBeenCalled());
    expect(api.update.mock.calls[0][1]).not.toHaveProperty('headers');
    expect(JSON.stringify(api.update.mock.calls)).not.toContain('********');
  });
  it('creates a disabled HTTP service with credential JSON and refreshes only the catalog', async () => {
    api.list.mockResolvedValue([]); const { onSaved } = mount(); await ready();
    change('服务标识', 'new-service'); change('服务名称', '搜索'); change('MCP 服务地址', 'https://search.test/mcp'); change('请求头 JSON', '{"Authorization":"Bearer secret"}');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    expect(api.create).toHaveBeenCalledWith(expect.objectContaining({ id: 'new-service', name: '搜索', transport: 'streamable_http', enabled: false, headers: { Authorization: 'Bearer secret' }, env: null }));
    expect(screen.getByLabelText('请求头 JSON', { exact: true })).toHaveValue('');
    expect(document.body.textContent).not.toContain('Bearer secret');
  });
  it('supports local commands with separated arguments and masked environment variables', async () => {
    api.list.mockResolvedValue([]); mount(); await ready();
    change('服务标识', 'local'); change('服务名称', '本地 MCP'); change('传输方式', 'stdio');
    change('启动命令', '/usr/bin/python3'); change('启动参数 JSON', '["/tmp/server.py", "argument with spaces"]'); change('环境变量 JSON', '{"TOKEN":"stdio-secret"}');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.create).toHaveBeenCalled());
    expect(api.create.mock.calls[0][0]).toMatchObject({ transport: 'stdio', url: null, command: '/usr/bin/python3', args: ['/tmp/server.py', 'argument with spaces'], env: { TOKEN: 'stdio-secret' }, headers: null });
  });
  it('can explicitly replace and clear saved headers instead of sending a placeholder', async () => {
    mount(); await ready(); change('请求头 JSON', '{"X-API-Key":"replacement"}');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.update).toHaveBeenCalledWith('demo', expect.objectContaining({ headers: { 'X-API-Key': 'replacement' } })));
    await ready(); fireEvent.click(screen.getByRole('checkbox', { name: '清除已保存的请求头' }));
    expect(screen.getByLabelText('请求头 JSON', { exact: true })).toBeDisabled();
    expect(screen.getByLabelText('请求头 JSON', { exact: true })).not.toHaveAttribute('placeholder', '********');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.update.mock.calls.at(-1)?.[1]).toMatchObject({ headers: null }));
  });
  it('enables and disables saved services with small explicit patches', async () => {
    api.update.mockResolvedValueOnce({ ...saved, enabled: true }).mockResolvedValueOnce(saved);
    const { onSaved } = mount(); await ready();
    fireEvent.click(screen.getByRole('button', { name: '启用服务' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    expect(api.update).toHaveBeenNthCalledWith(1, 'demo', { enabled: true });
    fireEvent.click(screen.getByRole('button', { name: '禁用服务' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(2));
    expect(api.update).toHaveBeenNthCalledWith(2, 'demo', { enabled: false });
  });
  it('refreshes tools from saved configuration but does not discard unsaved edits', async () => {
    const { onSaved } = mount(); await ready();
    change('服务名称', '未保存的名称');
    expect(screen.getByRole('button', { name: '刷新工具' })).toBeDisabled(); expect(screen.getByRole('button', { name: '启用服务' })).toBeDisabled();
    change('服务名称', saved.name); fireEvent.click(screen.getByRole('button', { name: '刷新工具' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce()); expect(api.refresh).toHaveBeenCalledWith('demo');
  });
  it('requires confirming deletion and clears the edit form after removing the service', async () => {
    const { onSaved } = mount(); await ready(); fireEvent.click(screen.getByRole('button', { name: '删除服务' }));
    expect(api.remove).not.toHaveBeenCalled(); fireEvent.click(screen.getByRole('button', { name: '确认删除服务' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce()); expect(api.remove).toHaveBeenCalledWith('demo');
    expect(screen.getByLabelText('服务标识', { exact: true })).toHaveValue(''); expect(screen.getByText('MCP 服务已删除。')).toBeInTheDocument();
  });
  it('shows a safe in-use error and preserves pending edits on failure', async () => {
    api.update.mockRejectedValue(new ApiError('command leaked secret', 409, 'mcp_server_in_use'));
    const { onSaved } = mount(); await ready(); change('服务名称', '保留编辑');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('正在被任务使用'); expect(document.body.textContent).not.toContain('leaked secret');
    expect(screen.getByLabelText('服务名称', { exact: true })).toHaveValue('保留编辑'); expect(onSaved).not.toHaveBeenCalled();
  });
  it.each([['请求头 JSON', '{"token":7}', '值必须是字符串'], ['超时时间（秒）', '0', '1 到 120'], ['MCP 服务地址', 'https://name:secret@example.test/mcp', '不能包含账号']])('rejects invalid %s before making requests', async (label, value, explanation) => {
    mount(); await ready(); change(label, value); fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(explanation); expect(api.testConnection).not.toHaveBeenCalled();
  });
  it('does not accept shell command strings as argument arrays', async () => {
    mount(); await ready(); change('传输方式', 'stdio'); change('启动命令', 'node'); change('启动参数 JSON', 'server.js --flag');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('字符串 JSON 数组'); expect(api.testConnection).not.toHaveBeenCalled();
  });
});

describe('MCP connection testing', () => {
  it('tests an unsaved draft without an ID, shows discovered tools and retains the secret for saving', async () => {
    api.list.mockResolvedValue([]); const storage = vi.spyOn(Storage.prototype, 'setItem'); const { onSaved } = mount(); await ready();
    change('服务名称', '草稿'); change('MCP 服务地址', 'https://example.test/mcp'); change('请求头 JSON', '{"Authorization":"Bearer draft-secret"}');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    expect(await screen.findByRole('status')).toHaveTextContent('耗时 15 ms，发现 1 个工具');
    expect(screen.getByRole('region', { name: '本次测试发现的工具' })).toHaveTextContent('read');
    expect(api.testConnection.mock.calls[0][0]).not.toHaveProperty('id'); expect(api.testConnection.mock.calls[0][0]).not.toHaveProperty('saved_server_id');
    expect(api.create).not.toHaveBeenCalled(); expect(onSaved).not.toHaveBeenCalled(); expect(storage).not.toHaveBeenCalled();
    expect(screen.getByLabelText('请求头 JSON', { exact: true })).toHaveValue('{"Authorization":"Bearer draft-secret"}');
    expect(document.body.textContent).not.toContain('draft-secret');
  });
  it('reuses a stored credential when blank and invalidates test results when any field changes', async () => {
    mount(); await ready(); fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    await screen.findByRole('region', { name: '本次测试发现的工具' });
    expect(api.testConnection.mock.calls[0][0]).toMatchObject({ saved_server_id: 'demo' });
    expect(api.testConnection.mock.calls[0][0]).not.toHaveProperty('headers'); expect(JSON.stringify(api.testConnection.mock.calls)).not.toContain('********');
    change('超时时间（秒）', '60'); expect(screen.queryByRole('region', { name: '本次测试发现的工具' })).not.toBeInTheDocument();
    expect(screen.queryByText(/连接测试成功/)).not.toBeInTheDocument();
  });
  it('locks forms, navigation, close and repeated requests during testing', async () => {
    const pending = deferred<MCPTestResult>(); api.testConnection.mockReturnValue(pending.promise);
    const { onClose } = mount(); await ready(); fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    expect(screen.getByLabelText('服务名称', { exact: true })).toBeDisabled(); expect(screen.getByRole('button', { name: '保存配置' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '添加服务' })).toBeDisabled(); expect(screen.getByRole('button', { name: '启用服务' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '测试中…' })); fireEvent.click(screen.getByRole('button', { name: '关闭弹窗' }));
    fireEvent(screen.getByRole('dialog'), new Event('cancel', { cancelable: true }));
    expect(onClose).not.toHaveBeenCalled(); expect(api.testConnection).toHaveBeenCalledOnce();
    await act(async () => pending.resolve(tested));
  });
  it('clears typed credentials and temporary results when switching to another server', async () => {
    mount(); await ready(); change('请求头 JSON', '{"Token":"temp-secret"}');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' })); await screen.findByText(/连接测试成功/);
    fireEvent.click(screen.getByRole('button', { name: '添加服务' }));
    expect(screen.getByLabelText('请求头 JSON', { exact: true })).toHaveValue(''); expect(screen.queryByText(/连接测试成功/)).not.toBeInTheDocument();
  });
});

const importWarning = 'Imported servers are saved disabled. Test and enable them separately.';
const importedHTTP: MCPServer = { ...saved, id: 'remote-import', name: '导入远程服务', enabled: false, tools: [], tool_count: 0 };
const importedLocal: MCPServer = { ...importedHTTP, id: 'local-import', name: '导入本地服务', transport: 'stdio', command: 'node', url: null, args: ['server.js', '--token', 'argument-value'], header_names: [], env_names: ['API_TOKEN'] };
const importPreview: MCPImportPreview = { servers: [importedHTTP, importedLocal], conflicts: [], warnings: [importWarning] };
const configuration = JSON.stringify({ mcpServers: {
  'remote-import': { url: 'https://example.test/mcp', headers: { Authorization: 'Bearer private-header-value' } },
  'local-import': { command: 'node', args: ['server.js'], env: { API_TOKEN: 'private-env-value' } },
} });
async function openImport() {
  await ready(); fireEvent.click(screen.getByRole('button', { name: 'JSON 导入' }));
  change('MCP JSON 配置', configuration); fireEvent.click(screen.getByRole('button', { name: '预览配置' }));
  await screen.findByText(/原始 JSON 已隐藏/);
}
describe('MCP JSON batch import', () => {
  beforeEach(() => {
    api.previewImport.mockResolvedValue(importPreview);
    api.importConfiguration.mockResolvedValue({ servers: importPreview.servers, warnings: [importWarning] });
  });
  it('shows credential names only after preview, imports disabled services and selects the first one without connecting', async () => {
    const storage = vi.spyOn(Storage.prototype, 'setItem'); const { onSaved } = mount(); await openImport();
    expect(api.previewImport).toHaveBeenCalledWith(configuration); expect(screen.queryByRole('textbox', { name: 'MCP JSON 配置' })).not.toBeInTheDocument();
    const preview = screen.getByLabelText('服务导入预览'); expect(preview).toHaveTextContent('Authorization'); expect(preview).toHaveTextContent('API_TOKEN');
    expect(preview).toHaveTextContent('https://example.test/mcp'); expect(preview).toHaveTextContent('node'); expect(preview).toHaveTextContent('3 项');
    expect(document.body.textContent).not.toContain('private-header-value'); expect(document.body.textContent).not.toContain('private-env-value'); expect(document.body.textContent).not.toContain('argument-value');
    expect(api.importConfiguration).not.toHaveBeenCalled(); expect(api.testConnection).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '确认导入' })); await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    expect(api.importConfiguration).toHaveBeenCalledWith(configuration); expect(screen.getByLabelText('服务标识', { exact: true })).toHaveValue('remote-import');
    expect(screen.getByRole('checkbox', { name: '保存后启用服务' })).not.toBeChecked(); expect(screen.getByLabelText('请求头 JSON', { exact: true })).toHaveValue('');
    expect(screen.getByLabelText('请求头 JSON', { exact: true })).toHaveAttribute('placeholder', '********');
    expect(screen.getByText(/已导入 2 个 MCP 服务/)).toHaveTextContent('先测试连接'); expect(storage).not.toHaveBeenCalled();
    expect(api.create).not.toHaveBeenCalled(); expect(api.update).not.toHaveBeenCalled(); expect(api.testConnection).not.toHaveBeenCalled(); expect(api.refresh).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'JSON 导入' })); expect(screen.getByRole('textbox', { name: 'MCP JSON 配置' })).toHaveValue('');
  });
  it('blocks the entire import on preview conflicts and invalidates preview when editing', async () => {
    api.previewImport.mockResolvedValueOnce({ ...importPreview, conflicts: ['remote-import'] }); mount(); await openImport();
    expect(screen.getByRole('alert')).toHaveTextContent('remote-import'); expect(screen.getByRole('button', { name: '确认导入' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '确认导入' })); expect(api.importConfiguration).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '修改 JSON' })); expect(screen.getByRole('textbox', { name: 'MCP JSON 配置' })).toHaveValue(configuration);
    expect(screen.queryByLabelText('服务导入预览')).not.toBeInTheDocument(); expect(screen.queryByRole('button', { name: '确认导入' })).not.toBeInTheDocument();
    const changed = configuration.replaceAll('remote-import', 'new-remote'); change('MCP JSON 配置', changed);
    fireEvent.click(screen.getByRole('button', { name: '预览配置' })); await screen.findByText(/原始 JSON 已隐藏/);
    expect(api.previewImport).toHaveBeenLastCalledWith(changed); expect(screen.getByRole('button', { name: '确认导入' })).toBeEnabled();
  });
  it('locks close, navigation and duplicate requests while previewing or importing', async () => {
    const previewing = deferred<MCPImportPreview>(); api.previewImport.mockReturnValueOnce(previewing.promise);
    const { onClose } = mount(); await ready(); fireEvent.click(screen.getByRole('button', { name: 'JSON 导入' })); change('MCP JSON 配置', configuration);
    fireEvent.click(screen.getByRole('button', { name: '预览配置' })); expect(screen.getByRole('textbox', { name: 'MCP JSON 配置' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '正在预览…' })); fireEvent.click(screen.getByRole('button', { name: '关闭弹窗' })); fireEvent(screen.getByRole('dialog'), new Event('cancel', { cancelable: true }));
    expect(onClose).not.toHaveBeenCalled(); expect(api.previewImport).toHaveBeenCalledOnce(); expect(screen.getByRole('button', { name: '添加服务' })).toBeDisabled();
    await act(async () => previewing.resolve(importPreview));
    const importing = deferred<MCPImportResult>(); api.importConfiguration.mockReturnValueOnce(importing.promise);
    fireEvent.click(screen.getByRole('button', { name: '确认导入' })); fireEvent.click(screen.getByRole('button', { name: '正在导入…' })); fireEvent.click(screen.getByRole('button', { name: '关闭弹窗' }));
    expect(onClose).not.toHaveBeenCalled(); expect(api.importConfiguration).toHaveBeenCalledOnce(); expect(screen.getByRole('button', { name: '修改 JSON' })).toBeDisabled();
    await act(async () => importing.resolve({ servers: importPreview.servers, warnings: [] }));
    expect(screen.getByRole('button', { name: '添加服务' })).toBeEnabled();
  });
  it('shows safe field-level validation errors without rendering raw backend diagnostics', async () => {
    api.previewImport.mockRejectedValueOnce(new ApiError('Server 2: invalid env.', 422, 'mcp_import_invalid')).mockRejectedValueOnce(new ApiError('private-backend-diagnostic', 422, 'mcp_import_invalid'));
    mount(); await ready(); fireEvent.click(screen.getByRole('button', { name: 'JSON 导入' })); change('MCP JSON 配置', configuration);
    fireEvent.click(screen.getByRole('button', { name: '预览配置' })); expect(await screen.findByRole('alert')).toHaveTextContent('第 2 个服务：以下字段未通过校验：env');
    await waitFor(() => expect(screen.getByRole('button', { name: '预览配置' })).toBeEnabled()); fireEvent.click(screen.getByRole('button', { name: '预览配置' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('JSON 配置未通过校验')); expect(screen.getByRole('alert')).not.toHaveTextContent('private-backend-diagnostic');
    expect(screen.getByRole('textbox', { name: 'MCP JSON 配置' })).toHaveValue(configuration); expect(api.importConfiguration).not.toHaveBeenCalled();
  });
  it('retains preview and refuses a stale conflict without overwriting existing services', async () => {
    api.importConfiguration.mockRejectedValue(new ApiError('hidden server details', 409, 'mcp_server_exists')); const { onSaved } = mount(); await openImport();
    fireEvent.click(screen.getByRole('button', { name: '确认导入' })); expect(await screen.findByRole('alert')).toHaveTextContent('整批配置未导入');
    expect(screen.getByRole('button', { name: '确认导入' })).toBeDisabled(); expect(onSaved).not.toHaveBeenCalled(); expect(api.update).not.toHaveBeenCalled();
    expect(screen.getByLabelText('服务导入预览')).toBeInTheDocument(); expect(document.body.textContent).not.toContain('hidden server details');
  });
  it('does not automatically retry an uncertain import and provides a list reload before another attempt', async () => {
    api.importConfiguration.mockRejectedValue(new ApiError('network-private-details', 0, 'network_error')); mount(); await openImport();
    fireEvent.click(screen.getByRole('button', { name: '确认导入' })); expect(await screen.findByRole('alert')).toHaveTextContent('导入结果尚未确认');
    expect(screen.queryByRole('button', { name: '确认导入' })).not.toBeInTheDocument(); expect(api.importConfiguration).toHaveBeenCalledOnce();
    api.list.mockResolvedValue([saved, importedHTTP, importedLocal]); fireEvent.click(screen.getByRole('button', { name: '重新加载服务列表' }));
    await ready(); await waitFor(() => expect(api.list).toHaveBeenCalledTimes(2)); expect(api.importConfiguration).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole('button', { name: 'JSON 导入' })); expect(screen.getByRole('textbox', { name: 'MCP JSON 配置' })).toHaveValue('');
  });
  it('clears the raw import configuration when exiting import or closing the dialog', async () => {
    const { onClose } = mount(); await ready(); fireEvent.click(screen.getByRole('button', { name: 'JSON 导入' })); change('MCP JSON 配置', configuration);
    fireEvent.click(screen.getByRole('button', { name: '添加服务' })); fireEvent.click(screen.getByRole('button', { name: 'JSON 导入' })); expect(screen.getByRole('textbox', { name: 'MCP JSON 配置' })).toHaveValue('');
    change('MCP JSON 配置', configuration); fireEvent.click(screen.getByRole('button', { name: '关闭' })); expect(onClose).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole('button', { name: 'JSON 导入' })); expect(screen.getByRole('textbox', { name: 'MCP JSON 配置' })).toHaveValue('');
  });
  it('keeps successful import selected if refreshing chat tools fails', async () => {
    const { onSaved } = mount(); onSaved.mockRejectedValue(new Error('offline')); await openImport();
    fireEvent.click(screen.getByRole('button', { name: '确认导入' })); await screen.findByText(/配置已保存，但聊天区的工具列表刷新失败/);
    expect(screen.getByLabelText('服务标识', { exact: true })).toHaveValue('remote-import'); expect(api.importConfiguration).toHaveBeenCalledOnce();
    expect(screen.queryByRole('button', { name: '确认导入' })).not.toBeInTheDocument();
  });
});
