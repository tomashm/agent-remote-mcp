"""Packaged icons for MCP clients and the OAuth origin."""

from base64 import b64encode
from pathlib import Path

from mcp.types import Icon
from starlette.responses import Response
from starlette.routing import Route

DIRECTORY = Path(__file__).with_name("icons")
PNG_SIZES = (64, 32, 192, 512)
ICON_PATHS = {
    **{f"/icon-{size}.png": "image/png" for size in PNG_SIZES},
    "/icon.svg": "image/svg+xml",
    "/favicon.ico": "image/x-icon",
    "/apple-touch-icon.png": "image/png",
}


def server_icons(hostname: str | None) -> list[Icon]:
    if not hostname:
        # Stdio and temporary endpoints have no stable public origin.
        data = b64encode((DIRECTORY / "icon-64.png").read_bytes()).decode("ascii")
        return [Icon(src=f"data:image/png;base64,{data}", mimeType="image/png", sizes=["64x64"])]
    origin = f"https://{hostname}"
    return [
        Icon(src=f"{origin}/icon-{size}.png", mimeType="image/png", sizes=[f"{size}x{size}"])
        for size in PNG_SIZES
    ] + [Icon(src=f"{origin}/icon.svg", mimeType="image/svg+xml", sizes=["any"])]


def icon_routes() -> list[Route]:
    headers = {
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
