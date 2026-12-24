import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { useSessionSearch } from './useSessionSearch';
import { api } from '../lib/api';
import type { Page, SessionSearchHit, SessionStatus } from '../lib/types';

vi.mock('../lib/api', async original => {
  const actual = await original<typeof import('../lib/api')>();
  return { ...actual, api: { ...actual.api, searchSessions: vi.fn() } };
});
function hit(id: string): SessionSearchHit {
  return { session: { id, title: `标题 ${id}`, status: 'active', active_run_id: null, last_message_sequence: 2, created_at: '', updated_at: '' }, snippet: '正文中的匹配词', message_id: `message-${id}`, run_id: `run-${id}` };
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}
beforeEach(() => vi.resetAllMocks());

it('debounces queries, ignores late results and clears immediately on empty input', async () => {
  const old = deferred<Page<SessionSearchHit>>();
  vi.mocked(api.searchSessions).mockReturnValueOnce(old.promise).mockResolvedValue({ items: [hit('new')], next_cursor: null });
  const { result, rerender } = renderHook(({ query }) => useSessionSearch(query, 'active'), { initialProps: { query: '旧词' } });
  await waitFor(() => expect(api.searchSessions).toHaveBeenCalledTimes(1));
  const signal = vi.mocked(api.searchSessions).mock.calls[0][3]!;
  rerender({ query: '新词' });
  expect(result.current.items).toEqual([]);
  expect(signal.aborted).toBe(true);
  await waitFor(() => expect(result.current.items[0]?.session.id).toBe('new'));
  await act(async () => old.resolve({ items: [hit('old')], next_cursor: null }));
  expect(result.current.items[0].session.id).toBe('new');
  rerender({ query: '  ' });
  expect(result.current.items).toEqual([]);
  expect(result.current.loading).toBe(false);
  expect(api.searchSessions).toHaveBeenCalledTimes(2);
});

it('loads more results once and cannot mix active and archived pages', async () => {
  const more = deferred<Page<SessionSearchHit>>();
  vi.mocked(api.searchSessions).mockResolvedValueOnce({ items: [hit('first')], next_cursor: 'cursor' }).mockReturnValueOnce(more.promise).mockResolvedValue({ items: [hit('archive')], next_cursor: null });
  const { result, rerender } = renderHook(({ status }: { status: SessionStatus }) => useSessionSearch('正文', status), { initialProps: { status: 'active' as SessionStatus } });
  await waitFor(() => expect(result.current.hasMore).toBe(true));
  act(() => { void result.current.loadMore(); void result.current.loadMore(); });
  expect(api.searchSessions).toHaveBeenCalledTimes(2);
  rerender({ status: 'archived' });
  await waitFor(() => expect(result.current.items[0]?.session.id).toBe('archive'));
  await act(async () => more.resolve({ items: [hit('stale')], next_cursor: null }));
  expect(result.current.items.map(item => item.session.id)).toEqual(['archive']);
});

it('preserves results on pagination errors and retries the same cursor', async () => {
  vi.mocked(api.searchSessions).mockResolvedValueOnce({ items: [hit('first')], next_cursor: 'cursor' }).mockRejectedValueOnce(new Error('internal URL')).mockResolvedValueOnce({ items: [hit('first'), hit('second')], next_cursor: null });
  const { result } = renderHook(() => useSessionSearch('正文', 'active'));
  await waitFor(() => expect(result.current.hasMore).toBe(true));
  await act(async () => result.current.loadMore());
  expect(result.current.error).toBe('搜索未能完成，请重试。');
  expect(result.current.items).toHaveLength(1);
  await act(async () => result.current.loadMore());
  expect(result.current.items.map(item => item.session.id)).toEqual(['first', 'second']);
  expect(result.current.error).toBeNull();
  expect(api.searchSessions).toHaveBeenLastCalledWith('正文', 'active', 'cursor', expect.any(AbortSignal));
});
