import { afterEach, describe, expect, it, vi } from 'vitest';
import { ServiceClient, type TerminalSession, type TerminalTicket } from '../api/client';
import type { TaskSummary } from '../api/types';
import { readRoute, routeHash } from '../model/navigation';
import { findWorkbenchSession, readWorkbenchSelection, saveWorkbenchSelection, TerminalConnection, workbenchSessions } from '../model/terminal';

afterEach(() => vi.unstubAllGlobals());

class Socket {
  readyState = 0;
  onopen?: () => void;
  onclose?: (event: { code: number }) => void;
  onmessage?: (event: { data: string }) => void;
  sent: object[] = [];
  open() { this.readyState = 1; this.onopen?.(); }
  send(data: string) { this.sent.push(JSON.parse(data)); }
  close(code = 1000) { this.readyState = 3; this.onclose?.({ code }); }
  output(data: string) { this.onmessage?.({ data: JSON.stringify({ type: 'output', data }) }); }
}

const terminal = (id: string, extra: Partial<TerminalSession> = {}): TerminalSession => ({
  id, title: id, workspace: 'default', status: 'running', mode: 'default',
  native_session_id: null, topic: null, native_history: [], created_at: 1, last_active_at: 1, ...extra,
});
const ticket = (id: string): TerminalTicket => ({ ...terminal(id), ticket: 'one-time-ticket', expires_in: 30 });
const turn = (taskId: string, sessionId: string, time: string): TaskSummary => ({
  task_id: taskId, session_id: sessionId, topic: 'report', status: 'running',
  accepted_at: time, started_at: time, ended_at: null, evaluation_status: 'not_configured',
});

function harness(acquire: ConstructorParameters<typeof TerminalConnection>[0]) {
  const socket = new Socket();
  const display = { write: vi.fn(), onData: vi.fn() };
  let input: (data: string) => void = () => {};
  const dispose = vi.fn();
  display.onData.mockImplementation(callback => { input = callback; return { dispose }; });
  const status = vi.fn();
  const open = vi.fn(() => socket as unknown as WebSocket);
  const connection = new TerminalConnection(acquire, id => `ws://127.0.0.1:8765/ws/terminal/${id}`, display, status, open);
  return { connection, display, dispose, open, send: (data: string) => input(data), socket, status };
}

describe('embedded terminal lifecycle', () => {
  it('uses the exact recovery receipt and stops sending after takeover or detachment', async () => {
    const fetcher = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(ticket('recovered-host')));
    const client = new ServiceClient({ baseUrl: '', token: 'private-api-token' }, fetcher);
    const pane = harness(signal => client.resumeNativeTerminal('native/a', signal));
    pane.connection.resize(112, 37);
    await pane.connection.connect();
    expect(fetcher).toHaveBeenCalledWith('/terminal/native-sessions/native%2Fa/resume',
      expect.objectContaining({ method: 'POST', body: undefined, headers: expect.objectContaining({ Authorization: 'Bearer private-api-token' }) }));
    expect(pane.open).toHaveBeenCalledWith('ws://127.0.0.1:8765/ws/terminal/recovered-host', ['terminal', 'one-time-ticket']);
    pane.socket.open();
    pane.send('/topic\r');
    expect(pane.socket.sent).toEqual([{ type: 'resize', cols: 112, rows: 37 }, { type: 'input', data: '/topic\r' }]);
    pane.socket.output('pi output');
    expect(pane.display.write).toHaveBeenCalledWith('pi output');
    pane.socket.close(4001);
    expect(pane.status).toHaveBeenLastCalledWith('taken-over');
    pane.send('hidden input');
    pane.connection.dispose();
    pane.connection.dispose();
    pane.socket.output('late replay');
    expect(pane.display.write).toHaveBeenCalledTimes(1);
    expect(pane.socket.sent).toHaveLength(2);
    expect(pane.dispose).toHaveBeenCalledOnce();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('never handshakes a late A or B receipt after A → B → A', async () => {
    let releaseA!: (value: TerminalTicket) => void;
    let releaseB!: (value: TerminalTicket) => void;
    const acquireA = vi.fn((_signal: AbortSignal) => new Promise<TerminalTicket>(resolve => { releaseA = resolve; }));
    const a = harness(acquireA);
    const b = harness(() => new Promise(resolve => { releaseB = resolve; }));
    const last = harness(async () => ticket('A'));
    const first = a.connection.connect();
    a.connection.dispose();
    expect(acquireA.mock.calls[0][0].aborted).toBe(true);
    const second = b.connection.connect();
    b.connection.dispose();
    await last.connection.connect();
    last.socket.open();
    releaseB(ticket('B'));
    releaseA(ticket('A'));
    await Promise.all([first, second]);
    expect(a.open).not.toHaveBeenCalled();
    expect(b.open).not.toHaveBeenCalled();
    expect(last.open).toHaveBeenCalledOnce();
    expect(last.status).toHaveBeenLastCalledWith('open', ticket('A'));
  });
});

describe('workbench session identity', () => {
  it('keeps same-directory sessions apart, preserves history, and leaves external sessions unbound', () => {
    const history = { session_id: 'old', topic: 'report' };
    const a = terminal('a', { native_session_id: 'A', topic: 'report', native_history: [history] });
    const b = terminal('b', { native_session_id: 'B', topic: 'report' });
    const restored = terminal('new', { native_session_id: 'old', topic: 'report' });
    const rows = workbenchSessions([a, b, restored], [
      turn('a2', 'A', '2026-12-09T02:00:00Z'), turn('a1', 'A', '2026-12-09T01:00:00Z'),
      turn('b1', 'B', '2026-12-09T01:00:00Z'), turn('e1', 'external', '2026-12-09T01:30:00Z'),
    ]);
    expect(rows.map(row => [row.key, row.record?.id, row.turns.map(task => task.task_id)])).toEqual([
      ['native:A', 'a', ['a1', 'a2']], ['native:old', 'new', []],
      ['native:B', 'b', ['b1']], ['native:external', undefined, ['e1']],
    ]);
  });

  it('keeps a known historical identity on a stopped record and does not infer one from the title', () => {
    const stopped = terminal('a', { title: 'B', status: 'stopped', native_history: [{ session_id: 'A', topic: 'report' }] });
    const unknown = terminal('b', { title: 'B' });
    expect(workbenchSessions([stopped, unknown], [turn('b1', 'B', '2026-12-09T01:00:00Z')])
      .map(row => [row.key, row.live, row.record?.id])).toEqual([
      ['native:A', false, 'a'], ['terminal:b', true, 'b'], ['native:B', false, undefined],
    ]);
  });

  it('resolves a provisional terminal key to its verified live binding after reload', () => {
    const current = terminal('a', { native_session_id: 'current', native_history: [{ session_id: 'old', topic: 'report' }] });
    const unrelated = terminal('b', { native_session_id: 'other', title: current.title });
    const rows = workbenchSessions([current, unrelated], []);
    expect(findWorkbenchSession(rows, 'terminal:a')?.key).toBe('native:current');
    expect(findWorkbenchSession(rows, 'native:old')?.key).toBe('native:old');
    expect(findWorkbenchSession(rows, 'terminal:a-missing')).toBeUndefined();
  });

  it('does not infer a provisional terminal identity from stopped history', () => {
    const stopped = terminal('a', { status: 'stopped', native_history: [{ session_id: 'old', topic: 'report' }] });
    expect(findWorkbenchSession(workbenchSessions([stopped], []), 'terminal:a')).toBeUndefined();
  });
});

it('ignores cloned selection in an opened or duplicated tab and restores its own choice on reload', () => {
  const inherited = { key: 'native:from-opener', turnId: 'other-tab-task' };
  const stored = new Map([['observatory.workbench.selection', JSON.stringify(inherited)]]);
  vi.stubGlobal('sessionStorage', {
    getItem: (key: string) => stored.get(key) ?? null,
    setItem: (key: string, value: string) => { stored.set(key, value); },
    removeItem: (key: string) => { stored.delete(key); },
  });
  const navigation = { type: 'reload' };
  vi.stubGlobal('performance', { getEntriesByType: () => [navigation] });
  const tab: { name: string; opener: object | null } = { name: '', opener: null };
  vi.stubGlobal('window', tab);
  expect(readWorkbenchSelection()).toMatchObject(inherited);

  tab.opener = {};
  expect(readWorkbenchSelection()).toBeNull();
  tab.opener = null;
  navigation.type = 'back_forward';
  expect(readWorkbenchSelection()).toBeNull();

  saveWorkbenchSelection(inherited);
  const originalName = tab.name;
  expect(originalName).toBeTruthy();
  expect(readWorkbenchSelection()).toMatchObject(inherited);

  // The new browsing context has its own name even if storage and history are copied.
  tab.name = '';
  expect(readWorkbenchSelection()).toBeNull();
  saveWorkbenchSelection(null);
  expect(readWorkbenchSelection()).toBeNull();

  const local = { key: 'native:chosen-here', turnId: 'local-turn', paused: 'taken-over' } as const;
  tab.name = 'existing-named-window';
  saveWorkbenchSelection(local);
  expect(tab.name).toBe('existing-named-window');
  expect(readWorkbenchSelection()).toEqual(local);
});

it('round-trips task deep links and the return destination without exposing credentials', () => {
  const task = { page: 'task', taskId: 'task/1', nodeKey: '报告 #1', fromTerminal: true } as const;
  expect(readRoute(routeHash(task))).toEqual(task);
  expect(readRoute('#/terminal')).toEqual({ page: 'terminal' });
  expect(readRoute('#/tasks/%FF')).toEqual({ page: 'panorama' });
});
