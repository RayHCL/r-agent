import { useEffect, useId, useRef, useState, type KeyboardEvent } from 'react';
import { Check, ChevronDown, Search, Settings2, Sparkles, Wrench } from 'lucide-react';
import type { ModelInfo } from '../lib/types';
import { Dialog } from './Dialog';
import '../model-selector.css';

const protocolNames: Record<ModelInfo['protocol'], string> = {
  openai_chat: 'OpenAI Chat', openai_responses: 'OpenAI Responses', anthropic_messages: 'Anthropic',
};
const selectable = (model: ModelInfo) => model.available && model.supports_streaming;

export function ModelSelector({ models, value, disabled, onChange, onManage }: {
  models: ModelInfo[]; value?: string; disabled?: boolean;
  onChange: (id: string) => void; onManage: () => void;
}) {
  const [open, setOpen] = useState(false);
  const selected = models.find(model => model.id === value);
  useEffect(() => { if (disabled) setOpen(false); }, [disabled]);

  return <>
    <button type="button" className="model-selector-trigger" aria-label="选择模型"
      aria-haspopup="dialog" aria-expanded={open} disabled={disabled}
      title={selected?.id || '选择或配置模型'} onClick={() => setOpen(true)}>
      <Sparkles size={15} /><span>{selected?.id || '选择模型'}</span><ChevronDown size={13} />
    </button>
    {open && <ModelPicker models={models} value={value} onClose={() => setOpen(false)}
      onChange={id => { onChange(id); setOpen(false); }}
      onManage={() => { setOpen(false); onManage(); }} />}
  </>;
}

function ModelPicker({ models, value, onClose, onChange, onManage }: {
  models: ModelInfo[]; value?: string; onClose: () => void;
  onChange: (id: string) => void; onManage: () => void;
}) {
  const id = useId();
  const [search, setSearch] = useState('');
  const [toolsOnly, setToolsOnly] = useState(false);
  const [activeId, setActiveId] = useState(value);
  const input = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const query = search.trim().toLocaleLowerCase();
  const filtered = models.filter(model => (!toolsOnly || model.supports_tools)
    && `${model.id} ${protocolNames[model.protocol]}`.toLocaleLowerCase().includes(query));
  const available = filtered.filter(selectable);
  const active = available.find(model => model.id === activeId) || available[0];
  const optionId = (model: ModelInfo) => `${id}-option-${models.indexOf(model)}`;

  // Let Dialog capture the opener before moving focus into the search field.
  useEffect(() => { input.current?.focus(); }, []);
  useEffect(() => {
    list.current?.querySelector('[data-active="true"]')?.scrollIntoView?.({ block: 'nearest' });
  }, [active?.id]);

  function select(model: ModelInfo) { if (selectable(model)) onChange(model.id); }
  function navigate(event: KeyboardEvent<HTMLInputElement>) {
    if (event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (!available.length) return;
      const current = active ? available.indexOf(active) : -1;
      setActiveId(available[(current + (event.key === 'ArrowDown' ? 1 : -1) + available.length) % available.length].id);
    }
    if (event.key === 'Enter') {
      // This dialog can be opened inside the chat form; never submit a chat.
      event.preventDefault();
      if (active) select(active);
    }
  }

  return <Dialog title="选择模型" onClose={onClose}>
    <div className="model-picker">
      <p className="model-picker-description">选择本次对话使用的模型，能力以当前配置为准。</p>
      <div className="model-picker-search"><Search size={17} />
        <input ref={input} type="text" role="combobox" aria-label="搜索模型"
          aria-expanded="true" aria-controls={`${id}-list`} aria-autocomplete="list"
          aria-activedescendant={active ? optionId(active) : undefined}
          placeholder="搜索模型名称或协议…" value={search}
          onChange={event => setSearch(event.target.value)} onKeyDown={navigate} />
      </div>
      <div className="model-picker-filters" role="group" aria-label="模型筛选">
        <button type="button" aria-pressed={!toolsOnly} onClick={() => { setToolsOnly(false); input.current?.focus(); }}>全部模型</button>
        <button type="button" aria-pressed={toolsOnly} onClick={() => { setToolsOnly(true); input.current?.focus(); }}><Wrench size={13} />支持工具</button>
        <span aria-live="polite">{filtered.length} 个模型</span>
      </div>
      <div ref={list} className="model-picker-list" id={`${id}-list`} role="listbox" aria-label="模型列表">
        {filtered.map(model => <button type="button" role="option" key={model.id} id={optionId(model)}
          aria-label={model.id} aria-selected={model.id === value} aria-describedby={`${optionId(model)}-details`}
          data-active={model.id === active?.id} tabIndex={-1} disabled={!selectable(model)}
          className="model-picker-option" onClick={() => select(model)}>
          <span className="model-picker-icon"><Sparkles size={18} /></span>
          <span className="model-picker-option-body"><strong>{model.id}</strong>
            <span className="model-picker-details" id={`${optionId(model)}-details`}>
              <span>{protocolNames[model.protocol]}</span>
              {selectable(model) ? <>
                <span className={model.supports_tools ? 'model-capability' : ''}>{model.supports_tools ? '工具调用' : '文本对话'}</span>
                <span>流式输出</span>
                {model.context_window_tokens != null && <span>{model.context_window_tokens.toLocaleString()} tokens 上下文</span>}
              </> : <span className="model-unavailable">{!model.available ? '暂不可用，请检查配置' : '不支持流式对话'}</span>}
            </span>
          </span>
          {model.id === value && <Check size={17} className="model-picker-check" />}
        </button>)}
      </div>
      {!filtered.length && <div className="model-picker-empty" role="status"><Search size={24} />
        <strong>{models.length ? '没有找到匹配的模型' : '还没有配置模型'}</strong>
        <p>{models.length ? '试试其他关键词，或切换到全部模型。' : '添加模型服务后，即可开始对话。'}</p>
        {models.length > 0 && <button type="button" onClick={() => { setSearch(''); setToolsOnly(false); input.current?.focus(); }}>重置筛选</button>}
      </div>}
      <footer className="model-picker-footer"><span>↑ ↓ 选择 · Enter 确认</span><button type="button" onClick={onManage}><Settings2 size={15} />管理模型</button></footer>
    </div>
  </Dialog>;
}
