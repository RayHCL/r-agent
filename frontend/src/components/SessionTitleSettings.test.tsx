import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../lib/api';
import { titleSettingsApi, type ModelConfiguration } from '../lib/modelSettings';
import { SessionTitleSettings } from './SessionTitleSettings';

vi.mock('../lib/modelSettings', async importOriginal => ({
  ...await importOriginal<typeof import('../lib/modelSettings')>(),
  titleSettingsApi: { get: vi.fn(), save: vi.fn() },
}));
const api = vi.mocked(titleSettingsApi);
const config = { model: null, max_output_tokens: 128, timeout_seconds: 15 };
const small: ModelConfiguration = {
  id: 'small', model: 'small-model', protocol: 'openai_chat', base_url: 'http://localhost:11434/v1',
  auth_mode: 'none', api_key_configured: false, supports_streaming: false, supports_tools: false,
  supported_options: ['max_output_tokens'], chat_max_tokens_field: 'max_tokens',
};
beforeEach(() => { vi.resetAllMocks(); api.get.mockResolvedValue(config); api.save.mockImplementation(async value => value); });

describe('session title settings', () => {
  it('selects a small model independently, including one without streaming or tools', async () => {
    const onSaved = vi.fn(); const onBusy = vi.fn();
    render(<SessionTitleSettings models={[small]} disabled={false} onSaved={onSaved} onBusy={onBusy} />);
    fireEvent.change(await screen.findByLabelText('命名模型'), { target: { value: 'small' } });
    fireEvent.click(screen.getByRole('button', { name: '保存命名设置' }));
    await waitFor(() => expect(api.save).toHaveBeenCalledWith({ ...config, model: 'small' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('命名设置已保存')).toBeInTheDocument();
    expect(onBusy.mock.calls).toEqual([[true], [false]]);
  });
  it('loads the saved choice and can turn off model calls', async () => {
    api.get.mockResolvedValue({ ...config, model: 'small' });
    render(<SessionTitleSettings models={[small]} disabled={false} />);
    expect(await screen.findByLabelText('命名模型')).toHaveValue('small');
    fireEvent.change(screen.getByLabelText('命名模型'), { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: '保存命名设置' }));
    await waitFor(() => expect(api.save).toHaveBeenCalledWith(config));
  });
  it('shows deleted and unavailable models without silently selecting another', async () => {
    api.get.mockResolvedValue({ ...config, model: 'deleted' });
    render(<SessionTitleSettings models={[{ ...small, auth_mode: 'api_key' }]} disabled={false} />);
    expect(await screen.findByLabelText('命名模型')).toHaveValue('deleted');
    expect(screen.getByRole('option', { name: 'small（缺少密钥）' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '保存命名设置' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('命名模型'), { target: { value: '' } });
    expect(screen.getByRole('button', { name: '保存命名设置' })).toBeEnabled();
  });
  it('can retry loading and retains the selected model after a failed save', async () => {
    api.get.mockRejectedValueOnce(new Error('offline'));
    const onSaved = vi.fn();
    render(<SessionTitleSettings models={[small]} disabled={false} onSaved={onSaved} />);
    fireEvent.click(await screen.findByRole('button', { name: '重新加载命名设置' }));
    fireEvent.change(await screen.findByLabelText('命名模型'), { target: { value: 'small' } });
    api.save.mockRejectedValue(new ApiError('secret upstream message', 422, 'model_unavailable'));
    fireEvent.click(screen.getByRole('button', { name: '保存命名设置' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('命名模型不可用');
    expect(screen.getByLabelText('命名模型')).toHaveValue('small');
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.queryByText('secret upstream message')).not.toBeInTheDocument();
  });
});
