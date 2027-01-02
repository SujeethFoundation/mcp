"""GET on the MCP endpoint ends at once instead of holding an idle stream open.

In MCP, a client may open a GET stream for messages the server starts on its own. This server is stateless and never
sends any, so the SDK would hold an empty connection open until something times out. Power Platform also generates a
GET test for every MCP connector (GetInvokeMCP), and that test hung for the same reason.

The reply is a valid event stream that closes straight away, which MCP allows. HTTP 405 is allowed too, but the
connector test counts it as a failure. The retry value asks clients that reconnect to wait an hour, not a second.
"""
RETRY_MS = 3_600_000
BODY = f": this server sends no messages of its own\nretry: {RETRY_MS}\n\n".encode()


class McpGetMiddleware:
    """Answers GET on the MCP path. Every other request, including a GET the SDK would refuse, passes through."""

    def __init__(self, app, path="/mcp", enabled=True):
        self.app, self.path, self.enabled = app, path, enabled

    async def __call__(self, scope, receive, send):
        if (self.enabled and scope["type"] == "http" and scope["method"] == "GET"
                and scope["path"].rstrip("/") == self.path and self._accepts_stream(scope)):
            await send({"type": "http.response.start", "status": 200, "headers": [
                (b"content-type", b"text/event-stream"), (b"cache-control", b"no-cache, no-transform"),
                (b"content-length", str(len(BODY)).encode())]})
            await send({"type": "http.response.body", "body": BODY})
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _accepts_stream(scope):
        accept = b",".join(v for k, v in scope.get("headers", []) if k == b"accept")
        return b"text/event-stream" in accept
