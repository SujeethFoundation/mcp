"""A REST wrapper over the MCP tools.

Every tool registered on the FastMCP server is also reachable as a plain HTTP resource, so a caller that does not
speak MCP (a script, a no-code platform, a browser) can use it. Nothing here knows about a particular tool: the
routes, the request schemas and the OpenAPI document are all built from whatever `mcp.list_tools()` returns, so a
tool added later (or an admin tool turned on with MCP_ADMIN_TOOLS) appears with no change to this file.

    GET  /api/tools                 list the tools: name, title, description, annotations, input schema
    GET  /api/tools/{name}          describe one tool
    POST /api/tools/{name}          call a tool; the JSON body is the tool's arguments
    GET  /api/tools/{name}?k=v      call a tool whose readOnlyHint is true; query parameters are the arguments
    GET  /api/openapi.json          OpenAPI 3.1 document describing the routes above

Calls go through `FastMCP.call_tool`, the same path an MCP `tools/call` request takes, so tool threading, retries,
caches and result shaping are shared. The rate limiter wraps the whole ASGI app, so these routes count against the
same per-address and global limits as /mcp.

Status codes:  200 result | 400 body is not a JSON object / bad query value | 404 unknown tool |
               405 GET on a tool that is not read-only | 422 arguments fail the tool's input schema |
               500 the tool raised.  A tool that returns {"error": ...} (for example an empty query) is still 200: that
               is the tool's answer, and it is the same text an MCP client receives.
"""
from __future__ import annotations

import json
import sys
from typing import Any

from jsonschema import Draft202012Validator
from mcp.types import CallToolResult, TextContent
from starlette.requests import Request
from starlette.responses import JSONResponse

DEFAULT_PREFIX = "/api"
DEFAULT_SERVER_URL = "https://mcp.sujeeth.org"
NO_STORE = {"Cache-Control": "no-store"}


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _problem(status: int, title: str, detail: Any = None, headers: dict[str, str] | None = None) -> JSONResponse:
    body: dict[str, Any] = {"error": title}
    if detail is not None:
        body["detail"] = detail
    return JSONResponse(body, status_code=status, headers={**NO_STORE, **(headers or {})})


# ------------------------------------------------------------
# Tool descriptors
# ------------------------------------------------------------

def describe_tool(tool: Any, prefix: str = DEFAULT_PREFIX) -> dict[str, Any]:
    """The public description of one tool, as returned by GET /api/tools."""
    annotations = tool.annotations.model_dump(by_alias=True, exclude_none=True) if tool.annotations else {}
    return {
        "name": tool.name,
        "title": annotations.get("title") or getattr(tool, "title", None) or tool.name,
        "description": tool.description or "",
        "annotations": annotations,
        "read_only": bool(annotations.get("readOnlyHint")),
        "input_schema": tool.inputSchema,
        "url": f"{prefix}/tools/{tool.name}",
    }


# ------------------------------------------------------------
# Query-string arguments (GET)
# ------------------------------------------------------------

def _types(schema: dict[str, Any]) -> list[str]:
    """The JSON types a property accepts, looking through anyOf (Optional[...] becomes anyOf with null)."""
    found: list[str] = []
    if "type" in schema:
        found += schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    for option in schema.get("anyOf", []) + schema.get("oneOf", []):
        found += _types(option)
    return found


def _item_schema(schema: dict[str, Any]) -> dict[str, Any]:
    if "items" in schema:
        return schema["items"]
    for option in schema.get("anyOf", []) + schema.get("oneOf", []):
        if "items" in option:
            return option["items"]
    return {}


def _scalar(text: str, types: list[str], name: str) -> Any:
    """Convert one query-string value to the type its schema asks for."""
    if "string" in types or not types:
        return text
    if "integer" in types:
        try:
            return int(text)
        except ValueError:
            pass
    if "number" in types:
        try:
            return float(text)
        except ValueError:
            pass
    if "boolean" in types:
        if text.lower() in ("true", "1", "yes"):
            return True
        if text.lower() in ("false", "0", "no"):
            return False
    if "null" in types and text.lower() in ("", "null"):
        return None
    raise ValueError(f"query parameter {name!r} must be {' or '.join(t for t in types if t != 'null')}, got {text!r}")


def arguments_from_query(request: Request, schema: dict[str, Any]) -> dict[str, Any]:
    """Build tool arguments from the query string, using the tool's input schema to pick each value's type.

    Strings, numbers and booleans are written as is (?query=week+3&limit=5). An array is a repeated parameter
    (?urls=a&urls=b). An object is a JSON-encoded value (?retrieval_context={"feeling":"nervous"}).
    A parameter the schema does not list is passed through as a string, so the schema check reports it.
    """
    properties = schema.get("properties", {})
    arguments: dict[str, Any] = {}
    for name in dict.fromkeys(request.query_params.keys()):
        values = request.query_params.getlist(name)
        prop = properties.get(name)
        if prop is None:
            arguments[name] = values[-1]
            continue
        types = _types(prop)
        if "array" in types:
            item_types = _types(_item_schema(prop))
            arguments[name] = [_scalar(v, item_types, name) for v in values]
        elif "object" in types:
            try:
                arguments[name] = json.loads(values[-1])
            except json.JSONDecodeError as exc:
                raise ValueError(f"query parameter {name!r} must be JSON: {exc.msg}") from exc
        else:
            arguments[name] = _scalar(values[-1], types, name)
    return arguments


# ------------------------------------------------------------
# Results
# ------------------------------------------------------------

def result_payload(result: Any) -> tuple[Any, bool]:
    """Reduce whatever FastMCP returns to (JSON value, tool_reported_error).

    FastMCP returns a dict for a tool with structured output, a (content, structured) tuple for some tools, a
    CallToolResult when a tool builds one itself (the in_thread wrapper does in REPLY_FORMAT=structured), or a list
    of content blocks. The structured copy is preferred; otherwise text blocks are parsed as JSON when they are JSON,
    and returned as text when they are not.
    """
    is_error = False
    if isinstance(result, tuple) and len(result) == 2:
        content, structured = result
        return (structured if structured is not None else result_payload(content)[0]), False
    if isinstance(result, CallToolResult):
        is_error = bool(result.isError)
        if result.structuredContent is not None:
            return result.structuredContent, is_error
        result = list(result.content)
    if isinstance(result, dict):
        return result, is_error
    texts = [block.text for block in result if isinstance(block, TextContent)]
    if len(texts) == 1:
        try:
            return json.loads(texts[0]), is_error
        except json.JSONDecodeError:
            return {"text": texts[0]}, is_error
    return {"content": [block.model_dump(mode="json", exclude_none=True) for block in result]}, is_error


# ------------------------------------------------------------
# OpenAPI components: tags and response schemas
# ------------------------------------------------------------
# Tags and response schemas are described per tool name. A tool not listed here (an admin tool, or one added later) is
# still documented: it gets the generic "Tools" tag and a plain object response. Objects stay open
# (additionalProperties) because the server may add fields; only fields that are always there are required.

TAGS = [
    {"name": "Search", "description": "Career Compass search operations"},
    {"name": "Documents", "description": "Document retrieval operations"},
    {"name": "Tools", "description": "Other tools registered on the server (diagnostic and ontology tools when MCP_ADMIN_TOOLS is on)"},
    {"name": "Catalog", "description": "Describe the tools and this API"},
]

TOOL_DOCS = {
    "search_sujeeth_foundation": ("Search", "SearchResponse"),
    "search_website": ("Search", "SearchResponse"),
    "search_wiki": ("Search", "SearchResponse"),
    "get_documents": ("Documents", "DocumentsResponse"),
}

_STR = {"type": "string"}
_NULLABLE_STR = {"type": ["string", "null"]}

SCHEMAS = {
    "Error": {
        "type": "object", "required": ["error"],
        "properties": {"error": {**_STR, "description": "What went wrong"}, "detail": {"description": "Where, when the error is about the request"}},
    },
    "SearchResult": {
        "type": "object",
        "description": "One result. Every result is an excerpt; call get_documents with its url to read more of the page.",
        "required": ["title", "url", "snippet", "source"],
        "properties": {
            "title": _STR,
            "url": {**_STR, "description": "Pass this exactly as returned to get_documents"},
            "snippet": {**_STR, "description": "An excerpt that can stop mid-sentence"},
            "source": {**_STR, "description": "wiki, website, or quick_link"},
            "domain": {**_NULLABLE_STR, "description": "Host of the page"},
            "slot": {"type": "string", "enum": ["pinned", "feelings", "spotlight", "wiki", "web"],
                     "description": "Which seat of the results contract this result fills (search_sujeeth_foundation)"},
            "rank": {"type": "integer", "description": "Position in the response, from 1"},
            "best_bet": {"type": "boolean"},
            "spotlight": {"type": "boolean"},
            "quick_link": {"type": "boolean", "description": "True for a curated link from the ontology"},
        },
        "additionalProperties": True,
    },
    "Ontology": {
        "type": "object",
        "description": "How the question was resolved against the Foundation's ontology",
        "properties": {
            "status": _NULLABLE_STR,
            "ontology_version": _NULLABLE_STR,
            "matched_concepts": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
            "domains": {"type": "array", "items": _STR, "description": "Approved websites searched for this question"},
            "message": _NULLABLE_STR,
            "feelings_route": {"type": "object", "additionalProperties": True},
        },
        "additionalProperties": True,
    },
    "SearchResponse": {
        "type": "object",
        "description": "Search results. A question that is not about the Foundation returns status out_of_scope, a message, and no results.",
        "properties": {
            "query": _STR,
            "queries": {"type": "array", "items": _STR},
            "status": {"type": "string", "description": "completed, partial (a service failed, results are what remained), out_of_scope, or another reason no search ran"},
            "out_of_scope": {"type": "boolean"},
            "message": {**_STR, "description": "Reply to the visitor as written when status is out_of_scope"},
            "needs_clarification": {"type": "boolean", "description": "Ask the visitor one question before answering"},
            "ontology": {"$ref": "#/components/schemas/Ontology"},
            "count": {"type": "integer", "description": "Number of results returned"},
            "results": {"type": "array", "items": {"$ref": "#/components/schemas/SearchResult"}},
            "service_errors": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
            "error": {**_STR, "description": "Present instead of results when the tool could not answer"},
        },
        "additionalProperties": True,
    },
    "Document": {
        "type": "object",
        "required": ["url", "status"],
        "properties": {
            "url": _STR,
            "status": {"type": "string", "enum": ["ok", "error"]},
            "title": _STR,
            "source": _STR,
            "domain": _STR,
            "text": {**_STR, "description": "Page text, cut to max_chars"},
            "total_chars": {"type": "integer"},
            "truncated": {"type": "boolean", "description": "True when text was cut"},
            "excerpt_only": {"type": "boolean", "description": "True for third-party sites, which return a short excerpt only"},
            "note": _STR,
            "error": {**_STR, "description": "Why the page could not be read, when status is error"},
        },
        "additionalProperties": True,
    },
    "DocumentsResponse": {
        "type": "object",
        "properties": {
            "count": {"type": "integer"},
            "documents": {"type": "array", "items": {"$ref": "#/components/schemas/Document"}},
            "not_read": {"type": "array", "items": _STR, "description": "urls beyond the per-call limit"},
            "note": _STR,
            "error": {**_STR, "description": "Present instead of documents when no url was given"},
        },
        "additionalProperties": True,
    },
    "ToolDescriptor": {
        "type": "object", "required": ["name", "input_schema", "url"],
        "properties": {
            "name": _STR, "title": _STR, "description": _STR,
            "annotations": {"type": "object", "additionalProperties": True},
            "read_only": {"type": "boolean"},
            "input_schema": {"type": "object", "additionalProperties": True, "description": "JSON Schema of the tool's arguments"},
            "url": _STR,
        },
    },
    "ToolList": {
        "type": "object", "required": ["tools"],
        "properties": {"tools": {"type": "array", "items": {"$ref": "#/components/schemas/ToolDescriptor"}}},
    },
}


# ------------------------------------------------------------
# OpenAPI
# ------------------------------------------------------------

def openapi_document(tools: list[Any], title: str, version: str, prefix: str = DEFAULT_PREFIX,
                     server_url: str = DEFAULT_SERVER_URL) -> dict[str, Any]:
    """An OpenAPI 3.1 description of the REST routes: one POST (and for read-only tools one GET) per tool, each with a
    tag and a response schema. `server_url` is the public address the routes are served from."""
    def ref(name: str) -> dict[str, Any]:
        return {"$ref": f"#/components/schemas/{name}"}

    def json_response(description: str, schema: dict[str, Any]) -> dict[str, Any]:
        return {"description": description, "content": {"application/json": {"schema": schema}}}

    errors = {
        "404": json_response("Unknown tool", ref("Error")),
        "422": json_response("Arguments do not match the tool's input schema", ref("Error")),
        "500": json_response("The tool raised an error", ref("Error")),
    }
    paths: dict[str, Any] = {
        f"{prefix}/tools": {"get": {"operationId": "listTools", "summary": "List the tools", "tags": ["Catalog"],
                                    "responses": {"200": json_response("Tool descriptors", ref("ToolList"))}}},
    }
    for tool in tools:
        info = describe_tool(tool, prefix)
        schema = tool.inputSchema or {"type": "object"}
        tag, response_schema = TOOL_DOCS.get(tool.name, ("Tools", None))
        ok = {"200": json_response("The tool's result", ref(response_schema) if response_schema else {"type": "object"})}
        operations: dict[str, Any] = {
            "post": {
                "operationId": f"call_{tool.name}",
                "summary": info["title"],
                "description": info["description"],
                "tags": [tag],
                "requestBody": {"required": bool(schema.get("required")), "content": {"application/json": {"schema": schema}}},
                "responses": {**ok, "400": json_response("Body is not a JSON object", ref("Error")), **errors},
            },
        }
        if info["read_only"]:
            query_params = []
            for name, prop in schema.get("properties", {}).items():
                query_params.append({
                    "name": name, "in": "query", "required": name in schema.get("required", []),
                    "schema": prop, "style": "form", "explode": True,
                })
            operations["get"] = {
                "operationId": f"get_{tool.name}",
                "summary": info["title"],
                "description": info["description"] + "\n\nArrays are repeated parameters; objects are JSON-encoded.",
                "tags": [tag],
                "parameters": query_params,
                "responses": {**ok, "400": json_response("A query value has the wrong type", ref("Error")), **errors},
            }
        paths[f"{prefix}/tools/{tool.name}"] = operations
    used = {t for ops in paths.values() for op in ops.values() for t in op["tags"]}
    return {
        "openapi": "3.1.0",
        "info": {"title": f"{title} (REST)", "version": version,
                 "description": "REST wrapper over the MCP tools. Same tools, same results as the /mcp endpoint."},
        "servers": [{"url": server_url.rstrip("/")}],
        "tags": [t for t in TAGS if t["name"] in used],
        "paths": paths,
        "components": {"schemas": SCHEMAS},
    }


# ------------------------------------------------------------
# Routes
# ------------------------------------------------------------

def register_rest_api(mcp: Any, prefix: str = DEFAULT_PREFIX, version: str = "1.0.0",
                      server_url: str = DEFAULT_SERVER_URL) -> None:
    """Add the REST routes to a FastMCP server. Call after every tool is registered, or not: tools are looked up per request."""
    prefix = "/" + prefix.strip("/")

    async def find_tool(name: str) -> Any | None:
        for tool in await mcp.list_tools():
            if tool.name == name:
                return tool
        return None

    @mcp.custom_route(f"{prefix}/tools", methods=["GET"])
    async def list_tools(request: Request):
        tools = await mcp.list_tools()
        return JSONResponse({"tools": [describe_tool(t, prefix) for t in tools]}, headers=NO_STORE)

    @mcp.custom_route(f"{prefix}/openapi.json", methods=["GET"])
    async def openapi(request: Request):
        return JSONResponse(openapi_document(await mcp.list_tools(), mcp.name, version, prefix, server_url), headers=NO_STORE)

    @mcp.custom_route(prefix + "/tools/{name}", methods=["GET", "POST"])
    async def tool_resource(request: Request):
        name = request.path_params["name"]
        tool = await find_tool(name)
        if tool is None:
            return _problem(404, "unknown tool", name)
        info = describe_tool(tool, prefix)
        schema = tool.inputSchema or {"type": "object"}

        if request.method == "GET":
            if not request.query_params:
                return JSONResponse(info, headers=NO_STORE)  # a bare GET describes the tool
            if not info["read_only"]:
                return _problem(405, "this tool is not read-only, so it is called with POST", name, headers={"Allow": "POST"})
            try:
                arguments = arguments_from_query(request, schema)
            except ValueError as exc:
                return _problem(400, "bad query parameter", str(exc))
        else:
            raw = await request.body()
            if not raw.strip():
                arguments = {}
            else:
                try:
                    arguments = json.loads(raw)
                except json.JSONDecodeError as exc:
                    return _problem(400, "body is not valid JSON", exc.msg)
                if not isinstance(arguments, dict):
                    return _problem(400, "body must be a JSON object of the tool's arguments")

        problems = sorted(Draft202012Validator(schema).iter_errors(arguments), key=lambda e: list(e.path))
        if problems:
            return _problem(422, "arguments do not match the tool's input schema",
                            [{"path": "/".join(str(p) for p in e.path) or "(body)", "message": e.message} for e in problems])

        try:
            result = await mcp.call_tool(name, arguments)
        except Exception as exc:  # the tool raised; ToolError carries the message FastMCP would send to an MCP client
            _log(f"rest_tool_failed tool={name} error={type(exc).__name__}: {exc}")
            return _problem(500, "tool failed", str(exc))
        payload, is_error = result_payload(result)
        return JSONResponse(payload, status_code=500 if is_error else 200, headers=NO_STORE)
