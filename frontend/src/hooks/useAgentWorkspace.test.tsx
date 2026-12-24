import { StrictMode, type ReactNode } from 'react';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api, ApiError } from '../lib/api';
import { streamRun } from '../lib/sse';
import { skillSettingsApi, type SkillSummary } from '../lib/skillSettings';
import type { MessageRecord, ModelInfo, PersistentEvent, RunRecord, SessionRecord, ToolDefinition } from '../lib/types';
import { useAgentWorkspace } from './useAgentWorkspace';

vi.mock('../lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../lib/api')>();
  return { ...actual, api: Object.fromEntries(Object.keys(actual.api).map((name) => [name, vi.fn()])) };
});
vi.mock('../lib/skillSettings', async importOriginal => {
  const actual = await importOriginal<typeof import('../lib/skillSettings')>();
  return { ...actual, skillSettingsApi: { ...actual.skillSettingsApi, list: vi.fn() } };
});
vi.mock('../lib/sse', () => ({ streamRun: vi.fn() }));
const calls = vi.mocked(api);
const stream = vi.mocked(streamRun);
const now = '2026-10-26T00:00:00Z';
const usage = { input_tokens: 1, output_tokens: 1, total_tokens: 2 };
function session(id = 's1', active: string | null = null): SessionRecord {
  return { id, title: id, active_run_id: active, status: 'active', last_message_sequence: active ? 1 : 0, created_at: now, updated_at: now };
}
function run(id = 'r1', sessionId = 's1'): RunRecord {
  return { id, session_id: sessionId, request_id: 'request', input_message_id: `${id}-input`, context_cutoff_sequence: 1, status: 'running', config: { model: 'test', protocol: 'openai_chat', tools: [], options: {}, max_steps: 8 }, output_message_id: null, output: null, steps: 0, tool_calls: 0, usage, error: null, last_event_sequence: 0, first_available_event_sequence: 0, created_at: now, started_at: now, cancel_requested_at: null, finished_at: null };
}
function message(id: string, sequence: number, runId = 'r1'): MessageRecord {
  return { id, session_id: 's1', run_id: runId, sequence, step_id: null, role: 'user', status: 'completed', origin: 'user', content: [{ type: 'text', text: id }], draft: null, context_eligible: true, created_at: now, updated_at: now, completed_at: now };
}
function event(runId: string, sequence: number, payload: PersistentEvent['event']): PersistentEvent {
  return { request_id: 'request', session_id: 's1', run_id: runId, sequence, step_id: null, message_id: 'message' in payload ? payload.message.id : null, created_at: now, event: payload };
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}
const config = { model: 'test', tools: [] };

beforeEach(() => {
  vi.resetAllMocks();
  localStorage.clear();
  window.history.replaceState(null, '', '/');
  Object.defineProperty(navigator, 'onLine', { configurable: true, value: true });
  calls.listModels.mockResolvedValue([{ id: 'test', protocol: 'openai_chat', available: true, supports_streaming: true, supports_tools: true, supported_options: [] }]);
  calls.listTools.mockResolvedValue([]);
  vi.mocked(skillSettingsApi.list).mockResolvedValue([]);
  calls.listSessions.mockResolvedValue({ items: [session()], next_cursor: null });
  calls.getSession.mockImplementation(async (id) => session(id));
  calls.listRuns.mockResolvedValue({ items: [], next_cursor: null });
  calls.listMessages.mockResolvedValue({ items: [], next_after_sequence: null });
  calls.getRun.mockImplementation(async (id) => run(id));
  stream.mockImplementation((_id, options) => new Promise((_resolve, reject) => {
    options.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
    options.onOpen?.();
  }));
});
afterEach(cleanup);

describe('useAgentWorkspace', () => {
  it('refreshes completed titles for selected and unselected sessions without replacing run metadata', async () => {
    const pending = (id: string): SessionRecord => ({ ...session(id), title: '临时标题', title_status: 'pending', last_message_sequence: 2 });
    calls.listSessions.mockResolvedValue({ items: [pending('s1'), pending('s2')], next_cursor: null });
    calls.getSession.mockImplementation(async id => pending(id));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.selectedSession?.title_status).toBe('pending'));
    calls.getSession.mockImplementation(async id => ({ ...pending(id), title: `已命名 ${id}`, title_status: 'generated', active_run_id: 'stale-run', last_message_sequence: 1 }));
    await waitFor(() => expect(result.current.sessions.map(item => item.title).sort()).toEqual(['已命名 s1', '已命名 s2']), { timeout: 3000 });
    expect(result.current.selectedSession).toMatchObject({ title: '已命名 s1', title_status: 'generated', active_run_id: null, last_message_sequence: 2 });
    const requests = calls.getSession.mock.calls.length;
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 1600)); });
    expect(calls.getSession).toHaveBeenCalledTimes(requests);
  });

  it('does not overwrite a manual rename with an older title poll', async () => {
    const pending: SessionRecord = { ...session(), title_status: 'pending', last_message_sequence: 2 };
    calls.listSessions.mockResolvedValue({ items: [pending], next_cursor: null });
    calls.getSession.mockResolvedValue(pending);
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.selectedSession?.title_status).toBe('pending'));
    const delayed = deferred<SessionRecord>();
    calls.getSession.mockReturnValue(delayed.promise);
    const requests = calls.getSession.mock.calls.length;
    await waitFor(() => expect(calls.getSession).toHaveBeenCalledTimes(requests + 1), { timeout: 3000 });
    calls.updateSession.mockResolvedValue({ ...pending, title: '手动名称', title_status: 'manual' });
    await act(async () => { expect(await result.current.renameSession('s1', '手动名称')).toBe(true); });
    await act(async () => { delayed.resolve({ ...pending, title: '过期的自动标题', title_status: 'generated' }); });
    expect(result.current.selectedSession?.title).toBe('手动名称');
    expect(result.current.sessions[0].title).toBe('手动名称');
  });

  it('blocks explicit session creation during the first submission and releases the guard afterwards', async () => {
    calls.listSessions.mockResolvedValue({ items: [], next_cursor: null });
    const first = deferred<SessionRecord>();
    calls.createSession.mockReturnValueOnce(first.promise).mockResolvedValueOnce(session('other'));
    calls.createRun.mockResolvedValue(run());
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.sessionsLoading).toBe(false));
    let sent!: Promise<boolean>;
    act(() => { sent = result.current.send('first message', config); });
    await waitFor(() => expect(calls.createSession).toHaveBeenCalledTimes(1));
    await act(async () => { await result.current.createSession(); });
    expect(calls.createSession).toHaveBeenCalledTimes(1);
    await act(async () => { first.resolve(session()); expect(await sent).toBe(true); });
    await act(async () => { await result.current.createSession(); });
    expect(calls.createSession).toHaveBeenCalledTimes(2);
    expect(result.current.selectedSessionId).toBe('other');
  });

  it('keeps newer navigation while committing a lazily created session submission exactly once', async () => {
    calls.listSessions.mockResolvedValue({ items: [], next_cursor: null });
    const first = deferred<SessionRecord>();
    calls.createSession.mockReturnValue(first.promise);
    calls.createRun.mockResolvedValue(run());
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.sessionsLoading).toBe(false));
    let sent!: Promise<boolean>;
    act(() => { sent = result.current.send('original message', config); });
    await waitFor(() => expect(calls.createSession).toHaveBeenCalledTimes(1));
    act(() => result.current.selectSession('other'));
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('other'));
    await act(async () => { first.resolve(session()); expect(await sent).toBe(true); });
    expect(result.current.selectedSessionId).toBe('other');
    expect(result.current.selectedRunId).toBeNull();
    expect(result.current.submissionSessionId).toBe('s1');
    expect(calls.createRun).toHaveBeenCalledTimes(1);
    expect(calls.createRun.mock.calls[0].slice(0, 2)).toEqual(['s1', expect.objectContaining({ input: { role: 'user', content: [{ type: 'text', text: 'original message' }] } })]);
  });

  it('blocks explicit creation while the initial upload session is being prepared', async () => {
    calls.listSessions.mockResolvedValue({ items: [], next_cursor: null });
    const first = deferred<SessionRecord>(); calls.createSession.mockReturnValue(first.promise);
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.sessionsLoading).toBe(false));
    let prepared!: Promise<SessionRecord | null>;
    act(() => { prepared = result.current.ensureUploadSession('file', []); });
    await act(async () => { await result.current.createSession(); });
    expect(calls.createSession).toHaveBeenCalledTimes(1);
    await act(async () => { first.resolve(session()); expect(await prepared).toMatchObject({ id: 's1' }); });
  });

  it.each(['message', 'messageSkills', 'upload'] as const)('leaves %s naming to the backend and preserves message text', async (mode) => {
    calls.listSessions.mockResolvedValue({ items: [], next_cursor: null });
    calls.createSession.mockResolvedValue(session('created'));
    calls.createRun.mockResolvedValue(run());
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => { expect(result.current.sessionsLoading).toBe(false); expect(result.current.skillsLoading).toBe(false); });
    const text = `${'a'.repeat(23)}😀after`;
    await act(async () => {
      if (mode === 'upload') expect(await result.current.ensureUploadSession(text, [])).toMatchObject({ id: 'created' });
      else expect(await result.current.send(text, mode === 'messageSkills' ? { ...config, skills: [] } : config)).toBe(true);
    });
    expect(calls.createSession.mock.calls[0][0]).toBeUndefined();
    if (mode !== 'upload') expect(calls.createRun.mock.calls[0][1].input.content).toEqual([{ type: 'text', text }]);
  });

  it('creates an upload session with selected Skills and reuses an existing session', async () => {
    calls.listSessions.mockResolvedValue({ items: [], next_cursor: null });
    calls.createSession.mockResolvedValue(session('upload'));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.sessionsLoading).toBe(false));
    await act(async () => { expect(await result.current.ensureUploadSession('文件草稿', ['research'])).toMatchObject({ id: 'upload' }); });
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('upload'));
    expect(calls.createSession).toHaveBeenCalledWith(undefined, undefined, ['research']);
    await act(async () => { expect(await result.current.ensureUploadSession('继续上传', [])).toMatchObject({ id: 'upload' }); });
    expect(calls.createSession).toHaveBeenCalledTimes(1);
  });

  it('does not switch back or start uploads when session creation finishes after navigation', async () => {
    calls.listSessions.mockResolvedValue({ items: [], next_cursor: null });
    const pending = deferred<SessionRecord>(); calls.createSession.mockReturnValue(pending.promise);
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.sessionsLoading).toBe(false));
    let target!: Promise<SessionRecord | null>;
    act(() => { target = result.current.ensureUploadSession('上传', []); });
    act(() => result.current.selectSession('other'));
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('other'));
    await act(async () => { pending.resolve(session('created')); expect(await target).toBeNull(); });
    expect(result.current.selectedSessionId).toBe('other');
  });

  it('does not prepare an upload for archived or active sessions', async () => {
    calls.getSession.mockResolvedValue({ ...session(), status: 'archived' });
    const { result, unmount } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.selectedSession?.status).toBe('archived'));
    await act(async () => { expect(await result.current.ensureUploadSession('文件', [])).toBeNull(); });
    unmount(); localStorage.clear(); window.history.replaceState(null, '', '/');
    calls.getSession.mockResolvedValue(session('s1', 'r1'));
    const active = renderHook(useAgentWorkspace);
    await waitFor(() => expect(active.result.current.connection).toBe('live'));
    await act(async () => { expect(await active.result.current.ensureUploadSession('文件', [])).toBeNull(); });
    expect(calls.createSession).not.toHaveBeenCalled();
  });

  it('does not prepare uploads while viewing an older run', async () => {
    calls.listRuns.mockResolvedValue({ items: [run('latest'), run('older')], next_cursor: null });
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('live'));
    act(() => result.current.selectRun('older'));
    await waitFor(() => expect(result.current.run?.id).toBe('older'));
    expect(result.current.isHistoricalRun).toBe(true);
    await act(async () => expect(await result.current.ensureUploadSession('文件', [])).toBeNull());
    expect(calls.createSession).not.toHaveBeenCalled();
  });

  it('prevents duplicate lazy upload-session creation and text sends during preparation', async () => {
    calls.listSessions.mockResolvedValue({ items: [], next_cursor: null });
    const pending = deferred<SessionRecord>(); calls.createSession.mockReturnValue(pending.promise);
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.sessionsLoading).toBe(false));
    let target!: Promise<SessionRecord | null>;
    act(() => { target = result.current.ensureUploadSession('文件', []); });
    await act(async () => {
      expect(await result.current.ensureUploadSession('另一个文件', [])).toBeNull();
      expect(await result.current.send('草稿', config)).toBe(false);
    });
    await act(async () => { pending.resolve(session('upload')); await target; });
    expect(calls.createSession).toHaveBeenCalledTimes(1);
    expect(calls.createRun).not.toHaveBeenCalled();
  });

  it('snapshots attachment IDs for an uncertain submission and reuses them on retry', async () => {
    calls.createRun.mockRejectedValueOnce(new ApiError('offline', 0, 'network_error')).mockResolvedValue(run());
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('s1'));
    const attachments = ['file-one'];
    await act(async () => expect(await result.current.send('阅读文件', { ...config, attachments })).toBe(false));
    expect(calls.createRun.mock.calls[0][1]).toMatchObject({ attachments: ['file-one'], input: { role: 'user', content: [{ type: 'text', text: '阅读文件' }] } });
    expect(result.current.pendingSubmission).toMatchObject({ attachments: ['file-one'] });
    await act(async () => expect(await result.current.ensureUploadSession('更多文件', [])).toBeNull());
    attachments.splice(0);
    await act(async () => expect(await result.current.retrySubmission()).toBe(true));
    expect(calls.createRun.mock.calls[1]).toEqual(calls.createRun.mock.calls[0]);
    expect(calls.createRun.mock.calls[1][1].attachments).toEqual(['file-one']);
  });
  it('refreshes MCP tools without resetting an active stream or reading history', async () => {
    calls.getSession.mockResolvedValue(session('s1', 'r1'));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('live'));
    const subscription = stream.mock.calls[0][1];
    const historyReads = calls.listMessages.mock.calls.length;
    const sessionReads = calls.listSessions.mock.calls.length;
    const changed: ToolDefinition[] = [{ name: 'mcp_demo_read', description: 'Read', parameters: { type: 'object' } }];
    calls.listTools.mockResolvedValue(changed);
    await act(async () => result.current.reloadTools());
    expect(result.current.tools).toEqual(changed);
    expect(result.current.selectedSessionId).toBe('s1');
    expect(subscription.signal?.aborted).toBe(false); expect(stream).toHaveBeenCalledTimes(1);
    expect(calls.listMessages).toHaveBeenCalledTimes(historyReads); expect(calls.listSessions).toHaveBeenCalledTimes(sessionReads);
  });

  it('ignores a late bootstrap tool catalog after MCP settings refresh', async () => {
    const bootstrap = deferred<ToolDefinition[]>(); calls.listTools.mockReturnValueOnce(bootstrap.promise);
    const changed: ToolDefinition[] = [{ name: 'mcp_new', description: 'New', parameters: { type: 'object' } }];
    calls.listTools.mockResolvedValue(changed);
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.selectedSessionId).toBe('s1'));
    await act(async () => result.current.reloadTools());
    await act(async () => bootstrap.resolve([]));
    expect(result.current.tools).toEqual(changed);
  });

  it('preserves the last tool catalog and reports a failed refresh to settings', async () => {
    const initial: ToolDefinition[] = [{ name: 'echo', description: '', parameters: { type: 'object' } }];
    calls.listTools.mockResolvedValue(initial);
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.tools).toEqual(initial));
    calls.listTools.mockRejectedValue(new ApiError('offline', 0, 'network_error'));
    await act(async () => { await expect(result.current.reloadTools()).rejects.toMatchObject({ code: 'network_error' }); });
    expect(result.current.tools).toEqual(initial);
  });

  it('refreshes configured models without restarting an active stream or reading session history again', async () => {
    calls.getSession.mockResolvedValue(session('s1', 'r1'));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('live'));
    const subscription = stream.mock.calls[0][1];
    const historyReads = calls.listMessages.mock.calls.length;
    const updated = { ...result.current.models[0], id: 'configured-model' };
    calls.listModels.mockResolvedValue([updated]);
    await act(async () => result.current.reloadModels());
    expect(result.current.models).toEqual([updated]);
    expect(result.current.selectedSessionId).toBe('s1');
    expect(subscription.signal?.aborted).toBe(false);
    expect(stream).toHaveBeenCalledTimes(1);
    expect(calls.listMessages).toHaveBeenCalledTimes(historyReads);
  });

  it('does not replace a saved model catalog with a late bootstrap response', async () => {
    const bootstrap = deferred<ModelInfo[]>();
    calls.listModels.mockReturnValueOnce(bootstrap.promise);
    const updated: ModelInfo = { id: 'configured-model', protocol: 'openai_chat', available: true, supports_tools: true, supports_streaming: true, supported_options: [] };
    calls.listModels.mockResolvedValue([updated]);
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.selectedSessionId).toBe('s1'));
    await act(async () => result.current.reloadModels());
    await act(async () => bootstrap.resolve([]));
    expect(result.current.models).toEqual([updated]);
  });

  it('restores the saved active run even when absent from the first run page; pages history separately from replay', async () => {
    window.history.replaceState(null, '', '/?session=s1');
    calls.getSession.mockResolvedValue(session('s1', 'active'));
    calls.listRuns.mockResolvedValue({ items: [run('older')], next_cursor: 'more' });
    calls.getRun.mockResolvedValue({ ...run('active'), context_cutoff_sequence: 4 });
    calls.listMessages.mockResolvedValueOnce({ items: [message('old1', 1, 'older')], next_after_sequence: 1 })
      .mockResolvedValueOnce({ items: [message('old2', 2, 'older'), message('old3', 3, 'older')], next_after_sequence: null });
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('live'));
    const options = stream.mock.calls[0][1];
    act(() => {
      options.onEvent(event('active', 0, { type: 'agent.queued', input_message_id: 'new' }));
      options.onEvent(event('active', 1, { type: 'message.created', message: message('new', 4, 'active') }));
    });
    expect(result.current.selectedRunId).toBe('active');
    expect(result.current.messages.map((item) => item.id)).toEqual(['old1', 'old2', 'old3', 'new']);
    expect(calls.listMessages.mock.calls.map(([, query]) => query)).toEqual([
      { after_sequence: 0, before_sequence: 4, limit: 200 },
      { after_sequence: 1, before_sequence: 4, limit: 200 },
    ]);
  });

  it('switching sessions aborts only the subscriber and ignores late events', async () => {
    calls.getSession.mockImplementation(async (id) => session(id, id === 's1' ? 'r1' : null));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('live'));
    const options = stream.mock.calls[0][1];
    act(() => result.current.selectSession('s2'));
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('s2'));
    expect(options.signal?.aborted).toBe(true);
    act(() => options.onEvent(event('r1', 0, { type: 'agent.queued', input_message_id: 'old' })));
    expect(result.current.view).toBeNull();
    expect(calls.cancelRun).not.toHaveBeenCalled();
    expect(new URL(window.location.href).searchParams.get('session')).toBe('s2');
    expect(localStorage.getItem('r-agent.session')).toBe('s2');
  });

  it('ignores a delayed read from an earlier session even if fetch does not honor abort', async () => {
    const old = deferred<SessionRecord>();
    calls.getSession.mockImplementation((id) => id === 's1' ? old.promise : Promise.resolve(session(id)));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(calls.getSession).toHaveBeenCalledWith('s1', expect.any(AbortSignal)));
    act(() => result.current.selectSession('s2'));
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('s2'));
    await act(async () => old.resolve(session('s1', 'stale')));
    expect(result.current.selectedSession?.id).toBe('s2');
    expect(result.current.selectedRunId).toBeNull();
  });

  it('reconnects with the last applied cursor and deduplicates the replay boundary', async () => {
    vi.spyOn(Math, 'random').mockReturnValue(0);
    calls.getSession.mockResolvedValue(session('s1', 'r1'));
    const input = message('input', 1);
    stream.mockImplementationOnce(async (_id, options) => {
      options.onEvent(event('r1', 0, { type: 'agent.queued', input_message_id: input.id }));
      options.onEvent(event('r1', 1, { type: 'message.created', message: input }));
      return 'disconnected';
    }).mockImplementationOnce(async (_id, options) => {
      options.onEvent(event('r1', 1, { type: 'message.created', message: input }));
      options.onEvent(event('r1', 2, { type: 'agent.cancelled', reason: 'user_requested', steps: 0, tool_calls: 0, usage, duration_ms: 2 }));
      return 'terminal';
    });
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('complete'), { timeout: 2000 });
    expect(stream.mock.calls.map(([, options]) => options.after)).toEqual([-1, 1]);
    expect(result.current.messages).toHaveLength(1);
    expect(result.current.view?.status).toBe('cancelled');
    expect(calls.cancelRun).not.toHaveBeenCalled();
  });

  it('keeps an ambiguous submission and retries the same body and idempotency key', async () => {
    calls.createRun.mockRejectedValueOnce(new ApiError('offline', 0, 'network_error'))
      .mockImplementationOnce(async () => {
        calls.getSession.mockResolvedValue(session('s1', 'r1'));
        calls.listRuns.mockResolvedValue({ items: [run()], next_cursor: null });
        return run();
      });
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('s1'));
    let accepted = true;
    await act(async () => { accepted = await result.current.send('hello', { ...config, max_steps: null }); });
    expect(accepted).toBe(false);
    expect(result.current.pendingSubmission).toEqual({ sessionId: 's1', text: 'hello' });
    await act(async () => { expect(await result.current.send('another', config)).toBe(false); });
    expect(calls.createRun).toHaveBeenCalledTimes(1);
    const first = calls.createRun.mock.calls[0];
    await act(async () => { accepted = await result.current.retrySubmission(); });
    expect(accepted).toBe(true);
    expect(calls.createRun.mock.calls[1]).toEqual(first);
    expect(first[1].max_steps).toBeNull();
    expect(result.current.pendingSubmission).toBeNull();
    await waitFor(() => expect(result.current.selectedRunId).toBe('r1'));
  });

  it('reloads the authoritative run on busy conflict and does not add an optimistic duplicate message', async () => {
    calls.createRun.mockImplementation(async () => {
      calls.getSession.mockResolvedValue(session('s1', 'someone-else'));
      throw new ApiError('Session is busy', 409, 'session_busy');
    });
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('s1'));
    await act(async () => { expect(await result.current.send('unsent', config)).toBe(false); });
    await waitFor(() => expect(result.current.selectedRunId).toBe('someone-else'));
    expect(result.current.messages).toEqual([]);
    expect(result.current.pendingSubmission).toBeNull();
  });

  it('stops the active run while displaying an older run', async () => {
    calls.getSession.mockResolvedValue(session('s1', 'active'));
    calls.listRuns.mockResolvedValue({ items: [run('active'), run('older')], next_cursor: null });
    calls.cancelRun.mockResolvedValue({ ...run('active'), status: 'cancelling', cancel_requested_at: now });
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('live'));
    act(() => result.current.selectRun('older'));
    await waitFor(() => expect(result.current.run?.id).toBe('older'));
    expect(result.current.isHistoricalRun).toBe(true);
    await act(async () => result.current.stop());
    expect(calls.cancelRun).toHaveBeenCalledWith('active');
    expect(result.current.selectedRunId).toBe('older');
    expect(result.current.run?.id).toBe('older');
  });

  it('does not reconnect after a terminal 204 response', async () => {
    calls.getSession.mockResolvedValue(session('s1', 'r1'));
    stream.mockResolvedValue('consumed');
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('complete'));
    expect(stream).toHaveBeenCalledTimes(1);
  });

  it('waits while offline and resumes the same cursor when connectivity returns', async () => {
    calls.getSession.mockResolvedValue(session('s1', 'r1'));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('live'));
    const first = stream.mock.calls[0][1];
    act(() => first.onEvent(event('r1', 0, { type: 'agent.queued', input_message_id: 'input' })));
    act(() => {
      Object.defineProperty(navigator, 'onLine', { configurable: true, value: false });
      window.dispatchEvent(new Event('offline'));
    });
    await waitFor(() => expect(result.current.connection).toBe('offline'));
    expect(first.signal?.aborted).toBe(true);
    expect(stream).toHaveBeenCalledTimes(1);
    act(() => {
      Object.defineProperty(navigator, 'onLine', { configurable: true, value: true });
      window.dispatchEvent(new Event('online'));
    });
    await waitFor(() => expect(stream).toHaveBeenCalledTimes(2));
    expect(stream.mock.calls[1][1].after).toBe(0);
    expect(calls.cancelRun).not.toHaveBeenCalled();
  });

  it('reconstructs from zero once when an event sequence gap is detected', async () => {
    calls.getSession.mockResolvedValue(session('s1', 'r1'));
    stream.mockImplementationOnce(async (_id, options) => {
      options.onEvent(event('r1', 0, { type: 'agent.queued', input_message_id: 'input' }));
      options.onEvent(event('r1', 2, { type: 'agent.started', model: 'test', protocol: 'openai_chat', max_steps: 8 }));
      return 'disconnected';
    }).mockImplementationOnce(async (_id, options) => {
      options.onEvent(event('r1', 0, { type: 'agent.queued', input_message_id: 'input' }));
      options.onEvent(event('r1', 1, { type: 'agent.cancelled', reason: 'user_requested', steps: 0, tool_calls: 0, usage, duration_ms: 2 }));
      return 'terminal';
    });
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('complete'));
    expect(stream.mock.calls.map(([, options]) => options.after)).toEqual([-1, -1]);
    expect(result.current.view?.lastSequence).toBe(1);
    expect(result.current.view?.status).toBe('cancelled');
  });

  it('resets an expired cursor once, then stops if full history is unavailable', async () => {
    vi.spyOn(Math, 'random').mockReturnValue(0);
    calls.getSession.mockResolvedValue(session('s1', 'r1'));
    stream.mockImplementationOnce(async (_id, options) => {
      options.onEvent(event('r1', 0, { type: 'agent.queued', input_message_id: 'input' }));
      return 'disconnected';
    }).mockRejectedValue(new ApiError('expired', 410, 'event_history_expired'));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('error'), { timeout: 2000 });
    expect(stream.mock.calls.map(([, options]) => options.after)).toEqual([-1, 0, -1]);
    expect(result.current.error).toContain('无法完整恢复');
    expect(result.current.view?.lastSequence).toBe(-1);
  });

  it('creates the first session lazily and rejects delayed pre-submission metadata', async () => {
    calls.listSessions.mockResolvedValue({ items: [], next_cursor: null });
    calls.createSession.mockResolvedValue(session());
    const staleSession = deferred<SessionRecord>();
    const staleRuns = deferred<{ items: RunRecord[]; next_cursor: null }>();
    const committed = deferred<RunRecord>();
    calls.getSession.mockReturnValueOnce(staleSession.promise).mockResolvedValue(session('s1', 'r1'));
    calls.listRuns.mockReturnValueOnce(staleRuns.promise).mockResolvedValue({ items: [run()], next_cursor: null });
    calls.createRun.mockReturnValue(committed.promise);
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.sessionsLoading).toBe(false));
    let sent!: Promise<boolean>;
    act(() => { sent = result.current.send('first prompt', config); });
    await waitFor(() => expect(calls.getSession).toHaveBeenCalledTimes(1));
    await act(async () => { committed.resolve(run()); await sent; });
    await waitFor(() => expect(result.current.selectedRunId).toBe('r1'));
    await act(async () => { staleSession.resolve(session()); staleRuns.resolve({ items: [], next_cursor: null }); });
    expect(result.current.selectedRunId).toBe('r1');
    expect(result.current.selectedSession?.active_run_id).toBe('r1');
    expect(calls.createSession).toHaveBeenCalledWith();
    expect(calls.createRun).toHaveBeenCalledTimes(1);
  });

  it('retains the newly created submission session ID after a definitive POST failure', async () => {
    calls.listSessions.mockResolvedValue({ items: [], next_cursor: null });
    calls.createSession.mockResolvedValue(session('created'));
    calls.createRun.mockRejectedValue(new ApiError('Bad model', 422, 'unknown_model'));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.sessionsLoading).toBe(false));
    expect(result.current.submissionSessionId).toBeNull();
    await act(async () => { expect(await result.current.send('keep this draft', config)).toBe(false); });
    expect(result.current.pendingSubmission).toBeNull();
    expect(result.current.submissionSessionId).toBe('created');
    act(() => result.current.selectSession('another'));
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('another'));
    expect(result.current.submissionSessionId).toBe('created');
  });

  it('refreshes catalogs and sessions after starting with the server offline', async () => {
    calls.listModels.mockRejectedValueOnce(new ApiError('offline', 0, 'network_error'));
    calls.listSessions.mockRejectedValueOnce(new ApiError('offline', 0, 'network_error'));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.error).toBe('offline'));
    await act(async () => result.current.refresh());
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('s1'));
    expect(result.current.models[0].id).toBe('test');
    expect(result.current.sessions).toHaveLength(1);
    expect(result.current.error).toBeNull();
  });

  it('reports rename failures without discarding the error or changing the title', async () => {
    calls.updateSession.mockRejectedValue(new ApiError('Rename failed', 503, 'storage_unavailable'));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('s1'));
    await act(async () => { expect(await result.current.renameSession('s1', 'new title')).toBe(false); });
    expect(result.current.error).toBe('Rename failed');
    expect(result.current.selectedSession?.title).toBe('s1');
    await act(async () => { expect(await result.current.renameSession('s1', '  ')).toBe(false); });
    expect(calls.updateSession).toHaveBeenCalledTimes(1);
    calls.updateSession.mockResolvedValue({ ...session(), title: 'new title' });
    await act(async () => { expect(await result.current.renameSession('s1', 'new title')).toBe(true); });
    expect(result.current.selectedSession?.title).toBe('new title');
  });

  it('refresh restarts a failed subscription when the selected run stays the same', async () => {
    calls.getSession.mockResolvedValue(session('s1', 'r1'));
    stream.mockRejectedValueOnce(new ApiError('Invalid stream', 400, 'invalid_event'));
    const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.connection).toBe('error'));
    expect(result.current.selectedRunId).toBe('r1');
    await act(async () => result.current.refresh());
    await waitFor(() => expect(result.current.connection).toBe('live'));
    expect(result.current.selectedRunId).toBe('r1');
    expect(result.current.error).toBeNull();
    expect(stream.mock.calls.at(-1)?.[1].after).toBe(-1);
  });

  it('is safe under StrictMode cleanup and never cancels the server on unmount', async () => {
    calls.getSession.mockResolvedValue(session('s1', 'r1'));
    const wrapper = ({ children }: { children: ReactNode }) => <StrictMode>{children}</StrictMode>;
    const { result, unmount } = renderHook(useAgentWorkspace, { wrapper });
    await waitFor(() => expect(result.current.connection).toBe('live'));
    const options = stream.mock.calls.at(-1)![1];
    unmount();
    expect(options.signal?.aborted).toBe(true);
    expect(calls.cancelRun).not.toHaveBeenCalled();
    expect(calls.createRun).not.toHaveBeenCalled();
  });
});

const researchSkill: SkillSummary = { id: 'research', name: 'research', description: '整理资料', enabled: true, created_at: now, updated_at: now, files: [], digest: 'abc' };
describe('session Skill selection', () => {
  it('persists choices per session and restores them on navigation', async () => {
    vi.mocked(skillSettingsApi.list).mockResolvedValue([researchSkill]);
    const records: Record<string, SessionRecord> = { s1: { ...session(), skill_ids: [] }, s2: { ...session('s2'), skill_ids: [] } };
    calls.getSession.mockImplementation(async id => records[id]);
    calls.updateSession.mockImplementation(async (id, patch) => { records[id] = { ...records[id], ...patch }; return records[id]; });
    const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.selectedSession?.id).toBe('s1'));
    await act(async () => expect(await result.current.setSessionSkills(['research'])).toBe(true));
    expect(calls.updateSession).toHaveBeenCalledWith('s1', { skill_ids: ['research'] }); expect(result.current.selectedSession?.skill_ids).toEqual(['research']);
    act(() => result.current.selectSession('s2')); await waitFor(() => expect(result.current.selectedSession?.id).toBe('s2'));
    expect(result.current.selectedSession?.skill_ids).toEqual([]);
    act(() => result.current.selectSession('s1')); await waitFor(() => expect(result.current.selectedSession?.skill_ids).toEqual(['research']));
  });
  it('never applies an in-flight choice to a different session', async () => {
    vi.mocked(skillSettingsApi.list).mockResolvedValue([researchSkill]);
    calls.getSession.mockImplementation(async id => ({ ...session(id), skill_ids: [] }));
    const pending = deferred<SessionRecord>(); calls.updateSession.mockReturnValue(pending.promise);
    const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.selectedSession?.id).toBe('s1'));
    let saving!: Promise<boolean>; act(() => { saving = result.current.setSessionSkills(['research']); }); expect(result.current.savingSkills).toBe(true);
    act(() => result.current.selectSession('s2')); await waitFor(() => expect(result.current.selectedSession?.id).toBe('s2'));
    expect(result.current.savingSkills).toBe(false);
    await act(async () => { pending.resolve({ ...session(), skill_ids: ['research'] }); await saving; });
    expect(result.current.selectedSession?.id).toBe('s2'); expect(result.current.selectedSession?.skill_ids).toEqual([]);
    expect(result.current.sessions.find(item => item.id === 's1')?.skill_ids).toEqual(['research']);
  });
  it('refreshes disabled/deleted selections without restarting SSE or losing the run', async () => {
    vi.mocked(skillSettingsApi.list).mockResolvedValue([researchSkill]); calls.getSession.mockResolvedValue({ ...session('s1', 'r1'), skill_ids: ['research'] });
    const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.connection).toBe('live'));
    const subscription = stream.mock.calls[0][1]; const historyReads = calls.listMessages.mock.calls.length;
    vi.mocked(skillSettingsApi.list).mockResolvedValue([{ ...researchSkill, enabled: false }]); calls.getSession.mockResolvedValue({ ...session('s1', 'r1'), skill_ids: [] });
    await act(async () => result.current.reloadSkills()); expect(result.current.selectedSession?.skill_ids).toEqual([]);
    expect(result.current.selectedSession?.active_run_id).toBe('r1'); expect(subscription.signal?.aborted).toBe(false); expect(stream).toHaveBeenCalledOnce();
    expect(calls.listMessages).toHaveBeenCalledTimes(historyReads); expect(result.current.run?.id).toBe('r1');
  });
  it('ignores stale bootstrap catalogs and reload metadata older than a selection save', async () => {
    const bootstrap = deferred<SkillSummary[]>(); vi.mocked(skillSettingsApi.list).mockReturnValueOnce(bootstrap.promise).mockResolvedValue([researchSkill]);
    calls.getSession.mockResolvedValue({ ...session(), skill_ids: [] }); const { result } = renderHook(useAgentWorkspace);
    await waitFor(() => expect(result.current.selectedSession?.id).toBe('s1'));
    await act(async () => result.current.reloadSkills()); await act(async () => bootstrap.resolve([])); expect(result.current.skills).toEqual([researchSkill]);
    const oldMetadata = deferred<SessionRecord>(); calls.getSession.mockReturnValueOnce(oldMetadata.promise);
    let refreshing!: Promise<void>; act(() => { refreshing = result.current.reloadSkills(); }); await waitFor(() => expect(calls.getSession).toHaveBeenCalledTimes(3));
    calls.updateSession.mockResolvedValue({ ...session(), skill_ids: ['research'] }); await act(async () => result.current.setSessionSkills(['research']));
    await act(async () => { oldMetadata.resolve({ ...session(), skill_ids: [] }); await refreshing; }); expect(result.current.selectedSession?.skill_ids).toEqual(['research']);
  });
  it('creates a first session with explicit skills and keeps the exact choice on uncertain retry', async () => {
    calls.listSessions.mockResolvedValue({ items: [], next_cursor: null }); vi.mocked(skillSettingsApi.list).mockResolvedValue([researchSkill]);
    calls.createSession.mockResolvedValue({ ...session(), skill_ids: ['research'] });
    calls.createRun.mockRejectedValueOnce(new ApiError('offline', 0, 'network_error')).mockRejectedValueOnce(new ApiError('offline', 0, 'network_error'));
    const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.skillsLoading).toBe(false));
    const chosen = ['research']; await act(async () => result.current.send('使用选中的 Skill', { ...config, skills: chosen }));
    expect(calls.createSession).toHaveBeenCalledWith(undefined, undefined, ['research']);
    const firstBody = calls.createRun.mock.calls[0][1]; const firstKey = calls.createRun.mock.calls[0][2]; expect(firstBody.skills).toEqual(['research']);
    chosen.splice(0); await act(async () => result.current.retrySubmission());
    expect(calls.createRun.mock.calls[1][1]).toBe(firstBody); expect(calls.createRun.mock.calls[1][1].skills).toEqual(['research']); expect(calls.createRun.mock.calls[1][2]).toBe(firstKey);
  });
  it('allows updating next-run skills while active and does not accept duplicate overlapping saves', async () => {
    vi.mocked(skillSettingsApi.list).mockResolvedValue([researchSkill]); calls.getSession.mockResolvedValue({ ...session('s1', 'r1'), skill_ids: [] });
    const pending = deferred<SessionRecord>(); calls.updateSession.mockReturnValue(pending.promise);
    const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.connection).toBe('live'));
    let saving!: Promise<boolean>; act(() => { saving = result.current.setSessionSkills(['research']); });
    await act(async () => expect(await result.current.setSessionSkills([])).toBe(false)); expect(calls.updateSession).toHaveBeenCalledOnce();
    await act(async () => { pending.resolve({ ...session(), skill_ids: ['research'] }); await saving; });
    expect(result.current.selectedSession?.active_run_id).toBe('r1'); expect(result.current.selectedSession?.skill_ids).toEqual(['research']); expect(stream).toHaveBeenCalledOnce();
  });
});

describe('Skill selection against delayed session snapshots', () => {
  beforeEach(() => {
    vi.mocked(skillSettingsApi.list).mockResolvedValue([researchSkill]);
    calls.getSession.mockImplementation(async id => ({ ...session(id), skill_ids: [] }));
  });
  it('retains a confirmed selection when terminal SSE metadata was read before the PATCH', async () => {
    const terminal = deferred<'terminal'>(); stream.mockImplementation((_id, options) => { options.onOpen?.(); return terminal.promise; });
    calls.getSession.mockResolvedValue({ ...session('s1', 'r1'), skill_ids: [] });
    const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.connection).toBe('live'));
    const snapshot = deferred<SessionRecord>(); calls.getSession.mockReturnValueOnce(snapshot.promise);
    await act(async () => terminal.resolve('terminal')); await waitFor(() => expect(calls.getSession).toHaveBeenCalledTimes(2));
    calls.updateSession.mockResolvedValue({ ...session('s1', 'r1'), skill_ids: ['research'] });
    await act(async () => result.current.setSessionSkills(['research'])); expect(result.current.selectedSession?.skill_ids).toEqual(['research']);
    await act(async () => snapshot.resolve({ ...session('s1'), skill_ids: [] }));
    expect(result.current.selectedSession?.skill_ids).toEqual(['research']); expect(result.current.selectedSession?.active_run_id).toBeNull();
  });
  it('retains a successful PATCH when switching A to B to A while the old A load is pending', async () => {
    const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.selectedSession?.id).toBe('s1'));
    const patch = deferred<SessionRecord>(); calls.updateSession.mockReturnValueOnce(patch.promise);
    let saving!: Promise<boolean>; act(() => { saving = result.current.setSessionSkills(['research']); });
    act(() => result.current.selectSession('s2')); await waitFor(() => expect(result.current.selectedSession?.id).toBe('s2'));
    const snapshot = deferred<SessionRecord>(); calls.getSession.mockReturnValueOnce(snapshot.promise);
    act(() => result.current.selectSession('s1')); await waitFor(() => expect(calls.getSession).toHaveBeenCalledTimes(3));
    expect(result.current.selectedSession).toBeNull();
    await act(async () => { patch.resolve({ ...session('s1'), skill_ids: ['research'] }); await saving; });
    await act(async () => snapshot.resolve({ ...session('s1'), skill_ids: [] }));
    expect(result.current.selectedSession?.id).toBe('s1'); expect(result.current.selectedSession?.skill_ids).toEqual(['research']);
  });
  it.each(['rename', 'archive'] as const)('retains a new choice after a delayed %s response', async operation => {
    const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.selectedSession?.id).toBe('s1'));
    const snapshot = deferred<SessionRecord>(); calls.updateSession.mockReturnValueOnce(snapshot.promise).mockResolvedValue({ ...session(), skill_ids: ['research'] });
    let modifying!: Promise<unknown>; act(() => { modifying = operation === 'rename' ? result.current.renameSession('s1', 'new title') : result.current.archiveSession('s1', true); });
    await act(async () => result.current.setSessionSkills(['research']));
    await act(async () => { snapshot.resolve({ ...session(), title: 'new title', status: operation === 'archive' ? 'archived' : 'active', skill_ids: [] }); await modifying; });
    expect(result.current.selectedSession?.skill_ids).toEqual(['research']); expect(result.current.selectedSession?.title).toBe('new title');
  });
  it('does not overwrite a PATCH with a catalog metadata read started while the save was pending', async () => {
    const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.selectedSession?.id).toBe('s1'));
    const patch = deferred<SessionRecord>(); calls.updateSession.mockReturnValueOnce(patch.promise);
    let saving!: Promise<boolean>; act(() => { saving = result.current.setSessionSkills(['research']); });
    const snapshot = deferred<SessionRecord>(); calls.getSession.mockReturnValueOnce(snapshot.promise);
    let refreshing!: Promise<void>; act(() => { refreshing = result.current.reloadSkills(); }); await waitFor(() => expect(calls.getSession).toHaveBeenCalledTimes(2));
    await act(async () => { patch.resolve({ ...session(), skill_ids: ['research'] }); await saving; });
    await act(async () => { snapshot.resolve({ ...session(), skill_ids: [] }); await refreshing; });
    expect(result.current.selectedSession?.skill_ids).toEqual(['research']);
  });
  it('keeps catalog readiness false after bootstrap failure and recovers after a successful reload', async () => {
    vi.mocked(skillSettingsApi.list).mockRejectedValueOnce(new ApiError('offline', 0, 'network_error'));
    const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.skillsLoading).toBe(false));
    expect(result.current.skillsReady).toBe(false);
    await act(async () => result.current.reloadSkills()); expect(result.current.skillsReady).toBe(true);
  });
});

it('keeps a newly saved enabled Skill when catalog cleanup removes the previous choice during PATCH', async () => {
  const oldSkill = { ...researchSkill, id: 'old-skill', name: 'old-skill' };
  vi.mocked(skillSettingsApi.list).mockResolvedValue([oldSkill, researchSkill]);
  calls.getSession.mockResolvedValue({ ...session(), skill_ids: ['old-skill'] });
  const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.selectedSession?.skill_ids).toEqual(['old-skill']));
  const patch = deferred<SessionRecord>(); calls.updateSession.mockReturnValueOnce(patch.promise);
  let saving!: Promise<boolean>; act(() => { saving = result.current.setSessionSkills(['research']); });
  vi.mocked(skillSettingsApi.list).mockResolvedValue([{ ...oldSkill, enabled: false }, researchSkill]);
  calls.getSession.mockResolvedValueOnce({ ...session(), skill_ids: [] }).mockResolvedValue({ ...session(), skill_ids: ['research'] });
  await act(async () => result.current.reloadSkills()); expect(result.current.selectedSession?.skill_ids).toEqual([]);
  await act(async () => { patch.resolve({ ...session(), skill_ids: ['research'] }); expect(await saving).toBe(true); });
  expect(result.current.selectedSession?.skill_ids).toEqual(['research']); expect(result.current.sessions.find(item => item.id === 's1')?.skill_ids).toEqual(['research']);
  expect(calls.getSession).toHaveBeenCalledTimes(3); expect(result.current.savingSkills).toBe(false);
});

it('reports a definitive skills_require_tools rejection without clearing the selection or leaving a retry pending', async () => {
  vi.mocked(skillSettingsApi.list).mockResolvedValue([researchSkill]);
  calls.getSession.mockResolvedValue({ ...session(), skill_ids: ['research'] });
  calls.createRun.mockRejectedValue(new ApiError('private provider diagnostics', 422, 'skills_require_tools'));
  const { result } = renderHook(useAgentWorkspace); await waitFor(() => expect(result.current.selectedSession?.skill_ids).toEqual(['research']));
  await act(async () => expect(await result.current.send('需要 Skill', { ...config, skills: ['research'] })).toBe(false));
  expect(result.current.error).toBe('使用 Skill 需要支持工具调用的模型。请切换模型或取消 Skill 选择后重新发送。');
  expect(result.current.pendingSubmission).toBeNull(); expect(result.current.selectedSession?.skill_ids).toEqual(['research']);
  expect(calls.updateSession).not.toHaveBeenCalled(); expect(result.current.sending).toBe(false);
});

it('persists pins, sorts them before recent sessions and rejects stale refresh values', async () => {
  const older = { ...session('older'), updated_at: '2026-01-01T00:00:00Z', pinned: false };
  const recent = { ...session('recent'), pinned: false };
  calls.listSessions.mockResolvedValue({ items: [recent, older], next_cursor: null });
  calls.getSession.mockImplementation(async id => id === 'older' ? older : recent);
  calls.updateSession.mockResolvedValue({ ...older, pinned: true });
  const { result } = renderHook(() => useAgentWorkspace());
  await waitFor(() => expect(result.current.sessions).toHaveLength(2));
  const pending = deferred<{ items: SessionRecord[]; next_cursor: null }>();
  calls.listSessions.mockReturnValueOnce(pending.promise);
  let refresh!: Promise<void>;
  act(() => { refresh = result.current.refresh(); });
  await act(async () => { expect(await result.current.pinSession('older', true)).toBe(true); });
  expect(result.current.sessions[0]).toMatchObject({ id: 'older', pinned: true });
  await act(async () => { pending.resolve({ items: [recent, older], next_cursor: null }); await refresh; });
  expect(result.current.sessions[0]).toMatchObject({ id: 'older', pinned: true });
  expect(calls.updateSession).toHaveBeenCalledWith('older', { pinned: true });
});

it('adds an unloaded search result to the sidebar when pinned', async () => {
  calls.updateSession.mockResolvedValue({ ...session('unloaded'), pinned: true });
  const { result } = renderHook(() => useAgentWorkspace());
  await waitFor(() => expect(result.current.sessions).toHaveLength(1));
  await act(async () => { await result.current.pinSession('unloaded', true); });
  expect(result.current.sessions[0]).toMatchObject({ id: 'unloaded', pinned: true });
});
