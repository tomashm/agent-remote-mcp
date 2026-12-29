"""MCP SDK OAuth handlers and a one-time owner consent form."""

import base64
import hashlib
import json
import re
import secrets
import sqlite3
from html import escape
from urllib.parse import urlencode

from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.revoke import RevocationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import AuthorizationParams, construct_redirect_uri
from mcp.server.auth.routes import build_metadata, create_protected_resource_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import RequestBodyLimitMiddleware
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route, Router
from starlette.types import ASGIApp, Message

from . import SERVER_NAME
from .branding import ICON_PATH, icon_routes
from .http import Access, read_key
from .oauth import METHODS, Provider, callback

COOKIE = "__Host-agent-remote"
DISCOVERY = "/.well-known/oauth-protected-resource"
COPY_SCRIPT = """const copy = document.getElementById("copy-icon");
copy.hidden = false;
copy.addEventListener("click", async () => {
  const url = document.getElementById("icon-url");
  const status = document.getElementById("copy-status");
  try {
    await navigator.clipboard.writeText(url.value);
    status.textContent = "Icon URL copied.";
  } catch {
    url.focus();
    url.select();
    status.textContent = "Copy the selected URL manually.";
  }
});"""
SCRIPT_HASH = base64.b64encode(hashlib.sha256(COPY_SCRIPT.encode()).digest()).decode("ascii")
LOGIN_CSP = (
    "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
    f"script-src 'sha256-{SCRIPT_HASH}'; frame-ancestors 'none'; base-uri 'none'"
)


def error() -> JSONResponse:
    return JSONResponse({"error": "invalid_request"}, status_code=400)


async def login(request: Request, provider: Provider) -> Response:
    handle = request.cookies.get(COOKIE, "")
    row = provider.lookup(handle, "login") if handle else None
    if not row:
        return PlainTextResponse("Start a new connection from your app.", 400)
    params = AuthorizationParams.model_validate_json(row["params"])
    uri = str(params.redirect_uri)
    if request.method == "POST":
        form = await request.form()
        if (
            request.headers.getlist("origin") != [provider.origin]
            or form.getlist("request") != [handle]
            or len(form) != len(form.multi_items())
            or request.url.query
        ):
            return Response(status_code=403)
        if form.get("decision") == "deny":
            provider.deny(handle)
            target = construct_redirect_uri(
                uri, error="access_denied", state=params.state, iss=provider.issuer
            )
        else:
            key = str(form.get("key", ""))
            if form.get("decision") != "approve" or not secrets.compare_digest(
                key.encode(), read_key(provider.access.path).encode()
            ):
                return PlainTextResponse("Invalid key. Go back to try again.", 403)
            code = provider.approve(handle, key)
            if not code:
                return error()
            target = construct_redirect_uri(uri, code=code, state=params.state, iss=provider.issuer)
        result = RedirectResponse(target, status_code=303)
        result.delete_cookie(COOKIE, secure=True, httponly=True, samesite="lax")
        return result

    if request.query_params.getlist("request") != [handle]:
        return error()
    control = provider.access is Access.CONTROL
    rights = (
        "Read sessions, ask questions, assign tasks, interrupt work and start agents"
        if control
        else "List projects and sessions and read session output"
    )
    key_name = "control" if control else "read-only"
    return HTMLResponse(f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect to {SERVER_NAME}</title>
<link rel="icon" href="/favicon.ico" sizes="16x16 32x32 48x48">
<link rel="icon" type="image/svg+xml" href="/icon.svg" sizes="any">
<link rel="apple-touch-icon" href="/apple-touch-icon.png" sizes="180x180">
<style>
:root{{color-scheme:light dark;font:17px/1.5 system-ui}}main{{max-width:27rem;margin:4vh auto;padding:1rem}}
h1{{font-size:1.6rem}}small{{overflow-wrap:anywhere}}input,button,a{{font:inherit;padding:.7rem;border:1px solid #8888;border-radius:.55rem}}
input{{box-sizing:border-box;width:100%;margin:.4rem 0 1.1rem}}button{{cursor:pointer}}
button[value=approve]{{background:#14634f;color:white;margin-right:.4rem}}
section{{border-top:1px solid #8886;margin-top:1.6rem;font-size:.92rem}}
section div{{display:flex;flex-wrap:wrap;gap:.5rem}}a{{color:inherit;text-decoration:none}}
section p{{margin-bottom:.3rem}}#icon-url{{margin-bottom:.6rem}}#copy-status{{display:block;margin-top:.35rem}}
</style>
<main><strong style="display:flex;align-items:center;gap:.65rem"><img src="{ICON_PATH}" alt="" width="40" height="40">{SERVER_NAME}</strong>
<h1>Connect {callback(uri)}?</h1>
<p>{rights} across all projects configured on this server.</p>
<p><small>Return to {escape(uri)}<br>Client ID {escape(row["client"])}</small></p>
<p>Only approve a connection you started. Enter your {key_name} key here, never in a chat.</p>
<form method="post" action="/login">
<input type="hidden" name="request" value="{escape(handle)}">
<label>Server {key_name} key<input name="key" type="password" autocomplete="off" required></label>
<button name="decision" value="approve">Allow access</button>
<button name="decision" value="deny" formnovalidate>Cancel</button>
</form>
<section aria-label="ChatGPT icon">
<p>Paste this URL into the <strong>Icon</strong> field when adding the connector in ChatGPT.</p>
<input id="icon-url" aria-label="ChatGPT icon URL" readonly value="{escape(provider.origin)}{ICON_PATH}">
<div>
<button type="button" id="copy-icon" hidden>Copy icon URL</button>
<a href="{ICON_PATH}" download="agent-remote-mcp.png" rel="noreferrer">Download PNG</a>
</div>
<small id="copy-status" role="status"></small>
</section></main>
<script>{COPY_SCRIPT}</script></html>""")


def endpoints(provider: Provider) -> ASGIApp:
    registration = ClientRegistrationOptions(
        enabled=True, valid_scopes=[provider.scope], default_scopes=[provider.scope]
    )
    issuer = AnyHttpUrl(provider.issuer)
    metadata = build_metadata(
        issuer, None, registration, RevocationOptions(enabled=True)
    ).model_dump(mode="json", exclude_none=True)
    metadata.update(
        authorization_response_iss_parameter_supported=True,
        token_endpoint_auth_methods_supported=METHODS,
        revocation_endpoint_auth_methods_supported=METHODS,
    )
    auth = ClientAuthenticator(provider)
    authorize = AuthorizationHandler(provider)
    register = RegistrationHandler(provider, registration)
    token = TokenHandler(provider, auth)
    revoke = RevocationHandler(provider, auth)

    async def dispatch(request: Request) -> Response:
        path = request.scope["path"]
        if path == "/.well-known/oauth-authorization-server":
            return JSONResponse(metadata)
        if path == "/register":
            if (
                request.url.query
                or request.headers.get("content-type", "").split(";")[0] != "application/json"
            ):
                return error()
            try:
                return await register.handle(request)
            except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
                return error()
        if (
            request.method == "POST"
            and request.headers.get("content-type", "").split(";")[0]
            != "application/x-www-form-urlencoded"
        ):
            return error()
        if path == "/login":
            return await login(request, provider)
        source = request.query_params if request.method == "GET" else await request.form()
        if len(source) != len(source.multi_items()) or (
            request.method == "POST" and request.url.query
        ):
            return error()
        fields = {k: str(v) for k, v in source.items()}
        if path == "/authorize":
            if fields.get("code_challenge_method") != "S256" or not callback(
                fields.get("redirect_uri", "")
            ):
                return error()
            response = await authorize.handle(request)
            location = response.headers.get("location")
            if location:
                prefix = provider.origin + "/login?request="
                if location.startswith(prefix):
                    response.set_cookie(
                        COOKIE,
                        location.removeprefix(prefix),
                        secure=True,
                        httponly=True,
                        samesite="lax",
                        max_age=300,
                    )
                else:
                    response.headers["location"] = construct_redirect_uri(
                        location, iss=provider.issuer
                    )
            return response

        if fields.get("resource", provider.resource) != provider.resource:
            return JSONResponse({"error": "invalid_target"}, 400)
        if fields.get("grant_type") == "authorization_code" and (
            not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", fields.get("code_verifier", ""))
            or not callback(fields.get("redirect_uri", ""))
        ):
            return error()
        # The SDK requires client_id in the form even for Basic and a secret field for revocation.
        headers = request.headers.getlist("authorization")
        if headers:
            if (
                len(headers) != 1
                or not headers[0].startswith("Basic ")
                or "client_secret" in fields
            ):
                return error()
            try:
                client_id = (
                    base64.b64decode(headers[0][6:], validate=True).decode().split(":", 1)[0]
                )
            except ValueError:
                return error()
            if fields.setdefault("client_id", client_id) != client_id:
                return error()
        if path == "/revoke":
            fields.setdefault("client_secret", "")

        async def body() -> Message:
            return {"type": "http.request", "body": urlencode(fields).encode(), "more_body": False}

        return await (token if path == "/token" else revoke).handle(Request(request.scope, body))

    async def handle(request: Request) -> Response:
        try:
            return await dispatch(request)
        except (sqlite3.Error, OSError, ValueError):
            return Response(status_code=503)

    (resource,) = create_protected_resource_routes(
        AnyHttpUrl(provider.resource), [issuer], [provider.scope], SERVER_NAME
    )
    routes = [
        resource,
        *icon_routes(),
        Route(DISCOVERY, resource.endpoint, methods=["GET", "OPTIONS"]),
        Route("/.well-known/oauth-authorization-server", handle),
        Route("/authorize", handle, methods=["GET", "POST"]),
        Route("/login", handle, methods=["GET", "POST"]),
        *(Route(path, handle, methods=["POST"]) for path in ("/register", "/token", "/revoke")),
    ]
    return RequestBodyLimitMiddleware(Router(routes=routes, redirect_slashes=False), 16384)
