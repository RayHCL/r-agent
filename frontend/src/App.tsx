import { useEffect, useRef, useState, type FormEvent } from 'react';
import { Archive, ArchiveRestore, ArrowRight, ArrowUp, BookOpen, Check, ChevronDown, CircleAlert, Code2, Command, Download, FolderOpen, GitBranch, LoaderCircle, Menu, MessageSquare, MoreHorizontal, Paperclip, Pencil, Pin, PinOff, Plus, RefreshCw, Search, Settings2, Sparkles, Square, WandSparkles, WifiOff, Wrench, X } from 'lucide-react';
import { useAgentWorkspace } from './hooks/useAgentWorkspace';
import { MAX_ATTACHMENT_BYTES, MAX_ATTACHMENTS, useAttachments } from './hooks/useAttachments';
import { useSessionFiles } from './hooks/useSessionFiles';
import { useContextUsage } from './hooks/useContextUsage';
import { ContextUsage } from './components/ContextUsage';
import { SessionFilesDialog } from './components/SessionFilesDialog';
import { PendingAttachments } from './components/AttachmentChips';
import { MessageFeed, messageText } from './components/MessageFeed';
import { ExecutionPanel, statusLabels } from './components/ExecutionPanel';
import { BudgetSettings, budgetOptions, restoreBudget, type BudgetDraft } from './components/BudgetSettings';
import { Dialog } from './components/Dialog';
import { ModelSettings } from './components/ModelSettings';
import { ModelSelector } from './components/ModelSelector';
import { MCPSettings } from './components/MCPSettings';
import { SkillSettings } from './components/SkillSettings';
import { PromptSettings } from './components/PromptSettings';
import { ToolApprovals } from './components/ToolApprovals';
import { Diagnostics } from './components/Diagnostics';
import { useSessionSearch } from './hooks/useSessionSearch';
import { SessionExportDialog } from './components/SessionExportDialog';
import './session-library.css';
import { useDrafts } from './hooks/useDrafts';
import type { MessageRecord, SessionRecord } from './lib/types';

interface Preferences { budget: BudgetDraft; model: string; tools: string[]; stepMode: 'default' | 'unlimited' | 'custom'; maxSteps: string }
function preferences(): Preferences {
  const fallback: Preferences = { budget: {}, model: '', tools: ['echo'], stepMode: 'default', maxSteps: '8' };
  try {
    const saved = JSON.parse(localStorage.getItem('r-agent.preferences') || 'null');
    if (!saved) return fallback;
    return { budget: restoreBudget(saved.budget), model: typeof saved.model === 'string' ? saved.model : '', tools: Array.isArray(saved.tools) ? saved.tools.filter((x: unknown) => typeof x === 'string') : ['echo'], stepMode: ['default', 'unlimited', 'custom'].includes(saved.stepMode) ? saved.stepMode : 'default', maxSteps: typeof saved.maxSteps === 'string' ? saved.maxSteps : '8' };
  } catch { return fallback; }
}

export default function App() {
  const workspace = useAgentWorkspace();
  const [prefs, setPrefs] = useState(preferences);
  const { drafts, setDrafts, saveError: draftSaveError } = useDrafts();
  const [diagnosticsOpen, setDiagnosticsOpen] = useState(false);
  const [revision, setRevision] = useState<{ message: MessageRecord; edit: boolean; text: string } | null>(null);
  useEffect(() => { setRevision(null); }, [workspace.selectedSessionId]);
  const [search, setSearch] = useState('');
  const searchResults = useSessionSearch(search, workspace.sessionStatus);
  const searching = !!search.trim();
  const [exportSession, setExportSession] = useState<SessionRecord | null>(null);
  const [searchTarget, setSearchTarget] = useState<{ sessionId: string; id: string; token: number } | null>(null);
  const [mobileNav, setMobileNav] = useState(false);
  const [showPanel, setShowPanel] = useState(false);
  const [filesSession, setFilesSession] = useState<string | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [modelSettingsOpen, setModelSettingsOpen] = useState(false);
  const [mcpSettingsOpen, setMCPSettingsOpen] = useState(false);
  const [skillSettingsOpen, setSkillSettingsOpen] = useState(false);
  const [promptSettingsOpen, setPromptSettingsOpen] = useState(false);
  const [promptSettingsRevision, setPromptSettingsRevision] = useState(0);
  const [newSessionSkills, setNewSessionSkills] = useState<string[]>([]);
  const [rename, setRename] = useState<SessionRecord | null>(null);
  const [renameText, setRenameText] = useState('');
  const [renaming, setRenaming] = useState(false);
  const [preparingUpload, setPreparingUpload] = useState(false);
  const preparingUploadRef = useRef(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const attachments = useAttachments(workspace.selectedSessionId);
  const files = useSessionFiles(workspace.selectedSessionId, attachments.items.map(item => `${item.key}:${item.status}`).join(','));
  const availableFileIds = files.data && !files.loading ? new Set(files.data.items.filter(file => !files.data!.deleting_ids.includes(file.id) && !files.data!.uploading_ids?.includes(file.id)).map(file => file.id)) : undefined;
  useEffect(() => { setFilesSession(null); }, [workspace.selectedSessionId]);
  const [localError, setLocalError] = useState<string | null>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const firstSubmission = useRef<{ text: string; target: string | null; accepted: boolean } | null>(null);
  const draftKey = workspace.selectedSessionId || 'new';
  const draft = drafts[draftKey] || '';
  const setDraft = (value: string) => setDrafts(previous => ({ ...previous, [draftKey]: value }));
  const usableModels = workspace.models.filter(model => model.available && model.supports_streaming);
  const chosenModel = usableModels.find(model => model.id === prefs.model) || usableModels[0];
  const chosenTools = chosenModel?.supports_tools ? prefs.tools.filter(name => workspace.tools.some(tool => tool.name === name)) : [];
  const enabledSkills = workspace.skills.filter(skill => skill.enabled);
  const chosenSkills = (workspace.selectedSessionId ? workspace.selectedSession?.skill_ids ?? [] : newSessionSkills).filter(id => enabledSkills.some(skill => skill.id === id));
  const skillsRequireTools = chosenSkills.length > 0 && !!chosenModel && !chosenModel.supports_tools;
  const active = Boolean(workspace.selectedSession?.active_run_id);
  const newSessionDisabled = workspace.sending || preparingUpload;
  const contextRevision = JSON.stringify([
    workspace.messages.filter(message => message.context_eligible).map(message => message.id),
    workspace.selectedSession?.active_run_id, chosenSkills, chosenModel,
    workspace.tools, files.data?.items.map(file => file.id), files.data?.deleting_ids, files.data?.uploading_ids,
    workspace.selectedSession?.system_prompt, promptSettingsRevision,
  ]);
  const contextUsage = useContextUsage(workspace.selectedSessionId, chosenModel?.id, chosenTools, active, contextRevision);
  const archived = workspace.selectedSession?.status === 'archived';
  const budget = budgetOptions(prefs.budget);
  const invalidSteps = prefs.stepMode === 'custom' && (!/^[1-9]\d*$/.test(prefs.maxSteps) || !Number.isSafeInteger(Number(prefs.maxSteps)));
  const runLimits = {
    ...budget,
    ...(prefs.stepMode === 'unlimited' && { max_steps: null }),
    ...(prefs.stepMode === 'custom' && { max_steps: Number(prefs.maxSteps) }),
  };
  const attachmentIds = attachments.items.flatMap(item => item.file ? [item.file.id] : []);
  const attachmentsRequireTools = attachments.items.length > 0 && !!chosenModel && !chosenModel.supports_tools;
  const uploadDisabled = !!files.deleting || preparingUpload || workspace.sending || workspace.loading || workspace.savingSkills || !workspace.skillsReady || workspace.skillsLoading || active || !!archived || workspace.isHistoricalRun || !!workspace.pendingSubmission;
  const canSend = !files.deleting && !files.data?.deleting_ids.length && !files.data?.uploading_ids?.length && Boolean(draft.trim() || attachmentIds.length) && !preparingUpload && !attachments.uploading && !attachments.failed && !attachmentsRequireTools && !!chosenModel && !workspace.sending && !workspace.loading && workspace.skillsReady && !workspace.skillsLoading && !workspace.savingSkills && !active && !archived && !workspace.isHistoricalRun && !workspace.pendingSubmission && !!budget && !invalidSteps && !skillsRequireTools;
  const fileDisabledReason = active ? 'Agent 运行期间暂不能删除文件。' : archived ? '会话已归档，恢复后可删除文件。' : workspace.sending || workspace.pendingSubmission || workspace.loading || preparingUpload || attachments.uploading ? '请等待当前操作完成后删除。' : null;
  const problem = localError || workspace.error;
  const sessions = searching ? searchResults.items.map(hit => hit.session) : workspace.sessions;
  const sessionsLoading = searching ? searchResults.loading : workspace.sessionsLoading;
  const sessionsHasMore = searching ? searchResults.hasMore : workspace.sessionsHasMore;
  const connectionLabels = { idle: '准备就绪', connecting: '正在连接', live: '实时连接', reconnecting: '正在重连', offline: '网络已断开', error: '连接异常', complete: '记录已同步' };

  useEffect(() => {
    const first = firstSubmission.current;
    const target = workspace.submissionSessionId;
    if (!first || first.target || !target) return;
    first.target = target;
    setDrafts(previous => {
      const text = previous.new || '';
      const remaining = first.accepted && text === first.text ? '' : text;
      return { ...previous, new: '', [target]: previous[target] || remaining };
    });
  }, [workspace.submissionSessionId]);
  useEffect(() => { try { localStorage.setItem('r-agent.preferences', JSON.stringify(prefs)); } catch { /* Storage can be unavailable. */ } }, [prefs]);
  useEffect(() => { const input = composer.current; if (input) { input.style.height = 'auto'; input.style.height = `${Math.min(input.scrollHeight, 176)}px`; } }, [draft]);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') { event.preventDefault(); if (!newSessionDisabled) void workspace.createSession(); }
      if (event.key === 'Escape') setMobileNav(false);
    };
    window.addEventListener('keydown', onKey); return () => window.removeEventListener('keydown', onKey);
  }, [workspace.createSession, newSessionDisabled]);

  async function submit(event?: FormEvent) {
    event?.preventDefault();
    if (!canSend || !chosenModel) return;
    const originalDraft = draft;
    const text = draft.trim() ? draft : '请查看上传的文件';
    const key = draftKey;
    const sentFiles = [...attachmentIds];
    const first = key === 'new' ? { text, target: null as string | null, accepted: false } : null;
    if (first) firstSubmission.current = first;
    const options = { model: chosenModel.id, tools: chosenTools, skills: chosenSkills, ...(sentFiles.length ? { attachments: sentFiles } : {}), ...runLimits };
    if (await workspace.send(text, options)) {
      if (first) first.accepted = true;
      const target = first?.target || key;
      setDrafts(previous => ({ ...previous, [target]: previous[target] === originalDraft ? '' : previous[target] }));
      if (target !== 'new') attachments.clearSent(target, sentFiles);
    }
  }
  async function retrySend() {
    const pending = workspace.pendingSubmission;
    if (await workspace.retrySubmission()) {
      if (pending?.revision_of) { setRevision(null); return; }
      if (pending?.attachments) attachments.clearSent(pending.sessionId, pending.attachments);
      setDrafts(previous => {
        const next = { ...previous };
        if (pending && next[pending.sessionId] === pending.text) next[pending.sessionId] = '';
        if (pending && next.new === pending.text) next.new = '';
        return next;
      });
    }
  }
  async function submitRevision() {
    if (!revision || !chosenModel || active || archived || workspace.sending || workspace.pendingSubmission || invalidSteps || !budget) return;
    const saved = revision;
    const ids = saved.message.attachments?.filter(file => !availableFileIds || availableFileIds.has(file.id)).map(file => file.id) ?? [];
    if (await workspace.send(saved.text, {
      model: chosenModel.id, tools: chosenTools, skills: chosenSkills, attachments: ids,
      revision_of: saved.message.run_id,
      ...runLimits,
    })) setRevision(null);
  }
  async function uploadFiles(files: File[]) {
    if (!files.length || uploadDisabled || preparingUploadRef.current) return;
    if (files.length + attachments.items.length > MAX_ATTACHMENTS) { setLocalError('每条消息最多添加 8 个文件，请先移除部分附件。'); return; }
    if (files.some(file => file.size > MAX_ATTACHMENT_BYTES)) { setLocalError('单个文件不能超过 10 MiB，请选择较小的文件。'); return; }
    preparingUploadRef.current = true; setPreparingUpload(true); setLocalError(null);
    const sourceKey = draftKey;
    try {
      const item = await workspace.ensureUploadSession(draft || files[0].name, chosenSkills);
      if (!item) return;
      if (sourceKey === 'new') {
        // Include edits made while session creation was pending.
        setDrafts(previous => ({ ...previous, new: '', [item.id]: previous[item.id] || previous.new || '' }));
      }
      const error = attachments.add(item.id, files);
      if (error) setLocalError(error);
    } finally { preparingUploadRef.current = false; setPreparingUpload(false); }
  }
  function inspect(runId: string) { workspace.selectRun(runId); setShowPanel(true); }
  function chooseSession(id: string) { workspace.selectSession(id); setMobileNav(false); setLocalError(null); }
  async function saveName(event: FormEvent) {
    event.preventDefault(); if (!rename || !renameText.trim()) return;
    setRenaming(true);
    try { if (await workspace.renameSession(rename.id, renameText.trim())) { setRename(null); searchResults.reload(); } }
    catch { setLocalError('会话名称保存失败，请重试。'); }
    finally { setRenaming(false); }
  }
  function openSkillSettings() { setSettingsOpen(false); setMobileNav(false); setSkillSettingsOpen(true); }
  function openPromptSettings() { setSettingsOpen(false); setMobileNav(false); setPromptSettingsOpen(true); }
  function selectSkills(ids: string[]) {
    if (workspace.selectedSessionId) void workspace.setSessionSkills(ids);
    else setNewSessionSkills(ids);
  }
  function openMCPSettings() { setSettingsOpen(false); setMobileNav(false); setMCPSettingsOpen(true); }
  function openModelSettings() { setSettingsOpen(false); setMobileNav(false); setModelSettingsOpen(true); }
  async function modelsSaved(id?: string) {
    if (id) setPrefs(previous => ({ ...previous, model: id }));
    await workspace.reloadModels();
  }
  function prompt(text: string) { setDraft(text); composer.current?.focus(); }

  return <div className={`workspace ${showPanel ? 'with-panel' : ''} ${!workspace.messages.length && !workspace.loading ? 'workspace-empty' : ''}`}>
    {mobileNav && <button className="nav-backdrop" aria-label="关闭会话侧栏" onClick={() => setMobileNav(false)} />}
    <aside className={`sidebar ${mobileNav ? 'is-open' : ''}`} aria-label="会话侧栏">
      <a href="/" className="brand" onClick={event => { event.preventDefault(); setMobileNav(false); }} aria-label="R-Agent 工作台"><span className="brand-mark">r<span>·</span></span><span>R-Agent</span><span className="brand-label">工作台</span></a>
      <button className="new-chat" onClick={() => { void workspace.createSession(); setMobileNav(false); }} disabled={newSessionDisabled}><Plus size={17} />新建会话<kbd>⌘ K</kbd></button>
      <div className="search-field"><Search size={15} /><input aria-label="搜索会话" placeholder="搜索标题和消息…" maxLength={200} value={search} onChange={event => setSearch(event.target.value)} />{search && <button aria-label="清除搜索" className="icon-button" onClick={() => setSearch('')}><X size={13} /></button>}</div>
      <div className="session-tabs" role="group" aria-label="会话分类"><button className={workspace.sessionStatus === 'active' ? 'selected' : ''} aria-pressed={workspace.sessionStatus === 'active'} onClick={() => workspace.setSessionStatus('active')}><MessageSquare size={14} />会话</button><button className={workspace.sessionStatus === 'archived' ? 'selected' : ''} aria-pressed={workspace.sessionStatus === 'archived'} onClick={() => workspace.setSessionStatus('archived')}><Archive size={14} />已归档</button></div>
      <div className="session-list" role="region" aria-label="会话列表" tabIndex={0}>
        <p className="sidebar-section-label">{searching ? '搜索结果' : workspace.sessionStatus === 'archived' ? '归档记录' : '最近会话'}<span>{sessions.length}{sessionsHasMore ? '+' : ''}</span></p>
        {sessionsLoading && !sessions.length && <div className="sidebar-loading"><LoaderCircle className="spin" size={15} />{searching ? '正在搜索全部会话' : '正在加载会话'}</div>}
        {!sessionsLoading && !searchResults.error && !sessions.length && <p className="sidebar-empty">{searching ? '没有找到匹配的会话' : workspace.sessionStatus === 'archived' ? '归档的会话会显示在这里' : '还没有会话\n从一个想法开始吧'}</p>}
        {searching && searchResults.error && <div className="sidebar-search-error" role="alert"><p>{searchResults.error}</p><button onClick={searchResults.hasMore ? () => void searchResults.loadMore() : searchResults.reload}>重试搜索</button></div>}
        {sessions.map(item => <div key={item.id} className={`session-row ${workspace.selectedSessionId === item.id ? 'is-selected' : ''}`}>
          <button className="session-select" title={item.title} onClick={() => { chooseSession(item.id); const hit = searchResults.items.find(hit => hit.session.id === item.id); setSearchTarget(searching && hit?.message_id ? { sessionId: item.id, id: hit.message_id, token: Date.now() } : null); }} aria-current={workspace.selectedSessionId === item.id ? 'page' : undefined}>{item.pinned ? <Pin size={15} className="session-pin" role="img" aria-label="已置顶" /> : <MessageSquare size={15} />}<span className="session-label"><span>{item.title}</span>{searching && searchResults.items.find(hit => hit.session.id === item.id)?.message_id && <small className="session-search-snippet">{searchResults.items.find(hit => hit.session.id === item.id)?.snippet}</small>}</span>{item.active_run_id && <span className="session-active-dot" aria-label="运行中" />}</button>
          <details className="session-menu"><summary aria-label={`${item.title}的更多操作`}><MoreHorizontal size={16} /></summary><div className="session-menu-popup"><button disabled={workspace.pinningSessions.includes(item.id)} onClick={event => { event.currentTarget.closest('details')?.removeAttribute('open'); void workspace.pinSession(item.id, !item.pinned).then(() => searchResults.reload()); }}>{item.pinned ? <PinOff size={13} /> : <Pin size={13} />}{item.pinned ? '取消置顶' : '置顶会话'}</button><button onClick={event => { event.currentTarget.closest('details')?.removeAttribute('open'); setRename(item); setRenameText(item.title); }}><Pencil size={13} />重命名</button><button disabled={Boolean(item.active_run_id)} title={item.active_run_id ? '运行结束后可归档' : ''} onClick={event => { event.currentTarget.closest('details')?.removeAttribute('open'); void workspace.archiveSession(item.id, item.status !== 'archived').then(() => searchResults.reload()); }}>{item.status === 'archived' ? <ArchiveRestore size={13} /> : <Archive size={13} />}{item.status === 'archived' ? '恢复会话' : '归档会话'}</button><button onClick={event => { event.currentTarget.closest('details')?.removeAttribute('open'); setExportSession(item); }}><Download size={13} />导出会话</button></div></details>
        </div>)}
        {sessionsHasMore && <button className="load-more" onClick={() => void (searching ? searchResults.loadMore() : workspace.loadMoreSessions())} disabled={sessionsLoading}>{sessionsLoading ? '正在加载…' : '加载更多会话'}</button>}
      </div>
      <div className="sidebar-bottom">
        <nav aria-label="工作台管理">
          <button className="model-settings-entry" onClick={openPromptSettings}><Pencil size={17} /><span>提示词设置</span><ArrowRight size={14} /></button>
          <button className="model-settings-entry" onClick={() => { setDiagnosticsOpen(true); setMobileNav(false); }}><CircleAlert size={17} /><span>服务诊断</span><ArrowRight size={14} /></button>
          <button className="model-settings-entry" onClick={openModelSettings}><Settings2 size={17} /><span>模型配置</span><ArrowRight size={14} /></button>
          <button className="model-settings-entry" onClick={openSkillSettings}><BookOpen size={17} /><span>Skill 管理</span><ArrowRight size={14} /></button>
          <button className="model-settings-entry" onClick={openMCPSettings}><Wrench size={17} /><span>MCP 管理</span><ArrowRight size={14} /></button>
        </nav>
        <button className="profile-button" onClick={() => setSettingsOpen(true)}><span className="profile-avatar">R</span><span><strong>我的工作空间</strong><small><span className="tiny-dot" />本地工作台</small></span><Settings2 size={16} /></button>
      </div>
    </aside>

    <main className="main-panel">
      <header className="topbar"><div className="topbar-title"><button className="icon-button mobile-menu" aria-label="打开会话侧栏" onClick={() => setMobileNav(true)}><Menu size={20} /></button><span className="topbar-icon"><MessageSquare size={16} /></span><h1>{workspace.selectedSession?.title || '新的对话'}</h1>{archived && <span className="archived-label">已归档</span>}</div><div className="topbar-actions"><button className="icon-button" aria-label="导出当前会话" title="导出会话" disabled={!workspace.selectedSession} onClick={() => setExportSession(workspace.selectedSession)}><Download size={17} /></button><button className="session-files-entry" aria-label="会话文件" title="会话文件" disabled={!workspace.selectedSessionId} onClick={() => { setFilesSession(workspace.selectedSessionId); void files.refresh(); }}><FolderOpen size={17} /><span>会话文件</span>{!!files.data?.items.length && <small>{files.data.items.length}</small>}</button><span className={`connection connection-${workspace.connection}`} role="status"><span />{connectionLabels[workspace.connection]}</span><button className={`icon-button ${showPanel ? 'pressed' : ''}`} aria-label={showPanel ? '隐藏执行详情' : '显示执行详情'} aria-pressed={showPanel} onClick={() => setShowPanel(!showPanel)}><GitBranch size={18} /></button><button className="icon-button" aria-label="打开运行设置" onClick={() => setSettingsOpen(true)}><Settings2 size={18} /></button></div></header>
      {problem && <div className="error-banner" role="alert"><CircleAlert size={16} /><span>{problem}</span><button onClick={() => { setLocalError(null); void workspace.refresh(); }}>重新连接</button><button className="icon-button" aria-label="关闭提示" onClick={() => { setLocalError(null); workspace.clearError(); }}><X size={14} /></button></div>}
      {['offline', 'reconnecting', 'error'].includes(workspace.connection) && workspace.run && <div className="reconnect-banner"><WifiOff size={15} /><span>{workspace.connection === 'reconnecting' ? '连接中断，正在从上次位置恢复。任务会继续执行。' : '暂时无法接收更新。已保存的内容会保留。'}</span><button onClick={workspace.reconnect}>立即重连</button></div>}
      {workspace.isHistoricalRun && <div className="history-banner"><BookOpen size={14} />正在查看历史运行<button onClick={() => { const id = workspace.selectedSession?.active_run_id || workspace.runs[0]?.id; if (id) workspace.selectRun(id); }}>返回最新对话<ArrowRight size={13} /></button></div>}
      {workspace.loading && !workspace.messages.length ? <div className="conversation-loading"><LoaderCircle className="spin" size={22} /><p>正在恢复会话与执行记录…</p></div> : workspace.messages.length ? <MessageFeed searchTarget={searchTarget?.sessionId === workspace.selectedSessionId ? searchTarget : undefined} availableFileIds={availableFileIds} messages={workspace.messages} sessionId={workspace.selectedSessionId} running={active && !workspace.isHistoricalRun} activeRunId={workspace.selectedSession?.active_run_id} runs={workspace.runs} currentRun={workspace.run} view={workspace.view} onInspect={inspect} onRevise={!active && !archived && !workspace.sending && !workspace.pendingSubmission && !workspace.loading ? (message, edit) => { workspace.clearError(); setRevision({ message, edit, text: messageText(message) }); } : undefined} /> : <div className="welcome">
        <div className="welcome-content">
          <h2>有什么可以帮你？</h2>
          <p className="welcome-description">提问、梳理思路，或上传文件一起处理。</p>
          <div className="prompt-grid">
            <button onClick={() => prompt('帮我梳理一个网页端 Agent 项目的实现方案。')}><span className="prompt-icon"><WandSparkles size={19} /></span><strong>梳理一个想法</strong><span className="prompt-description">把方向变成清晰的步骤</span><ArrowRight className="prompt-arrow" size={15} /></button>
            <button onClick={() => prompt('请帮我解释这段代码，并提出改进建议：\n\n')}><span className="prompt-icon"><Code2 size={19} /></span><strong>一起解决问题</strong><span className="prompt-description">理解代码，探索更好的实现</span><ArrowRight className="prompt-arrow" size={15} /></button>
            <button onClick={() => { prompt('请调用 echo 工具返回「你好，R-Agent」，然后总结执行结果。'); setPrefs(previous => ({ ...previous, tools: [...new Set([...previous.tools, 'echo'])] })); }}><span className="prompt-icon"><Wrench size={19} /></span><strong>体验工具协作</strong><span className="prompt-description">看看 Agent 如何完成任务</span><ArrowRight className="prompt-arrow" size={15} /></button>
          </div>
        </div>
      </div>}

      <div className="composer-area">
        {workspace.selectedSession?.active_run_id && <ToolApprovals key={workspace.selectedSession.active_run_id} runId={workspace.selectedSession.active_run_id} disabled={workspace.stopping || workspace.run?.status === 'cancelling'} />}
        {draftSaveError && <p className="draft-save-error" role="status">浏览器无法保存草稿，请在离开页面前复制未发送的内容。</p>}
        {workspace.pendingSubmission && !workspace.sending && <div className="pending-banner" role="status"><CircleAlert size={15} /><span>上次提交的结果尚未确认。重试会复用同一请求，避免重复执行。</span><button disabled={workspace.sending} onClick={() => void retrySend()}>{workspace.sending ? '正在确认…' : '重试发送'}</button></div>}
        {!chosenModel && !workspace.loading && <div className="model-hint"><CircleAlert size={14} /><span>{workspace.models.length ? '当前没有可用的流式模型，请检查模型配置与密钥。' : '添加模型后即可开始对话。'}</span><button onClick={openModelSettings}>配置模型</button><button onClick={() => void workspace.reloadModels()}>刷新</button></div>}
        {attachmentsRequireTools && <div className="model-hint" role="status"><CircleAlert size={14} /><span>读取附件需要工具调用，请切换到支持工具调用的模型，或移除附件后发送。</span></div>}
        {skillsRequireTools && <div className="model-hint" role="status"><CircleAlert size={14} /><span>当前模型无法使用已选 Skill，请切换到支持工具调用的模型或取消 Skill。</span><button onClick={() => setSettingsOpen(true)}>调整 Skill 选择</button></div>}
        {!!files.data?.deleting_ids.length && <div className="model-hint"><CircleAlert size={14} /><span>有文件尚未完成删除，请打开“会话文件”重试后继续发送。</span></div>}
        {archived && <div className="model-hint"><Archive size={14} /><span>这个会话已归档，恢复后可以继续对话。</span><button onClick={() => { if (workspace.selectedSessionId) void workspace.archiveSession(workspace.selectedSessionId, false); }}>恢复会话</button></div>}
        <ContextUsage {...contextUsage} onRetry={contextUsage.refresh} onConfigure={openModelSettings} hasSession={!!workspace.selectedSessionId} hasModel={!!chosenModel} />
        <form className={`composer ${active ? 'is-running' : ''}`} onSubmit={event => void submit(event)}>
          <input ref={fileInput} type="file" multiple hidden aria-label="选择上传文件" disabled={uploadDisabled} onChange={event => { const files = Array.from(event.target.files ?? []); event.target.value = ''; void uploadFiles(files); }} />
          {!!attachments.items.length && <PendingAttachments items={attachments.items} retryDisabled={uploadDisabled} disabled={workspace.sending || !!workspace.pendingSubmission || workspace.isHistoricalRun || !!archived} onRemove={key => { if (workspace.selectedSessionId) attachments.remove(workspace.selectedSessionId, key); }} onRetry={key => { if (!uploadDisabled && workspace.selectedSessionId) attachments.retry(workspace.selectedSessionId, key); }} />}
          {preparingUpload && <p className="attachment-help" role="status">正在准备会话工作区…</p>}
          {!!attachments.items.length && <p className="attachment-help">支持按需读取文本、Word、PDF 文字层、Excel（.xlsx）和 PowerPoint（.pptx）。每条消息最多 8 个，单个不超过 10 MiB。</p>}
          <textarea ref={composer} aria-label="输入消息" placeholder={active ? 'Agent 正在执行，你可以先写下一个想法…' : '告诉 Agent，你想做些什么…'} value={draft} onChange={event => setDraft(event.target.value)} rows={2} disabled={Boolean(archived) || workspace.isHistoricalRun} onKeyDown={event => { if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) { event.preventDefault(); void submit(); } }} />
          <div className="composer-toolbar"><div className="composer-controls"><button className="icon-button" type="button" aria-label="上传附件" title="上传文件（单个最多 10 MiB，每条消息最多 8 个）" disabled={uploadDisabled || attachments.items.length >= MAX_ATTACHMENTS} onClick={() => fileInput.current?.click()}><Paperclip size={17} /></button><ModelSelector models={workspace.models} value={chosenModel?.id} disabled={workspace.sending} onChange={id => setPrefs(previous => ({ ...previous, model: id }))} onManage={openModelSettings} /><span className="toolbar-divider" /><button className="tools-button" type="button" onClick={() => setSettingsOpen(true)}><Wrench size={14} /><span>工具</span><span className="count-badge">{chosenTools.length}</span></button><button className="tools-button" type="button" onClick={() => setSettingsOpen(true)}><BookOpen size={14} /><span>Skill</span><span className="count-badge">{chosenSkills.length}</span></button></div><div className="send-controls"><span className="step-limit-label">{prefs.stepMode === 'unlimited' ? '不限轮数' : prefs.stepMode === 'custom' ? `${prefs.maxSteps} 轮上限` : '默认轮数'}</span>{active ? <button className="stop-button" type="button" aria-label="停止当前运行" disabled={workspace.stopping || workspace.run?.status === 'cancelling' || workspace.view?.status === 'cancelling'} onClick={() => void workspace.stop()}>{workspace.stopping || workspace.view?.status === 'cancelling' ? <LoaderCircle className="spin" size={14} /> : <Square size={12} fill="currentColor" />}<span>{workspace.stopping || workspace.view?.status === 'cancelling' ? '正在停止' : '停止'}</span></button> : <button className="send-button" type="submit" aria-label="发送消息" disabled={!canSend}>{workspace.sending ? <LoaderCircle className="spin" size={19} /> : <ArrowUp size={21} />}</button>}</div></div>
        </form>
        <div className="composer-footnote"><span><span className="tiny-dot" />会话与执行记录自动保存</span><span>Enter 发送 <i>·</i> Shift + Enter 换行</span></div>
      </div>
    </main>
    {showPanel && <><button className="panel-backdrop" aria-label="关闭执行面板" onClick={() => setShowPanel(false)} /><ExecutionPanel run={workspace.run} view={workspace.view} runs={workspace.runs} hasMore={workspace.runsHasMore} onLoadMore={() => void workspace.loadMoreRuns()} onSelect={workspace.selectRun} onClose={() => setShowPanel(false)} /></>}

    {filesSession && filesSession === workspace.selectedSessionId && <SessionFilesDialog key={filesSession} data={files.data} loading={files.loading} error={files.error} deleting={files.deleting} disabledReason={fileDisabledReason} onRefresh={() => void files.refresh()} onDelete={async file => { const removed = await files.remove(file); if (removed) attachments.clearSent(file.session_id, [file.id]); return removed; }} onClose={() => setFilesSession(null)} />}
    {rename && <Dialog title="重命名会话" onClose={() => setRename(null)}><form onSubmit={event => void saveName(event)}><label className="field-label" htmlFor="session-title">会话名称</label><input id="session-title" className="text-input" autoFocus value={renameText} maxLength={200} onChange={event => setRenameText(event.target.value)} /><div className="dialog-actions"><button type="button" className="secondary-button" onClick={() => setRename(null)}>取消</button><button className="primary-button" disabled={!renameText.trim() || renaming}>{renaming ? '正在保存…' : '保存名称'}</button></div></form></Dialog>}
    {settingsOpen && <Dialog title="运行设置" onClose={() => setSettingsOpen(false)}><button className="manage-models-button" onClick={openPromptSettings}><Pencil size={15} />系统提示词<ArrowRight size={14} /></button><button className="manage-models-button" onClick={openModelSettings}><Settings2 size={15} />管理模型<ArrowRight size={14} /></button><button className="manage-models-button" onClick={openMCPSettings}><Wrench size={15} />管理 MCP 服务<ArrowRight size={14} /></button><button className="manage-models-button" onClick={openSkillSettings}><BookOpen size={15} />管理 Skill<ArrowRight size={14} /></button><p className="dialog-description">设置将用于下一次发送，不会影响正在执行的任务。</p><label className="field-label" htmlFor="step-mode">执行轮数</label><select id="step-mode" className="text-input" value={prefs.stepMode} onChange={event => setPrefs(previous => ({ ...previous, stepMode: event.target.value as Preferences['stepMode'] }))}><option value="default">使用后端默认值</option><option value="unlimited">不限制轮数</option><option value="custom">自定义上限</option></select>{prefs.stepMode === 'custom' && <><input className="text-input step-input" type="number" aria-label="最大执行轮数" min="1" step="1" value={prefs.maxSteps} onChange={event => setPrefs(previous => ({ ...previous, maxSteps: event.target.value }))} />{invalidSteps && <p className="field-error">请输入有效的正整数。</p>}</>}<p className="field-help">一轮表示一次模型调用及其后的工具执行。</p>
      <BudgetSettings draft={prefs.budget} onChange={value => setPrefs(previous => ({ ...previous, budget: value }))} />
      <div className="field-label tools-label">会话 Skill<span>{chosenSkills.length} 个已选择</span></div><p className="skill-selection-note">选择保存到当前会话，最多 8 个。模型先查看名称与描述，需要时再加载任务说明和参考文本。</p>{skillsRequireTools && <p className="field-error">Skill 按需加载依赖工具调用；当前模型不支持，请取消选择或切换模型后发送。</p>}{chosenSkills.length >= 8 && <p className="field-help" role="status">已选择 8 个 Skill，可先取消一项再添加。</p>}{workspace.skillsLoading && <p className="field-help" role="status">正在同步 Skill…</p>}{!workspace.skillsLoading && !enabledSkills.length && <p className="field-help">暂无已启用的 Skill，可先从“管理 Skill”导入并启用。</p>}<div className="tool-options">{enabledSkills.map(skill => <label className="tool-option" key={skill.id}><span className="tool-option-icon"><BookOpen size={16} /></span><span><strong>{skill.name}</strong><small>{skill.description}</small></span><input type="checkbox" checked={chosenSkills.includes(skill.id)} disabled={(chosenSkills.length >= 8 && !chosenSkills.includes(skill.id)) || !workspace.skillsReady || workspace.savingSkills || workspace.skillsLoading || workspace.loading || workspace.sending || preparingUpload || !!workspace.pendingSubmission || !!archived} onChange={event => selectSkills(event.target.checked ? [...chosenSkills, skill.id] : chosenSkills.filter(id => id !== skill.id))} /></label>)}</div>{workspace.savingSkills && <p role="status" className="field-help">正在保存会话 Skill…</p>}<div className="field-label tools-label">可用工具<span>{chosenTools.length} 个已启用</span></div>{!workspace.tools.length && <p className="field-help">后端暂未提供工具，连接后可在此选择。</p>}{!chosenModel?.supports_tools && workspace.tools.length > 0 && <p className="field-help">当前模型不支持工具调用。</p>}<div className="tool-options">{workspace.tools.map(tool => <label className="tool-option" key={tool.name}><span className="tool-option-icon"><Wrench size={16} /></span><span><strong>{tool.name}</strong><small>{tool.description || '由后端提供的执行工具'}</small></span><input type="checkbox" checked={chosenTools.includes(tool.name)} disabled={!chosenModel?.supports_tools} onChange={event => setPrefs(previous => ({ ...previous, tools: event.target.checked ? [...new Set([...previous.tools, tool.name])] : previous.tools.filter(name => name !== tool.name) }))} /></label>)}</div><div className="dialog-actions"><button className="primary-button" onClick={() => setSettingsOpen(false)} disabled={invalidSteps || !budget}><Check size={15} />完成</button></div></Dialog>}
    {revision && <Dialog title={revision.edit ? '编辑问题并重新生成' : '重新生成回答'} onClose={() => { if (!workspace.sending) setRevision(null); }}>
      <p className="revision-description">使用当前模型「{chosenModel?.id ?? '未选择'}」和运行设置创建新版本。新版本从原问题之前的上下文继续，原问题之后的旧回答仍保留在记录中。</p>
      <label className="field-label" htmlFor="revision-text">问题内容</label><textarea id="revision-text" className="revision-editor" value={revision.text} disabled={workspace.sending} onChange={event => setRevision({ ...revision, text: event.target.value })} />
      {!!revision.message.attachments?.length && <p className="revision-description">原附件：{revision.message.attachments.map(file => `${file.name}${availableFileIds && !availableFileIds.has(file.id) ? '（已删除，本次不携带）' : ''}`).join('、')}</p>}
      <p className="revision-description">本次会重新调用模型，并可能执行所选工具；之前已完成的外部操作不会撤销。</p>
      {workspace.error && <p className="field-error" role="alert">{workspace.error}</p>}
      <div className="dialog-actions"><button className="secondary-button" disabled={workspace.sending} onClick={() => setRevision(null)}>取消</button><button className="primary-button" disabled={workspace.sending || !!workspace.pendingSubmission || !revision.text.trim() || !chosenModel || active || !!archived || invalidSteps || !budget} onClick={() => void submitRevision()}>{workspace.sending ? '正在提交…' : '重新生成'}</button></div>
    </Dialog>}
    {exportSession && <SessionExportDialog session={exportSession} onClose={() => setExportSession(null)} />}
    {diagnosticsOpen && <Diagnostics onClose={() => setDiagnosticsOpen(false)} onModels={() => { setDiagnosticsOpen(false); openModelSettings(); }} onMCP={() => { setDiagnosticsOpen(false); openMCPSettings(); }} />}
    {skillSettingsOpen && <SkillSettings onClose={() => setSkillSettingsOpen(false)} onSaved={workspace.reloadSkills} />}
    {promptSettingsOpen && <PromptSettings key={workspace.selectedSessionId || 'new'} sessionId={workspace.selectedSessionId} disabled={!!archived || workspace.sending || !!workspace.pendingSubmission || workspace.loading} onClose={() => setPromptSettingsOpen(false)} onSaved={() => { setPromptSettingsRevision(n => n + 1); void workspace.refresh(); }} />}
    {mcpSettingsOpen && <MCPSettings onClose={() => setMCPSettingsOpen(false)} onSaved={workspace.reloadTools} />}
    {modelSettingsOpen && <ModelSettings onClose={() => setModelSettingsOpen(false)} onSaved={modelsSaved} onTitlesSaved={workspace.refresh} />}
  </div>;
}
