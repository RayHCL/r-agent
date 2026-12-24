import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ContextUsage } from './ContextUsage';
import type { ContextUsage as Usage } from '../lib/types';

const data: Usage = { session_id: 's', model: 'm', active_run_id: null, estimated: true, input_tokens: 32000, context_window_tokens: 128000, output_reserved_tokens: 1024, message_count: 12, breakdown: { instructions: 1000, messages: 10000, tool_results: 20000, tool_definitions: 1000 } };
const props = { data, loading: false, error: false, hasSession: true, hasModel: true, onRetry: vi.fn(), onConfigure: vi.fn() };

describe('context usage display', () => {
  it('shows current estimated tokens, capacity and breakdown', () => {
    render(<ContextUsage {...props} />);
    expect(screen.getByText('约 32,000')).toBeInTheDocument();
    expect(screen.getByText('25.0%')).toBeInTheDocument();
    fireEvent.click(screen.getByText('约 32,000'));
    expect(screen.getByText(/不是累计消耗/)).toBeVisible();
    expect(screen.getByText('工具结果')).toBeVisible();
    expect(screen.getByText('20,000')).toBeVisible();
  });
  it('never invents capacity when unknown and offers model configuration', () => {
    const configure = vi.fn();
    render(<ContextUsage {...props} data={{ ...data, context_window_tokens: null }} onConfigure={configure} />);
    expect(screen.getByText('窗口未知')).toBeInTheDocument();
    expect(screen.queryByText(/\d+\.\d%/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByText('约 32,000'));
    fireEvent.click(screen.getByText('设置模型上下文窗口'));
    expect(configure).toHaveBeenCalledOnce();
  });
  it('accounts for output reserve when input alone has not filled the window', () => {
    render(<ContextUsage {...props} data={{ ...data, context_window_tokens: 32768 }} />);
    expect(screen.getByText('超出可用窗口')).toBeInTheDocument();
  });
  it('shows only model occupancy without a separate working budget', () => {
    render(<ContextUsage {...props} data={{ ...data, window_source: 'preset', compaction: 'disabled', budget: { input_limit_tokens: 120576, safety_margin_tokens: 6400, remaining_tokens: 88576, warning_threshold_tokens: 102490, status: 'within_budget' } }} />);
    expect(screen.getByText('25.0%')).toBeInTheDocument();
    expect(screen.queryByText(/工作预算/)).not.toBeInTheDocument();
    expect(screen.queryByText('安全余量')).not.toBeInTheDocument();
    fireEvent.click(screen.getByText('约 32,000'));
    expect(screen.getByText(/窗口已按模型识别/)).toBeVisible();
    expect(screen.getByText(/自动压缩尚未启用/)).toBeVisible();
    fireEvent.click(screen.getByText('模型高级设置'));
    expect(props.onConfigure).toHaveBeenCalled();
  });
  it('uses backend capacity guard even when input and output alone fit', () => {
    render(<ContextUsage {...props} data={{ ...data, context_window_tokens: 34000, budget: { input_limit_tokens: 31276, safety_margin_tokens: 1700, remaining_tokens: 0, warning_threshold_tokens: 26585, status: 'window_exceeded' } }} />);
    expect(screen.getByText('超出可用窗口')).toBeInTheDocument();
    fireEvent.click(screen.getByText('约 32,000'));
    expect(screen.getByText(/已没有足够空间/)).toBeVisible();
  });
  it('shows unknown capacity without an invented working limit or percentage', () => {
    render(<ContextUsage {...props} data={{ ...data, context_window_tokens: null, budget: { input_limit_tokens: null, safety_margin_tokens: null, remaining_tokens: null, warning_threshold_tokens: null, status: 'unknown' } }} />);
    expect(screen.getByText('窗口未知')).toBeInTheDocument();
    fireEvent.click(screen.getByText('约 32,000'));
    expect(screen.queryByText(/\d+\.\d%/)).not.toBeInTheDocument();
    expect(screen.getByText('设置模型上下文窗口')).toBeVisible();
  });
  it('warns near the available model capacity without claiming automatic compression', () => {
    render(<ContextUsage {...props} data={{ ...data, context_window_tokens: 40000, budget: { input_limit_tokens: 36976, safety_margin_tokens: 2000, remaining_tokens: 4976, warning_threshold_tokens: 31430, status: 'near_limit' } }} />);
    expect(screen.getByText('接近窗口上限')).toBeInTheDocument();
    fireEvent.click(screen.getByText('约 32,000'));
    expect(screen.getByText(/当前不会自动压缩/)).toBeVisible();
  });
});


it('shows a durable summary and distinguishes summarization from generation', () => {
  render(<ContextUsage {...props} data={{ ...data, compaction: 'compacted', compressed_messages: 20, summary: '用户需要保留来源与日期。' }} />);
  fireEvent.click(screen.getByText('约 32,000'));
  expect(screen.getByText(/已压缩 20 条较早消息/)).toBeVisible();
  fireEvent.click(screen.getByText('查看上下文摘要'));
  expect(screen.getByText('用户需要保留来源与日期。')).toBeVisible();
});
