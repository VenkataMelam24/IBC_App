"""
ASGI entry point: the Django app plus the MCP server (connector/server.py).

/mcp and the OAuth endpoints (/authorize, /token, /register, /revoke, /.well-known/oauth-*)
go to the MCP app; everything else goes to Django. Runs under uvicorn locally and on Vercel
(which reads ASGI_APPLICATION).

The MCP session manager needs a running task group. Servers that send ASGI lifespan events
start it at startup; serverless runtimes may not send them, so it is also started on the first
MCP request, once per event loop.
"""

import asyncio
import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

django_app = get_asgi_application()

from connector import server as mcp_server  # noqa: E402  (needs Django set up first)

MCP_PATHS = {"/mcp", "/authorize", "/token", "/register", "/revoke"}
MCP_PREFIXES = ("/.well-known/oauth-",)

_mcp = {"loop": None, "app": None, "ready": None, "task": None}


async def _mcp_app():
    """The MCP Starlette app with its session manager running on the current event loop."""
    loop = asyncio.get_running_loop()
    if _mcp["loop"] is not loop:
        # First request on this loop: build the app (a session manager can run only once).
        mcp_server.mcp._session_manager = None
        app = mcp_server.build_mcp_app()
        ready = asyncio.Event()

        async def keep_running():
            async with mcp_server.mcp.session_manager.run():
                ready.set()
                await asyncio.Event().wait()  # until the process ends

        _mcp.update(loop=loop, app=app, ready=ready, task=loop.create_task(keep_running()))
    await _mcp["ready"].wait()
    return _mcp["app"]


async def _lifespan(receive, send):
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            await _mcp_app()
            await send({"type": "lifespan.startup.complete"})
        elif message["type"] == "lifespan.shutdown":
            await send({"type": "lifespan.shutdown.complete"})
            return


async def application(scope, receive, send):
    if scope["type"] == "lifespan":
        await _lifespan(receive, send)
        return
    path = scope.get("path", "")
    if scope["type"] == "http" and path == "/mcp/":
        # Clients use the URL exactly as configured; serve /mcp/ like /mcp.
        scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        path = "/mcp"
    if path in MCP_PATHS or path.startswith(MCP_PREFIXES):
        app = await _mcp_app()
        await app(scope, receive, send)
        return
    await django_app(scope, receive, send)
