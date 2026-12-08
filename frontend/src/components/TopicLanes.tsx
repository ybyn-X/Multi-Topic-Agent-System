import { LAYER_LABELS } from '../model/attribution';
import type { TopicLane } from '../model/overview';
import { durationMs } from '../model/graph';
import { formatDuration } from '../model/timeline';

interface Props {
  lanes: TopicLane[];
  selected: string | null;
  onSelect: (taskId: string) => void;
  now: number;
}

const STATUS_TEXT: Record<string, string> = {
  accepted: '已受理', running: '运行中', succeeded: '成功', failed: '失败', interrupted: '中断', cancelled: '已取消',
};

export function TopicLanes({ lanes, selected, onSelect, now }: Props) {
  if (!lanes.length) return <div className="empty">暂无任务。连接服务后自动订阅 GET /stream 并轮询 GET /tasks。</div>;
  return (
    <div className="lanes">
      {lanes.map((lane) => {
        const counts = lane.totals ?? lane.counts;
        return (
        <section key={lane.topic} className={`lane ${lane.alarm ? 'alarm' : ''}`}>
          <header>
            <span className="lane-name">{lane.topic}</span>
            <span className="lane-counts" title={lane.totals ? '全量计数（GET /status topics_summary）' : '当前已加载任务页计数'}>
              {Object.entries(counts).map(([status, count]) => (
                <span key={status} className={`pill s-${status}`}>{STATUS_TEXT[status] ?? status} {count}</span>
              ))}
            </span>
          </header>
          <ul>
            {lane.tasks.map((task) => (
              <li key={task.task_id}>
                <button
                  type="button"
                  className={`task-card s-${task.status} ${task.alarm ? 'flash' : ''} ${selected === task.task_id ? 'selected' : ''}`}
                  onClick={() => onSelect(task.task_id)}
                >
                  <span className="task-id">{task.task_id.slice(0, 12)}</span>
                  <span className="task-status">{STATUS_TEXT[task.status] ?? task.status}</span>
                  <span className="task-dur">{formatDuration(durationMs(task.started_at ?? task.accepted_at, task.ended_at, now))}</span>
                  {task.layer && <span className={`layer-badge l-${task.layer}`} title={LAYER_LABELS[task.layer]}>{LAYER_LABELS[task.layer]}</span>}
                  {task.active_node_keys && task.active_node_keys.length > 0 && (
                    <span className="task-active" title="活跃节点（GET /stream）">▶ {task.active_node_keys.join(', ')}</span>
                  )}
                </button>
              </li>
            ))}
            {!lane.tasks.length && <li className="lane-empty">无任务</li>}
          </ul>
        </section>
        );
      })}
    </div>
  );
}
