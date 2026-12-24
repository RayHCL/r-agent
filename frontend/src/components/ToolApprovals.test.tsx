import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../lib/api';
import type { ToolApproval } from '../lib/types';
import { ToolApprovals } from './ToolApprovals';

vi.mock('../lib/api', async importOriginal => ({ ...await importOriginal<typeof import('../lib/api')>(), api: {
  listToolApprovals: vi.fn(), decideToolApproval: vi.fn(),
} }));
const approval: ToolApproval = { id: 'approval-1', run_id: 'run-1', tool_call_id: 'call-1', name: 'send_data', arguments: { text: '<img src="https://evil.test/leak">' }, status: 'pending', created_at: '', decided_at: null };
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.listToolApprovals).mockResolvedValue([approval]);
  vi.mocked(api.decideToolApproval).mockResolvedValue({ ...approval, status: 'approved' });
});
describe('external tool confirmation', () => {
  it('does not execute on render and displays arguments as inert text', async () => {
    const { container } = render(<ToolApprovals runId="run-1" />);
    await screen.findByText('send_data');
    expect(screen.getByLabelText('待确认的工具参数').textContent).toContain('https://evil.test/leak');
    expect(container.querySelector('img')).toBeNull();
    expect(api.decideToolApproval).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '允许本次调用' }));
    await waitFor(() => expect(api.decideToolApproval).toHaveBeenCalledWith('run-1', 'approval-1', 'approved'));
    await waitFor(() => expect(screen.queryByText('send_data')).not.toBeInTheDocument());
  });
  it('sends denial only after explicit user interaction', async () => {
    render(<ToolApprovals runId="run-1" />);
    fireEvent.click(await screen.findByRole('button', { name: '拒绝并停止' }));
    await waitFor(() => expect(api.decideToolApproval).toHaveBeenCalledWith('run-1', 'approval-1', 'denied'));
  });
  it('keeps the call available on an uncertain confirmation and prevents double submission', async () => {
    let reject!: (cause: Error) => void;
    vi.mocked(api.decideToolApproval).mockReturnValueOnce(new Promise((_resolve, fail) => { reject = fail; }));
    render(<ToolApprovals runId="run-1" />);
    fireEvent.click(await screen.findByRole('button', { name: '允许本次调用' }));
    expect(screen.getByRole('button', { name: '正在提交…' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '拒绝并停止' })).toBeDisabled();
    reject(new Error('connection lost'));
    await screen.findByRole('alert');
    expect(screen.getByText('send_data')).toBeVisible();
    expect(screen.getByRole('button', { name: '允许本次调用' })).toBeEnabled();
  });
});
