import { useEffect, useRef, useState } from 'react';
import { BookOpen, CircleAlert, FileText, LoaderCircle, Plus, RefreshCw, Trash2, Upload } from 'lucide-react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { Dialog } from './Dialog';
import { MAX_SKILL_UPLOAD_BYTES, skillSettingsApi, skillSettingsError, type SkillDetail, type SkillResource, type SkillSummary } from '../lib/skillSettings';
import '../model-settings.css';
import '../skill-settings.css';

function readText(file: File): Promise<string> {
  return new Promise((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(String(reader.result)); reader.onerror = () => reject(new Error('read')); reader.readAsText(file); });
}
function Markdown({ children }: { children: string }) {
  return <div className="skill-markdown"><ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml components={{
    a: ({ children, href }) => <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>,
    img: ({ alt }) => <span className="field-help">[图片：{alt || '资源图片'}]</span>,
  }}>{children}</ReactMarkdown></div>;
}
export function SkillSettings({ onClose, onSaved }: { onClose: () => void; onSaved: () => Promise<void> }) {
  const [items, setItems] = useState<SkillSummary[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<SkillDetail | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState<string | null>(null);
  const [enableImport, setEnableImport] = useState(false);
  const [loading, setLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [resourceLoading, setResourceLoading] = useState(false);
  const [resourcePath, setResourcePath] = useState<string | null>(null);
  const [resource, setResource] = useState<SkillResource | null>(null);
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  const [confirm, setConfirm] = useState<'delete' | 'toggle' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const mounted = useRef(false);
  const inFlight = useRef(false);
  const identity = useRef(selectedId); identity.current = selectedId;

  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => {
    const controller = new AbortController(); setLoading(true);
    void skillSettingsApi.list(controller.signal).then(result => {
      if (controller.signal.aborted) return;
      setItems(result);
      setSelectedId(current => current && result.some(item => item.id === current) ? current : null);
    }).catch(cause => { if (!controller.signal.aborted) setError(skillSettingsError(cause)); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [revision]);
  useEffect(() => {
    const controller = new AbortController(); setDetail(null); setConfirm(null); setResourcePath(null); setResource(null);
    setDetailLoading(Boolean(selectedId));
    if (selectedId) void skillSettingsApi.get(selectedId, controller.signal).then(result => {
      if (!controller.signal.aborted) setDetail(result);
    }).catch(cause => { if (!controller.signal.aborted) setError(skillSettingsError(cause)); })
      .finally(() => { if (!controller.signal.aborted) setDetailLoading(false); });
    return () => controller.abort();
  }, [selectedId, revision]);
  useEffect(() => {
    let current = true; setPreview(null);
    if (file?.name === 'SKILL.md' && file.size <= 64 * 1024) void readText(file).then(text => { if (current) setPreview(text); }).catch(() => { if (current) setError('无法读取文件，请重新选择。'); });
    return () => { current = false; };
  }, [file]);
  useEffect(() => {
    const controller = new AbortController(); setResource(null); setResourceLoading(Boolean(resourcePath));
    if (selectedId && resourcePath) void skillSettingsApi.resource(selectedId, resourcePath, controller.signal).then(result => { if (!controller.signal.aborted) setResource(result); })
      .catch(cause => { if (!controller.signal.aborted) setError(skillSettingsError(cause)); })
      .finally(() => { if (!controller.signal.aborted) setResourceLoading(false); });
    return () => controller.abort();
  }, [selectedId, resourcePath]);
  function choose(id: string | null) { if (inFlight.current) return; setSelectedId(id); setError(null); setNotice(null); setConfirm(null); }
  async function changed(message: string) {
    if (!mounted.current) return;
    setNotice(message);
    try { await onSaved(); } catch { if (mounted.current) setError('操作已保存，但会话中的 Skill 列表刷新失败。请点击“重新加载”。'); }
  }
  async function mutate(action: 'import' | 'toggle' | 'delete') {
    if (inFlight.current || loading || (action !== 'import' && !detail)) return;
    if (action === 'import' && (!file || file.size > MAX_SKILL_UPLOAD_BYTES || !(file.name === 'SKILL.md' || /.+\.zip$/i.test(file.name)))) { setError('请选择 SKILL.md 或 ZIP 文件，文件大小不超过 1 MiB。'); return; }
    inFlight.current = true; setBusy(true); setError(null); setNotice(null);
    const id = selectedId;
    try {
      if (action === 'import' && file) {
        const imported = await skillSettingsApi.import(file, enableImport);
        if (!mounted.current) return;
        setItems(previous => [...previous.filter(item => item.id !== imported.id), imported]); setSelectedId(imported.id); setFile(null); setEnableImport(false);
        await changed('Skill 已导入。启用后可以在会话的运行设置中选择。');
      } else if (action === 'toggle' && id && detail) {
        const updated = await skillSettingsApi.update(id, !detail.enabled);
        if (!mounted.current) return;
        setItems(previous => previous.map(item => item.id === id ? updated : item));
        if (identity.current === id) setDetail(previous => previous && ({ ...previous, ...updated }));
        await changed(updated.enabled ? 'Skill 已启用，可在会话中选择。' : 'Skill 已禁用，并从会话的默认选择中移除；已开始的运行继续使用原快照。');
      } else if (action === 'delete' && id) {
        await skillSettingsApi.remove(id);
        if (!mounted.current) return;
        setItems(previous => previous.filter(item => item.id !== id)); setSelectedId(null); setFile(null);
        await changed('Skill 已删除。已开始的运行和历史记录仍保留原快照。');
      }
      if (mounted.current) setConfirm(null);
    } catch (cause) { if (mounted.current) setError(skillSettingsError(cause)); }
    finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  }
  async function reload() {
    if (inFlight.current) return;
    setError(null); setRevision(value => value + 1);
    try { await onSaved(); } catch { if (mounted.current) setError('会话中的 Skill 列表刷新失败，请稍后重试。'); }
  }
  return <Dialog title="Skill 管理" onClose={onClose}><div className="model-settings skill-settings">
    <p className="model-settings-intro">模型先查看所选 Skill 的名称与描述，需要时再加载任务说明和参考文本。使用 Skill 需要支持工具调用的模型。包内脚本仅作为资源保存，不自动执行。</p>
    {error && <div className="model-settings-error" role="alert"><CircleAlert size={15} />{error}</div>}
    {notice && <div className="model-settings-notice" role="status">{notice}</div>}
    <div className="model-settings-layout"><aside className="model-settings-list" aria-label="已安装 Skill">
      <button className="model-add-button" disabled={busy} onClick={() => choose(null)}><Plus size={14} />导入 Skill</button>
      {items.map(item => <button className={`model-list-item ${selectedId === item.id ? 'selected' : ''}`} key={item.id} disabled={busy} onClick={() => choose(item.id)}><BookOpen size={15} /><span><strong>{item.name}</strong><small>{item.enabled ? '已启用' : '已禁用'} · {item.files.length} 个文件</small></span></button>)}
      {loading && <p className="model-list-empty" role="status"><LoaderCircle size={14} className="spin" />加载 Skill 列表…</p>}
      {!loading && !items.length && <p className="model-list-empty">还没有导入 Skill。</p>}
      <button className="model-reload-button" disabled={busy || loading} onClick={() => void reload()}><RefreshCw size={12} /> 重新加载</button>
    </aside><section className="model-config-form">
      {selectedId ? detailLoading ? <p role="status">正在读取 Skill…</p> : detail ? <>
        <div className="model-form-heading"><BookOpen size={17} /><h3>{detail.name}</h3><span>{detail.enabled ? '已启用' : '已禁用'}</span></div>
        <p className="skill-description">{detail.description}</p>
        <details className="skill-source"><summary>元数据与导入记录</summary><dl><dt>标识</dt><dd>{detail.id}</dd><dt>导入时间</dt><dd>{detail.created_at}</dd><dt>内容摘要</dt><dd>{detail.digest}</dd></dl><pre>{JSON.stringify(detail.metadata, null, 2)}</pre></details>
        <h4 className="field-label">任务说明</h4><Markdown>{detail.instructions}</Markdown>
        <details className="skill-source"><summary>查看 SKILL.md 原文</summary><pre>{detail.content}</pre></details>
        <h4 className="field-label">包内资源（{detail.files.length}）</h4><div className="skill-files">{detail.files.map(entry => <button key={entry.path} disabled={busy} aria-pressed={resourcePath === entry.path} onClick={() => setResourcePath(entry.path)}><FileText size={13} /><span>{entry.path}</span><small>{entry.kind === 'text' ? '文本' : '二进制'} · {entry.size} B</small></button>)}</div>
        {resourceLoading && <p role="status">正在读取资源…</p>}
        {resource && <section className="skill-resource" aria-label="资源内容"><h4>{resource.path}</h4>{resource.kind === 'text' ? <pre>{resource.content}</pre> : <p className="field-help">二进制资源，{resource.size} 字节。已保存于 Skill 包中。</p>}</section>}
        {confirm && <div className="model-delete-confirm" role="group" aria-label="确认 Skill 操作"><p>{confirm === 'delete' ? `删除 ${detail.name}？会话的默认选择也会移除它。` : `${detail.enabled ? '禁用' : '启用'} ${detail.name}？${detail.enabled ? '会话的默认选择也会移除它。' : '启用后仍需在会话中手动选择。'}`}</p><div><button className="secondary-button" disabled={busy} onClick={() => setConfirm(null)}>取消</button><button className="model-danger-button" disabled={busy} onClick={() => void mutate(confirm)}>{busy ? '正在保存…' : '确认操作'}</button></div></div>}
        <div className="model-form-actions"><button className="model-delete-button" disabled={busy} onClick={() => setConfirm('delete')}><Trash2 size={13} />删除 Skill</button><button className="secondary-button" disabled={busy} onClick={() => setConfirm('toggle')}>{detail.enabled ? '禁用 Skill' : '启用 Skill'}</button></div>
      </> : <p className="field-help">无法读取详情，请重新加载。</p> : <>
        <div className="model-form-heading"><Upload size={17} /><h3>导入 Skill</h3></div>
        <label className="model-field">选择 Skill 文件<input type="file" accept=".md,.zip" disabled={busy || loading} onChange={event => { setFile(event.target.files?.[0] || null); setError(null); }} /><small>支持 SKILL.md 或包含一个 Skill 的 ZIP。上传不超过 1 MiB；SKILL.md 不超过 64 KiB；ZIP 解压不超过 4 MiB、128 个文件、每个文件 256 KiB。</small></label>
        <p className="field-help">SKILL.md 需要 YAML 头部的 name 和 description，以及任务说明正文。name 使用小写字母、数字和连字符。同名 Skill 不会被覆盖。</p>
        {file && <p className="skill-file-selection" role="status">已选择 {file.name} · {file.size} 字节</p>}
        {preview !== null && <details className="skill-source" open><summary>导入预览</summary><pre>{preview}</pre></details>}
        {file?.name.toLowerCase().endsWith('.zip') && <p className="field-help">ZIP 内容会在后端校验，导入后可逐个查看包内资源。</p>}
        <label className="model-check"><input type="checkbox" checked={enableImport} disabled={busy} onChange={event => setEnableImport(event.target.checked)} />导入后启用</label>
        <div className="model-form-actions"><button className="primary-button" disabled={!file || busy || loading} onClick={() => void mutate('import')}>{busy ? <LoaderCircle size={14} className="spin" /> : <Upload size={14} />}{busy ? '正在导入…' : '保存导入'}</button></div>
      </>}
    </section></div>
  </div></Dialog>;
}
