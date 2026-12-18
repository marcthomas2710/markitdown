import contextlib
import hmac
import ipaddress
import logging
import os
import sys
from collections.abc import AsyncIterator
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.applications import Starlette
from markitdown import (
    BlockedAddressError,
    MarkItDown,
    FileConversionException,
    ResourceLimitExceeded,
    UnsupportedFormatException,
)
import anyio.to_thread
import requests
import uvicorn

logger = logging.getLogger(__name__)

# Initialize the MCP server for MarkItDown
mcp = MCPServer("markitdown")


@mcp.tool()
async def convert_to_markdown(uri: str) -> str:
    """Convert a resource described by an http:, https:, file: or data: URI to markdown"""
    # Fetching URLs for a (possibly remote or model-driven) caller: refuse
    # loopback/private/link-local/metadata addresses unless explicitly allowed.
    converter = MarkItDown(
        enable_plugins=check_plugins_enabled(),
        block_private_addresses=not check_private_network_allowed(),
    )
    try:
        # Conversion is blocking (network, parsing); keep it off the event loop
        # so one slow request cannot stall every other client.
        result = await anyio.to_thread.run_sync(converter.convert_uri, uri)
        return result.markdown

    # SDK 2.x only exposes ToolError messages.
    except UnsupportedFormatException as exc:
        raise ToolError(str(exc)) from exc
    except BlockedAddressError as exc:
        # Fixed message: do not reveal what an internal name resolves to.
        raise ToolError("Access to non-public network addresses is blocked.") from exc
    except ResourceLimitExceeded as exc:
        # Fixed, caller-safe messages (e.g. "Download size limit exceeded").
        raise ToolError(str(exc)) from exc
    except requests.exceptions.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        raise ToolError(
            f"Fetching the resource failed with HTTP status {status}."
        ) from exc
    except requests.exceptions.RequestException as exc:
        raise ToolError("Could not fetch the resource.") from exc
    except FileConversionException as exc:
        raise ToolError("File conversion failed.") from exc
    except OSError as exc:
        # str(exc) embeds the resolved path; errno's fixed strerror does not.
        detail = (
            os.strerror(exc.errno) if exc.errno else "the resource could not be read"
        )
        raise ToolError(f"Could not read the resource: {detail}.") from exc
    except ValueError as exc:
        # URI validation failures raised by convert_uri itself, which only
        # restate the URI the client supplied.
        raise ToolError(str(exc)) from exc


def check_plugins_enabled() -> bool:
    return os.getenv("MARKITDOWN_ENABLE_PLUGINS", "false").strip().lower() in (
        "true",
        "1",
        "yes",
    )


def check_private_network_allowed() -> bool:
    """Set MARKITDOWN_MCP_ALLOW_PRIVATE_NETWORK=true to allow http(s) fetches of
    loopback, private and link-local addresses (blocked by default)."""
    return os.getenv("MARKITDOWN_MCP_ALLOW_PRIVATE_NETWORK", "false").strip().lower() in (
        "true",
        "1",
        "yes",
    )


MIN_AUTH_TOKEN_LENGTH = 16


def load_auth_token(token_file: str | None = None) -> str | None:
    """Return the bearer token the HTTP/SSE transports require, if configured.

    The token comes from ``--auth-token-file`` or the MARKITDOWN_MCP_AUTH_TOKEN
    environment variable (never from a command-line value, which would show up in
    process listings). Returns None when no token is configured.
    """
    if token_file:
        with open(token_file, encoding="utf-8") as fh:
            token = fh.read().strip()
        source = "The auth token file"
    else:
        token = os.getenv("MARKITDOWN_MCP_AUTH_TOKEN", "").strip()
        source = "MARKITDOWN_MCP_AUTH_TOKEN"
    if not token:
        if token_file:
            raise ValueError("The auth token file is empty.")
        return None
    if len(token) < MIN_AUTH_TOKEN_LENGTH:
        raise ValueError(
            f"{source} must be at least {MIN_AUTH_TOKEN_LENGTH} characters long."
        )
    return token


def check_unauthenticated_allowed() -> bool:
    """Set MARKITDOWN_MCP_ALLOW_UNAUTHENTICATED=true to bind a non-loopback
    interface without a bearer token."""
    return os.getenv("MARKITDOWN_MCP_ALLOW_UNAUTHENTICATED", "false").strip().lower() in (
        "true",
        "1",
        "yes",
    )


def is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


class BearerAuthMiddleware:
    """Pure ASGI middleware (safe for streaming/SSE responses) that rejects any
    HTTP request lacking ``Authorization: Bearer <token>``."""

    def __init__(self, app, token: str) -> None:
        self.app = app
        self._token = token.encode("utf-8")

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return

        if scope["type"] == "http" and self._authorized(scope):
            await self.app(scope, receive, send)
            return

        if scope["type"] == "http":
            body = b'{"error":"unauthorized"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})

    def _authorized(self, scope) -> bool:
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                scheme, _, credential = value.partition(b" ")
                if scheme.lower() != b"bearer":
                    return False
                return hmac.compare_digest(credential.strip(), self._token)
        return False


def create_starlette_app(
    mcp_server: MCPServer,
    *,
    host: str = "127.0.0.1",
    debug: bool = False,
    auth_token: str | None = None,
) -> Starlette:
    sse_app = mcp_server.sse_app(host=host)
    http_app = mcp_server.streamable_http_app(
        json_response=True,
        stateless_http=True,
        host=host,
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        """Run both sub-apps' lifespans (the Streamable HTTP session manager)."""
        async with sse_app.router.lifespan_context(app):
            async with http_app.router.lifespan_context(app):
                yield

    app = Starlette(
        debug=debug,
        routes=[*sse_app.routes, *http_app.routes],
        lifespan=lifespan,
    )
    if auth_token:
        app.add_middleware(BearerAuthMiddleware, token=auth_token)
    return app


# Main entry point
def main():
    import argparse

    parser = argparse.ArgumentParser(description="Run a MarkItDown MCP server")

    parser.add_argument(
        "--http",
        action="store_true",
        help="Run the server with Streamable HTTP and SSE transport rather than STDIO (default: False)",
    )
    parser.add_argument(
        "--sse",
        action="store_true",
        help="(Deprecated) An alias for --http (default: False)",
    )
    parser.add_argument(
        "--host", default=None, help="Host to bind to (default: 127.0.0.1)"
    )
    parser.add_argument(
        "--port", type=int, default=None, help="Port to listen on (default: 3001)"
    )
    parser.add_argument(
        "--auth-token-file",
        default=None,
        help="Read a bearer token from this file; HTTP/SSE clients must then send "
        "'Authorization: Bearer <token>'. Alternatively set MARKITDOWN_MCP_AUTH_TOKEN.",
    )
    args = parser.parse_args()

    use_http = args.http or args.sse

    if not use_http and (args.host or args.port):
        parser.error(
            "Host and port arguments are only valid when using streamable HTTP or SSE transport (see: --http)."
        )
        sys.exit(1)

    if args.auth_token_file and not use_http:
        parser.error(
            "--auth-token-file is only valid when using streamable HTTP or SSE transport (see: --http)."
        )

    if use_http:
        host = args.host if args.host else "127.0.0.1"
        try:
            auth_token = load_auth_token(args.auth_token_file)
        except (OSError, ValueError) as exc:
            parser.error(f"Invalid auth token configuration: {exc}")

        if not is_loopback_host(host) and not auth_token:
            if not check_unauthenticated_allowed():
                parser.error(
                    f"Refusing to bind non-localhost interface ({host}) without "
                    "authentication. Set MARKITDOWN_MCP_AUTH_TOKEN or pass "
                    "--auth-token-file, or set MARKITDOWN_MCP_ALLOW_UNAUTHENTICATED=true "
                    "to accept the risk."
                )
            print(
                "\n"
                "WARNING: The server is being bound to a non-localhost interface "
                f"({host}) WITHOUT authentication.\n"
                "Any process or user that can reach this interface can read files and\n"
                "fetch network resources accessible to this user.\n",
                file=sys.stderr,
            )
        starlette_app = create_starlette_app(
            mcp, host=host, debug=True, auth_token=auth_token
        )
        uvicorn.run(
            starlette_app,
            host=host,
            port=args.port if args.port else 3001,
        )
    else:
        mcp.run()


if __name__ == "__main__":
    main()
