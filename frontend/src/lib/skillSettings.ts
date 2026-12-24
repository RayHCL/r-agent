import { ApiError, fetchApi, isRecord, responseError } from './api';

export interface SkillFile { path: string; size: number; kind: 'text' | 'binary' }
export interface SkillSummary {
  id: string; name: string; description: string; enabled: boolean;
  created_at: string; updated_at: string; files: SkillFile[]; digest: string;
}
export interface SkillDetail extends SkillSummary { content: string; instructions: string; metadata: Record<string, unknown> }
export interface SkillResource extends SkillFile { content: string | null; base64: string | null }
export const MAX_SKILL_UPLOAD_BYTES = 1024 * 1024;
function invalid(): never { throw new ApiError('Skill 响应格式不正确，请重试。', 502, 'invalid_response'); }
function file(value: unknown): SkillFile {
  if (!isRecord(value) || typeof value.path !== 'string' || !Number.isSafeInteger(value.size) || Number(value.size) < 0 || !['text', 'binary'].includes(String(value.kind))) invalid();
  return { path: value.path, size: value.size as number, kind: value.kind as SkillFile['kind'] };
}
function summary(value: unknown): SkillSummary {
  if (!isRecord(value) || typeof value.id !== 'string' || typeof value.name !== 'string' || typeof value.description !== 'string'
    || typeof value.enabled !== 'boolean' || typeof value.created_at !== 'string' || typeof value.updated_at !== 'string'
    || typeof value.digest !== 'string' || !Array.isArray(value.files)) invalid();
  return { id: value.id, name: value.name, description: value.description, enabled: value.enabled,
    created_at: value.created_at, updated_at: value.updated_at, digest: value.digest, files: value.files.map(file) };
}
function detail(value: unknown): SkillDetail {
  const item = summary(value);
  if (!isRecord(value) || typeof value.content !== 'string' || typeof value.instructions !== 'string' || !isRecord(value.metadata)) invalid();
  return { ...item, content: value.content, instructions: value.instructions, metadata: value.metadata };
}
async function data(path: string, init: RequestInit = {}, query?: Record<string, string>): Promise<unknown> {
  const response = await fetchApi(path, init, query);
  if (!response.ok) throw await responseError(response);
  let body: unknown;
  try { body = await response.json(); } catch { invalid(); }
  if (!isRecord(body) || !Object.hasOwn(body, 'data')) invalid();
  return body.data;
}
const path = (id: string) => `/skills/${encodeURIComponent(id)}`;
export const skillSettingsApi = {
  async list(signal?: AbortSignal): Promise<SkillSummary[]> {
    const result = await data('/skills', { signal });
    if (!Array.isArray(result)) invalid();
    return result.map(summary);
  },
  async import(file: File, enabled = false): Promise<SkillDetail> {
    const body = new FormData(); body.append('file', file); body.append('enabled', String(enabled));
    return detail(await data('/skills/import', { method: 'POST', body }));
  },
  async get(id: string, signal?: AbortSignal): Promise<SkillDetail> { return detail(await data(path(id), { signal })); },
  async update(id: string, enabled: boolean): Promise<SkillSummary> {
    return summary(await data(path(id), { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }) }));
  },
  async remove(id: string): Promise<void> {
    const result = await data(path(id), { method: 'DELETE' });
    if (!isRecord(result) || result.id !== id || result.deleted !== true) invalid();
  },
  async resource(id: string, resourcePath: string, signal?: AbortSignal): Promise<SkillResource> {
    const result = await data(`${path(id)}/files`, { signal }, { path: resourcePath });
    const entry = file(result);
    if (!isRecord(result) || (entry.kind === 'text' ? typeof result.content !== 'string' || result.base64 !== null : result.content !== null || typeof result.base64 !== 'string')) invalid();
    return { ...entry, content: result.content as string | null, base64: result.base64 as string | null };
  },
};
export function skillSettingsError(error: unknown): string {
  if (!(error instanceof ApiError)) return 'Skill 操作未能完成，请稍后重试。';
  switch (error.code) {
    case 'skill_exists': return '同名 Skill 已存在。请修改名称，或删除原有 Skill 后重新导入。';
    case 'skill_too_large': return '文件或解压后的内容超过限制，请缩小 Skill 包后重试。';
    case 'skill_not_found': return 'Skill 或资源已不存在，请重新加载列表。';
    case 'skills_require_tools': return '使用 Skill 需要支持工具调用的模型。请切换模型或取消 Skill 选择后重新发送。';
    case 'skill_disabled': return '这个 Skill 已被禁用，请重新选择。';
    case 'invalid_skill': return 'Skill 格式不正确：请检查 SKILL.md 中的 name、description 和正文，ZIP 内仅放一个完整 Skill。';
    case 'invalid_request': return 'Skill 请求未通过校验，请检查文件和选择项。';
    case 'origin_not_allowed': return '当前页面没有管理 Skill 的权限，请检查后端允许访问的来源。';
    case 'network_error': return '无法连接后端。操作结果可能尚未确认，请重新加载列表检查。';
    case 'invalid_response': return 'Skill 响应格式不正确，请检查后端服务。';
  }
  if (error.status === 413) return 'Skill 文件超过大小限制。';
  if (error.status === 400 || error.status === 422) return 'Skill 格式未通过校验，请检查文件内容。';
  return 'Skill 操作失败，请重新加载后重试。';
}
