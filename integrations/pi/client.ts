export class BridgeError extends Error {}
export type Message = { role: "user" | "assistant"; content: string };
export type Turn = { topic: string; session_id: string; workspace: string; text: string; history: Message[] };
type Frame = { event: string; data: unknown; id?: string };
type Task = { status: string; result?: unknown };

// Fetch-based SSE carries Authorization without persisting credentials or using URL tokens.
export async function* frames(response: Response): AsyncGenerator<Frame> {
  if (!response.body || !response.headers.get("content-type")?.startsWith("text/event-stream"))
    throw new BridgeError("服务未返回进展流。");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "", event = "message", id: string | undefined, data: string[] = [];
  try {
    while (true) {
      const chunk = await reader.read();
      buffer += decoder.decode(chunk.value, { stream: !chunk.done });
      if (buffer.length + data.join("\n").length > 2 * 1024 * 1024)
        throw new BridgeError("服务进展消息过大。");
      let end: number;
      while ((end = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, end).replace(/\r$/, "");
        buffer = buffer.slice(end + 1);
        if (line === "") {
          if (data.length) yield { event, id, data: JSON.parse(data.join("\n")) };
          event = "message"; id = undefined; data = [];
        } else if (!line.startsWith(":")) {
          const colon = line.indexOf(":");
          const field = colon < 0 ? line : line.slice(0, colon);
          const value = colon < 0 ? "" : line.slice(colon + 1).replace(/^ /, "");
          if (field === "event") event = value;
          if (field === "id") id = value;
          if (field === "data") data.push(value);
        }
      }
      if (chunk.done) return;
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export class ServiceClient {
  private readonly base: string;
  private readonly token: string;
  private readonly fetcher: typeof fetch;

  constructor(base: string, token: string, fetcher: typeof fetch = fetch) {
    const url = new URL(base);
    if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || url.username || url.password
        || url.pathname !== "/" || url.search || url.hash)
      throw new BridgeError("TASK_SERVICE_URL 必须为 http://127.0.0.1:<端口>。");
    if (!/^[\x21-\x7e]+$/.test(token)) throw new BridgeError("请在环境中设置 TASK_API_TOKEN。");
    this.base = url.origin;
    this.token = token;
    this.fetcher = fetcher;
  }

  redact(text: string): string { return text.split(this.token).join("[REDACTED]"); }

  private async request(path: string, init: RequestInit = {}): Promise<Response> {
    const response = await this.fetcher(this.base + path, {
      ...init, redirect: "error",
      headers: { ...init.headers, Authorization: `Bearer ${this.token}`, "Content-Type": "application/json" },
      signal: init.signal ?? AbortSignal.timeout(15_000),
    });
    if (!response.ok) {
      await response.body?.cancel();
      const messages: Record<number, string> = {
        400: "请求被拒绝，请检查 Topic 的 history 输入声明和工作区路径。",
        401: "服务令牌无效。", 413: "对话超过 64 KiB，请新建会话。", 503: "服务暂不可用。",
      };
      throw new BridgeError(messages[response.status] ?? `服务请求失败（HTTP ${response.status}）。`);
    }
    return response;
  }

  async reportTerminal(terminalId: string, capability: string, revision: number,
    sessionId: string | null, topic: string | null, file: string | null): Promise<void> {
    await this.request(`/terminal/sessions/${encodeURIComponent(terminalId)}/bridge`, {
      method: "POST", headers: { "X-Terminal-Bridge": capability }, signal: AbortSignal.timeout(3000),
      body: JSON.stringify({ pid: process.pid, revision, session_id: sessionId, topic, file }),
    });
  }

  async topics(): Promise<string[]> {
    const body = await (await this.request("/topics")).json() as { topics: unknown };
    if (!Array.isArray(body.topics) || !body.topics.every(t => typeof t === "string"))
      throw new BridgeError("服务 Topic 列表无效。");
    return body.topics;
  }

  async run(turn: Turn, signal: AbortSignal, progress: (message: string) => void): Promise<string> {
    const body = JSON.stringify(turn);
    if (Buffer.byteLength(body, "utf8") > 64 * 1024) throw new BridgeError("对话超过 64 KiB，请新建会话。");
    signal.throwIfAborted();
    let taskId: string | undefined;
    let terminal = false;
    try {
      // Do not abort admission: capture the receipt, then cancel it even if Esc arrived in flight.
      const accepted = await (await this.request("/tasks", { method: "POST", body })).json() as { task_id: string };
      if (typeof accepted.task_id !== "string" || !accepted.task_id) throw new BridgeError("服务受理回执无效。");
      taskId = accepted.task_id;
      let after = 0;
      for (let attempt = 0; attempt < 3; attempt++) {
        signal.throwIfAborted();
        try {
          const response = await this.request(`/tasks/${encodeURIComponent(taskId)}/stream?after_seq=${after}`, { signal });
          for await (const frame of frames(response)) {
            if (frame.event === "workflow") {
              const seq = Number(frame.id);
              if (!Number.isSafeInteger(seq) || seq <= after) continue;
              after = seq;
              const entry = frame.data as { kind: string; node_key?: string };
              const labels: Record<string, string> = {
                "task.accepted": "已受理", "task.started": "开始执行",
                "node.started": "节点开始", "node.succeeded": "节点完成", "node.failed": "节点异常",
              };
              if (labels[entry.kind]) progress(this.redact(labels[entry.kind] + (entry.node_key ? ` · ${entry.node_key}` : "")));
            } else if (frame.event === "terminal") {
              terminal = true;
              const task = (frame.data as { task: Task }).task;
              if (task.status !== "succeeded") throw new BridgeError("任务未完成，请在全景观测台查看节点诊断。");
              const result = task.result;
              const value = result && typeof result === "object"
                ? (result as Record<string, unknown>).answer ?? (result as Record<string, unknown>).final ?? result : result;
              return this.redact(typeof value === "string" ? value : JSON.stringify(value) ?? "任务完成。");
            } else if (frame.event === "error") throw new BridgeError("服务进展流中断。");
          }
        } catch (error) {
          if (signal.aborted || terminal || attempt === 2) throw error;
        }
      }
      throw new BridgeError("服务进展流中断，请在全景观测台检查执行状态。");
    } finally {
      if (taskId && !terminal) {
        // Independent signal: cancellation must reach the server after local reads are aborted.
        await this.request(`/tasks/${encodeURIComponent(taskId)}/cancel`, { method: "POST" })
          .catch(() => { throw new BridgeError("取消未获服务确认，请在全景观测台检查执行状态。"); });
      }
    }
  }
}
