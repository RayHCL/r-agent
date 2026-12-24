import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeAll, beforeEach, expect, it, vi } from 'vitest';
import { api } from '../lib/api';
import { Diagnostics } from './Diagnostics';

vi.mock('../lib/api', () => ({ api: { diagnostics: vi.fn() } }));
beforeAll(() => {
  Object.defineProperty(HTMLDialogElement.prototype, 'showModal', { configurable: true, value(this: HTMLDialogElement) { this.open = true; } });
  Object.defineProperty(HTMLDialogElement.prototype, 'close', { configurable: true, value(this: HTMLDialogElement) { this.open = false; } });
});
beforeEach(() => vi.resetAllMocks());

it('shows dependency failures separately and opens the correct configuration page', async () => {
  vi.mocked(api.diagnostics).mockResolvedValue({ checked_at: '2026-11-03T00:00:00Z', checks: [
    { id: 'backend', status: 'ok', message: '应用后端正在运行。', action: '', code: '' },
    { id: 'docker', status: 'error', message: 'Docker 引擎未响应', action: '重启 Docker 后重试', code: 'docker_unavailable' },
    { id: 'models', status: 'configured', message: '已配置 1 个模型', action: '需要测试连接', code: '' },
  ] });
  const models = vi.fn();
  render(<Diagnostics onClose={vi.fn()} onModels={models} onMCP={vi.fn()} />);
  expect(await screen.findByText('Docker 引擎未响应')).toBeVisible();
  expect(screen.getByText('应用后端正在运行。')).toBeVisible();
  fireEvent.click(screen.getByText('打开模型配置'));
  expect(models).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByText('重新检查'));
  await waitFor(() => expect(api.diagnostics).toHaveBeenCalledTimes(2));
});

it('gives a recovery instruction when the backend itself is unreachable', async () => {
  vi.mocked(api.diagnostics).mockRejectedValue(new Error('private backend details'));
  render(<Diagnostics onClose={vi.fn()} onModels={vi.fn()} onMCP={vi.fn()} />);
  expect(await screen.findByRole('alert')).toHaveTextContent('./start.sh');
  expect(screen.queryByText('private backend details')).not.toBeInTheDocument();
});
