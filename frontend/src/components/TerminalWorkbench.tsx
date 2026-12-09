import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import '@xterm/xterm/css/xterm.css';
import type { ServiceClient } from '../api/client';
import { TerminalConnection, type TerminalState } from '../model/terminal';

export function WorkspacePages({ page, panorama, terminal }: {
  page: 'panorama' | 'terminal'; panorama: ReactNode; terminal: ReactNode;
}) {
  return <><div hidden={page !== 'panorama'}>{panorama}</div>
    <div hidden={page !== 'terminal'}>{terminal}</div></>;
}

export function TerminalWorkbench({ client, visible }: { client: ServiceClient | null; visible: boolean }) {
  const [sessions, setSessions] = useState<number[]>([]);
  const [selected, setSelected] = useState<number | null>(null);
  const sequence = useRef(0);
  function create() {
    const id = ++sequence.current;
    setSessions(old => [...old, id]);
    setSelected(id);
  }
  function close(id: number) {
    setSessions(old => old.filter(value => value !== id));
    if (selected === id) setSelected(sessions.find(value => value !== id) ?? null);
  }
  return <section className="terminal-workbench" aria-label="工作台终端">
    <div className="panorama-head"><div><h2>工作台终端</h2>
      <p className="muted">新建隔离工作区，在终端输入 /topic 选择主题，再开始对话。</p></div>
      <button onClick={create} disabled={!client || sessions.length >= 8}>新建终端会话</button></div>
    {!client ? <p className="empty">先连接本机服务，即可打开终端。</p> : <>
      <div className="terminal-tabs" aria-label="终端会话">
        {sessions.map(id => <button key={id} aria-pressed={selected === id} onClick={() => setSelected(id)}>终端 {id}</button>)}
      </div>
      {sessions.length === 0 && <p className="empty">每个终端使用独立工作区。切回全景观测，可查看会话的各轮执行进度。</p>}
      {sessions.map(id => <div key={id} hidden={selected !== id}>
        <TerminalPane client={client} visible={visible && selected === id} label={`终端 ${id}`} onClose={() => close(id)} />
      </div>)}
    </>}
  </section>;
}

function TerminalPane({ client, visible, label, onClose }: {
  client: ServiceClient; visible: boolean; label: string; onClose: () => void;
}) {
  const container = useRef<HTMLDivElement>(null);
  const connection = useRef<TerminalConnection | null>(null);
  const fit = useRef<(() => void) | null>(null);
  const [state, setState] = useState<TerminalState>('connecting');
  const [workspace, setWorkspace] = useState('');
  useEffect(() => {
    const terminal = new Terminal({ cursorBlink: true, fontSize: 14, scrollback: 5000,
      theme: { background: '#0b1220' }, allowProposedApi: false });
    const addon = new FitAddon();
    terminal.loadAddon(addon);
    terminal.open(container.current!);
    const session = new TerminalConnection(client, terminal, (value, directory) => {
      setState(value); if (directory) setWorkspace(directory);
    });
    connection.current = session;
    fit.current = () => {
      if (!container.current?.clientWidth || !container.current?.clientHeight) return;
      addon.fit(); session.resize(terminal.cols, terminal.rows);
    };
    const observer = new ResizeObserver(() => fit.current?.());
    observer.observe(container.current!);
    void session.connect();
    return () => {
      observer.disconnect(); session.dispose(); terminal.dispose();
      connection.current = null; fit.current = null;
    };
  }, [client]);
  useEffect(() => { if (visible) fit.current?.(); }, [visible]);
  const labels: Record<TerminalState, string> = { connecting: '连接中', open: '已连接', closed: '已断开', failed: '连接失败' };
  return <article className="terminal-pane">
    <header><strong>{label}</strong><span role="status">{labels[state]}</span>
      {workspace && <span className="muted">工作区 {workspace}</span>}
      {(state === 'closed' || state === 'failed') && <button onClick={() => void connection.current?.connect()}>重新连接</button>}
      <button onClick={onClose}>关闭终端</button></header>
    {(state === 'failed' || state === 'closed') && <p className="feed-notice">断线后 60 秒内可重新连接；已回收的终端请关闭后新建。无法新建时，请检查服务是否已安装 pi 和终端依赖。</p>}
    <div className="terminal-screen" ref={container} aria-label={`${label} pi 交互区`} />
  </article>;
}
