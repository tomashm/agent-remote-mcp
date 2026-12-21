"""Single-user authentication for the HTTP MCP endpoint."""

import os
import secrets
import stat
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import SERVER_NAME

ORIGINS = ["https://claude.ai", "https://chatgpt.com"]
CHALLENGE = f'Bearer realm="{SERVER_NAME}"'
ACCESS_HEADER = "X-Agent-Remote-Access"


class Access(StrEnum):
    LOCAL = "local"
    READ = "read-only"
    CONTROL = "allow-control"

    @property
    def path(self) -> Path:
        name = "api-key" if self is Access.LOCAL else f"{self.value}-key"
        return Path.home() / ".config/agent-remote-mcp" / name


def read_key(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(f"Expected a private file owned by you at {path} (mode 600).")
        key = stream.read(66).removesuffix(b"\n")
    if len(key) != 64 or any(c not in b"0123456789abcdef" for c in key):
        raise ValueError(f"Invalid {SERVER_NAME} key at {path}.")
    return key.decode("ascii")


def load_key(access: Access = Access.LOCAL, *, rotate: bool = False) -> str:
    path = access.path
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not rotate:
        try:
            return read_key(path)
        except FileNotFoundError:
            pass
    # Publish only complete keys. Concurrent starts keep the first key created.
    with NamedTemporaryFile("w", dir=path.parent, delete_on_close=False) as temp:
        temp.write(secrets.token_hex(32) + "\n")
        temp.close()
        if rotate:
            os.replace(temp.name, path)
        else:
            try:
                os.link(temp.name, path)
            except FileExistsError:
                pass
    return read_key(path)


def authenticated(app: ASGIApp, access: Access) -> ASGIApp:
    path = access.path
    load_key(access)

    async def serve(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return

        async def private(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["cache-control"] = "no-store"
            await send(message)

        headers = Headers(scope=scope)
        origins = headers.getlist("origin")
        if origins and (len(origins) != 1 or origins[0] not in ORIGINS):
            await Response(status_code=403)(scope, receive, private)
            return
        keys = headers.getlist("x-api-key")
        auth = headers.getlist("authorization")
        candidate = ""
        if len(keys) == 1 and not auth:
            candidate = keys[0]
        elif len(auth) == 1 and not keys and auth[0].startswith("Bearer "):
            candidate = auth[0][7:]
        if len(candidate) == 64:
            try:
                # Revocation takes effect on the next request, even on an open connection.
                key = read_key(path)
            except (OSError, ValueError):
                await Response(status_code=503)(scope, receive, private)
                return
            if secrets.compare_digest(candidate.encode(), key.encode()):
                await app(scope, receive, private)
                return
        challenge = {"WWW-Authenticate": CHALLENGE, ACCESS_HEADER: access.value}
        await Response(status_code=401, headers=challenge)(scope, receive, private)

    return serve
