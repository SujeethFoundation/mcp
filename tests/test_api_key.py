"""API keys are optional: no key is served, a valid key is served and trusted, a wrong key is refused."""
import pytest
from starlette.testclient import TestClient

from api_key import ApiKeyMiddleware, parse_api_keys
from rate_limit import RateLimitMiddleware

KEY, OTHER = "k" * 32, "o" * 32


async def ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def status(keys, headers=None, path="/mcp"):
    return TestClient(ApiKeyMiddleware(ok_app, keys)).post(path, headers=headers or {}).status_code


@pytest.mark.parametrize("path", ["/mcp", "/api/tools/search_wiki"])
def test_no_key_valid_key_and_wrong_key(path):
    keys = {"review": KEY, "partner": OTHER}
    assert status(keys, path=path) == 200
    assert status(keys, {"x-api-key": KEY}, path) == 200
    assert status(keys, {"X-Api-Key": OTHER}, path) == 200
    assert status(keys, {"x-api-key": "wrong"}, path) == 401


def test_blank_key_counts_as_no_key():
    """A connector whose optional key was left blank still sends the header."""
    assert status({"review": KEY}, {"x-api-key": ""}) == 200


def test_header_is_ignored_when_no_keys_are_set():
    assert status({}, {"x-api-key": "anything"}) == 200


def test_parsing_skips_bad_entries_without_logging_them(capsys):
    assert parse_api_keys(f" review:{KEY} , partner:{OTHER},") == {"review": KEY, "partner": OTHER}
    assert parse_api_keys("") == {} and parse_api_keys(None) == {}
    assert parse_api_keys(f"short:abc123,{KEY},review:{KEY},review:{OTHER}") == {"review": KEY}
    err = capsys.readouterr().err
    assert "abc123" not in err and KEY not in err and OTHER not in err


def test_a_valid_key_is_trusted_and_a_wrong_one_is_not():
    limiter = RateLimitMiddleware(ok_app, 1, 0, trusted_per_ip=5, api_keys={"review": KEY})
    scope = lambda value: {"headers": [(b"x-api-key", value)] if value is not None else []}
    assert limiter.is_trusted(scope(KEY.encode()), "203.0.113.9")
    for value in (b"wrong", b"", None):
        assert not limiter.is_trusted(scope(value), "203.0.113.9")


def test_mcp_endpoint_lists_tools_with_and_without_a_key():
    import mcp_server
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    headers = {"accept": "application/json, text/event-stream", "host": "127.0.0.1:8000"}
    app = ApiKeyMiddleware(mcp_server.mcp.streamable_http_app(), {"review": KEY})
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        for extra, expected in (({}, 200), ({"x-api-key": KEY}, 200), ({"x-api-key": "wrong"}, 401)):
            reply = client.post("/mcp", json=body, headers={**headers, **extra})
            assert reply.status_code == expected, reply.text[:300]
            assert ("search_sujeeth_foundation" in reply.text) == (expected == 200)
