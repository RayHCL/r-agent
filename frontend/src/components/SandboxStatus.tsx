import { useEffect, useState } from 'react';
import { Box, Check, CircleAlert, LoaderCircle } from 'lucide-react';
import type { RunStatus, RunView, SandboxStatus as Status } from '../lib/types';
import '../sandbox-status.css';

const labels: Record<Status, string> = {
  creating: '创建中', running: '运行中', releasing: '释放中', released: '已释放',
  failed: '创建失败', unknown: '状态未确认',
};
const descriptions: Record<Status, string> = {
  creating: '正在准备文件工具运行环境。', running: '本轮文件工具复用此容器。',
  releasing: '正在删除容器并确认停止。', released: '容器已删除，会话文件保留。',
  failed: '未能创建沙箱，请检查服务和镜像。', unknown: '未确认容器已删除，请检查 Docker 或服务日志。',
};
const active = new Set<Status>(['creating', 'running', 'releasing']);

export function SandboxStatus({ sandboxes, runStatus }: { sandboxes: RunView['sandboxes']; runStatus?: RunStatus }) {
  const records = Object.values(sandboxes ?? {});
  const ticking = records.some(item => active.has(item.status));
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!ticking) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [ticking]);
  const running = runStatus && ['queued', 'running', 'cancelling'].includes(runStatus);
  return <section className="sandbox-status" aria-label="执行沙箱">
    <h3><Box size={14} />执行沙箱</h3>
    {!records.length && <p className="sandbox-empty">{running
      ? '尚未创建，调用文件工具时自动启用。'
      : '暂无沙箱状态记录，较早的运行可能未记录。'}</p>}
    {records.map(item => {
      const live = active.has(item.status);
      const elapsed = item.duration_ms + (live ? Math.max(0, now - Date.parse(item.updatedAt)) : 0);
      return <div className={`sandbox-record sandbox-${item.status}`} key={item.lease_id}>
        <div className="sandbox-state-row"><span className="sandbox-state" role="status">
          {live ? <LoaderCircle size={13} className="spin" /> : item.status === 'released' ? <Check size={13} /> : <CircleAlert size={13} />}
          {labels[item.status]}</span><span className="sandbox-duration">历时 {(elapsed / 1000).toFixed(1)} 秒</span></div>
        <p>{descriptions[item.status]}</p>
        {item.sandbox_id && <div className="sandbox-id"><span>沙箱 ID</span><code>{item.sandbox_id}</code></div>}
        {item.error && <small className="sandbox-error">{item.error.code}</small>}
      </div>;
    })}
  </section>;
}
