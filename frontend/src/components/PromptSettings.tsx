import { useEffect, useRef, useState } from 'react';
import { LoaderCircle, ShieldCheck } from 'lucide-react';
import { api, ApiError } from '../lib/api';
import { Dialog } from './Dialog';
import '../prompt-settings.css';

const LIMIT = 16000;

export function PromptSettings({ sessionId, disabled, onSaved, onClose }: {
  sessionId: string | null;
  disabled?: boolean;
  onSaved: () => void;
  onClose: () => void;
}) {
  const [scope, setScope] = useState<'global' | 'session'>(sessionId ? 'session' : 'global');
  const [globalPrompt, setGlobalPrompt] = useState('');
  const [sessionPrompt, setSessionPrompt] = useState('');
  const [inherit, setInherit] = useState(true);
  const [saved, setSaved] = useState<{ global: string; session: string | null } | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const inFlight = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  const [confirmClose, setConfirmClose] = useState(false);
  const keepEditing = useRef<HTMLButtonElement>(null);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true); setError(null);
    void Promise.all([
      api.getPromptConfiguration(controller.signal),
      sessionId ? api.getSession(sessionId, controller.signal) : Promise.resolve(null),
    ]).then(([global, session]) => {
      if (controller.signal.aborted) return;
      const custom = session?.system_prompt ?? null;
      setGlobalPrompt(global.system_prompt); setSessionPrompt(custom ?? ''); setInherit(custom === null);
      setSaved({ global: global.system_prompt, session: custom });
    }).catch(cause => {
      if (!controller.signal.aborted) setError(cause instanceof ApiError ? cause.message : '读取提示词失败，请重试。');
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [sessionId, revision]);

  const value = scope === 'global' ? globalPrompt : sessionPrompt;
  const desired = scope === 'session' && inherit ? null : value;
  const changed = saved && desired !== (scope === 'global' ? saved.global : saved.session);
  const dirty = !!saved && (globalPrompt !== saved.global || (inherit ? null : sessionPrompt) !== saved.session);
  const locked = saving || loading || !saved || (scope === 'session' && (!sessionId || disabled));
  // Count Unicode code points, matching the server's Python string limit.
  const characters = Array.from(value).length;

  useEffect(() => {
    if (!dirty) return;
    const warnBeforeLeaving = (event: BeforeUnloadEvent) => {
      event.preventDefault(); event.returnValue = '';
    };
    window.addEventListener('beforeunload', warnBeforeLeaving);
    return () => window.removeEventListener('beforeunload', warnBeforeLeaving);
  }, [dirty]);
  useEffect(() => { if (confirmClose) keepEditing.current?.focus(); }, [confirmClose]);

  function requestClose() {
    if (inFlight.current) return;
    if (dirty) setConfirmClose(true);
    else onClose();
  }

  async function save() {
    if (inFlight.current || locked || !changed || (desired !== null && characters > LIMIT)) return;
    inFlight.current = true; setSaving(true); setError(null); setNotice(null);
    try {
      if (scope === 'global') {
        const result = await api.savePromptConfiguration(globalPrompt);
        if (mounted.current) setSaved(previous => previous && ({ ...previous, global: result.system_prompt }));
      } else if (sessionId) {
        const result = await api.updateSession(sessionId, { system_prompt: desired });
        if (mounted.current) setSaved(previous => previous && ({ ...previous, session: result.system_prompt ?? null }));
      }
      if (mounted.current) {
        setNotice(scope === 'global' ? '全局默认已保存，将用于继承它的会话的下一次运行。' : '会话提示词已保存，将从下一次运行开始使用。');
        onSaved();
      }
    } catch (cause) {
      if (mounted.current) setError(cause instanceof ApiError ? cause.message : '保存结果未确认。内容已保留，请重试保存。');
    } finally { inFlight.current = false; if (mounted.current) setSaving(false); }
  }

  return <Dialog title="系统提示词" className="prompt-settings-dialog" onClose={requestClose}>
    <p className="dialog-description">保存 Agent 的角色、回答风格和工作要求。当前会话可以使用全局默认，也可以单独配置。</p>
    <div className="prompt-scope" role="group" aria-label="提示词作用范围">
      <button aria-pressed={scope === 'global'} disabled={saving} onClick={() => { setScope('global'); setNotice(null); }}>全局默认</button>
      <button aria-pressed={scope === 'session'} disabled={saving || !sessionId} onClick={() => { setScope('session'); setNotice(null); }}>当前会话</button>
    </div>
    {!sessionId && <p className="field-help">新建会话后，可为该会话单独设置提示词。</p>}
    {loading && <p className="field-help" role="status"><LoaderCircle size={14} className="spin" /> 正在读取提示词…</p>}
    {error && <p className="field-error" role="alert">{error}{!saved && <button className="text-icon-button" onClick={() => setRevision(n => n + 1)}>重新读取</button>}</p>}
    {scope === 'session' && <label className="prompt-inherit"><input type="checkbox" checked={inherit} disabled={locked} onChange={event => { setInherit(event.target.checked); setNotice(null); }} />使用全局默认</label>}
    <label className="field-label" htmlFor="system-prompt-editor">{scope === 'global' ? '全局默认提示词' : inherit ? '当前继承的全局提示词' : '当前会话提示词'}</label>
    <textarea id="system-prompt-editor" className="prompt-editor" rows={9}
      value={scope === 'session' && inherit ? saved?.global ?? '' : value}
      disabled={locked || (scope === 'session' && inherit)}
      placeholder="例如：使用中文回答；先给结论，再解释依据；不确定时明确说明。"
      onChange={event => { (scope === 'global' ? setGlobalPrompt : setSessionPrompt)(event.target.value); setNotice(null); }} />
    <p className={characters > LIMIT ? 'field-error' : 'field-help'}>{scope === 'session' && inherit ? '保存后跟随全局默认；之后的全局修改也会生效。' : `${characters.toLocaleString()} / ${LIMIT.toLocaleString()} 字符。留空表示不添加自定义指令。`}</p>
    {scope === 'session' && disabled && <p className="field-help">请结束当前提交操作或恢复已归档会话后再保存。</p>}
    <p className="prompt-safety-note"><ShieldCheck size={16} />基础安全规则始终保留。修改提示词不会增加工具权限，正在执行的任务继续使用原设置。</p>
    {notice && <p className="prompt-saved" role="status">{notice}</p>}
    {confirmClose && dirty ? <div className="prompt-discard" role="group" aria-label="确认关闭提示词设置">
      <p role="alert">有尚未保存的提示词，关闭会丢弃全局和当前会话的未保存修改。</p>
      <div className="dialog-actions"><button ref={keepEditing} className="primary-button" onClick={() => setConfirmClose(false)}>继续编辑</button><button className="secondary-button" onClick={onClose}>放弃修改并关闭</button></div>
    </div> : <div className="dialog-actions"><button className="secondary-button" disabled={saving} onClick={requestClose}>关闭</button><button className="primary-button" disabled={locked || !changed || (desired !== null && characters > LIMIT)} onClick={() => void save()}>{saving ? '正在保存…' : '保存提示词'}</button></div>}
  </Dialog>;
}
