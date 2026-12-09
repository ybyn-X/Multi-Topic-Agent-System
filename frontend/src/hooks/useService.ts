import { useEffect, useReducer, useState } from 'react';
import { ApiError, ServiceClient, type StreamState } from '../api/client';
import type { GlobalStreamFrame } from '../api/types';
import { initialGlobalState, reduceGlobal, type GlobalStreamState } from '../model/globalStream';
import { initialStreamState, reduceStream, type TaskStreamState } from '../model/taskStream';

export function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 401) return '令牌无效或缺失（401）';
    if (error.status === 404) return `资源不存在（${error.code || '404'}）`;
    if (error.status === 503) return `存储不可用（${error.code || '503'}）`;
    return error.message;
  }
  if (error instanceof DOMException && error.name === 'AbortError') return '已取消';
  return '无法连接服务';
}

/** 低频轮询：组件卸载或依赖变化时中止在途请求。 */
export function usePolling<T>(fetcher: ((signal: AbortSignal) => Promise<T>) | null, intervalMs: number | null, refresh = 0) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);

  useEffect(() => {
    setData(null);
    setError(null);
    setUpdatedAt(null);
  }, [fetcher, intervalMs]);

  useEffect(() => {
    if (!fetcher) return undefined;
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | null = null;
    const tick = async () => {
      controller = new AbortController();
      try {
        const value = await fetcher(controller.signal);
        if (!alive) return;
        setData(value);
        setError(null);
        setUpdatedAt(Date.now());
      } catch (err) {
        if (!alive) return;
        setError(describeError(err));
      }
      if (alive && intervalMs !== null) timer = setTimeout(tick, intervalMs);
    };
    void tick();
    return () => {
      alive = false;
      controller?.abort();
      if (timer) clearTimeout(timer);
    };
  }, [fetcher, intervalMs, refresh]);

  return { data, error, updatedAt };
}

export function useTaskStream(client: ServiceClient | null, taskId: string | null) {
  const [state, dispatch] = useReducer(
    (current: TaskStreamState, action: { type: 'reset' } | { type: 'frame'; frame: Parameters<typeof reduceStream>[1] }) =>
      action.type === 'reset' ? initialStreamState : reduceStream(current, action.frame),
    initialStreamState,
  );
  const [connection, setConnection] = useState<{ state: StreamState; detail?: string }>({ state: 'closed' });
  const [lastBeat, setLastBeat] = useState<number | null>(null);

  useEffect(() => {
    dispatch({ type: 'reset' });
    if (!client || !taskId) {
      setConnection({ state: 'closed' });
      return undefined;
    }
    const controller = new AbortController();
    client
      .streamTask(taskId, {
        onFrame: (frame) => { if (!controller.signal.aborted) dispatch({ type: 'frame', frame }); },
        onState: (s, detail) => { if (!controller.signal.aborted) setConnection({ state: s, detail }); },
        onHeartbeat: () => { if (!controller.signal.aborted) setLastBeat(Date.now()); },
      }, { signal: controller.signal })
      .catch((err) => {
        if (!controller.signal.aborted) setConnection({ state: 'failed', detail: describeError(err) });
      });
    return () => controller.abort();
  }, [client, taskId]);

  return { ...state, connection, lastBeat };
}

/** 订阅 GET /stream 全局摘要流；失败或重试耗尽时调用方回退到轮询数据。 */
export function useGlobalStream(client: ServiceClient | null) {
  const [state, dispatch] = useReducer(
    (current: GlobalStreamState, action: { type: 'reset' } | { type: 'frame'; frame: GlobalStreamFrame }) =>
      action.type === 'reset' ? initialGlobalState : reduceGlobal(current, action.frame),
    initialGlobalState,
  );
  const [connection, setConnection] = useState<{ state: StreamState; detail?: string }>({ state: 'closed' });

  useEffect(() => {
    dispatch({ type: 'reset' });
    if (!client) {
      setConnection({ state: 'closed' });
      return undefined;
    }
    const controller = new AbortController();
    client
      .streamGlobal({
        onFrame: (frame) => { if (!controller.signal.aborted) dispatch({ type: 'frame', frame }); },
        onState: (s, detail) => { if (!controller.signal.aborted) setConnection({ state: s, detail }); },
      }, { signal: controller.signal })
      .catch((err) => {
        if (!controller.signal.aborted) setConnection({ state: 'failed', detail: describeError(err) });
      });
    return () => controller.abort();
  }, [client]);

  return { ...state, connection };
}

/** 每秒刷新的时钟，用于进行中节点的耗时展示。 */
export function useNow(active: boolean, intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return undefined;
    const timer = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(timer);
  }, [active, intervalMs]);
  return now;
}
