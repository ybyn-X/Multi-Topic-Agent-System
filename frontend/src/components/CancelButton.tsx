import { useEffect, useState } from 'react';
import type { ServiceClient } from '../api/client';
import { isTerminal, type TaskRecord } from '../api/types';
import { describeError } from '../hooks/useService';

interface Props {
  client: ServiceClient;
  task: TaskRecord;
  /** 取消请求返回的最新 TaskRecord；终态最终仍以任务 SSE 的 terminal 帧为准 */
  onCancelled?: (record: TaskRecord) => void;
  /** 测试注入，默认使用 window.confirm */
  confirm?: (message: string) => boolean;
}

/** SRV-04 POST /tasks/{id}/cancel：仅对 accepted / running 任务可用，重复请求安全。 */
export function CancelButton({ client, task, onCancelled, confirm = (m) => window.confirm(m) }: Props) {
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    setPending(false);
    setMessage(null);
  }, [task.task_id]);

  if (isTerminal(task.status)) return message ? <span className="cancel-msg">{message}</span> : null;

  const cancel = async () => {
    if (!confirm(`取消任务 ${task.task_id}？运行中的节点将协作式停止。`)) return;
    setPending(true);
    setMessage(null);
    try {
      const record = await client.cancelTask(task.task_id);
      setMessage(record.status === 'cancelled' ? '已取消' : `任务已为 ${record.status}`);
      onCancelled?.(record);
    } catch (error) {
      setMessage(`取消失败：${describeError(error)}`);
    } finally {
      setPending(false);
    }
  };

  return (
    <span className="cancel-ctl">
      <button type="button" className="danger" disabled={pending} onClick={() => void cancel()}>
        {pending ? '取消中…' : '取消任务'}
      </button>
      {message && <span className="cancel-msg">{message}</span>}
    </span>
  );
}
