import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ServiceClient } from '../api/client';
import { TerminalConnection } from '../model/terminal';

vi.mock('@xterm/xterm', () => ({ Terminal: class {} }));
vi.mock('@xterm/addon-fit', () => ({ FitAddon: class {} }));
import { WorkspacePages } from '../components/TerminalWorkbench';

class Socket {
  readyState = 0;
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  sent: object[] = [];
  open() { this.readyState = 1; this.onopen?.(); }
  send(data: string) { this.sent.push(JSON.parse(data)); }
  close() { this.readyState = 3; this.onclose?.(); }
}

afterEach(() => vi.unstubAllGlobals());

describe('embedded terminal lifecycle', () => {
  it('uses Bearer only for ticket HTTP requests, streams input/output and renews tickets on reconnect', async () => {
    vi.stubGlobal('location', { href: 'http://127.0.0.1:8765/' });
    const requests: Array<{ url: string; init?: RequestInit }> = [];
    let tickets = 0;
    const client = new ServiceClient({ baseUrl: '', token: 'private-api-token' }, async (url, init) => {
      requests.push({ url, init });
      if (init?.method === 'DELETE') return new Response(null, { status: 204 });
      return Response.json({ id: 's1', ticket: `ticket-${++tickets}`, workspace: 'workspace-1', expires_in: 30 });
    });
    const display = { write: vi.fn(), onData: vi.fn() };
    let input: (data: string) => void = () => {};
    const disposeInput = vi.fn();
    display.onData.mockImplementation(callback => { input = callback; return { dispose: disposeInput }; });
    const sockets: Socket[] = [];
    const handshakes: Array<{ url: string; protocols: string[] }> = [];
    const status = vi.fn();
    const session = new TerminalConnection(client, display, status, (url, protocols) => {
      handshakes.push({ url, protocols }); const socket = new Socket(); sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    session.resize(112, 37);
    await session.connect();
    sockets[0].open();
    expect(requests[0].url).toBe('/terminal/sessions');
    expect(requests[0].init?.body).toBe('{}');
    expect(requests[0].init?.headers).toHaveProperty('Authorization', 'Bearer private-api-token');
    expect(handshakes[0]).toEqual({ url: 'ws://127.0.0.1:8765/ws/terminal/s1', protocols: ['terminal', 'ticket-1'] });
    expect(JSON.stringify(handshakes)).not.toContain('private-api-token');
    expect(handshakes[0].url).not.toContain('ticket-1');
    expect(sockets[0].sent[0]).toEqual({ type: 'resize', cols: 112, rows: 37 });
    input('/topic\r');
    expect(sockets[0].sent[1]).toEqual({ type: 'input', data: '/topic\r' });
    sockets[0].onmessage?.({ data: JSON.stringify({ type: 'output', data: 'pi output' }) });
    expect(display.write).toHaveBeenCalledWith('pi output');
    await session.connect();
    expect(handshakes).toHaveLength(1);
    sockets[0].close();
    await session.connect();
    expect(requests[1].url).toBe('/terminal/sessions/s1/ticket');
    expect(handshakes[1].protocols).toEqual(['terminal', 'ticket-2']);
    sockets[1].open(); session.dispose(); session.dispose();
    expect(requests.filter(r => r.init?.method === 'DELETE')).toHaveLength(1);
    expect(disposeInput).toHaveBeenCalledOnce();
    expect(sockets[1].readyState).toBe(3);
  });

  it('cleans a late creation receipt after unmount without opening a socket', async () => {
    const release = { resolve: (_value: Response) => {} };
    const fetch = vi.fn((_url: string, init?: RequestInit) => init?.method === 'DELETE'
      ? Promise.resolve(new Response(null, { status: 204 }))
      : new Promise<Response>(resolve => { release.resolve = resolve; }));
    const client = new ServiceClient({ baseUrl: '', token: 'token' }, fetch);
    const open = vi.fn();
    const session = new TerminalConnection(client, { write() {}, onData: () => ({ dispose() {} }) }, vi.fn(), open);
    const pending = session.connect();
    session.dispose();
    release.resolve(Response.json({ id: 'late', ticket: 'late-ticket', workspace: 'late', expires_in: 30 }));
    await pending;
    expect(open).not.toHaveBeenCalled();
    expect(fetch).toHaveBeenLastCalledWith('/terminal/sessions/late', expect.objectContaining({ method: 'DELETE' }));
  });

  it('retains both page subtrees and changes only visibility on page switch', () => {
    const panorama = createElement('section', { id: 'panorama' }, '全景');
    const terminal = createElement('section', { id: 'terminal' }, 'pi');
    const first = WorkspacePages({ page: 'panorama', panorama, terminal });
    const second = WorkspacePages({ page: 'terminal', panorama, terminal });
    for (const tree of [first, second]) {
      const html = renderToStaticMarkup(tree);
      expect(html).toContain('id="panorama"'); expect(html).toContain('id="terminal"');
      expect(html.match(/hidden=""/g)).toHaveLength(1);
    }
    expect(first.props.children[1].props.children).toBe(second.props.children[1].props.children);
    expect(first.props.children[1].props.hidden).toBe(true);
    expect(second.props.children[1].props.hidden).toBe(false);
  });
});
