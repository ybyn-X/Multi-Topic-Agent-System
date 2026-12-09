import assert from "node:assert/strict";
import { mkdtemp, mkdir, readFile, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { createAgentSession, DefaultResourceLoader, SessionManager, SettingsManager } from "@earendil-works/pi-coding-agent";
import type { AgentSession } from "@earendil-works/pi-coding-agent";
import type { Turn } from "../client.ts";

test("real pi sessions persist two turns, restore branch history and cancel through native abort", async () => {
  const root = await mkdtemp(join(tmpdir(), "workflow-pi-test-"));
  const workspace = await realpath(root);
  const agentDir = join(workspace, "agent");
  await mkdir(agentDir);
  const extensionPath = fileURLToPath(new URL("../index.ts", import.meta.url));
  const env = { token: process.env.TASK_API_TOKEN, url: process.env.TASK_SERVICE_URL };
  const originalFetch = globalThis.fetch;
  process.env.TASK_API_TOKEN = "synthetic-bridge-token";
  process.env.TASK_SERVICE_URL = "http://127.0.0.1:8765";
  const requests: Turn[] = [];
  let cancelCount = 0, blocked = false;
  let entered: (() => void) | undefined;
  let current: AgentSession | undefined;
  globalThis.fetch = async (input, init) => {
    const url = String(input);
    assert.equal((init?.headers as Record<string, string>).Authorization, "Bearer synthetic-bridge-token");
    if (url.endsWith("/topics")) return Response.json({ topics: ["writing", "other"] });
    if (url.endsWith("/tasks")) {
      requests.push(JSON.parse(init?.body as string));
      return Response.json({ task_id: "backend-only-id" });
    }
    if (url.endsWith("/cancel")) { cancelCount++; return Response.json({}); }
    const stream = new ReadableStream<Uint8Array>({ start(controller) {
      if (blocked) {
        init?.signal?.addEventListener("abort", () => controller.error(new DOMException("Aborted", "AbortError")), { once: true });
        entered?.();
      } else {
        controller.enqueue(new TextEncoder().encode('event: workflow\nid: 1\ndata: {"kind":"node.started","node_key":"reply"}\n\n' +
          `event: terminal\ndata: ${JSON.stringify({ task: { status: "succeeded", result: { answer: `reply ${requests.length}` } } })}\n\n`));
        controller.close();
      }
    } });
    return new Response(stream, { headers: { "Content-Type": "text/event-stream" } });
  };
  try {
    const notices: string[] = [];
    async function load(manager: SessionManager) {
      const settingsManager = SettingsManager.inMemory({ compaction: { enabled: false }, retry: { enabled: false } });
      const loader = new DefaultResourceLoader({ cwd: workspace, agentDir, settingsManager,
        additionalExtensionPaths: [extensionPath], noExtensions: true,
        noSkills: true, noPromptTemplates: true, noThemes: true, noContextFiles: true });
      await loader.reload();
      assert.deepEqual(loader.getExtensions().errors, []);
      const { session } = await createAgentSession({ cwd: workspace, agentDir, resourceLoader: loader,
        settingsManager, sessionManager: manager, noTools: "all" });
      await session.bindExtensions({ mode: "rpc", uiContext: { ...session.extensionRunner.getUIContext(),
        notify: (s: string) => notices.push(s), setStatus: () => {} } });
      current = session;
      return session;
    }
    let manager = SessionManager.create(workspace, join(workspace, "sessions"));
    const sessionId = manager.getSessionId();
    let session = await load(manager);
    await session.prompt("before selection");
    assert.equal(requests.length, 0);
    await session.prompt("/topic writing");
    const branchPoint = manager.getLeafId()!;
    await session.prompt("first");
    assert.equal(requests.length, 1, JSON.stringify(notices));
    assert.equal(requests[0].session_id, sessionId);
    const path = manager.getSessionFile()!;
    const disk = await readFile(path, "utf8");
    assert(disk.includes('"role":"user"') && disk.includes('"role":"assistant"'));
    assert(disk.includes("reply 1") && disk.includes("节点开始"));
    await session.prompt("/topic other");
    assert(notices.some(s => s.includes("已锁定")));
    await session.extensionRunner.emit({ type: "session_shutdown", reason: "reload" });
    session.dispose();
    manager = SessionManager.open(path);
    session = await load(manager);
    await session.prompt("second");
    assert.deepEqual(requests[1], { topic: "writing", session_id: sessionId, workspace, text: "second", history: [
      { role: "user", content: "first" }, { role: "assistant", content: "reply 1" },
    ] });
    await session.prompt("image", { images: [{ type: "image", data: "", mimeType: "image/png" }] });
    assert.equal(requests.length, 2);
    await session.navigateTree(branchPoint, { summarize: false });
    await session.prompt("fork synthetic-bridge-token");
    assert.deepEqual(requests[2].history, []);
    assert.equal(requests[2].session_id, sessionId);
    const beforeConcurrent: number = requests.length;
    await Promise.all([session.prompt("concurrent one"), session.prompt("concurrent two")]);
    assert.equal(requests.length, beforeConcurrent + 1);
    blocked = true;
    for (const cancel of ["native", "command", "shutdown"]) {
      const started = new Promise<void>(resolve => { entered = resolve; });
      const pending = session.prompt("slow");
      await started;
      const count: number = requests.length;
      await session.prompt("overlap");
      assert.equal(requests.length, count);
      if (cancel === "native") await session.abort();
      else if (cancel === "command") await session.prompt("/workflow-cancel");
      else await session.extensionRunner.emit({ type: "session_shutdown", reason: "new" });
      await pending;
    }
    assert.equal(cancelCount, 3);
    const saved = await readFile(path, "utf8");
    assert(!saved.includes("backend-only-id"));
    assert(!saved.includes("synthetic-bridge-token"));
    const completed = saved.trim().split("\n").map(line => JSON.parse(line))
      .filter(entry => entry.type === "custom" && entry.customType === "workflow-turn");
    assert(!completed.some(entry => entry.data.text === "slow"));
    blocked = false;
    await session.extensionRunner.emit({ type: "session_shutdown", reason: "new" });
    session.dispose();
    manager = SessionManager.create(workspace, join(workspace, "sessions"));
    session = await load(manager);
    await session.prompt("/topic writing");
    await session.prompt("new session");
    assert.equal(requests.at(-1)?.session_id, manager.getSessionId());
    assert.notEqual(requests.at(-1)?.session_id, sessionId);
  } finally {
    await current?.extensionRunner.emit({ type: "session_shutdown", reason: "quit" });
    current?.dispose();
    globalThis.fetch = originalFetch;
    for (const [name, value] of [["TASK_API_TOKEN", env.token], ["TASK_SERVICE_URL", env.url]]) {
      if (value === undefined) delete process.env[name!]; else process.env[name!] = value;
    }
    assert(resolve(root).startsWith(resolve(tmpdir()) + (process.platform === "win32" ? "\\" : "/")));
    await rm(root, { recursive: true, force: true });
  }
});
