"""The REST wrapper maps HTTP requests onto MCP tool calls (rest_api.py)."""
import importlib

import pytest
from starlette.testclient import TestClient


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("MCP_ADMIN_TOOLS", "true")
    monkeypatch.delenv("MCP_REST_API", raising=False)
    import mcp_server
    return importlib.reload(mcp_server)


@pytest.fixture
def client(server):
    return TestClient(server.mcp.streamable_http_app())


def _fake_tool(server, monkeypatch, result):
    """Replace what FastMCP returns for a call, and record the arguments it was called with."""
    seen = []

    async def call_tool(name, arguments):
        seen.append((name, arguments))
        return result

    monkeypatch.setattr(server.mcp, "call_tool", call_tool)
    return seen


def test_list_tools_matches_the_mcp_tool_list(server, client):
    import asyncio
    body = client.get("/api/tools").json()
    mcp_names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {t["name"] for t in body["tools"]} == mcp_names
    search = next(t for t in body["tools"] if t["name"] == "search_sujeeth_foundation")
    assert search["read_only"] is True
    assert search["input_schema"]["required"] == ["query"]
    assert search["url"] == "/api/tools/search_sujeeth_foundation"


def test_get_without_query_describes_the_tool(client):
    body = client.get("/api/tools/search_wiki").json()
    assert body["name"] == "search_wiki" and "input_schema" in body


def test_unknown_tool_is_404(client):
    assert client.get("/api/tools/nope").status_code == 404
    assert client.post("/api/tools/nope", json={}).status_code == 404


def test_post_body_becomes_tool_arguments(server, client, monkeypatch):
    seen = _fake_tool(server, monkeypatch, {"status": "ok", "results": []})
    response = client.post("/api/tools/search_sujeeth_foundation",
                           json={"query": "week 3", "limit": 4, "more_queries": ["slides"]})
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "results": []}
    assert seen == [("search_sujeeth_foundation", {"query": "week 3", "limit": 4, "more_queries": ["slides"]})]


def test_get_query_string_is_typed_by_the_schema(server, client, monkeypatch):
    seen = _fake_tool(server, monkeypatch, {"ok": True})
    response = client.get("/api/tools/search_sujeeth_foundation",
                          params=[("query", "week 3"), ("limit", "4"), ("more_queries", "a"), ("more_queries", "b"),
                                  ("retrieval_context", '{"feeling": "nervous"}')])
    assert response.status_code == 200
    assert seen[0][1] == {"query": "week 3", "limit": 4, "more_queries": ["a", "b"],
                          "retrieval_context": {"feeling": "nervous"}}


def test_get_repeated_parameter_for_an_array_tool(server, client, monkeypatch):
    seen = _fake_tool(server, monkeypatch, {"ok": True})
    client.get("/api/tools/get_documents", params=[("urls", "https://sujeeth.org/a"), ("urls", "https://sujeeth.org/b"),
                                                   ("max_chars", "500")])
    assert seen[0][1] == {"urls": ["https://sujeeth.org/a", "https://sujeeth.org/b"], "max_chars": 500}


def test_bad_query_value_is_400(client):
    response = client.get("/api/tools/search_wiki", params={"query": "x", "limit": "many"})
    assert response.status_code == 400
    assert "limit" in response.json()["detail"]


def test_bad_json_body_is_400(client):
    assert client.post("/api/tools/search_wiki", content=b"{nope", headers={"content-type": "application/json"}).status_code == 400
    assert client.post("/api/tools/search_wiki", json=["query"]).status_code == 400


def test_schema_violation_is_422_and_names_the_field(client):
    missing = client.post("/api/tools/search_wiki", json={})
    assert missing.status_code == 422
    assert "query" in missing.json()["detail"][0]["message"]
    wrong_type = client.post("/api/tools/search_wiki", json={"query": "x", "limit": "five"})
    assert wrong_type.status_code == 422
    assert wrong_type.json()["detail"][0]["path"] == "limit"


def test_tool_that_returns_an_error_dict_is_still_200(client):
    # The tool's own answer for an empty query; an MCP client receives the same text.
    response = client.post("/api/tools/search_wiki", json={"query": "   "})
    assert response.status_code == 200
    assert response.json() == {"error": "Please provide a query."}


def test_tool_that_raises_is_500(server, client, monkeypatch):
    async def boom(name, arguments):
        raise RuntimeError("backend down")

    monkeypatch.setattr(server.mcp, "call_tool", boom)
    response = client.post("/api/tools/search_wiki", json={"query": "x"})
    assert response.status_code == 500
    assert response.json()["detail"] == "backend down"


def test_result_shapes_are_normalised():
    from mcp.types import CallToolResult, TextContent
    from rest_api import result_payload
    assert result_payload({"a": 1}) == ({"a": 1}, False)
    assert result_payload(([TextContent(type="text", text='{"a": 1}')], {"a": 2})) == ({"a": 2}, False)
    assert result_payload(CallToolResult(content=[], structuredContent={"a": 3})) == ({"a": 3}, False)
    assert result_payload([TextContent(type="text", text='{"a": 4}')]) == ({"a": 4}, False)
    assert result_payload([TextContent(type="text", text="plain")]) == ({"text": "plain"}, False)
    assert result_payload(CallToolResult(content=[TextContent(type="text", text="bad")], isError=True)) == ({"text": "bad"}, True)


def test_real_tool_result_round_trips_through_call_tool(client):
    """No fake: the in_thread wrapper's return value (a CallToolResult or dict, by REPLY_FORMAT) comes out as JSON."""
    response = client.post("/api/tools/search_sujeeth_foundation", json={"query": ""})
    assert response.status_code == 200
    assert response.json() == {"error": "Please provide a query."}


def test_get_on_a_tool_that_is_not_read_only_is_405(server, client, monkeypatch):
    tools = {t.name: t for t in __import__("asyncio").run(server.mcp.list_tools())}
    tools["search_wiki"].annotations.readOnlyHint = False

    async def list_tools():
        return list(tools.values())

    monkeypatch.setattr(server.mcp, "list_tools", list_tools)
    response = client.get("/api/tools/search_wiki", params={"query": "x"})
    assert response.status_code == 405 and response.headers["allow"] == "POST"


def test_openapi_document_covers_every_tool(server, client):
    import asyncio
    doc = client.get("/api/openapi.json").json()
    assert doc["openapi"].startswith("3.1")
    for tool in asyncio.run(server.mcp.list_tools()):
        operations = doc["paths"][f"/api/tools/{tool.name}"]
        assert operations["post"]["requestBody"]["content"]["application/json"]["schema"] == tool.inputSchema
        assert "get" in operations  # every tool here is read-only
    get = doc["paths"]["/api/tools/search_sujeeth_foundation"]["get"]
    assert {p["name"] for p in get["parameters"]} == {"query", "limit", "more_queries", "retrieval_context"}


def test_responses_are_not_cached(client):
    assert client.get("/api/tools").headers["cache-control"] == "no-store"


def test_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("MCP_REST_API", "false")
    import mcp_server
    server = importlib.reload(mcp_server)
    assert TestClient(server.mcp.streamable_http_app()).get("/api/tools").status_code == 404


def test_custom_prefix(monkeypatch):
    monkeypatch.setenv("MCP_REST_PREFIX", "/v1")
    import mcp_server
    server = importlib.reload(mcp_server)
    client = TestClient(server.mcp.streamable_http_app())
    assert client.get("/v1/tools").status_code == 200
    assert client.get("/api/tools").status_code == 404
    assert client.get("/v1/tools").json()["tools"][0]["url"].startswith("/v1/tools/")


def test_rate_limiter_covers_the_rest_routes(server):
    from rate_limit import RateLimitMiddleware
    app = RateLimitMiddleware(server.mcp.streamable_http_app(), 2, 0, trusted=None, trusted_per_ip=0,
                              trusted_key="", key_header="x-mcp-client-key", trusted_agents=None)
    client = TestClient(app)
    codes = [client.get("/api/tools").status_code for _ in range(4)]
    assert codes[:2] == [200, 200] and 429 in codes[2:]
