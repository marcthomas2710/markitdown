import asyncio
import subprocess
import sys

import httpx2 as httpx
import pytest

from markitdown_mcp.__main__ import (
    BearerAuthMiddleware,
    create_starlette_app,
    is_loopback_host,
    load_auth_token,
    mcp,
)

BASE_URL = "http://127.0.0.1:3001"
TOKEN = "correct-horse-battery-staple"
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
HEADERS = {"accept": "application/json, text/event-stream"}


def _post(app, headers):
    async def exercise():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=BASE_URL
            ) as client:
                return await client.post(
                    "/mcp", json=INITIALIZE, headers={**HEADERS, **headers}
                )

    return asyncio.run(asyncio.wait_for(exercise(), timeout=15))


def test_no_token_configured_leaves_server_open():
    assert _post(create_starlette_app(mcp), {}).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"authorization": "Bearer wrong-token-value-xx"},
        {"authorization": TOKEN},
        {"authorization": f"Basic {TOKEN}"},
        {"authorization": "Bearer "},
    ],
)
def test_rejects_missing_or_wrong_credentials(headers):
    response = _post(create_starlette_app(mcp, auth_token=TOKEN), headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert TOKEN not in response.text


def test_accepts_correct_token():
    response = _post(
        create_starlette_app(mcp, auth_token=TOKEN),
        {"authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "markitdown"


def test_scheme_is_case_insensitive():
    response = _post(
        create_starlette_app(mcp, auth_token=TOKEN),
        {"authorization": f"bearer {TOKEN}"},
    )
    assert response.status_code == 200


def test_sse_endpoint_requires_token():
    app = create_starlette_app(mcp, auth_token=TOKEN)

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            return await client.post("/messages/", content=b"{}")

    assert asyncio.run(asyncio.wait_for(exercise(), timeout=15)).status_code == 401


def test_websocket_scope_is_closed():
    sent = []

    async def inner(scope, receive, send):  # pragma: no cover - must not run
        raise AssertionError("reached the app")

    async def send(message):
        sent.append(message)

    asyncio.run(
        BearerAuthMiddleware(inner, TOKEN)({"type": "websocket", "headers": []}, None, send)
    )
    assert sent == [{"type": "websocket.close", "code": 1008}]


def test_load_token_from_env(monkeypatch):
    monkeypatch.delenv("MARKITDOWN_MCP_AUTH_TOKEN", raising=False)
    assert load_auth_token() is None
    monkeypatch.setenv("MARKITDOWN_MCP_AUTH_TOKEN", f"  {TOKEN}\n")
    assert load_auth_token() == TOKEN
    monkeypatch.setenv("MARKITDOWN_MCP_AUTH_TOKEN", "short")
    with pytest.raises(ValueError, match="at least"):
        load_auth_token()


def test_load_token_from_file(tmp_path, monkeypatch):
    monkeypatch.delenv("MARKITDOWN_MCP_AUTH_TOKEN", raising=False)
    path = tmp_path / "token"
    path.write_text(TOKEN + "\n", encoding="utf-8")
    assert load_auth_token(str(path)) == TOKEN
    path.write_text("\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        load_auth_token(str(path))


@pytest.mark.parametrize(
    "host,expected",
    [
        ("127.0.0.1", True),
        ("localhost", True),
        ("::1", True),
        ("[::1]", True),
        ("0.0.0.0", False),
        ("::", False),
        ("192.168.1.5", False),
        ("example.com", False),
    ],
)
def test_is_loopback_host(host, expected):
    assert is_loopback_host(host) is expected


def _run_cli(args, env_extra):
    import os

    env = {k: v for k, v in os.environ.items() if not k.startswith("MARKITDOWN_MCP_")}
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "markitdown_mcp", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def test_cli_refuses_public_bind_without_token():
    result = _run_cli(["--http", "--host", "0.0.0.0"], {})
    assert result.returncode != 0
    assert "without authentication" in result.stderr


def test_cli_rejects_short_token():
    result = _run_cli(
        ["--http"], {"MARKITDOWN_MCP_AUTH_TOKEN": "short"}
    )
    assert result.returncode != 0
    assert "at least" in result.stderr


def test_cli_rejects_token_file_without_http():
    result = _run_cli(["--auth-token-file", "x"], {})
    assert result.returncode != 0
    assert "only valid" in result.stderr
