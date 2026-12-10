import { useEffect, useLayoutEffect, useMemo, useRef, useState, type Dispatch, type SetStateAction } from 'react';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import '@xterm/xterm/css/xterm.css';
import { ApiError, type ServiceClient, type TerminalSession, type TerminalTicket } from '../api/client';
import type { TaskSummary } from '../api/types';
import { describeError, usePolling } from '../hooks/useService';
import { formatDuration, STATUS_TEXT } from '../model/format';
import { durationMs, type TopologySource } from '../model/graph';
import { admittedTopology } from '../model/topology';
import {
  findWorkbenchSession, nativeKey, terminalKey, TerminalConnection, workbenchSessions,
  type TerminalState, type WorkbenchSelection, type WorkbenchSession,
} from '../model/terminal';

const TERMINAL_STATUS: Record<TerminalState, string> = {
  connecting: '正在连接 pi', open: 'PTY 已连接', closed: 'PTY 已断开',
  failed: '终端连接失败', 'taken-over': '已在其他标签页接管',
};
const NARROW_VIEWPORT = '(max-width: 700px)';

function terminalError(error: unknown): string {
  const code = error instanceof ApiError ? error.code : '';
  const message: Record<string, string> = {
    NATIVE_SESSION_MISSING: '原生 pi 会话文件或工作区已缺失',
    NATIVE_SESSION_NOT_MANAGED: '未找到该会话的托管记录',
    NATIVE_SESSION_AMBIGUOUS: '原生会话关联冲突，无法确认恢复对象',
    NATIVE_SESSION_UNVERIFIED: 'pi 未能确认所选会话的身份',
    TERMINAL_LIMIT: '当前终端均已连接，达到会话上限',
    TERMINAL_UNAVAILABLE: '本机 pi 或 PTY 无法启动',
    INVALID_TERMINAL_FRAME: '终端响应格式无效',
  };
  return message[code] ?? describeError(error);
}

interface Attempt {
  id: number;
  acquire: (signal: AbortSignal) => Promise<TerminalTicket>;
  focusOrigin?: HTMLElement;
}

interface Attachment {
  attemptId: number;
  state: TerminalState;
  receipt?: TerminalTicket;
  openedAt: number;
  error?: unknown;
}

export function TerminalWorkbench({ client, tasks, now, selection, onSelect, onLocate, topologySource }: {
  client: ServiceClient; tasks: TaskSummary[]; now: number; selection: WorkbenchSelection | null;
  onSelect: Dispatch<SetStateAction<WorkbenchSelection | null>>; onLocate: (taskId: string) => void;
  topologySource: TopologySource;
}) {
  const [collapsed, setCollapsed] = useState(() => window.matchMedia(NARROW_VIEWPORT).matches);
  const [attempt, setAttempt] = useState<Attempt | null>(null);
  const [attachment, setAttachment] = useState<Attachment | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [renaming, setRenaming] = useState(false);
  const entry = useRef(true);
  const choices = useRef(0);
  const sequence = useRef(0);
  const action = useRef<AbortController | null>(null);
  const fetcher = useMemo(() => async (signal: AbortSignal) => {
    const requestedAt = performance.now();
    return { ...(await client.listTerminals(signal)), requestedAt };
  }, [client]);
  const listing = usePolling(fetcher, 3000, refresh);
  const currentAttachment = attachment?.attemptId === attempt?.id ? attachment : null;
  const receipt = currentAttachment?.receipt;
  const listAfterOpen = Boolean(receipt && listing.data && listing.data.requestedAt >= (currentAttachment?.openedAt ?? 0));
  const records = useMemo(() => {
    const known = listing.data?.sessions ?? [];
    return receipt && !listAfterOpen ? [receipt, ...known.filter(record => record.id !== receipt.id)] : known;
  }, [listing.data, receipt, listAfterOpen]);
  const sessions = useMemo(() => workbenchSessions(records, tasks), [records, tasks]);
  const selected = findWorkbenchSession(sessions, selection?.key);
  const turn = selected?.turns.find(task => task.task_id === selection?.turnId) ?? selected?.turns.at(-1);
  const terminalState = currentAttachment?.state ?? (attempt ? 'connecting' : selection?.paused === 'taken-over' ? 'taken-over' : null);
  const managed = selected?.record ?? null;
  const manageable = managed && (selected?.live || managed.status === 'stopped') ? managed : null;

  function connect(row: WorkbenchSession, focusOrigin?: HTMLElement, existing?: TerminalTicket) {
    const nativeId = row.nativeId;
    const record = row.record;
    if (!record) return;
    const id = ++sequence.current;
    if (existing) setAttempt({ id, focusOrigin, acquire: async () => existing });
    else if (nativeId) setAttempt({ id, focusOrigin, acquire: async signal => {
      const ticket = await client.resumeNativeTerminal(nativeId, signal);
      if (ticket.native_session_id !== nativeId) throw new ApiError(409, 'NATIVE_SESSION_UNVERIFIED');
      return ticket;
    } });
    else if (row.live) setAttempt({ id, focusOrigin, acquire: signal => client.getTerminalTicket(record.id, signal) });
  }

  useEffect(() => () => action.current?.abort(), []);
  useEffect(() => {
    const media = window.matchMedia(NARROW_VIEWPORT);
    const collapseOnNarrow = (event: MediaQueryListEvent) => { if (event.matches) setCollapsed(true); };
    media.addEventListener('change', collapseOnNarrow);
    return () => media.removeEventListener('change', collapseOnNarrow);
  }, []);

  useEffect(() => {
    if (!entry.current || !listing.data || !selected || !selection) return;
    entry.current = false;
    if (selection.key !== selected.key) {
      onSelect(value => value?.key === selection.key ? { ...value, key: selected.key } : value);
    }
    if (!selection.paused) connect(selected);
  }, [listing.data, selected, selection, onSelect]);

  useEffect(() => {
    if (!receipt) return;
    if (terminalState === 'taken-over') {
      onSelect(value => value && value.paused !== 'taken-over' ? { ...value, paused: 'taken-over' } : value);
    } else if (terminalState === 'open') {
      // The receipt attests to the initial identity. Only later list requests
      // can reflect a native /resume or /fork performed inside this PTY.
      const record = records.find(item => item.id === receipt.id);
      if (!record || record.status !== 'running') return;
      const key = record.native_session_id ? nativeKey(record.native_session_id) : terminalKey(record.id);
      onSelect(value => value?.key === key ? value : { key });
    }
  }, [receipt, records, terminalState, onSelect]);

  function choose(row: WorkbenchSession, focusOrigin: HTMLElement) {
    if (row.key === selected?.key) return;
    ++choices.current;
    entry.current = false;
    setRenaming(false);
    setActionError(null);
    setAttempt(null);
    onSelect({ key: row.key });
    connect(row, focusOrigin);
    if (window.matchMedia(NARROW_VIEWPORT).matches) setCollapsed(true);
  }

  function retry(focusOrigin: HTMLElement) {
    if (!selected) return;
    onSelect(value => value && { ...value, paused: undefined });
    connect(selected, focusOrigin);
  }

  async function runAction(operation: (signal: AbortSignal) => Promise<void>) {
    if (action.current) return;
    const controller = new AbortController();
    action.current = controller;
    setBusy(true);
    setActionError(null);
    try {
      await operation(controller.signal);
    } catch (error) {
      if (!controller.signal.aborted) setActionError(terminalError(error));
    } finally {
      if (!controller.signal.aborted) {
        action.current = null;
        setBusy(false);
        setRefresh(value => value + 1);
      }
    }
  }

  function create(mode: TerminalSession['mode'], focusOrigin: HTMLElement) {
    const version = ++choices.current;
    void runAction(async signal => {
      const created = await client.createTerminal(mode, signal);
      if (signal.aborted || choices.current !== version) return;
      const row = workbenchSessions([created], [])[0];
      entry.current = false;
      setRenaming(false);
      onSelect({ key: row.key });
      connect(row, focusOrigin, created);
      if (window.matchMedia(NARROW_VIEWPORT).matches) setCollapsed(true);
    });
  }

  function stopOrRemove(record: TerminalSession, remove: boolean) {
    const key = selected?.key;
    if (remove) {
      if (!window.confirm(`移除「${record.title}」的终端记录？工作区文件将保留。`)) return;
    }
    setAttempt(null);
    onSelect(value => value?.key === key && value ? { ...value, paused: 'stopped' } : value);
    void runAction(async signal => {
      if (remove) await client.removeTerminal(record.id, signal);
      else await client.stopTerminal(record.id, signal);
      if (remove && !signal.aborted) onSelect(value => value?.key === key ? null : value);
    });
  }

  return <section className={`terminal-workbench${collapsed ? ' sidebar-collapsed' : ''}`} aria-label="任务工作台">
    <aside id="workbench-sessions" className="session-sidebar" aria-label="会话列表" hidden={collapsed}>
      <header><h2>会话</h2>
        <details className="workbench-menu">
          <summary>＋ 新建</summary>
          <div>
            <button disabled={busy || !listing.data || Boolean(listing.error)} onClick={event => {
              event.currentTarget.closest('details')!.open = false; create('default', event.currentTarget);
            }}>默认工作区</button>
            <button disabled={busy || !listing.data || Boolean(listing.error)} onClick={event => {
              event.currentTarget.closest('details')!.open = false; create('isolated', event.currentTarget);
            }}>隔离工作区</button>
          </div>
        </details>
      </header>
      {listing.error && <p className="session-list-message" role="alert">读取会话失败 · {listing.error}</p>}
      {!listing.data && !listing.error && <p className="session-list-message" role="status">正在读取会话…</p>}
      {listing.data && !sessions.length && <p className="session-list-message">暂无会话</p>}
      {[true, false].map(live => {
        const groups = new Map<string, WorkbenchSession[]>();
        for (const row of sessions.filter(item => item.live === live)) {
          const label = row.topic ?? '未关联 Topic';
          groups.set(label, [...(groups.get(label) ?? []), row]);
        }
        if (!groups.size) return null;
        const label = live ? '当前会话' : '历史与外部会话';
        return <section className="session-group" key={label} aria-label={label}>
          <h3>{label}</h3>
          {[...groups].map(([topic, rows]) => <div key={topic} className="session-topic">
            <h4>{topic}</h4>
            {rows.map(row => <button key={row.key} className="session-row" aria-pressed={row.key === selected?.key}
              onClick={event => choose(row, event.currentTarget)}>
              <strong>{row.title}</strong><small>{rowStatus(row)}</small>
            </button>)}
          </div>)}
        </section>;
      })}
    </aside>
    <div className="workbench-main">
      <div className="workbench-progress">
        <header className="workbench-heading">
          <button className="sidebar-toggle" aria-expanded={!collapsed} aria-controls="workbench-sessions"
            onMouseDown={event => {
              if (document.activeElement?.classList.contains('xterm-helper-textarea')) event.preventDefault();
            }}
            aria-label={collapsed ? '展开会话栏' : '收起会话栏'} onClick={() => setCollapsed(value => !value)}>◫</button>
          <div className="workbench-title"><h2>{selected?.title ?? '任务工作台'}</h2>
            {selected && <p>{selected.topic ?? '未关联 Topic'} · {managed ? managed.mode === 'default' ? '默认工作区' : '隔离工作区' : '外部会话'}</p>}
          </div>
          {turn && <button className="locate-turn" onClick={() => onLocate(turn.task_id)}>在全景定位 ↗</button>}
          {manageable && <details className="workbench-menu">
            <summary aria-label="管理终端">···</summary>
            <div>
              <button disabled={busy} onClick={event => {
                event.currentTarget.closest('details')!.open = false; setRenaming(value => !value);
              }}>重命名</button>
              <button disabled={busy || manageable.status === 'stopped'} onClick={event => {
                event.currentTarget.closest('details')!.open = false; stopOrRemove(manageable, false);
              }}>停止终端</button>
              <button disabled={busy} onClick={event => {
                event.currentTarget.closest('details')!.open = false; stopOrRemove(manageable, true);
              }}>移除终端记录</button>
            </div>
          </details>}
          {renaming && manageable && <form className="rename-terminal" key={manageable.id} onSubmit={event => {
            event.preventDefault();
            const title = String(new FormData(event.currentTarget).get('title') ?? '').trim();
            if (!title) return;
            void runAction(async signal => {
              await client.renameTerminal(manageable.id, title, signal);
              if (!signal.aborted) setRenaming(false);
            });
          }}>
            <input aria-label="会话名称" name="title" defaultValue={manageable.title} maxLength={80} required />
            <button disabled={busy} type="submit">保存</button>
          </form>}
        </header>
        <TurnProgress row={selected} turn={turn} now={now} topologySource={topologySource}
          onTurn={turnId => onSelect(value => value && { ...value, turnId })} />
      </div>
      <article className="terminal-pane">
        <header>
          <strong>❯_ pi</strong>
          {managed && <span className="terminal-directory">terminals/{managed.workspace}</span>}
          {terminalState && <span role="status" className="terminal-connection-status">
            {TERMINAL_STATUS[terminalState]}{currentAttachment?.error ? ` · ${terminalError(currentAttachment.error)}` : ''}
          </span>}
          {selected?.record && (selected.nativeId || selected.live) && terminalState !== 'connecting' && terminalState !== 'open' &&
            <button disabled={busy} onClick={event => retry(event.currentTarget)}>
              {terminalState === 'taken-over' ? '切回本页' : terminalState ? '重新连接' : '恢复会话'}
            </button>}
        </header>
        {actionError && <p className="terminal-action-error" role="alert">{actionError}</p>}
        {attempt ? <TerminalPane key={attempt.id} client={client} attempt={attempt} onStatus={(state, nextReceipt, error) => {
          setAttachment(previous => ({
            attemptId: attempt.id, state, error, receipt: nextReceipt ?? (previous?.attemptId === attempt.id ? previous.receipt : undefined),
            openedAt: nextReceipt ? performance.now() : previous?.openedAt ?? 0,
          }));
          if (nextReceipt) setRefresh(value => value + 1);
        }} /> : <p className="terminal-placeholder">
          {!selected ? '从左侧选择或新建会话。' : !managed ? '此会话没有托管终端，可在上方查看轮次。'
            : !selected.nativeId && !selected.live ? '终端已停止，缺少可验证的原生会话身份。' : '选择恢复会话以连接 pi。'}
        </p>}
      </article>
    </div>
    <footer className="workbench-footer">
      <span>{selected ? `当前 Session · ${selected.title}` : '未选择 Session'}</span>
      {selected && !selected.nativeId && managed && <span>原生 Session 未绑定 · 在 pi 中使用 /topic</span>}
    </footer>
  </section>;
}

function rowStatus(row: WorkbenchSession): string {
  const latest = row.turns.at(-1);
  if (latest) return latest.status === 'accepted' ? '等待执行' : STATUS_TEXT[latest.status] ?? latest.status;
  return row.live ? row.topic ? '暂无轮次' : '待选题' : row.record ? '历史会话' : '外部会话';
}

function TurnProgress({ row, turn, now, topologySource, onTurn }: {
  row?: WorkbenchSession; turn?: TaskSummary; now: number; topologySource: TopologySource; onTurn: (id: string) => void;
}) {
  const topic = turn?.topic;
  const topologyFetcher = useMemo(() => topic ? (signal: AbortSignal) => topologySource.load(topic, signal) : null,
    [topologySource, topic]);
  const topology = usePolling(topologyFetcher, null);
  const nodes = new Map((turn?.nodes ?? []).map(node => [node.node_key, node.status]));
  for (const key of turn?.active_node_keys ?? []) if (!nodes.has(key)) nodes.set(key, 'running');
  const skeleton = admittedTopology(topology.data, topic, turn?.snapshot_id);
  const order = new Set([...(skeleton?.nodes ?? []).map(node => node.node_key), ...nodes.keys()]);
  return <div className="turn-progress">
    {turn && row ? <>
      <label className="turn-picker">当前任务
        <select value={turn.task_id} onChange={event => onTurn(event.target.value)}>
          {row.turns.map((task, index) => <option key={task.task_id} value={task.task_id}>
            第 {index + 1} 轮 · {task.status === 'accepted' ? '等待执行' : STATUS_TEXT[task.status] ?? task.status}
          </option>)}
        </select>
      </label>
      <ol aria-label="本轮节点" className="turn-nodes">
        {[...order].map(key => <li key={key} className={`s-${nodes.get(key) ?? 'pending'}`}>
          <span className="turn-node-marker" aria-hidden="true" /><span>{key}</span>
          <span className="sr-only"> · {STATUS_TEXT[nodes.get(key) ?? ''] ?? '暂无执行证据'}</span>
        </li>)}
        {!order.size && <li className="muted">暂无节点证据</li>}
      </ol>
      <div className="turn-duration">本轮耗时 <b>{formatDuration(durationMs(turn.started_at ?? turn.accepted_at, turn.ended_at, now))}</b></div>
    </> : <p className="muted">{row ? '此会话暂无可定位的任务轮次。' : '选择会话后查看轮次进度。'}</p>}
  </div>;
}

function TerminalPane({ client, attempt, onStatus }: {
  client: ServiceClient; attempt: Attempt; onStatus: (state: TerminalState, receipt?: TerminalTicket, error?: unknown) => void;
}) {
  const container = useRef<HTMLDivElement>(null);
  const report = useRef(onStatus);
  useLayoutEffect(() => { report.current = onStatus; }, [onStatus]);
  useLayoutEffect(() => {
    const element = container.current!;
    const terminal = new Terminal({ cursorBlink: true, fontSize: 14, scrollback: 5000,
      fontFamily: 'Cascadia Mono, Consolas, Microsoft YaHei, monospace', theme: { background: '#0c1216' } });
    const addon = new FitAddon();
    terminal.loadAddon(addon);
    terminal.open(element);
    terminal.textarea?.setAttribute('aria-label', 'pi 原生输入');
    const isMac = navigator.platform.startsWith('Mac');
    terminal.attachCustomKeyEventHandler(event => {
      // Let the browser's paste event feed xterm instead of asking pi to read the host clipboard.
      const browserPaste = event.key.toLowerCase() === 'v' && !event.altKey
        && (event.metaKey || (event.ctrlKey && (!isMac || event.shiftKey)));
      return !browserPaste;
    });
    const connection = new TerminalConnection(attempt.acquire, id => client.terminalSocketUrl(id), terminal,
      (state, receipt, error) => {
        report.current(state, receipt, error);
        const active = document.activeElement;
        if (state === 'open' && document.visibilityState === 'visible'
          && (active === document.body || active === attempt.focusOrigin)) terminal.focus();
      });
    function fit() {
      if (!element.clientWidth || !element.clientHeight) return;
      addon.fit();
      connection.resize(terminal.cols, terminal.rows);
    }
    fit();
    const observer = new ResizeObserver(fit);
    observer.observe(element);
    // StrictMode can dispose the first setup before the pane reaches the page.
    queueMicrotask(() => void connection.connect());
    return () => {
      observer.disconnect();
      connection.dispose();
      terminal.dispose();
    };
  }, [client, attempt]);
  return <div className="terminal-screen" ref={container} aria-label="pi 交互区" />;
}
