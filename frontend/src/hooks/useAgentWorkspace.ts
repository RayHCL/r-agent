import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api, ApiError } from '../lib/api';
import { applyRunEvent, createRunView } from '../lib/projection';
import { streamRun } from '../lib/sse';
import { skillSettingsApi, skillSettingsError, type SkillSummary } from '../lib/skillSettings';
import type {
  CreateRun, MessageRecord, ModelInfo, RunRecord, RunView, SessionRecord,
  SessionStatus, ToolDefinition,
} from '../lib/types';

export type ConnectionStatus = 'idle' | 'connecting' | 'live' | 'reconnecting' | 'offline' | 'error' | 'complete';
export interface SendOptions { budget?: CreateRun['budget']; model: string; tools: string[]; skills?: string[]; attachments?: string[]; max_steps?: number | null; revision_of?: string }
interface Submission { sessionId: string; text: string; body: CreateRun; key: string }
const SAVED_SESSION = 'r-agent.session';
const MAX_RETRIES = 6;

function rememberedSession(): string | null {
  const url = new URL(window.location.href);
  const fromUrl = url.searchParams.get('session');
  if (fromUrl) return fromUrl;
  try { return localStorage.getItem(SAVED_SESSION); } catch { return null; }
}

function rememberSession(id: string | null) {
  const url = new URL(window.location.href);
  if (id) url.searchParams.set('session', id);
  else url.searchParams.delete('session');
  window.history.replaceState(null, '', url);
  // Store only the selected identifier, never prompts, credentials, or a cursor
  // detached from its in-memory projection.
  try {
    if (id) localStorage.setItem(SAVED_SESSION, id);
    else localStorage.removeItem(SAVED_SESSION);
  } catch { /* Private browsing can disable storage. */ }
}

function describe(error: unknown): string {
  if (error instanceof ApiError && error.code === 'skills_require_tools') return skillSettingsError(error);
  return error instanceof ApiError ? error.message : '请求未能完成，请检查网络后重试。';
}
function mergeById<T extends { id: string }>(before: T[], after: T[]): T[] {
  return [...new Map([...before, ...after].map((item) => [item.id, item])).values()];
}
function sortSessions(items: SessionRecord[]) {
  return items.sort((a, b) => Number(!!b.pinned) - Number(!!a.pinned) || b.updated_at.localeCompare(a.updated_at) || b.id.localeCompare(a.id));
}
function cancelled(signal: AbortSignal) {
  if (signal.aborted) throw new DOMException('Aborted', 'AbortError');
}
function pause(milliseconds: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    cancelled(signal);
    const abort = () => { clearTimeout(timer); reject(new DOMException('Aborted', 'AbortError')); };
    const timer = setTimeout(() => { signal.removeEventListener('abort', abort); resolve(); }, milliseconds);
    signal.addEventListener('abort', abort, { once: true });
  });
}
function waitUntilOnline(signal: AbortSignal): Promise<void> {
  if (navigator.onLine) return Promise.resolve();
  return new Promise((resolve, reject) => {
    cancelled(signal);
    const cleanup = () => { window.removeEventListener('online', online); signal.removeEventListener('abort', abort); };
    const online = () => { cleanup(); resolve(); };
    const abort = () => { cleanup(); reject(new DOMException('Aborted', 'AbortError')); };
    window.addEventListener('online', online, { once: true });
    signal.addEventListener('abort', abort, { once: true });
  });
}

/** Read every history page up to the selected run's input. Run messages are
 * reconstructed only from events, so a saved draft cannot receive deltas twice. */
async function readHistory(sessionId: string, before: number | undefined, signal: AbortSignal) {
  const result: MessageRecord[] = [];
  let after = 0;
  while (true) {
    const page = await api.listMessages(sessionId, { after_sequence: after, before_sequence: before, limit: 200 }, signal);
    cancelled(signal);
    result.push(...page.items);
    if (page.next_after_sequence === null) return result;
    if (page.next_after_sequence <= after) throw new ApiError('历史消息分页异常，请重新加载会话。', 500, 'invalid_pagination');
    after = page.next_after_sequence;
  }
}

export function useAgentWorkspace() {
  const [sessions, setSessions] = useState<SessionRecord[]>([]);
  const [pinningSessions, setPinningSessions] = useState<string[]>([]);
  const pinRequests = useRef(new Set<string>());
  const [sessionStatus, setSessionStatusState] = useState<SessionStatus>('active');
  const [sessionsLoading, setSessionsLoading] = useState(true);
  const [sessionsCursor, setSessionsCursor] = useState<string | null>(null);
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(rememberedSession);
  const [selectedSession, setSelectedSession] = useState<SessionRecord | null>(null);
  const [models, setModels] = useState<ModelInfo[]>([]);
  const [tools, setTools] = useState<ToolDefinition[]>([]);
  const [skills, setSkills] = useState<SkillSummary[]>([]);
  const [skillsLoading, setSkillsLoading] = useState(true);
  const [skillsReady, setSkillsReady] = useState(false);
  const [savingSkillSessions, setSavingSkillSessions] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [runsCursor, setRunsCursor] = useState<string | null>(null);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [run, setRun] = useState<RunRecord | null>(null);
  const [history, setHistory] = useState<MessageRecord[]>([]);
  const [view, setView] = useState<RunView | null>(null);
  const [connection, setConnection] = useState<ConnectionStatus>('idle');
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [pending, setPending] = useState<Submission | null>(null);
  const [submissionSessionId, setSubmissionSessionId] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [sessionReload, setSessionReload] = useState(0);
  const mounted = useRef(false);
  const selectedId = useRef(selectedSessionId);
  const selectedRun = useRef(selectedRunId);
  const sessionRef = useRef(selectedSession);
  const statusRef = useRef(sessionStatus);
  const pendingRef = useRef<Submission | null>(null);
  const submissionInFlight = useRef(false);
  const uploadSessionInFlight = useRef(false);
  const stopInFlight = useRef(false);
  const moreSessionsInFlight = useRef(false);
  const moreRunsInFlight = useRef(false);
  const sessionEpoch = useRef(0);
  const modelEpoch = useRef(0);
  const toolEpoch = useRef(0);
  const skillEpoch = useRef(0);
  const skillsRef = useRef<SkillSummary[]>([]);
  const skillsReadyRef = useRef(false);
  const skillSelections = useRef(new Map<string, string[]>());
  const sessionVersions = useRef(new Map<string, number>());
  const savedPins = useRef(new Map<string, boolean>());
  const skillSaves = useRef(new Set<string>());
  selectedId.current = selectedSessionId;
  selectedRun.current = selectedRunId;
  sessionRef.current = selectedSession;
  statusRef.current = sessionStatus;

  const selectSession = useCallback((id: string) => {
    sessionEpoch.current += 1;
    if (selectedId.current === id) setSessionReload((value) => value + 1);
    selectedId.current = id;
    sessionRef.current = null;
    selectedRun.current = null;
    setSelectedSessionId(id);
    setSelectedSession(null);
    setSelectedRunId(null);
    setError(null);
    rememberSession(id);
  }, []);
  const selectRun = useCallback((id: string) => {
    selectedRun.current = id;
    setSelectedRunId(id);
    setError(null);
  }, []);
  const setSessionStatus = useCallback((status: SessionStatus) => {
    statusRef.current = status;
    setSessionStatusState(status);
  }, []);

  const reconcileSession = useCallback((item: SessionRecord, readVersion?: number): SessionRecord => {
    const saved = skillSelections.current.get(item.id);
    const currentVersion = sessionVersions.current.get(item.id) ?? 0;
    let ids = readVersion !== undefined && readVersion !== currentVersion && saved !== undefined ? saved : item.skill_ids;
    if (ids && skillsReadyRef.current) ids = ids.filter(id => skillsRef.current.some(skill => skill.id === id && skill.enabled));
    const stale = readVersion !== undefined && readVersion !== currentVersion;
    const pinned = stale && savedPins.current.has(item.id) ? savedPins.current.get(item.id) : item.pinned;
    if (!stale && pinned !== undefined) savedPins.current.set(item.id, pinned);
    return { ...item, pinned, ...(ids === undefined ? {} : { skill_ids: ids }) };
  }, []);
  const updateSession = useCallback((incoming: SessionRecord, readVersion?: number) => {
    if (!mounted.current) return;
    const item = reconcileSession(incoming, readVersion);
    if (item.skill_ids !== undefined) skillSelections.current.set(item.id, item.skill_ids);
    setSessions((current) => sortSessions(mergeById(current.filter((value) => value.id !== item.id), item.status === statusRef.current ? [item] : [])));
    if (selectedId.current === item.id) {
      sessionRef.current = item;
      setSelectedSession(item);
    }
  }, [reconcileSession]);

  // Naming can finish after the Agent stream, including for an unselected session.
  // Refresh only title fields so these reads cannot roll back runs or Skill choices.
  const pendingTitleIds = sessions.filter(item => item.title_status === 'pending'
    || (item.title_status === 'default' && item.last_message_sequence > 0)).map(item => item.id).sort().join(',');
  useEffect(() => {
    if (!pendingTitleIds) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      await Promise.allSettled(pendingTitleIds.split(',').map(async id => {
        const incoming = await api.getSession(id, controller.signal);
        if (controller.signal.aborted) return;
        const mergeTitle = (item: SessionRecord): SessionRecord => item.id !== id || item.title_status === 'manual'
          ? item : { ...item, title: incoming.title, title_status: incoming.title_status };
        setSessions(items => items.map(mergeTitle));
        if (sessionRef.current?.id === id) {
          sessionRef.current = mergeTitle(sessionRef.current);
          setSelectedSession(sessionRef.current);
        }
      }));
      if (!controller.signal.aborted) timer = setTimeout(() => void poll(), 1500);
    };
    timer = setTimeout(() => void poll(), 1500);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [pendingTitleIds]);

  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    const epoch = ++modelEpoch.current;
    const toolsEpoch = ++toolEpoch.current;
    void Promise.all([api.listModels(controller.signal), api.listTools(controller.signal)])
      .then(([modelList, toolList]) => {
        if (controller.signal.aborted) return;
        if (epoch === modelEpoch.current) setModels(modelList);
        if (toolsEpoch === toolEpoch.current) setTools(toolList);
      }).catch((cause: unknown) => { if (!controller.signal.aborted) setError(describe(cause)); });
    return () => { mounted.current = false; controller.abort(); };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const epoch = ++skillEpoch.current;
    void skillSettingsApi.list(controller.signal).then(items => {
      if (!controller.signal.aborted && epoch === skillEpoch.current) { skillsRef.current = items; skillsReadyRef.current = true; setSkillsReady(true); setSkills(items); }
    }).catch(cause => { if (!controller.signal.aborted && epoch === skillEpoch.current) setError(skillSettingsError(cause)); })
      .finally(() => { if (!controller.signal.aborted && epoch === skillEpoch.current) setSkillsLoading(false); });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const selectionVersions = new Map(sessionVersions.current);
    setSessionsLoading(true);
    setSessionsCursor(null);
    setSessions([]);
    void api.listSessions(sessionStatus, undefined, controller.signal).then((page) => {
      if (controller.signal.aborted) return;
      setSessions((items) => sortSessions(mergeById(page.items.map(item => reconcileSession(item, selectionVersions.get(item.id) ?? 0)), items)));
      setSessionsCursor(page.next_cursor);
      if (!selectedId.current && page.items.length) selectSession(page.items[0].id);
    }).catch((cause: unknown) => { if (!controller.signal.aborted) setError(describe(cause)); })
      .finally(() => { if (!controller.signal.aborted) setSessionsLoading(false); });
    return () => controller.abort();
  }, [sessionStatus, selectSession, reconcileSession]);

  useEffect(() => {
    const epoch = ++sessionEpoch.current;
    const controller = new AbortController();
    setRuns([]); setRunsCursor(null); setSelectedRunId(null);
    setSelectedSession(null); setRun(null); setView(null); setHistory([]);
    setConnection('idle');
    if (!selectedSessionId) { setLoading(false); return () => controller.abort(); }
    setLoading(true);
    const id = selectedSessionId;
    const selectionVersion = sessionVersions.current.get(id) ?? 0;
    void Promise.all([api.getSession(id, controller.signal), api.listRuns(id, undefined, controller.signal)])
      .then(async ([item, page]) => {
        if (controller.signal.aborted || selectedId.current !== id || epoch !== sessionEpoch.current) return;
        updateSession(item, selectionVersion);
        setRuns(page.items); setRunsCursor(page.next_cursor);
        const next = item.active_run_id ?? page.items[0]?.id ?? null;
        selectedRun.current = next;
        setSelectedRunId(next);
        if (!next) {
          const messages = await readHistory(id, undefined, controller.signal);
          if (!controller.signal.aborted && selectedId.current === id && epoch === sessionEpoch.current) setHistory(messages);
        }
      }).catch((cause: unknown) => {
        if (controller.signal.aborted || selectedId.current !== id || epoch !== sessionEpoch.current) return;
        setError(describe(cause));
        if (cause instanceof ApiError && cause.status === 404) {
          rememberSession(null); selectedId.current = null; setSelectedSessionId(null);
        }
      }).finally(() => { if (!controller.signal.aborted && selectedId.current === id && epoch === sessionEpoch.current) setLoading(false); });
    return () => controller.abort();
  }, [selectedSessionId, sessionReload, updateSession]);

  const refreshMetadata = useCallback(async (sessionId: string, runId?: string) => {
    const epoch = sessionEpoch.current;
    const selectionVersion = sessionVersions.current.get(sessionId) ?? 0;
    const [item, page, currentRun] = await Promise.all([
      api.getSession(sessionId), api.listRuns(sessionId), runId ? api.getRun(runId) : Promise.resolve(null),
    ]);
    if (!mounted.current || (selectedId.current === sessionId && epoch !== sessionEpoch.current)) return;
    updateSession(item, selectionVersion);
    if (selectedId.current !== sessionId) return;
    setRuns((old) => mergeById(page.items, old.filter((value) => !page.items.some((fresh) => fresh.id === value.id))));
    if (currentRun && selectedRun.current === currentRun.id) setRun(currentRun);
  }, [updateSession]);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const sessionId = selectedSessionId;
    const runId = selectedRunId;
    if (!sessionId || !runId) return () => controller.abort();
    const current = () => !signal.aborted && selectedId.current === sessionId && selectedRun.current === runId;
    setLoading(true); setHistory([]); setRun(null); setView(null); setConnection('connecting');
    let projection = createRunView(runId);
    const execute = async () => {
      const record = await api.getRun(runId, signal);
      if (record.session_id !== sessionId) throw new ApiError('运行不属于当前会话。', 400, 'invalid_run');
      const past = await readHistory(sessionId, record.context_cutoff_sequence, signal);
      if (!current()) return;
      setRun(record); setHistory(past); setView(projection); setLoading(false);
      let failures = 0;
      let resetCursor = false;
      while (current()) {
        if (!navigator.onLine) {
          setConnection('offline');
          await waitUntilOnline(signal);
          if (!current()) return;
        }
        const transport = new AbortController();
        const abort = () => transport.abort();
        signal.addEventListener('abort', abort, { once: true });
        window.addEventListener('offline', abort, { once: true });
        try {
          setConnection(failures > 0 || projection.lastSequence >= 0 ? 'reconnecting' : 'connecting');
          const outcome = await streamRun(runId, {
            after: projection.lastSequence,
            signal: transport.signal,
            onOpen: () => { if (current()) setConnection('live'); },
            onEvent: (event) => {
              if (!current()) return;
              // Advance the cursor only after successful application. Repeated
              // events may arrive after reconnect and are ignored by projection.
              projection = applyRunEvent(projection, event);
              setView(projection);
            },
          });
          if (!current()) return;
          if (outcome === 'terminal' || outcome === 'consumed') {
            setConnection('complete');
            await refreshMetadata(sessionId, runId);
            return;
          }
        } catch (cause) {
          if (!current()) return;
          if (!navigator.onLine) continue;
          if (cause instanceof ApiError && ([400, 409, 410].includes(cause.status) || cause.code === 'event_sequence_gap')) {
            if (resetCursor || (projection.lastSequence < 0 && cause.code !== 'event_sequence_gap')) {
              throw new ApiError('执行事件无法完整恢复。请重新打开会话；已保存的消息仍可在历史中查看。', cause.status, 'history_unavailable');
            }
            resetCursor = true;
            projection = createRunView(runId);
            setView(projection);
            continue;
          }
          if (cause instanceof ApiError && cause.code === 'invalid_event') throw cause;
          if (cause instanceof ApiError && cause.status > 0 && cause.status < 500 && cause.status !== 429) throw cause;
        } finally {
          signal.removeEventListener('abort', abort);
          window.removeEventListener('offline', abort);
          transport.abort();
        }
        if (!current()) return;
        failures += 1;
        if (failures > MAX_RETRIES) throw new ApiError('连接多次中断。后台运行会继续，请点击重新连接。', 0, 'retries_exhausted');
        setConnection('reconnecting');
        await pause(Math.min(500 * 2 ** (failures - 1), 10000) * (0.8 + Math.random() * 0.4), signal);
      }
    };
    void execute().catch((cause: unknown) => {
      if (!current()) return;
      setError(describe(cause)); setConnection(navigator.onLine ? 'error' : 'offline');
    }).finally(() => { if (current()) setLoading(false); });
    return () => controller.abort();
  }, [selectedSessionId, selectedRunId, reload, refreshMetadata]);

  const createSession = useCallback(async () => {
    if (submissionInFlight.current || uploadSessionInFlight.current) return;
    const epoch = ++sessionEpoch.current;
    try {
      const item = await api.createSession();
      if (!mounted.current) return;
      updateSession(item);
      if (epoch === sessionEpoch.current) { setSessionStatus('active'); selectSession(item.id); }
    } catch (cause) { if (mounted.current) setError(describe(cause)); }
  }, [selectSession, setSessionStatus, updateSession]);

  const ensureUploadSession = useCallback(async (_title: string, skillIds: string[]): Promise<SessionRecord | null> => {
    if (uploadSessionInFlight.current || submissionInFlight.current || pendingRef.current || loading) return null;
    const item = sessionRef.current;
    if (selectedId.current) {
      const latestRun = item?.active_run_id ?? runs[0]?.id;
      return item && item.status === 'active' && !item.active_run_id
        && (!selectedRun.current || !latestRun || selectedRun.current === latestRun) ? item : null;
    }
    uploadSessionInFlight.current = true;
    const epoch = sessionEpoch.current;
    try {
      const created = await api.createSession(undefined, undefined, [...skillIds]);
      if (!mounted.current) return null;
      updateSession(created);
      if (epoch !== sessionEpoch.current || selectedId.current) return null;
      setSessionStatus('active'); selectSession(created.id); updateSession(created);
      return created;
    } catch (cause) {
      if (mounted.current && epoch === sessionEpoch.current) setError(describe(cause));
      return null;
    } finally { uploadSessionInFlight.current = false; }
  }, [loading, runs, selectSession, setSessionStatus, updateSession]);

  const renameSession = useCallback(async (id: string, title: string) => {
    if (!title.trim()) return false;
    const selectionVersion = sessionVersions.current.get(id) ?? 0;
    try {
      updateSession(await api.updateSession(id, { title: title.trim() }), selectionVersion);
      return true;
    } catch (cause) {
      if (mounted.current) setError(describe(cause));
      return false;
    }
  }, [updateSession]);

  const pinSession = useCallback(async (id: string, pinned: boolean) => {
    if (pinRequests.current.has(id)) return false;
    pinRequests.current.add(id); setPinningSessions([...pinRequests.current]);
    try {
      const item = await api.updateSession(id, { pinned });
      if (!mounted.current) return true;
      savedPins.current.set(id, !!item.pinned);
      sessionVersions.current.set(id, (sessionVersions.current.get(id) ?? 0) + 1);
      setSessions(items => {
        const existing = items.find(value => value.id === id);
        const updated = { ...(existing ?? item), pinned: item.pinned };
        return sortSessions(mergeById(items.filter(value => value.id !== id), updated.status === statusRef.current ? [updated] : []));
      });
      if (selectedId.current === id && sessionRef.current?.id === id) {
        const selected = { ...sessionRef.current, pinned: item.pinned };
        sessionRef.current = selected; setSelectedSession(selected);
      }
      return true;
    }
    catch (cause) { if (mounted.current) setError(describe(cause)); return false; }
    finally { pinRequests.current.delete(id); if (mounted.current) setPinningSessions([...pinRequests.current]); }
  }, []);

  const archiveSession = useCallback(async (id: string, archived: boolean) => {
    const selectionVersion = sessionVersions.current.get(id) ?? 0;
    try { updateSession(await api.updateSession(id, { status: archived ? 'archived' : 'active' }), selectionVersion); }
    catch (cause) { if (mounted.current) setError(describe(cause)); }
  }, [updateSession]);

  // Only change selection fields: a slow settings response must not overwrite
  // newer run metadata or apply a previous session's selection to another one.
  const updateSkillSelection = useCallback((id: string, ids: string[]) => {
    if (!mounted.current) return;
    const previous = skillSelections.current.get(id) ?? (sessionRef.current?.id === id ? sessionRef.current.skill_ids : undefined);
    if (!previous || previous.length !== ids.length || previous.some((value, index) => value !== ids[index])) {
      sessionVersions.current.set(id, (sessionVersions.current.get(id) ?? 0) + 1);
    }
    skillSelections.current.set(id, [...ids]);
    setSessions(items => items.map(item => item.id === id ? { ...item, skill_ids: ids } : item));
    if (selectedId.current === id && sessionRef.current?.id === id) {
      const item = { ...sessionRef.current, skill_ids: ids }; sessionRef.current = item; setSelectedSession(item);
    }
  }, []);
  const setSessionSkills = useCallback(async (ids: string[]): Promise<boolean> => {
    const id = selectedId.current;
    if (!id || !sessionRef.current || skillSaves.current.has(id) || !skillsReadyRef.current) return false;
    if (new Set(ids).size > 8) { setError('每个会话最多选择 8 个 Skill。'); return false; }
    const selected = [...new Set(ids)].filter(skillId => skillsRef.current.some(item => item.id === skillId && item.enabled));
    const version = (sessionVersions.current.get(id) ?? 0) + 1;
    sessionVersions.current.set(id, version); skillSaves.current.add(id);
    setSavingSkillSessions([...skillSaves.current]);
    try {
      const item = await api.updateSession(id, { skill_ids: selected });
      if (!mounted.current) return true;
      const changedDuringSave = sessionVersions.current.get(id) !== version;
      // There is only one PATCH in flight per session. Catalog cleanup can
      // advance the read version, but must not discard this confirmed choice.
      updateSkillSelection(id, (item.skill_ids ?? []).filter(skillId => skillsRef.current.some(skill => skill.id === skillId && skill.enabled)));
      if (changedDuringSave) {
        const readVersion = sessionVersions.current.get(id) ?? 0;
        try {
          const latest = await api.getSession(id);
          if (mounted.current) updateSkillSelection(id, reconcileSession(latest, readVersion).skill_ids ?? []);
        } catch { if (mounted.current && selectedId.current === id) setError('Skill 选择已保存，但最新会话状态同步失败。请重新加载后确认。'); }
      }
      return true;
    } catch (cause) { if (mounted.current && selectedId.current === id) setError(skillSettingsError(cause)); return false; }
    finally { skillSaves.current.delete(id); if (mounted.current) setSavingSkillSessions([...skillSaves.current]); }
  }, [updateSkillSelection, reconcileSession]);

  const loadMoreSessions = useCallback(async () => {
    if (!sessionsCursor || moreSessionsInFlight.current) return;
    moreSessionsInFlight.current = true;
    const status = statusRef.current;
    const selectionVersions = new Map(sessionVersions.current);
    try {
      const page = await api.listSessions(status, sessionsCursor);
      if (mounted.current && statusRef.current === status) {
        setSessions((items) => sortSessions(mergeById(page.items.map(item => reconcileSession(item, selectionVersions.get(item.id) ?? 0)), items))); setSessionsCursor(page.next_cursor);
      }
    } catch (cause) { if (mounted.current) setError(describe(cause)); }
    finally { moreSessionsInFlight.current = false; }
  }, [sessionsCursor, reconcileSession]);

  const loadMoreRuns = useCallback(async () => {
    const id = selectedId.current;
    if (!id || !runsCursor || moreRunsInFlight.current) return;
    moreRunsInFlight.current = true;
    try {
      const page = await api.listRuns(id, runsCursor);
      if (mounted.current && selectedId.current === id) {
        setRuns((items) => mergeById(items, page.items)); setRunsCursor(page.next_cursor);
      }
    } catch (cause) { if (mounted.current && selectedId.current === id) setError(describe(cause)); }
    finally { moreRunsInFlight.current = false; }
  }, [runsCursor]);

  const commitSubmission = useCallback(async (submission: Submission): Promise<boolean> => {
    pendingRef.current = submission;
    setPending(submission);
    try {
      // A POST is deliberately not aborted by navigation: an abort cannot prove
      // the server did not commit. All uncertain retries reuse this exact body/key.
      const created = await api.createRun(submission.sessionId, submission.body, submission.key);
      pendingRef.current = null;
      if (!mounted.current) return true;
      setPending(null);
      if (selectedId.current === submission.sessionId) {
        sessionEpoch.current += 1;
        setRuns((items) => mergeById([created], items));
        setRun(created);
        selectedRun.current = created.id;
        setSelectedRunId(created.id);
        // Supersede any session read started before this POST committed (most
        // notably the initial read when a prompt lazily creates its session).
        setSessionReload((value) => value + 1);
        const previous = sessionRef.current;
        if (previous) updateSession({ ...previous, active_run_id: ['queued', 'running', 'cancelling'].includes(created.status) ? created.id : null, last_message_sequence: created.context_cutoff_sequence });
      }
      void refreshMetadata(submission.sessionId, created.id).catch(() => { /* SSE completion refreshes again. */ });
      return true;
    } catch (cause) {
      const uncertain = !(cause instanceof ApiError) || cause.status === 0 || cause.status >= 500 || cause.code === 'invalid_response';
      if (!uncertain) { pendingRef.current = null; if (mounted.current) setPending(null); }
      if (mounted.current) {
        setError(uncertain ? '发送结果尚未确认。请使用“重试发送”，系统会复用同一次请求，避免重复消息。' : describe(cause));
        if (!uncertain && cause instanceof ApiError && cause.status === 409 && selectedId.current === submission.sessionId) setSessionReload((value) => value + 1);
      }
      return false;
    }
  }, [refreshMetadata, updateSession]);

  const send = useCallback(async (text: string, options: SendOptions): Promise<boolean> => {
    if (!text.trim() || !options.model || submissionInFlight.current || uploadSessionInFlight.current || pendingRef.current || loading) return false;
    let item = sessionRef.current;
    if (selectedId.current && !item) return false;
    if (item && (item.status === 'archived' || item.active_run_id)) return false;
    submissionInFlight.current = true;
    setSending(true); setError(null);
    try {
      if (!item) {
        const epoch = sessionEpoch.current;
        item = options.skills === undefined ? await api.createSession()
          : await api.createSession(undefined, undefined, [...options.skills]);
        if (!mounted.current) return false;
        if (epoch === sessionEpoch.current && !selectedId.current) {
          setSessionStatus('active'); selectSession(item.id);
        }
        updateSession(item);
      }
      const body: CreateRun = {
        ...(options.revision_of ? { revision_of: options.revision_of } : {}),
        input: { role: 'user', content: [{ type: 'text', text: text.trim() }] },
        expected_last_message_sequence: item.last_message_sequence,
        model: options.model, tools: [...options.tools],
        ...(options.skills === undefined ? {} : { skills: [...options.skills] }),
        ...(options.attachments?.length ? { attachments: [...options.attachments] } : {}),
        ...(options.budget && { budget: options.budget }),
        ...(options.max_steps === undefined ? {} : { max_steps: options.max_steps }),
      };
      setSubmissionSessionId(item.id);
      return await commitSubmission({ sessionId: item.id, text, body, key: crypto.randomUUID() });
    } catch (cause) { if (mounted.current) setError(describe(cause)); return false; }
    finally { submissionInFlight.current = false; if (mounted.current) setSending(false); }
  }, [commitSubmission, loading, selectSession, setSessionStatus, updateSession]);

  const retrySubmission = useCallback(async (): Promise<boolean> => {
    const submission = pendingRef.current;
    if (!submission || submissionInFlight.current) return false;
    submissionInFlight.current = true;
    setSending(true); setError(null);
    try { return await commitSubmission(submission); }
    finally { submissionInFlight.current = false; if (mounted.current) setSending(false); }
  }, [commitSubmission]);

  const stop = useCallback(async () => {
    const item = sessionRef.current;
    if (!item?.active_run_id || stopInFlight.current) return;
    stopInFlight.current = true; setStopping(true); setError(null);
    try {
      const stopped = await api.cancelRun(item.active_run_id);
      if (!mounted.current) return;
      if (selectedId.current === item.id && selectedRun.current === stopped.id) setRun(stopped);
      await refreshMetadata(item.id, stopped.id);
    } catch (cause) { if (mounted.current) setError(describe(cause)); }
    finally { stopInFlight.current = false; if (mounted.current) setStopping(false); }
  }, [refreshMetadata]);

  const reconnect = useCallback(() => {
    setError(null);
    if (selectedRun.current) setReload((value) => value + 1);
    else setSessionReload((value) => value + 1);
  }, []);
  const reloadModels = useCallback(async () => {
    const epoch = ++modelEpoch.current;
    try {
      const items = await api.listModels();
      if (mounted.current && epoch === modelEpoch.current) setModels(items);
    } catch (cause) {
      if (mounted.current && epoch === modelEpoch.current) setError(describe(cause));
    }
  }, []);
  const reloadTools = useCallback(async () => {
    const epoch = ++toolEpoch.current;
    try {
      const items = await api.listTools();
      if (mounted.current && epoch === toolEpoch.current) setTools(items);
    } catch (cause) {
      if (mounted.current && epoch === toolEpoch.current) setError(describe(cause));
      throw cause;
    }
  }, []);
  const reloadSkills = useCallback(async () => {
    const epoch = ++skillEpoch.current;
    const id = selectedId.current;
    const version = id ? sessionVersions.current.get(id) ?? 0 : 0;
    const savePending = id ? skillSaves.current.has(id) : false;
    setSkillsLoading(true);
    try {
      const items = await skillSettingsApi.list();
      if (!mounted.current || epoch !== skillEpoch.current) return;
      skillsRef.current = items; skillsReadyRef.current = true; setSkillsReady(true); setSkills(items);
      const available = new Set(items.filter(item => item.enabled).map(item => item.id));
      setSessions(current => current.map(item => ({ ...item, skill_ids: (item.skill_ids ?? []).filter(skillId => available.has(skillId)) })));
      if (sessionRef.current) updateSkillSelection(sessionRef.current.id, (sessionRef.current.skill_ids ?? []).filter(skillId => available.has(skillId)));
      if (id) {
        const item = await api.getSession(id);
        if (mounted.current && epoch === skillEpoch.current && selectedId.current === id && !savePending && !skillSaves.current.has(id)
          && (sessionVersions.current.get(id) ?? 0) === version) updateSkillSelection(id, (item.skill_ids ?? []).filter(skillId => available.has(skillId)));
      }
    } catch (cause) {
      if (mounted.current && epoch === skillEpoch.current) setError(skillSettingsError(cause));
      throw cause;
    } finally { if (mounted.current && epoch === skillEpoch.current) setSkillsLoading(false); }
  }, [updateSkillSelection]);
  const refresh = useCallback(async () => {
    setError(null);
    const epoch = ++modelEpoch.current;
    const status = statusRef.current;
    const toolsEpoch = ++toolEpoch.current;
    const selectionVersions = new Map(sessionVersions.current);
    const results = await Promise.allSettled([api.listModels(), api.listTools(), api.listSessions(status), reloadSkills()]);
    if (!mounted.current) return;
    const [modelResult, toolResult, sessionResult] = results;
    if (modelResult.status === 'fulfilled' && epoch === modelEpoch.current) setModels(modelResult.value);
    if (toolResult.status === 'fulfilled' && toolsEpoch === toolEpoch.current) setTools(toolResult.value);
    if (sessionResult.status === 'fulfilled' && statusRef.current === status) {
      setSessions(sortSessions(sessionResult.value.items.map(item => reconcileSession(item, selectionVersions.get(item.id) ?? 0)))); setSessionsCursor(sessionResult.value.next_cursor);
      if (!selectedId.current && sessionResult.value.items.length) selectSession(sessionResult.value.items[0].id);
    }
    const failed = results.find((result) => result.status === 'rejected');
    if (failed?.status === 'rejected') setError(describe(failed.reason));
    setSessionReload((value) => value + 1);
    setReload((value) => value + 1);
  }, [selectSession, reloadSkills, reconcileSession]);
  const clearError = useCallback(() => setError(null), []);
  const messages = useMemo(() => mergeById(history, Object.values(view?.messages ?? {})).sort((a, b) => a.sequence - b.sequence), [history, view]);
  const currentRunId = selectedSession?.active_run_id ?? runs[0]?.id;

  return {
    sessions, sessionStatus, setSessionStatus, sessionsLoading, sessionsHasMore: sessionsCursor !== null, loadMoreSessions,
    selectedSessionId, selectedSession, selectSession, createSession, ensureUploadSession, renameSession, archiveSession, pinSession, pinningSessions,
    loading, models, tools, skills, skillsLoading, skillsReady, reloadSkills, setSessionSkills, savingSkills: !!selectedSessionId && savingSkillSessions.includes(selectedSessionId), messages, runs, runsHasMore: runsCursor !== null, loadMoreRuns, refresh, reloadModels, reloadTools,
    selectedRunId, selectRun, run, view, connection, error, clearError, sending, stopping, send, stop, reconnect,
    pendingSubmission: pending ? { sessionId: pending.sessionId, text: pending.text, ...(pending.body.revision_of ? { revision_of: pending.body.revision_of } : {}), ...(pending.body.attachments?.length ? { attachments: pending.body.attachments } : {}) } : null,
    retrySubmission, submissionSessionId, isHistoricalRun: !!selectedRunId && !!currentRunId && selectedRunId !== currentRunId,
  };
}
