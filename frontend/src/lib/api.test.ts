import { afterEach, describe, expect, it, vi } from 'vitest';
import { api, ApiError, apiUrl } from './api';
import type { CreateRun } from './types';

afterEach(() => vi.unstubAllGlobals());
const body: CreateRun = { model: 'test', input: { role: 'user', content: [{ type: 'text', text: '你好' }] }, expected_last_message_sequence: 0 };

function mockResponse(data: unknown, status = 200) {
  return vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } })));
}

describe('unified API client', () => {
  it('uploads multipart files without a JSON content type and encodes session paths', async () => {
    mockResponse({ request_id: 'req', data: { id: 'file', session_id: 'a/b' } }, 201);
    const file = new File(['hello'], '你好.txt', { type: 'text/plain' });
    const controller = new AbortController();
    expect(await api.uploadSessionFile('a/b', file, controller.signal)).toEqual({ id: 'file', session_id: 'a/b' });
    const [url, init] = vi.mocked(fetch).mock.calls[0];
    expect(url).toBe('/api/sessions/a%2Fb/files');
    expect(init?.method).toBe('POST');
    expect(init?.body).toBeInstanceOf(FormData);
    expect((init?.body as FormData).get('file')).toBe(file);
    expect(init?.headers).not.toHaveProperty('Content-Type');
    expect(init?.signal).toBe(controller.signal);
    await api.createRun('a/b', { ...body, attachments: ['file'] }, 'attach');
    expect(JSON.parse(vi.mocked(fetch).mock.calls[1][1]?.body as string).attachments).toEqual(['file']);
    mockResponse({ data: { items: [{ id: 'file' }] } });
    expect(await api.listSessionFiles('a/b')).toEqual({ items: [{ id: 'file' }] });
  });
  it('unwraps model and persistent envelopes', async () => {
    mockResponse({ data: [{ id: 'model' }] });
    expect(await api.listModels()).toEqual([{ id: 'model' }]);
    expect(fetch).toHaveBeenCalledWith('/api/models', expect.anything());
    mockResponse({ request_id: 'req', data: { id: 'session' } });
    expect(await api.createSession()).toEqual({ id: 'session' });
    expect(fetch).toHaveBeenCalledWith('/api/sessions', expect.objectContaining({ method: 'POST', body: '{}' }));
  });

  it('preserves absent versus unlimited max_steps and idempotency keys', async () => {
    mockResponse({ request_id: 'req', data: { id: 'run' } }, 202);
    await api.createRun('a/b', body, 'stable-submission-key');
    expect(fetch).toHaveBeenCalledWith('/api/sessions/a%2Fb/runs', expect.objectContaining({ headers: expect.objectContaining({ 'Idempotency-Key': 'stable-submission-key' }), body: JSON.stringify(body) }));
    await api.createRun('session', { ...body, max_steps: null }, 'another-submission-key');
    const init = vi.mocked(fetch).mock.calls[1][1]!;
    expect(JSON.parse(init.body as string)).toHaveProperty('max_steps', null);
  });

  it('passes pagination and session status without losing zero', async () => {
    mockResponse({ data: { items: [], next_cursor: null } });
    await api.listSessions('archived', 'cursor +/?');
    expect(fetch).toHaveBeenLastCalledWith('/api/sessions?status=archived&cursor=cursor+%2B%2F%3F&limit=50', expect.anything());
    await api.listMessages('session', { after_sequence: 0, before_sequence: 50, limit: 20 });
    expect(fetch).toHaveBeenLastCalledWith('/api/sessions/session/messages?after_sequence=0&before_sequence=50&limit=20', expect.anything());
    expect(apiUrl('/runs', { cursor: undefined })).toBe('/api/runs');
  });

  it('keeps conflict metadata for controller recovery', async () => {
    mockResponse({ request_id: 'req', error: { code: 'session_busy', message: 'This session is busy.', retryable: false, details: { active_run_id: 'run-active' } } }, 409);
    await expect(api.createRun('session', body, 'submission-key')).rejects.toMatchObject({ name: 'ApiError', status: 409, code: 'session_busy', details: { active_run_id: 'run-active' }, retryable: false });
  });

  it.each([
    ['attachments_require_tools', 422, '支持工具调用的模型'],
    ['file_too_large', 413, '10 MiB'],
    ['file_changed', 409, '重新上传'],
    ['file_upload_timeout', 408, '上传超时'],
  ])('localizes attachment errors while retaining their codes: %s', async (code, status, message) => {
    mockResponse({ error: { code, message: 'provider diagnostics', retryable: false } }, status);
    await expect(api.uploadSessionFile('session', new File(['x'], 'x.txt'))).rejects.toMatchObject({ code, status, message: expect.stringContaining(message) });
  });

  it('sanitizes HTML proxy errors and network exceptions', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('<h1>SECRET stack trace</h1>', { status: 502 })));
    try { await api.listModels(); } catch (error) {
      expect(error).toBeInstanceOf(ApiError);
      expect((error as ApiError).message).not.toContain('SECRET');
      expect(error).toMatchObject({ status: 502, retryable: true });
    }
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('secret private URL')));
    await expect(api.listTools()).rejects.toMatchObject({ code: 'network_error', retryable: true, status: 0 });
  });

  it('does not convert navigation abort into an API failure', async () => {
    const controller = new AbortController();
    controller.abort();
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(controller.signal.reason));
    await expect(api.getSession('session', controller.signal)).rejects.toBe(controller.signal.reason);
  });

  it.each([{}, [], { request_id: 'req' }])('rejects malformed success envelope %j', async value => {
    mockResponse(value);
    await expect(api.listModels()).rejects.toMatchObject({ code: 'invalid_response' });
  });

  it('uses explicit cancellation endpoint only when asked', async () => {
    mockResponse({ data: { id: 'run', status: 'cancelling' } }, 202);
    expect(await api.cancelRun('run')).toMatchObject({ status: 'cancelling' });
    expect(fetch).toHaveBeenCalledWith('/api/runs/run/cancel', expect.objectContaining({ method: 'POST' }));
  });
});

it('persists session skill choices and distinguishes inherited from explicitly empty run skills', async () => {
  mockResponse({ data: { id: 'session', skill_ids: ['research'] } });
  await api.createSession('任务', undefined, ['research']); expect(fetch).toHaveBeenLastCalledWith('/api/sessions', expect.objectContaining({ body: '{"title":"任务","skill_ids":["research"]}' }));
  await api.updateSession('session', { skill_ids: [] }); expect(fetch).toHaveBeenLastCalledWith('/api/sessions/session', expect.objectContaining({ method: 'PATCH', body: '{"skill_ids":[]}' }));
  await api.createRun('session', body, 'inherit'); expect(JSON.parse(vi.mocked(fetch).mock.calls.at(-1)?.[1]?.body as string)).not.toHaveProperty('skills');
  await api.createRun('session', { ...body, skills: [] }, 'clear'); expect(JSON.parse(vi.mocked(fetch).mock.calls.at(-1)?.[1]?.body as string)).toHaveProperty('skills', []);
});
