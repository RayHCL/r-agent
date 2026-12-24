import { useEffect, useRef, useState, type FormEvent } from 'react';
import { Check, ChevronRight, CircleAlert, Code2, LoaderCircle, PlugZap, Plus, Power, RefreshCw, Server, Trash2, Wrench } from 'lucide-react';
import { Dialog } from './Dialog';
import { MCPImport } from './MCPImport';
import { mcpSettingsApi, mcpSettingsError, mcpImportWarning, type MCPImportResult, type MCPFields, type MCPServer, type MCPServerInput, type MCPTestResult, type MCPTool, type MCPTransport } from '../lib/mcpSettings';
import '../model-settings.css';
import '../mcp-settings.css';

const transportLabels: Record<MCPTransport, string> = { streamable_http: 'Streamable HTTP', stdio: '本地命令（stdio）', sse: 'HTTP + SSE（旧版）' };
interface Form { id: string; name: string; transport: MCPTransport; url: string; command: string; args: string; timeout: string; enabled: boolean }
function emptyForm(): Form { return { id: '', name: '', transport: 'streamable_http', url: '', command: '', args: '[]', timeout: '30', enabled: false }; }
function formFor(server: MCPServer): Form { return { id: server.id, name: server.name, transport: server.transport, url: server.url || '', command: server.command || '', args: JSON.stringify(server.args), timeout: String(server.timeout_seconds), enabled: server.enabled }; }
function secretObject(value: string, label: string): Record<string, string> {
  let parsed: unknown;
  try { parsed = JSON.parse(value); } catch { throw new Error(`${label}需填写 JSON 对象，值必须是字符串。`); }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed) || !Object.values(parsed).every(item => typeof item === 'string')) throw new Error(`${label}需填写 JSON 对象，值必须是字符串。`);
  return parsed as Record<string, string>;
}
function ToolList({ tools, label }: { tools: MCPTool[]; label: string }) {
  return <section className="mcp-tools" aria-label={label}>
    <h4><Wrench size={14} />{label}<span>{tools.length} 个</span></h4>
    {!tools.length && <p className="model-field-help">尚无工具。测试连接或刷新工具可获取服务提供的工具列表。</p>}
    {tools.map(tool => <details className="mcp-tool" key={tool.name}><summary><strong>{tool.remote_name}</strong><ChevronRight size={13} /></summary><p>{tool.description || '服务未提供工具说明。'}</p><small>Agent 工具名：{tool.name}</small><pre aria-label={`${tool.remote_name} 参数定义`}>{JSON.stringify(tool.parameters, null, 2)}</pre></details>)}
  </section>;
}

export function MCPSettings({ onClose, onSaved }: { onClose: () => void; onSaved: () => void | Promise<void> }) {
  const [items, setItems] = useState<MCPServer[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [form, setForm] = useState(emptyForm);
  const [headers, setHeaders] = useState('');
  const [env, setEnv] = useState('');
  const [clearHeaders, setClearHeaders] = useState(false);
  const [clearEnv, setClearEnv] = useState(false);
  const [loading, setLoading] = useState(true);
  const [operation, setOperation] = useState<'save' | 'test' | 'toggle' | 'refresh' | 'delete' | 'import' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [testResult, setTestResult] = useState<MCPTestResult | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [reload, setReload] = useState(0);
  const [importMode, setImportMode] = useState(false);
  const mounted = useRef(false);
  const inFlight = useRef(false);
  const selected = items.find(item => item.id === selectedId);
  const pending = operation !== null;
  const dirty = !!selected && (JSON.stringify(form) !== JSON.stringify(formFor(selected)) || !!headers || !!env || clearHeaders || clearEnv);

  function resetCredentials() { setHeaders(''); setEnv(''); setClearHeaders(false); setClearEnv(false); }
  function choose(item?: MCPServer) {
    if (inFlight.current) return;
    setImportMode(false); setSelectedId(item?.id || null); setForm(item ? formFor(item) : emptyForm()); resetCredentials();
    setError(null); setNotice(null); setTestResult(null); setConfirmDelete(false);
  }
  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    setLoading(true); setError(null);
    void mcpSettingsApi.list(controller.signal).then(list => {
      if (controller.signal.aborted) return;
      setItems(list); setSelectedId(list[0]?.id || null); setForm(list[0] ? formFor(list[0]) : emptyForm());
      resetCredentials(); setTestResult(null); setConfirmDelete(false);
    }).catch(cause => { if (!controller.signal.aborted) setError(mcpSettingsError(cause)); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => { mounted.current = false; controller.abort(); };
  }, [reload]);
  useEffect(() => { setTestResult(null); }, [form, headers, env, clearHeaders, clearEnv, selectedId]);
  function close() { if (!inFlight.current) { resetCredentials(); setImportMode(false); onClose(); } }
  function openImport() { if (inFlight.current || loading) return; choose(); setImportMode(true); }
  function reloadServices() {
    if (inFlight.current) return;
    setImportMode(false); resetCredentials(); setNotice(null); setReload(value => value + 1);
  }
  function importPending(value: boolean) { inFlight.current = value; if (mounted.current) setOperation(value ? 'import' : null); }
  async function imported(result: MCPImportResult) {
    if (!mounted.current) return;
    const first = result.servers[0];
    setItems(previous => [...previous.filter(item => !result.servers.some(server => server.id === item.id)), ...result.servers]);
    setSelectedId(first.id); setForm(formFor(first)); resetCredentials(); setTestResult(null); setConfirmDelete(false); setImportMode(false); setError(null);
    setNotice(`已导入 ${result.servers.length} 个 MCP 服务，均为禁用状态。请先测试连接，再手动启用。${result.warnings.filter(warning => warning !== 'Imported servers are saved disabled. Test and enable them separately.').map(mcpImportWarning).join(' ')}`);
    await notifySaved();
  }
  function updateForm(patch: Partial<Form>) { setForm(previous => ({ ...previous, ...patch })); setError(null); setNotice(null); }
  function requestBody(requireId: boolean): MCPServerInput {
    const id = form.id.trim();
    if (requireId && !/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$/.test(id)) throw new Error('服务标识需以字母或数字开头，只能包含字母、数字、下划线和连字符，最多 32 个字符。');
    if (!form.name.trim()) throw new Error('请填写服务名称。');
    const timeout = Number(form.timeout);
    if (!form.timeout.trim() || !Number.isFinite(timeout) || timeout < 1 || timeout > 120) throw new Error('超时时间需为 1 到 120 秒。');
    let args: string[] = [];
    if (form.transport === 'stdio') {
      if (!form.command.trim()) throw new Error('请填写启动命令。');
      let parsed: unknown;
      try { parsed = JSON.parse(form.args); } catch { throw new Error('启动参数需填写字符串 JSON 数组，例如 ["server.py"]。'); }
      if (!Array.isArray(parsed) || !parsed.every(item => typeof item === 'string')) throw new Error('启动参数需填写字符串 JSON 数组，例如 ["server.py"]。');
      args = parsed;
    } else {
      let url: URL;
      try { url = new URL(form.url.trim()); } catch { throw new Error('请填写完整的 HTTP 或 HTTPS MCP 服务地址。'); }
      if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.hash || url.search) throw new Error('服务地址需使用 HTTP 或 HTTPS，且不能包含账号、密码、查询参数或片段。');
    }
    const fields: MCPFields = { name: form.name.trim(), transport: form.transport, url: form.transport === 'stdio' ? null : form.url.trim(), command: form.transport === 'stdio' ? form.command.trim() : null, args, timeout_seconds: timeout, enabled: form.enabled };
    return { id, ...fields,
      ...(form.transport === 'stdio' || clearHeaders ? { headers: null } : headers.trim() ? { headers: secretObject(headers, '请求头') } : {}),
      ...(form.transport !== 'stdio' || clearEnv ? { env: null } : env.trim() ? { env: secretObject(env, '环境变量') } : {}),
    };
  }
  function begin(kind: NonNullable<typeof operation>): boolean {
    if (inFlight.current || loading) return false;
    inFlight.current = true; setOperation(kind); setError(null); setNotice(null); setConfirmDelete(false);
    return true;
  }
  function end() { inFlight.current = false; if (mounted.current) setOperation(null); }
  async function notifySaved() {
    try { await onSaved(); }
    catch { if (mounted.current) setNotice('配置已保存，但聊天区的工具列表刷新失败，请关闭窗口后重新连接。'); }
  }
  function accept(saved: MCPServer) {
    if (!mounted.current) return;
    setItems(previous => [...previous.filter(item => item.id !== saved.id), saved]); setSelectedId(saved.id);
    setForm(formFor(saved)); resetCredentials(); setTestResult(null);
  }
  async function save(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current || loading) return;
    let body: MCPServerInput;
    try { body = requestBody(true); } catch (cause) { setError((cause as Error).message); return; }
    if (!begin('save')) return;
    try {
      const { id: _id, ...patch } = body;
      const saved = selectedId ? await mcpSettingsApi.update(selectedId, patch) : await mcpSettingsApi.create(body);
      accept(saved); if (mounted.current) setNotice(saved.enabled ? '服务已保存并启用，可在运行设置中选择工具。' : '服务已保存，启用后可在运行设置中选择工具。');
      await notifySaved();
    } catch (cause) { if (mounted.current) setError(mcpSettingsError(cause)); }
    finally { end(); }
  }
  async function test() {
    if (inFlight.current || loading) return;
    let body: MCPServerInput;
    try { body = requestBody(false); } catch (cause) { setError((cause as Error).message); setTestResult(null); return; }
    if (!begin('test')) return;
    setTestResult(null);
    try {
      const { id: _id, ...draft } = body;
      const result = await mcpSettingsApi.testConnection({ ...draft, ...(selectedId ? { saved_server_id: selectedId } : {}) });
      if (mounted.current) setTestResult(result);
    } catch (cause) { if (mounted.current) setError(mcpSettingsError(cause)); }
    finally { end(); }
  }
  async function toggle() {
    if (!selected || dirty || !begin('toggle')) return;
    try {
      const saved = await mcpSettingsApi.update(selected.id, { enabled: !selected.enabled }); accept(saved);
      if (mounted.current) setNotice(saved.enabled ? '服务已启用，请在运行设置中勾选需要的工具。' : '服务已禁用，不再提供给新的任务。');
      await notifySaved();
    } catch (cause) { if (mounted.current) setError(mcpSettingsError(cause)); }
    finally { end(); }
  }
  async function refreshTools() {
    if (!selected || dirty || !begin('refresh')) return;
    try { accept(await mcpSettingsApi.refresh(selected.id)); if (mounted.current) setNotice('工具列表已刷新。'); await notifySaved(); }
    catch (cause) { if (mounted.current) setError(mcpSettingsError(cause)); }
    finally { end(); }
  }
  async function remove() {
    if (!selected || !begin('delete')) return;
    try {
      await mcpSettingsApi.remove(selected.id);
      if (mounted.current) { setItems(previous => previous.filter(item => item.id !== selected.id)); setSelectedId(null); setForm(emptyForm()); resetCredentials(); setTestResult(null); setNotice('MCP 服务已删除。'); }
      await notifySaved();
    } catch (cause) { if (mounted.current) setError(mcpSettingsError(cause)); }
    finally { end(); }
  }
  const names = form.transport === 'stdio' ? selected?.env_names : selected?.header_names;
  const credentialLabel = form.transport === 'stdio' ? '环境变量 JSON' : '请求头 JSON';
  const secret = form.transport === 'stdio' ? env : headers;
  const clear = form.transport === 'stdio' ? clearEnv : clearHeaders;
  function changeSecret(value: string) { if (form.transport === 'stdio') setEnv(value); else setHeaders(value); setError(null); }
  function changeClear(value: boolean) { if (form.transport === 'stdio') { setClearEnv(value); setEnv(''); } else { setClearHeaders(value); setHeaders(''); } setError(null); }

  return <Dialog title="MCP 管理" onClose={close}><div className="model-settings mcp-settings">
    <p className="model-settings-intro">连接 MCP 服务，查看并启用它提供的工具。配置保存到后端，凭据不回显；工具需在运行设置中勾选后使用。</p>
    <div className="model-settings-layout"><aside className="model-settings-list" aria-label="已配置 MCP 服务">
      <button type="button" className="model-add-button" disabled={pending || loading} onClick={() => choose()}><Plus size={15} />添加服务</button>
      <button type="button" className="model-add-button" disabled={pending || loading} aria-pressed={importMode} onClick={openImport}><Code2 size={15} />JSON 导入</button>
      {loading ? <p className="model-list-empty"><LoaderCircle className="spin" size={15} />正在加载</p> : items.length ? items.map(item => <button type="button" className={`model-list-item ${item.id === selectedId ? 'selected' : ''}`} key={item.id} disabled={pending} onClick={() => choose(item)} aria-pressed={item.id === selectedId}><Server size={16} /><span><strong>{item.name}</strong><small>{item.enabled ? '已启用' : '已禁用'} · {item.tool_count} 个工具</small></span><ChevronRight size={13} /></button>) : <p className="model-list-empty">还没有 MCP 服务<br />添加本地或远程服务开始使用。</p>}
      <button type="button" className="model-reload-button" disabled={pending || loading} onClick={reloadServices}>重新加载服务</button>
    </aside>{importMode ? <MCPImport onPendingChange={importPending} onImported={imported} onClose={close} onReload={reloadServices} /> : <form className="model-config-form" onSubmit={event => void save(event)}>
      <div className="model-form-heading"><Server size={18} /><h3>{selectedId ? '编辑 MCP 服务' : '添加 MCP 服务'}</h3>{selected && <span>{selected.enabled ? '已启用' : '已禁用'}</span>}</div>
      {error && <div className="model-settings-error" role="alert"><CircleAlert size={15} /><span>{error}</span></div>}
      {notice && <div className="model-settings-notice" role="status"><Check size={15} /><span>{notice}</span></div>}
      <fieldset disabled={pending || loading}>
        <div className="model-field-row"><label className="model-field">服务标识<input aria-label="服务标识" autoComplete="off" value={form.id} maxLength={32} disabled={!!selectedId} placeholder="例如：my-mcp" onChange={event => updateForm({ id: event.target.value })} /><small>创建后不可修改，用于区分同名工具。</small></label><label className="model-field">服务名称<input aria-label="服务名称" autoComplete="off" maxLength={100} value={form.name} placeholder="例如：知识库" onChange={event => updateForm({ name: event.target.value })} /></label></div>
        <label className="model-field">传输方式<select aria-label="传输方式" value={form.transport} onChange={event => { updateForm({ transport: event.target.value as MCPTransport }); resetCredentials(); }}>{Object.entries(transportLabels).map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label>
        {form.transport === 'stdio' ? <><label className="model-field">启动命令<input aria-label="启动命令" value={form.command} autoComplete="off" placeholder="例如：python、node 或可执行文件绝对路径" onChange={event => updateForm({ command: event.target.value })} /><small>命令将在运行后端的机器上执行；填写可执行文件，参数单独填写。</small></label><label className="model-field">启动参数 JSON<textarea aria-label="启动参数 JSON" value={form.args} rows={3} spellCheck={false} placeholder={'["/path/to/server.py"]'} onChange={event => updateForm({ args: event.target.value })} /><small>字符串数组，例如 ["/path/to/server.py"]。服务程序需要已安装。</small></label></> : <label className="model-field">MCP 服务地址<input aria-label="MCP 服务地址" value={form.url} autoComplete="off" placeholder={form.transport === 'sse' ? 'https://example.com/sse' : 'https://example.com/mcp'} onChange={event => updateForm({ url: event.target.value })} /><small>填写服务提供的完整 MCP 端点地址。</small></label>}
        <div className="model-secret-section"><label className="model-field">{credentialLabel}<input aria-label={credentialLabel} type="password" autoComplete="new-password" spellCheck={false} value={secret} disabled={clear} placeholder={clear ? '保存后清除' : names?.length ? '********' : '可选：填写 JSON 对象'} onChange={event => changeSecret(event.target.value)} /><small>{names?.length ? `已保存：${names.join('、')}。留空保留，输入 JSON 对象替换全部。` : form.transport === 'stdio' ? '例如 {"API_KEY":"你的密钥"}；请将凭据放在环境变量中。' : '例如 {"Authorization":"Bearer 你的密钥"}。'}</small></label>{!!names?.length && <label className="model-check"><input type="checkbox" checked={clear} onChange={event => changeClear(event.target.checked)} />清除已保存的{form.transport === 'stdio' ? '环境变量' : '请求头'}</label>}</div>
        <label className="model-field">超时时间（秒）<input aria-label="超时时间（秒）" inputMode="decimal" value={form.timeout} onChange={event => updateForm({ timeout: event.target.value })} /><small>1–120 秒，适用于连接测试和工具调用。</small></label>
        <label className="model-check"><input type="checkbox" aria-label="保存后启用服务" checked={form.enabled} onChange={event => updateForm({ enabled: event.target.checked })} />保存后启用服务</label>
      </fieldset>
      <p className="model-save-note">测试会建立连接并获取工具，不会执行工具或保存草稿。启用服务时会重新连接并发现工具。</p>
      {selected && <div className="mcp-service-actions"><button type="button" className="secondary-button" disabled={pending || loading || dirty} onClick={() => void toggle()}>{operation === 'toggle' ? <LoaderCircle className="spin" size={14} /> : <Power size={14} />}{selected.enabled ? '禁用服务' : '启用服务'}</button><button type="button" className="secondary-button" disabled={pending || loading || dirty} onClick={() => void refreshTools()}>{operation === 'refresh' ? <LoaderCircle className="spin" size={14} /> : <RefreshCw size={14} />}刷新工具</button>{dirty && <small>请先保存修改，再启用、禁用或刷新工具。</small>}</div>}
      {testResult && <><div className="model-connection-result success" role="status"><Check size={15} /><span>连接测试成功，耗时 {testResult.latency_ms.toLocaleString('zh-CN')} ms，发现 {testResult.tools.length} 个工具。草稿尚未保存。</span></div><ToolList tools={testResult.tools} label="本次测试发现的工具" /></>}
      {selected && <ToolList tools={selected.tools} label="已保存的工具" />}
      {confirmDelete && <div className="model-delete-confirm"><p>删除「{selected?.name}」及其 MCP 接入配置？</p><div><button type="button" className="secondary-button" disabled={pending} onClick={() => setConfirmDelete(false)}>保留服务</button><button type="button" className="model-danger-button" disabled={pending} onClick={() => void remove()}>确认删除服务</button></div></div>}
      <div className="model-form-actions">{selectedId && <button type="button" className="model-delete-button" disabled={pending || loading} onClick={() => setConfirmDelete(true)}><Trash2 size={14} />删除服务</button>}<button type="button" className="secondary-button" disabled={pending} onClick={close}>关闭</button><button type="button" className="secondary-button model-test-button" disabled={pending || loading} onClick={() => void test()}>{operation === 'test' ? <LoaderCircle className="spin" size={14} /> : <PlugZap size={14} />}{operation === 'test' ? '测试中…' : '测试连接'}</button><button type="submit" className="primary-button" disabled={pending || loading}>{operation === 'save' ? <LoaderCircle className="spin" size={14} /> : <Check size={14} />}{operation === 'save' ? '正在保存…' : '保存配置'}</button></div>
    </form>}</div>
  </div></Dialog>;
}
