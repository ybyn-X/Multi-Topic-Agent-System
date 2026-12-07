import { describe, expect, it } from 'vitest';
import { SseParser, type RawSseFrame } from '../api/sse';

function collect(chunks: string[]) {
  const frames: RawSseFrame[] = [];
  const comments: string[] = [];
  const parser = new SseParser((f) => frames.push(f), (c) => comments.push(c));
  for (const chunk of chunks) parser.push(chunk);
  parser.end();
  return { frames, comments };
}

describe('SseParser', () => {
  it('parses frames split across arbitrary chunk boundaries', () => {
    const text = 'event: snapshot\ndata: {"a":1}\n\nid: 7\nevent: workflow\ndata: {"seq":7}\n\n';
    for (let cut = 1; cut < text.length; cut += 1) {
      const { frames } = collect([text.slice(0, cut), text.slice(cut)]);
      expect(frames).toEqual([
        { event: 'snapshot', data: '{"a":1}', id: null },
        { event: 'workflow', data: '{"seq":7}', id: '7' },
      ]);
    }
  });

  it('handles CRLF, heartbeat comments and multi-line data', () => {
    const { frames, comments } = collect([': heartbeat\r\n\r\nevent: x\r\ndata: a\r', '\ndata: b\r\n\r\n']);
    expect(comments).toEqual(['heartbeat']);
    expect(frames).toEqual([{ event: 'x', data: 'a\nb', id: null }]);
  });

  it('drops an incomplete trailing frame', () => {
    const { frames } = collect(['event: terminal\ndata: {}']);
    expect(frames).toEqual([]);
  });
});
