import assert from "node:assert/strict";
import { createServer } from "node:http";
import type { IncomingMessage, ServerResponse } from "node:http";
import { test } from "node:test";
import { ServiceClient, frames } from "../client.ts";

const token = "synthetic-bridge-secret";
const turn = { topic: "writing", session_id: "pi-session", workspace: "C:/workspace", text: "你好", history: [] };
const terminal = (result: unknown = { answer: "完成" }, status = "succeeded") =>
  `event: terminal\ndata: ${JSON.stringify({ task: { status, result } })}\n\n`;
const progress = (seq = 1) => `event: workflow\nid: ${seq}\ndata: {"kind":"node.started","node_key":"reply"}\n\n`;

async function server(handler: (req: IncomingMessage, res: ServerResponse, body: string) => void | Promise<void>) {
  const requests: string[] = [];
  const instance = createServer(async (req, res) => {
    try {
      requests.push(`${req.method} ${req.url}`);
      assert.equal(req.headers.authorization, `Bearer ${token}`);
      let body = "";
      for await (const chunk of req) body += chunk;
      if (req.url === "/tasks") { await handler(req, res, body); return; }
      if (req.url?.endsWith("/cancel")) { res.end("{}"); return; }
      await handler(req, res, body);
    } catch (error) { res.destroy(error as Error); }
  });
  await new Promise<void>(resolve => instance.listen(0, "127.0.0.1", resolve));
  const address = instance.address();
  assert(address && typeof address === "object");
  return {
    client: new ServiceClient(`http://127.0.0.1:${address.port}`, token), requests,
    close: () => new Promise<void>(resolve => { instance.closeAllConnections(); instance.close(() => resolve()); }),
  };
}

test("SSE handles UTF-8 split bytes, CRLF, multiline data and comments", async () => {
  const encoded = new TextEncoder().encode(': heartbeat\r\nevent: terminal\r\ndata: {"answer":\r\ndata: "你好"}\r\n\r\n');
  const response = new Response(new ReadableStream({ start(controller) {
    for (const byte of encoded) controller.enqueue(new Uint8Array([byte]));
    controller.close();
  } }), { headers: { "Content-Type": "text/event-stream" } });
  const result = [];
  for await (const frame of frames(response)) result.push(frame);
  assert.deepEqual(result, [{ event: "terminal", id: undefined, data: { answer: "你好" } }]);
});

test("loopback-only URL validation and credential-free failures", async () => {
  for (const url of ["https://127.0.0.1", "http://localhost:8765", "http://example.com", "http://x:y@127.0.0.1", "http://127.0.0.1/path", "http://127.0.0.1?token=x"])
    assert.throws(() => new ServiceClient(url, token));
  const fixture = await server((_req, res) => { res.writeHead(401); res.end(token); });
  try { await assert.rejects(fixture.client.topics(), error => error instanceof Error && !error.message.includes(token)); }
  finally { await fixture.close(); }
});

test("forwards history and workspace, reconnects by cursor without repeating progress", async () => {
  let attempts = 0;
  const request = { ...turn, history: [{ role: "user" as const, content: "earlier" }] };
  const fixture = await server((req, res, body) => {
    if (req.url === "/topics") { res.end('{"topics":["writing"]}'); return; }
    if (req.url === "/tasks") { assert.deepEqual(JSON.parse(body), request); res.end('{"task_id":"hidden-id"}'); return; }
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    attempts++;
    if (attempts === 1) res.end(progress());
    else {
      assert.equal(req.url, "/tasks/hidden-id/stream?after_seq=1");
      res.end(progress() + progress(2) + terminal({ answer: `完成 ${token}` }));
    }
  });
  try {
    assert.deepEqual(await fixture.client.topics(), ["writing"]);
    const messages: string[] = [];
    assert.equal(await fixture.client.run(request, new AbortController().signal, s => messages.push(s)), "完成 [REDACTED]");
    assert.equal(messages.length, 2);
    assert(!JSON.stringify(messages).includes("hidden-id"));
    assert(!fixture.requests.some(p => p.endsWith("/cancel")));
  } finally { await fixture.close(); }
});

test("Esc during admission retains the receipt and cancels before starting SSE", async () => {
  const controller = new AbortController();
  const fixture = await server((_req, res) => { controller.abort(); res.end('{"task_id":"hidden-id"}'); });
  try {
    await assert.rejects(fixture.client.run(turn, controller.signal, () => {}));
    assert.deepEqual(fixture.requests, ["POST /tasks", "POST /tasks/hidden-id/cancel"]);
  } finally { await fixture.close(); }
});

test("Esc interrupts an active stream and sends an independent cancellation request", async () => {
  const controller = new AbortController();
  const fixture = await server((req, res) => {
    if (req.url === "/tasks") { res.end('{"task_id":"hidden-id"}'); return; }
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.write(progress());
  });
  try {
    await assert.rejects(fixture.client.run(turn, controller.signal, () => controller.abort()));
    assert(fixture.requests.includes("POST /tasks/hidden-id/cancel"));
  } finally { await fixture.close(); }
});

test("terminal failure is not retried; broken streams cancel after bounded reconnects", async () => {
  for (const failed of [true, false]) {
    const fixture = await server((req, res) => {
      if (req.url === "/tasks") { res.end('{"task_id":"hidden-id"}'); return; }
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(failed ? terminal(undefined, "failed") : ": heartbeat\n\n");
    });
    try {
      await assert.rejects(fixture.client.run(turn, new AbortController().signal, () => {}));
      assert.equal(fixture.requests.filter(p => p.startsWith("GET")).length, failed ? 1 : 3);
      assert.equal(fixture.requests.some(p => p.endsWith("/cancel")), !failed);
    } finally { await fixture.close(); }
  }
});

test("pre-abort and oversized histories never submit a task", async () => {
  const fixture = await server((_req, res) => { res.end("{}"); });
  try {
    await assert.rejects(fixture.client.run(turn, AbortSignal.abort(), () => {}));
    await assert.rejects(fixture.client.run({ ...turn, text: "中".repeat(30_000) }, new AbortController().signal, () => {}), /64 KiB/);
    assert.deepEqual(fixture.requests, []);
  } finally { await fixture.close(); }
});
