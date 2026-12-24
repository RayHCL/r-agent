import { useEffect, useState } from 'react';

const KEY = 'r-agent.drafts.v1';
function read(): Record<string, string> {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(KEY) || '{}');
    if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
    return Object.fromEntries(Object.entries(value).filter(([id, text]) => (id === 'new' || /^ses_[a-f0-9]{32}$/.test(id)) && typeof text === 'string'));
  } catch { return {}; }
}

export function useDrafts() {
  const [drafts, setDrafts] = useState(read);
  const [saveError, setSaveError] = useState(false);
  useEffect(() => {
    try {
      const nonempty = Object.fromEntries(Object.entries(drafts).filter(([, text]) => text.length));
      localStorage.setItem(KEY, JSON.stringify(nonempty)); setSaveError(false);
    } catch { setSaveError(true); }
  }, [drafts]);
  return { drafts, setDrafts, saveError };
}
