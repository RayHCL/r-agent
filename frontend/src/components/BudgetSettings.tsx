import type { RunBudget } from '../lib/types';
import './budget-settings.css';

const fields = [
  { key: 'max_tool_calls', label: '工具调用次数', max: 10000, placeholder: '默认 64' },
  { key: 'max_active_seconds', label: '执行时长（秒）', max: 86400, placeholder: '默认 1800' },
  { key: 'max_total_tokens', label: '累计 Token', max: 1_000_000_000, placeholder: '默认不限' },
] as const;

export type BudgetDraft = Partial<Record<keyof RunBudget, string>>;

function invalid(value: string | undefined, max: number) {
  return !!value && (!/^[1-9]\d*$/.test(value) || Number(value) > max);
}

export function restoreBudget(saved: unknown): BudgetDraft {
  const draft: BudgetDraft = {};
  if (saved && typeof saved === 'object') {
    for (const { key, max } of fields) {
      const value = (saved as Record<string, unknown>)[key];
      if (typeof value === 'string' && !invalid(value, max)) draft[key] = value;
    }
  }
  return draft;
}

export function budgetOptions(draft: BudgetDraft) {
  const budget: Partial<RunBudget> = {};
  for (const { key, max } of fields) {
    const value = draft[key];
    if (invalid(value, max)) return null;
    if (value) budget[key] = Number(value);
  }
  return Object.keys(budget).length ? { budget } : {};
}

export function BudgetSettings({ draft, onChange }: {
  draft: BudgetDraft; onChange: (value: BudgetDraft) => void;
}) {
  return <fieldset className="run-budget">
    <legend>单次任务预算</legend>
    <div className="budget-fields">
      {fields.map(({ key, label, max, placeholder }) => {
        const bad = invalid(draft[key], max);
        return <label key={key}>{label}
          <input className="text-input" aria-label={label} type="text" inputMode="numeric"
            value={draft[key] ?? ''} placeholder={placeholder} aria-invalid={bad}
            onChange={event => onChange({ ...draft, [key]: event.target.value })} />
          {bad && <span className="field-error">请输入 1 至 {max.toLocaleString('zh-CN')} 的整数</span>}
        </label>;
      })}
    </div>
    <p className="field-help">留空使用默认值。排队和等待审批不计时。累计用量包含输入、输出和自动摘要，模型未返回用量时按估算值计算。</p>
  </fieldset>;
}
