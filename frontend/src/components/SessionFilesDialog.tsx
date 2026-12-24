import { useEffect, useState } from 'react';
import { Download, Eye, FileText, FolderOpen, LoaderCircle, RefreshCw, Trash2, X } from 'lucide-react';
import { Dialog } from './Dialog';
import { api, ApiError } from '../lib/api';
import type { SessionFile, SessionFiles } from '../lib/types';
import { attachmentSize } from '../hooks/useAttachments';
import '../session-files.css';

const imageTypes: Record<string, string> = { png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp', bmp: 'image/bmp' };
function FilePreview({ file }: { file: SessionFile }) {
  const [preview, setPreview] = useState<{ text?: string; image?: string; error?: string } | null>(null);
  const imageType = imageTypes[file.name.split('.').pop()?.toLowerCase() ?? ''];
  const supported = file.readable_text || !!imageType;
  useEffect(() => {
    if (!supported) return;
    const controller = new AbortController();
    let url: string | undefined;
    void api.sessionFileContent(file.session_id, file.id, controller.signal).then(async blob => {
      if (controller.signal.aborted) return;
      if (file.readable_text) {
        const text = await blob.slice(0, 128 * 1024).text();
        if (!controller.signal.aborted) setPreview({ text });
      } else {
        url = URL.createObjectURL(blob.slice(0, blob.size, imageType));
        setPreview({ image: url });
      }
    }).catch(error => {
      if (!controller.signal.aborted) setPreview({ error: error instanceof ApiError ? error.message : '无法预览文件，请重试。' });
    });
    return () => { controller.abort(); if (url) URL.revokeObjectURL(url); };
  }, [file, imageType, supported]);
  return <div className="file-preview">
    <dl><div><dt>类型</dt><dd>{file.content_type}</dd></div><div><dt>大小</dt><dd>{attachmentSize(file.size_bytes)}（{file.size_bytes.toLocaleString()} 字节）</dd></div><div><dt>上传时间</dt><dd>{new Date(file.created_at).toLocaleString('zh-CN')}</dd></div></dl>
    {!supported ? <p className="field-help">此格式暂不支持在线预览，可以下载后查看。</p> : !preview ? <p role="status">正在加载预览…</p> : preview.error ? <p role="alert" className="field-error">{preview.error}</p> : preview.image ? <img src={preview.image} alt={file.name} onError={() => setPreview({ error: '图片无法预览，可以下载后查看。' })} /> : <><pre>{preview.text || '（空文件）'}</pre>{file.size_bytes > 128 * 1024 && <p className="field-help">仅预览前 128 KiB，下载可查看完整内容。</p>}</>}
  </div>;
}

export function SessionFilesDialog({ data, loading, error, deleting, disabledReason, onRefresh, onDelete, onClose }: {
  data: SessionFiles | null; loading: boolean; error: string | null; deleting: string | null;
  disabledReason: string | null; onRefresh: () => void; onDelete: (file: SessionFile) => Promise<boolean>; onClose: () => void;
}) {
  const [confirm, setConfirm] = useState<string | null>(null);
  const [view, setView] = useState<string | null>(null);
  const [downloading, setDownloading] = useState<string | null>(null);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const download = async (file: SessionFile) => {
    setDownloading(file.id); setDownloadError(null);
    try {
      const blob = await api.sessionFileContent(file.session_id, file.id);
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a'); link.href = url; link.download = file.name;
      document.body.append(link); link.click(); link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (cause) { setDownloadError(cause instanceof ApiError ? cause.message : '下载失败，请稍后重试。'); }
    finally { setDownloading(null); }
  };
  const remove = async (file: SessionFile) => {
    setNotice(null);
    if (await onDelete(file)) { setConfirm(null); setNotice(`已删除 ${file.name}`); if (view === file.id) setView(null); }
  };
  return <Dialog title="会话文件" onClose={onClose}><div className="session-files">
    <p className="dialog-description">管理当前会话已上传的文件，包括尚未发送的附件。</p>
    {data && <section className="file-usage" aria-label="上传文件空间占用"><div><strong>{attachmentSize(data.usage.used_bytes)}<span> / {attachmentSize(data.usage.max_bytes)}</span></strong><span>{data.usage.file_count} / {data.usage.max_files} 个文件</span></div><progress aria-label="已用空间" value={data.usage.used_bytes} max={data.usage.max_bytes} /><small>统计上传原文件及未完成上传的预留空间，不含历史消息。</small></section>}
    {!!data?.uploading_ids?.length && <p className="file-readonly" role="status">有未完成的上传，占用额度已保留。请清理对应文件后重新上传。</p>}
    {(!!data?.unmanaged_files?.length || data?.unmanaged_scan_incomplete) && <details className="file-readonly"><summary>未登记文件：{data?.unmanaged_files?.length ?? 0} 个，{attachmentSize((data?.unmanaged_files ?? []).reduce((sum, file) => sum + file.size_bytes, 0))}{data?.unmanaged_scan_incomplete && '（扫描未完整）'}</summary><p>以下文件尚未计入上传额度，请在会话工作区核对。系统会保留它们。</p><ul>{data?.unmanaged_files?.map(file => <li key={file.path}>{file.path} · {attachmentSize(file.size_bytes)}</li>)}</ul></details>}
    <div className="file-list-heading"><strong>已上传文件{data ? ` · ${data.items.length}` : ''}</strong><button className="text-icon-button" disabled={loading || !!deleting} onClick={onRefresh}><RefreshCw size={14} className={loading ? 'spin' : undefined} />刷新</button></div>
    {disabledReason && <p className="file-readonly" role="status">{disabledReason}仍可查看和下载。</p>}
    {(error || downloadError) && <p className="field-error" role="alert">{error || downloadError}</p>}
    {notice && <p className="file-notice" role="status">{notice}</p>}
    {loading && !data && <p className="file-empty" role="status"><LoaderCircle size={24} className="spin" />正在加载文件…</p>}
    {data && !data.items.length && <div className="file-empty"><FolderOpen size={36} /><strong>还没有上传文件</strong><span>使用消息输入框旁的附件按钮上传。</span></div>}
    {!!data?.items.length && <ul className="managed-files" aria-label="已上传文件">{[...data.items].reverse().map(file => {
      const unfinished = data.uploading_ids?.includes(file.id);
      const pending = data.deleting_ids.includes(file.id) || unfinished;
      return <li key={file.id}><div className="managed-file-row"><span className="managed-file-icon"><FileText size={22} /></span><div className="managed-file-info"><strong title={file.name}>{file.name}</strong><small>{attachmentSize(file.size_bytes)} · {new Date(file.created_at).toLocaleString('zh-CN')}{unfinished ? ' · 上传未完成' : pending && ' · 删除未完成'}</small></div><div className="managed-file-actions">
        <button className="icon-button" aria-label={`查看 ${file.name}`} title="查看文件" disabled={pending || deleting === file.id} aria-expanded={view === file.id} onClick={() => setView(view === file.id ? null : file.id)}>{view === file.id ? <X size={16} /> : <Eye size={16} />}</button>
        <button className="icon-button" aria-label={`下载 ${file.name}`} title="下载文件" disabled={pending || !!downloading || deleting === file.id} onClick={() => void download(file)}>{downloading === file.id ? <LoaderCircle className="spin" size={16} /> : <Download size={16} />}</button>
        <button className="icon-button file-delete" aria-label={`${unfinished ? '清理未完成上传' : pending ? '重试删除' : '删除'} ${file.name}`} title={disabledReason || '删除文件'} disabled={!!disabledReason || !!deleting || loading || downloading === file.id} onClick={() => { setConfirm(file.id); setNotice(null); }}><Trash2 size={16} /></button>
      </div></div>
      {confirm === file.id && <div className="file-delete-confirm" role="group" aria-label={`确认删除 ${file.name}`}><p>删除「{file.name}」？原文件将无法恢复，历史消息及已有分析结果仍保留。</p><div><button className="secondary-button" disabled={!!deleting} onClick={() => setConfirm(null)}>取消</button><button className="danger-button" disabled={!!disabledReason || !!deleting || loading} onClick={() => void remove(file)}>{deleting === file.id ? '正在删除…' : '确认删除'}</button></div></div>}
      {view === file.id && !pending && <FilePreview key={file.id} file={file} />}
    </li>; })}</ul>}
  </div></Dialog>;
}
