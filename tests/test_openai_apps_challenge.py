"""The OpenAI Apps domain-verification route returns the token as plain text."""
import asyncio

import mcp_server


def test_challenge_route_serves_token_as_plain_text():
    resp = asyncio.run(mcp_server.openai_apps_challenge(None))
    assert resp.status_code == 200
    assert resp.body == mcp_server.OPENAI_APPS_CHALLENGE.encode()
    assert resp.media_type.startswith("text/plain")
