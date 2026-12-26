"""MCP server at /mcp, so an assistant can ask "which team spent the most yesterday?".

Streamable HTTP, one bearer token, and a database role that cannot write or read API keys.
"""
import hmac
from urllib.parse import urlparse

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.routing import Route

from ..common import settings
from ..common.errors import ApiError, render
from .platform_tools import PERIODS, TOOLS

server = MCPServer("Tomato AI Platform", instructions="Read-only usage, cost and health data for Tomato's LLM gateway. "
                   f"Money is in Indian rupees. A period is one of {PERIODS}")
for tool in TOOLS:
    server.tool()(tool)

_host = urlparse(settings.PUBLIC_URL).netloc or "localhost"
_app = server.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                  transport_security=TransportSecuritySettings(allowed_hosts=[_host, _host.split(":")[0], "localhost:*", "127.0.0.1:*"]))


class TokenGuard:
    """Nothing reaches the MCP app without the token."""

    async def __call__(self, scope, receive, send):
        sent = dict(scope["headers"]).get(b"authorization", b"")
        if not settings.MCP_TOKEN or not hmac.compare_digest(sent, f"Bearer {settings.MCP_TOKEN}".encode()):
            r = render(ApiError(401, "invalid_token", "Send the MCP token as 'Authorization: Bearer <token>'."), {"WWW-Authenticate": "Bearer"})
            return await r(scope, receive, send)
        return await _app(scope, receive, send)


route = Route("/mcp", endpoint=TokenGuard())
