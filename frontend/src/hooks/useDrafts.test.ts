import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useDrafts } from './useDrafts';

const sid = 'ses_' + 'a'.repeat(32);
beforeEach(() => localStorage.clear());
afterEach(() => vi.restoreAllMocks());

describe('durable composer drafts', () => {
  it('restores per-session text after a page remount and removes only the sent draft', () => {
    const first = renderHook(useDrafts);
    act(() => first.result.current.setDrafts({ [sid]: '中文草稿\n第二行', new: 'another draft' }));
    first.unmount();
    const second = renderHook(useDrafts);
    expect(second.result.current.drafts[sid]).toBe('中文草稿\n第二行');
    act(() => second.result.current.setDrafts(previous => ({ ...previous, [sid]: '' })));
    second.unmount();
    const third = renderHook(useDrafts);
    expect(third.result.current.drafts).toEqual({ new: 'another draft' });
  });
  it('recovers malformed storage and reports quota failures without dropping text', () => {
    localStorage.setItem('r-agent.drafts.v1', '{invalid');
    const view = renderHook(useDrafts);
    expect(view.result.current.drafts).toEqual({});
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('quota'); });
    act(() => view.result.current.setDrafts({ new: 'keep me' }));
    expect(view.result.current.saveError).toBe(true);
    expect(view.result.current.drafts.new).toBe('keep me');
  });
});
