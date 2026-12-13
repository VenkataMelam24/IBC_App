"""
ASGI entry point: the Django app plus the Claude connector.

/mcp and the OAuth endpoints (/authorize, /token, /register, /revoke, /.well-known/oauth-*)
go to the MCP app (connector/server.py); everything else goes to Django. Run with
`gunicorn config.asgi:application -k uvicorn_worker.UvicornWorker` (or uvicorn locally).
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

django_app = get_asgi_application()

from connector.server import build_mcp_app  # noqa: E402  (needs Django set up first)

mcp_app = build_mcp_app()

MCP_PATHS = {"/mcp", "/authorize", "/token", "/register", "/revoke"}
MCP_PREFIXES = ("/.well-known/oauth-",)


async def application(scope, receive, send):
    if scope["type"] == "lifespan":
        # Starts the MCP session manager; Django itself needs no lifespan events.
        await mcp_app(scope, receive, send)
        return
    path = scope.get("path", "")
    if scope["type"] == "http" and path == "/mcp/":
        # Clients use the URL exactly as configured; serve /mcp/ like /mcp.
        scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        path = "/mcp"
    if path in MCP_PATHS or path.startswith(MCP_PREFIXES):
        await mcp_app(scope, receive, send)
        return
    await django_app(scope, receive, send)
