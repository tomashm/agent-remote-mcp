"""Packaged icons for MCP clients and the OAuth origin."""

from base64 import b64encode
from pathlib import Path

from mcp.types import Icon
from starlette.responses import Response
from starlette.routing import Route

DIRECTORY = Path(__file__).with_name("icons")
PNG_SIZES = (32, 64, 192, 512)
ICON_PATHS = {
    **{f"/icon-{size}.png": "image/png" for size in PNG_SIZES},
    "/icon.svg": "image/svg+xml",
    "/favicon.ico": "image/x-icon",
    "/apple-touch-icon.png": "image/png",
}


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


def icon_routes() -> list[Route]:
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Cross-Origin-Resource-Policy": "cross-origin",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    }
    routes = []
    for path, mime in ICON_PATHS.items():
        body = (DIRECTORY / path[1:]).read_bytes()
        routes.append(
            Route(path, Response(body, media_type=mime, headers=headers), methods=["GET"])
        )
    return routes
