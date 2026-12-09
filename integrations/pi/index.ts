import { realpath } from "node:fs/promises";
import { createAssistantMessageEventStream } from "@earendil-works/pi-ai";
import type { AssistantMessage } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { BridgeError, ServiceClient } from "./client.ts";
import type { Message, Turn } from "./client.ts";

const CONFIG = "workflow-topic";
const TURN = "workflow-turn";
const PROVIDER = "workflow-service";
const TERMINAL_REVISION = Symbol.for("workflow.pi.terminalRevision");
type Binding = { topic: string; workspace: string };
type CompletedTurn = Binding & { text: string; answer: string };

// A native pi stream adapter preserves user/assistant messages, disk sessions and Esc.
// Its only remote protocol is task_service HTTP/SSE; no OpenAI-compatible gateway.
export default function workflowBridge(pi: ExtensionAPI) {
  let pending: Turn | undefined;
  let preparing: object | undefined;
  let active: { controller: AbortController; done: Promise<void> } | undefined;
  let lifecycle = 0;
  const client = () => new ServiceClient(process.env.TASK_SERVICE_URL ?? "http://127.0.0.1:8765", process.env.TASK_API_TOKEN ?? "");
  const terminalId = process.env.TASK_TERMINAL_ID;
  const capability = process.env.TASK_TERMINAL_TOKEN;

  function session(ctx: ExtensionContext): { binding?: Binding; history: Message[] } {
    let binding: Binding | undefined;
    const history: Message[] = [];
    for (const entry of ctx.sessionManager.getBranch()) {
      if (entry.type === "custom" && entry.customType === CONFIG) binding = entry.data as Binding;
      if (entry.type === "custom" && entry.customType === TURN) {
        const turn = entry.data as CompletedTurn;
        if (binding && turn.topic === binding.topic && turn.workspace === binding.workspace)
          history.push({ role: "user", content: turn.text }, { role: "assistant", content: turn.answer });
      }
    }
    return { binding, history };
  }

  async function report(ctx?: ExtensionContext, binding?: Binding) {
    if (!terminalId || !capability) return;
    // pi reloads the extension when switching sessions. Revisions span the entire PTY process.
    const host = globalThis as typeof globalThis & { [TERMINAL_REVISION]?: number };
    const revision = host[TERMINAL_REVISION] = (host[TERMINAL_REVISION] ?? 0) + 1;
    try {
      await client().reportTerminal(terminalId, capability, revision, ctx?.sessionManager.getSessionId() ?? null,
        binding?.topic ?? null, ctx?.sessionManager.getSessionFile() ?? null);
    } catch {
      ctx?.ui.notify("托管终端身份未获服务确认。", "warning");
    }
  }

  async function showSession(ctx: ExtensionContext) {
    lifecycle++;
    const { binding } = session(ctx);
    ctx.ui.setStatus("workflow", binding ? `Topic: ${binding.topic}` : "使用 /topic 选择工作流");
    await report(ctx, binding);
  }

  async function stop() {
    pending = undefined;
    preparing = undefined;
    active?.controller.abort();
    await active?.done;
  }

  pi.registerProvider(PROVIDER, {
    baseUrl: "http://127.0.0.1", api: "workflow-task-service", apiKey: "local-bridge",
    models: [{ id: "topic", name: "Workflow Topic", reasoning: false, input: ["text"],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 200_000, maxTokens: 32_000 }],
    streamSimple(model, _context, options) {
      const stream = createAssistantMessageEventStream();
      const request = pending;
      pending = undefined; // One user input admits at most one task, even if pi retries.
      const controller = new AbortController();
      const abort = () => controller.abort();
      options?.signal?.addEventListener("abort", abort, { once: true });
      if (options?.signal?.aborted) abort();
      const output: AssistantMessage = {
        role: "assistant", api: model.api, provider: model.provider, model: model.id,
        content: [], stopReason: "stop", timestamp: Date.now(),
        usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
          cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
      };
      const run = async () => {
        try {
          if (!request) throw new BridgeError("请先选择 Topic，再发送新的文本输入。");
          const service = client();
          const stages = { type: "thinking" as const, thinking: "" };
          output.content.push(stages);
          stream.push({ type: "start", partial: output });
          stream.push({ type: "thinking_start", contentIndex: 0, partial: output });
          const answer = await service.run(request, controller.signal, progress => {
            const delta = progress + "\n";
            stages.thinking += delta;
            stream.push({ type: "thinking_delta", contentIndex: 0, delta, partial: output });
          });
          stream.push({ type: "thinking_end", contentIndex: 0, content: stages.thinking, partial: output });
          output.content.push({ type: "text", text: answer });
          stream.push({ type: "text_start", contentIndex: 1, partial: output });
          stream.push({ type: "text_delta", contentIndex: 1, delta: answer, partial: output });
          stream.push({ type: "text_end", contentIndex: 1, content: answer, partial: output });
          pi.appendEntry(TURN, { topic: request.topic, workspace: request.workspace,
            text: service.redact(request.text), answer } satisfies CompletedTurn);
          stream.push({ type: "done", reason: "stop", message: output });
        } catch (error) {
          output.stopReason = controller.signal.aborted ? "aborted" : "error";
          output.errorMessage = error instanceof BridgeError ? error.message : controller.signal.aborted
            ? "本轮已中断。" : "连接工作流服务失败，请在全景观测台检查执行状态。";
          stream.push({ type: "error", reason: output.stopReason, error: output });
        } finally {
          options?.signal?.removeEventListener("abort", abort);
          stream.end();
        }
      };
      const done = Promise.resolve().then(run).finally(() => {
        if (active?.controller === controller) active = undefined;
      });
      active = { controller, done };
      return stream;
    },
  });

  pi.on("session_start", (_event, ctx) => showSession(ctx));
  pi.on("session_tree", (_event, ctx) => showSession(ctx));
  pi.on("session_shutdown", async () => {
    lifecycle++;
    await Promise.all([stop(), report()]);
  });
  pi.on("session_before_tree", async () => { lifecycle++; await stop(); });
  pi.on("session_before_switch", stop);
  pi.on("session_before_fork", stop);
  pi.registerCommand("workflow-cancel", { description: "中断当前工作流", handler: async (_args, ctx) => {
    ctx.abort();
    await stop();
  } });

  pi.registerCommand("topic", {
    description: "选择并锁定当前会话的工作流 Topic",
    handler: async (args, ctx) => {
      if (active || pending || preparing || !ctx.isIdle()) { ctx.ui.notify("请先等待本轮完成或中断。", "warning"); return; }
      const previous = session(ctx);
      if (previous.history.length) { ctx.ui.notify(`本会话已锁定 Topic: ${previous.binding?.topic}，切换主题请新建会话。`, "info"); return; }
      const selection = lifecycle;
      try {
        const service = client();
        const topics = await service.topics();
        const topic = args.trim() || (ctx.hasUI ? await ctx.ui.select("选择工作流 Topic", topics) : undefined);
        if (!topic) return;
        if (!topics.includes(topic)) { ctx.ui.notify("请选择服务中已注册的 Topic。", "warning"); return; }
        const binding = { topic, workspace: await realpath(ctx.cwd) };
        if (selection !== lifecycle) return;
        if (service.redact(JSON.stringify(binding)) !== JSON.stringify(binding))
          throw new BridgeError("Topic 或工作区包含服务凭据，请先更改名称。");
        pi.appendEntry(CONFIG, binding);
        ctx.ui.setStatus("workflow", `Topic: ${topic}`);
        await report(ctx, binding);
        ctx.ui.notify(`已选择 ${topic}，工作区为当前 pi 目录。`, "info");
      } catch { ctx.ui.notify("无法连接工作流服务，请检查地址、令牌和工作区。", "error"); }
    },
  });

  pi.on("input", async (event, ctx) => {
    const { binding, history } = session(ctx);
    if (!binding) { ctx.ui.notify("请先使用 /topic 选择工作流。", "warning"); return { action: "handled" }; }
    if (active || pending || preparing) { ctx.ui.notify("本轮仍在执行，请先等待或中断。", "warning"); return { action: "handled" }; }
    if (event.images?.length || !event.text.trim()) {
      ctx.ui.notify("工作流入口仅支持非空文本。", "warning"); return { action: "handled" };
    }
    const reservation = {};
    preparing = reservation;
    try {
      if (await realpath(ctx.cwd) !== binding.workspace) throw new BridgeError("会话工作区已改变，请新建会话并选择 Topic。");
      const service = client();
      const model = ctx.modelRegistry.find(PROVIDER, "topic");
      if (!model || !await pi.setModel(model)) throw new BridgeError("工作流适配器不可用，请重载扩展。");
      if (preparing !== reservation) throw new BridgeError("本轮已中断。");
      pi.setActiveTools([]);
      pending = { ...binding, session_id: ctx.sessionManager.getSessionId(), history, text: event.text };
      return { action: "transform", text: service.redact(event.text) };
    } catch (error) {
      ctx.ui.notify(error instanceof BridgeError ? error.message : "无法准备工作流请求，请检查服务配置。", "error");
      return { action: "handled" };
    } finally {
      if (preparing === reservation) preparing = undefined;
    }
  });
}
