"""Single-owner OAuth provider for the MCP SDK. Only the owner can approve a client."""

import hashlib
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Generator
from contextlib import closing, contextmanager
from pathlib import Path

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull as Client
from mcp.shared.auth import OAuthToken

from .http import Access, read_key

ACCESS_SECONDS = 900
REFRESH_SECONDS = 30 * 86400
METHODS = ["client_secret_post", "client_secret_basic", "none"]
CALLBACKS = {
    "https://chatgpt.com/connector_platform_oauth_redirect": "ChatGPT",
    "https://claude.ai/api/mcp/auth_callback": "Claude",
}


def callback(uri: str) -> str | None:
    if re.fullmatch(r"https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]{1,160}", uri):
        return "ChatGPT"
    return CALLBACKS.get(uri)


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


@contextmanager
def database() -> Generator[sqlite3.Connection]:
    path = Path.home() / ".config/agent-remote-mcp/oauth.sqlite3"
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("OAuth storage must be a private file owned by you (mode 600).")
    finally:
        os.close(fd)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("""CREATE TABLE IF NOT EXISTS clients(
            id TEXT PRIMARY KEY, server TEXT, metadata TEXT, created INTEGER, approved INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS grants(
            hash BLOB PRIMARY KEY, client TEXT REFERENCES clients(id) ON DELETE CASCADE,
            binding BLOB, kind TEXT, expires INTEGER, params TEXT)""")
        yield db


def manage_clients(revoke: str | None) -> None:
    with database() as db:
        if revoke:
            if not db.execute("DELETE FROM clients WHERE id=?", (revoke,)).rowcount:
                raise ValueError("Unknown OAuth client ID.")
            print("Revoked OAuth client and all its tokens.")
            return
        for row in db.execute(
            "SELECT * FROM clients WHERE approved IS NOT NULL ORDER BY approved DESC"
        ):
            client = Client.model_validate_json(row["metadata"])
            print(row["id"], row["server"], callback(str((client.redirect_uris or [None])[0])))


class Provider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, hostname: str, access: Access):
        self.access = access
        self.origin = "https://" + hostname
        self.issuer = self.origin + "/"
        self.resource = self.origin + "/mcp"
        self.scope = "mcp:control" if access is Access.CONTROL else "mcp:read"
        self.server = f"{self.resource} {self.scope}"

    def binding(self) -> bytes:
        # Key rotation invalidates outstanding codes, browser requests and both token types.
        return digest(self.server + ":" + read_key(self.access.path))

    async def get_client(self, client_id: str) -> Client | None:
        with database() as db:
            row = db.execute(
                "SELECT metadata FROM clients WHERE id=? AND server=?", (client_id, self.server)
            ).fetchone()
        return Client.model_validate_json(row[0]) if row else None

    async def register_client(self, client_info: Client) -> None:
        redirects = client_info.redirect_uris
        if not redirects or len(redirects) != 1 or not callback(str(redirects[0])):
            raise RegistrationError(
                "invalid_redirect_uri", "Register one ChatGPT or Claude callback."
            )
        if (
            client_info.token_endpoint_auth_method not in METHODS
            or client_info.scope != self.scope
            or set(client_info.grant_types) != {"authorization_code", "refresh_token"}
            or client_info.response_types != ["code"]
        ):
            raise RegistrationError("invalid_client_metadata", "Unsupported OAuth client settings.")
        now = int(time.time())
        with database() as db:
            db.execute("DELETE FROM clients WHERE approved IS NULL AND created<=?", (now - 86400,))
            if (
                db.execute("SELECT count(*) FROM clients WHERE approved IS NULL").fetchone()[0]
                >= 512
            ):
                raise RegistrationError(
                    "invalid_client_metadata", "Pending registration limit reached."
                )
            db.execute(
                "INSERT INTO clients VALUES(?,?,?,?,NULL)",
                (client_info.client_id, self.server, client_info.model_dump_json(), now),
            )

    async def authorize(self, client: Client, params: AuthorizationParams) -> str:
        if (
            params.resource not in (None, self.resource)
            or not params.redirect_uri_provided_explicitly
        ):
            raise AuthorizeError(
                "invalid_request", "Use the registered redirect URI and MCP resource."
            )
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge):
            raise AuthorizeError("invalid_request", "An S256 PKCE challenge is required.")
        if params.scopes not in (None, [self.scope]):
            raise AuthorizeError("invalid_scope")
        handle = secrets.token_urlsafe(32)
        now = int(time.time())
        with database() as db:
            db.execute("DELETE FROM grants WHERE expires<=?", (now,))
            if db.execute("SELECT count(*) FROM grants WHERE kind='login'").fetchone()[0] >= 256:
                raise AuthorizeError("temporarily_unavailable")
            db.execute(
                "INSERT INTO grants VALUES(?,?,?,'login',?,?)",
                (
                    digest(handle),
                    client.client_id,
                    self.binding(),
                    now + 300,
                    params.model_dump_json(),
                ),
            )
        return self.origin + "/login?request=" + handle

    def lookup(self, value: str, kind: str) -> sqlite3.Row | None:
        with database() as db:
            return db.execute(
                "SELECT * FROM grants WHERE hash=? AND binding=? AND kind=? AND expires>?",
                (digest(value), self.binding(), kind, int(time.time())),
            ).fetchone()

    def deny(self, handle: str) -> None:
        with database() as db:
            db.execute("DELETE FROM grants WHERE hash=? AND kind='login'", (digest(handle),))

    def approve(self, handle: str, key: str) -> str | None:
        code = secrets.token_urlsafe(32)
        now = int(time.time())
        with database() as db:
            row = db.execute(
                """UPDATE grants SET kind='code',hash=?,expires=?
                WHERE hash=? AND kind='login' AND binding=? AND expires>? RETURNING client""",
                (digest(code), now + 60, digest(handle), digest(self.server + ":" + key), now),
            ).fetchone()
            if not row:
                return None
            db.execute("UPDATE clients SET approved=? WHERE id=?", (now, row[0]))
        return code

    async def load_authorization_code(
        self, client: Client, authorization_code: str
    ) -> AuthorizationCode | None:
        row = self.lookup(authorization_code, "code")
        if not row or row["client"] != client.client_id:
            return None
        params = AuthorizationParams.model_validate_json(row["params"])
        return AuthorizationCode(
            code=authorization_code,
            client_id=row["client"],
            expires_at=row["expires"],
            scopes=[self.scope],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=True,
            resource=self.resource,
        )

    def issue(self, client: Client, value: str, kind: str) -> OAuthToken:
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        binding = self.binding()
        with database() as db:
            # Consume atomically, including across overlapping server processes.
            old = db.execute(
                """UPDATE grants SET kind='spent',params=NULL
                WHERE hash=? AND client=? AND binding=? AND kind=? AND expires>? RETURNING expires""",
                (digest(value), client.client_id, binding, kind, now),
            ).fetchone()
            if not old:
                raise TokenError("invalid_grant")
            if kind == "code":
                # A fresh consent starts a new refresh-token family.
                db.execute(
                    "DELETE FROM grants WHERE client=? AND kind='spent'", (client.client_id,)
                )
            until = old[0] if kind == "refresh" else now + REFRESH_SECONDS
            lifetime = min(ACCESS_SECONDS, until - now)
            db.execute(
                "DELETE FROM grants WHERE client=? AND kind IN ('access','refresh')",
                (client.client_id,),
            )
            db.executemany(
                "INSERT INTO grants VALUES(?,?,?,?,?,NULL)",
                [
                    (digest(access), client.client_id, binding, "access", now + lifetime),
                    (digest(refresh), client.client_id, binding, "refresh", until),
                ],
            )
        return OAuthToken(
            access_token=access, refresh_token=refresh, expires_in=lifetime, scope=self.scope
        )

    async def exchange_authorization_code(
        self, client: Client, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        return self.issue(client, authorization_code.code, "code")

    async def load_refresh_token(self, client: Client, refresh_token: str) -> RefreshToken | None:
        row = self.lookup(refresh_token, "refresh")
        if not row or row["client"] != client.client_id:
            spent = self.lookup(refresh_token, "spent")
            if spent and spent["client"] == client.client_id:
                self.invalidate(spent["client"])
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client"],
            scopes=[self.scope],
            expires_at=row["expires"],
            resource=self.resource,
        )

    async def exchange_refresh_token(
        self, client: Client, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        if scopes != [self.scope]:
            raise TokenError("invalid_scope")
        return self.issue(client, refresh_token.token, "refresh")

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.lookup(token, "access")
        if not row:
            return None
        return AccessToken(
            token=token,
            client_id=row["client"],
            scopes=[self.scope],
            expires_at=row["expires"],
            resource=self.resource,
        )

    def invalidate(self, client_id: str) -> None:
        with database() as db:
            db.execute("DELETE FROM grants WHERE client=?", (client_id,))

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.invalidate(token.client_id)
