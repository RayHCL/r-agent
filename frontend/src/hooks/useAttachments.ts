import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../lib/api';
import type { SessionFile } from '../lib/types';

export const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;
export const MAX_ATTACHMENTS = 8;
export interface PendingAttachment {
  key: string;
  name: string;
  size: number;
  status: 'uploading' | 'ready' | 'error';
  file?: SessionFile;
  error?: string;
}

export function attachmentSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MiB`;
}

/** Upload results always update their original session, including after navigation.
 * Removing a chip only removes the draft selection, never a workspace file. */
export function useAttachments(sessionId: string | null) {
  const [bySession, setBySession] = useState<Record<string, PendingAttachment[]>>({});
  const state = useRef(bySession);
  const uploads = useRef(new Map<string, AbortController>());
  const sources = useRef(new Map<string, File>());
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; uploads.current.forEach(controller => controller.abort()); };
  }, []);
  const update = useCallback((id: string, change: (items: PendingAttachment[]) => PendingAttachment[]) => {
    if (!mounted.current) return;
    state.current = { ...state.current, [id]: change(state.current[id] ?? []) };
    setBySession(state.current);
  }, []);
  const upload = useCallback(async (id: string, key: string, source: File) => {
    const controller = new AbortController();
    uploads.current.set(key, controller);
    update(id, items => items.map(item => item.key === key ? { ...item, status: 'uploading', error: undefined } : item));
    try {
      const file = await api.uploadSessionFile(id, source, controller.signal);
      if (controller.signal.aborted) return;
      if (file.session_id !== id) throw new ApiError('上传结果与会话不匹配，请重新上传。', 500, 'invalid_response');
      update(id, items => items.map(item => item.key === key ? { ...item, status: 'ready', file } : item));
    } catch (cause) {
      if (controller.signal.aborted) return;
      const error = cause instanceof ApiError ? cause.message : '文件上传失败，请检查网络后重试。';
      update(id, items => items.map(item => item.key === key ? { ...item, status: 'error', error } : item));
    } finally { if (uploads.current.get(key) === controller) uploads.current.delete(key); }
  }, [update]);
  const add = useCallback((id: string, files: File[]) => {
    const current = state.current[id] ?? [];
    if (files.length + current.length > MAX_ATTACHMENTS) return '每条消息最多添加 8 个文件，请先移除部分附件。';
    if (files.some(file => file.size > MAX_ATTACHMENT_BYTES)) return '单个文件不能超过 10 MiB，请选择较小的文件。';
    const items: PendingAttachment[] = files.map(file => ({ key: crypto.randomUUID(), name: file.name, size: file.size, status: 'uploading' }));
    update(id, previous => [...previous, ...items]);
    items.forEach((item, index) => { sources.current.set(item.key, files[index]); void upload(id, item.key, files[index]); });
    return null;
  }, [update, upload]);
  const remove = useCallback((id: string, key: string) => {
    uploads.current.get(key)?.abort();
    uploads.current.delete(key); sources.current.delete(key);
    update(id, items => items.filter(item => item.key !== key));
  }, [update]);
  const clearSent = useCallback((id: string, fileIds: string[]) => {
    for (const item of state.current[id] ?? []) if (item.file && fileIds.includes(item.file.id)) remove(id, item.key);
  }, [remove]);
  const retry = useCallback((id: string, key: string) => {
    const source = sources.current.get(key);
    const item = state.current[id]?.find(item => item.key === key);
    if (source && item?.status === 'error') void upload(id, key, source);
  }, [upload]);
  const items = sessionId ? bySession[sessionId] ?? [] : [];
  return { items, add, remove, retry, clearSent, uploading: items.some(item => item.status === 'uploading'), failed: items.some(item => item.status === 'error') };
}
