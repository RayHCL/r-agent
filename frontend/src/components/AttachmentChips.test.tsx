import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { PendingAttachments, SavedAttachments } from './AttachmentChips';
import type { SessionFile } from '../lib/types';

const word: SessionFile = {
  id: 'file1', session_id: 's1', name: '会议纪要.DOCX', path: 'uploads/file1/会议纪要.DOCX',
  size_bytes: 38000, content_type: 'application/octet-stream', sha256: 'digest',
  readable_text: false, created_at: '2026-10-27T00:00:00Z',
};

describe('Word attachment capability', () => {
  it('shows current Word support for a historical binary attachment without changing its record', () => {
    render(<SavedAttachments files={[word]} />);
    expect(screen.getByText(/支持读取 Word 正文和表格/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: word.name })).toHaveAttribute('download', word.name);
    expect(screen.queryByText(/暂不支持内容解析/)).not.toBeInTheDocument();
    expect(word.readable_text).toBe(false);
  });
  it('shows Word support after uploading while keeping PDF OCR limitations clear', () => {
    render(<PendingAttachments items={[
      { key: 'one', name: word.name, size: word.size_bytes, status: 'ready', file: word },
      { key: 'two', name: '报告.pdf', size: 42, status: 'ready', file: { ...word, id: 'f2', name: '报告.pdf', path: 'uploads/f2/报告.pdf' } },
    ]} disabled={false} retryDisabled={false} onRemove={vi.fn()} onRetry={vi.fn()} />);
    expect(screen.getByText(/支持读取 Word 正文和表格/)).toBeInTheDocument();
    expect(screen.getByText(/扫描页可使用 OCR 工具/)).toBeInTheDocument();
  });
  it.each([
    ['xlsx', '支持读取 Excel 工作表、公式和缓存值'],
    ['pptx', '支持读取 PowerPoint 文字、表格和备注'],
    ['png', '图片文字可使用 OCR 工具 · 需启用 OCR'],
    ['xls', '已保存，暂不支持内容解析'],
  ])('shows current %s capabilities for saved and pending binary files', (extension, label) => {
    const file = { ...word, name: `文件.${extension}`, path: `uploads/f/文件.${extension.toUpperCase()}` };
    render(<><SavedAttachments files={[file]} /><PendingAttachments items={[
      { key: 'one', name: file.name, size: file.size_bytes, status: 'ready', file },
    ]} disabled={false} retryDisabled={false} onRemove={vi.fn()} onRetry={vi.fn()} /></>);
    expect(screen.getAllByText(new RegExp(label))).toHaveLength(2);
  });
});
