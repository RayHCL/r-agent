import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import App from './App';
import { useAgentWorkspace } from './hooks/useAgentWorkspace';
import { api, ApiError } from './lib/api';
import type { SessionFile, SessionRecord } from './lib/types';

vi.mock('./hooks/useAgentWorkspace', () => ({ useAgentWorkspace: vi.fn() }));
vi.mock('./lib/api', async original => {
  const actual = await original<typeof import('./lib/api')>();
  return { ...actual, api: { ...actual.api, listToolApprovals: vi.fn(), searchSessions: vi.fn(), contextUsage: vi.fn(), uploadSessionFile: vi.fn(), listSessionFiles: vi.fn(), deleteSessionFile: vi.fn(), sessionFileContent: vi.fn() } };
});
vi.mock('./components/ModelSettings', () => ({
  ModelSettings: ({ onClose, onSaved }: { onClose: () => void; onSaved: (id?: string) => Promise<void> }) =>
    <div role="dialog" aria-label="模型配置"><button onClick={() => void onSaved('saved-model')}>保存测试模型</button><button onClick={onClose}>关闭模型配置</button></div>,
}));
vi.mock('./components/MCPSettings', () => ({
  MCPSettings: ({ onClose, onSaved }: { onClose: () => void; onSaved: () => Promise<void> }) =>
    <div role="dialog" aria-label="MCP 管理"><button onClick={() => void onSaved()}>保存测试 MCP</button><button onClick={onClose}>关闭 MCP 管理</button></div>,
}));
vi.mock('./components/SkillSettings', () => ({
  SkillSettings: ({ onClose, onSaved }: { onClose: () => void; onSaved: () => Promise<void> }) =>
    <div role="dialog" aria-label="Skill 管理"><button onClick={() => void onSaved()}>保存测试 Skill</button><button onClick={onClose}>关闭 Skill 管理</button></div>,
}));
const useWorkspace = vi.mocked(useAgentWorkspace);
type Workspace = ReturnType<typeof useAgentWorkspace>;
let workspace: Workspace;
const session: SessionRecord = {
  id: 'session-one', title: '测试会话', status: 'active', active_run_id: null,
  last_message_sequence: 0, created_at: '2026-10-26T00:00:00Z', updated_at: '2026-10-26T00:00:00Z',
};
const savedFile: SessionFile = { id: 'file-one', session_id: session.id, name: 'notes.txt', path: 'uploads/file-one/notes.txt', size_bytes: 5, content_type: 'text/plain', sha256: 'hash', readable_text: true, created_at: session.created_at };
function chooseFile(file = new File(['hello'], 'notes.txt', { type: 'text/plain' })) {
  fireEvent.change(screen.getByLabelText('选择上传文件'), { target: { files: [file] } });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

beforeAll(() => {
  // jsdom has no dialog top layer; preserve the same open/closed DOM semantics.
  Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
    configurable: true, value(this: HTMLDialogElement) { this.open = true; },
  });
});

beforeEach(() => {
  localStorage.clear();
  vi.resetAllMocks();
  vi.mocked(api.listToolApprovals).mockResolvedValue([]);
  vi.mocked(api.contextUsage).mockResolvedValue({ session_id: session.id, model: 'local-test', active_run_id: null, estimated: true, input_tokens: 4200, context_window_tokens: 128000, output_reserved_tokens: 1024, message_count: 12, breakdown: { instructions: 200, messages: 2000, tool_results: 1500, tool_definitions: 500 } });
  vi.mocked(api.uploadSessionFile).mockResolvedValue(savedFile);
  vi.mocked(api.listSessionFiles).mockResolvedValue({ items: [savedFile], deleting_ids: [], usage: { used_bytes: 5, file_count: 1, max_bytes: 104857600, max_files: 100 } });
  workspace = {
    sessions: [session], sessionStatus: 'active', setSessionStatus: vi.fn(), sessionsLoading: false,
    sessionsHasMore: false, loadMoreSessions: vi.fn().mockResolvedValue(undefined),
    selectedSessionId: session.id, selectedSession: session, selectSession: vi.fn(),
    createSession: vi.fn().mockResolvedValue(undefined), ensureUploadSession: vi.fn().mockResolvedValue(session), renameSession: vi.fn().mockResolvedValue(true),
    pinSession: vi.fn().mockResolvedValue(true), pinningSessions: [],
    archiveSession: vi.fn().mockResolvedValue(undefined), loading: false,
    models: [{ id: 'local-test', protocol: 'openai_chat', available: true, supports_streaming: true, supports_tools: true, supported_options: [] }],
    skills: [], skillsLoading: false, skillsReady: true, savingSkills: false, setSessionSkills: vi.fn().mockResolvedValue(true), reloadSkills: vi.fn().mockResolvedValue(undefined),
    tools: [{ name: 'echo', description: 'Return input', parameters: { type: 'object' } }],
    messages: [], runs: [], runsHasMore: false, loadMoreRuns: vi.fn().mockResolvedValue(undefined),
    selectedRunId: null, selectRun: vi.fn(), run: null, view: null, connection: 'idle',
    error: null, clearError: vi.fn(), sending: false, stopping: false,
    send: vi.fn().mockResolvedValue(true), stop: vi.fn().mockResolvedValue(undefined), reconnect: vi.fn(),
    reloadModels: vi.fn().mockResolvedValue(undefined), reloadTools: vi.fn().mockResolvedValue(undefined), refresh: vi.fn().mockResolvedValue(undefined), pendingSubmission: null, submissionSessionId: null,
    retrySubmission: vi.fn().mockResolvedValue(true), isHistoricalRun: false,
  };
  useWorkspace.mockImplementation(() => workspace);
});

describe('chat attachments', () => {
  it.each(['ctrlKey', 'metaKey'] as const)('keeps the %s new-session shortcut in sync with the disabled button', async (modifier) => {
    workspace = { ...workspace, sending: true };
    const { rerender } = render(<App />);
    expect(screen.getByRole('button', { name: /新建会话/ })).toBeDisabled();
    fireEvent.keyDown(window, { key: 'k', [modifier]: true });
    expect(workspace.createSession).not.toHaveBeenCalled();
    workspace = { ...workspace, sending: false }; rerender(<App />);
    fireEvent.keyDown(window, { key: 'K', [modifier]: true });
    expect(workspace.createSession).toHaveBeenCalledTimes(1);
  });

  it('keeps current-session context usage visible above the composer', async () => {
    render(<App />);
    await waitFor(() => expect(screen.getByText('约 4,200')).toBeInTheDocument());
    expect(screen.getByText('3.3%')).toBeInTheDocument();
    expect(api.contextUsage).toHaveBeenCalledWith(session.id, { model: 'local-test', tools: ['echo'] }, expect.any(AbortSignal));
  });
  it('blocks sending while uploading and sends attachment IDs with the draft', async () => {
    const pending = deferred<SessionFile>(); vi.mocked(api.uploadSessionFile).mockReturnValue(pending.promise);
    render(<App />);
    fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '帮我看下' } });
    chooseFile();
    await waitFor(() => expect(screen.getByText(/正在上传/)).toBeInTheDocument());
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
    await act(async () => pending.resolve(savedFile));
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    await waitFor(() => expect(workspace.send).toHaveBeenCalledWith('帮我看下', { model: 'local-test', tools: ['echo'], skills: [], attachments: ['file-one'] }));
    await waitFor(() => expect(screen.queryByRole('list', { name: '待发送附件' })).not.toBeInTheDocument());
  });

  it('can send only a file and clearly labels unsupported binary parsing', async () => {
    vi.mocked(api.uploadSessionFile).mockResolvedValue({ ...savedFile, name: 'image.png', readable_text: false, content_type: 'image/png' });
    render(<App />); chooseFile(new File(['png'], 'image.png', { type: 'image/png' }));
    await waitFor(() => expect(screen.getByText(/已保存，暂不支持内容解析/)).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    await waitFor(() => expect(workspace.send).toHaveBeenCalledWith('请查看上传的文件', expect.objectContaining({ attachments: ['file-one'] })));
  });

  it('does not send attachments with a model that cannot call tools', async () => {
    workspace.models = [{ ...workspace.models[0], supports_tools: false }];
    render(<App />); chooseFile();
    await waitFor(() => expect(screen.getByText(/已上传 · 可读取文本/)).toBeInTheDocument());
    expect(screen.getByText(/读取附件需要工具调用/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '移除附件 notes.txt' }));
    fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '不带文件' } });
    expect(screen.getByRole('button', { name: '发送消息' })).toBeEnabled();
    expect(api.uploadSessionFile).toHaveBeenCalledTimes(1);
  });

  it('preserves edits and selected Skills when preparing the first upload session', async () => {
    const created = deferred<SessionRecord>();
    workspace = { ...workspace, selectedSessionId: null, selectedSession: null, sessions: [],
      skills: [{ id: 'research', name: 'Research', description: 'Read docs', enabled: true, files: [], digest: 'hash', created_at: session.created_at, updated_at: session.updated_at }],
      ensureUploadSession: vi.fn().mockReturnValue(created.promise) };
    const { rerender } = render(<App />);
    fireEvent.click(screen.getByRole('button', { name: '打开运行设置' }));
    fireEvent.click(screen.getByRole('checkbox', { name: /Research/ }));
    fireEvent.click(screen.getByRole('button', { name: '完成' }));
    fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '初始草稿' } });
    chooseFile();
    expect(workspace.ensureUploadSession).toHaveBeenCalledWith('初始草稿', ['research']);
    fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '上传等待期间编辑' } });
    await act(async () => created.resolve({ ...session, skill_ids: ['research'] }));
    workspace = { ...workspace, selectedSessionId: session.id, selectedSession: { ...session, skill_ids: ['research'] }, sessions: [session] };
    rerender(<App />);
    expect(screen.getByRole('textbox', { name: '输入消息' })).toHaveValue('上传等待期间编辑');
    await waitFor(() => expect(screen.getByText(/已上传 · 可读取文本/)).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    await waitFor(() => expect(workspace.send).toHaveBeenCalledWith('上传等待期间编辑', expect.objectContaining({ skills: ['research'], attachments: ['file-one'] })));
  });

  it('keeps a late upload out of another session and preserves both drafts', async () => {
    const pending = deferred<SessionFile>(); vi.mocked(api.uploadSessionFile).mockReturnValue(pending.promise);
    const { rerender } = render(<App />);
    fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '第一个会话草稿' } });
    chooseFile(); await waitFor(() => expect(api.uploadSessionFile).toHaveBeenCalledOnce());
    const other = { ...session, id: 'session-two', title: '另一个会话' };
    workspace = { ...workspace, selectedSessionId: other.id, selectedSession: other, sessions: [session, other] }; rerender(<App />);
    fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '第二个会话草稿' } });
    await act(async () => pending.resolve(savedFile));
    expect(screen.queryByText('notes.txt')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    await waitFor(() => expect(workspace.send).toHaveBeenCalledWith('第二个会话草稿', { model: 'local-test', tools: ['echo'], skills: [] }));
    workspace = { ...workspace, selectedSessionId: session.id, selectedSession: session }; rerender(<App />);
    expect(screen.getByText('notes.txt')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: '输入消息' })).toHaveValue('第一个会话草稿');
  });

  it('locks pending attachment selections until an uncertain submission is confirmed', async () => {
    vi.mocked(workspace.send).mockResolvedValue(false);
    const { rerender } = render(<App />); chooseFile();
    await waitFor(() => expect(screen.getByRole('button', { name: '发送消息' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    await waitFor(() => expect(workspace.send).toHaveBeenCalledOnce());
    workspace = { ...workspace, pendingSubmission: { sessionId: session.id, text: '请查看上传的文件', attachments: ['file-one'] } }; rerender(<App />);
    expect(screen.getByRole('button', { name: '移除附件 notes.txt' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '上传附件' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '重试发送' }));
    await waitFor(() => expect(screen.queryByText('notes.txt')).not.toBeInTheDocument());
  });

  it('reports upload errors and blocks sending until retry succeeds or the file is removed', async () => {
    vi.mocked(api.uploadSessionFile).mockRejectedValueOnce(new ApiError('文件上传服务暂不可用', 503, 'unavailable'));
    render(<App />); chooseFile();
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('文件上传服务暂不可用'));
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '重新上传 notes.txt' }));
    await waitFor(() => expect(screen.getByRole('button', { name: '发送消息' })).toBeEnabled());
  });

  it('rejects oversized or excessive selections before creating a session and disables history uploads', () => {
    const { rerender } = render(<App />);
    const huge = new File(['x'], 'big.txt'); Object.defineProperty(huge, 'size', { value: 10 * 1024 * 1024 + 1 });
    chooseFile(huge);
    expect(screen.getByRole('alert')).toHaveTextContent('单个文件不能超过 10 MiB');
    fireEvent.change(screen.getByLabelText('选择上传文件'), { target: { files: Array.from({ length: 9 }, () => new File(['x'], 'x.txt')) } });
    expect(screen.getByRole('alert')).toHaveTextContent('每条消息最多添加 8 个文件');
    expect(workspace.ensureUploadSession).not.toHaveBeenCalled();
    expect(api.uploadSessionFile).not.toHaveBeenCalled();
    workspace = { ...workspace, isHistoricalRun: true }; rerender(<App />);
    expect(screen.getByRole('button', { name: '上传附件' })).toBeDisabled();
  });
});

describe('message composer', () => {
  it('opens MCP management and refreshes tools without clearing drafts or selecting new tools', async () => {
    const { rerender } = render(<App />);
    fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '保留聊天草稿' } });
    fireEvent.click(screen.getByRole('button', { name: 'MCP 管理' }));
    expect(screen.getByRole('dialog', { name: 'MCP 管理' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '保存测试 MCP' }));
    await waitFor(() => expect(workspace.reloadTools).toHaveBeenCalledOnce());
    workspace = { ...workspace, tools: [...workspace.tools, { name: 'mcp_demo_read', description: '知识库读取', parameters: { type: 'object' } }] };
    rerender(<App />);
    fireEvent.click(screen.getByRole('button', { name: '关闭 MCP 管理' }));
    expect(screen.getByRole('textbox', { name: '输入消息' })).toHaveValue('保留聊天草稿');
    expect(workspace.refresh).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '打开运行设置' }));
    expect(screen.getByRole('checkbox', { name: /mcp_demo_read/ })).not.toBeChecked();
    fireEvent.click(screen.getByRole('checkbox', { name: /mcp_demo_read/ }));
    fireEvent.click(screen.getByRole('button', { name: '完成' }));
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    await waitFor(() => expect(workspace.send).toHaveBeenCalledWith('保留聊天草稿', expect.objectContaining({ tools: ['echo', 'mcp_demo_read'] })));
  });

  it('opens MCP management from run settings without stacking dialogs', () => {
    render(<App />);
    fireEvent.click(screen.getByRole('button', { name: '打开运行设置' }));
    fireEvent.click(screen.getByRole('button', { name: '管理 MCP 服务' }));
    expect(screen.getByRole('dialog', { name: 'MCP 管理' })).toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: '运行设置' })).not.toBeInTheDocument();
  });

  it('opens model configuration and selects the saved model without clearing the conversation draft', async () => {
    const { rerender } = render(<App />);
    fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '等待模型配置后发送' } });
    fireEvent.click(screen.getByRole('button', { name: '模型配置' }));
    expect(screen.getByRole('dialog', { name: '模型配置' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '保存测试模型' }));
    await waitFor(() => expect(workspace.reloadModels).toHaveBeenCalledTimes(1));
    workspace = { ...workspace, models: [...workspace.models, { ...workspace.models[0], id: 'saved-model' }] };
    rerender(<App />);
    fireEvent.click(screen.getByRole('button', { name: '关闭模型配置' }));
    expect(screen.getByRole('button', { name: '选择模型' })).toHaveTextContent('saved-model');
    expect(screen.getByRole('textbox', { name: '输入消息' })).toHaveValue('等待模型配置后发送');
    expect(workspace.refresh).not.toHaveBeenCalled();
  });

  it('does not submit while Chinese IME is composing, including keyCode 229 fallback', () => {
    render(<App />);
    const input = screen.getByRole('textbox', { name: '输入消息' });
    fireEvent.change(input, { target: { value: '中文输入尚未完成' } });
    fireEvent.keyDown(input, { key: 'Enter', code: 'Enter', isComposing: true });
    fireEvent.keyDown(input, { key: 'Enter', code: 'Enter', keyCode: 229 });
    expect(workspace.send).not.toHaveBeenCalled();
    expect(input).toHaveValue('中文输入尚未完成');
  });

  it('Shift+Enter inserts a newline, while Enter sends the composed message', async () => {
    const user = userEvent.setup();
    render(<App />);
    const input = screen.getByRole('textbox', { name: '输入消息' });
    await user.type(input, '第一行');
    await user.keyboard('{Shift>}{Enter}{/Shift}');
    await user.type(input, '第二行');
    expect(input).toHaveValue('第一行\n第二行');
    expect(workspace.send).not.toHaveBeenCalled();
    await user.keyboard('{Enter}');
    expect(workspace.send).toHaveBeenCalledWith('第一行\n第二行', { model: 'local-test', tools: ['echo'], skills: [] });
    await waitFor(() => expect(input).toHaveValue(''));
  });

  it('preserves text edited while an earlier submission is awaiting confirmation', async () => {
    const pending = deferred<boolean>();
    vi.mocked(workspace.send).mockReturnValue(pending.promise);
    render(<App />);
    const input = screen.getByRole('textbox', { name: '输入消息' });
    fireEvent.change(input, { target: { value: '第一条消息' } });
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    fireEvent.change(input, { target: { value: '发送途中补充的草稿' } });
    await act(async () => { pending.resolve(true); });
    expect(input).toHaveValue('发送途中补充的草稿');
  });

  it('preserves the current draft when sending fails', async () => {
    vi.mocked(workspace.send).mockResolvedValue(false);
    render(<App />);
    const input = screen.getByRole('textbox', { name: '输入消息' });
    fireEvent.change(input, { target: { value: '稍后重试这条消息' } });
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    await waitFor(() => expect(workspace.send).toHaveBeenCalledTimes(1));
    expect(input).toHaveValue('稍后重试这条消息');
  });

  it('preserves a rejected first prompt after its session is created during submission', async () => {
    const pending = deferred<boolean>();
    workspace = { ...workspace, selectedSessionId: null, selectedSession: null, sessions: [] };
    vi.mocked(workspace.send).mockReturnValue(pending.promise);
    const { rerender } = render(<App />);
    const input = screen.getByRole('textbox', { name: '输入消息' });
    fireEvent.change(input, { target: { value: '第一次发送不能丢失的草稿' } });
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    // The controller lazily creates and selects the session before POSTing a Run.
    workspace = { ...workspace, selectedSessionId: session.id, selectedSession: session, sessions: [session], sending: true, submissionSessionId: session.id };
    rerender(<App />);
    await act(async () => { pending.resolve(false); });
    workspace = { ...workspace, sending: false, error: '模型暂不可用' };
    rerender(<App />);
    expect(input).toHaveValue('第一次发送不能丢失的草稿');
  });

  it('keeps edits to the migrated first-session draft after the original prompt succeeds', async () => {
    const pending = deferred<boolean>();
    workspace = { ...workspace, selectedSessionId: null, selectedSession: null, sessions: [] };
    vi.mocked(workspace.send).mockReturnValue(pending.promise);
    const { rerender } = render(<App />);
    const input = screen.getByRole('textbox', { name: '输入消息' });
    fireEvent.change(input, { target: { value: '首次提交' } });
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    workspace = { ...workspace, selectedSessionId: session.id, selectedSession: session, sessions: [session], sending: true, submissionSessionId: session.id };
    rerender(<App />);
    fireEvent.change(input, { target: { value: '新会话中的后续草稿' } });
    await act(async () => { pending.resolve(true); });
    expect(input).toHaveValue('新会话中的后续草稿');
  });

  it('clears an unchanged migrated first prompt after successful submission', async () => {
    const pending = deferred<boolean>();
    workspace = { ...workspace, selectedSessionId: null, selectedSession: null, sessions: [] };
    vi.mocked(workspace.send).mockReturnValue(pending.promise);
    const { rerender } = render(<App />);
    const input = screen.getByRole('textbox', { name: '输入消息' });
    fireEvent.change(input, { target: { value: '首次提交' } });
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    workspace = { ...workspace, selectedSessionId: session.id, selectedSession: session, sessions: [session], sending: true, submissionSessionId: session.id };
    rerender(<App />);
    await act(async () => { pending.resolve(true); });
    expect(input).toHaveValue('');
  });

  it('keeps each session draft when switching conversations', () => {
    const { rerender } = render(<App />);
    const input = screen.getByRole('textbox', { name: '输入消息' });
    fireEvent.change(input, { target: { value: '会话一的草稿' } });
    workspace = { ...workspace, selectedSessionId: 'session-two', selectedSession: { ...session, id: 'session-two' } };
    rerender(<App />);
    expect(input).toHaveValue('');
    fireEvent.change(input, { target: { value: '会话二的草稿' } });
    workspace = { ...workspace, selectedSessionId: session.id, selectedSession: session };
    rerender(<App />);
    expect(input).toHaveValue('会话一的草稿');
  });

  it('disables further submissions while the controller is sending', () => {
    const { rerender } = render(<App />);
    const input = screen.getByRole('textbox', { name: '输入消息' });
    fireEvent.change(input, { target: { value: '一次请求' } });
    workspace = { ...workspace, sending: true };
    rerender(<App />);
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
    fireEvent.keyDown(input, { key: 'Enter', code: 'Enter' });
    expect(workspace.send).not.toHaveBeenCalled();
  });

  it('uses explicit stop without sending the next draft, and disables stop while cancelling', async () => {
    workspace = { ...workspace, selectedSession: { ...session, active_run_id: 'run-one' } };
    const { rerender } = render(<App />);
    const input = screen.getByRole('textbox', { name: '输入消息' });
    fireEvent.change(input, { target: { value: '下次发送的内容' } });
    fireEvent.keyDown(input, { key: 'Enter', code: 'Enter' });
    expect(workspace.send).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '停止当前运行' }));
    expect(workspace.stop).toHaveBeenCalledTimes(1);
    workspace = { ...workspace, stopping: true };
    rerender(<App />);
    expect(screen.getByRole('button', { name: '停止当前运行' })).toBeDisabled();
    expect(input).toHaveValue('下次发送的内容');
  });

  it('retries an uncertain submission through the existing request and retains changed draft text', async () => {
    const user = userEvent.setup();
    workspace = { ...workspace, pendingSubmission: { sessionId: session.id, text: '原提交' }, error: '发送结果尚未确认' };
    render(<App />);
    expect(screen.getByRole('alert')).toHaveTextContent('发送结果尚未确认');
    const input = screen.getByRole('textbox', { name: '输入消息' });
    await user.type(input, '新的草稿');
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
    await user.click(screen.getByRole('button', { name: '重试发送' }));
    expect(workspace.retrySubmission).toHaveBeenCalledTimes(1);
    expect(workspace.send).not.toHaveBeenCalled();
    expect(input).toHaveValue('新的草稿');
    await user.click(screen.getByRole('button', { name: '重新连接' }));
    expect(workspace.refresh).toHaveBeenCalledTimes(1);
  });

  it('does not send while viewing an archived conversation or a historical run', () => {
    workspace = { ...workspace, selectedSession: { ...session, status: 'archived' } };
    const { rerender } = render(<App />);
    expect(screen.getByRole('textbox', { name: '输入消息' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
    workspace = { ...workspace, selectedSession: session, isHistoricalRun: true };
    rerender(<App />);
    expect(screen.getByRole('textbox', { name: '输入消息' })).toBeDisabled();
    expect(workspace.send).not.toHaveBeenCalled();
  });
});

describe('session controls and run preferences', () => {
  it('shows model steps and expandable tool arguments/results from the execution projection', async () => {
    const user = userEvent.setup();
    const run = {
      id: 'run-one', session_id: session.id, request_id: 'request-one', input_message_id: 'message-one',
      context_cutoff_sequence: 1, status: 'running' as const,
      config: { model: 'local-test', protocol: 'openai_chat' as const, tools: ['echo'], options: {}, max_steps: null },
      output_message_id: null, output: null, steps: 2, tool_calls: 1,
      usage: { input_tokens: 24, output_tokens: 36, total_tokens: 60 }, error: null,
      last_event_sequence: 12, first_available_event_sequence: 0,
      created_at: session.created_at, started_at: session.created_at, cancel_requested_at: null, finished_at: null,
    };
    workspace = {
      ...workspace, run, runs: [run], selectedRunId: run.id,
      selectedSession: { ...session, active_run_id: run.id },
      view: {
        runId: run.id, status: 'running', lastSequence: 12, messages: {}, usage: null, error: null,
        steps: {
          'step-one': { id: 'step-one', index: 1, status: 'completed', durationMs: 1200 },
          'step-two': { id: 'step-two', index: 2, status: 'running' },
        },
        tools: {
          'call-one': {
            id: 'call-one', stepId: 'step-one', name: 'echo', status: 'success',
            arguments: { text: '输入示例' },
            result: { type: 'tool_result', tool_call_id: 'call-one', content: '工具返回示例', is_error: false },
            durationMs: 800,
          },
        },
      },
    };
    render(<App />);
    await user.click(screen.getByRole('button', { name: '显示执行详情' }));
    expect(screen.getByRole('complementary', { name: 'Agent 执行详情' })).toBeInTheDocument();
    expect(screen.getByText('步骤 1')).toBeInTheDocument();
    expect(screen.getByText('步骤 2')).toBeInTheDocument();
    await user.click(screen.getByText('echo'));
    expect(screen.getByText('输入参数')).toBeVisible();
    expect(screen.getByText(/"text": "输入示例"/)).toBeVisible();
    expect(screen.getByText('工具返回示例')).toBeVisible();
    expect(screen.getByText('耗时 0.80 秒')).toBeVisible();
  });

  it('does not close the rename dialog when the controller returns false', async () => {
    const user = userEvent.setup();
    vi.mocked(workspace.renameSession).mockResolvedValue(false);
    render(<App />);
    await user.click(screen.getByLabelText('测试会话的更多操作'));
    await user.click(screen.getByRole('button', { name: '重命名' }));
    const input = screen.getByRole('textbox', { name: '会话名称' });
    await user.clear(input);
    await user.type(input, '需要再次保存的名称');
    await user.click(screen.getByRole('button', { name: '保存名称' }));
    await waitFor(() => expect(workspace.renameSession).toHaveBeenCalledWith(session.id, '需要再次保存的名称'));
    expect(screen.getByRole('dialog', { name: '重命名会话' })).toBeInTheDocument();
    expect(input).toHaveValue('需要再次保存的名称');
  });

  it('keeps rename input and dialog available if saving rejects', async () => {
    const user = userEvent.setup();
    vi.mocked(workspace.renameSession).mockRejectedValue(new Error('offline'));
    render(<App />);
    await user.click(screen.getByLabelText('测试会话的更多操作'));
    await user.click(screen.getByRole('button', { name: '重命名' }));
    const input = screen.getByRole('textbox', { name: '会话名称' });
    await user.clear(input);
    await user.type(input, '尚未保存的名称');
    await user.click(screen.getByRole('button', { name: '保存名称' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('会话名称保存失败'));
    expect(screen.getByRole('dialog', { name: '重命名会话' })).toBeInTheDocument();
    expect(input).toHaveValue('尚未保存的名称');
  });

  it('does not offer archive while a session has an active run', async () => {
    const user = userEvent.setup();
    workspace = { ...workspace, sessions: [{ ...session, active_run_id: 'run-one' }] };
    render(<App />);
    await user.click(screen.getByLabelText('测试会话的更多操作'));
    expect(screen.getByRole('button', { name: '归档会话' })).toBeDisabled();
    expect(workspace.archiveSession).not.toHaveBeenCalled();
  });

  it('validates and remembers per-run limits independently of step limits', async () => {
    const user = userEvent.setup();
    const { unmount } = render(<App />);
    await user.click(screen.getByRole('button', { name: '打开运行设置' }));
    const calls = screen.getByLabelText('工具调用次数');
    await user.type(calls, '0');
    expect(screen.getByRole('button', { name: '完成' })).toBeDisabled();
    await user.clear(calls);
    await user.type(calls, '7');
    await user.type(screen.getByLabelText('执行时长（秒）'), '120');
    await user.type(screen.getByLabelText('累计 Token'), '9000');
    await user.click(screen.getByRole('button', { name: '完成' }));
    unmount();
    render(<App />);
    await user.type(screen.getByRole('textbox', { name: '输入消息' }), '任务');
    await user.click(screen.getByRole('button', { name: '发送消息' }));
    expect(workspace.send).toHaveBeenCalledWith('任务', expect.objectContaining({
      budget: { max_tool_calls: 7, max_active_seconds: 120, max_total_tokens: 9000 },
    }));
  });

  it('sends unlimited max_steps as null and refuses invalid custom limits', async () => {
    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole('button', { name: '打开运行设置' }));
    await user.selectOptions(screen.getByRole('combobox', { name: '执行轮数' }), 'custom');
    const steps = screen.getByRole('spinbutton', { name: '最大执行轮数' });
    await user.clear(steps);
    await user.type(steps, '0');
    expect(screen.getByText('请输入有效的正整数。')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '完成' })).toBeDisabled();
    await user.selectOptions(screen.getByRole('combobox', { name: '执行轮数' }), 'unlimited');
    await user.click(screen.getByRole('button', { name: '完成' }));
    await user.type(screen.getByRole('textbox', { name: '输入消息' }), '不限次数的任务');
    await user.click(screen.getByRole('button', { name: '发送消息' }));
    expect(workspace.send).toHaveBeenCalledWith('不限次数的任务', { model: 'local-test', tools: ['echo'], skills: [], max_steps: null });
  });
});

const enabledSkill = { id: 'research', name: 'research', description: '整理资料', enabled: true, created_at: 'today', updated_at: 'today', files: [], digest: 'abc' };
describe('Skill configuration in conversations', () => {
  it('opens Skill management from both entries and preserves the current message draft', async () => {
    render(<App />); fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '未发送的草稿' } });
    fireEvent.click(screen.getByRole('button', { name: 'Skill 管理' })); fireEvent.click(screen.getByRole('button', { name: '保存测试 Skill' }));
    await waitFor(() => expect(workspace.reloadSkills).toHaveBeenCalledOnce()); expect(workspace.refresh).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '关闭 Skill 管理' })); expect(screen.getByRole('textbox', { name: '输入消息' })).toHaveValue('未发送的草稿');
    fireEvent.click(screen.getByRole('button', { name: '打开运行设置' })); fireEvent.click(screen.getByRole('button', { name: '管理 Skill' }));
    expect(screen.getByRole('dialog', { name: 'Skill 管理' })).toBeInTheDocument(); expect(screen.queryByRole('dialog', { name: '运行设置' })).not.toBeInTheDocument();
  });
  it('saves selected skills to the session and restores distinct choices when switching', async () => {
    workspace.skills = [enabledSkill]; workspace.selectedSession = { ...session, skill_ids: [] };
    const { rerender } = render(<App />); fireEvent.click(screen.getByRole('button', { name: '打开运行设置' }));
    fireEvent.click(screen.getByRole('checkbox', { name: /research/ })); expect(workspace.setSessionSkills).toHaveBeenCalledWith(['research']);
    workspace = { ...workspace, selectedSession: { ...session, skill_ids: ['research'] } }; rerender(<App />);
    expect(screen.getByRole('checkbox', { name: /research/ })).toBeChecked();
    workspace = { ...workspace, selectedSessionId: 'second', selectedSession: { ...session, id: 'second', skill_ids: [] } }; rerender(<App />);
    expect(screen.getByRole('checkbox', { name: /research/ })).not.toBeChecked();
    workspace = { ...workspace, selectedSessionId: session.id, selectedSession: { ...session, skill_ids: ['research'] } }; rerender(<App />);
    expect(screen.getByRole('checkbox', { name: /research/ })).toBeChecked();
    expect(JSON.parse(localStorage.getItem('r-agent.preferences')!)).not.toHaveProperty('skills');
  });
  it('supports skill selection before the first session and submits it explicitly', async () => {
    workspace.selectedSession = null; workspace.selectedSessionId = null; workspace.skills = [enabledSkill]; render(<App />);
    fireEvent.click(screen.getByRole('button', { name: '打开运行设置' })); fireEvent.click(screen.getByRole('checkbox', { name: /research/ }));
    expect(screen.getByRole('checkbox', { name: /research/ })).toBeChecked(); expect(workspace.setSessionSkills).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '完成' })); fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '开始任务' } });
    fireEvent.click(screen.getByRole('button', { name: '发送消息' })); await waitFor(() => expect(workspace.send).toHaveBeenCalledWith('开始任务', expect.objectContaining({ skills: ['research'] })));
  });
  it('filters removed/disabled skills and blocks sends while selection is synchronizing', async () => {
    workspace.skills = [{ ...enabledSkill, enabled: false }]; workspace.selectedSession = { ...session, skill_ids: ['research', 'deleted'] }; workspace.savingSkills = true;
    const { rerender } = render(<App />); fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '新消息' } });
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
    workspace = { ...workspace, savingSkills: false }; rerender(<App />); fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    await waitFor(() => expect(workspace.send).toHaveBeenCalledWith('新消息', expect.objectContaining({ skills: [] })));
  });
});

it('limits each conversation to eight selected Skills while allowing deselection', () => {
  workspace.skills = Array.from({ length: 9 }, (_, index) => ({ ...enabledSkill, id: `skill-${index}`, name: `skill-${index}` }));
  workspace.selectedSession = { ...session, skill_ids: workspace.skills.slice(0, 8).map(skill => skill.id) };
  render(<App />); fireEvent.click(screen.getByRole('button', { name: '打开运行设置' }));
  expect(screen.getByRole('checkbox', { name: /skill-8/ })).toBeDisabled(); expect(screen.getByRole('checkbox', { name: /skill-0/ })).toBeEnabled();
  expect(screen.getByText('已选择 8 个 Skill，可先取消一项再添加。')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('checkbox', { name: /skill-0/ })); expect(workspace.setSessionSkills).toHaveBeenCalledWith(workspace.skills.slice(1, 8).map(skill => skill.id));
});
it('does not send until the initial Skill catalog has successfully synchronized', () => {
  workspace.skillsReady = false; workspace.skillsLoading = false; workspace.selectedSession = { ...session, skill_ids: ['research'] };
  render(<App />); fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '不要丢失选择' } });
  expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
});

describe('progressive Skill loading model requirements', () => {
  it('blocks unsupported models without clearing selected Skills and lets users cancel the selection', async () => {
    workspace.skills = [enabledSkill]; workspace.selectedSession = { ...session, skill_ids: ['research'] };
    workspace.models = [{ ...workspace.models[0], supports_tools: false }];
    const { rerender } = render(<App />);
    const input = screen.getByRole('textbox', { name: '输入消息' }); fireEvent.change(input, { target: { value: '按 Skill 整理资料' } });
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
    expect(screen.getByText('当前模型无法使用已选 Skill，请切换到支持工具调用的模型或取消 Skill。')).toBeInTheDocument();
    fireEvent.keyDown(input, { key: 'Enter' }); expect(workspace.send).not.toHaveBeenCalled(); expect(workspace.setSessionSkills).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '调整 Skill 选择' }));
    const choice = screen.getByRole('checkbox', { name: /research/ }); expect(choice).toBeChecked(); expect(choice).toBeEnabled();
    expect(screen.getByText('Skill 按需加载依赖工具调用；当前模型不支持，请取消选择或切换模型后发送。')).toBeInTheDocument();
    fireEvent.click(choice); expect(workspace.setSessionSkills).toHaveBeenCalledWith([]);
    workspace = { ...workspace, selectedSession: { ...session, skill_ids: [] } }; rerender(<App />);
    fireEvent.click(screen.getByRole('button', { name: '完成' })); expect(screen.getByRole('button', { name: '发送消息' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    await waitFor(() => expect(workspace.send).toHaveBeenCalledWith('按 Skill 整理资料', expect.objectContaining({ model: 'local-test', skills: [], tools: [] })));
  });
  it('preserves selected Skills when switching to a model with tool support', async () => {
    workspace.skills = [enabledSkill]; workspace.selectedSession = { ...session, skill_ids: ['research'] };
    workspace.models = [{ ...workspace.models[0], supports_tools: false }, { ...workspace.models[0], id: 'tools-model' }];
    render(<App />); fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '加载需要的说明' } });
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '选择模型' }));
    fireEvent.click(screen.getByRole('option', { name: 'tools-model' }));
    expect(screen.queryByText('当前模型无法使用已选 Skill，请切换到支持工具调用的模型或取消 Skill。')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '发送消息' })).toBeEnabled(); expect(workspace.setSessionSkills).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
    await waitFor(() => expect(workspace.send).toHaveBeenCalledWith('加载需要的说明', expect.objectContaining({ model: 'tools-model', skills: ['research'] })));
  });
  it('keeps draft Skill choices editable before creating the first session', () => {
    workspace.selectedSession = null; workspace.selectedSessionId = null; workspace.skills = [enabledSkill];
    workspace.models = [{ ...workspace.models[0], supports_tools: false }]; render(<App />);
    fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '首个任务' } });
    fireEvent.click(screen.getByRole('button', { name: '打开运行设置' })); fireEvent.click(screen.getByRole('checkbox', { name: /research/ }));
    expect(screen.getByRole('checkbox', { name: /research/ })).toBeChecked(); expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox', { name: /research/ })); expect(screen.getByRole('button', { name: '发送消息' })).toBeEnabled();
    expect(workspace.createSession).not.toHaveBeenCalled(); expect(workspace.setSessionSkills).not.toHaveBeenCalled();
  });
});

it('discovers workspace file tools from the catalog and sends only explicitly selected tool names', async () => {
  workspace.tools = [...workspace.tools,
    { name: 'list_files', description: '列出工作目录中的文件', parameters: { type: 'object', properties: { path: { type: 'string' } } } },
    { name: 'read_file', description: '读取工作目录内的文本文件', parameters: { type: 'object', properties: { path: { type: 'string' } } } },
    { name: 'search_text', description: '在工作目录内搜索文本', parameters: { type: 'object', properties: { query: { type: 'string' } } } },
  ];
  render(<App />); fireEvent.click(screen.getByRole('button', { name: '打开运行设置' }));
  for (const name of ['list_files', 'read_file', 'search_text']) {
    const choice = screen.getByRole('checkbox', { name: new RegExp(name) }); expect(choice).not.toBeChecked(); expect(choice).toBeEnabled(); fireEvent.click(choice);
  }
  fireEvent.click(screen.getByRole('checkbox', { name: /echo/ })); fireEvent.click(screen.getByRole('button', { name: '完成' }));
  fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '列出文件，读取说明并搜索关键字' } }); fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
  await waitFor(() => expect(workspace.send).toHaveBeenCalledWith('列出文件，读取说明并搜索关键字', expect.objectContaining({ tools: ['list_files', 'read_file', 'search_text'] })));
});

describe('session file management', () => {
  const empty = { items: [], deleting_ids: [], usage: { used_bytes: 0, file_count: 0, max_bytes: 104857600, max_files: 100 } };
  it('shows usage and a safe text preview; cancel does not delete, confirm clears pending attachment', async () => {
    vi.mocked(api.sessionFileContent).mockResolvedValue({ slice: () => ({ text: async () => '<script>untrusted()</script>\nhello' }) } as unknown as Blob);
    vi.mocked(api.deleteSessionFile).mockImplementation(async () => { vi.mocked(api.listSessionFiles).mockResolvedValue(empty); return empty; });
    render(<App />); chooseFile();
    await screen.findByText(/已上传 · 可读取文本/);
    fireEvent.click(screen.getByRole('button', { name: '会话文件' }));
    await screen.findByRole('list', { name: '已上传文件' });
    expect(screen.getByLabelText('已用空间')).toHaveAttribute('value', '5');
    expect(screen.getByText('1 / 100 个文件')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '查看 notes.txt' }));
    expect(await screen.findByText(/<script>untrusted/)).toBeInTheDocument();
    expect(document.querySelector('.file-preview script')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '删除 notes.txt' }));
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    expect(api.deleteSessionFile).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '删除 notes.txt' }));
    fireEvent.click(screen.getByRole('button', { name: '确认删除' }));
    await screen.findByText('已删除 notes.txt');
    expect(api.deleteSessionFile).toHaveBeenCalledWith(session.id, savedFile.id);
    expect(screen.getByLabelText('已用空间')).toHaveAttribute('value', '0');
    expect(screen.queryByRole('list', { name: '待发送附件' })).not.toBeInTheDocument();
    expect(screen.getByText('还没有上传文件')).toBeInTheDocument();
  });

  it('reconciles a lost deletion response and clears the pending attachment after confirming absence', async () => {
    const empty = { items: [], deleting_ids: [], usage: { used_bytes: 0, file_count: 0, max_bytes: 104857600, max_files: 100 } };
    vi.mocked(api.deleteSessionFile).mockImplementation(async () => {
      vi.mocked(api.listSessionFiles).mockResolvedValue(empty);
      throw new ApiError('连接中断', 0, 'network_error');
    });
    render(<App />); chooseFile();
    await screen.findByText(/已上传 · 可读取文本/);
    fireEvent.click(screen.getByRole('button', { name: '会话文件' }));
    fireEvent.click(await screen.findByRole('button', { name: '删除 notes.txt' }));
    fireEvent.click(screen.getByRole('button', { name: '确认删除' }));
    await screen.findByText('已删除 notes.txt');
    expect(screen.queryByRole('list', { name: '待发送附件' })).not.toBeInTheDocument();
    expect(screen.queryByText('连接中断')).not.toBeInTheDocument();
  });

  it('blocks deleting during runs while retaining viewing and downloading', async () => {
    workspace.selectedSession = { ...session, active_run_id: 'run-active' };
    render(<App />);
    fireEvent.click(screen.getByRole('button', { name: '会话文件' }));
    expect(await screen.findByRole('button', { name: '删除 notes.txt' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '查看 notes.txt' })).toBeEnabled();
    expect(screen.getByRole('button', { name: '下载 notes.txt' })).toBeEnabled();
    expect(screen.getByText(/Agent 运行期间暂不能删除/)).toBeInTheDocument();
  });

  it('reports failed deletion, reloads pending state and offers a retry', async () => {
    vi.mocked(api.deleteSessionFile).mockImplementation(async () => {
      vi.mocked(api.listSessionFiles).mockResolvedValue({ items: [savedFile], deleting_ids: [savedFile.id], usage: { ...empty.usage, used_bytes: 5, file_count: 1 } });
      throw new ApiError('删除尚未完成，请重试。', 503, 'file_delete_failed');
    });
    render(<App />); fireEvent.click(screen.getByRole('button', { name: '会话文件' }));
    fireEvent.click(await screen.findByRole('button', { name: '删除 notes.txt' }));
    fireEvent.click(screen.getByRole('button', { name: '确认删除' }));
    await screen.findByText('删除尚未完成，请重试。');
    expect(screen.getByRole('button', { name: '重试删除 notes.txt' })).toBeEnabled();
    expect(screen.getByRole('button', { name: '下载 notes.txt' })).toBeDisabled();
    expect(screen.getByLabelText('已用空间')).toHaveAttribute('value', '5');
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
  });

  it('closes the old session dialog and ignores its delayed file listing after navigation', async () => {
    const pending = deferred<Awaited<ReturnType<typeof api.listSessionFiles>>>();
    vi.mocked(api.listSessionFiles).mockReturnValue(pending.promise);
    const ui = render(<App />); fireEvent.click(screen.getByRole('button', { name: '会话文件' }));
    workspace.selectedSessionId = 'session-two'; workspace.selectedSession = { ...session, id: 'session-two' };
    vi.mocked(api.listSessionFiles).mockResolvedValue(empty);
    ui.rerender(<App />);
    expect(screen.queryByRole('dialog', { name: '会话文件' })).not.toBeInTheDocument();
    await act(async () => pending.resolve({ ...empty, items: [savedFile] }));
    fireEvent.click(screen.getByRole('button', { name: '会话文件' }));
    await screen.findByText('还没有上传文件');
    expect(screen.queryByRole('button', { name: '删除 notes.txt' })).not.toBeInTheDocument();
  });

  it('downloads the original blob and reports download failures', async () => {
    const blob = new Blob(['hello']);
    const createUrl = vi.fn().mockReturnValue('blob:test-file');
    const revokeUrl = vi.fn();
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: createUrl, revokeObjectURL: revokeUrl }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    vi.mocked(api.sessionFileContent).mockResolvedValueOnce(blob).mockRejectedValueOnce(new ApiError('文件不可用', 404, 'file_not_found'));
    render(<App />); fireEvent.click(screen.getByRole('button', { name: '会话文件' }));
    fireEvent.click(await screen.findByRole('button', { name: '下载 notes.txt' }));
    await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
    expect(createUrl).toHaveBeenCalledWith(blob);
    expect(click.mock.instances[0]).toHaveAttribute('download', 'notes.txt');
    fireEvent.click(screen.getByRole('button', { name: '下载 notes.txt' }));
    await screen.findByText('文件不可用');
    expect(click).toHaveBeenCalledTimes(1);
    vi.unstubAllGlobals();
  });
});


describe('message revisions', () => {
  it('submits an edited version using the original run while preserving the composer draft', async () => {
    workspace.messages = [{ id: 'original-message', session_id: session.id, run_id: 'original-run', sequence: 1, step_id: null,
      role: 'user', origin: 'user', status: 'completed', context_eligible: true, content: [{ type: 'text', text: '原问题' }], draft: null,
      created_at: session.created_at, updated_at: session.created_at, completed_at: session.created_at, attachments: [] }];
    render(<App />);
    fireEvent.change(screen.getByRole('textbox', { name: '输入消息' }), { target: { value: '另一条未发送草稿' } });
    fireEvent.click(screen.getByRole('button', { name: '编辑问题' }));
    fireEvent.change(screen.getByRole('textbox', { name: '问题内容' }), { target: { value: '修改后的问题' } });
    fireEvent.click(screen.getByRole('button', { name: '重新生成' }));
    await waitFor(() => expect(workspace.send).toHaveBeenCalledWith('修改后的问题', expect.objectContaining({ revision_of: 'original-run', model: 'local-test' })));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: '编辑问题并重新生成' })).not.toBeInTheDocument());
    expect(screen.getByRole('textbox', { name: '输入消息' })).toHaveValue('另一条未发送草稿');
    expect(screen.getByText('原问题')).toBeInTheDocument();
  });
});

it('searches server history, displays body snippets and opens a result outside loaded sessions', async () => {
  const found = { ...session, id: 'unloaded-old-session', title: '旧项目记录' };
  vi.mocked(api.searchSessions).mockResolvedValue({ items: [{ session: found, snippet: '正文匹配：青松湖', message_id: 'old-message', run_id: 'old-run' }], next_cursor: null });
  render(<App />);
  fireEvent.change(screen.getByRole('textbox', { name: '搜索会话' }), { target: { value: '青松湖' } });
  const result = (await screen.findByText('正文匹配：青松湖')).closest('button')!;
  expect(api.searchSessions).toHaveBeenCalledWith('青松湖', 'active', undefined, expect.any(AbortSignal));
  fireEvent.click(result);
  expect(workspace.selectSession).toHaveBeenCalledWith('unloaded-old-session');
  fireEvent.click(screen.getByRole('button', { name: '清除搜索' }));
  expect(screen.queryByText('正文匹配：青松湖')).not.toBeInTheDocument();
});
