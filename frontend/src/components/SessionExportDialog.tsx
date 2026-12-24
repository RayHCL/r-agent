import { useEffect, useRef, useState } from 'react';
import { Check, Download, FileJson, FileText, LoaderCircle } from 'lucide-react';
import { Dialog } from './Dialog';
import { api, ApiError } from '../lib/api';
import type { SessionRecord } from '../lib/types';

export function SessionExportDialog({ session, onClose }: { session: SessionRecord; onClose: () => void }) {
  const [format, setFormat] = useState<'markdown' | 'json'>('markdown');
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  async function download() {
    if (busy) return;
    const controller = new AbortController(); request.current = controller;
    setBusy(true); setError(null); setDone(false);
    try {
      const blob = await api.exportSession(session.id, format, controller.signal);
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      const name = Array.from(session.title.replace(/[\x00-\x1f\x7f/\\:*?"<>|]/g, '_')).slice(0, 60).join('').replace(/^[ .]+|[ .]+$/g, '') || 'conversation';
      link.href = url; link.download = `${name}.${format === 'json' ? 'json' : 'md'}`;
      document.body.append(link);
      try { link.click(); } finally { link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000); }
      setDone(true);
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause instanceof ApiError ? cause.message : '导出失败，请稍后重试。');
    } finally { if (!controller.signal.aborted) setBusy(false); }
  }
  return <Dialog title="导出会话" onClose={onClose} className="session-export-dialog">
    <p className="export-session-title">{session.title}</p>
    <fieldset className="export-formats" disabled={busy}>
      <legend>选择文件格式</legend>
      {([{ value: 'markdown', title: 'Markdown', description: '方便阅读、整理和分享', Icon: FileText }, { value: 'json', title: 'JSON', description: '保留消息、运行状态和版本关系', Icon: FileJson }] as const).map(({ value, title, description, Icon }) => <label key={value} className={format === value ? 'selected' : ''}>
        <input type="radio" name="export-format" value={value} checked={format === value} onChange={() => { setFormat(value); setDone(false); }} />
        <Icon size={20} /><span><strong>{title}</strong><small>{description}</small></span>
      </label>)}
    </fieldset>
    <p className="export-description">包含全部已保存的对话版本及工具记录。附件仅保存文件信息，原文件请单独下载。JSON 目前用于保存记录，暂不支持导入恢复。</p>
    {session.active_run_id && <p className="export-description">任务正在运行，将导出下载时已保存的内容。</p>}
    {error && <p className="export-error" role="alert">{error}</p>}
    {done && <p className="export-success" role="status"><Check size={15} />已开始下载</p>}
    <footer><button className="secondary-button" onClick={onClose}>关闭</button><button className="primary-button" disabled={busy} onClick={() => void download()}>{busy ? <LoaderCircle size={15} className="spin" /> : <Download size={15} />}{busy ? '正在导出…' : '下载文件'}</button></footer>
  </Dialog>;
}
