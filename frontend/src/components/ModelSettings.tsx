import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import { Check, ChevronDown, ChevronRight, CircleAlert, KeyRound, LoaderCircle, PlugZap, Plus, Search, Server, Trash2 } from 'lucide-react';
import { Dialog } from './Dialog';
import { SessionTitleSettings } from './SessionTitleSettings';
import { ModelDiscovery } from './ModelDiscovery';
import { modelConnectionError, modelSettingsApi, modelSettingsError, type ModelConfiguration, type ModelConfigurationInput, type ModelOption, type ModelProtocol } from '../lib/modelSettings';
import '../model-settings.css';
import '../model-settings-layout.css';

const protocolLabels: Record<ModelProtocol, string> = {
  openai_chat: 'OpenAI Chat Completions', openai_responses: 'OpenAI Responses', anthropic_messages: 'Anthropic Messages',
};
const defaultForm = (): ModelConfigurationInput => ({
  id: '', protocol: 'openai_chat', model: '', base_url: '', auth_mode: 'api_key',
  supports_tools: true, supports_streaming: true, chat_max_tokens_field: 'max_completion_tokens',
  supported_options: ['max_output_tokens'],
  context_window_tokens: null, default_max_output_tokens: null,
});
function formFor(config: ModelConfiguration): ModelConfigurationInput {
  const { api_key_configured: _configured, ...form } = config;
  return { ...form, supported_options: [...form.supported_options] };
}

export function ModelSettings({ onClose, onSaved, onTitlesSaved }: {
  onClose: () => void;
  onSaved: (id?: string) => void | Promise<void>;
  onTitlesSaved?: () => void | Promise<void>;
}) {
  const tabsId = useId();
  const [page, setPage] = useState<'models' | 'titles'>('models');
  const [titlesVisited, setTitlesVisited] = useState(false);
  const [search, setSearch] = useState('');
  const scrollBody = useRef<HTMLDivElement>(null);
  const advanced = useRef<HTMLDetailsElement>(null);
  const [items, setItems] = useState<ModelConfiguration[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [discovering, setDiscovering] = useState(false);
  const [form, setForm] = useState(defaultForm);
  const [key, setKey] = useState('');
  const [clearKey, setClearKey] = useState(false);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [probeTools, setProbeTools] = useState(false);
  const testTools = form.supports_tools && probeTools;
  const [testMaxTokens, setTestMaxTokens] = useState(4096);
  const [testResult, setTestResult] = useState<{ ok: true; latency: number } | { ok: false; message: string } | null>(null);
  const pending = busy || testing;
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [loadCount, setLoadCount] = useState(0);
  const mounted = useRef(false);
  const inFlight = useRef(false);
  const selected = items.find(item => item.id === selectedId);
  const filteredItems = items.filter(item => `${item.id} ${item.model} ${protocolLabels[item.protocol]}`.toLocaleLowerCase().includes(search.trim().toLocaleLowerCase()));
  const dirty = !!key || clearKey || JSON.stringify(form) !== JSON.stringify(selected ? formFor(selected) : defaultForm());
  function changePage(next: 'models' | 'titles') {
    if (inFlight.current) return;
    setPage(next);
    if (next === 'titles') setTitlesVisited(true);
  }
  function reportBusy(value: boolean) { inFlight.current = value; if (mounted.current) setBusy(value); }
  function showValidation() {
    if (advanced.current) advanced.current.open = true;
    scrollBody.current?.scrollTo?.({ top: 0 });
  }


  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    setLoading(true); setError(null);
    void modelSettingsApi.list(controller.signal).then(list => {
      if (controller.signal.aborted) return;
      setItems(list); setSelectedId(list[0]?.id || null);
      setForm(list[0] ? formFor(list[0]) : defaultForm());
      setKey(''); setClearKey(false); setConfirmDelete(false);
    }).catch(cause => {
      if (!controller.signal.aborted) setError(modelSettingsError(cause));
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => { controller.abort(); mounted.current = false; };
  }, [loadCount]);

  useEffect(() => { setTestResult(null); }, [form, key, clearKey, selectedId, loadCount, testMaxTokens, testTools]);

  function close() { if (!inFlight.current) onClose(); }
  function choose(item?: ModelConfiguration) {
    if (inFlight.current) return;
    setDiscovering(false);
    scrollBody.current?.scrollTo?.({ top: 0 });
    if (advanced.current) advanced.current.open = false;
    setSelectedId(item?.id || null); setForm(item ? formFor(item) : defaultForm());
    setKey(''); setClearKey(false); setConfirmDelete(false); setError(null); setNotice(null);
  }
  function changeProtocol(protocol: ModelProtocol) {
    setForm(previous => ({ ...previous, protocol,
      supported_options: protocol === 'openai_responses' ? previous.supported_options.filter(option => option !== 'stop') : previous.supported_options,
    }));
  }
  async function notifySaved(id?: string) {
    try { await onSaved(id); }
    catch { if (mounted.current) setNotice('配置已保存，聊天区的模型列表暂未刷新，请关闭窗口后重新连接。'); }
  }
  function validationError(requireId: boolean): string | null {
    if (form.default_max_output_tokens != null && (!Number.isSafeInteger(form.default_max_output_tokens) || form.default_max_output_tokens < 1 || form.default_max_output_tokens > 131072)) {
      return '输出上限请输入 1–131,072 之间的整数，留空使用自动配置。';
    }
    if (form.context_window_tokens != null && (!Number.isSafeInteger(form.context_window_tokens) || form.context_window_tokens < 1 || form.context_window_tokens > 100_000_000)) {
      return '上下文窗口请输入 1–100,000,000 之间的整数，留空使用模型预设，未知模型不推断窗口。';
    }
    if (!form.model.trim() || !form.base_url.trim() || (requireId && !form.id.trim())) {
      return requireId ? '请填写模型标识、模型名称和 API 地址。' : '请填写模型名称和 API 地址。';
    }
    if (requireId && !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$/.test(form.id.trim())) {
      return '模型标识需以英文字母或数字开头，只能包含字母、数字、点、下划线和连字符，最多 100 个字符。';
    }
    let url: URL;
    try { url = new URL(form.base_url.trim()); }
    catch { return '请输入完整的 HTTP 或 HTTPS API 地址。'; }
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
      return 'API 地址需使用 HTTP 或 HTTPS，且不能包含账号、密码、查询参数或片段。';
    }
    if (selected?.api_key_configured && form.auth_mode === 'api_key' && !clearKey && !key.trim()
      && (form.base_url.trim().replace(/\/+$/, '') !== selected.base_url || form.protocol !== selected.protocol)) {
      return 'API 地址或协议已变更，请重新输入 API Key 或清除已保存的密钥。';
    }
    return null;
  }
  function requestBody(): ModelConfigurationInput {
    return { ...form, id: form.id.trim(), model: form.model.trim(), base_url: form.base_url.trim(),
      ...(form.auth_mode === 'none' || clearKey ? { api_key: null } : key.trim() ? { api_key: key.trim() } : {}),
    };
  }
  async function testConnection() {
    if (inFlight.current || loading) return;
    const problem = validationError(false);
    if (problem) { setError(null); setTestResult({ ok: false, message: problem }); showValidation(); return; }
    if (form.auth_mode === 'api_key' && !key.trim() && !selected?.api_key_configured) {
      setTestResult({ ok: false, message: '请先填写 API Key，再测试连接。' }); return;
    }
    inFlight.current = true; setTesting(true); setTestResult(null); setError(null); setNotice(null); setConfirmDelete(false);
    const { id: _id, ...body } = requestBody();
    try {
      const result = await modelSettingsApi.testConnection({ ...body, max_output_tokens: testMaxTokens, ...(testTools && { test_tools: true }), ...(selectedId ? { saved_model_id: selectedId } : {}) });
      if (mounted.current) setTestResult({ ok: true, latency: result.latency_ms });
    } catch (cause) {
      if (mounted.current) setTestResult({ ok: false, message: modelConnectionError(cause) });
    } finally { inFlight.current = false; if (mounted.current) setTesting(false); }
  }
  async function save(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current || loading) return;
    const problem = validationError(true);
    if (problem) { setTestResult(null); setError(problem); showValidation(); return; }
    inFlight.current = true; setBusy(true); setError(null); setNotice(null); setConfirmDelete(false);
    const body = requestBody();
    try {
      let saved: ModelConfiguration;
      if (selectedId) {
        const { id: _id, ...patch } = body;
        saved = await modelSettingsApi.update(selectedId, patch);
      } else saved = await modelSettingsApi.create(body);
      if (mounted.current) {
        setItems(previous => [...previous.filter(item => item.id !== saved.id), saved]);
        setSelectedId(saved.id); setForm(formFor(saved)); setKey(''); setClearKey(false);
        setNotice('已保存，配置立即生效。');
      }
      await notifySaved(saved.id);
    } catch (cause) { if (mounted.current) setError(modelSettingsError(cause)); }
    finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  }
  async function remove() {
    if (!selectedId || inFlight.current) return;
    inFlight.current = true; setBusy(true); setError(null); setNotice(null);
    try {
      await modelSettingsApi.remove(selectedId);
      if (mounted.current) {
        setItems(previous => previous.filter(item => item.id !== selectedId));
        setSelectedId(null); setForm(defaultForm()); setKey(''); setClearKey(false); setConfirmDelete(false);
        setNotice('模型配置已删除。已有聊天记录会保留。');
      }
      await notifySaved();
    } catch (cause) { if (mounted.current) setError(modelSettingsError(cause)); }
    finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  }
  function toggleOption(option: ModelOption, checked: boolean) {
    setForm(previous => ({ ...previous, supported_options: checked
      ? [...new Set([...previous.supported_options, option])]
      : previous.supported_options.filter(value => value !== option),
    }));
  }

  return <Dialog title="模型配置" onClose={close}>
    <div className="model-settings model-settings-organized">
      <div className="model-settings-tabs" role="tablist" aria-label="模型设置分类" onKeyDown={event => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key) || pending) return;
        event.preventDefault();
        const next = event.key === 'Home' ? 'models' : event.key === 'End' ? 'titles' : page === 'models' ? 'titles' : 'models';
        changePage(next);
        event.currentTarget.querySelector<HTMLButtonElement>(`[data-page="${next}"]`)?.focus();
      }}>
        <button type="button" role="tab" data-page="models" id={`${tabsId}-models-tab`} aria-controls={`${tabsId}-models-panel`} aria-selected={page === 'models'} tabIndex={page === 'models' ? 0 : -1} disabled={pending} onClick={() => changePage('models')}>模型服务<span>{items.length}</span></button>
        <button type="button" role="tab" data-page="titles" id={`${tabsId}-titles-tab`} aria-controls={`${tabsId}-titles-panel`} aria-selected={page === 'titles'} tabIndex={page === 'titles' ? 0 : -1} disabled={pending} onClick={() => changePage('titles')}>会话命名</button>
      </div>
      <div className="model-settings-layout" role="tabpanel" id={`${tabsId}-models-panel`} aria-labelledby={`${tabsId}-models-tab`} hidden={page !== 'models'}>
        <aside className="model-settings-list" aria-label="已配置模型">
          <div className="model-catalog-actions">
            <button type="button" className="model-add-button" disabled={pending || loading} onClick={() => choose()}><Plus size={15} />添加模型</button>
            <button type="button" className="model-add-button" disabled={pending || loading} onClick={() => { setDiscovering(true); setKey(''); setNotice(null); }}>自动获取模型</button>
          </div>
          <div className="model-catalog-search"><Search size={14} /><input aria-label="搜索已配置模型" placeholder="搜索模型…" value={search} onChange={event => setSearch(event.target.value)} /></div>
          <label className="model-catalog-mobile">当前编辑<select aria-label="编辑的模型" value={discovering ? '__discovery' : selectedId ?? ''} disabled={pending || loading} onChange={event => choose(items.find(item => item.id === event.target.value))}>
            <option value="">添加新模型</option>{discovering && <option value="__discovery" disabled>自动获取模型</option>}
            {items.map(item => <option value={item.id} key={item.id}>{item.id}</option>)}
          </select></label>
          <div className="model-catalog-scroll">
            {loading ? <p className="model-list-empty"><LoaderCircle className="spin" size={15} />正在加载</p> : filteredItems.length ? filteredItems.map(item => <button type="button" className={`model-list-item ${!discovering && item.id === selectedId ? 'selected' : ''}`} key={item.id} disabled={pending} onClick={() => choose(item)} aria-pressed={!discovering && item.id === selectedId} title={`${item.id} · ${item.model}`}>
              <Server size={16} /><span><strong>{item.id}</strong><small>{item.model}</small></span><ChevronRight size={13} />
            </button>) : <p className="model-list-empty">{search ? '没有匹配的模型' : '还没有模型，添加一个开始使用。'}</p>}
          </div>
          <button type="button" className="model-reload-button" disabled={pending || loading} onClick={() => { setDiscovering(false); setKey(''); setNotice(null); setLoadCount(value => value + 1); }}>重新加载列表</button>
        </aside>
        {discovering ? <ModelDiscovery models={items} initialId={selectedId}
          onBusy={reportBusy}
          onImported={async () => { const list = await modelSettingsApi.list(); if (mounted.current) setItems(list); await notifySaved(); }} /> : <form className="model-config-form model-editor" noValidate onSubmit={event => void save(event)}>
          <div className="model-form-heading"><Server size={18} /><h3>{selectedId ? '编辑模型' : '添加模型'}</h3>{!loading && <span className={dirty ? 'model-draft-status' : ''}>{dirty ? '未保存' : selectedId ? '已保存' : '新配置'}</span>}</div>
          {error && <div className="model-settings-error" role="alert"><CircleAlert size={15} /><span>{error}</span></div>}
          {notice && <div className="model-settings-notice" role="status"><Check size={15} /><span>{notice}</span></div>}
          <div className="model-form-scroll" ref={scrollBody}>
          <fieldset disabled={pending || loading}>
            <section className="model-basic-section" aria-label="基础配置">
              <div className="model-section-heading"><h4>基础配置</h4><p>设置模型名称和服务地址。</p></div>
            <div className="model-field-row">
              <label className="model-field">模型标识<input aria-label="模型标识" name="model-alias" autoComplete="off" value={form.id} disabled={Boolean(selectedId)} maxLength={100} pattern="[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}" placeholder="例如：my-model" onChange={event => setForm(previous => ({ ...previous, id: event.target.value }))} required /><small>使用英文、数字、点、下划线或连字符，创建后不可修改。</small></label>
              <label className="model-field">接入协议<select aria-label="接入协议" value={form.protocol} onChange={event => changeProtocol(event.target.value as ModelProtocol)}>{Object.entries(protocolLabels).map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label>
            </div>
            <label className="model-field">模型名称<input aria-label="模型名称" name="provider-model" autoComplete="off" value={form.model} maxLength={256} placeholder="填写服务商提供的模型 ID" onChange={event => setForm(previous => ({ ...previous, model: event.target.value }))} required /></label>
            <p className="model-field-help">上下文容量和输出额度默认自动管理；自定义模型可在高级设置中覆盖。</p>
            <label className="model-field">API 地址<input aria-label="API 地址" name="provider-url" type="url" autoComplete="off" value={form.base_url} placeholder="https://api.example.com/v1" onChange={event => setForm(previous => ({ ...previous, base_url: event.target.value }))} required /><small>填写基础地址和必要前缀，如 /v1；无需追加 {form.protocol === 'openai_chat' ? '/chat/completions' : form.protocol === 'openai_responses' ? '/responses' : '/messages'}。</small></label>
            </section>
            <section className="model-secret-section" aria-label="身份验证">
              <div className="model-secret-heading"><KeyRound size={15} /><strong>身份验证</strong><span className={selected?.api_key_configured ? 'configured' : ''}>{form.auth_mode === 'none' ? '无需密钥' : selected?.api_key_configured ? '密钥已配置' : '密钥未配置'}</span></div>
              <label className="model-field">验证方式<select aria-label="验证方式" value={form.auth_mode} onChange={event => { const value = event.target.value as 'api_key' | 'none'; setForm(previous => ({ ...previous, auth_mode: value })); if (value === 'none') { setKey(''); setClearKey(false); } }}><option value="api_key">API Key</option><option value="none">无需 API Key（本地服务等）</option></select></label>
              {form.auth_mode === 'api_key' && <><label className="model-field">API Key<input aria-label="API Key" name="model-api-key" type="password" autoComplete="new-password" spellCheck={false} value={key} disabled={clearKey} placeholder={clearKey ? '保存后清除密钥' : selected?.api_key_configured ? '********' : '填写 API Key'} onChange={event => setKey(event.target.value)} /><small>{clearKey ? '保存后清除密钥，需要重新配置才能调用。' : selected?.api_key_configured ? '密钥已保存；留空保留，输入新值替换。' : '也可以先保存配置，之后再补充密钥。'}</small></label>{selected?.api_key_configured && <label className="model-check"><input type="checkbox" checked={clearKey} onChange={event => { setClearKey(event.target.checked); setKey(''); }} />清除已保存的 API Key</label>}</>}
              {form.auth_mode === 'none' && <p className="model-field-help">请求不会携带 API Key，保存后会清除该模型已保存的密钥。</p>}
            </section>
            <details ref={advanced} className="model-advanced"><summary><span>能力与高级设置</span><ChevronDown size={15} /></summary><div className="model-capabilities"><label className="model-check"><input type="checkbox" checked={form.supports_tools} onChange={event => setForm(previous => ({ ...previous, supports_tools: event.target.checked }))} />支持工具调用</label><label className="model-check"><input type="checkbox" checked={form.supports_streaming} onChange={event => setForm(previous => ({ ...previous, supports_streaming: event.target.checked }))} />支持流式输出</label></div><p className="model-field-help">请按模型的实际能力设置；聊天时仅可选择支持流式输出的可用模型。</p>
              <label className="model-field">上下文窗口（tokens）<input aria-label="上下文窗口（tokens）" name="context-window" type="number" min="1" max="100000000" step="1" value={form.context_window_tokens ?? ''} placeholder="自动识别；自定义模型可填写" onChange={event => setForm(previous => ({ ...previous, context_window_tokens: event.target.value === '' ? null : Number(event.target.value) }))} /><small>留空使用模型预设；未知模型显示窗口未知。填写数值仅覆盖本应用的容量校验，不改变模型实际容量。</small></label>
              <label className="model-field">单次输出上限（tokens）<input aria-label="单次输出上限（tokens）" name="output-limit" type="number" min="1" max="131072" step="1" value={form.default_max_output_tokens ?? ''} placeholder="自动（按模型适配）" onChange={event => setForm(previous => ({ ...previous, default_max_output_tokens: event.target.value === '' ? null : Number(event.target.value) }))} /><small>留空使用 Agent 的模型预设。这是单次回复上限，不是整个任务的额度；部分模型会将思考计入。上限不代表实际用量。</small></label>
              {form.protocol === 'openai_chat' && <label className="model-field">输出长度参数<select aria-label="输出长度参数" value={form.chat_max_tokens_field} onChange={event => setForm(previous => ({ ...previous, chat_max_tokens_field: event.target.value as ModelConfigurationInput['chat_max_tokens_field'] }))}><option value="max_completion_tokens">max_completion_tokens</option><option value="max_tokens">max_tokens</option></select></label>}
              <div className="model-option-label">支持的生成参数</div><div className="model-capabilities"><label className="model-check"><input type="checkbox" checked disabled />max_output_tokens</label>{(['temperature', 'top_p', 'stop'] as const).filter(option => form.protocol !== 'openai_responses' || option !== 'stop').map(option => <label className="model-check" key={option}><input type="checkbox" checked={form.supported_options.includes(option)} onChange={event => toggleOption(option, event.target.checked)} />{option}</label>)}</div>
            </details>
          </fieldset>
          <details className="model-test-options"><summary>连接测试选项<ChevronDown size={15} /></summary><label className="model-field">测试输出上限<select aria-label="测试输出上限" value={testMaxTokens} disabled={pending || loading} onChange={event => setTestMaxTokens(Number(event.target.value))}>{[1024, 4096, 8192, 16384].map(limit => <option key={limit} value={limit}>{limit.toLocaleString('zh-CN')} tokens{limit === 4096 ? '（默认）' : ''}</option>)}</select><small>仅用于连接测试；推理模型的额度可能包含思考内容。实际消耗取决于模型生成，不会固定用满。</small></label>
            <label className="model-check"><input type="checkbox" disabled={pending || loading || !form.supports_tools}
              checked={testTools} onChange={event => setProbeTools(event.target.checked)} />测试工具调用和结果续接</label>
            <p className="model-field-help">{form.supports_tools ? '使用临时测试工具读回随机值，不访问会话文件或 MCP 服务。' : '请先在高级设置中开启工具调用。'}</p>
          </details>
          <p className="model-save-note">保存后立即生效，无需重启。测试会发起{testTools ? '最多两次' : '一次'}模型调用并产生 token 用量，不会保存配置。</p>
          </div>
          {testResult && <div className={`model-connection-result ${testResult.ok ? 'success' : 'failure'}`} role={testResult.ok ? 'status' : 'alert'}>{testResult.ok ? <Check size={15} /> : <CircleAlert size={15} />}<span>{testResult.ok ? `${testTools ? '工具调用和结果续接测试成功' : '连接测试成功'}，耗时 ${testResult.latency.toLocaleString('zh-CN')} ms。` : testResult.message}</span></div>}
          {confirmDelete && <div className="model-delete-confirm"><p>删除「{selectedId}」的接入配置？聊天记录会保留。</p><div><button type="button" className="secondary-button" disabled={pending} onClick={() => setConfirmDelete(false)}>保留配置</button><button type="button" className="model-danger-button" disabled={pending} onClick={() => void remove()}>确认删除配置</button></div></div>}
          <div className="model-form-actions">{selectedId && <button type="button" className="model-delete-button" disabled={pending || loading} onClick={() => setConfirmDelete(true)}><Trash2 size={14} />删除配置</button>}<button type="button" className="secondary-button model-test-button" disabled={pending || loading} onClick={() => void testConnection()}>{testing ? <LoaderCircle className="spin" size={14} /> : <PlugZap size={14} />}{testing ? '测试中…' : '测试连接'}</button><button type="submit" className="primary-button" disabled={pending || loading}>{busy ? <LoaderCircle className="spin" size={14} /> : <Check size={14} />}{busy ? '正在保存…' : '保存配置'}</button></div>
        </form>}
      </div>
      <div className="model-title-panel" role="tabpanel" id={`${tabsId}-titles-panel`} aria-labelledby={`${tabsId}-titles-tab`} hidden={page !== 'titles'}>
        {error && <div className="model-settings-error" role="alert"><CircleAlert size={15} /><span>{error}</span></div>}
        {titlesVisited && <SessionTitleSettings models={items} disabled={pending || loading} onBusy={reportBusy} onSaved={onTitlesSaved} />}
        <div className="model-title-note">会话标题与聊天使用的模型分别设置。手动修改过的标题会保留。</div>
      </div>
    </div>
  </Dialog>;
}
