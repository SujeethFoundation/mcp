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



def test_openapi_document_covers_every_tool(server, client):
    import asyncio
    doc = client.get("/api/openapi.json").json()
    assert doc["swagger"] == "2.0" and "openapi" not in doc
    for tool in asyncio.run(server.mcp.list_tools()):
        operations = doc["paths"][f"/api/tools/{tool.name}"]
        from rest_api import to_swagger_20
        (body,) = operations["post"]["parameters"]
        raw = to_swagger_20(tool.inputSchema)
        assert body["in"] == "body" and body["schema"]["type"] == "object"
        assert set(body["schema"]["properties"]) == set(raw["properties"])  # same arguments; the document adds summaries and key docs
        assert body["schema"].get("required") == raw.get("required")
        assert set(operations) == {"post"}  # the per-tool describe GET works but is not documented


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


# ---- OpenAPI: servers, tags, response schemas (Power Platform / Copilot import) ----

def _refs(node):
    if isinstance(node, dict):
        if "$ref" in node:
            yield node["$ref"]
        for value in node.values():
            yield from _refs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _refs(value)


def test_openapi_has_host(client):
    doc = client.get("/api/openapi.json").json()
    assert (doc["host"], doc["basePath"], doc["schemes"]) == ("mcp.sujeeth.org", "/", ["https"])
    assert "servers" not in doc


def test_openapi_servers_follows_public_url(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://example.test/")
    import mcp_server
    server = importlib.reload(mcp_server)
    doc = TestClient(server.mcp.streamable_http_app()).get("/api/openapi.json").json()
    assert (doc["host"], doc["basePath"], doc["schemes"]) == ("example.test", "/", ["https"])


def test_openapi_tags(client):
    doc = client.get("/api/openapi.json").json()
    tags = {t["name"]: t["description"] for t in doc["tags"]}
    assert tags["Search"] == "Career Compass search operations"
    assert tags["Documents"] == "Document retrieval operations"
    for name in ("search_sujeeth_foundation", "search_website", "search_wiki"):
        assert doc["paths"][f"/api/tools/{name}"]["post"]["tags"] == ["Search"]
    assert doc["paths"]["/api/tools/get_documents"]["post"]["tags"] == ["Documents"]
    # Admin tools (MCP_ADMIN_TOOLS is on in these tests) are still documented, under the generic tag.
    assert doc["paths"]["/api/tools/check_services"]["post"]["tags"] == ["Tools"]
    assert {t for ops in doc["paths"].values() for op in ops.values() for t in op["tags"]} <= set(tags)


def test_openapi_responses_use_concrete_schemas(client):
    doc = client.get("/api/openapi.json").json()
    ok = lambda name: doc["paths"][f"/api/tools/{name}"]["post"]["responses"]["200"]["schema"]
    for name in ("search_sujeeth_foundation", "search_website", "search_wiki"):
        assert ok(name) == {"$ref": "#/definitions/SearchResponse"}
    assert ok("get_documents") == {"$ref": "#/definitions/DocumentsResponse"}
    result = doc["definitions"]["SearchResult"]
    assert {"title", "url", "snippet", "source"} <= set(result["properties"])
    assert doc["definitions"]["SearchResponse"]["properties"]["results"]["items"] == {"$ref": "#/definitions/SearchResult"}


def test_every_ref_resolves(client):
    doc = client.get("/api/openapi.json").json()
    for ref in set(_refs(doc)):
        assert ref.startswith("#/definitions/")
        assert ref.rsplit("/", 1)[1] in doc["definitions"], ref


def test_response_schemas_accept_what_the_tools_return(client):
    """A response shaped like the real ones (see assemble_results and get_documents) validates against the documented schema."""
    from jsonschema import Draft202012Validator
    from rest_api import SCHEMAS as schemas, omit_nulls  # the JSON Schema source; the served document rewrites nulls as `nullable`

    def check(name, sample):
        wrapper = {"$ref": f"#/components/schemas/{name}", "components": {"schemas": schemas}}
        errors = list(Draft202012Validator({**wrapper}).iter_errors(omit_nulls(sample)))
        assert not errors, [e.message for e in errors]

    check("SearchResponse", {
        "query": "week 3", "queries": ["week 3"], "status": "completed", "count": 1,
        "ontology": {"status": "ok", "matched_concepts": ["week-3"], "feelings_route": {"status": "resolved", "intent": None, "frameworks": [{"framework_id": "f1", "intent_match": True, "ranking_score": 0.8}]}, "domains": ["sujeeth.org"], "message": None},
        "results": [{"title": "Week 3", "url": "https://sujeeth.org/w3", "snippet": "Resume...", "source": "website",
                     "slot": "pinned", "rank": 1, "quick_link": True}],
        "service_errors": [{"service": "wikisearch", "error": "Service request timed out."}], "contract": {"version": 1, "slots": {"pinned": 1}},
    })
    check("SearchResponse", {"status": "out_of_scope", "out_of_scope": True, "message": "Not about the Foundation.", "count": 0, "results": []})
    check("SearchResponse", {"error": "Please provide a query."})
    check("DocumentsResponse", {"count": 2, "documents": [
        {"url": "https://sujeeth.org/a", "status": "ok", "title": "A", "text": "...", "truncated": False},
        {"url": "https://x.test", "status": "error", "error": "That document was not found."}]})
    check("DocumentsResponse", {"error": "Provide at least one url from a search result."})
    with pytest.raises(AssertionError):
        check("SearchResponse", {"results": [{"title": "no url or snippet"}]})


def test_openapi_is_a_valid_openapi_document(client):
    validator = pytest.importorskip("openapi_spec_validator")
    validator.validate(client.get("/api/openapi.json").json())


def test_openapi_documents_only_the_post_actions(client):
    doc = client.get("/api/openapi.json").json()
    assert "/api/tools" not in doc["paths"]
    assert {"/api/tools/search_sujeeth_foundation", "/api/tools/search_website", "/api/tools/search_wiki", "/api/tools/get_documents"} <= set(doc["paths"])
    for path, operations in doc["paths"].items():
        assert set(operations) == {"post"}, path
    assert "ToolList" not in doc["definitions"] and "ToolDescriptor" not in doc["definitions"]
    assert "Catalog" not in {t["name"] for t in doc["tags"]}


def test_openapi_contact(client):
    assert client.get("/api/openapi.json").json()["info"]["contact"] == {
        "name": "The Sujeeth Foundation", "email": "hello@sujeeth.org", "url": "https://www.sujeeth.org"}


def test_calls_are_post_only(server, client, monkeypatch):
    seen = _fake_tool(server, monkeypatch, {"ok": True})
    response = client.get("/api/tools/search_wiki", params={"query": "x"})
    assert response.status_code == 405 and response.headers["allow"] == "POST"
    assert seen == []  # nothing was called


def test_no_test_connection_capability_without_a_list_operation(client):
    # x-ms-capabilities.testConnection must name a GET operation; the list route is not documented, so there is none.
    assert "x-ms-capabilities" not in client.get("/api/openapi.json").json()



def test_document_has_no_null_types_or_anyof(client):
    """Swagger 2.0 has no null type and no anyOf: optional values are `x-nullable`."""
    text = client.get("/api/openapi.json").text
    assert '"null"' not in text and "anyOf" not in text and "oneOf" not in text
    doc = client.get("/api/openapi.json").json()
    (body,) = doc["paths"]["/api/tools/search_sujeeth_foundation"]["post"]["parameters"]
    limit = body["schema"]["properties"]["limit"]
    assert limit["type"] == "integer" and limit["x-nullable"] is True


def test_to_swagger_20():
    from rest_api import to_swagger_20
    assert to_swagger_20({"type": ["string", "null"]}) == {"type": "string", "x-nullable": True}
    assert to_swagger_20({"anyOf": [{"type": "integer"}, {"type": "null"}], "default": None}) == {"type": "integer", "format": "int32", "x-nullable": True}
    assert to_swagger_20({"anyOf": [{"type": "integer"}, {"type": "string"}, {"type": "null"}]}) == {"x-nullable": True}
    assert to_swagger_20({"type": "string"}) == {"type": "string"}


def test_connector_title_and_description_meet_microsoft_rules(client):
    info = client.get("/api/openapi.json").json()["info"]
    assert info["title"] == "Career Compass"
    assert len(info["title"]) <= 30
    for word in ("api", "connector", "power apps", "copilot studio", "power automate"):
        assert word not in info["title"].lower() and word not in info["description"].lower()
    assert 30 <= len(info["description"]) <= 500


# ---- Microsoft certification 5000.2: summaries, exact schemas, no empty schemas ----

@pytest.fixture
def public_doc(monkeypatch):
    """The document as production serves it: public tools only."""
    monkeypatch.delenv("MCP_ADMIN_TOOLS", raising=False)
    import mcp_server
    server = importlib.reload(mcp_server)
    return TestClient(server.mcp.streamable_http_app()).get("/api/openapi.json").json()


def _schema_nodes(node, where):
    """Every schema in a document, with where it is: a schema has a type, a $ref, properties or items."""
    if isinstance(node, dict):
        if {"type", "$ref", "properties", "items"} & set(node) and "in" not in node and "operationId" not in node:
            yield where, node
        for key, value in node.items():
            if key in ("properties", "definitions"):
                for name, sub in value.items():
                    yield from _schema_nodes(sub, f"{where}/{key}/{name}")
            elif key in ("schema", "items", "parameters", "responses", "paths", "post"):
                yield from _schema_nodes(value, f"{where}/{key}")
            elif isinstance(value, dict) and key not in ("x-ms-capabilities",):
                yield from _schema_nodes(value, f"{where}/{key}")
    elif isinstance(node, list):
        for i, item in enumerate(node):
            yield from _schema_nodes(item, f"{where}[{i}]")


def test_summaries_are_short_and_alphanumeric(public_doc):
    import re
    summaries = [(path, op["summary"]) for path, ops in public_doc["paths"].items() for op in ops.values()]
    for definition in public_doc["definitions"].values():
        pass
    for path, ops in public_doc["paths"].items():
        for op in ops.values():
            for param in op["parameters"]:
                for name, prop in param["schema"]["properties"].items():
                    assert "x-ms-summary" in prop, (path, name)
                    summaries.append((f"{path}#{name}", prop["x-ms-summary"]))
                    for sub in prop.get("properties", {}).values():
                        summaries.append((f"{path}#{name}.*", sub["x-ms-summary"]))
    assert summaries
    for where, text in summaries:
        assert len(text) <= 80 and re.fullmatch(r"[A-Za-z0-9() ]+", text), (where, text)


def test_no_empty_schemas_anywhere(public_doc):
    problems = []
    for where, node in _schema_nodes(public_doc, ""):
        if "$ref" in node:
            continue
        kind = node.get("type")
        if kind is None:
            problems.append((where, "no type"))
        elif kind == "object" and not node.get("properties"):
            problems.append((where, "object without properties"))
        elif kind == "array" and not node.get("items"):
            problems.append((where, "array without items"))
    assert not problems, problems


def test_every_operation_has_exact_response_schemas(public_doc):
    for path, ops in public_doc["paths"].items():
        for op in ops.values():
            assert set(op["responses"]) == {"200", "400", "404", "422", "500"}
            for code, response in op["responses"].items():
                assert "$ref" in response["schema"], (path, code)
            assert op["responses"]["422"]["schema"] == {"$ref": "#/definitions/ValidationError"}


def test_validation_error_schema_matches_the_real_422(client, public_doc):
    body = client.post("/api/tools/search_wiki", json={}).json()
    problem = public_doc["definitions"]["ValidationProblem"]["properties"]
    assert isinstance(body["detail"], list) and set(body["detail"][0]) == set(problem)
    assert public_doc["definitions"]["ValidationError"]["properties"]["detail"]["type"] == "array"
    assert public_doc["definitions"]["Error"]["properties"]["detail"]["type"] == "string"
    not_found = client.get("/api/tools/nope")
    assert isinstance(client.post("/api/tools/nope", json={}).json()["detail"], str)


def test_retrieval_context_documents_the_keys_the_server_reads(public_doc):
    (body,) = public_doc["paths"]["/api/tools/search_sujeeth_foundation"]["post"]["parameters"]
    context = body["schema"]["properties"]["retrieval_context"]
    assert set(context["properties"]) == {"feeling", "career_context", "source"}
    assert context["required"] == ["feeling", "career_context"] and context["x-nullable"] is True


def test_connector_metadata_is_directly_under_paths(client):
    doc = client.get("/api/openapi.json").json()
    keys = list(doc)
    assert keys[keys.index("paths") + 1] == "x-ms-connector-metadata"
    metadata = {m["propertyName"]: m["propertyValue"] for m in doc["x-ms-connector-metadata"]}
    assert metadata["Website"] == "https://www.sujeeth.org"
    assert metadata["Privacy policy"] == "https://www.sujeeth.org/legal/Privacy-Policy/"
    assert len(metadata["Categories"].split(";")) <= 2


def test_every_field_has_a_description(public_doc):
    """Microsoft's checklist: nothing in the connector is missing a summary, description or visibility."""
    missing = []

    def walk(node, where):
        for name, prop in node.get("properties", {}).items():
            if "$ref" in prop:
                continue
            if not prop.get("description"):
                missing.append(f"{where}.{name}")
            walk(prop, f"{where}.{name}")

    for path, ops in public_doc["paths"].items():
        op = ops["post"]
        assert op["summary"] and op["description"] and op["x-ms-visibility"] in {"important", "advanced"}, path
        schema = op["parameters"][0]["schema"]
        walk(schema, path)
        for name, prop in schema["properties"].items():
            assert (prop.get("x-ms-visibility") == "advanced") == (name not in schema["required"]), (path, name)
    for name, schema in public_doc["definitions"].items():
        walk(schema, name)
    assert not missing, missing


def test_input_descriptions_name_real_arguments(public_doc):
    import rest_api
    for tool, name in rest_api.INPUT_DESCRIPTIONS:
        schema = public_doc["paths"][f"/api/tools/{tool}"]["post"]["parameters"][0]["schema"]
        assert name in schema["properties"], (tool, name)


def test_every_number_has_a_format(public_doc):
    """Power Platform's connector test fails an integer that has no format."""
    found = []

    def walk(node, where):
        if isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, f"{where}[{i}]")
        elif isinstance(node, dict):
            if node.get("type") in ("integer", "number"):
                found.append((where, node["type"], node.get("format")))
            for key, value in node.items():
                walk(value, f"{where}.{key}")

    walk(public_doc["paths"], "paths")
    walk(public_doc["definitions"], "definitions")
    assert found
    expected = {"integer": "int32", "number": "float"}
    assert all(fmt == expected[kind] for _, kind, fmt in found), found


def test_nulls_are_left_out_of_a_result(server, client, monkeypatch):
    _fake_tool(server, monkeypatch, {
        "status": "completed", "count": 0, "out_of_scope": False, "suggested_question": None, "results": [],
        "ontology": {"message": None, "feelings_route": {"intent": None, "frameworks": [{"framework_id": "f", "guardrail": None}]}}})
    body = client.post("/api/tools/search_sujeeth_foundation", json={"query": "x"}).json()
    assert body == {"status": "completed", "count": 0, "out_of_scope": False, "results": [],
                    "ontology": {"feelings_route": {"frameworks": [{"framework_id": "f"}]}}}


def test_no_response_field_is_nullable(public_doc):
    import json
    assert "x-nullable" not in json.dumps(public_doc["definitions"])
