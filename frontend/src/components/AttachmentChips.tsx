import { Download, FileText, LoaderCircle, RotateCcw, X } from 'lucide-react';
import { apiUrl } from '../lib/api';
import type { SessionFile } from '../lib/types';
import { attachmentSize, type PendingAttachment } from '../hooks/useAttachments';
import '../attachments.css';

function capability(file?: SessionFile): string {
  const extension = file?.path.split('.').pop()?.toLowerCase();
  if (extension === 'docx') return '支持读取 Word 正文和表格';
  if (extension === 'pdf') return '支持读取 PDF 文字层 · 扫描页可使用 OCR 工具';
  if (['png', 'jpg', 'jpeg', 'webp', 'bmp'].includes(extension ?? '')) return '图片文字可使用 OCR 工具 · 需启用 OCR';
  if (extension === 'xlsx') return '支持读取 Excel 工作表、公式和缓存值';
  if (extension === 'pptx') return '支持读取 PowerPoint 文字、表格和备注';
  return file?.readable_text ? '可读取文本' : '已保存，暂不支持内容解析';
}

export function SavedAttachments({ files, availableFileIds }: { files: SessionFile[]; availableFileIds?: ReadonlySet<string> }) {
  return <ul className="attachment-list saved-attachments" aria-label="消息附件">{files.map(file =>
    <li key={file.id} className="attachment-chip"><FileText size={18} /><span className="attachment-info">{availableFileIds && !availableFileIds.has(file.id) ? <><strong>{file.name}</strong><small>原文件已删除或不可用 · 历史记录保留</small></> : <><a href={apiUrl(`/sessions/${encodeURIComponent(file.session_id)}/files/${encodeURIComponent(file.id)}/content`)} download={file.name}><strong>{file.name}</strong><Download size={13} /></a><small>{attachmentSize(file.size_bytes)} · {capability(file)}</small></>}</span></li>
  )}</ul>;
}

export function PendingAttachments({ items, disabled, retryDisabled, onRemove, onRetry }: {
  items: PendingAttachment[]; disabled: boolean; retryDisabled: boolean; onRemove: (key: string) => void; onRetry: (key: string) => void;
}) {
  return <ul className="attachment-list pending-attachments" aria-label="待发送附件">{items.map(item =>
    <li className={`attachment-chip attachment-${item.status}`} key={item.key}>
      {item.status === 'uploading' ? <LoaderCircle className="spin" size={18} /> : <FileText size={18} />}
      <span className="attachment-info"><strong title={item.name}>{item.name}</strong><small role={item.status === 'error' ? 'alert' : 'status'}>{attachmentSize(item.size)} · {item.status === 'uploading' ? '正在上传…' : item.status === 'error' ? item.error : item.file?.readable_text ? '已上传 · 可读取文本' : capability(item.file)}</small></span>
      {item.status === 'error' && <button type="button" className="icon-button" aria-label={`重新上传 ${item.name}`} disabled={disabled || retryDisabled} onClick={() => onRetry(item.key)}><RotateCcw size={14} /></button>}
      <button type="button" className="icon-button" aria-label={`移除附件 ${item.name}`} title="从本次消息移除，已保存文件仍保留在会话工作区" disabled={disabled} onClick={() => onRemove(item.key)}><X size={14} /></button>
    </li>
  )}</ul>;
}
