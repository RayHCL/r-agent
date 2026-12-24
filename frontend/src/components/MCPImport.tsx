import { useEffect, useRef, useState } from 'react';
import { Check, CircleAlert, Code2, LoaderCircle, Pencil, Upload } from 'lucide-react';
import { ApiError } from '../lib/api';
import { mcpSettingsApi, mcpSettingsError, mcpImportWarning, type MCPImportPreview, type MCPImportResult, type MCPTransport } from '../lib/mcpSettings';

const transportLabels: Record<MCPTransport, string> = { stdio: '本地命令（stdio）', streamable_http: 'Streamable HTTP', sse: 'HTTP + SSE（旧版）' };
const example = JSON.stringify({ mcpServers: {
  'local-example': { command: 'python', args: ['/path/to/server.py'] },
  'remote-example': { type: 'http', url: 'https://example.com/mcp', headers: { Authorization: 'Bearer 请替换为实际密钥' } },
} }, null, 2);

export function MCPImport({ onPendingChange, onImported, onClose, onReload }: {
  onPendingChange: (pending: boolean) => void;
  onImported: (result: MCPImportResult) => void | Promise<void>;
  onClose: () => void;
  onReload: () => void;
}) {
  const [configuration, setConfiguration] = useState('');
  const [preview, setPreview] = useState<MCPImportPreview | null>(null);
  const [operation, setOperation] = useState<'preview' | 'import' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [uncertain, setUncertain] = useState(false);
  const [commitConflict, setCommitConflict] = useState(false);
  const inFlight = useRef(false);
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const pending = operation !== null;
  function begin(kind: NonNullable<typeof operation>) {
    if (inFlight.current) return false;
    inFlight.current = true; setOperation(kind); onPendingChange(true); setError(null);
    return true;
  }
  function end() { inFlight.current = false; if (mounted.current) setOperation(null); onPendingChange(false); }
  function edit() {
    if (inFlight.current) return;
    setPreview(null); setError(null); setUncertain(false); setCommitConflict(false);
  }
  async function inspect() {
    if (!configuration.trim() || !begin('preview')) return;
    try {
      const result = await mcpSettingsApi.previewImport(configuration);
      if (mounted.current) { setPreview(result); setUncertain(false); setCommitConflict(false); }
    } catch (cause) { if (mounted.current) setError(mcpSettingsError(cause)); }
    finally { end(); }
  }
  async function save() {
    if (!preview || preview.conflicts.length || commitConflict || uncertain || !begin('import')) return;
    try {
      const result = await mcpSettingsApi.importConfiguration(configuration);
      if (!mounted.current) return;
      setConfiguration(''); setPreview(null);
      await onImported(result);
    } catch (cause) {
      if (!mounted.current) return;
      const unconfirmed = !(cause instanceof ApiError) || cause.status === 0 || cause.status >= 500 || cause.code === 'invalid_response';
      setUncertain(unconfirmed); setCommitConflict(cause instanceof ApiError && cause.status === 409);
      setError(unconfirmed ? '导入结果尚未确认。请重新加载服务列表检查，避免重复提交。'
        : cause instanceof ApiError && cause.code === 'mcp_server_exists' ? '服务标识已存在，整批配置未导入。请修改冲突标识并重新预览。' : mcpSettingsError(cause));
    } finally { end(); }
  }
  return <section className="model-config-form mcp-import" aria-label="JSON 导入">
    <div className="model-form-heading"><Code2 size={18} /><h3>从 JSON 导入 MCP 服务</h3></div>
    <p className="model-field-help">粘贴常见客户端配置，可一次导入多个服务。预览仅检查配置，不保存、启动或连接服务；确认后全部以禁用状态保存。</p>
    {error && <div className="model-settings-error" role="alert"><CircleAlert size={15} /><span>{error}</span></div>}
    {preview ? <>
      <p className="mcp-import-hidden" role="status">原始 JSON 已隐藏，凭据仅显示名称。确认导入 {preview.servers.length} 个服务。</p>
      {!!preview.warnings.length && <div className="mcp-import-warnings" role="status"><strong>导入提示</strong><ul>{preview.warnings.map((warning, index) => <li key={index}>{mcpImportWarning(warning)}</li>)}</ul></div>}
      {!!preview.conflicts.length && <div className="model-settings-error" role="alert"><CircleAlert size={15} /><span>以下服务标识已存在：{preview.conflicts.join('、')}。不会覆盖已有服务；请修改标识并重新预览，整批配置暂未保存。</span></div>}
      <div className="mcp-import-preview" aria-label="服务导入预览">{preview.servers.map(server => <article key={server.id} className={`mcp-import-server ${preview.conflicts.includes(server.id) ? 'has-conflict' : ''}`}>
        <header><strong>{server.name}</strong><span>导入后禁用</span></header>
        <dl><dt>服务标识</dt><dd>{server.id}</dd><dt>传输方式</dt><dd>{transportLabels[server.transport]}</dd>
          <dt>{server.transport === 'stdio' ? '启动命令' : '服务地址'}</dt><dd>{server.command || server.url}</dd>
          {server.transport === 'stdio' && <><dt>启动参数</dt><dd>{server.args.length} 项</dd></>}
          <dt>请求头名称</dt><dd>{server.header_names.join('、') || '无'}</dd><dt>环境变量名称</dt><dd>{server.env_names.join('、') || '无'}</dd>
        </dl>{preview.conflicts.includes(server.id) && <p className="field-error">标识冲突</p>}
      </article>)}</div>
      <p className="model-save-note">导入不会覆盖同名服务。保存后先测试连接，再手动启用，并在运行设置中选择工具。</p>
      <div className="model-form-actions"><button type="button" className="secondary-button" disabled={pending} onClick={onClose}>关闭</button><button type="button" className="secondary-button" disabled={pending} onClick={edit}><Pencil size={14} />修改 JSON</button>{uncertain ? <button type="button" className="primary-button" disabled={pending} onClick={onReload}>重新加载服务列表</button> : <button type="button" className="primary-button" disabled={pending || !!preview.conflicts.length || commitConflict} onClick={() => void save()}>{operation === 'import' ? <LoaderCircle size={14} className="spin" /> : <Upload size={14} />}{operation === 'import' ? '正在导入…' : '确认导入'}</button>}</div>
    </> : <>
      <label className="model-field">MCP JSON 配置<textarea aria-label="MCP JSON 配置" value={configuration} disabled={pending} rows={11} spellCheck={false} autoComplete="off" autoCorrect="off" autoCapitalize="off" onChange={event => { setConfiguration(event.target.value); setError(null); setPreview(null); }} placeholder={'{"mcpServers":{"my-server":{"command":"python","args":["server.py"]}}}'} /><small>每批 1–20 个服务，最多 256 KiB。请使用严格 JSON（无注释、无尾随逗号）。支持 mcpServers、服务名称映射或单服务配置，以及 stdio、HTTP、SSE。未知字段与变量占位符不受支持。JSON 仅在本窗口内存中暂存，退出后清除。</small></label>
      <details className="mcp-import-example"><summary>常见 JSON 示例</summary><pre>{example}</pre><p className="model-field-help">将命令、地址和凭据替换为实际值。SSE 服务可使用 type: "sse"；单服务配置需包含 id 或 name。</p></details>
      <div className="model-form-actions"><button type="button" className="secondary-button" disabled={pending} onClick={onClose}>关闭</button><button type="button" className="primary-button" disabled={pending || !configuration.trim()} onClick={() => void inspect()}>{operation === 'preview' ? <LoaderCircle size={14} className="spin" /> : <Check size={14} />}{operation === 'preview' ? '正在预览…' : '预览配置'}</button></div>
    </>}
  </section>;
}
