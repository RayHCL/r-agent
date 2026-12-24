import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../lib/api';
import { modelDiscoveryApi, type DiscoveryResult } from '../lib/modelDiscovery';
import type { ModelConfiguration } from '../lib/modelSettings';
import { ModelDiscovery } from './ModelDiscovery';

vi.mock('../lib/modelDiscovery', async importOriginal => ({
  ...await importOriginal<typeof import('../lib/modelDiscovery')>(),
  modelDiscoveryApi: { discover: vi.fn(), importModels: vi.fn() },
}));
const api = vi.mocked(modelDiscoveryApi);
const saved: ModelConfiguration = {
  id: 'main', model: 'main', protocol: 'openai_chat', base_url: 'https://provider.test/v1',
  auth_mode: 'api_key', api_key_configured: true, supports_streaming: true, supports_tools: true,
  supported_options: ['max_output_tokens'], chat_max_tokens_field: 'max_completion_tokens',
};
const preview: DiscoveryResult = { discovery_id: 'preview', expires_in_seconds: 600, models: [
  { id: 'small', name: '小模型', chat_supported: true, supports_tools: true, supports_streaming: true, context_window_tokens: 128000, already_configured: false },
  { id: 'another', name: 'Another', chat_supported: null, supports_tools: null, supports_streaming: null, context_window_tokens: null, already_configured: false },
  { id: 'main', name: 'Main', chat_supported: true, supports_tools: true, supports_streaming: true, context_window_tokens: null, already_configured: true },
  { id: 'embedding', name: 'Embedding', chat_supported: false, supports_tools: false, supports_streaming: false, context_window_tokens: null, already_configured: false },
] };
function mount(models = [saved]) {
  const onBusy = vi.fn(); const onImported = vi.fn().mockResolvedValue(undefined);
  return { ...render(<ModelDiscovery models={models} initialId={models[0]?.id ?? null} onBusy={onBusy} onImported={onImported} />), onBusy, onImported };
}
async function fetchModels() { fireEvent.click(screen.getByRole('button', { name: '获取模型列表' })); await screen.findByText('服务商返回 4 个模型。实际调用取决于账户权限与额度；本工作台可添加对话模型，已有配置会保留。'); }
beforeEach(() => { vi.resetAllMocks(); api.discover.mockResolvedValue(preview); api.importModels.mockResolvedValue({ added: ['small', 'another'], skipped: [] }); });

describe('model discovery', () => {
  it('reuses a saved connection, preselects importable models, and imports in one operation', async () => {
    const { onImported, onBusy } = mount();
    await fetchModels();
    expect(api.discover).toHaveBeenCalledWith({ base_url: saved.base_url, protocol: 'openai_chat', auth_mode: 'api_key', saved_model_id: 'main' });
    expect(screen.getByLabelText('添加 small')).toBeChecked();
    expect(screen.getByLabelText('添加 main')).toBeDisabled();
    expect(screen.getByLabelText('添加 embedding')).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '添加所选模型（2）' }));
    await waitFor(() => expect(api.importModels).toHaveBeenCalledWith('preview', ['small', 'another']));
    await waitFor(() => expect(onImported).toHaveBeenCalledTimes(1));
    expect(screen.getByLabelText('添加 small')).toBeDisabled();
    expect(screen.getByRole('button', { name: '添加所选模型（0）' })).toBeDisabled();
    expect(onBusy).toHaveBeenLastCalledWith(false);
  });
  it('only requires base URL and key for a new connection and never saves credentials to browser storage', async () => {
    const storage = vi.spyOn(Storage.prototype, 'setItem');
    mount([]);
    fireEvent.change(screen.getByLabelText('服务地址（Base URL）'), { target: { value: saved.base_url } });
    fireEvent.change(screen.getByLabelText('服务 API Key'), { target: { value: 'new-key' } });
    await fetchModels();
    expect(api.discover).toHaveBeenCalledWith({ base_url: saved.base_url, protocol: 'openai_chat', auth_mode: 'api_key', api_key: 'new-key' });
    fireEvent.click(screen.getByRole('button', { name: '添加所选模型（2）' }));
    await waitFor(() => expect(screen.getByLabelText('服务 API Key')).toHaveValue(''));
    expect(storage).not.toHaveBeenCalled();
  });
  it('supports searching and bulk selection without losing hidden selections', async () => {
    mount(); await fetchModels();
    fireEvent.click(screen.getByRole('button', { name: '清空选择' }));
    fireEvent.change(screen.getByLabelText('搜索发现的模型'), { target: { value: 'small' } });
    fireEvent.click(screen.getByRole('button', { name: '全选当前结果' }));
    fireEvent.change(screen.getByLabelText('搜索发现的模型'), { target: { value: 'another' } });
    fireEvent.click(screen.getByRole('button', { name: '全选当前结果' }));
    expect(screen.getByRole('button', { name: '添加所选模型（2）' })).toBeEnabled();
  });
  it('invalidates the preview when connection details change', async () => {
    mount(); await fetchModels();
    fireEvent.change(screen.getByLabelText('服务地址（Base URL）'), { target: { value: 'https://other.test/v1' } });
    expect(screen.queryByLabelText('添加 small')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /添加所选/ })).not.toBeInTheDocument();
  });
  it('keeps selections for a safe retry after an uncertain import failure', async () => {
    const { onImported } = mount(); await fetchModels();
    api.importModels.mockRejectedValueOnce(new ApiError('secret', 0, 'network_error'));
    fireEvent.click(screen.getByRole('button', { name: '添加所选模型（2）' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('可直接重试');
    expect(screen.getByLabelText('添加 small')).toBeChecked();
    fireEvent.click(screen.getByRole('button', { name: '添加所选模型（2）' }));
    await waitFor(() => expect(onImported).toHaveBeenCalledTimes(1));
    expect(api.importModels.mock.calls).toEqual([['preview', ['small', 'another']], ['preview', ['small', 'another']]]);
  });
  it('prevents double fetches and changing destinations while a fetch is pending', async () => {
    let resolve!: (value: DiscoveryResult) => void;
    api.discover.mockReturnValue(new Promise(done => { resolve = done; }));
    mount();
    fireEvent.click(screen.getByRole('button', { name: '获取模型列表' }));
    expect(screen.getByLabelText('服务地址（Base URL）')).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '正在获取…' }));
    expect(api.discover).toHaveBeenCalledTimes(1);
    await act(async () => { resolve(preview); });
    expect(screen.getByLabelText('服务地址（Base URL）')).toBeEnabled();
  });
  it('shows unsupported endpoint and empty catalog states without claiming success', async () => {
    api.discover.mockRejectedValueOnce(new ApiError('provider secret', 422, 'model_discovery_unsupported'));
    mount();
    fireEvent.click(screen.getByRole('button', { name: '获取模型列表' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('不提供模型列表接口');
    expect(screen.queryByText('provider secret')).not.toBeInTheDocument();
    api.discover.mockResolvedValue({ ...preview, models: [] });
    fireEvent.click(screen.getByRole('button', { name: '获取模型列表' }));
    expect(await screen.findByText('服务商没有返回模型，请检查账户权限或接入地址。')).toBeInTheDocument();
  });
});
