import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { SkillSettings } from './SkillSettings';
import { ApiError } from '../lib/api';
import { skillSettingsApi, type SkillDetail, type SkillResource } from '../lib/skillSettings';
vi.mock('../lib/skillSettings', async importOriginal => {
  const actual = await importOriginal<typeof import('../lib/skillSettings')>();
  return { ...actual, skillSettingsApi: Object.fromEntries(Object.keys(actual.skillSettingsApi).map(key => [key, vi.fn()])) };
});
const api = vi.mocked(skillSettingsApi);
const saved: SkillDetail = {
  id: 'research', name: 'research', description: '整理参考资料', enabled: false, digest: 'abc', created_at: '2026-10-27', updated_at: '2026-10-27',
  files: [{ path: 'SKILL.md', kind: 'text', size: 100 }, { path: 'references/guide.md', kind: 'text', size: 30 }, { path: 'assets/chart.png', kind: 'binary', size: 5 }],
  content: '---\nname: research\ndescription: 整理参考资料\n---\n# 工作流程\n\n**核对引用**', instructions: '# 工作流程\n\n**核对引用**', metadata: { name: 'research', description: '整理参考资料' },
};
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>(done => { resolve = done; }); return { promise, resolve }; }
function mount() { const onSaved = vi.fn().mockResolvedValue(undefined); return { ...render(<SkillSettings onClose={vi.fn()} onSaved={onSaved} />), onSaved }; }
async function select() { fireEvent.click(await screen.findByRole('button', { name: /research.*已禁用/ })); await screen.findByRole('heading', { name: '工作流程' }); }
beforeAll(() => Object.defineProperty(HTMLDialogElement.prototype, 'showModal', { configurable: true, value(this: HTMLDialogElement) { this.open = true; } }));
beforeEach(() => {
  vi.resetAllMocks(); api.list.mockResolvedValue([saved]); api.get.mockResolvedValue(saved); api.import.mockResolvedValue(saved);
  api.update.mockResolvedValue({ ...saved, enabled: true }); api.remove.mockResolvedValue(undefined);
  api.resource.mockResolvedValue({ path: 'references/guide.md', kind: 'text', size: 30, content: '仅作为文本展示 <script>bad()</script>', base64: null });
});
describe('Skill management', () => {
  it('previews SKILL.md before import, defaults to disabled, and refreshes the session catalog', async () => {
    api.list.mockResolvedValue([]); const { onSaved } = mount();
    await waitFor(() => expect(screen.getByLabelText(/选择 Skill 文件/)).toBeEnabled());
    const file = new File([saved.content], 'SKILL.md', { type: 'text/markdown' });
    fireEvent.change(screen.getByLabelText(/选择 Skill 文件/), { target: { files: [file] } });
    await screen.findByText('导入预览'); expect(screen.getByText(/name: research/, { selector: 'pre' })).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: '导入后启用' })).not.toBeChecked();
    fireEvent.click(screen.getByRole('button', { name: '保存导入' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce()); expect(api.import).toHaveBeenCalledWith(file, false);
    expect(await screen.findByRole('heading', { name: '工作流程' })).toBeInTheDocument();
  });
  it('imports ZIP with explicit enable and prevents duplicate requests while pending', async () => {
    api.list.mockResolvedValue([]); const pending = deferred<SkillDetail>(); api.import.mockReturnValue(pending.promise); mount();
    await waitFor(() => expect(screen.getByLabelText(/选择 Skill 文件/)).toBeEnabled());
    const file = new File(['zip'], 'research.zip'); fireEvent.change(screen.getByLabelText(/选择 Skill 文件/), { target: { files: [file] } });
    fireEvent.click(screen.getByRole('checkbox', { name: '导入后启用' }));
    const button = screen.getByRole('button', { name: '保存导入' }); fireEvent.click(button); fireEvent.click(button);
    expect(api.import).toHaveBeenCalledOnce(); expect(api.import).toHaveBeenCalledWith(file, true);
    expect(screen.getByRole('button', { name: '正在导入…' })).toBeDisabled();
    await act(async () => pending.resolve(saved));
  });
  it('rejects unsupported or oversized uploads before sending them', async () => {
    mount(); await waitFor(() => expect(screen.getByLabelText(/选择 Skill 文件/)).toBeEnabled());
    for (const file of [new File(['bad'], 'script.js'), new File(['bad'], 'skill.md'), new File([new Uint8Array(1024 * 1024 + 1)], 'big.zip')]) {
      fireEvent.change(screen.getByLabelText(/选择 Skill 文件/), { target: { files: [file] } }); fireEvent.click(screen.getByRole('button', { name: '保存导入' }));
      expect(await screen.findByRole('alert')).toHaveTextContent('不超过 1 MiB');
    }
    expect(api.import).not.toHaveBeenCalled();
  });
  it('renders instructions, metadata, raw text and resources safely without executing HTML or loading images', async () => {
    api.get.mockResolvedValue({ ...saved, instructions: `${saved.instructions}\n\n<script>bad()</script>\n\n![hidden](https://example.test/pixel.png)\n\n[危险](javascript:alert(1))` });
    mount(); await select(); expect(screen.getByText('核对引用', { selector: 'strong' })).toBeInTheDocument();
    expect(document.querySelector('.skill-markdown script')).toBeNull(); expect(document.querySelector('.skill-markdown img')).toBeNull();
    expect(screen.getByText('危险').getAttribute('href')).not.toContain('javascript:');
    expect(screen.getByText('abc', { selector: 'dd' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /references\/guide.md/ }));
    const region = await screen.findByRole('region', { name: '资源内容' }); await waitFor(() => expect(region).toHaveTextContent('<script>bad()</script>'));
    expect(within(region).getByText(/仅作为文本展示/).tagName).toBe('PRE'); expect(document.querySelector('.skill-resource script')).toBeNull();
    expect(api.resource).toHaveBeenCalledWith('research', 'references/guide.md', expect.any(AbortSignal));
  });
  it('confirms toggle and deletion, updates the saved status, and reports refresh errors without losing the saved result', async () => {
    const { onSaved } = mount(); await select();
    fireEvent.click(screen.getByRole('button', { name: '启用 Skill' })); expect(api.update).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '确认操作' })); await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    expect(api.update).toHaveBeenCalledWith('research', true); await screen.findByRole('button', { name: '禁用 Skill' });
    onSaved.mockRejectedValue(new Error('offline')); api.update.mockResolvedValue(saved);
    fireEvent.click(screen.getByRole('button', { name: '禁用 Skill' })); fireEvent.click(screen.getByRole('button', { name: '确认操作' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('操作已保存'); expect(screen.getByRole('button', { name: '启用 Skill' })).toBeInTheDocument();
    onSaved.mockResolvedValue(undefined); fireEvent.click(screen.getByRole('button', { name: '删除 Skill' })); expect(api.remove).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '确认操作' })); await waitFor(() => expect(api.remove).toHaveBeenCalledWith('research'));
    await screen.findByText('Skill 已删除。已开始的运行和历史记录仍保留原快照。'); expect(screen.getByLabelText(/选择 Skill 文件/)).toBeInTheDocument();
  });
  it('preserves chosen files on duplicate-name errors and hides raw backend diagnostics', async () => {
    api.import.mockRejectedValue(new ApiError('secret-server-path', 409, 'skill_exists')); mount();
    await waitFor(() => expect(screen.getByLabelText(/选择 Skill 文件/)).toBeEnabled());
    const file = new File(['zip'], 'research.zip'); fireEvent.change(screen.getByLabelText(/选择 Skill 文件/), { target: { files: [file] } });
    fireEvent.click(screen.getByRole('button', { name: '保存导入' })); expect(await screen.findByRole('alert')).toHaveTextContent('同名');
    expect(screen.getByText(/已选择 research.zip/)).toBeInTheDocument(); expect(document.body.textContent).not.toContain('secret-server-path');
  });
  it('ignores late detail and resource responses when another Skill is selected', async () => {
    const second = { ...saved, id: 'second', name: 'second', instructions: '# 第二个 Skill', content: 'second' };
    api.list.mockResolvedValue([saved, second]); const pending = deferred<SkillDetail>(); api.get.mockReturnValueOnce(pending.promise).mockResolvedValue(second);
    mount(); fireEvent.click(await screen.findByRole('button', { name: /research.*已禁用/ }));
    fireEvent.click(screen.getByRole('button', { name: /second.*已禁用/ })); await screen.findByRole('heading', { name: '第二个 Skill' });
    await act(async () => pending.resolve(saved)); expect(screen.queryByRole('heading', { name: '工作流程' })).not.toBeInTheDocument();
    const resource = deferred<SkillResource>(); api.resource.mockReturnValueOnce(resource.promise);
    fireEvent.click(screen.getByRole('button', { name: /references\/guide.md/ })); fireEvent.click(screen.getByRole('button', { name: '导入 Skill' }));
    await act(async () => resource.resolve({ path: 'references/guide.md', content: '过期资源', size: 4, kind: 'text', base64: null }));
    expect(screen.queryByText('过期资源')).not.toBeInTheDocument();
  });
});
