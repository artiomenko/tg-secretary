import asyncio
import json
import os
import socket
import traceback

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from secretary.llm_router import Router, RouterCfg, Upstream, load_router_cfg, main


class FakeUpstream:
    """A minimal OpenAI-compatible server with switchable behaviour."""

    def __init__(self, name, model):
        self.name, self.model = name, model
        self.loaded = True
        self.status = 200
        self.requests = []
        self.cut_stream = False
        self.slow_stream = False
        app = web.Application()
        app.router.add_get("/v1/models", self.models)
        app.router.add_post("/v1/chat/completions", self.chat)
        self.server = TestServer(app)

    async def models(self, request):
        data = [{"id": self.model}] if self.loaded else []
        return web.json_response({"object": "list", "data": data})

    async def chat(self, request):
        body = await request.json()
        self.requests.append(body)
        if self.status != 200:
            return web.json_response({"error": "That model ID is not loaded."}, status=self.status)
        if body.get("stream"):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            for i in range(3):
                await resp.write(f'data: {{"n": {i}, "from": "{self.name}"}}\n\n'.encode())
                if self.cut_stream and i == 0:
                    raise ConnectionResetError
                if self.slow_stream:
                    await asyncio.sleep(0.15)
            await resp.write(b"data: [DONE]\n\n")
            return resp
        return web.json_response({"choices": [{"message": {"content": f"hi from {self.name}"}}],
                                  "model": body["model"]})

    @property
    def base_url(self):
        return str(self.server.make_url("/v1"))


def router_errors(caplog):
    """ERROR records whose traceback goes through the router (the fake upstreams log their own)."""
    out = []
    for r in caplog.records:
        if r.levelname == "ERROR":
            tb = "".join(traceback.format_exception(*r.exc_info)) if r.exc_info else r.getMessage()
            if os.path.join("secretary", "llm_router.py") in tb:
                out.append(tb)
    return out


def dead_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                    # nothing listens here now
    return f"http://127.0.0.1:{port}/v1"


@pytest.fixture
async def ups():
    pc, strata = FakeUpstream("pc", "big-model"), FakeUpstream("strata", "small-model")
    await pc.server.start_server()
    await strata.server.start_server()
    yield pc, strata
    await pc.server.close()
    await strata.server.close()


async def make_router(upstreams, **kw):
    cfg = RouterCfg(upstreams=upstreams, health_interval=3600, health_timeout=1,
                    connect_timeout=1, **kw)
    router = Router(cfg)
    server = TestServer(router.build_app())
    await server.start_server()
    return router, server


async def post(server, body):
    async with aiohttp.ClientSession() as s:
        async with s.post(server.make_url("/v1/chat/completions"), json=body) as r:
            return r.status, r.headers.get("X-Secretary-Upstream"), await r.read()


def two(pc, strata):
    return [Upstream("pc", pc.base_url, pc.model), Upstream("strata", strata.base_url, strata.model)]


async def test_first_healthy_upstream_and_model_rewrite(ups):
    pc, strata = ups
    router, server = await make_router(two(pc, strata))
    try:
        body = {"model": "secretary", "messages": [{"role": "user", "content": "x"}],
                "chat_template_kwargs": {"enable_thinking": False}}
        status, via, raw = await post(server, body)
        assert status == 200 and via == "pc"
        assert json.loads(raw)["choices"][0]["message"]["content"] == "hi from pc"
        sent = pc.requests[0]
        assert sent["model"] == "big-model" and sent["chat_template_kwargs"] == {"enable_thinking": False}
        assert not strata.requests
    finally:
        await server.close()


async def test_falls_back_when_primary_is_unreachable_and_returns_when_back(ups):
    pc, strata = ups
    upstreams = [Upstream("pc", dead_url(), "big-model"),
                 Upstream("strata", strata.base_url, strata.model)]
    router, server = await make_router(upstreams)
    try:
        assert router.active_name() == "strata"          # startup health check
        status, via, _ = await post(server, {"messages": []})
        assert status == 200 and via == "strata" and strata.requests[0]["model"] == "small-model"
        upstreams[0].base_url = pc.base_url                # the PC came back
        await router.check_all()
        assert router.active_name() == "pc"
        status, via, _ = await post(server, {"messages": []})
        assert via == "pc"
    finally:
        await server.close()


async def test_connection_failure_during_request_fails_over(ups):
    pc, strata = ups
    upstreams = two(pc, strata)
    router, server = await make_router(upstreams)
    try:
        assert router.active_name() == "pc"
        upstreams[0].base_url = dead_url()                 # PC went away between health checks
        status, via, _ = await post(server, {"messages": []})
        assert status == 200 and via == "strata"
        assert upstreams[0].healthy is False
    finally:
        await server.close()


async def test_model_not_loaded_is_skipped(ups):
    pc, strata = ups
    pc.loaded = False
    router, server = await make_router(two(pc, strata))
    try:
        assert router.active_name() == "strata"
        _, via, _ = await post(server, {"messages": []})
        assert via == "strata" and not pc.requests
    finally:
        await server.close()


async def test_409_from_primary_fails_over(ups):
    pc, strata = ups
    router, server = await make_router(two(pc, strata))
    try:
        pc.status = 409                                    # unloaded right after the health check
        status, via, _ = await post(server, {"messages": []})
        assert status == 200 and via == "strata" and len(pc.requests) == 1
        assert router.active_name() == "strata"
    finally:
        await server.close()


async def test_other_errors_are_passed_through(ups):
    pc, strata = ups
    router, server = await make_router(two(pc, strata))
    try:
        pc.status = 400
        status, via, _ = await post(server, {"messages": []})
        assert status == 400 and via == "pc" and not strata.requests
    finally:
        await server.close()


async def test_all_down_gives_503():
    router, server = await make_router([Upstream("a", dead_url(), "m"), Upstream("b", dead_url(), "m")])
    try:
        status, _, raw = await post(server, {"messages": []})
        assert status == 503 and b"no LLM upstream available" in raw
    finally:
        await server.close()


async def test_streaming_is_relayed_intact(ups):
    pc, strata = ups
    router, server = await make_router(two(pc, strata))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(server.make_url("/v1/chat/completions"),
                              json={"messages": [], "stream": True}) as r:
                assert r.headers["Content-Type"].startswith("text/event-stream")
                text = (await r.read()).decode()
        assert text.count("data: {") == 3 and text.endswith("data: [DONE]\n\n")
        assert '"from": "pc"' in text
    finally:
        await server.close()


async def test_no_retry_after_partial_stream(ups, caplog):
    pc, strata = ups
    pc.cut_stream = True
    router, server = await make_router(two(pc, strata))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(server.make_url("/v1/chat/completions"),
                              json={"messages": [], "stream": True}) as r:
                with pytest.raises(aiohttp.ClientPayloadError):
                    await r.read()
        assert not strata.requests                         # a half-sent answer is not replayed
        assert "relay from pc interrupted" in caplog.text
        assert not router_errors(caplog)                   # no unhandled traceback in the router
    finally:
        await server.close()


async def test_client_hangup_mid_stream_is_not_an_error(ups, caplog):
    pc, strata = ups
    pc.slow_stream = True
    router, server = await make_router(two(pc, strata))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(server.make_url("/v1/chat/completions"),
                              json={"messages": [], "stream": True}) as r:
                await r.content.readany()                  # first chunk, then hang up
        await asyncio.sleep(0.5)                           # let the router hit the closed socket
        assert not router_errors(caplog)
    finally:
        await server.close()


async def test_models_props_and_health(ups):
    pc, strata = ups
    router, server = await make_router(two(pc, strata), model_name="secretary", context_length=65536)
    try:
        async with aiohttp.ClientSession() as s:
            models = await (await s.get(server.make_url("/v1/models"))).json()
            props = await (await s.get(server.make_url("/props"))).json()
            health = await (await s.get(server.make_url("/health"))).json()
        assert [m["id"] for m in models["data"]] == ["secretary"]
        assert models["data"][0]["meta"]["n_ctx"] == 65536 and props["n_ctx"] == 65536
        assert health["active"] == "pc" and [u["healthy"] for u in health["upstreams"]] == [True, True]
    finally:
        await server.close()


async def test_bad_body_is_400(ups):
    pc, strata = ups
    router, server = await make_router(two(pc, strata))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(server.make_url("/v1/chat/completions"), data=b"not json") as r:
                assert r.status == 400
        assert not pc.requests
    finally:
        await server.close()


def test_load_router_cfg(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("""
[paths]
data_dir = "d"
[router]
listen = "127.0.0.1:47999"
context_length = 70000
health_interval = 5
[[router.upstreams]]
name = "pc"
base_url = "http://10.0.0.1:13305/v1"
model = "big"
[[router.upstreams]]
base_url = "http://127.0.0.1:47831/v1"
model = "small"
""", encoding="utf-8")
    cfg = load_router_cfg(p)
    assert (cfg.host, cfg.port, cfg.context_length, cfg.health_interval) == ("127.0.0.1", 47999, 70000, 5.0)
    assert [u.name for u in cfg.upstreams] == ["pc", "upstream2"]
    assert cfg.upstreams[0].url("/v1/chat/completions") == "http://10.0.0.1:13305/v1/chat/completions"
    assert cfg.logs_dir == tmp_path / "d" / "logs"


@pytest.mark.parametrize("text", [
    "[llm]\nmodel='x'\n",
    "[router]\n",
    "[router]\nbogus=1\n[[router.upstreams]]\nbase_url='http://x/v1'\nmodel='m'\n",
    "[router]\n[[router.upstreams]]\nbase_url='http://x/v1'\n",
])
def test_invalid_config_exit_2(tmp_path, text):
    p = tmp_path / "config.toml"
    p.write_text(text, encoding="utf-8")
    assert main(["-c", str(p)]) == 2
