import { act, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SandboxStatus } from './SandboxStatus';
import { applyRunEvent, createRunView } from '../lib/projection';
import type { PersistentEvent, SandboxStatusEvent } from '../lib/types';

const time = '2026-10-28T06:00:00Z';
function event(sequence: number, status: SandboxStatusEvent['status'], lease = 'lease'): PersistentEvent {
  return { run_id: 'run', session_id: 'session', request_id: 'request', sequence,
    step_id: null, message_id: null, created_at: time,
    event: { type: 'sandbox.status', lease_id: lease, sandbox_id: status === 'creating' ? null : 'sandbox-123',
      status, duration_ms: status === 'released' ? 2400 : 100, error: null } };
}
afterEach(() => vi.useRealTimers());

describe('sandbox lifecycle display and replay', () => {
  it('updates one container, retains its ID after release, and deduplicates replay', () => {
    const events = [event(0, 'creating'), event(1, 'running'), event(2, 'releasing'), event(3, 'released')];
    let view = createRunView('run');
    const { rerender } = render(<SandboxStatus sandboxes={view.sandboxes} runStatus="running" />);
    expect(screen.getByText(/尚未创建/)).toBeInTheDocument();
    for (const [index, label] of ['创建中', '运行中', '释放中', '已释放'].entries()) {
      view = applyRunEvent(view, events[index]);
      rerender(<SandboxStatus sandboxes={view.sandboxes} runStatus="running" />);
      expect(screen.getByRole('status')).toHaveTextContent(label);
    }
    expect(screen.getByText('sandbox-123')).toBeInTheDocument();
    expect(screen.getByText('历时 2.4 秒')).toBeInTheDocument();
    expect(screen.getByText('容器已删除，会话文件保留。')).toBeInTheDocument();
    const replayed = events.reduce(applyRunEvent, view);
    expect(replayed).toBe(view);
    expect(events.reduce(applyRunEvent, createRunView('run')).sandboxes).toEqual(view.sandboxes);
    view = applyRunEvent(view, event(4, 'creating', 'renewed'));
    rerender(<SandboxStatus sandboxes={view.sandboxes} runStatus="running" />);
    expect(screen.getAllByRole('status')).toHaveLength(2);
  });

  it('does not infer deletion from task termination or legacy records', () => {
    let view = applyRunEvent(createRunView('run'), event(0, 'running'));
    view = applyRunEvent(view, { ...event(1, 'released'), event: { type: 'agent.interrupted',
      error: { code: 'executor_lost', message: 'Interrupted', retryable: false },
      steps: 1, tool_calls: 1, usage: { input_tokens: null, output_tokens: null, total_tokens: null }, duration_ms: 500 } });
    const { rerender } = render(<SandboxStatus sandboxes={view.sandboxes} runStatus={view.status} />);
    expect(screen.getByRole('status')).toHaveTextContent('状态未确认');
    expect(screen.queryByText('已释放')).not.toBeInTheDocument();
    rerender(<SandboxStatus sandboxes={{}} runStatus="completed" />);
    expect(screen.getByText(/暂无沙箱状态记录/)).toBeInTheDocument();
    expect(screen.queryByText('已释放')).not.toBeInTheDocument();
  });

  it('ticks only while active and preserves the saved final duration', () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date(time));
    const view = applyRunEvent(createRunView('run'), event(0, 'running'));
    const { rerender } = render(<SandboxStatus sandboxes={view.sandboxes} runStatus="running" />);
    act(() => vi.advanceTimersByTime(2000));
    expect(screen.getByText('历时 2.1 秒')).toBeInTheDocument();
    const released = applyRunEvent(view, event(1, 'released'));
    rerender(<SandboxStatus sandboxes={released.sandboxes} runStatus="completed" />);
    act(() => vi.advanceTimersByTime(5000));
    expect(screen.getByText('历时 2.4 秒')).toBeInTheDocument();
  });
});
