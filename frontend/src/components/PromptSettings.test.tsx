import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { api, ApiError } from '../lib/api';
import type { SessionRecord } from '../lib/types';
import { PromptSettings } from './PromptSettings';

vi.mock('../lib/api', async importOriginal => ({ ...await importOriginal<typeof import('../lib/api')>(), api: {
  getPromptConfiguration: vi.fn(), savePromptConfiguration: vi.fn(), getSession: vi.fn(), updateSession: vi.fn(),
} }));
const session: SessionRecord = { id: 'session', title: 'Test', status: 'active', active_run_id: null, last_message_sequence: 0, system_prompt: null, created_at: '', updated_at: '' };
beforeAll(() => Object.defineProperty(HTMLDialogElement.prototype, 'showModal', { configurable: true, value(this: HTMLDialogElement) { this.open = true; } }));
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.getPromptConfiguration).mockResolvedValue({ system_prompt: '全局规则' });
  vi.mocked(api.getSession).mockResolvedValue(session);
  vi.mocked(api.updateSession).mockImplementation(async (_id, patch) => ({ ...session, ...patch }));
  vi.mocked(api.savePromptConfiguration).mockImplementation(async system_prompt => ({ system_prompt }));
});
function mount(sessionId: string | null = 'session', disabled = false) {
  const onSaved = vi.fn();
  const onClose = vi.fn();
  return { ...render(<PromptSettings sessionId={sessionId} disabled={disabled} onSaved={onSaved} onClose={onClose} />), onSaved, onClose };
}
async function ready() { await waitFor(() => expect(screen.queryByText('正在读取提示词…')).not.toBeInTheDocument()); }

describe('persistent prompt settings', () => {
  it('shows inheritance and saves a separate session override without changing global defaults', async () => {
    const { onSaved } = mount(); await ready();
    expect(screen.getByLabelText('使用全局默认')).toBeChecked();
    expect(screen.getByRole('textbox')).toHaveValue('全局规则');
    expect(screen.getByRole('textbox')).toBeDisabled();
    fireEvent.click(screen.getByLabelText('使用全局默认'));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '会话规则' } });
    fireEvent.click(screen.getByRole('button', { name: '保存提示词' }));
    await screen.findByText(/会话提示词已保存/);
    expect(api.updateSession).toHaveBeenCalledWith('session', { system_prompt: '会话规则' });
    expect(api.savePromptConfiguration).not.toHaveBeenCalled(); expect(onSaved).toHaveBeenCalledOnce();
  });
  it('distinguishes empty custom instructions from restoring inheritance', async () => {
    vi.mocked(api.getSession).mockResolvedValue({ ...session, system_prompt: '原有规则' });
    mount(); await ready();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: '保存提示词' }));
    await waitFor(() => expect(api.updateSession).toHaveBeenCalledWith('session', { system_prompt: '' }));
    await waitFor(() => expect(screen.getByLabelText('使用全局默认')).toBeEnabled());
    fireEvent.click(screen.getByLabelText('使用全局默认'));
    fireEvent.click(screen.getByRole('button', { name: '保存提示词' }));
    await waitFor(() => expect(api.updateSession).toHaveBeenLastCalledWith('session', { system_prompt: null }));
  });
  it('configures the global default before any session exists', async () => {
    mount(null); await ready();
    expect(screen.getByRole('button', { name: '当前会话' })).toBeDisabled();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '新全局规则' } });
    fireEvent.click(screen.getByRole('button', { name: '保存提示词' }));
    await screen.findByText(/全局默认已保存/);
    expect(api.savePromptConfiguration).toHaveBeenCalledWith('新全局规则');
    expect(api.getSession).not.toHaveBeenCalled();
  });
  it('retains drafts on errors and permits retry without claiming a successful save', async () => {
    vi.mocked(api.savePromptConfiguration).mockRejectedValueOnce(new ApiError('暂时无法保存', 503, 'storage_unavailable'));
    mount(null); await ready();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '保留草稿' } });
    fireEvent.click(screen.getByRole('button', { name: '保存提示词' }));
    await screen.findByRole('alert');
    expect(screen.getByRole('textbox')).toHaveValue('保留草稿');
    expect(screen.queryByText(/全局默认已保存/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '保存提示词' }));
    await screen.findByText(/全局默认已保存/);
  });
  it('rejects excessive input and keeps the fixed safety notice visible', async () => {
    mount(null); await ready();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '字'.repeat(16001) } });
    expect(screen.getByRole('button', { name: '保存提示词' })).toBeDisabled();
    expect(screen.getByText(/基础安全规则始终保留/)).toBeVisible();
    expect(api.savePromptConfiguration).not.toHaveBeenCalled();
  });
  it('keeps scope drafts separate and does not save a session during a blocked submission', async () => {
    mount('session', true); await ready();
    expect(screen.getByLabelText('使用全局默认')).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '全局默认' }));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '全局草稿' } });
    fireEvent.click(screen.getByRole('button', { name: '当前会话' }));
    expect(screen.getByRole('textbox')).toHaveValue('全局规则');
    fireEvent.click(screen.getByRole('button', { name: '全局默认' }));
    expect(screen.getByRole('textbox')).toHaveValue('全局草稿');
    expect(api.updateSession).not.toHaveBeenCalled();
  });

  it.each(['button', 'escape', 'backdrop'])('protects unsaved drafts on close via %s', async method => {
    const { onClose } = mount(null); await ready();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '未保存的修改' } });
    if (method === 'button') fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    else if (method === 'escape') fireEvent(screen.getByRole('dialog'), new Event('cancel', { cancelable: true }));
    else fireEvent.click(screen.getByRole('dialog'));
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '继续编辑' })).toHaveFocus();
    fireEvent.click(screen.getByRole('button', { name: '继续编辑' }));
    expect(screen.getByRole('textbox')).toHaveValue('未保存的修改');
    fireEvent.click(screen.getByRole('button', { name: '关闭弹窗' }));
    fireEvent.click(screen.getByRole('button', { name: '放弃修改并关闭' }));
    expect(onClose).toHaveBeenCalledOnce();
    expect(api.savePromptConfiguration).not.toHaveBeenCalled();
  });

  it('tracks unsaved edits across scopes and warns on refresh until all scopes are saved', async () => {
    const { onClose } = mount(); await ready();
    fireEvent.click(screen.getByRole('button', { name: '全局默认' }));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '全局草稿' } });
    fireEvent.click(screen.getByRole('button', { name: '当前会话' }));
    fireEvent.click(screen.getByLabelText('使用全局默认'));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '会话草稿' } });
    fireEvent.click(screen.getByRole('button', { name: '保存提示词' }));
    await screen.findByText(/会话提示词已保存/);
    const dirtyEvent = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(dirtyEvent);
    expect(dirtyEvent.defaultPrevented).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '继续编辑' }));
    fireEvent.click(screen.getByRole('button', { name: '全局默认' }));
    expect(screen.getByRole('textbox')).toHaveValue('全局草稿');
    fireEvent.click(screen.getByRole('button', { name: '保存提示词' }));
    await screen.findByText(/全局默认已保存/);
    const savedEvent = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(savedEvent);
    expect(savedEvent.defaultPrevented).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    expect(onClose).toHaveBeenCalledOnce();
  });
});
