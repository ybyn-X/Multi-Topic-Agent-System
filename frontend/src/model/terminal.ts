import type { ServiceClient, TerminalTicket } from '../api/client';

export type TerminalState = 'connecting' | 'open' | 'closed' | 'failed';
export interface TerminalDisplay {
  write(data: string): void;
  onData(callback: (data: string) => void): { dispose(): void };
}

// One controller lives as long as its terminal pane, independent of page visibility.
export class TerminalConnection {
  private socket: WebSocket | null = null;
  private receipt: TerminalTicket | null = null;
  private disposed = false;
  private connecting = false;
  private input: { dispose(): void };
  private size = { cols: 80, rows: 24 };

  constructor(private client: ServiceClient, display: TerminalDisplay,
    private status: (state: TerminalState, workspace?: string) => void,
    private openSocket = (url: string, protocols: string[]) => new WebSocket(url, protocols)) {
    this.display = display;
    this.input = display.onData(data => this.send({ type: 'input', data }));
  }
  private display: TerminalDisplay;

  async connect() {
    if (this.disposed || this.connecting || this.socket?.readyState === 1) return;
    this.connecting = true;
    this.status('connecting');
    try {
      const receipt = this.receipt
        ? await this.client.reconnectTerminal(this.receipt.id) : await this.client.createTerminal();
      this.receipt = receipt;
      if (this.disposed) { await this.client.closeTerminal(receipt.id); return; }
      const socket = this.openSocket(this.client.terminalSocketUrl(receipt.id), ['terminal', receipt.ticket]);
      this.socket = socket;
      socket.onopen = () => {
        this.status('open', receipt.workspace);
        this.send({ type: 'resize', ...this.size });
      };
      socket.onmessage = event => {
        const frame = JSON.parse(String(event.data)) as { type: string; data?: string };
        if (frame.type === 'output' && typeof frame.data === 'string') this.display.write(frame.data);
      };
      socket.onclose = () => { if (!this.disposed) this.status('closed', receipt.workspace); };
      socket.onerror = () => { if (!this.disposed) this.status('failed', receipt.workspace); };
    } catch {
      if (!this.disposed) this.status('failed', this.receipt?.workspace);
    } finally {
      this.connecting = false;
    }
  }

  resize(cols: number, rows: number) {
    if (cols < 2 || rows < 2 || cols > 500 || rows > 500) return;
    this.size = { cols, rows };
    this.send({ type: 'resize', ...this.size });
  }

  private send(frame: object) {
    if (this.socket?.readyState === 1) this.socket.send(JSON.stringify(frame));
  }

  dispose() {
    if (this.disposed) return;
    this.disposed = true;
    this.input.dispose();
    this.socket?.close();
    if (this.receipt) void this.client.closeTerminal(this.receipt.id).catch(() => {});
  }
}
