import { useEffect, useRef, useState } from 'react';
import { ApiError } from '../lib/api';
import { titleSettingsApi, type ModelConfiguration, type TitleConfiguration } from '../lib/modelSettings';

export function SessionTitleSettings({ models, disabled, onSaved, onBusy }: {
  models: ModelConfiguration[]; disabled: boolean; onSaved?: () => void | Promise<void>;
  onBusy?: (busy: boolean) => void;
}) {
  const [config, setConfig] = useState<TitleConfiguration | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const mounted = useRef(false);
  const saving = useRef(false);
  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    setConfig(null); setError(null);
    void titleSettingsApi.get(controller.signal).then(value => {
      if (!controller.signal.aborted) setConfig(value);
    }).catch(() => { if (!controller.signal.aborted) setError('自动命名配置加载失败，请重试。'); });
    return () => { mounted.current = false; controller.abort(); };
  }, [reload]);

  async function save() {
    if (!config || saving.current || disabled) return;
    saving.current = true; setBusy(true); onBusy?.(true); setError(null); setNotice(null);
    try {
      const saved = await titleSettingsApi.save(config);
      if (!mounted.current) return;
      setConfig(saved); setNotice('命名设置已保存');
      try { await onSaved?.(); }
      catch { if (mounted.current) setNotice('设置已保存，请刷新会话列表查看标题。'); }
    } catch (cause) {
      if (mounted.current) setError(cause instanceof ApiError && ['model_not_found', 'model_unavailable'].includes(cause.code)
        ? '命名模型不可用，请检查模型配置和密钥。' : '命名设置未能保存，请重新加载确认后重试。');
    } finally { saving.current = false; onBusy?.(false); if (mounted.current) setBusy(false); }
  }
  const missing = config?.model && !models.some(model => model.id === config.model);
  return <section className="session-title-settings" aria-label="会话自动命名">
    <h3>会话自动命名</h3>
    <p className="model-field-help">选择一个小参数量模型，独立生成简短标题，不影响聊天模型。</p>
    {config && <>
      <label className="model-field">命名模型<select aria-label="命名模型" disabled={disabled || busy} value={config.model ?? ''} onChange={event => { setConfig({ ...config, model: event.target.value || null }); setNotice(null); }}>
        <option value="">仅截取首条消息</option>
        {missing && <option value={config.model!} disabled>{config.model}（已不可用）</option>}
        {models.map(model => <option key={model.id} value={model.id} disabled={model.auth_mode !== 'none' && !model.api_key_configured}>{model.id}{model.auth_mode !== 'none' && !model.api_key_configured ? '（缺少密钥）' : ''}</option>)}
      </select></label>
      <p className="model-field-help">先添加并保存小模型，再在此选择。未选择或调用失败时使用消息摘要；手动名称会保留。</p>
      <button type="button" className="secondary-button" disabled={disabled || busy || !!missing} onClick={() => void save()}>{busy ? '正在保存命名设置…' : '保存命名设置'}</button>
    </>}
    {!config && !error && <p role="status" className="model-field-help">正在加载命名设置…</p>}
    {error && <p role="alert" className="field-error">{error}</p>}
    {error && <button type="button" className="model-reload-button" disabled={busy} onClick={() => setReload(value => value + 1)}>重新加载命名设置</button>}
    {notice && <p role="status" className="model-field-help">{notice}</p>}
  </section>;
}
