// 纯函数 SSE 解析器：按 WHATWG text/event-stream 规则把分块文本切成帧。
// 只处理 event / data / id 字段，注释行（如 ": heartbeat"）作为心跳回调。

export interface RawSseFrame {
  event: string;
  data: string;
  id: string | null;
}

export class SseParser {
  private buffer = '';
  private event = '';
  private data: string[] = [];
  private id: string | null = null;
  private hasField = false;

  constructor(
    private readonly onFrame: (frame: RawSseFrame) => void,
    private readonly onComment: (text: string) => void = () => {},
  ) {}

  push(chunk: string): void {
    this.buffer += chunk;
    let index: number;
    while ((index = this.findLineEnd()) >= 0) {
      const line = this.buffer.slice(0, index);
      const skip = this.buffer[index] === '\r' && this.buffer[index + 1] === '\n' ? 2 : 1;
      this.buffer = this.buffer.slice(index + skip);
      this.line(line);
    }
  }

  /** 流结束时调用；不完整的帧按规范丢弃。 */
  end(): void {
    this.buffer = '';
    this.reset();
  }

  private findLineEnd(): number {
    for (let i = 0; i < this.buffer.length; i += 1) {
      const ch = this.buffer[i];
      if (ch === '\n') return i;
      if (ch === '\r') {
        // 末尾单独的 \r 需要等待下一块确认是否为 \r\n
        if (i === this.buffer.length - 1) return -1;
        return i;
      }
    }
    return -1;
  }

  private line(line: string): void {
    if (line === '') {
      if (this.hasField) {
        this.onFrame({ event: this.event || 'message', data: this.data.join('\n'), id: this.id });
      }
      this.reset();
      return;
    }
    if (line.startsWith(':')) {
      this.onComment(line.slice(1).trim());
      return;
    }
    const colon = line.indexOf(':');
    const field = colon < 0 ? line : line.slice(0, colon);
    let value = colon < 0 ? '' : line.slice(colon + 1);
    if (value.startsWith(' ')) value = value.slice(1);
    this.hasField = true;
    if (field === 'event') this.event = value;
    else if (field === 'data') this.data.push(value);
    else if (field === 'id') this.id = value;
  }

  private reset(): void {
    this.event = '';
    this.data = [];
    this.id = null;
    this.hasField = false;
  }
}
