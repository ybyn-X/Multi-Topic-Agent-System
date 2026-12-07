// task_service HTTP/SSE 客户端。
// 安全约束：令牌只出现在 Authorization 请求头中，绝不拼进 URL，也不写入日志或持久存储。
import { SseParser, type RawSseFrame } from './sse';
import type {
  AgentsResponse,
  EventRecord,
  StatusOverview,
  StreamFrame,
  TaskPage,
  TaskRecord,
  TopicsResponse,
  ViewName,
} from './types';

export interface ServiceConfig {
  /** 空字符串表示同源（开发期经 Vite Proxy，生产期由 task_service 托管）。 */
  baseUrl: string;
  token: string;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
  ) {
    super(`HTTP ${status}${code ? ` ${code}` : ''}`);
    this.name = 'ApiError';
  }
}

type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export function buildUrl(baseUrl: string, path: string, query: Record<string, string | number | undefined> = {}): string {
  const base = baseUrl.trim().replace(/\/+$/, '');
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === '') continue;
    params.append(key, String(value));
  }
  const search = params.toString();
  return `${base}${path}${search ? `?${search}` : ''}`;
}

async function errorCode(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { error?: unknown };
    return typeof body.error === 'string' ? body.error : '';
  } catch {
    return '';
  }
}

export interface ListTasksQuery {
  status?: string;
  topic?: string;
  limit?: number;
  cursor?: string;
}

export type StreamState = 'connecting' | 'open' | 'reconnecting' | 'closed' | 'failed';

export interface StreamHandlers {
  onFrame: (frame: StreamFrame) => void;
  onState?: (state: StreamState, detail?: string) => void;
  onHeartbeat?: () => void;
}

export interface StreamOptions {
  view?: ViewName;
  /** 从该游标之后续传；0 表示从头。 */
  afterSeq?: number;
  signal?: AbortSignal;
  /** 重连退避基数（毫秒），测试可调小。 */
  retryBaseMs?: number;
  retryMaxMs?: number;
  /** 最大连续重连次数，超出后进入 failed。 */
  maxRetries?: number;
}

const sleep = (ms: number, signal?: AbortSignal) =>
  new Promise<void>((resolve) => {
    if (signal?.aborted) return resolve();
    const timer = setTimeout(resolve, ms);
    signal?.addEventListener('abort', () => {
      clearTimeout(timer);
      resolve();
    }, { once: true });
  });

export function decodeFrame(raw: RawSseFrame): StreamFrame | null {
  let data: unknown;
  try {
    data = JSON.parse(raw.data);
  } catch {
    return null;
  }
  switch (raw.event) {
    case 'snapshot':
    case 'terminal':
      return { event: raw.event, data: data as { task: TaskRecord; next_after_seq: number } };
    case 'workflow': {
      const id = raw.id !== null && /^\d+$/.test(raw.id) ? Number(raw.id) : null;
      return { event: 'workflow', id, data: data as EventRecord };
    }
    case 'error':
      return { event: 'error', data: data as { error: string } };
    default:
      return null;
  }
}

export class ServiceClient {
  private readonly fetchImpl: FetchLike;

  constructor(
    private readonly config: ServiceConfig,
    fetchImpl?: FetchLike,
  ) {
    this.fetchImpl = fetchImpl ?? ((input, init) => globalThis.fetch(input, init));
  }

  private headers(extra: Record<string, string> = {}): Record<string, string> {
    const headers: Record<string, string> = { Accept: 'application/json', ...extra };
    if (this.config.token) headers.Authorization = `Bearer ${this.config.token}`;
    return headers;
  }

  private async getJson<T>(path: string, query: Record<string, string | number | undefined> = {}, signal?: AbortSignal): Promise<T> {
    const response = await this.fetchImpl(buildUrl(this.config.baseUrl, path, query), {
      method: 'GET',
      headers: this.headers(),
      signal,
      cache: 'no-store',
      credentials: 'omit',
    });
    if (!response.ok) throw new ApiError(response.status, await errorCode(response));
    return (await response.json()) as T;
  }

  getStatus(signal?: AbortSignal) {
    return this.getJson<StatusOverview>('/status', {}, signal);
  }

  listTasks(query: ListTasksQuery = {}, signal?: AbortSignal) {
    return this.getJson<TaskPage>('/tasks', { ...query }, signal);
  }

  getTask(taskId: string, signal?: AbortSignal) {
    return this.getJson<TaskRecord>(`/tasks/${encodeURIComponent(taskId)}`, {}, signal);
  }

  getAgents(signal?: AbortSignal) {
    return this.getJson<AgentsResponse>('/agents', {}, signal);
  }

  getTopics(signal?: AbortSignal) {
    return this.getJson<TopicsResponse>('/topics', {}, signal);
  }

  /**
   * 消费 GET /tasks/{id}/stream 直到 terminal、不可恢复错误或 signal 中止。
   * 断线后用 Last-Event-ID 携带最后收到的 workflow 序号续传，不在 URL 中重复 after_seq。
   */
  async streamTask(taskId: string, handlers: StreamHandlers, options: StreamOptions = {}): Promise<void> {
    const { view = 'program', signal, retryBaseMs = 1000, retryMaxMs = 10000, maxRetries = 20 } = options;
    let lastSeq = options.afterSeq ?? 0;
    let attempt = 0;
    const setState = (state: StreamState, detail?: string) => handlers.onState?.(state, detail);

    while (!signal?.aborted) {
      setState(attempt === 0 ? 'connecting' : 'reconnecting', attempt ? `#${attempt}` : undefined);
      let terminal = false;
      try {
        const extra: Record<string, string> = { Accept: 'text/event-stream' };
        if (lastSeq > 0) extra['Last-Event-ID'] = String(lastSeq);
        const response = await this.fetchImpl(buildUrl(this.config.baseUrl, `/tasks/${encodeURIComponent(taskId)}/stream`, { view }), {
          method: 'GET',
          headers: this.headers(extra),
          signal,
          cache: 'no-store',
          credentials: 'omit',
        });
        if (!response.ok) {
          const error = new ApiError(response.status, await errorCode(response));
          // 鉴权、未知任务、参数错误不可通过重试恢复
          if ([400, 401, 403, 404].includes(response.status)) {
            setState('failed', error.message);
            throw error;
          }
          throw error;
        }
        if (!response.body) throw new ApiError(response.status, 'NO_BODY');
        setState('open');
        attempt = 0;
        let streamError: string | null = null;
        const parser = new SseParser(
          (raw) => {
            const frame = decodeFrame(raw);
            if (!frame) return;
            if (frame.event === 'workflow') {
              const seq = frame.id ?? frame.data.seq;
              if (typeof seq === 'number' && seq <= lastSeq) return; // 续传去重
              if (typeof seq === 'number') lastSeq = seq;
            } else if (frame.event === 'terminal') {
              terminal = true;
            } else if (frame.event === 'error') {
              streamError = frame.data.error || 'STREAM_ERROR';
            }
            handlers.onFrame(frame);
          },
          () => handlers.onHeartbeat?.(),
        );
        const reader = response.body.getReader();
        const decoder = new TextDecoder('utf-8');
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          parser.push(decoder.decode(value, { stream: true }));
          if (terminal) break;
        }
        parser.push(decoder.decode());
        parser.end();
        if (terminal) {
          setState('closed');
          return;
        }
        if (streamError) throw new ApiError(200, streamError);
      } catch (error) {
        if (signal?.aborted) break;
        if (error instanceof ApiError && [400, 401, 403, 404].includes(error.status)) throw error;
        // 其余错误（网络断开、5xx、服务端 error 帧）按退避重连
      }
      attempt += 1;
      if (attempt > maxRetries) {
        setState('failed', 'retries exhausted');
        return;
      }
      await sleep(Math.min(retryMaxMs, retryBaseMs * 2 ** Math.min(attempt - 1, 6)), signal);
    }
    setState('closed', 'aborted');
  }
}
