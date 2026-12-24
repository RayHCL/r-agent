import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../lib/api';
import type { SessionFile, SessionFiles } from '../lib/types';

export function useSessionFiles(sessionId: string | null, revision: string) {
  const [state, setState] = useState<{ sessionId: string | null; data: SessionFiles | null; loading: boolean; error: string | null }>({ sessionId: null, data: null, loading: false, error: null });
  const [deleting, setDeleting] = useState<string | null>(null);
  const selected = useRef(sessionId); selected.current = sessionId;
  const mounted = useRef(true);
  const mutation = useRef(false);
  const read = useRef<AbortController | null>(null);
  const refresh = useCallback(async () => {
    read.current?.abort();
    const controller = new AbortController(); read.current = controller;
    if (!sessionId) { setState({ sessionId, data: null, loading: false, error: null }); return; }
    setState(previous => ({ sessionId, data: previous.sessionId === sessionId ? previous.data : null, loading: true, error: null }));
    try {
      const data = await api.listSessionFiles(sessionId, controller.signal);
      if (!controller.signal.aborted && mounted.current && selected.current === sessionId) {
        setState({ sessionId, data, loading: false, error: null });
        return data;
      }
    } catch (error) {
      if (!controller.signal.aborted && mounted.current && selected.current === sessionId) setState(previous => ({ ...previous, loading: false, error: error instanceof ApiError ? error.message : '文件列表加载失败，请重试。' }));
    }
  }, [sessionId]);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; read.current?.abort(); };
  }, []);
  useEffect(() => {
    void refresh();
    const focus = () => { if (!mutation.current) void refresh(); };
    window.addEventListener('focus', focus);
    return () => { read.current?.abort(); window.removeEventListener('focus', focus); };
  }, [refresh, revision]);
  const remove = useCallback(async (file: SessionFile) => {
    if (mutation.current || file.session_id !== selected.current) return false;
    mutation.current = true; setDeleting(file.id); read.current?.abort();
    try {
      const data = await api.deleteSessionFile(file.session_id, file.id);
      if (mounted.current && selected.current === file.session_id) {
        read.current?.abort();
        setState({ sessionId: file.session_id, data, loading: false, error: null });
      }
      return true;
    } catch (error) {
      if (mounted.current && selected.current === file.session_id) {
        const latest = await refresh(); // Reconcile unknown outcomes and durable pending deletions.
        if (latest && !latest.items.some(item => item.id === file.id)) return true;
        if (mounted.current && selected.current === file.session_id) setState(previous => ({ ...previous, error: error instanceof ApiError ? error.message : '无法确认删除结果，请刷新文件列表后重试。' }));
      }
      return false;
    } finally {
      mutation.current = false;
      if (mounted.current) setDeleting(null);
    }
  }, [refresh]);
  const current = state.sessionId === sessionId ? state : { data: null, loading: !!sessionId, error: null };
  return { ...current, deleting, refresh, remove };
}
