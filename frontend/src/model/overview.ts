// L1 全局态势：按 Topic 分组并把 failed / interrupted 任务置顶。
import type { StatusOverview, TaskSummary } from '../api/types';
import { attributeSummary, type FailureLayer } from './attribution';

export interface TopicLane {
  topic: string;
  tasks: Array<TaskSummary & { layer: FailureLayer | null; alarm: boolean }>;
  sessions: SessionChain[];
  /** 当前已加载任务页内的状态计数 */
  counts: Record<string, number>;
  /** GET /status topics_summary 的全量计数（仅非零项）；后端未提供时为 null */
  totals: Record<string, number> | null;
  alarm: boolean;
}

export interface SessionChain {
  key: string;
  turns: TaskSummary[];
  latest: TaskSummary;
  alarm: boolean;
}

const STATUS_RANK: Record<string, number> = { failed: 0, interrupted: 1, cancelled: 2, running: 3, accepted: 4, succeeded: 5 };

export function isAlarm(status: string): boolean {
  return status === 'failed' || status === 'interrupted';
}

export function groupByTopic(
  tasks: TaskSummary[],
  knownTopics: string[] = [],
  topicsSummary?: StatusOverview['topics_summary'] | null,
): TopicLane[] {
  const lanes = new Map<string, TopicLane>();
  const lane = (topic: string) => {
    let value = lanes.get(topic);
    if (!value) {
      value = { topic, tasks: [], sessions: [], counts: {}, totals: null, alarm: false };
      lanes.set(topic, value);
    }
    return value;
  };
  for (const topic of knownTopics) lane(topic);
  for (const topic of Object.keys(topicsSummary ?? {})) lane(topic);
  for (const task of tasks) {
    const target = lane(task.topic);
    const alarm = isAlarm(task.status);
    target.tasks.push({ ...task, layer: attributeSummary(task), alarm });
    target.counts[task.status] = (target.counts[task.status] ?? 0) + 1;
    target.alarm ||= alarm;
  }
  for (const value of lanes.values()) {
    const bucket = topicsSummary?.[value.topic];
    if (bucket) {
      value.totals = Object.fromEntries(
        Object.entries(bucket).filter((entry): entry is [string, number] => typeof entry[1] === 'number' && entry[1] > 0),
      );
    }
    value.tasks.sort((a, b) => (STATUS_RANK[a.status] ?? 9) - (STATUS_RANK[b.status] ?? 9)
      || b.accepted_at.localeCompare(a.accepted_at) || a.task_id.localeCompare(b.task_id));
    const sessions = new Map<string, TaskSummary[]>();
    for (const task of value.tasks) {
      // Separate namespaces keep a standalone task from colliding with a Session ID.
      const key = JSON.stringify(task.session_id == null ? ['task', task.task_id] : ['session', task.session_id]);
      const turns = sessions.get(key) ?? [];
      turns.push(task);
      sessions.set(key, turns);
    }
    value.sessions = [...sessions].map(([key, turns]) => {
      turns.sort((a, b) => a.accepted_at.localeCompare(b.accepted_at) || a.task_id.localeCompare(b.task_id));
      return { key, turns, latest: turns[turns.length - 1], alarm: turns.some(t => isAlarm(t.status)) };
    }).sort((a, b) => Number(b.alarm) - Number(a.alarm)
      || b.latest.accepted_at.localeCompare(a.latest.accepted_at) || a.key.localeCompare(b.key));
  }
  return [...lanes.values()].sort((a, b) => Number(b.alarm) - Number(a.alarm) || a.topic.localeCompare(b.topic));
}

export interface ResourceView {
  name: 'io' | 'cpu';
  active: number | null;
  queued: number | null;
  activeLimit: number;
  queueLimit: number;
  /** 是否来自 OBS-01 实时水位；否则只有启动限额 */
  live: boolean;
}

export function resourceViews(status: StatusOverview | null): ResourceView[] {
  if (!status) return [];
  const out: ResourceView[] = [];
  const io = status.resources?.io;
  out.push(io
    ? { name: 'io', active: io.active, queued: io.queued, activeLimit: io.active_limit, queueLimit: io.queue_limit, live: true }
    : { name: 'io', active: null, queued: null, activeLimit: status.io_limits?.active ?? 0, queueLimit: status.io_limits?.queued ?? 0, live: false });
  const cpu = status.resources?.cpu;
  if (cpu) out.push({ name: 'cpu', active: cpu.active, queued: cpu.queued, activeLimit: cpu.active_limit, queueLimit: cpu.queue_limit, live: true });
  return out;
}
