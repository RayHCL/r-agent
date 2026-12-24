import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from './api';
import { skillSettingsApi, skillSettingsError } from './skillSettings';
const summary = { id: 'research', name: 'research', description: '整理资料', enabled: false, created_at: 'today', updated_at: 'today', digest: 'digest', files: [{ path: 'SKILL.md', size: 80, kind: 'text' }] };
const detail = { ...summary, content: '---\nname: research\n---\n正文', instructions: '正文', metadata: { name: 'research' } };
function respond(data: unknown, status = 200) { vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => new Response(JSON.stringify({ request_id: 'r', data }), { status }))); }
afterEach(() => vi.unstubAllGlobals());
describe('Skill management API', () => {
  it('uploads browser files as multipart and lets the browser provide the boundary', async () => {
    respond(detail, 201); const file = new File(['skill'], 'SKILL.md', { type: 'text/markdown' });
    expect(await skillSettingsApi.import(file)).toEqual(detail);
    const [url, request] = vi.mocked(fetch).mock.calls[0];
    expect(url).toBe('/api/skills/import'); expect(request?.method).toBe('POST');
    expect(request?.headers).not.toHaveProperty('Content-Type');
    const form = request?.body as FormData; expect(form.get('file')).toBe(file); expect(form.get('enabled')).toBe('false');
    await skillSettingsApi.import(file, true); expect((vi.mocked(fetch).mock.calls[1][1]?.body as FormData).get('enabled')).toBe('true');
  });
  it('loads list/detail, applies an explicit enabled patch, and encodes resource paths', async () => {
    respond([summary]); expect(await skillSettingsApi.list()).toEqual([summary]);
    respond(detail); expect(await skillSettingsApi.get('a/b')).toEqual(detail); expect(fetch).toHaveBeenCalledWith('/api/skills/a%2Fb', expect.anything());
    respond({ ...summary, enabled: true }); await skillSettingsApi.update('research', true);
    expect(fetch).toHaveBeenCalledWith('/api/skills/research', expect.objectContaining({ method: 'PATCH', body: '{"enabled":true}' }));
    const resource = { path: 'refs/a b.md', kind: 'text', content: '# saved', base64: null, size: 7 }; respond(resource);
    expect(await skillSettingsApi.resource('research', resource.path)).toEqual(resource);
    expect(fetch).toHaveBeenCalledWith('/api/skills/research/files?path=refs%2Fa+b.md', expect.anything());
    respond({ path: 'image.png', kind: 'binary', content: null, base64: 'aGVsbG8=', size: 5 }); expect(await skillSettingsApi.resource('research', 'image.png')).toMatchObject({ kind: 'binary', content: null });
    respond({ id: 'research', deleted: true }); await skillSettingsApi.remove('research'); expect(fetch).toHaveBeenCalledWith('/api/skills/research', expect.objectContaining({ method: 'DELETE' }));
  });
  it.each([{}, { ...summary, enabled: 'true' }, { ...summary, files: [{ path: 'bad', kind: 'text', size: -1 }] }])('rejects malformed public Skill data', async value => {
    respond([value]); await expect(skillSettingsApi.list()).rejects.toMatchObject({ code: 'invalid_response' });
  });
  it('rejects incomplete resource/detail responses and does not surface raw server diagnostics', async () => {
    respond(summary); await expect(skillSettingsApi.get('research')).rejects.toMatchObject({ code: 'invalid_response' });
    respond({ path: 'bad', kind: 'text', size: 2, content: null, base64: null }); await expect(skillSettingsApi.resource('research', 'bad')).rejects.toMatchObject({ code: 'invalid_response' });
    expect(skillSettingsError(new ApiError('private-path-secret', 409, 'skill_exists'))).toContain('同名');
    expect(skillSettingsError(new ApiError('private-path-secret', 422, 'invalid_skill'))).not.toContain('secret');
    expect(skillSettingsError(new Error('secret'))).not.toContain('secret');
  });
});
