"""A REST wrapper over the MCP tools.

Every tool registered on the FastMCP server is also reachable as a plain HTTP resource, so a caller that does not
speak MCP (a script, a no-code platform, a browser) can use it. Nothing here knows about a particular tool: the
routes, the request schemas and the OpenAPI document are all built from whatever `mcp.list_tools()` returns, so a
tool added later (or an admin tool turned on with MCP_ADMIN_TOOLS) appears with no change to this file.

    GET  /api/tools                 list the tools: name, title, description, annotations, input schema
    GET  /api/tools/{name}          describe one tool (a query string is refused: calls are POST only)
    POST /api/tools/{name}          call a tool; the JSON body is the tool's arguments
    GET  /api/openapi.json          Swagger 2.0 (OpenAPI 2.0) document describing the routes above, for Power Platform

Calls go through `FastMCP.call_tool`, the same path an MCP `tools/call` request takes, so tool threading, retries,
caches and result shaping are shared. The rate limiter wraps the whole ASGI app, so these routes count against the
same per-address and global limits as /mcp.

Status codes:  200 result | 400 body is not a JSON object | 404 unknown tool |
               405 GET with a query string | 422 arguments fail the tool's input schema |
               500 the tool raised.  A tool that returns {"error": ...} (for example an empty query) is still 200: that
               is the tool's answer, and it is the same text an MCP client receives.
"""
from __future__ import annotations

import copy
import json
import sys
from typing import Any
from urllib.parse import urlparse

from jsonschema import Draft202012Validator
from mcp.types import CallToolResult, TextContent
from starlette.requests import Request
from starlette.responses import JSONResponse

DEFAULT_PREFIX = "/api"
DEFAULT_SERVER_URL = "https://mcp.sujeeth.org"
# Microsoft's connector rules: the title is at most 30 characters and cannot contain "API" or "Connector"; the description
# is 30 to 500 characters and cannot name a Power Platform product. The title is the service name only.
CONNECTOR_TITLE = "Career Compass"
CONNECTOR_DESCRIPTION = ("Search the Sujeeth Foundation's website and wiki for career guidance and Career Circles mentorship "
                         "information, and read the full text of the pages found.")
CONNECTOR_METADATA = [  # Microsoft requires these three; Categories is at most two from its published list, joined by ";"
    {"propertyName": "Website", "propertyValue": "https://www.sujeeth.org"},
    {"propertyName": "Privacy policy", "propertyValue": "https://www.sujeeth.org/legal/Privacy-Policy/"},
    {"propertyName": "Categories", "propertyValue": "Productivity"},
]
CONTACT = {"name": "The Sujeeth Foundation", "email": "hello@sujeeth.org", "url": "https://www.sujeeth.org"}  # matches the published plugin metadata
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


def omit_nulls(value: Any) -> Any:
    """The value without object fields that are null, at any depth. An absent field and a null one mean the same here, and
    Power Platform's connector test fails a null where the Swagger declares a string. List items are kept."""
    if isinstance(value, dict):
        return {key: omit_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [omit_nulls(item) for item in value]
    return value


# ------------------------------------------------------------
# Swagger components: tags and response schemas
# ------------------------------------------------------------
# Tags and response schemas are described per tool name. A tool not listed here (an admin tool, or one added later) is
# still documented: it gets the generic "Tools" tag and a plain object response. Objects stay open
# (additionalProperties) because the server may add fields; only fields that are always there are required.

TAGS = [
    {"name": "Search", "description": "Career Compass search operations"},
    {"name": "Documents", "description": "Document retrieval operations"},
    {"name": "Tools", "description": "Other tools registered on the server (diagnostic and ontology tools when MCP_ADMIN_TOOLS is on)"},
]

# The tool's own input schema types retrieval_context as a free-form map, but the server reads only these keys
# (clean_retrieval_context in mcp_server.py). The documented schema names them so no property is empty.
INPUT_OVERRIDES = {
    ("search_sujeeth_foundation", "retrieval_context"): {
        "type": "object",
        "description": "The feeling and career topic active in the conversation so far; the server decides whether it still applies",
        "required": ["feeling", "career_context"],
        "properties": {
            "feeling": {"type": "string", "x-ms-summary": "Feeling",
                        "description": "An ontology feeling id, up to 80 characters"},
            "career_context": {"type": "string", "x-ms-summary": "Career Context",
                               "description": "The career topic the feeling is about, up to 160 characters"},
            "source": {"type": "string", "x-ms-summary": "Source", "enum": ["previous_turn", "summary"],
                       "description": "Where the context came from; anything else is treated as the conversation"},
        },
    },
}

# What each argument does, for the connector's input fields. The limits are the ones mcp_server.py clamps to.
INPUT_DESCRIPTIONS = {
    ("search_sujeeth_foundation", "query"): "The question or topic to search for, in plain language",
    ("search_sujeeth_foundation", "limit"): "How many results to return, from 1 to 20. The server default applies when it is blank",
    ("search_sujeeth_foundation", "more_queries"): "Other wordings of the same question to search along with it",
    ("search_website", "query"): "The question or topic to search for, in plain language",
    ("search_website", "limit"): "How many website results to request, from 1 to 5",
    ("search_wiki", "query"): "The question or topic to search for, in plain language",
    ("search_wiki", "limit"): "How many wiki results to request, from 1 to 10",
    ("get_documents", "urls"): "Page addresses exactly as a search returned them. Addresses over the limit for one call are listed in not_read",
    ("get_documents", "max_chars"): "The most characters of text to return for each page, from 500 to 20000",
}

# x-ms-visibility: "important" is shown first, "advanced" is tucked away. Anything not listed has normal visibility.
VISIBILITY = {
    "search_sujeeth_foundation": "important", "get_documents": "important",
    "search_website": "advanced", "search_wiki": "advanced",
}

TOOL_DOCS = {
    "search_sujeeth_foundation": ("Search", "SearchResponse"),
    "search_website": ("Search", "SearchResponse"),
    "search_wiki": ("Search", "SearchResponse"),
    "get_documents": ("Documents", "DocumentsResponse"),
}

_STR = {"type": "string"}

SCHEMAS = {
    "Error": {
        "type": "object", "required": ["error"],
        "properties": {"error": {**_STR, "description": "What went wrong"},
                       "detail": {**_STR, "description": "What the error is about, such as the tool name or the parse failure"}},
    },
    "ValidationProblem": {
        "type": "object", "required": ["path", "message"],
        "properties": {"path": {**_STR, "description": "The argument that failed, or (body) for the whole body"},
                       "message": {**_STR, "description": "Why it failed"}},
    },
    "ValidationError": {
        "type": "object", "required": ["error", "detail"],
        "properties": {"error": {**_STR, "description": "What went wrong"},
                       "detail": {"type": "array", "items": {"$ref": "#/components/schemas/ValidationProblem"},
                                  "description": "One entry per argument that does not match the tool's input schema"}},
    },
    "SearchResult": {
        "type": "object",
        "description": "One result. Every result is an excerpt; call get_documents with its url to read more of the page.",
        "required": ["title", "url", "snippet", "source"],
        "properties": {
            "title": {**_STR, "description": "Title of the page"},
            "url": {**_STR, "description": "Pass this exactly as returned to get_documents"},
            "snippet": {**_STR, "description": "An excerpt that can stop mid-sentence"},
            "source": {**_STR, "description": "wiki, website, or quick_link"},
            "domain": {**_STR, "description": "Host of the page"},
            "slot": {"type": "string", "enum": ["pinned", "feelings", "spotlight", "wiki", "web"],
                     "description": "Which seat of the results contract this result fills (search_sujeeth_foundation)"},
            "rank": {"type": "integer", "description": "Position in the response, from 1"},
            "best_bet": {"type": "boolean", "description": "True for a page curated as the best answer to the topic"},
            "spotlight": {"type": "boolean", "description": "True for the story of one volunteer"},
            "quick_link": {"type": "boolean", "description": "True for a curated link from the ontology"},
        },
        "additionalProperties": True,
    },
    "Framework": {
        "type": "object",
        "description": "A feelings framework the question maps to",
        "properties": {
            "framework_id": {**_STR, "description": "Id of the framework in the ontology"},
            "framework_name": {**_STR, "description": "Name of the framework"},
            "intent_match": {"type": "boolean", "description": "True when the framework fits the intent of the question"},
            # ranking_score is returned but not declared: it can be 1.81 or 2, and the connector test fails one or the other.
            "guardrail": {**_STR, "description": "When to foreground this framework in a reply"},
        },
        "additionalProperties": True,
    },
    "FeelingsRoute": {
        "type": "object",
        "description": "How feelings in the question were routed to frameworks",
        "properties": {
            "status": {**_STR, "description": "resolved or unavailable"},
            "intent": {**_STR, "description": "The intent found in the question"},
            "degraded": {"type": "boolean", "description": "True when the feelings service could not be reached"},
            "message": {**_STR, "description": "Why feelings guidance is unavailable, when it is"},
            "frameworks": {"type": "array", "items": {"$ref": "#/components/schemas/Framework"},
                           "description": "Frameworks that fit the question, best first"},
        },
        "additionalProperties": True,
    },
    "Ontology": {
        "type": "object",
        "description": "How the question was resolved against the Foundation's ontology",
        "properties": {
            "status": {**_STR, "description": "resolved, no_match or unavailable"},
            "ontology_version": {**_STR, "description": "Version of the ontology used"},
            "matched_concepts": {"type": "array", "items": _STR, "description": "Ids of the career topics the question matched"},
            "domains": {"type": "array", "items": _STR, "description": "Approved websites searched for this question"},
            "message": {**_STR, "description": "A note about how the question was resolved"},
            "feelings_route": {"$ref": "#/components/schemas/FeelingsRoute"},
        },
        "additionalProperties": True,
    },
    "ServiceError": {
        "type": "object",
        "description": "A service that failed while the search ran; the results are what the others returned",
        "properties": {"service": {**_STR, "description": "ontology, websearch or wikisearch"}, 
                       "error": {**_STR, "description": "What the service reported"}},
        "additionalProperties": True,
    },
    "SearchResponse": {
        "type": "object",
        "description": "Search results. A question that is not about the Foundation returns status out_of_scope, a message, and no results.",
        "properties": {
            "query": {**_STR, "description": "The question as searched"},
            "queries": {"type": "array", "items": _STR, "description": "Every wording that was searched"},
            "status": {"type": "string", "description": "completed, partial (a service failed, results are what remained), out_of_scope, or another reason no search ran"},
            "out_of_scope": {"type": "boolean", "description": "True when the question is not about careers or the Foundation"},
            "message": {**_STR, "description": "Reply to the visitor as written when status is out_of_scope"},
            "needs_clarification": {"type": "boolean", "description": "Ask the visitor one question before answering"},
            "suggested_question": {**_STR, "description": "The question to ask when needs_clarification is true"},
            "service_degraded": {"type": "boolean", "description": "True when a search service failed, so results may be incomplete"},
            "agent_instructions": {**_STR, "description": "Guidance for an assistant on citing and presenting the results"},
            "ontology": {"$ref": "#/components/schemas/Ontology"},
            "count": {"type": "integer", "description": "Number of results returned"},
            "results": {"type": "array", "items": {"$ref": "#/components/schemas/SearchResult"}, "description": "The pages found, best first"},
            "service_errors": {"type": "array", "items": {"$ref": "#/components/schemas/ServiceError"},
                               "description": "Services that failed during the search; empty when none did"},
            "error": {**_STR, "description": "Present instead of results when the tool could not answer"},
        },
        "additionalProperties": True,
    },
    "Document": {
        "type": "object",
        "required": ["url", "status"],
        "properties": {
            "url": {**_STR, "description": "The address that was requested"},
            "status": {"type": "string", "enum": ["ok", "error"], "description": "ok when the page was read, error when it was not"},
            "title": {**_STR, "description": "Title of the page"},
            "source": {**_STR, "description": "Where the page came from, such as wiki or website"},
            "domain": {**_STR, "description": "Host of the page"},
            "text": {**_STR, "description": "Page text, cut to max_chars"},
            "total_chars": {"type": "integer", "description": "Length of the whole page text in characters"},
            "truncated": {"type": "boolean", "description": "True when text was cut"},
            "excerpt_only": {"type": "boolean", "description": "True for third-party sites, which return a short excerpt only"},
            "note": {**_STR, "description": "Extra information about how the page was read"},
            "error": {**_STR, "description": "Why the page could not be read, when status is error"},
        },
        "additionalProperties": True,
    },
    "DocumentsResponse": {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "description": "Number of pages in documents"},
            "documents": {"type": "array", "items": {"$ref": "#/components/schemas/Document"}, "description": "One entry per page requested"},
            "not_read": {"type": "array", "items": _STR, "description": "urls beyond the per-call limit"},
            "note": {**_STR, "description": "Says when some addresses were not read"},
            "agent_instructions": {**_STR, "description": "Guidance for an assistant on citing and presenting the pages"},
            "error": {**_STR, "description": "Present instead of documents when no url was given"},
        },
        "additionalProperties": True,
    },
}


# ------------------------------------------------------------
# OpenAPI
# ------------------------------------------------------------

# The connector test in Power Platform compares formats too: an integer without one fails with
# 'type mismatch, Expected: "integer undefined", Actual: "integer int32"'.
NUMBER_FORMATS = {"integer": "int32", "number": "float"}


def to_swagger_20(node: Any) -> Any:
    """A copy of a JSON Schema fragment rewritten for Swagger 2.0 (OpenAPI 2.0).

    Swagger 2.0 has no `null` type and no anyOf/oneOf. JSON Schema (and so the tool input schemas FastMCP generates)
    writes an optional value as {"anyOf": [{"type": "integer"}, {"type": "null"}]} or {"type": ["string", "null"]};
    Swagger 2.0 as Power Platform reads it writes {"type": "integer", "x-nullable": true}. A value that allows several
    non-null types cannot be written at all, so it is left untyped.
    """
    if isinstance(node, list):
        return [to_swagger_20(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {key: to_swagger_20(value) for key, value in node.items()}
    kind = out.get("type")
    if isinstance(kind, list):
        rest = [k for k in kind if k != "null"]
        if len(rest) != len(kind):
            out["x-nullable"] = True
        if len(rest) == 1:
            out["type"] = rest[0]
        else:
            del out["type"]
    for key in ("anyOf", "oneOf"):
        options = out.pop(key, None)
        if isinstance(options, list):
            rest = [o for o in options if o != {"type": "null"}]
            if len(rest) != len(options):
                out["x-nullable"] = True
            if len(rest) == 1:
                out.update({k: v for k, v in rest[0].items() if k not in out})
    if out.get("type") in NUMBER_FORMATS:
        out.setdefault("format", NUMBER_FORMATS[out["type"]])
    if "default" in out and out["default"] is None:
        del out["default"]  # "default": null is not a value of the non-null type; omitted means not sent
    return out


def _definitions_refs(node: Any) -> Any:
    """Point $ref at Swagger 2.0's #/definitions/ instead of OpenAPI 3's #/components/schemas/."""
    return json.loads(json.dumps(node).replace("#/components/schemas/", "#/definitions/"))


def swagger_document(tools: list[Any], title: str, version: str, prefix: str = DEFAULT_PREFIX,
                     server_url: str = DEFAULT_SERVER_URL) -> dict[str, Any]:
    """A Swagger 2.0 (OpenAPI 2.0) description of the REST routes, the format Power Platform custom connectors import:
    one POST per tool, each with a tag and a response schema. GET /api/tools and GET /api/tools/{name} work but are left out
    to keep the connector small (and with no list operation there is no test-connection capability). Calls are POST only: arrays and objects serialize awkwardly as query
    parameters, and connector tooling (Power Platform, Copilot Studio) prefers POST actions. `server_url` is the public
    address the routes are served from; it becomes host, basePath and schemes."""
    def ref(name: str) -> dict[str, Any]:
        return {"$ref": f"#/definitions/{name}"}

    def response(description: str, schema: dict[str, Any]) -> dict[str, Any]:
        return {"description": description, "schema": schema}

    errors = {
        "404": response("Unknown tool", ref("Error")),
        "422": response("Arguments do not match the tool's input schema", ref("ValidationError")),
        "500": response("The tool raised an error", ref("Error")),
    }
    paths: dict[str, Any] = {}
    for tool in tools:
        info = describe_tool(tool, prefix)
        schema = to_swagger_20(tool.inputSchema or {"type": "object"})
        schema.pop("title", None)  # the generated "search_wikiArguments" has an underscore; summaries are alphanumeric
        for name, prop in schema.get("properties", {}).items():
            if "title" in prop:
                prop["x-ms-summary"] = prop.pop("title")
            description = INPUT_DESCRIPTIONS.get((tool.name, name))
            if description:
                prop["description"] = description
            if tool.name in TOOL_DOCS and name not in schema.get("required", []):
                prop["x-ms-visibility"] = "advanced"
            override = INPUT_OVERRIDES.get((tool.name, name))
            if override:
                schema["properties"][name] = {**override, "x-ms-summary": prop.get("x-ms-summary", name),
                                              **{k: prop[k] for k in ("x-nullable", "x-ms-visibility") if k in prop}}
        tag, response_schema = TOOL_DOCS.get(tool.name, ("Tools", None))
        ok = {"200": response("The tool's result", ref(response_schema) if response_schema else {"type": "object"})}
        paths[f"{prefix}/tools/{tool.name}"] = {
            "post": {
                "operationId": f"call_{tool.name}",
                "summary": info["title"],
                "description": info["description"],
                **({"x-ms-visibility": VISIBILITY[tool.name]} if tool.name in VISIBILITY else {}),
                "tags": [tag],
                "parameters": [{"name": "body", "in": "body", "required": bool(schema.get("required")), "schema": schema}],
                "responses": {**ok, "400": response("Body is not a JSON object", ref("Error")), **errors},
            },
        }
    used = {t for ops in paths.values() for op in ops.values() for t in op["tags"]}
    parsed = urlparse(server_url)
    return {
        "swagger": "2.0",
        "info": {"title": CONNECTOR_TITLE, "version": version, "description": CONNECTOR_DESCRIPTION,
                 "contact": CONTACT},
        "host": parsed.netloc,
        "basePath": parsed.path.rstrip("/") or "/",
        "schemes": [parsed.scheme or "https"],
        "consumes": ["application/json"],
        "produces": ["application/json"],
        "tags": [t for t in TAGS if t["name"] in used],
        "paths": paths,
        "x-ms-connector-metadata": CONNECTOR_METADATA,  # must sit directly under paths
        "definitions": to_swagger_20(_definitions_refs(SCHEMAS)),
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
        return JSONResponse(swagger_document(await mcp.list_tools(), mcp.name, version, prefix, server_url), headers=NO_STORE)

    @mcp.custom_route(prefix + "/tools/{name}", methods=["GET", "POST"])
    async def tool_resource(request: Request):
        name = request.path_params["name"]
        tool = await find_tool(name)
        if tool is None:
            return _problem(404, "unknown tool", name)
        info = describe_tool(tool, prefix)
        schema = tool.inputSchema or {"type": "object"}

        if request.method == "GET":
            if request.query_params:  # calls are POST only; a query string is not read as arguments
                return _problem(405, "tools are called with POST and a JSON body", name, headers={"Allow": "POST"})
            return JSONResponse(info, headers=NO_STORE)  # a bare GET describes the tool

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
        return JSONResponse(omit_nulls(payload), status_code=500 if is_error else 200, headers=NO_STORE)
