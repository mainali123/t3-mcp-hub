#!/usr/bin/env python3
"""t3-mcp-hub: one local MCP server that fronts all your MCP servers.

Reads ~/.config/t3-mcp/servers.json (Claude-style {"mcpServers": {...}}), connects to every
server listed there (stdio, streamable HTTP or SSE), and serves all of their tools on
http://127.0.0.1:47900/mcp as "<server>__<tool>". Point every agent at that one URL.

Edits to servers.json are picked up automatically (no restart needed).
"""
import asyncio, contextlib, json, logging, os, re, signal, time
from contextlib import AsyncExitStack

import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agents as agent_cfg

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from mcp import ClientSession, types
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

CONFIG = os.path.expanduser(os.environ.get("T3_MCP_CONFIG", "~/.config/t3-mcp/servers.json"))
HOST = os.environ.get("T3_MCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("T3_MCP_PORT", "47900"))
SEP = "__"
log = logging.getLogger("t3-mcp-hub")


ABSORB = os.environ.get("T3_MCP_ABSORB", "move")  # move | copy | off


def save_config(servers):
    try:
        with open(CONFIG) as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    data["mcpServers"] = servers
    tmp = CONFIG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG)


def load_all():
    try:
        with open(CONFIG) as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    return dict(data.get("mcpServers", {}))


def load_config():
    try:
        with open(CONFIG) as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    servers = data.get("mcpServers", data)
    return {k: v for k, v in servers.items() if isinstance(v, dict) and v.get("enabled", True)}


def expand(value):
    """Allow ${VAR} references to environment variables (keeps secrets out of the file if wanted)."""
    if isinstance(value, str):
        return re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [expand(v) for v in value]
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    return value


def safe(name):
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


class Upstream:
    def __init__(self, name, spec, on_change):
        self.name, self.spec, self.on_change = name, spec, on_change
        self.session = None
        self.tools = []
        self.state, self.error, self.since = "starting", None, time.time()
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name=f"upstream:{name}")

    async def _open(self, stack):
        spec = expand(self.spec)
        if spec.get("url"):
            kind = spec.get("transport") or spec.get("type") or "http"
            headers = spec.get("headers") or {}
            if kind == "sse":
                read, write = await stack.enter_async_context(sse_client(spec["url"], headers=headers))
            else:
                read, write, _ = await stack.enter_async_context(streamablehttp_client(spec["url"], headers=headers))
        else:
            env = dict(os.environ)
            env.update(spec.get("env") or {})
            params = StdioServerParameters(command=spec["command"], args=spec.get("args") or [], env=env, cwd=spec.get("cwd"))
            errlog = open(os.path.join(os.path.dirname(CONFIG), "logs", f"{safe(self.name)}.log"), "a")
            stack.callback(errlog.close)
            read, write = await stack.enter_async_context(stdio_client(params, errlog=errlog))
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        return session

    async def _run(self):
        delay = 2
        while not self._stop.is_set():
            try:
                async with AsyncExitStack() as stack:
                    self.state = "connecting"
                    self.session = await asyncio.wait_for(self._open(stack), timeout=float(self.spec.get("startupTimeout", 120)))
                    await self.refresh_tools()
                    self.state, self.error, self.since, delay = "ready", None, time.time(), 2
                    log.info("%s: ready with %d tools", self.name, len(self.tools))
                    self.on_change()
                    await self._stop.wait()
            except asyncio.CancelledError:
                raise
            except BaseException as e:  # noqa: BLE001 - keep the hub alive whatever a server does
                msg = repr(e)
                if isinstance(e, BaseExceptionGroup):
                    msg = "; ".join(repr(x) for x in e.exceptions)
                self.state, self.error, self.since = "error", msg[:500], time.time()
                log.warning("%s: %s (retrying in %ss)", self.name, self.error, delay)
            self.session, self.tools = None, []
            self.on_change()
            if self._stop.is_set():
                break
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            delay = min(delay * 2, 300)
        self.state = "stopped"

    async def refresh_tools(self):
        tools, cursor = [], None
        while True:
            res = await self.session.list_tools(cursor) if cursor else await self.session.list_tools()
            tools.extend(res.tools)
            cursor = getattr(res, "nextCursor", None)
            if not cursor:
                break
        allow, deny = self.spec.get("includeTools"), set(self.spec.get("excludeTools") or [])
        self.tools = [t for t in tools if (not allow or t.name in allow) and t.name not in deny]

    async def stop(self):
        self._stop.set()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._task, timeout=10)
        if not self._task.done():
            self._task.cancel()


class Hub:
    def __init__(self):
        self.upstreams: dict[str, Upstream] = {}
        self.specs: dict[str, dict] = {}
        self.server = Server("t3-mcp-hub")
        self.sessions = set()
        self._register()

    # ---- tool routing ----
    def tool_map(self):
        out = {}
        for name, up in self.upstreams.items():
            for t in up.tools:
                out[f"{safe(name)}{SEP}{t.name}"[:128]] = (up, t)
        return out

    def _register(self):
        srv = self.server

        @srv.list_tools()
        async def list_tools():
            tools = [types.Tool(name="hub__status", description="List the MCP servers behind this hub and whether each is connected.",
                                inputSchema={"type": "object", "properties": {}})]
            for full, (up, t) in self.tool_map().items():
                tools.append(types.Tool(name=full, title=getattr(t, "title", None),
                                        description=f"[{up.name}] {t.description or ''}".strip(),
                                        inputSchema=t.inputSchema, annotations=t.annotations))
            return tools

        @srv.call_tool(validate_input=False)
        async def call_tool(name, arguments):
            if name == "hub__status":
                return [types.TextContent(type="text", text=json.dumps(self.status(), indent=2))]
            entry = self.tool_map().get(name)
            if not entry:
                return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=f"Unknown tool {name}. The server may be disconnected; call hub__status.")])
            up, tool = entry
            if up.session is None:
                return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=f"{up.name} is not connected ({up.state}: {up.error})")])
            timeout = float(up.spec.get("timeout", 600))
            res = await asyncio.wait_for(up.session.call_tool(tool.name, arguments or {}), timeout=timeout)
            return res

    def status(self):
        return {"config": CONFIG, "servers": {n: {"state": u.state, "tools": len(u.tools), "error": u.error,
                                                  "since": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(u.since))}
                                              for n, u in self.upstreams.items()}}

    def changed(self):
        # Tell connected agents the tool list changed so they re-fetch it.
        for s in list(self.sessions):
            asyncio.create_task(self._notify(s))

    async def _notify(self, session):
        try:
            await session.send_tool_list_changed()
        except Exception:
            self.sessions.discard(session)

    # ---- config reconcile ----
    async def reconcile(self):
        want = load_config()
        for name in list(self.upstreams):
            if name not in want or want[name] != self.specs.get(name):
                await self.upstreams.pop(name).stop()
                self.specs.pop(name, None)
                log.info("%s: stopped", name)
        for name, spec in want.items():
            if name not in self.upstreams:
                self.specs[name] = spec
                self.upstreams[name] = Upstream(name, spec, self.changed)
        self.changed()

    def absorb_once(self):
        servers = load_all()
        if agent_cfg.absorb(servers, mode=ABSORB, log=lambda m: log.info("absorb: %s", m)):
            save_config(servers)

    async def watch_agents(self):
        """When you add an MCP server in any agent, move it into the hub so all agents get it."""
        if ABSORB == "off":
            return
        seen = {}
        while True:
            paths = agent_cfg.watched_paths()
            now = {}
            for p in paths:
                try:
                    now[p] = os.stat(p).st_mtime
                except FileNotFoundError:
                    now[p] = None
            if now != seen:
                seen = now
                try:
                    await asyncio.to_thread(self.absorb_once)
                except Exception as e:
                    log.warning("absorb failed: %r", e)
                # our own edits change mtimes; re-read so they don't trigger another pass
                for p in paths:
                    try:
                        seen[p] = os.stat(p).st_mtime
                    except FileNotFoundError:
                        seen[p] = None
            await asyncio.sleep(3)

    async def watch(self):
        last = None
        while True:
            try:
                m = os.stat(CONFIG).st_mtime
            except FileNotFoundError:
                m = None
            if m != last:
                last = m
                await self.reconcile()
            await asyncio.sleep(2)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.makedirs(os.path.join(os.path.dirname(CONFIG), "logs"), exist_ok=True)
    hub = Hub()
    manager = StreamableHTTPSessionManager(app=hub.server, stateless=False)

    # Advertise tools/list_changed so agents re-fetch tools when servers come and go.
    orig_init = hub.server.create_initialization_options
    hub.server.create_initialization_options = lambda *a, **kw: orig_init(NotificationOptions(tools_changed=True))

    orig_list = hub.server.request_handlers[types.ListToolsRequest]
    async def list_and_track(req):
        with contextlib.suppress(Exception):
            hub.sessions.add(hub.server.request_context.session)
        return await orig_list(req)
    hub.server.request_handlers[types.ListToolsRequest] = list_and_track

    async def handle(scope, receive, send):
        await manager.handle_request(scope, receive, send)

    async def status(_req):
        return JSONResponse(hub.status())

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        watcher = asyncio.create_task(hub.watch())
        agent_watcher = asyncio.create_task(hub.watch_agents())
        async with manager.run():
            yield
        watcher.cancel(); agent_watcher.cancel()
        for up in list(hub.upstreams.values()):
            await up.stop()

    app = Starlette(routes=[Route("/status", status), Mount("/mcp", app=handle)], lifespan=lifespan)
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
