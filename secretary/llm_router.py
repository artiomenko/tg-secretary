"""OpenAI-compatible LLM router: first healthy upstream wins, the next ones are fallbacks.

    python -m secretary.llm_router -c config.toml

Reads the [router] section of config.toml (see config.example.toml). The bot and the KB agent point
at the router (e.g. http://127.0.0.1:47900/v1, model "secretary"); each request goes to the first
upstream whose /models answers and lists its model, with `model` rewritten to that upstream's id.
A typical setup is a fast model on another PC first and the local model as the fallback.

- Health: GET <base_url>/models every `health_interval` s (`health_timeout` s timeout).
- Requests (POST /v1/chat/completions, /v1/completions) are forwarded with the body unchanged
  except `model`; responses (JSON or SSE streams) are passed back as they arrive.
- An upstream that cannot be connected to, or answers 409/503 ("model not loaded / unavailable"),
  before any byte was sent to the client is marked down and the next one is tried. After the
  response started, errors are passed through (a half-sent answer cannot be replayed).
- GET /v1/models lists only `model_name` with `context_length` (meta.n_ctx, as llama.cpp reports
  it); GET /props mirrors llama.cpp's n_ctx; GET /health shows every upstream's state.

Exit codes: 0 ok, 2 invalid config, 3 the listen address is in use (another router running).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import signal
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from .common.logs import setup_file_logging

log = logging.getLogger("secretary.router")

EXIT_OK, EXIT_CONFIG, EXIT_IN_USE = 0, 2, 3
FAILOVER_STATUS = {409, 503}          # model not loaded / server busy or starting
PROXY_PATHS = ("/v1/chat/completions", "/v1/completions")
DROP_RESPONSE_HEADERS = {"content-length", "content-encoding", "transfer-encoding", "connection",
                         "keep-alive", "date", "server"}


@dataclass
class Upstream:
    name: str
    base_url: str
    model: str
    healthy: bool | None = None       # None = not checked yet
    last_error: str = ""
    last_change: float = 0.0

    def url(self, path: str) -> str:
        """`path` like '/v1/chat/completions' -> base_url (which already ends in /v1) + rest."""
        rest = path[len("/v1"):] if path.startswith("/v1") else path
        return self.base_url.rstrip("/") + rest


@dataclass
class RouterCfg:
    upstreams: list[Upstream]
    host: str = "127.0.0.1"
    port: int = 47900
    model_name: str = "secretary"
    context_length: int = 65536
    health_interval: float = 15.0
    health_timeout: float = 2.0
    connect_timeout: float = 3.0
    read_timeout: float = 900.0      # max silence between chunks of an upstream answer
    logs_dir: Path = field(default_factory=lambda: Path("data/logs"))


_KNOWN = {"listen", "model_name", "context_length", "health_interval", "health_timeout",
          "connect_timeout", "read_timeout", "upstreams"}


def load_router_cfg(path: str | Path) -> RouterCfg:
    """Parse [router] from config.toml; logs go to <[paths] data_dir>/logs. Raises ValueError."""
    path = Path(path)
    with path.open("rb") as f:
        raw = tomllib.load(f)
    r = raw.get("router")
    if not isinstance(r, dict):
        raise ValueError(f"{path}: no [router] section")
    unknown = set(r) - _KNOWN
    if unknown:
        raise ValueError(f"Unknown config keys in [router]: {sorted(unknown)}")
    ups = []
    for i, u in enumerate(r.get("upstreams") or []):
        missing = [k for k in ("base_url", "model") if not str(u.get(k, "")).strip()]
        if missing:
            raise ValueError(f"[[router.upstreams]] #{i + 1}: missing {', '.join(missing)}")
        ups.append(Upstream(name=str(u.get("name") or f"upstream{i + 1}"),
                            base_url=str(u["base_url"]).strip(), model=str(u["model"]).strip()))
    if not ups:
        raise ValueError("[router] needs at least one [[router.upstreams]] entry")
    host, _, port = str(r.get("listen", "127.0.0.1:47900")).rpartition(":")
    data_dir = Path(raw.get("paths", {}).get("data_dir", "data"))
    if not data_dir.is_absolute():
        data_dir = path.resolve().parent / data_dir
    cfg = RouterCfg(upstreams=ups, host=host or "127.0.0.1", port=int(port),
                    logs_dir=data_dir / "logs")
    for k in ("model_name", "context_length", "health_interval", "health_timeout",
              "connect_timeout", "read_timeout"):
        if k in r:
            setattr(cfg, k, type(getattr(cfg, k))(r[k]))
    return cfg


class Router:
    def __init__(self, cfg: RouterCfg):
        self.cfg = cfg
        self.session: aiohttp.ClientSession | None = None
        self._health_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ health
    def _set(self, u: Upstream, healthy: bool, error: str = "") -> None:
        if u.healthy is not healthy:
            u.last_change = time.time()
            before = self.active_name()
            u.healthy = healthy
            u.last_error = error
            state = "up" if healthy else f"down ({error})"
            log.info("upstream %s %s; active: %s -> %s", u.name, state, before, self.active_name())
        else:
            u.last_error = error

    async def check(self, u: Upstream) -> bool:
        assert self.session is not None
        try:
            timeout = aiohttp.ClientTimeout(total=self.cfg.health_timeout)
            async with self.session.get(u.url("/v1/models"), timeout=timeout) as resp:
                if resp.status != 200:
                    self._set(u, False, f"HTTP {resp.status}")
                    return False
                data = await resp.json(content_type=None)
            ids = {m.get("id") for m in (data.get("data") or []) if isinstance(m, dict)}
            if u.model not in ids:
                self._set(u, False, f"model {u.model!r} not loaded")
                return False
            self._set(u, True)
            return True
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, AttributeError) as e:
            self._set(u, False, type(e).__name__ if not str(e) else str(e)[:200])
            return False

    async def check_all(self) -> None:
        await asyncio.gather(*(self.check(u) for u in self.cfg.upstreams))

    async def _health_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.health_interval)
            await self.check_all()

    def candidates(self) -> list[Upstream]:
        """Healthy upstreams in priority order; if none is known healthy, try all of them."""
        ok = [u for u in self.cfg.upstreams if u.healthy]
        return ok or list(self.cfg.upstreams)

    def active_name(self) -> str:
        ok = [u.name for u in self.cfg.upstreams if u.healthy]
        return ok[0] if ok else "none"

    # ------------------------------------------------------------------ handlers
    async def h_models(self, request: web.Request) -> web.Response:
        n = self.cfg.context_length
        return web.json_response({"object": "list", "data": [{
            "id": self.cfg.model_name, "object": "model", "owned_by": "secretary-router",
            "context_length": n, "meta": {"n_ctx": n, "n_ctx_train": n}}]})

    async def h_props(self, request: web.Request) -> web.Response:
        n = self.cfg.context_length
        return web.json_response({"n_ctx": n, "default_generation_settings": {"n_ctx": n}})

    async def h_health(self, request: web.Request) -> web.Response:
        return web.json_response({"active": self.active_name(), "upstreams": [
            {"name": u.name, "base_url": u.base_url, "model": u.model, "healthy": u.healthy,
             "error": u.last_error, "since": u.last_change} for u in self.cfg.upstreams]})

    async def h_proxy(self, request: web.Request) -> web.StreamResponse:
        assert self.session is not None
        raw = await request.read()
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            return web.json_response({"error": {"message": "request body is not JSON"}}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": {"message": "request body must be an object"}},
                                     status=400)
        headers = {"Content-Type": "application/json",
                   "Accept": request.headers.get("Accept", "*/*")}
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=self.cfg.connect_timeout,
                                        sock_read=self.cfg.read_timeout)
        errors = []
        for u in self.candidates():
            data = json.dumps({**body, "model": u.model}).encode()
            try:
                resp = await self.session.post(u.url(request.path), data=data, headers=headers,
                                               timeout=timeout)
            except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as e:
                self._set(u, False, type(e).__name__ if not str(e) else str(e)[:200])
                errors.append(f"{u.name}: {u.last_error}")
                continue
            async with resp:
                if resp.status in FAILOVER_STATUS:
                    detail = (await resp.text())[:200]
                    self._set(u, False, f"HTTP {resp.status} {detail}")
                    errors.append(f"{u.name}: HTTP {resp.status}")
                    continue
                return await self._relay(request, resp, u)
        log.warning("no upstream answered %s: %s", request.path, "; ".join(errors))
        return web.json_response(
            {"error": {"message": "no LLM upstream available: " + "; ".join(errors),
                       "type": "upstream_unavailable"}}, status=503)

    async def _relay(self, request: web.Request, resp: aiohttp.ClientResponse,
                     u: Upstream) -> web.StreamResponse:
        out = web.StreamResponse(status=resp.status)
        for k, v in resp.headers.items():
            if k.lower() not in DROP_RESPONSE_HEADERS:
                out.headers[k] = v
        out.headers["X-Secretary-Upstream"] = u.name
        await out.prepare(request)
        # once headers are sent nothing can be retried: an upstream that dies mid-answer
        # (ClientPayloadError) or a client that hangs up (ClientConnectionResetError) just
        # ends this response; the health loop notices a dead upstream on its own
        try:
            async for chunk in resp.content.iter_any():
                await out.write(chunk)
            await out.write_eof()
        except (ConnectionResetError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            log.warning("relay from %s interrupted: %s", u.name, type(e).__name__)
            if request.transport is not None:
                request.transport.close()      # the client must see a cut answer, not a clean end
        return out

    # ------------------------------------------------------------------ lifecycle
    def build_app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_get("/v1/models", self.h_models)
        app.router.add_get("/props", self.h_props)
        app.router.add_get("/health", self.h_health)
        for p in PROXY_PATHS:
            app.router.add_post(p, self.h_proxy)
        app.on_startup.append(self._on_startup)
        app.on_cleanup.append(self._on_cleanup)
        return app

    async def _on_startup(self, app: web.Application) -> None:
        self.session = aiohttp.ClientSession(auto_decompress=True)
        await self.check_all()
        log.info("router ready; active upstream: %s", self.active_name())
        self._health_task = asyncio.create_task(self._health_loop())

    async def _on_cleanup(self, app: web.Application) -> None:
        if self._health_task:
            self._health_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._health_task
        if self.session:
            await self.session.close()


async def serve(cfg: RouterCfg) -> int:
    router = Router(cfg)
    runner = web.AppRunner(router.build_app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, cfg.host, cfg.port)
    try:
        await site.start()
    except OSError as e:
        log.error("cannot listen on %s:%s: %s", cfg.host, cfg.port, e)
        await runner.cleanup()
        return EXIT_IN_USE
    log.info("listening on http://%s:%s/v1 (upstreams: %s)", cfg.host, cfg.port,
             ", ".join(f"{u.name}={u.base_url}" for u in cfg.upstreams))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stop.set)
    try:
        await stop.wait()
    finally:
        await runner.cleanup()
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m secretary.llm_router",
                                 description="OpenAI-compatible LLM router with fallback")
    ap.add_argument("-c", "--config", default="config.toml", help="path to config.toml")
    args = ap.parse_args(argv)
    try:
        cfg = load_router_cfg(args.config)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        print(f"invalid router config: {e}", file=sys.stderr)
        return EXIT_CONFIG
    setup_file_logging(cfg.logs_dir / "router.log")
    try:
        return asyncio.run(serve(cfg))
    except KeyboardInterrupt:
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
