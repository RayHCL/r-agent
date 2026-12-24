import { fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { StrictMode } from 'react';
import { beforeAll, describe, expect, it, vi } from 'vitest';
import { ModelSelector } from './ModelSelector';
import type { ModelInfo } from '../lib/types';

const model: ModelInfo = { id: 'local-text', protocol: 'openai_chat', available: true, supports_tools: false, supports_streaming: true, supported_options: [] };
const models: ModelInfo[] = [model,
  { ...model, id: 'agent-tools-with-a-very-long-model-name-20261102', supports_tools: true, context_window_tokens: 128000 },
  { ...model, id: 'unconfigured', available: false },
  { ...model, id: 'non-streaming', supports_streaming: false },
];
beforeAll(() => Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
  configurable: true, value(this: HTMLDialogElement) { this.open = true; },
}));
function setup(values = models) {
  const onChange = vi.fn(); const onManage = vi.fn(); const onSubmit = vi.fn(event => event.preventDefault());
  const result = render(<form onSubmit={onSubmit}><ModelSelector models={values} value="local-text" onChange={onChange} onManage={onManage} /></form>);
  fireEvent.click(screen.getByRole('button', { name: '选择模型' }));
  return { ...result, onChange, onManage, onSubmit };
}

describe('model picker', () => {
  it('shows full names and configured capabilities, and blocks unavailable models', () => {
    const { onChange } = setup();
    const tools = screen.getByRole('option', { name: models[1].id });
    expect(tools).toHaveTextContent(models[1].id);
    expect(tools).toHaveTextContent('128,000 tokens 上下文');
    expect(tools).toHaveTextContent('工具调用');
    expect(screen.getByRole('option', { name: 'local-text' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('option', { name: 'unconfigured' })).toBeDisabled();
    expect(screen.getByRole('option', { name: 'non-streaming' })).toBeDisabled();
    fireEvent.click(screen.getByRole('option', { name: 'unconfigured' }));
    expect(onChange).not.toHaveBeenCalled();
  });

  it('searches by name and protocol and offers recovery from no results', async () => {
    const user = userEvent.setup(); setup();
    const search = screen.getByRole('combobox', { name: '搜索模型' });
    await user.type(search, 'AGENT-TOOLS');
    expect(screen.getAllByRole('option')).toHaveLength(1);
    await user.clear(search); await user.type(search, 'OpenAI Chat');
    expect(screen.getAllByRole('option')).toHaveLength(4);
    await user.clear(search); await user.type(search, 'unknown');
    expect(search).not.toHaveAttribute('aria-activedescendant');
    expect(screen.getByRole('status')).toHaveTextContent('没有找到匹配的模型');
    await user.click(screen.getByRole('button', { name: '重置筛选' }));
    expect(search).toHaveValue(''); expect(screen.getAllByRole('option')).toHaveLength(4);
  });

  it('filters tool-capable models and selects with keyboard without submitting a chat', async () => {
    const user = userEvent.setup(); const { onChange, onSubmit } = setup();
    await user.click(screen.getByRole('button', { name: '支持工具' }));
    const search = screen.getByRole('combobox', { name: '搜索模型' });
    expect(search).toHaveFocus();
    expect(screen.getAllByRole('option')).toHaveLength(1);
    await user.keyboard('{Enter}');
    expect(onChange).toHaveBeenCalledWith(models[1].id);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('moves through available options and skips disabled entries', () => {
    const { onChange } = setup(); const search = screen.getByRole('combobox', { name: '搜索模型' });
    fireEvent.keyDown(search, { key: 'ArrowUp' });
    expect(search).toHaveAttribute('aria-activedescendant', screen.getByRole('option', { name: models[1].id }).id);
    fireEvent.keyDown(search, { key: 'Enter' });
    expect(onChange).toHaveBeenCalledWith(models[1].id);
  });

  it('does not choose a model while confirming Chinese IME input', () => {
    const { onChange } = setup();
    fireEvent.keyDown(screen.getByRole('combobox', { name: '搜索模型' }), { key: 'Enter', isComposing: true });
    expect(onChange).not.toHaveBeenCalled();
  });

  it('closes without changing the model or submitting and restores the trigger focus', async () => {
    const user = userEvent.setup(); const onChange = vi.fn(); const onSubmit = vi.fn(event => event.preventDefault());
    render(<StrictMode><form onSubmit={onSubmit}><ModelSelector models={models} value="local-text" onChange={onChange} onManage={vi.fn()} /></form></StrictMode>);
    const trigger = screen.getByRole('button', { name: '选择模型' });
    await user.click(trigger);
    await user.click(screen.getByRole('button', { name: '关闭弹窗' }));
    expect(onChange).not.toHaveBeenCalled(); expect(onSubmit).not.toHaveBeenCalled(); expect(trigger).toHaveFocus();
    await user.click(trigger);
    fireEvent(screen.getByRole('dialog'), new Event('cancel', { cancelable: true }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('offers model management when the catalog is empty', async () => {
    const { onManage, onSubmit } = setup([]);
    expect(screen.getByRole('status')).toHaveTextContent('还没有配置模型');
    fireEvent.click(screen.getByRole('button', { name: '管理模型' }));
    expect(onManage).toHaveBeenCalledOnce(); expect(onSubmit).not.toHaveBeenCalled();
  });

  it('recovers active selection when the catalog changes and closes when disabled', () => {
    const { rerender, onChange, onManage, onSubmit } = setup();
    const search = screen.getByRole('combobox', { name: '搜索模型' });
    fireEvent.keyDown(search, { key: 'ArrowDown' });
    rerender(<form onSubmit={onSubmit}><ModelSelector models={[model]} value={model.id} onChange={onChange} onManage={onManage} /></form>);
    expect(within(screen.getByRole('listbox')).getAllByRole('option')).toHaveLength(1);
    expect(search).toHaveAttribute('aria-activedescendant', screen.getByRole('option').id);
    rerender(<form onSubmit={onSubmit}><ModelSelector models={[model]} value={model.id} disabled onChange={onChange} onManage={onManage} /></form>);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });
});
