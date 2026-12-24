import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeAll, describe, expect, it, vi } from 'vitest';
import { SessionFilesDialog } from './SessionFilesDialog';
import type { SessionFiles } from '../lib/types';

beforeAll(() => Object.defineProperty(HTMLDialogElement.prototype, 'showModal', { configurable: true, value(this: HTMLDialogElement) { this.open = true; } }));

const file = { id: 'file_1', session_id: 's1', name: 'unfinished.txt', path: 'uploads/file_1/unfinished.txt', size_bytes: 5, content_type: 'text/plain', readable_text: true, sha256: 'hash', created_at: '2026-10-29T00:00:00Z' };
const usage = { used_bytes: 5, file_count: 1, max_bytes: 100, max_files: 100 };
function show(data: SessionFiles, onDelete = vi.fn().mockResolvedValue(true)) {
  render(<SessionFilesDialog data={data} loading={false} error={null} deleting={null} disabledReason={null} onRefresh={vi.fn()} onDelete={onDelete} onClose={vi.fn()} />);
  return onDelete;
}

describe('upload recovery in session files', () => {
  it('keeps reserved bytes visible and allows cleanup without preview or download', async () => {
    const remove = show({ items: [file], usage, deleting_ids: [], uploading_ids: [file.id] });
    expect(screen.getByRole('progressbar')).toHaveAttribute('value', '5');
    expect(screen.getByRole('button', { name: '查看 unfinished.txt' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '下载 unfinished.txt' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '清理未完成上传 unfinished.txt' }));
    fireEvent.click(screen.getByRole('button', { name: '确认删除' }));
    await waitFor(() => expect(remove).toHaveBeenCalledWith(file));
  });
  it('reports legacy unregistered bytes without creating deletion controls for them', () => {
    const remove = show({ items: [], usage: { ...usage, used_bytes: 0, file_count: 0 }, deleting_ids: [], unmanaged_files: [{ path: 'uploads/file_old/legacy.txt', size_bytes: 2048 }], unmanaged_scan_incomplete: true });
    expect(screen.getByText(/未登记文件：1 个，2.0 KiB/)).toBeInTheDocument();
    expect(screen.getByText(/uploads\/file_old\/legacy.txt/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /删除|清理/ })).not.toBeInTheDocument();
    expect(remove).not.toHaveBeenCalled();
  });
});
