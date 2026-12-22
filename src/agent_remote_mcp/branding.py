"""Packaged icons for MCP clients and the OAuth origin."""

from base64 import b64encode
from pathlib import Path

from mcp.types import Icon
from starlette.responses import Response
from starlette.routing import Route

DIRECTORY = Path(__file__).with_name("icons")
ICON_PATH = "/icon-512.png"
PNG_SIZES = (32, 64, 192, 512)
ICON_PATHS = {
    **{f"/icon-{size}.png": "image/png" for size in PNG_SIZES},
    "/icon.svg": "image/svg+xml",
    "/favicon.ico": "image/x-icon",
    "/apple-touch-icon.png": "image/png",
}


def public_urls(hostname: str) -> str:
    origin = f"https://{hostname}"
    return f"Public MCP URL {origin}/mcp\nChatGPT icon URL {origin}{ICON_PATH}"


def server_icons(hostname: str | None) -> list[Icon]:
    # The default icon works even when the client cannot fetch external images.
    data = b64encode((DIRECTORY / "icon-64.png").read_bytes()).decode("ascii")
    icons = [Icon(src=f"data:image/png;base64,{data}", mimeType="image/png", sizes=["64x64"])]
    if hostname:
        icons.extend(
            Icon(
                src=f"https://{hostname}/icon-{size}.png",
                mimeType="image/png",
                sizes=[f"{size}x{size}"],
            )
            for size in PNG_SIZES
            if size != 64
        )
    return icons


def icon_response(path: str) -> Response:
    mime = ICON_PATHS[path]
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Cross-Origin-Resource-Policy": "cross-origin",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    }
    return Response((DIRECTORY / path[1:]).read_bytes(), media_type=mime, headers=headers)


def icon_routes() -> list[Route]:
    return [Route(path, icon_response(path), methods=["GET"]) for path in ICON_PATHS]
