"""API keys for the MCP endpoint and the REST API.

The server is public: a request with no key is served. A caller that does send a key, in the x-api-key header, must
send a valid one; a wrong key gets HTTP 401. This gives clients that need key authentication (a Power Platform
connector, for example) a real key to use, without locking out the assistants that connect with none.

MCP_API_KEYS holds the keys as comma-separated name:key pairs, so one can be revoked without changing the others:
    MCP_API_KEYS=microsoft-review:LONG_RANDOM_VALUE,partner:ANOTHER_LONG_RANDOM_VALUE
Empty turns the check off, and the header is then ignored. A valid key also puts the caller in the trusted
rate-limit bucket (see rate_limit.py), because connector traffic for many people arrives from a few addresses.
"""
from __future__ import annotations

import hmac
import sys

MIN_KEY_LENGTH = 24


def parse_api_keys(text):
    """name:key pairs to {name: key}. A bad entry is logged by position, never with its value, and skipped."""
    keys = {}
    for position, item in enumerate(str(text or "").split(","), 1):
        if not item.strip():
            continue
        name, _, key = item.strip().partition(":")
        name, key = name.strip(), key.strip()
        if not name or len(key) < MIN_KEY_LENGTH or name in keys:
            print(f"api_key: ignoring entry {position}: it needs a unique name and a key of at least "
                  f"{MIN_KEY_LENGTH} characters", file=sys.stderr, flush=True)
            continue
        keys[name] = key
    return keys


def sent_key(scope, header):
    """The key in the request, or b"" when there is none. A blank header counts as none."""
    for name, value in scope.get("headers", []):
        if name == header:
            return value.strip()
    return b""


def is_valid(sent, keys):
    """Compares against every key, so the time taken does not show which one was close."""
    matches = [hmac.compare_digest(sent, key.encode("utf-8")) for key in keys.values()]
    return bool(sent) and any(matches)


class ApiKeyMiddleware:
    """Answers HTTP 401 when a request carries a key that is not valid. A request without a key passes through."""

    def __init__(self, app, keys, header="x-api-key"):
        self.app = app
        self.keys = dict(keys or {})
        self.header = header.lower().encode("latin-1")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self.keys:
            sent = sent_key(scope, self.header)
            if sent and not is_valid(sent, self.keys):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]})
                await send({"type": "http.response.body",
                            "body": b'{"error":"The API key is not valid. Correct it, or send no key for public access."}'})
                return
        await self.app(scope, receive, send)
