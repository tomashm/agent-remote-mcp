import base64
import hashlib
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from starlette.responses import PlainTextResponse

from agent_remote_mcp.http import Access, authenticated, load_key
from agent_remote_mcp.oauth import database, manage_clients

HOST = "agents.example.com"
ORIGIN = "https://" + HOST
RESOURCE = ORIGIN + "/mcp"
CHAT = "https://chatgpt.com/connector_platform_oauth_redirect"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
META = "/.well-known/oauth-protected-resource"


class OAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        self.http = await self.server()
        self.key = load_key(Access.CONTROL)
        self.verifier = secrets.token_urlsafe(48)
        self.challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )

    async def server(self, access=Access.CONTROL, host=HOST):
        app = authenticated(PlainTextResponse("private"), access, host)
        return await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN)
        )

    async def register(self, redirect=CHAT, method="none"):
        response = await self.http.post(
            "/register",
            json={
                "redirect_uris": [redirect],
                "token_endpoint_auth_method": method,
                "client_name": "<untrusted>",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def params(self, client):
        return {
            "client_id": client["client_id"],
            "redirect_uri": client["redirect_uris"][0],
            "resource": RESOURCE,
            "response_type": "code",
            "code_challenge": self.challenge,
            "code_challenge_method": "S256",
            "state": "client-state",
        }

    async def consent(self, client):
        response = await self.http.get("/authorize", params=self.params(client))
        self.assertEqual(response.status_code, 302, response.text)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("Secure", response.headers["set-cookie"])
        url = response.headers["location"]
        self.assertTrue(url.startswith(ORIGIN + "/login?request="))
        page = await self.http.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("<untrusted>", page.text)
        self.assertNotIn(self.key, page.text + url)
        self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])
        self.assertIn("img-src 'self'", page.headers["content-security-policy"])
        self.assertIn('<img src="/icon-512.png"', page.text)
        self.assertIn('href="/favicon.ico"', page.text)
        self.assertIn('rel="apple-touch-icon" href="/apple-touch-icon.png"', page.text)
        return parse_qs(urlsplit(url).query)["request"][0]

    async def code(self, client):
        handle = await self.consent(client)
        data = {"request": handle, "decision": "approve", "key": self.key}
        result = await self.http.post("/login", headers={"Origin": ORIGIN}, data=data)
        self.assertEqual(result.status_code, 303, result.text)
        self.assertEqual(result.headers["cache-control"], "no-store")
        url = result.headers["location"]
        self.assertTrue(url.startswith(client["redirect_uris"][0] + "?"))
        self.assertNotIn(self.key, url)
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["iss"], [ORIGIN + "/"])
        self.assertEqual(params["state"], ["client-state"])
        return {
            "code": params["code"][0],
            "code_verifier": self.verifier,
            "client_id": client["client_id"],
            "redirect_uri": client["redirect_uris"][0],
            "grant_type": "authorization_code",
            "resource": RESOURCE,
        }

    async def grant(self, client):
        data = await self.code(client)
        response = await self.http.post("/token", data=data)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["expires_in"], 900)
        self.assertEqual((await self.http.post("/token", data=data)).status_code, 400)
        return response.json()

    async def check(self, value, status=200, server=None):
        response = await (server or self.http).get(
            "/mcp", headers={"Authorization": "Bearer " + value}
        )
        self.assertEqual(response.status_code, status, response.text)

    async def test_public_icon_routes_are_exact_and_read_only(self):
        for size in [32, 64, 180, 192, 512]:
            path = "/apple-touch-icon.png" if size == 180 else f"/icon-{size}.png"
            result = await self.http.get(path)
            self.assertEqual(result.headers["content-type"], "image/png")
            self.assertEqual(result.content[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(result.content[16:24], size.to_bytes(4, "big") * 2)
            if size == 512:
                self.assertLessEqual(len(result.content), 10_000, "ChatGPT icon upload limit")
            self.assertEqual((await self.http.head(path)).status_code, 200)
        ico = await self.http.get("/favicon.ico")
        self.assertEqual(ico.headers["content-type"], "image/x-icon")
        self.assertEqual(ico.content[:6], b"\0\0\1\0\3\0")
        self.assertEqual(set(ico.content[6:54:16]), {16, 32, 48})
        svg = await self.http.get("/icon.svg")
        self.assertEqual(svg.headers["content-type"], "image/svg+xml")
        self.assertEqual(svg.headers["x-content-type-options"], "nosniff")
        self.assertIn("sandbox", svg.headers["content-security-policy"])
        self.assertIn("<svg", svg.text)
        self.assertEqual((await self.http.post("/icon.svg")).status_code, 405)
        for path in ("/icon-128.png", "/icon.svg/extra", "/icons/icon.svg", "/faviconXico"):
            self.assertEqual((await self.http.get(path)).status_code, 404)
        self.assertEqual((await self.http.get("/mcp")).status_code, 401)

    async def test_login_offers_the_public_icon_outside_the_consent_form(self):
        client = await self.register()
        handle = await self.consent(client)
        page = await self.http.get(
            "/login", params={"request": handle}, headers={"X-Forwarded-Host": "wrong.example"}
        )
        form, controls = page.text.split("</form>")
        self.assertNotIn("copy-icon", form)
        self.assertNotIn(handle, controls)
        self.assertNotIn("wrong.example", page.text)
        self.assertIn(f'readonly value="{ORIGIN}/icon-512.png"', controls)
        self.assertIn('href="/icon-512.png" download="agent-remote-mcp.png"', controls)
        self.assertIn('<button type="button" id="copy-icon"', controls)
        script = controls.split("<script>")[1].split("</script>")[0]
        self.assertIn("navigator.clipboard.writeText(url.value)", script)
        self.assertIn("url.select()", script)
        digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        policy = page.headers["content-security-policy"].split("; ")
        self.assertIn(f"script-src 'sha256-{digest}'", policy)
        self.assertEqual(sum(rule.startswith("script-src") for rule in policy), 1)
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertEqual((await self.http.get("/icon-512.png")).status_code, 200)

    async def test_cross_origin_image_loading_is_limited_to_public_icons(self):
        headers = {"Origin": "https://chatgpt.com"}
        for path in ("/icon-64.png", "/icon.svg", "/favicon.ico", "/apple-touch-icon.png"):
            image = await self.http.get(path, headers=headers)
            self.assertEqual(image.headers["access-control-allow-origin"], "*")
            self.assertEqual(image.headers["cross-origin-resource-policy"], "cross-origin")
            self.assertNotIn("access-control-allow-credentials", image.headers)
        for path in ("/mcp", "/login", "/icon-64.png/extra"):
            response = await self.http.get(path, headers=headers)
            self.assertNotIn("access-control-allow-origin", response.headers)
            self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_discovery_and_existing_key(self):
        response = await self.http.get("/mcp")
        self.assertEqual(response.status_code, 401)
        self.assertIn(ORIGIN + META + "/mcp", response.headers["www-authenticate"])
        for path in (META, META + "/mcp"):
            doc = (await self.http.get(path, headers={"X-Forwarded-Host": "bad.example"})).json()
            self.assertEqual(doc["resource"], RESOURCE)
            self.assertEqual(doc["authorization_servers"], [ORIGIN + "/"])
        doc = (await self.http.get("/.well-known/oauth-authorization-server")).json()
        self.assertEqual(doc["code_challenge_methods_supported"], ["S256"])
        self.assertTrue(doc["authorization_response_iss_parameter_supported"])
        self.assertEqual(doc["registration_endpoint"], ORIGIN + "/register")
        await self.check(self.key)
        self.assertEqual(
            (await self.http.get("/mcp", headers={"x-api-key": self.key})).status_code, 200
        )
        self.assertEqual((await self.http.get("/mcp?access_token=ignored")).status_code, 401)
        self.assertEqual((await self.http.get("/other")).status_code, 404)

    async def test_login_needs_owner_key_browser_and_matching_origin(self):
        client = await self.register()
        handle = await self.consent(client)
        form = {"request": handle, "decision": "approve", "key": self.key}
        for origin, change in (
            ("https://other.example", {}),
            (ORIGIN, {"key": load_key(Access.READ)}),
            (ORIGIN, {"request": "bad"}),
        ):
            result = await self.http.post("/login", headers={"origin": origin}, data=form | change)
            self.assertEqual(result.status_code, 403)
            self.assertNotIn("location", result.headers)
        other = await self.server()
        self.assertEqual(
            (await other.post("/login", data=form, headers={"origin": ORIGIN})).status_code, 400
        )
        denied = await self.http.post(
            "/login", headers={"origin": ORIGIN}, data={"decision": "deny", "request": handle}
        )
        self.assertIn("error=access_denied", denied.headers["location"])
        self.assertIn("iss=", denied.headers["location"])

    async def test_reject_bad_registration_redirect_pkce_and_resource(self):
        for uri in (
            "http://localhost/example",
            CHAT + "?other",
            CHAT + "#x",
            "https://chatgpt.com.evil.example/connector/oauth/abc",
        ):
            response = await self.http.post("/register", json={"redirect_uris": [uri]})
            self.assertEqual(response.status_code, 400)
        self.assertEqual(
            (
                await self.http.post(
                    "/register", content=b"{", headers={"content-type": "application/json"}
                )
            ).status_code,
            400,
        )
        self.assertEqual((await self.http.post("/register", content=b"x" * 17000)).status_code, 413)
        client = await self.register()
        for change in (
            {"redirect_uri": CLAUDE},
            {"resource": ORIGIN + "/other"},
            {"code_challenge_method": "plain"},
            {"code_challenge": "bad"},
            {"scope": "extra"},
        ):
            response = await self.http.get("/authorize", params=self.params(client) | change)
            self.assertNotIn("set-cookie", response.headers)
            self.assertTrue(response.status_code == 400 or "error=" in response.headers["location"])
        code = await self.code(client)
        other = await self.register()
        for change in (
            {"code_verifier": "Z" * 43},
            {"code_verifier": ""},
            {"redirect_uri": CLAUDE},
            {"resource": ORIGIN},
            {"client_id": other["client_id"]},
        ):
            response = await self.http.post("/token", data=code | change)
            self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual((await self.http.post("/token", data=code)).status_code, 200)

    async def test_restart_rotation_expiry_and_replay(self):
        client = await self.register()
        issued = await self.grant(client)
        server = await self.server()
        await self.check(issued["access_token"], server=server)
        await self.check(issued["access_token"], 401, await self.server(Access.READ))
        await self.check(issued["access_token"], 401, await self.server(host="other.example.com"))
        await self.check(issued["refresh_token"], 401)
        refresh = {
            "client_id": client["client_id"],
            "grant_type": "refresh_token",
            "refresh_token": issued["refresh_token"],
        }
        for change in ({"resource": "https://other.example"}, {"scope": "other"}):
            self.assertEqual((await server.post("/token", data=refresh | change)).status_code, 400)
        with database() as db:
            db.execute("UPDATE grants SET expires=0 WHERE kind='access'")
        await self.check(issued["access_token"], 401)
        new = (await server.post("/token", data=refresh)).json()
        await self.check(new["access_token"])
        self.assertNotEqual(issued["refresh_token"], new["refresh_token"])
        self.assertEqual((await server.post("/token", data=refresh)).status_code, 400)
        await self.check(new["access_token"], 401)
        dbfile = self.home / ".config/agent-remote-mcp/oauth.sqlite3"
        self.assertEqual(dbfile.stat().st_mode & 0o777, 0o600)
        for secret in [self.key, issued["access_token"], issued["refresh_token"]]:
            self.assertNotIn(secret.encode(), dbfile.read_bytes())

    async def test_revoke_per_client_and_key_rotation(self):
        first, second = await self.register(), await self.register(CLAUDE)
        a, b = await self.grant(first), await self.grant(second)
        manage_clients(first["client_id"])
        await self.check(a["access_token"], 401)
        await self.check(b["access_token"])
        revoked = await self.http.post(
            "/revoke", data={"client_id": second["client_id"], "token": b["refresh_token"]}
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        await self.check(b["access_token"], 401)
        after = await self.grant(second)
        load_key(Access.CONTROL, rotate=True)
        await self.check(after["access_token"], 401)
        await self.check(self.key, 401)

    async def test_confidential_client_authentication(self):
        for method in ("client_secret_basic", "client_secret_post"):
            client = await self.register("https://chatgpt.com/connector/oauth/sample-id", method)
            data = await self.code(client)
            self.assertEqual((await self.http.post("/token", data=data)).status_code, 401)
            auth = None
            if method == "client_secret_basic":
                auth = (data.pop("client_id"), client["client_secret"])
            else:
                data["client_secret"] = client["client_secret"]
            result = await self.http.post("/token", auth=auth, data=data)
            self.assertEqual(result.status_code, 200, result.text)
            await self.check(result.json()["access_token"])
