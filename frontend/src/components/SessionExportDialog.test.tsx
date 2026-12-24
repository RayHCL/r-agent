import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, expect, it, vi } from 'vitest';
import { SessionExportDialog } from './SessionExportDialog';
import { api } from '../lib/api';
import type { SessionRecord } from '../lib/types';

vi.mock('../lib/api', async original => {
  const actual = await original<typeof import('../lib/api')>();
  return { ...actual, api: { ...actual.api, exportSession: vi.fn() } };
});
const session: SessionRecord = { id: 's1', title: '会话/记录', status: 'active', active_run_id: 'r1', last_message_sequence: 5, created_at: '', updated_at: '' };
let downloads: string[];
beforeAll(() => {
  Object.defineProperty(HTMLDialogElement.prototype, 'showModal', { configurable: true, value(this: HTMLDialogElement) { this.open = true; } });
  Object.defineProperty(HTMLDialogElement.prototype, 'close', { configurable: true, value(this: HTMLDialogElement) { this.open = false; } });
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: vi.fn(() => 'blob:export') });
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: vi.fn() });
});
beforeEach(() => {
  vi.clearAllMocks(); downloads = [];
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { downloads.push(this.download); });
  vi.mocked(api.exportSession).mockResolvedValue(new Blob(['data']));
});
afterEach(() => vi.restoreAllMocks());

it('downloads the chosen format with a safe filename and explains live snapshots', async () => {
  render(<SessionExportDialog session={session} onClose={vi.fn()} />);
  expect(screen.getByText(/任务正在运行/)).toBeVisible();
  expect(screen.getByText(/暂不支持导入恢复/)).toBeVisible();
  fireEvent.click(screen.getByRole('radio', { name: /JSON/ }));
  fireEvent.click(screen.getByRole('button', { name: '下载文件' }));
  await screen.findByText('已开始下载');
  expect(api.exportSession).toHaveBeenCalledWith('s1', 'json', expect.any(AbortSignal));
  expect(downloads).toEqual(['会话_记录.json']);
});

it('shows a retryable failure without downloading an error response', async () => {
  vi.mocked(api.exportSession).mockRejectedValueOnce(new Error('private stack trace'));
  render(<SessionExportDialog session={session} onClose={vi.fn()} />);
  fireEvent.click(screen.getByRole('button', { name: '下载文件' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('导出失败');
  expect(downloads).toEqual([]);
  fireEvent.click(screen.getByRole('button', { name: '下载文件' }));
  await waitFor(() => expect(downloads).toEqual(['会话_记录.md']));
});

it('cancels pending downloads when the dialog closes', async () => {
  let resolve!: (blob: Blob) => void;
  vi.mocked(api.exportSession).mockReturnValue(new Promise(done => { resolve = done; }));
  const { unmount } = render(<SessionExportDialog session={session} onClose={vi.fn()} />);
  fireEvent.click(screen.getByRole('button', { name: '下载文件' }));
  const signal = vi.mocked(api.exportSession).mock.calls[0][2]!;
  unmount();
  expect(signal.aborted).toBe(true);
  await act(async () => resolve(new Blob(['late'])));
  expect(downloads).toEqual([]);
});
