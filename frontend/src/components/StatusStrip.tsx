import type { StatusOverview } from '../api/types';
import { resourceViews } from '../model/overview';

function shortTime(value: string | null | undefined): string {
  if (!value) return '—';
  const t = Date.parse(value);
  return Number.isNaN(t) ? value : new Date(t).toLocaleTimeString();
}

function Gauge({ label, active, queued, activeLimit, queueLimit, live }: {
  label: string; active: number | null; queued: number | null; activeLimit: number; queueLimit: number; live: boolean;
}) {
  const ratio = active !== null && activeLimit > 0 ? Math.min(1, active / activeLimit) : 0;
  const qRatio = queued !== null && queueLimit > 0 ? Math.min(1, queued / queueLimit) : 0;
  const hot = ratio >= 1 && qRatio >= 1;
  return (
    <div className={`gauge ${hot ? 'hot' : ''}`} title={live ? '实时水位（OBS-01）' : '仅启动限额；实时水位待 OBS-01'}>
      <span className="gauge-label">{label}</span>
      <div className="gauge-bar"><div style={{ width: `${ratio * 100}%` }} /></div>
      <span className="gauge-num">
        执行 {active ?? '—'}/{activeLimit} · 排队 {queued ?? '—'}/{queueLimit}
      </span>
    </div>
  );
}

export function StatusStrip({ status, error, alarms }: { status: StatusOverview | null; error: string | null; alarms: number }) {
  return (
    <section className="status-strip">
      <div className="metric"><span>活跃任务</span><b>{status?.active_tasks ?? '—'}</b></div>
      <div className="metric"><span>Agent</span><b>{status?.agent_count ?? '—'}</b></div>
      <div className="metric"><span>Topic</span><b>{status?.topic_count ?? '—'}</b></div>
      <div className="metric"><span>revision</span><b>{status?.revision ?? '—'}</b></div>
      <div className="metric"><span>reload_at</span><b className="small">{shortTime(status?.reload_at)}</b></div>
      <div className={`metric ${status?.last_reload?.status === 'failed' ? 'bad' : ''}`}>
        <span>last_reload</span>
        <b className="small">{status ? `${status.last_reload.status} ${status.last_reload.at ? shortTime(status.last_reload.at) : ''}` : '—'}</b>
      </div>
      <div className="gauges">
        {resourceViews(status).map((r) => (
          <Gauge key={r.name} label={r.name.toUpperCase()} active={r.active} queued={r.queued} activeLimit={r.activeLimit} queueLimit={r.queueLimit} live={r.live} />
        ))}
      </div>
      <div className={`metric alarm ${alarms ? 'on' : ''}`}><span>告警任务</span><b>{alarms}</b></div>
      {error && <div className="strip-error">{error}</div>}
    </section>
  );
}
