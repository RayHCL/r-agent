import { StrictMode, type ReactNode } from 'react';
import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api, ApiError } from '../lib/api';
import type { SessionFile } from '../lib/types';
import { MAX_ATTACHMENT_BYTES, useAttachments } from './useAttachments';

vi.mock('../lib/api', async original => {
  const actual = await original<typeof import('../lib/api')>();
  return { ...actual, api: { ...actual.api, uploadSessionFile: vi.fn() } };
});
const upload = vi.mocked(api.uploadSessionFile);
const source = new File(['hello'], 'hello.txt', { type: 'text/plain' });
function saved(sessionId = 's1', id = 'f1'): SessionFile {
  return { id, session_id: sessionId, name: source.name, path: `uploads/${id}/hello.txt`, size_bytes: 5, content_type: 'text/plain', sha256: 'hash', readable_text: true, created_at: '2026-10-27T00:00:00Z' };
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}
beforeEach(() => { vi.resetAllMocks(); upload.mockResolvedValue(saved()); });

describe('session attachment drafts', () => {
  it('keeps late uploads in their original session and restores the selection on return', async () => {
    const pending = deferred<SessionFile>(); upload.mockReturnValueOnce(pending.promise);
    const { result, rerender } = renderHook(({ id }) => useAttachments(id), { initialProps: { id: 's1' } });
    act(() => { expect(result.current.add('s1', [source])).toBeNull(); });
    expect(result.current.uploading).toBe(true);
    rerender({ id: 's2' });
    await act(async () => pending.resolve(saved()));
    expect(result.current.items).toEqual([]);
    rerender({ id: 's1' });
    expect(result.current.items[0]).toMatchObject({ status: 'ready', file: saved() });
    expect(result.current.uploading).toBe(false);
  });

  it('aborts a removed upload and ignores its late result', async () => {
    const pending = deferred<SessionFile>(); upload.mockReturnValueOnce(pending.promise);
    const { result } = renderHook(() => useAttachments('s1'));
    act(() => { result.current.add('s1', [source]); });
    const signal = upload.mock.calls[0][2];
    act(() => result.current.remove('s1', result.current.items[0].key));
    expect(signal?.aborted).toBe(true);
    await act(async () => pending.resolve(saved()));
    expect(result.current.items).toEqual([]);
  });

  it('keeps failed selections visible and retries only that file', async () => {
    upload.mockRejectedValueOnce(new ApiError('文件超过服务端限制。', 413, 'file_too_large'));
    const { result } = renderHook(() => useAttachments('s1'));
    act(() => { result.current.add('s1', [source]); });
    await waitFor(() => expect(result.current.failed).toBe(true));
    expect(result.current.items[0].error).toBe('文件超过服务端限制。');
    act(() => result.current.retry('s1', result.current.items[0].key));
    await waitFor(() => expect(result.current.items[0].status).toBe('ready'));
    expect(upload).toHaveBeenCalledTimes(2);
  });

  it('enforces file size and combined count before uploading', async () => {
    const huge = new File(['x'], 'large.txt'); Object.defineProperty(huge, 'size', { value: MAX_ATTACHMENT_BYTES + 1 });
    const { result } = renderHook(() => useAttachments('s1'));
    act(() => { expect(result.current.add('s1', [huge])).toContain('10 MiB'); });
    expect(upload).not.toHaveBeenCalled();
    act(() => { result.current.add('s1', Array.from({ length: 7 }, () => source)); });
    act(() => { expect(result.current.add('s1', [source, source])).toContain('8 个'); });
    expect(upload).toHaveBeenCalledTimes(7);
    await waitFor(() => expect(result.current.uploading).toBe(false));
  });

  it('clears only confirmed sent IDs while preserving other session and new draft files', async () => {
    upload.mockResolvedValueOnce(saved('s1', 'sent')).mockResolvedValueOnce(saved('s1', 'next')).mockResolvedValueOnce(saved('s2', 'other'));
    const { result, rerender } = renderHook(({ id }) => useAttachments(id), { initialProps: { id: 's1' } });
    act(() => { result.current.add('s1', [source, source]); result.current.add('s2', [source]); });
    await waitFor(() => expect(result.current.uploading).toBe(false));
    act(() => result.current.clearSent('s1', ['sent']));
    expect(result.current.items.map(item => item.file?.id)).toEqual(['next']);
    rerender({ id: 's2' });
    expect(result.current.items.map(item => item.file?.id)).toEqual(['other']);
  });

  it('rejects an upload response belonging to another session', async () => {
    upload.mockResolvedValue(saved('s2'));
    const { result } = renderHook(() => useAttachments('s1'));
    act(() => { result.current.add('s1', [source]); });
    await waitFor(() => expect(result.current.failed).toBe(true));
    expect(result.current.items[0].file).toBeUndefined();
  });

  it('supports StrictMode and cancels pending requests on unmount', () => {
    upload.mockReturnValue(new Promise(() => {}));
    const { result, unmount } = renderHook(() => useAttachments('s1'), { wrapper: ({ children }: { children: ReactNode }) => <StrictMode>{children}</StrictMode> });
    act(() => { result.current.add('s1', [source]); });
    expect(result.current.items).toHaveLength(1);
    unmount();
    expect(upload.mock.calls[0][2]?.aborted).toBe(true);
  });
});
