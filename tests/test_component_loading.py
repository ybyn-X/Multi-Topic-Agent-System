import logging
import asyncio

import pytest

from agent_factory.tool import load_tool
from tests.test_agent_factory import ScriptedModel


def test_tool_alias_is_bound_to_callable():
    tool = load_tool("quote", "tools.shipping:shipping_fee")
    assert tool.name == "quote"
    assert tool.invoke({"subtotal_yuan": 120}) == "0 元"


def test_async_function_tool_executes_under_configured_alias(monkeypatch):
    import sys
    from agent_factory.work import WorkExecutor

    calls = []

    async def quote(amount: int) -> str:
        calls.append(amount)
        return f"quote {amount}"

    monkeypatch.setattr(sys.modules[__name__], "async_quote", quote, raising=False)
    tool = load_tool("quote", f"{__name__}:async_quote")
    executor = WorkExecutor(tools=[tool])
    result = asyncio.run(executor.execute({"kind": "tool", "request": {
        "name": "quote", "arguments": {"amount": 5}, "call_id": "call-1",
    }}))
    assert calls == [5]
    assert (result.content, result.tool_call_id) == ("quote 5", "call-1")


def test_configured_logging_hook_runs_for_each_model_call(caplog, build_agent):
    with caplog.at_level(logging.INFO, logger="middleware.model_logging"):
        agent = build_agent(
            ScriptedModel(), "外部系统指令",
            {"shipping_fee": "tools.shipping:shipping_fee"},
            [{"ref": "middleware.model_logging:ModelLoggingMiddleware"}],
        )
        result = agent.invoke({"messages": [("user", "商品小计 120 元，运费多少？")]})
    assert result["messages"][-1].content == "运费是 0 元。"
    assert len(caplog.records) == 2


def test_bad_tool_ref_identifies_agent_and_reference(build_agent):
    with pytest.raises(ValueError, match="agent 'example' tool configuration failed: .*tools.shipping:missing"):
        build_agent(tools={"quote": "tools.shipping:missing"})


@pytest.fixture
def poisoned_proxy_environment(monkeypatch):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "OPENAI_PROXY"):
        monkeypatch.setenv(key, "http://127.0.0.1:7897")
        monkeypatch.setenv(key.lower(), "http://127.0.0.1:7897")
    # Explicit proxies must not be bypassed by the environment either.
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")


def openai_spec(**options):
    return {"ref": "langchain_openai:ChatOpenAI", "model": "test-model",
            "api_key": "offline-test", "max_retries": 0, **options}


@pytest.mark.parametrize("proxy", [None, "http://127.0.0.1:11081"])
def test_model_clients_use_only_configured_proxy(poisoned_proxy_environment, proxy):
    import asyncio
    from langchain_core.language_models import BaseChatModel
    from agent_factory._loading import construct

    spec = openai_spec(**({"openai_proxy": proxy} if proxy else {}))
    original = spec.copy()
    model = construct(spec, BaseChatModel)
    try:
        for client in (model.http_client, model.http_async_client):
            assert client.trust_env is False
            if proxy is None:
                assert not client._mounts
            else:
                transports = list(client._mounts.values())
                assert len(transports) == 1
                assert transports[0]._pool._proxy_url.host == b"127.0.0.1"
                assert transports[0]._pool._proxy_url.port == 11081
        assert spec == original
    finally:
        model.http_client.close()
        asyncio.run(model.http_async_client.aclose())


@pytest.mark.parametrize("custom_sides", [("http_client",), ("http_async_client",),
                                         ("http_client", "http_async_client")])
def test_explicit_model_clients_are_preserved(poisoned_proxy_environment, custom_sides):
    import asyncio
    import httpx
    from langchain_core.language_models import BaseChatModel
    from agent_factory._loading import construct

    constructors = {"http_client": httpx.Client, "http_async_client": httpx.AsyncClient}
    supplied = {name: constructors[name](trust_env=False) for name in custom_sides}
    model = construct(openai_spec(**supplied), BaseChatModel)
    try:
        for name, client in supplied.items():
            assert getattr(model, name) is client
        for name in constructors.keys() - supplied.keys():
            assert getattr(model, name).trust_env is False
            assert not getattr(model, name)._mounts
    finally:
        model.http_client.close()
        asyncio.run(model.http_async_client.aclose())


@pytest.fixture
def local_model_endpoint():
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    paths = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            paths.append(self.path)
            payload = json.dumps({
                "id": "offline-response", "object": "chat.completion", "created": 0,
                "model": "test-model", "choices": [{"index": 0,
                    "message": {"role": "assistant", "content": "configured-network-ok"},
                    "finish_reason": "stop"}],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", paths
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize("use_proxy", [False, True])
def test_configured_agent_invokes_sync_and_async_without_environment_proxy(
    tmp_path, monkeypatch, poisoned_proxy_environment, local_model_endpoint, use_proxy,
):
    import asyncio
    import json
    from agent_factory import AgentFactory

    endpoint, paths = local_model_endpoint
    if not use_proxy:
        monkeypatch.setenv("NO_PROXY", "")
        monkeypatch.setenv("no_proxy", "")
    options = openai_spec(base_url="http://model.invalid/v1" if use_proxy else endpoint + "/v1")
    if use_proxy:
        options["openai_proxy"] = endpoint
    directory = tmp_path / "agents" / "network"
    directory.mkdir(parents=True)
    (directory / "SOUL.md").write_text("Reply to the user.", encoding="utf-8")
    (directory / "config.toml").write_text(
        "[model]\n" + "\n".join(f"{key} = {json.dumps(value)}" for key, value in options.items()),
        encoding="utf-8",
    )
    agent = AgentFactory(config_dir=tmp_path).create("network")
    try:
        assert agent.invoke({"messages": [("user", "hello")]})["messages"][-1].content == "configured-network-ok"
        chunks = list(agent.stream({"messages": [("user", "again")]}))
        assert chunks[-1]["model"]["messages"][-1].content == "configured-network-ok"
        async def invoke_and_close():
            try:
                return await agent.ainvoke({"messages": [("user", "hello")]})
            finally:
                await agent.model.http_async_client.aclose()
        result = asyncio.run(invoke_and_close())
        assert result["messages"][-1].content == "configured-network-ok"
        expected_path = "http://model.invalid/v1/chat/completions" if use_proxy else "/v1/chat/completions"
        assert paths == [expected_path] * 3
    finally:
        agent.model.http_client.close()


@pytest.mark.parametrize("entrypoint", ["invoke", "stream"])
def test_sync_openai_timeout_returns_while_http_request_is_still_running(entrypoint):
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event

    import httpx
    from langchain_openai import ChatOpenAI
    from agent_factory import StepEngine

    block, entered, release, exited = Event(), Event(), Event(), Event()

    def respond(request):
        if block.is_set():
            entered.set()
            try:
                assert release.wait(10), "test did not release the request"
            finally:
                exited.set()
        return httpx.Response(200, json={
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
        })

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        model = ChatOpenAI(model="offline", api_key="offline", max_retries=0, http_client=client)
        engine = StepEngine(name="timeout", model=model, prompt="Answer.")
        inputs = {"messages": [("user", "hello")]}

        def call():
            config = {"timeout_s": 0.3}
            if entrypoint == "stream":
                return list(engine.stream(inputs, config))[-1]["model"]["messages"][-1].content
            return engine.invoke(inputs, config)["messages"][-1].content

        try:
            engine.invoke(inputs)  # Finish SDK initialization before exercising the deadline.
            block.set()
            with ThreadPoolExecutor(max_workers=1) as caller:
                pending = caller.submit(call)
                try:
                    assert entered.wait(3)
                    done, _ = wait([pending], timeout=2)
                    assert pending in done, "the caller waited for the blocked HTTP request"
                    with pytest.raises(TimeoutError):
                        pending.result()
                    assert not exited.is_set()
                finally:
                    release.set()
                assert exited.wait(3)
            block.clear()
            assert call() == "ok"
        finally:
            asyncio.run(model.root_async_client.close())
