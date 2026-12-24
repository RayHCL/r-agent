import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../lib/api';
import type { ContextUsage } from '../lib/types';
import { useContextUsage } from './useContextUsage';

vi.mock('../lib/api', () => ({ api: { contextUsage: vi.fn() } }));
const read = vi.mocked(api.contextUsage);
const usage = (id = 's1'): ContextUsage => ({ session_id: id, model: 'm1', active_run_id: null, estimated: true, input_tokens: 1200, context_window_tokens: 128000, output_reserved_tokens: 1024, message_count: 4, breakdown: { instructions: 0, messages: 900, tool_results: 100, tool_definitions: 200 } });
beforeEach(() => { vi.resetAllMocks(); read.mockResolvedValue(usage()); });
afterEach(() => vi.useRealTimers());

describe('context usage refresh', () => {
  it('clears the previous session immediately and ignores late responses', async () => {
    let resolve!: (value: ContextUsage) => void;
    read.mockReturnValueOnce(new Promise(done => { resolve = done; }));
    const { result, rerender } = renderHook(({ id }) => useContextUsage(id, 'm1', [], false, ''), { initialProps: { id: 's1' } });
    read.mockResolvedValue(usage('s2'));
    rerender({ id: 's2' });
    expect(result.current.data).toBeNull();
    await waitFor(() => expect(result.current.data?.session_id).toBe('s2'));
    expect(result.current).not.toHaveProperty('key');
    await act(async () => resolve(usage('s1')));
    expect(result.current.data?.session_id).toBe('s2');
    expect(read.mock.calls[0][2]?.aborted).toBe(true);
  });

  it('polls active runs, refreshes on completion, and stops polling idle sessions', async () => {
    vi.useFakeTimers();
    const { result, rerender, unmount } = renderHook(({ active, revision }) => useContextUsage('s1', 'm1', ['echo'], active, revision), { initialProps: { active: true, revision: 'one' } });
    await act(async () => {});
    expect(result.current.data?.input_tokens).toBe(1200);
    await act(async () => vi.advanceTimersByTimeAsync(3000));
    expect(read).toHaveBeenCalledTimes(2);
    rerender({ active: false, revision: 'two' });
    await act(async () => {});
    expect(read).toHaveBeenCalledTimes(3);
    await act(async () => vi.advanceTimersByTimeAsync(9000));
    expect(read).toHaveBeenCalledTimes(3);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('clears stale values on failure and retries without blocking the composer', async () => {
    read.mockRejectedValueOnce(new Error('offline'));
    const { result, rerender } = renderHook(({ model }) => useContextUsage('s1', model, [], false, ''), { initialProps: { model: 'm1' } });
    await waitFor(() => expect(result.current.error).toBe(true));
    expect(result.current.data).toBeNull();
    act(() => result.current.refresh());
    await waitFor(() => expect(result.current.data).not.toBeNull());
    rerender({ model: 'm2' });
    expect(result.current.data).toBeNull();
    await waitFor(() => expect(read).toHaveBeenLastCalledWith('s1', { model: 'm2', tools: [] }, expect.any(AbortSignal)));
  });
});
