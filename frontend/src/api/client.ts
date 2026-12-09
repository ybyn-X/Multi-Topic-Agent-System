// task_service HTTP/SSE 客户端。
// 安全约束：令牌只出现在 Authorization 请求头中，绝不拼进 URL，也不写入日志或持久存储。
import { SseParser, type RawSseFrame } from './sse';
import type {
  AgentsResponse,
  EventRecord,
  GlobalStreamFrame,
  GlobalTaskUpdate,
  NodeDiagnostics,
  StatusOverview,
  StreamFrame,
  TaskPage,
  TaskRecord,
  TopicGraph,
  TopicsResponse,
  ViewName,
} from './types';

export interface ServiceConfig {
  /** 空字符串表示同源（开发期经 Vite Proxy，生产期由 task_service 托管）。 */
  baseUrl: string;
  token: string;
}

export interface TerminalSession {
  id: string;
  title: string;
  workspace: string;
  mode: 'default' | 'isolated';
  status: 'running' | 'stopped';
  created_at: number;
  last_active_at: number;
  native_session_id: string | null;
  topic: string | null;
  native_history: Array<{ session_id: string; topic: string | null }>;
}

export interface TerminalTicket extends TerminalSession {
  ticket: string;
  expires_in: number;
}

export interface ReloadResult {
  reloaded: boolean;
  revision: number;
  restart_required: string[];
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

export function decodeGlobalFrame(raw: RawSseFrame): GlobalStreamFrame | null {
  let data: unknown;
  try {
    data = JSON.parse(raw.data);
  } catch {
    return null;
  }
  if (!data || typeof data !== 'object') return null;
  switch (raw.event) {
    case 'snapshot':
      return { event: 'snapshot', data: data as { tasks: GlobalTaskUpdate[]; status: StatusOverview } };
    case 'task_update':
      return { event: 'task_update', data: data as GlobalTaskUpdate };
    case 'status_update':
      return { event: 'status_update', data: data as StatusOverview };
    case 'error':
      return { event: 'error', data: data as { error: string } };
    default:
      return null;
  }
}

export interface GlobalStreamHandlers {
  onFrame: (frame: GlobalStreamFrame) => void;
  onState?: (state: StreamState, detail?: string) => void;
  onHeartbeat?: () => void;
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

  reload(signal?: AbortSignal) {
    return this.mutate<ReloadResult>('/admin/reload', 'POST', signal);
  }

  listTerminals(signal?: AbortSignal) {
    return this.getJson<{ sessions: TerminalSession[] }>('/terminal/sessions', {}, signal);
  }

  createTerminal(mode: TerminalSession['mode'], signal?: AbortSignal) {
    return this.mutate<TerminalTicket>('/terminal/sessions', 'POST', signal, { mode });
  }

  getTerminalTicket(id: string, signal?: AbortSignal) {
    return this.mutate<TerminalTicket>(`/terminal/sessions/${encodeURIComponent(id)}/ticket`, 'POST', signal);
  }

  resumeNativeTerminal(id: string, signal?: AbortSignal) {
    return this.mutate<TerminalTicket>(`/terminal/native-sessions/${encodeURIComponent(id)}/resume`, 'POST', signal);
  }

  renameTerminal(id: string, title: string, signal?: AbortSignal) {
    return this.mutate<TerminalSession>(`/terminal/sessions/${encodeURIComponent(id)}`, 'PATCH', signal, { title });
  }

  stopTerminal(id: string, signal?: AbortSignal) {
    return this.mutate<TerminalSession>(`/terminal/sessions/${encodeURIComponent(id)}/stop`, 'POST', signal);
  }

  removeTerminal(id: string, signal?: AbortSignal) {
    return this.mutate<void>(`/terminal/sessions/${encodeURIComponent(id)}`, 'DELETE', signal);
  }

  terminalSocketUrl(id: string, origin = globalThis.location.href): string {
    const url = new URL(buildUrl(this.config.baseUrl, `/ws/terminal/${encodeURIComponent(id)}`), origin);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    return url.href;
  }

  private async mutate<T>(path: string, method: 'POST' | 'PATCH' | 'DELETE', signal?: AbortSignal, body?: object): Promise<T> {
    const response = await this.fetchImpl(buildUrl(this.config.baseUrl, path), {
      method, signal, headers: this.headers(body ? { 'Content-Type': 'application/json' } : {}),
      body: body === undefined ? undefined : JSON.stringify(body), cache: 'no-store', credentials: 'omit',
    });
    if (!response.ok) throw new ApiError(response.status, await errorCode(response));
    return response.status === 204 ? undefined as T : (await response.json()) as T;
  }

  listTasks(query: ListTasksQuery = {}, signal?: AbortSignal) {
    return this.getJson<TaskPage>('/tasks', { ...query }, signal);
  }

  getTask(taskId: string, signal?: AbortSignal) {
    return this.getJson<TaskRecord>(`/tasks/${encodeURIComponent(taskId)}`, {}, signal);
  }

  getNodeDiagnostics(taskId: string, nodeRunId: string, signal?: AbortSignal) {
    return this.getJson<NodeDiagnostics>(`/tasks/${encodeURIComponent(taskId)}/nodes/${encodeURIComponent(nodeRunId)}/diagnostics`, {}, signal);
  }

  getAgents(signal?: AbortSignal) {
    return this.getJson<AgentsResponse>('/agents', {}, signal);
  }

  getTopics(signal?: AbortSignal) {
    return this.getJson<TopicsResponse>('/topics', {}, signal);
  }

  /** GET /topics/{topic}/graph：静态拓扑与节点身份摘要；未知主题抛出 404 UNKNOWN_TOPIC。 */
  getTopicGraph(topic: string, signal?: AbortSignal) {
    return this.getJson<TopicGraph>(`/topics/${encodeURIComponent(topic)}/graph`, {}, signal);
  }

  /** POST /tasks/{id}/cancel：无请求体；返回当前 TaskRecord，已结束任务保留原终态。 */
  async cancelTask(taskId: string, signal?: AbortSignal): Promise<TaskRecord> {
    const response = await this.fetchImpl(buildUrl(this.config.baseUrl, `/tasks/${encodeURIComponent(taskId)}/cancel`), {
      method: 'POST',
      headers: this.headers(),
      signal,
      cache: 'no-store',
      credentials: 'omit',
    });
    if (!response.ok) throw new ApiError(response.status, await errorCode(response));
    return (await response.json()) as TaskRecord;
  }

  /**
   * 通用 SSE 循环：建连、逐帧解析、按退避重连；400/401/403/404 不重试。
   * onRaw 返回 terminal 时正常结束，返回 error 时按退避重连。
   */
  private async sseLoop(
    request: () => { url: string; extra?: Record<string, string> },
    onRaw: (raw: RawSseFrame) => { terminal?: boolean; error?: string } | void,
    handlers: Pick<StreamHandlers, 'onState' | 'onHeartbeat'>,
    options: StreamOptions,
  ): Promise<void> {
    const { signal, retryBaseMs = 1000, retryMaxMs = 10000, maxRetries = 20 } = options;
    let attempt = 0;
    const setState = (state: StreamState, detail?: string) => handlers.onState?.(state, detail);

    while (!signal?.aborted) {
      setState(attempt === 0 ? 'connecting' : 'reconnecting', attempt ? `#${attempt}` : undefined);
      let terminal = false;
      try {
        const { url, extra = {} } = request();
        const response = await this.fetchImpl(url, {
          method: 'GET',
          headers: this.headers({ Accept: 'text/event-stream', ...extra }),
          signal,
          cache: 'no-store',
          credentials: 'omit',
        });
        if (!response.ok) {
          const error = new ApiError(response.status, await errorCode(response));
          // 鉴权、未知资源、参数错误不可通过重试恢复
          if ([400, 401, 403, 404].includes(response.status)) setState('failed', error.message);
          throw error;
        }
        if (!response.body) throw new ApiError(response.status, 'NO_BODY');
        setState('open');
        attempt = 0;
        let streamError: string | null = null;
        const parser = new SseParser(
          (raw) => {
            const outcome = onRaw(raw);
            if (outcome?.terminal) terminal = true;
            if (outcome?.error) streamError = outcome.error;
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
        // 其余错误（网络断开、5xx、服务端 error 帧、无 terminal 的 EOF）按退避重连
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

  /**
   * 消费 GET /tasks/{id}/stream 直到 terminal、不可恢复错误或 signal 中止。
   * 断线后用 Last-Event-ID 携带最后收到的 workflow 序号续传，不在 URL 中重复 after_seq。
   */
  async streamTask(taskId: string, handlers: StreamHandlers, options: StreamOptions = {}): Promise<void> {
    const view = options.view ?? 'program';
    let lastSeq = options.afterSeq ?? 0;
    return this.sseLoop(
      () => ({
        url: buildUrl(this.config.baseUrl, `/tasks/${encodeURIComponent(taskId)}/stream`, { view }),
        extra: lastSeq > 0 ? { 'Last-Event-ID': String(lastSeq) } : ({} as Record<string, string>),
      }),
      (raw) => {
        const frame = decodeFrame(raw);
        if (!frame) return undefined;
        if (frame.event === 'workflow') {
          const seq = frame.id ?? frame.data.seq;
          if (typeof seq === 'number' && seq <= lastSeq) return undefined; // 续传去重
          if (typeof seq === 'number') lastSeq = seq;
        }
        handlers.onFrame(frame);
        if (frame.event === 'terminal') return { terminal: true };
        if (frame.event === 'error') return { error: frame.data.error || 'STREAM_ERROR' };
        return undefined;
      },
      handlers,
      options,
    );
  }

  /**
   * 消费 GET /stream 服务级全局摘要流，直到不可恢复错误、重试耗尽或 signal 中止。
   * 全局流没有事件序号；每次重连由服务端重新发送 snapshot。
   */
  async streamGlobal(handlers: GlobalStreamHandlers, options: Omit<StreamOptions, 'view' | 'afterSeq'> = {}): Promise<void> {
    return this.sseLoop(
      () => ({ url: buildUrl(this.config.baseUrl, '/stream') }),
      (raw) => {
        const frame = decodeGlobalFrame(raw);
        if (!frame) return undefined;
        handlers.onFrame(frame);
        if (frame.event === 'error') return { error: frame.data.error || 'STREAM_ERROR' };
        return undefined;
      },
      handlers,
      options,
    );
  }
}
