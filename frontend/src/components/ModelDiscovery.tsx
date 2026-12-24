import { useEffect, useRef, useState } from 'react';
import { Check, Download, LoaderCircle, Search } from 'lucide-react';
import { modelDiscoveryApi, modelDiscoveryError, type DiscoveryResult } from '../lib/modelDiscovery';
import type { ModelConfiguration, ModelProtocol } from '../lib/modelSettings';

export function ModelDiscovery({ models, initialId, onBusy, onImported }: {
  models: ModelConfiguration[]; initialId: string | null;
  onBusy: (busy: boolean) => void; onImported: () => Promise<void>;
}) {
  const initial = models.find(model => model.id === initialId);
  const [source, setSource] = useState(initial?.id ?? '');
  const [url, setUrl] = useState(initial?.base_url ?? '');
  const [protocol, setProtocol] = useState<ModelProtocol>(initial?.protocol ?? 'openai_chat');
  const [auth, setAuth] = useState(initial?.auth_mode ?? 'api_key');
  const [key, setKey] = useState('');
  const [result, setResult] = useState<DiscoveryResult | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [search, setSearch] = useState('');
  const [busy, setBusy] = useState<'fetch' | 'import' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const mounted = useRef(false);
  const inFlight = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const saved = models.find(model => model.id === source);
  const connections = models.filter((model, index, all) => model.id === source || all.findIndex(item => item.base_url === model.base_url && item.protocol === model.protocol) === index);
  const filtered = result?.models.filter(model => `${model.id} ${model.name}`.toLocaleLowerCase().includes(search.toLocaleLowerCase())) ?? [];
  const eligible = filtered.filter(model => model.chat_supported !== false && !model.already_configured);
  function resetResults() { setResult(null); setSelected([]); setError(null); setNotice(null); }
  function chooseSource(id: string) {
    const model = models.find(item => item.id === id);
    setSource(id); setUrl(model?.base_url ?? ''); setProtocol(model?.protocol ?? 'openai_chat');
    setAuth(model?.auth_mode ?? 'api_key'); setKey(''); resetResults();
  }
  function begin(operation: 'fetch' | 'import') {
    if (inFlight.current) return false;
    inFlight.current = true; setBusy(operation); setError(null); setNotice(null); onBusy(true);
    return true;
  }
  function finish() { inFlight.current = false; onBusy(false); if (mounted.current) setBusy(null); }
  async function fetchModels() {
    let parsed: URL;
    try { parsed = new URL(url.trim()); }
    catch { setError('请填写完整的 Base URL。'); return; }
    if (!['http:', 'https:'].includes(parsed.protocol) || parsed.username || parsed.password || parsed.search || parsed.hash) {
      setError('Base URL 需使用 HTTP 或 HTTPS，且不能包含账号、密码、查询参数或片段。'); return;
    }
    if (!begin('fetch')) return;
    setResult(null); setSelected([]);
    try {
      const found = await modelDiscoveryApi.discover({ base_url: url.trim(), protocol, auth_mode: auth,
        ...(source ? { saved_model_id: source } : {}), ...(auth === 'none' ? { api_key: null } : key.trim() ? { api_key: key.trim() } : {}),
      });
      if (!mounted.current) return;
      setResult(found); setSearch('');
      setSelected(found.models.filter(model => model.chat_supported !== false && !model.already_configured).map(model => model.id));
    } catch (cause) { if (mounted.current) setError(modelDiscoveryError(cause)); }
    finally { finish(); }
  }
  async function importModels() {
    if (!result || !selected.length || !begin('import')) return;
    try {
      const imported = await modelDiscoveryApi.importModels(result.discovery_id, selected);
      if (!mounted.current) return;
      const importedIds = new Set(selected);
      setResult({ ...result, models: result.models.map(model => importedIds.has(model.id) ? { ...model, already_configured: true } : model) });
      setSelected([]); setKey('');
      setNotice(`已添加 ${imported.added.length} 个模型${imported.skipped.length ? `，跳过 ${imported.skipped.length} 个已有配置` : ''}。聊天和命名模型列表已更新。`);
      try { await onImported(); }
      catch { if (mounted.current) setNotice(`已添加 ${imported.added.length} 个模型，请重新加载模型列表查看。`); }
    } catch (cause) { if (mounted.current) setError(modelDiscoveryError(cause)); }
    finally { finish(); }
  }
  return <section className="model-config-form model-discovery" aria-label="自动获取模型">
    <div className="model-form-heading"><Download size={18} /><h3>自动获取模型</h3></div>
    <p className="model-field-help">填写服务地址和 API Key，一次获取模型列表并批量添加。</p>
    <fieldset disabled={!!busy}>
      {!!connections.length && <label className="model-field">使用已有连接<select aria-label="使用已有连接" value={source} onChange={event => chooseSource(event.target.value)}><option value="">新连接</option>{connections.map(model => <option key={model.id} value={model.id}>{model.id} · {new URL(model.base_url).hostname}</option>)}</select></label>}
      <label className="model-field">服务地址（Base URL）<input aria-label="服务地址（Base URL）" type="url" autoComplete="off" value={url} placeholder="https://ark.cn-beijing.volces.com/api/v3" onChange={event => { setUrl(event.target.value); resetResults(); }} /><small>填写调用模型的基础地址，包含 /v1、/api/v3 或 /compatible-mode/v1 等前缀。</small></label>
      {auth === 'api_key' && <label className="model-field">服务 API Key<input aria-label="服务 API Key" type="password" autoComplete="new-password" value={key} placeholder={saved?.api_key_configured ? '留空复用已保存的密钥' : '填写 API Key'} onChange={event => { setKey(event.target.value); resetResults(); }} /><small>只发送到所填服务地址。已有密钥不会回显；更改地址后需重新输入。</small></label>}
      <details className="model-advanced"><summary>连接高级设置</summary>
        <label className="model-field">模型列表协议<select aria-label="模型列表协议" value={protocol} onChange={event => { setProtocol(event.target.value as ModelProtocol); resetResults(); }}><option value="openai_chat">OpenAI 兼容（豆包、百炼等）</option><option value="openai_responses">OpenAI Responses</option><option value="anthropic_messages">Anthropic Messages</option></select></label>
        <label className="model-field">连接验证方式<select aria-label="连接验证方式" value={auth} onChange={event => { setAuth(event.target.value as 'api_key' | 'none'); setKey(''); resetResults(); }}><option value="api_key">API Key</option><option value="none">无需 API Key（本地服务）</option></select></label>
      </details>
    </fieldset>
    <button type="button" className="secondary-button model-discovery-fetch" disabled={!!busy || !url.trim()} onClick={() => void fetchModels()}>{busy === 'fetch' ? <LoaderCircle className="spin" size={14} /> : <Search size={14} />}{busy === 'fetch' ? '正在获取…' : result ? '重新获取模型' : '获取模型列表'}</button>
    {error && <p className="model-settings-error" role="alert">{error}</p>}
    {notice && <p className="model-settings-notice" role="status">{notice}</p>}
    {result && <div className="model-discovery-results">
      <p className="model-field-help">服务商返回 {result.models.length} 个模型。实际调用取决于账户权限与额度；本工作台可添加对话模型，已有配置会保留。</p>
      <label className="model-field">搜索模型<input aria-label="搜索发现的模型" value={search} disabled={!!busy} onChange={event => setSearch(event.target.value)} placeholder="搜索名称或模型 ID" /></label>
      <div className="model-discovery-selection"><span>已选择 {selected.length} 个</span><button type="button" disabled={!!busy || !eligible.length} onClick={() => setSelected(previous => [...new Set([...previous, ...eligible.map(model => model.id)])])}>全选当前结果</button><button type="button" disabled={!!busy || !selected.length} onClick={() => setSelected([])}>清空选择</button></div>
      <div className="model-discovery-list">{filtered.map(model => <label className="model-discovery-item" key={model.id}>
        <input type="checkbox" aria-label={`添加 ${model.id}`} checked={selected.includes(model.id)} disabled={!!busy || model.already_configured || model.chat_supported === false} onChange={event => setSelected(previous => event.target.checked ? [...previous, model.id] : previous.filter(id => id !== model.id))} />
        <span><strong>{model.id}</strong>{model.name !== model.id && <small>{model.name}</small>}<small>{model.already_configured ? '已添加' : model.chat_supported === false ? '非对话或已停用' : model.chat_supported === null ? '未提供对话能力信息，请确认后添加' : '对话模型'}{model.supports_tools ? ' · 支持工具' : ''}{model.context_window_tokens ? ` · ${model.context_window_tokens.toLocaleString()} tokens` : ''}</small></span>
      </label>)}</div>
      {!filtered.length && <p className="model-field-help">{result.models.length ? '没有匹配的模型。' : '服务商没有返回模型，请检查账户权限或接入地址。'}</p>}
      <p className="model-field-help">未声明工具调用能力的模型默认关闭工具，可添加后在高级设置中调整。</p>
      <div className="model-form-actions"><button type="button" className="primary-button" disabled={!!busy || !selected.length} onClick={() => void importModels()}>{busy === 'import' ? <LoaderCircle className="spin" size={14} /> : <Check size={14} />}{busy === 'import' ? '正在添加…' : `添加所选模型（${selected.length}）`}</button></div>
    </div>}
  </section>;
}
