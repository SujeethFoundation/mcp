"""GET /mcp returns at once. Before, it held an empty stream open and Power Platform's GetInvokeMCP test hung."""
import pytest
from starlette.testclient import TestClient

from mcp_get import RETRY_MS, McpGetMiddleware


async def inner(scope, receive, send):
    await send({"type": "http.response.start", "status": 299, "headers": []})
    await send({"type": "http.response.body", "body": b"inner"})


@pytest.mark.parametrize("accept", ["text/event-stream", "application/json, text/event-stream"])
def test_get_is_an_event_stream_that_ends(accept):
    reply = TestClient(McpGetMiddleware(inner)).get("/mcp", headers={"accept": accept})
    assert reply.status_code == 200
    assert reply.headers["content-type"].startswith("text/event-stream")
    assert f"retry: {RETRY_MS}" in reply.text and "data:" not in reply.text


def test_everything_else_passes_through():
    client = TestClient(McpGetMiddleware(inner))
    stream = {"accept": "text/event-stream"}
    assert client.post("/mcp", headers=stream).status_code == 299
    assert client.delete("/mcp", headers=stream).status_code == 299
    assert client.get("/healthz", headers=stream).status_code == 299
    assert client.get("/mcp", headers={"accept": "application/json"}).status_code == 299
    assert TestClient(McpGetMiddleware(inner, enabled=False)).get("/mcp", headers=stream).status_code == 299
