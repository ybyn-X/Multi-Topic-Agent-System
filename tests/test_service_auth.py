"""Prove the tokenless browser boundary over real loopback HTTP connections."""
import asyncio
from unittest.mock import Mock

from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
import pytest

from task_service.__main__ import RUNTIME, application
from task_service import terminal
from tests.test_deployment import write_agent_and_topic


TOKEN = "same-origin-contract-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def service(tmp_path, monkeypatch):
    write_agent_and_topic(tmp_path / "config", "shipping")
    settings = tmp_path / "service.toml"
    settings.write_text('config_dir="config"\nstate_dir="state"\ndefault_topic="shipping"\n', encoding="utf-8")
    monkeypatch.setenv("TASK_API_TOKEN", TOKEN)
    return application(settings)[0]


@pytest.mark.parametrize("signal", ["fetch", "origin", "both"])
def test_same_origin_reads_and_sse_need_no_token(service, signal):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            headers = {}
            if signal in ("fetch", "both"):
                headers["Sec-Fetch-Site"] = "same-origin"
            if signal in ("origin", "both"):
                headers["Origin"] = str(client.make_url(""))
            for path in ("/status", "/tasks", "/agents", "/topics"):
                async with client.get(path, headers=headers) as response:
                    assert response.status == 200, await response.text()
                    assert TOKEN not in await response.text()
            assert (await client.head("/status", headers=headers)).status == 200
            async with client.get("/stream", headers=headers) as response:
                assert response.status == 200
                assert response.content_type == "text/event-stream"
                assert await asyncio.wait_for(response.content.readline(), 5) == b"event: snapshot\n"
    asyncio.run(scenario())


def test_same_origin_writes_run_tasks_and_reload_without_token(service):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            headers = {"Origin": str(client.make_url(""))}
            response = await client.post("/tasks", headers=headers, json={"text": "local browser"})
            assert response.status == 202, await response.text()
            task_id = (await response.json())["task_id"]
            assert (await service[RUNTIME].wait(task_id)).status == "succeeded"
            response = await client.post("/admin/reload", headers=headers)
            assert response.status == 200
            assert (await response.json())["revision"] == 2
            headers["Sec-Fetch-Site"] = "same-origin"
            assert (await client.post(f"/tasks/{task_id}/cancel", headers=headers)).status == 200
    asyncio.run(scenario())


@pytest.mark.parametrize("method,path", [
    ("GET", "/status"), ("GET", "/tasks"), ("GET", "/stream"),
    ("HEAD", "/status"), ("POST", "/admin/reload"),
    ("POST", "/terminal/sessions"), ("POST", "/terminal/sessions/unknown/ticket"),
    ("DELETE", "/terminal/sessions/unknown"),
])
def test_untrusted_browser_headers_never_authorize(service, method, path):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            origin = str(client.make_url(""))
            host = client.make_url("").authority
            for headers in (
                {},
                {"Origin": "https://evil.example"},
                {"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"},
                {"Origin": origin, "Sec-Fetch-Site": "cross-site"},
                {"Origin": origin, "Sec-Fetch-Site": "same-site"},
                {"Origin": origin, "Sec-Fetch-Site": "none"},
                {"Origin": "null", "Sec-Fetch-Site": "same-origin"},
                {"Origin": "http://[invalid", "Sec-Fetch-Site": "same-origin"},
                {"Origin": origin + "/", "Sec-Fetch-Site": "same-origin"},
                {"Origin": origin + "?query", "Sec-Fetch-Site": "same-origin"},
                {"Origin": origin.replace("http:", "https:"), "Sec-Fetch-Site": "same-origin"},
                {"Origin": "http://127.0.0.1:1", "Sec-Fetch-Site": "same-origin"},
                {"Origin": origin.replace("127.0.0.1", "user@127.0.0.1")},
                {"Origin": origin, "Host": "evil.example"},
                {"Origin": origin, "Host": "127.0.0.1:1"},
                {"Origin": origin, "Host": "127.0.0.1"},
                {"Origin": origin, "Host": host.replace("127.0.0.1", "localhost")},
                {"Origin": origin, "Authorization": "Bearer incorrect"},
                {"Origin": origin, "Authorization": ""},
                [("Origin", origin), ("Origin", "https://evil.example")],
                [("Origin", origin), ("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "cross-site")],
                [("Authorization", AUTH["Authorization"]), ("Authorization", "Bearer incorrect")],
                {"X-Forwarded-For": "127.0.0.1", "X-Forwarded-Host": host, "X-Forwarded-Proto": "http"},
            ):
                response = await client.request(method, path, headers=headers)
                assert response.status == 401, (method, path, headers, await response.text())
                assert response.headers["WWW-Authenticate"] == "Bearer"
                if method != "HEAD":
                    assert await response.json() == {"error": "UNAUTHORIZED"}
            if method not in ("GET", "HEAD"):
                response = await client.request(method, path, headers={"Sec-Fetch-Site": "same-origin"})
                assert response.status == 401
            assert (await client.get("/status", headers=AUTH)).status == 200
            assert (await (await client.get("/status", headers=AUTH)).json())["revision"] == 1
    asyncio.run(scenario())


def test_bearer_clients_still_read_submit_and_reload(service):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            assert (await client.get("/health")).status == 200
            assert (await client.get("/status", headers=AUTH)).status == 200
            response = await client.post("/tasks", headers=AUTH, json={"text": "pi client"})
            assert response.status == 202
            assert (await service[RUNTIME].wait((await response.json())["task_id"])).status == "succeeded"
            assert (await client.post("/admin/reload", headers=AUTH)).status == 200
    asyncio.run(scenario())


@pytest.mark.parametrize("local,peer", [
    (None, ("127.0.0.1", 40000)), (("127.0.0.1", 8765), None),
    (("0.0.0.0", 8765), ("127.0.0.1", 40000)),
    (("192.0.2.1", 8765), ("127.0.0.1", 40000)),
    (("127.0.0.1", 8765), ("192.0.2.1", 40000)),
    (("127.0.0.1", 8765), ("::1", 40000, 0, 0)),
])
def test_browser_headers_cannot_replace_loopback_transport(local, peer):
    transport = Mock()
    transport.get_extra_info.side_effect = lambda name, default=None: {
        "sockname": local, "peername": peer,
    }.get(name, default)
    request = make_mocked_request("GET", "/status", transport=transport, headers={
        "Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "same-origin",
        "X-Forwarded-For": "127.0.0.1", "X-Forwarded-Host": "127.0.0.1:8765",
    })
    assert not terminal.is_same_origin_browser(request)
