import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ModelSettings } from './ModelSettings';
import { ApiError } from '../lib/api';
import { modelSettingsApi, type ModelConfiguration, type ModelConnectionResult } from '../lib/modelSettings';
import { modelDiscoveryApi } from '../lib/modelDiscovery';

vi.mock('../lib/modelDiscovery', async importOriginal => ({
  ...await importOriginal<typeof import('../lib/modelDiscovery')>(),
  modelDiscoveryApi: { discover: vi.fn(), importModels: vi.fn() },
}));

vi.mock('./SessionTitleSettings', () => ({ SessionTitleSettings: () => null }));

vi.mock('../lib/modelSettings', async importOriginal => {
  const original = await importOriginal<typeof import('../lib/modelSettings')>();
  return { ...original, modelSettingsApi: { list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), testConnection: vi.fn() } };
});
const api = vi.mocked(modelSettingsApi);
const saved: ModelConfiguration = {
  id: 'my-model', protocol: 'openai_chat', model: 'upstream-model', base_url: 'https://model.example/v1',
  supported_options: ['max_output_tokens', 'temperature'], supports_tools: true, supports_streaming: true,
  chat_max_tokens_field: 'max_completion_tokens', auth_mode: 'api_key', api_key_configured: true,
};
const connected: ModelConnectionResult = { ok: true, latency_ms: 125, protocol: 'openai_chat', model: 'upstream-model', stream: true, usage: { input_tokens: 4, output_tokens: 1, total_tokens: 5 } };
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>(done => { resolve = done; }); return { promise, resolve }; }
function mount() { const onClose = vi.fn(); const onSaved = vi.fn().mockResolvedValue(undefined); return { ...render(<ModelSettings onClose={onClose} onSaved={onSaved} />), onClose, onSaved }; }
async function ready() { await waitFor(() => expect(screen.getByRole('button', { name: '保存配置' })).toBeEnabled()); }
function change(label: string, value: string) { fireEvent.change(screen.getByLabelText(label, { exact: true }), { target: { value } }); }
beforeAll(() => Object.defineProperty(HTMLDialogElement.prototype, 'showModal', { configurable: true, value(this: HTMLDialogElement) { this.open = true; } }));
beforeEach(() => {
  vi.resetAllMocks(); localStorage.clear();
  api.list.mockResolvedValue([saved]); api.update.mockResolvedValue(saved); api.create.mockResolvedValue(saved); api.remove.mockResolvedValue(undefined);
  api.testConnection.mockResolvedValue(connected);
});

describe('model settings form', () => {
  it('keeps model edits and an unsaved key when switching settings pages', async () => {
    mount(); await ready(); change('模型名称', 'draft-model'); change('API Key', 'unsaved-test-key');
    expect(screen.getByText('未保存')).toBeVisible();
    fireEvent.click(screen.getByRole('tab', { name: '会话命名' }));
    expect(screen.getByRole('tabpanel', { name: '会话命名' })).toBeVisible();
    expect(screen.queryByRole('button', { name: '保存配置' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab', { name: /模型服务/ }));
    expect(screen.getByLabelText('模型名称', { exact: true })).toHaveValue('draft-model');
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveValue('unsaved-test-key');
    expect(api.update).not.toHaveBeenCalled();
  });

  it('filters the model catalog without changing the current form and supports the compact selector', async () => {
    api.list.mockResolvedValue([saved, { ...saved, id: 'second', model: 'another-upstream' }]);
    mount(); await ready(); change('模型名称', 'current-draft');
    change('搜索已配置模型', 'another-upstream');
    expect(screen.queryByRole('button', { name: 'my-modelupstream-model' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'secondanother-upstream' })).toBeInTheDocument();
    expect(screen.getByLabelText('模型名称', { exact: true })).toHaveValue('current-draft');
    change('编辑的模型', 'second');
    expect(screen.getByLabelText('模型名称', { exact: true })).toHaveValue('another-upstream');
  });

  it('supports keyboard navigation between settings tabs', async () => {
    mount(); await ready();
    const modelsTab = screen.getByRole('tab', { name: /模型服务/ });
    modelsTab.focus(); fireEvent.keyDown(modelsTab, { key: 'ArrowRight' });
    expect(screen.getByRole('tab', { name: '会话命名' })).toHaveFocus();
    expect(screen.getByRole('tab', { name: '会话命名' })).toHaveAttribute('aria-selected', 'true');
    fireEvent.keyDown(screen.getByRole('tab', { name: '会话命名' }), { key: 'Home' });
    expect(modelsTab).toHaveFocus(); expect(modelsTab).toHaveAttribute('aria-selected', 'true');
  });

  it('opens automatic discovery and refreshes configured models after a batch import', async () => {
    const { onSaved } = mount(); await ready();
    vi.mocked(modelDiscoveryApi.discover).mockResolvedValue({ discovery_id: 'preview', expires_in_seconds: 600, models: [{ id: 'small', name: 'Small', chat_supported: true, supports_tools: true, supports_streaming: true, context_window_tokens: 128000, already_configured: false }] });
    vi.mocked(modelDiscoveryApi.importModels).mockResolvedValue({ added: ['small'], skipped: [] });
    api.list.mockResolvedValue([saved, { ...saved, id: 'small', model: 'small-model' }]);
    fireEvent.click(screen.getByRole('button', { name: '自动获取模型' }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型列表' }));
    fireEvent.click(await screen.findByRole('button', { name: '添加所选模型（1）' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(undefined));
    expect(screen.getByRole('button', { name: /small\s*small-model/ })).toBeInTheDocument();
    expect(vi.mocked(modelDiscoveryApi.discover)).toHaveBeenCalledWith(expect.objectContaining({ saved_model_id: saved.id, base_url: saved.base_url }));
    expect(vi.mocked(modelDiscoveryApi.discover).mock.calls[0][0]).not.toHaveProperty('api_key');
  });

  it('defaults to automatic limits and only exposes output overrides in advanced settings', async () => {
    api.update.mockResolvedValueOnce({ ...saved, default_max_output_tokens: 8192 });
    mount(); await ready();
    expect(screen.queryByLabelText('工作输入预算（tokens）')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('上下文安全余量（tokens）')).not.toBeInTheDocument();
    expect(screen.getByLabelText('单次输出上限（tokens）')).not.toBeVisible();
    fireEvent.click(screen.getByText('能力与高级设置'));
    expect(screen.getByLabelText('单次输出上限（tokens）')).toHaveValue(null);
    expect(screen.getByLabelText('上下文窗口（tokens）')).toHaveValue(null);
    change('单次输出上限（tokens）', '8192');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.update).toHaveBeenCalledWith(saved.id, expect.objectContaining({ default_max_output_tokens: 8192 })));
    expect(api.update.mock.calls[0][1]).not.toHaveProperty('working_context_tokens');
    expect(api.update.mock.calls[0][1]).not.toHaveProperty('context_safety_margin_tokens');
    expect(api.update.mock.calls[0][1]).not.toHaveProperty('max_output_tokens');
    await ready();
    change('单次输出上限（tokens）', '');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.update).toHaveBeenLastCalledWith(saved.id, expect.objectContaining({ default_max_output_tokens: null })));
  });
  it.each(['0', '131073', '-1'])('rejects invalid output override %s', async value => {
    mount(); await ready();
    fireEvent.click(screen.getByText('能力与高级设置'));
    change('单次输出上限（tokens）', value);
    fireEvent.submit(screen.getByRole('button', { name: '保存配置' }).closest('form')!);
    expect(await screen.findByRole('alert')).toHaveTextContent('之间的整数');
    expect(api.update).not.toHaveBeenCalled();
  });
  it('saves an optional context window and allows clearing it back to unknown', async () => {
    api.update.mockResolvedValueOnce({ ...saved, context_window_tokens: 128000 });
    mount(); await ready();
    change('上下文窗口（tokens）', '128000');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.update).toHaveBeenCalledWith(saved.id, expect.objectContaining({ context_window_tokens: 128000 })));
    await waitFor(() => expect(screen.getByRole('button', { name: '保存配置' })).toBeEnabled());
    change('上下文窗口（tokens）', '');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.update).toHaveBeenLastCalledWith(saved.id, expect.objectContaining({ context_window_tokens: null })));
  });
  it('shows configured status without reading a secret and keeps it when editing other fields', async () => {
    const { onSaved } = mount(); await ready();
    expect(screen.getByText('密钥已配置')).toBeInTheDocument();
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveValue('');
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveAttribute('placeholder', '********');
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveAttribute('type', 'password');
    expect(screen.getByLabelText('模型标识', { exact: true })).toBeDisabled();
    change('模型名称', 'updated-model');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(saved.id));
    const patch = api.update.mock.calls[0][1];
    expect(patch.model).toBe('updated-model'); expect(patch).not.toHaveProperty('api_key'); expect(patch).not.toHaveProperty('id');
    expect(JSON.stringify(patch)).not.toContain('********');
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveAttribute('placeholder', '********');
  });
  it('replaces a key, clears the input after saving, and never writes browser storage', async () => {
    const storage = vi.spyOn(Storage.prototype, 'setItem');
    mount(); await ready(); change('API Key', 'new-test-secret');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.update).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByLabelText('API Key', { exact: true })).toHaveValue(''));
    expect(api.update.mock.calls[0][1].api_key).toBe('new-test-secret');
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveAttribute('placeholder', '********');
    expect(storage).not.toHaveBeenCalled(); expect(document.body.textContent).not.toContain('new-test-secret');
  });
  it('clears an existing key only through an explicit choice', async () => {
    api.update.mockResolvedValue({ ...saved, api_key_configured: false });
    mount(); await ready();
    fireEvent.click(screen.getByLabelText('清除已保存的 API Key'));
    expect(screen.getByLabelText('API Key', { exact: true })).toBeDisabled();
    expect(screen.getByLabelText('API Key', { exact: true })).not.toHaveAttribute('placeholder', '********');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(screen.getByText('密钥未配置')).toBeInTheDocument());
    expect(api.update.mock.calls[0][1].api_key).toBeNull();
  });
  it('creates a model, selects its saved record, and notifies the chat model selector', async () => {
    api.list.mockResolvedValue([]);
    const created = { ...saved, id: 'new-model', model: 'real-model' };
    api.create.mockResolvedValue(created);
    const { onSaved } = mount(); await ready();
    change('模型标识', 'new-model'); change('模型名称', 'real-model'); change('API 地址', 'https://model.example/v1'); change('API Key', 'new-key');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith('new-model'));
    expect(api.create).toHaveBeenCalledWith(expect.objectContaining({ id: 'new-model', model: 'real-model', api_key: 'new-key' }));
    expect(screen.getByRole('heading', { name: '编辑模型' })).toBeInTheDocument();
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveValue('');
  });
  it('uses keyless authentication only when explicitly selected', async () => {
    api.update.mockResolvedValue({ ...saved, auth_mode: 'none', api_key_configured: false });
    mount(); await ready(); change('API Key', 'unused-secret'); change('验证方式', 'none');
    expect(screen.queryByLabelText('API Key', { exact: true })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.update).toHaveBeenCalled());
    expect(api.update.mock.calls[0][1]).toMatchObject({ auth_mode: 'none', api_key: null });
    expect(JSON.stringify(api.update.mock.calls)).not.toContain('unused-secret');
  });
  it('keeps the form on failure and shows a sanitized in-use error', async () => {
    api.update.mockRejectedValue(new ApiError('server echoed private-key', 409, 'model_in_use'));
    const { onClose, onSaved } = mount(); await ready(); change('模型名称', 'not-lost');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('正在被任务使用');
    expect(screen.getByLabelText('模型名称', { exact: true })).toHaveValue('not-lost');
    expect(document.body.textContent).not.toContain('private-key'); expect(onClose).not.toHaveBeenCalled(); expect(onSaved).not.toHaveBeenCalled();
  });
  it('prevents switching and repeated saves while a request is pending', async () => {
    const pending = deferred<ModelConfiguration>(); api.update.mockReturnValue(pending.promise);
    mount(); await ready(); fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    expect(screen.getByRole('button', { name: '添加模型' })).toBeDisabled();
    expect(screen.getByRole('tab', { name: '会话命名' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '正在保存…' })).toBeDisabled();
    expect(screen.getByLabelText('模型名称', { exact: true })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '正在保存…' }));
    expect(api.update).toHaveBeenCalledTimes(1);
    await act(async () => pending.resolve(saved));
  });
  it('keeps the dialog open when close controls are used during a pending save', async () => {
    const pending = deferred<ModelConfiguration>(); api.update.mockReturnValue(pending.promise);
    const { onClose } = mount(); await ready();
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    fireEvent.click(screen.getByRole('button', { name: '关闭弹窗' }));
    fireEvent.click(screen.getByRole('dialog'));
    const cancel = new Event('cancel', { cancelable: true });
    fireEvent(screen.getByRole('dialog'), cancel);
    expect(onClose).not.toHaveBeenCalled();
    expect(cancel.defaultPrevented).toBe(true);
    await act(async () => pending.resolve(saved));
    fireEvent.click(screen.getByRole('button', { name: '关闭弹窗' }));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it('requires confirming deletion and refreshes the chat catalog afterwards', async () => {
    const { onSaved } = mount(); await ready();
    fireEvent.click(screen.getByRole('button', { name: '删除配置' }));
    expect(api.remove).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '确认删除配置' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(undefined));
    expect(api.remove).toHaveBeenCalledWith(saved.id);
    expect(screen.getByLabelText('模型标识', { exact: true })).toHaveValue('');
    expect(screen.getByText('模型配置已删除。已有聊天记录会保留。')).toBeInTheDocument();
  });
  it('discards a typed key when changing to another model or adding a model', async () => {
    mount(); await ready(); change('API Key', 'never-retain');
    fireEvent.click(screen.getByRole('button', { name: '添加模型' }));
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveValue('');
    expect(screen.getByLabelText('模型名称', { exact: true })).toHaveValue('');
    fireEvent.click(screen.getByRole('button', { name: 'my-modelupstream-model' }));
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveValue('');
  });
  it('removes stop from supported options when switching to Responses', async () => {
    api.list.mockResolvedValue([{ ...saved, supported_options: ['max_output_tokens', 'stop'] }]);
    mount(); await ready(); change('接入协议', 'openai_responses'); change('API Key', 'replacement');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.update).toHaveBeenCalled());
    expect(api.update.mock.calls[0][1].supported_options).toEqual(['max_output_tokens']);
  });
  it.each([['接入协议', 'openai_responses'], ['API 地址', 'https://new.example/v1']])(
    'requires an explicit credential decision when changing %s', async (field, value) => {
      mount(); await ready(); change(field, value);
      for (const name of ['测试连接', '保存配置']) {
        fireEvent.click(screen.getByRole('button', { name }));
        expect(await screen.findByRole('alert')).toHaveTextContent('重新输入 API Key');
      }
      expect(api.testConnection).not.toHaveBeenCalled();
      expect(api.update).not.toHaveBeenCalled();
    },
  );
  it('does not send credentials embedded in an API address', async () => {
    mount(); await ready(); change('API 地址', 'https://user:password@model.example/v1');
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('不能包含账号'); expect(api.update).not.toHaveBeenCalled();
  });
});

describe('model connection test', () => {
  it('tests an unsaved draft without an alias or saving, keeps the key for subsequent save', async () => {
    api.list.mockResolvedValue([]);
    const storage = vi.spyOn(Storage.prototype, 'setItem');
    const { onSaved } = mount(); await ready();
    change('模型名称', 'draft-model'); change('API 地址', 'https://new.example/v1'); change('API Key', 'draft-key');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    expect(await screen.findByRole('status')).toHaveTextContent('连接测试成功，耗时 125 ms');
    const body = api.testConnection.mock.calls[0][0];
    expect(body).toMatchObject({ model: 'draft-model', base_url: 'https://new.example/v1', api_key: 'draft-key', protocol: 'openai_chat', supports_streaming: true, max_output_tokens: 4096 });
    expect(body).not.toHaveProperty('id'); expect(body).not.toHaveProperty('saved_model_id');
    expect(api.create).not.toHaveBeenCalled(); expect(api.update).not.toHaveBeenCalled(); expect(onSaved).not.toHaveBeenCalled();
    expect(storage).not.toHaveBeenCalled(); expect(screen.getByLabelText('API Key', { exact: true })).toHaveValue('draft-key');
    expect(document.body.textContent).not.toContain('draft-key');
    change('模型标识', 'draft-alias');
    expect(screen.queryByText(/连接测试成功/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.create).toHaveBeenCalledWith(expect.objectContaining({ id: 'draft-alias', api_key: 'draft-key' })));
    expect(api.create.mock.calls[0][0]).not.toHaveProperty('max_output_tokens');
  });
  it('only enables the synthetic tool probe on explicit request', async () => {
    mount(); await ready();
    fireEvent.click(screen.getByLabelText('测试工具调用和结果续接'));
    expect(screen.getByText(/最多两次/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    await screen.findByText(/工具调用和结果续接测试成功/);
    expect(api.testConnection.mock.calls[0][0]).toMatchObject({ test_tools: true });
    fireEvent.click(screen.getByLabelText('测试工具调用和结果续接'));
    expect(screen.queryByText(/续接测试成功/)).not.toBeInTheDocument();
    expect(api.update).not.toHaveBeenCalled();
  });
  it('uses the selected budget only for testing and invalidates results when it changes', async () => {
    mount(); await ready();
    expect(screen.getByLabelText('测试输出上限', { exact: true })).toHaveValue('4096');
    change('测试输出上限', '8192');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    await screen.findByText(/连接测试成功/);
    expect(api.testConnection.mock.calls[0][0]).toMatchObject({ max_output_tokens: 8192 });
    change('测试输出上限', '16384');
    expect(screen.queryByText(/连接测试成功/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(api.update).toHaveBeenCalled());
    expect(api.update.mock.calls[0][1]).not.toHaveProperty('max_output_tokens');
  });
  it('explains truncation safely and permits a retry with a larger budget', async () => {
    api.testConnection.mockRejectedValueOnce(new ApiError('provider exposed private-key', 502, 'connection_test_output_limit'));
    mount(); await ready(); change('API Key', 'private-key');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('在生成正文前达到测试输出上限');
    expect(screen.getByRole('alert')).toHaveTextContent('调高“测试输出上限”');
    expect(document.body.textContent).not.toContain('private-key');
    change('测试输出上限', '8192');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveValue('private-key');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    await screen.findByText(/连接测试成功/);
    expect(api.testConnection.mock.calls[1][0]).toMatchObject({ max_output_tokens: 8192, api_key: 'private-key' });
  });
  it('disables the test budget until the model list has loaded', async () => {
    const pending = deferred<ModelConfiguration[]>(); api.list.mockReturnValue(pending.promise);
    mount();
    expect(screen.getByLabelText('测试输出上限', { exact: true })).toBeDisabled();
    await act(async () => pending.resolve([saved]));
    expect(screen.getByLabelText('测试输出上限', { exact: true })).toBeEnabled();
  });
  it('tests current fields using a saved key when its input is empty', async () => {
    mount(); await ready(); change('模型名称', 'changed-before-save');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    await screen.findByText(/连接测试成功/);
    expect(api.testConnection).toHaveBeenCalledWith(expect.objectContaining({ saved_model_id: saved.id, model: 'changed-before-save', auth_mode: 'api_key' }));
    expect(api.testConnection.mock.calls[0][0]).not.toHaveProperty('api_key');
    expect(JSON.stringify(api.testConnection.mock.calls[0][0])).not.toContain('********');
    expect(api.update).not.toHaveBeenCalled();
  });
  it('uses a replacement key only for the test and preserves it for a later save', async () => {
    mount(); await ready(); change('API Key', 'replacement-key');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    await screen.findByText(/连接测试成功/);
    expect(api.testConnection.mock.calls[0][0]).toMatchObject({ saved_model_id: saved.id, api_key: 'replacement-key' });
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveValue('replacement-key');
    expect(api.update).not.toHaveBeenCalled();
  });
  it('passes an explicit cleared key instead of falling back to the saved secret', async () => {
    api.testConnection.mockRejectedValue(new ApiError('hidden-secret', 422, 'missing_api_key'));
    mount(); await ready(); fireEvent.click(screen.getByLabelText('清除已保存的 API Key'));
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('请填写 API Key');
    expect(api.testConnection.mock.calls[0][0]).toMatchObject({ saved_model_id: saved.id, api_key: null });
    expect(document.body.textContent).not.toContain('hidden-secret');
  });
  it('sends no credential when the draft uses keyless authentication', async () => {
    mount(); await ready(); change('API Key', 'unused-key'); change('验证方式', 'none');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    await screen.findByText(/连接测试成功/);
    expect(api.testConnection.mock.calls[0][0]).toMatchObject({ auth_mode: 'none', api_key: null });
    expect(JSON.stringify(api.testConnection.mock.calls)).not.toContain('unused-key');
  });
  it('asks for a key before testing a new authenticated model without one', async () => {
    api.list.mockResolvedValue([]); mount(); await ready();
    change('模型名称', 'draft-model'); change('API 地址', 'https://new.example/v1');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('请先填写 API Key');
    expect(api.testConnection).not.toHaveBeenCalled();
  });
  it('keeps a failed draft and secret while showing only a safe explanation', async () => {
    api.testConnection.mockRejectedValue(new ApiError('provider echoed sk-private', 502, 'upstream_auth_error'));
    const { onSaved } = mount(); await ready(); change('模型名称', 'unverified-model'); change('API Key', 'sk-private');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('模型服务拒绝了身份验证');
    expect(screen.getByLabelText('模型名称', { exact: true })).toHaveValue('unverified-model');
    expect(screen.getByLabelText('API Key', { exact: true })).toHaveValue('sk-private');
    expect(document.body.textContent).not.toContain('sk-private'); expect(onSaved).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '测试连接' })).toBeEnabled();
  });
  it('blocks competing operations and closing while testing, then enables saving again', async () => {
    const pending = deferred<ModelConnectionResult>(); api.testConnection.mockReturnValue(pending.promise);
    const { onClose } = mount(); await ready(); fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    expect(screen.getByRole('button', { name: '测试中…' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '保存配置' })).toBeDisabled();
    expect(screen.queryByRole('button', { name: '正在保存…' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '删除配置' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '添加模型' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '重新加载列表' })).toBeDisabled();
    expect(screen.getByLabelText('模型名称', { exact: true })).toBeDisabled();
    expect(screen.getByLabelText('测试输出上限', { exact: true })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '测试中…' }));
    fireEvent.submit(screen.getByRole('button', { name: '保存配置' }).closest('form')!);
    fireEvent.click(screen.getByRole('button', { name: '关闭弹窗' }));
    const cancel = new Event('cancel', { cancelable: true }); fireEvent(screen.getByRole('dialog'), cancel);
    expect(onClose).not.toHaveBeenCalled(); expect(cancel.defaultPrevented).toBe(true);
    expect(api.testConnection).toHaveBeenCalledTimes(1); expect(api.update).not.toHaveBeenCalled();
    await act(async () => pending.resolve(connected));
    expect(screen.getByRole('button', { name: '保存配置' })).toBeEnabled();
  });
  it.each(['模型名称', 'API 地址', 'API Key', '接入协议', '验证方式'] as const)('invalidates a successful result when %s changes', async label => {
    mount(); await ready(); fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    await screen.findByText(/连接测试成功/);
    change(label, label === 'API 地址' ? 'https://changed.example/v1' : label === '接入协议' ? 'anthropic_messages' : label === '验证方式' ? 'none' : 'changed-value');
    expect(screen.queryByText(/连接测试成功/)).not.toBeInTheDocument();
  });
  it('invalidates results after capability, option, secret-clear, or model selection changes', async () => {
    mount(); await ready();
    for (const label of ['支持流式输出', '支持工具调用', 'temperature', '清除已保存的 API Key']) {
      fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
      await screen.findByText(/连接测试成功/);
      fireEvent.click(screen.getByLabelText(label));
      expect(screen.queryByText(/连接测试成功/)).not.toBeInTheDocument();
    }
    fireEvent.click(screen.getByLabelText('清除已保存的 API Key'));
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    await screen.findByText(/连接测试成功/);
    fireEvent.click(screen.getByRole('button', { name: '添加模型' }));
    expect(screen.queryByText(/连接测试成功/)).not.toBeInTheDocument();
  });
});
