"""Single-user authentication for the loopback MCP endpoint."""

import os
import secrets
import stat
from pathlib import Path

from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

ORIGINS = ["https://claude.ai", "https://chatgpt.com"]


def load_key() -> str:
    directory = Path.home() / ".config/agent-remote-mcp"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "api-key"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(
                f"Expected a private file owned by you at {path} (mode 600)."
            ) from None
        key = path.read_text().strip()
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError(f"Invalid Agent Remote MCP key at {path}.") from None
    else:
        key = secrets.token_hex(32)
        with os.fdopen(fd, "w") as stream:
            stream.write(key + "\n")
    return key


def authenticated(app: ASGIApp, key: str) -> ASGIApp:
    async def serve(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            origins = headers.getlist("origin")
            if origins and (len(origins) != 1 or origins[0] not in ORIGINS):
                await Response(status_code=403)(scope, receive, send)
                return
            keys = headers.getlist("x-api-key")
            auth = headers.getlist("authorization")
            valid = (
                len(keys) == 1
                and not auth
                and secrets.compare_digest(keys[0].encode(), key.encode())
            ) or (
                len(auth) == 1
                and not keys
                and secrets.compare_digest(auth[0].encode(), f"Bearer {key}".encode())
            )
            if not valid:
                challenge = {"WWW-Authenticate": 'Bearer realm="Agent Remote MCP"'}
                await Response(status_code=401, headers=challenge)(scope, receive, send)
                return
        await app(scope, receive, send)

    return serve
