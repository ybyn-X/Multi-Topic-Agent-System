import { ApiError, type TerminalSession, type TerminalTicket } from '../api/client';
import type { TaskSummary } from '../api/types';

export type TerminalState = 'connecting' | 'open' | 'closed' | 'failed' | 'taken-over';
export interface TerminalDisplay {
  write(data: string): void;
  onData(callback: (data: string) => void): { dispose(): void };
}

type TicketSource = (signal: AbortSignal) => Promise<TerminalTicket>;

export class TerminalConnection {
  private socket: WebSocket | null = null;
  private lifetime = new AbortController();
  private input: { dispose(): void };
  private size: { cols: number; rows: number } | null = null;

  constructor(private acquire: TicketSource, private socketUrl: (id: string) => string,
    private display: TerminalDisplay,
    private status: (state: TerminalState, receipt?: TerminalTicket, error?: unknown) => void,
    private openSocket = (url: string, protocols: string[]) => new WebSocket(url, protocols)) {
    this.input = display.onData(data => this.send({ type: 'input', data }));
  }

  async connect() {
    const { signal } = this.lifetime;
    if (signal.aborted) return;
    this.status('connecting');
    try {
      const receipt = await this.acquire(signal);
      if (signal.aborted) return;
      const socket = this.openSocket(this.socketUrl(receipt.id), ['terminal', receipt.ticket]);
      let failed = false;
      this.socket = socket;
      socket.onopen = () => {
        if (signal.aborted) return;
        if (this.size) this.send({ type: 'resize', ...this.size });
        this.status('open', receipt);
      };
      socket.onmessage = event => {
        if (signal.aborted) return;
        try {
          const frame = JSON.parse(String(event.data)) as { type: string; data?: string } | null;
          if (frame?.type === 'output' && typeof frame.data === 'string') this.display.write(frame.data);
        } catch {
          this.status('failed', undefined, new ApiError(502, 'INVALID_TERMINAL_FRAME'));
          this.dispose();
        }
      };
      socket.onclose = event => {
        if (signal.aborted) return;
        if (event.code === 4001) this.status('taken-over');
        else if (!failed) this.status('closed');
      };
      socket.onerror = () => {
        failed = true;
        if (!signal.aborted) this.status('failed');
      };
    } catch (error) {
      if (!signal.aborted) this.status('failed', undefined, error);
    }
  }

  resize(cols: number, rows: number) {
    if (cols < 2 || rows < 2 || cols > 500 || rows > 500) return;
    if (this.size?.cols === cols && this.size.rows === rows) return;
    this.size = { cols, rows };
    this.send({ type: 'resize', ...this.size });
  }

  private send(frame: object) {
    if (!this.lifetime.signal.aborted && this.socket?.readyState === 1) this.socket.send(JSON.stringify(frame));
  }

  dispose() {
    if (this.lifetime.signal.aborted) return;
    this.lifetime.abort();
    this.input.dispose();
    this.socket?.close();
  }
}

export interface WorkbenchSession {
  key: string;
  nativeId: string | null;
  topic: string | null;
  title: string;
  record: TerminalSession | null;
  live: boolean;
  turns: TaskSummary[];
}

export const nativeKey = (id: string) => `native:${id}`;
export const terminalKey = (id: string) => `terminal:${id}`;

export function workbenchSessions(records: TerminalSession[], tasks: TaskSummary[]): WorkbenchSession[] {
  const sessions = new Map<string, WorkbenchSession>();
  function add(record: TerminalSession, id: string | null, topic: string | null, live: boolean) {
    const key = id === null ? terminalKey(record.id) : nativeKey(id);
    if (!sessions.has(key) || (live && !sessions.get(key)?.live)) {
      sessions.set(key, { key, nativeId: id, topic, title: record.title, record, live, turns: [] });
    }
  }
  for (const record of records) {
    if (record.native_session_id || record.status === 'running' || !record.native_history.length) {
      add(record, record.native_session_id, record.topic, record.status === 'running');
    }
    for (const entry of record.native_history) add(record, entry.session_id, entry.topic, false);
  }

  const ordered = [...tasks].sort((a, b) => a.accepted_at.localeCompare(b.accepted_at) || a.task_id.localeCompare(b.task_id));
  for (const task of ordered) {
    if (!task.session_id) continue;
    const key = nativeKey(task.session_id);
    let session = sessions.get(key);
    if (!session) {
      const id = task.session_id;
      const label = id.length > 16 ? `${id.slice(0, 8)}…${id.slice(-6)}` : id;
      session = { key, nativeId: id, topic: task.topic, title: `Session ${label}`,
        record: null, live: false, turns: [] };
      sessions.set(key, session);
    }
    if (!session.record) session.topic = task.topic;
    session.turns.push(task);
  }
  return [...sessions.values()];
}

export interface WorkbenchSelection { key: string; turnId?: string; paused?: 'taken-over' | 'stopped' }
const selectionStorageKey = 'observatory.workbench.selection';
const tabStorageKey = 'observatory.workbench.tab';

export function findWorkbenchSession(sessions: WorkbenchSession[], key: string | undefined): WorkbenchSession | undefined {
  const selected = sessions.find(row => row.key === key);
  if (selected || !key?.startsWith('terminal:')) return selected;
  // A newly created PTY can acquire its native identity before this tab sees the next list.
  return sessions.find(row => row.live && row.record && row.nativeId !== null
    && row.record.native_session_id === row.nativeId && terminalKey(row.record.id) === key);
}

export function readWorkbenchSelection(): WorkbenchSelection | null {
  try {
    // Opening or duplicating a tab can copy sessionStorage. Its browsing context has its own name.
    const owner = sessionStorage.getItem(tabStorageKey);
    if (owner !== null) {
      if (owner !== window.name) return null;
    } else {
      // Only migrate older choices when this document was explicitly refreshed.
      const [navigation] = performance.getEntriesByType('navigation') as PerformanceNavigationTiming[];
      if (window.opener || navigation?.type !== 'reload') return null;
    }
    const value: unknown = JSON.parse(sessionStorage.getItem(selectionStorageKey) ?? 'null');
    if (value && typeof value === 'object' && 'key' in value && typeof value.key === 'string') {
      return { key: value.key, turnId: 'turnId' in value && typeof value.turnId === 'string' ? value.turnId : undefined,
        paused: 'paused' in value && (value.paused === 'taken-over' || value.paused === 'stopped') ? value.paused : undefined };
    }
  } catch { /* Storage may be unavailable in this browsing context. */ }
  return null;
}

export function saveWorkbenchSelection(selection: WorkbenchSelection | null) {
  try {
    if (!selection) {
      sessionStorage.removeItem(selectionStorageKey);
      sessionStorage.removeItem(tabStorageKey);
      return;
    }
    if (!window.name) {
      const marker = crypto.getRandomValues(new Uint32Array(4)).join('-');
      window.name = `observatory-workbench-${marker}`;
    }
    sessionStorage.setItem(tabStorageKey, window.name);
    sessionStorage.setItem(selectionStorageKey, JSON.stringify(selection));
  } catch { /* In-memory selection is still available. */ }
}
