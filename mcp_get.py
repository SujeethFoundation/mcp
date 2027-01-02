"""GET on the MCP endpoint is answered at once instead of holding an idle stream open.

In MCP, a client may open a GET stream for messages the server starts on its own. This server is stateless and never
sends any, so the SDK would hold an empty connection open until something times out.

  An MCP client, which sends Mcp-Protocol-Version, gets HTTP 405: the protocol's way to say there is no such stream.
  Any other GET gets a short JSON note. Power Platform generates a GET test for every MCP connector (GetInvokeMCP); it
  sends no version, expects a JSON object and counts 405 as a failure. A person who opens the URL sees the note too.
"""
import json

NOTE = json.dumps({"jsonrpc": "2.0", "result": {
    "status": "ok", "message": "This is an MCP server. Send MCP requests with POST. It sends no messages of its own."}}).encode()
REFUSED = b'{"error":"This MCP server offers no GET stream. Use POST."}'


class McpGetMiddleware:
    """Answers GET on the MCP path. Every other request passes through."""

    def __init__(self, app, path="/mcp", enabled=True):
        self.app, self.path, self.enabled = app, path, enabled

    async def __call__(self, scope, receive, send):
        if not (self.enabled and scope["type"] == "http" and scope["method"] == "GET"
                and scope["path"].rstrip("/") == self.path):
            await self.app(scope, receive, send)
            return
        is_client = any(name == b"mcp-protocol-version" for name, _ in scope.get("headers", []))
        status, body = (405, REFUSED) if is_client else (200, NOTE)
        headers = [(b"content-type", b"application/json"), (b"cache-control", b"no-store"),
                   (b"content-length", str(len(body)).encode())]
        if status == 405:
            headers.append((b"allow", b"POST"))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})
