"""GET /mcp is answered at once. Before, it held an empty stream open and Power Platform's GetInvokeMCP test hung."""
from starlette.testclient import TestClient

from mcp_get import McpGetMiddleware

STREAM = {"accept": "application/json, text/event-stream"}


async def inner(scope, receive, send):
    await send({"type": "http.response.start", "status": 299, "headers": []})
    await send({"type": "http.response.body", "body": b"inner"})


def test_a_get_without_a_protocol_version_gets_a_json_object():
    reply = TestClient(McpGetMiddleware(inner)).get("/mcp", headers=STREAM)
    assert reply.status_code == 200 and reply.headers["content-type"] == "application/json"
    assert reply.json()["result"]["status"] == "ok"


def test_an_mcp_client_is_told_there_is_no_stream():
    reply = TestClient(McpGetMiddleware(inner)).get("/mcp", headers={**STREAM, "mcp-protocol-version": "2025-06-18"})
    assert reply.status_code == 405 and reply.headers["allow"] == "POST"


def test_everything_else_passes_through():
    client = TestClient(McpGetMiddleware(inner))
    assert client.post("/mcp", headers=STREAM).status_code == 299
    assert client.delete("/mcp", headers=STREAM).status_code == 299
    assert client.get("/healthz").status_code == 299
    assert TestClient(McpGetMiddleware(inner, enabled=False)).get("/mcp", headers=STREAM).status_code == 299


def test_post_replies_in_json():
    """Power Platform checks the reply against a JSON object, so a text stream fails its InvokeMCP test."""
    import mcp_server
    assert mcp_server.mcp.settings.json_response is True
