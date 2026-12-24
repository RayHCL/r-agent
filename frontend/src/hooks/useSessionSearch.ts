import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../lib/api';
import type { SessionSearchHit, SessionStatus } from '../lib/types';

export function useSessionSearch(query: string, status: SessionStatus) {
  const [revision, setRevision] = useState(0);
  const text = query.trim();
  const key = JSON.stringify([text, status, revision]);
  const currentKey = useRef(key); currentKey.current = key;
  const controller = useRef<AbortController | null>(null);
  const moreInFlight = useRef(false);
  const [state, setState] = useState<{ key: string; items: SessionSearchHit[]; cursor: string | null; loading: boolean; error: string | null }>({ key, items: [], cursor: null, loading: false, error: null });
  const describe = (cause: unknown) => cause instanceof ApiError ? cause.message : '搜索未能完成，请重试。';

  useEffect(() => {
    const request = new AbortController(); controller.current = request;
    moreInFlight.current = false;
    setState({ key, items: [], cursor: null, loading: !!text, error: null });
    const timer = text ? setTimeout(() => {
      void api.searchSessions(text, status, undefined, request.signal).then(page => {
        if (!request.signal.aborted && currentKey.current === key) setState({ key, items: page.items, cursor: page.next_cursor, loading: false, error: null });
      }).catch(cause => {
        if (!request.signal.aborted && currentKey.current === key) setState({ key, items: [], cursor: null, loading: false, error: describe(cause) });
      });
    }, 250) : undefined;
    return () => { clearTimeout(timer); request.abort(); };
  }, [key, text, status]);

  const loadMore = async () => {
    const request = controller.current;
    if (!request || state.key !== key || !state.cursor || state.loading || moreInFlight.current) return;
    moreInFlight.current = true;
    setState(previous => ({ ...previous, loading: true, error: null }));
    try {
      const page = await api.searchSessions(text, status, state.cursor, request.signal);
      if (!request.signal.aborted && currentKey.current === key) setState(previous => ({
        key, items: [...new Map([...previous.items, ...page.items].map(hit => [hit.session.id, hit])).values()],
        cursor: page.next_cursor, loading: false, error: null,
      }));
    } catch (cause) {
      if (!request.signal.aborted && currentKey.current === key) setState(previous => ({ ...previous, loading: false, error: describe(cause) }));
    } finally { if (currentKey.current === key) moreInFlight.current = false; }
  };
  const reload = useCallback(() => setRevision(value => value + 1), []);
  return { items: state.key === key ? state.items : [], loading: !!text && (state.key !== key || state.loading), error: state.key === key ? state.error : null, hasMore: state.key === key && !!state.cursor, loadMore, reload };
}
