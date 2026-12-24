import { useCallback, useEffect, useState } from 'react';
import { api } from '../lib/api';
import type { ContextUsage } from '../lib/types';

export function useContextUsage(sessionId: string | null, model: string | undefined, tools: string[], active: boolean, revision: string) {
  const key = JSON.stringify([sessionId, model, tools]);
  const [state, setState] = useState<{ key: string; data: ContextUsage | null; loading: boolean; error: boolean }>({ key: '', data: null, loading: false, error: false });
  const [retry, setRetry] = useState(0);
  const refresh = useCallback(() => setRetry(value => value + 1), []);
  useEffect(() => {
    const [id, modelId, selectedTools] = JSON.parse(key) as [string | null, string | null, string[]];
    if (!id || !modelId) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;
    async function read() {
      clearTimeout(timer);
      controller?.abort();
      const current = new AbortController(); controller = current;
      setState(previous => ({ key, data: previous.key === key ? previous.data : null, loading: true, error: false }));
      try {
        const data = await api.contextUsage(id!, { model: modelId!, tools: selectedTools }, current.signal);
        if (!disposed && !current.signal.aborted) setState({ key, data, loading: false, error: false });
      } catch {
        if (!disposed && !current.signal.aborted) setState({ key, data: null, loading: false, error: true });
      } finally {
        if (!disposed && !current.signal.aborted && active) timer = setTimeout(() => void read(), 3000);
      }
    }
    void read();
    const focus = () => void read();
    window.addEventListener('focus', focus);
    return () => { disposed = true; controller?.abort(); clearTimeout(timer); window.removeEventListener('focus', focus); };
  }, [key, active, revision, retry]);
  if (!sessionId || !model) return { data: null, loading: false, error: false, refresh };
  const current = state.key === key ? state : { data: null, loading: true, error: false };
  return { data: current.data, loading: current.loading, error: current.error, refresh };
}
