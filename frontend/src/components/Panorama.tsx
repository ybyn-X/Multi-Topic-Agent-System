import type { ProgressNode, TaskSummary } from '../api/types';
import type { TopicLane } from '../model/overview';
import { durationMs } from '../model/graph';
import { formatDuration, STATUS_TEXT } from '../model/format';

interface Props {
  lanes: TopicLane[];
  onSelect: (taskId: string, nodeKey?: string) => void;
  now: number;
  live: boolean;
  configuredTopics?: string[];
}

export function FailureHover({ task, node, peers, live }: {
  task: TaskSummary; node: ProgressNode; peers: TaskSummary[]; live: boolean;
}) {
  const running = peers.filter((p) => p.task_id !== task.task_id && p.status === 'running'
    && p.workflow_healthy === true && p.nodes?.some((n) => n.status === 'running')
    && !p.nodes.some((n) => n.status === 'failed')).length;
  return <>
    <strong>{task.topic} · {node.node_key}</strong>
    <span>{node.failure?.human_reason ?? '节点执行失败'}</span>
    <span>{task.workflow_healthy === true ? '工作流程序正常运行' : task.workflow_healthy === false ? '工作流编排异常' : '工作流健康状态待确认'}</span>
    <span>{node.failure?.impact === 'task' ? '影响范围：当前任务，故障隔离在该节点' : node.failure?.impact === 'workflow' ? '影响范围：工作流' : '影响范围待确认'}</span>
    <span>{!live ? '全景流未连接，同伴进度待更新' : running ? `同主题 ${running} 条同伴任务正常推进` : '暂无正在推进的同主题同伴证据'}</span>
  </>;
}

/** The default view is the concurrent chain panorama; no task needs selecting. */
export function Panorama({ lanes, onSelect, now, live, configuredTopics }: Props) {
  if (configuredTopics?.length === 0) return <><div className="empty" role="status">当前尚未配置 Topic 主题。请配置 config/topics/ 下的主题或 workflow_modules 后重载服务。</div>{lanes.length > 0 && <Panorama lanes={lanes} onSelect={onSelect} now={now} live={live} />}</>;
  if (!lanes.length) return <div className="empty">暂无任务或匹配的主题。</div>;
  return <div className="panorama">
    {lanes.map((lane) => <section key={lane.topic} className={`topic-lane ${lane.alarm ? 'alarm' : ''}`} aria-label={`${lane.topic} 主题链路`}>
      <header><h2>{lane.topic}</h2><div className="lane-counts" title={lane.totals ? '全量任务计数' : '当前已加载任务计数'}>
        {Object.entries(lane.totals ?? lane.counts).map(([status, count]) => <span key={status} className={`pill s-${status}`}>{STATUS_TEXT[status] ?? status} {count}</span>)}
      </div></header>
      {!lane.tasks.length && <p className="muted">该主题暂无任务</p>}
      {lane.sessions.map((session, index) => <article key={session.key} className={`chain s-${session.latest.status} ${session.alarm ? 'alarm' : ''}`} aria-label={`${lane.topic} 会话链路 ${index + 1}`}>
        <div className="chain-head">
          <button className="chain-open" onClick={() => onSelect(session.latest.task_id)} aria-label={`展开 ${lane.topic} 链路 ${index + 1}`}>
            会话链路 {index + 1} · 已加载 {session.turns.length} 轮 <span className={`pill s-${session.latest.status}`}>最新轮：{STATUS_TEXT[session.latest.status] ?? session.latest.status}</span> <span aria-hidden="true">↗</span>
          </button>
          {session.alarm && <span className="pill s-failed">含异常轮次</span>}
        </div>
        {session.turns.map((task, turnIndex) => {
          const nodes = task.nodes ?? [];
          const completed = nodes.filter((n) => n.status === 'succeeded').length;
          return <section key={task.task_id} aria-label={`第 ${turnIndex + 1} 轮`}>
            <div className="chain-head">
              <button className="chain-open" onClick={() => onSelect(task.task_id)} aria-label={`展开 ${lane.topic} 链路 ${index + 1} 第 ${turnIndex + 1} 轮`}>
                第 {turnIndex + 1} 轮 <span className={`pill s-${task.status}`}>{STATUS_TEXT[task.status] ?? task.status}</span> <span aria-hidden="true">↗</span>
              </button>
              <span className="muted">{new Date(task.accepted_at).toLocaleTimeString()} · 耗时 {formatDuration(durationMs(task.started_at ?? task.accepted_at, task.ended_at, now))}</span>
              <span className="muted">{nodes.length ? `已完成 ${completed} / 已启动 ${nodes.length} 个节点` : '尚无节点摘要，展开查看链路'}</span>
            </div>
            <ol className="node-progress" aria-label={`${lane.topic} 第 ${turnIndex + 1} 轮节点进度`}>
              {nodes.map((node) => {
                const tooltipId = `hover-${encodeURIComponent(task.task_id)}-${encodeURIComponent(node.node_run_id)}`;
                return <li key={node.node_run_id} className={`progress-stage n-${node.status}`}>
                  <button onClick={() => onSelect(task.task_id, node.node_key)} aria-describedby={node.status === 'failed' ? tooltipId : undefined}>
                    <span>{node.status === 'failed' ? '!' : node.status === 'succeeded' ? '✓' : '●'}</span>
                    <strong>{node.node_key}</strong><small>{STATUS_TEXT[node.status] ?? node.status}</small>
                  </button>
                  {node.status === 'failed' && <div className="failure-hover" id={tooltipId} role="tooltip">
                    <FailureHover task={task} node={node} peers={lane.tasks} live={live} />
                  </div>}
                </li>;
              })}
            </ol>
          </section>;
        })}
      </article>)}
    </section>)}
  </div>;
}
