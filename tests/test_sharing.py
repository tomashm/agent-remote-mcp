import asyncio
import base64
import hashlib
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
import uvicorn

from agent_remote_mcp.cli import main
from agent_remote_mcp.http import ACCESS_HEADER, CHALLENGE, Access, authenticated, load_key
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions
from agent_remote_mcp.sharing import (
    authority,
    cloudflare_command,
    share,
    share_named,
    tunnel_ready,
    verify_public,
    vpn_address,
)


class VpnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"HOME": home}))

    def test_serve_binds_only_the_selected_private_address(self):
        with (
            patch.object(
                sys, "argv", ["agent-remote", "serve", "--vpn", "fd01::23", "--port", "8443"]
            ),
            patch("signal.signal"),
            patch.object(uvicorn.Server, "run", autospec=True) as run,
            redirect_stderr(StringIO()) as stderr,
        ):
            main()
            config = run.call_args.args[0].config
            self.assertEqual((config.host, config.port), ("fd01::23", 8443))
            self.assertIn("http://[fd01::23]:8443/mcp", stderr.getvalue())
            self.assertTrue(Access.READ.path.is_file())
            self.assertFalse(Access.CONTROL.path.exists())

    def test_explicit_private_ips_and_tailscale(self):
        for address in ("10.5.0.1", "172.22.0.3", "192.168.101.2", "100.70.0.1", "fd01::23"):
            self.assertEqual(vpn_address(address), address)
        self.assertEqual(authority("fd01::23", 8443), "[fd01::23]:8443")
        with patch("agent_remote_mcp.sharing.run", return_value="100.75.9.8\n") as cli:
            self.assertEqual(vpn_address("tailscale"), "100.75.9.8")
            cli.assert_called_once_with("tailscale", "ip", "-4")
            for bad in ["", "203.0.113.5", "10.1.2.3\n10.1.2.4"]:
                cli.return_value = bad
                with self.assertRaises(ValueError):
                    vpn_address("tailscale")

    def test_broad_public_and_malformed_binds_are_rejected(self):
        for address in (
            "",
            "localhost",
            "0.0.0.0",
            "::",
            "127.0.0.1",
            "::1",
            "::ffff:10.0.0.1",
            "fd00::1%en0",
            "169.254.1.2",
            "8.8.8.8",
            "100.128.0.1",
            "172.32.0.1",
            "10.0.0.1:1234",
            "10.0.0.1/24",
            "fe80::1",
            "example.test",
        ):
            with self.subTest(address=address), self.assertRaises(ValueError):
                vpn_address(address)

    async def test_vpn_endpoint_requires_exact_host_and_authentication(self):
        # Use a local socket for the transport. No real VPN or LAN listener is opened.
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        host = authority(vpn_address("10.6.2.3"), port)
        mcp = build_server(Sessions({}), read_only=True, vpn_host=host)
        app = authenticated(mcp.streamable_http_app(), Access.READ)
        token = load_key(Access.READ)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        self.fail("The test server exited during startup")
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient(trust_env=False) as http:
                for current, key, expected in [
                    (host, "", 401),
                    (host, token, 200),
                    ("example.com", token, 421),
                    ("127.0.0.1:8377", token, 421),
                    (host + "0", token, 421),
                ]:
                    result = await http.post(
                        f"http://127.0.0.1:{port}/mcp",
                        headers={
                            "host": current,
                            "x-api-key": key,
                            "accept": "application/json, text/event-stream",
                        },
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    )
                    self.assertEqual(result.status_code, expected)
        finally:
            server.should_exit = True
            await task


# A local cloudflared stand-in. Record the invocation, report a URL and wait for termination.
TUNNEL = r"""
import json, os, signal, sys
from pathlib import Path

def stopped(*args):
    Path("stopped").touch()
    sys.exit(0)

signal.signal(signal.SIGTERM,stopped)
assert not any(key.startswith("TUNNEL_") for key in os.environ)
if any(op in sys.argv for op in ("login", "create", "route")):
    assert sys.argv[1:3] == ["tunnel", "--config"]
    assert Path(sys.argv[3]).name == "cloudflared.yml"
    op = sys.argv[4] if sys.argv[4] == "login" else sys.argv[6]
    with (Path(__file__).parent / "steps").open("a") as steps:
        print(op, file=steps)
    if op == "login":
        if os.getenv("LOGIN_FAILED"):
            sys.exit(1)
        cert = Path.home() / ".cloudflared/cert.pem"
        cert.parent.mkdir()
        cert.write_text("test-secret")
        sys.exit(0)
    assert sys.argv[4] == "--origincert" and Path(sys.argv[5]).is_file()
    print("private tunnel log", file=sys.stderr)
    identifier = "86904e90-e882-4267-8a14-614cb24779a7"
    if op == "create":
        assert sys.argv[7] == "--credentials-file"
        with Path(sys.argv[8]).open("x") as credentials:
            json.dump({"TunnelID": identifier, "TunnelSecret":"test-secret"}, credentials)
    else:
        assert sys.argv[6:-1] == ["route","dns",identifier]
        if os.getenv("DNS_CONFLICT"):
            sys.exit(1)
        host = sys.argv[-1] + (".wrong.example" if os.getenv("WRONG_ZONE") else "")
        print("Added CNAME",host,"which will route to this tunnel", file=sys.stderr)
    sys.exit(0)
Path("args").write_text(json.dumps(sys.argv[1:]))
print("private tunnel log",file=sys.stderr)
if os.getenv("FAIL"):
    sys.exit(7)
if "--token-file" in sys.argv:
    print("INF Registered tunnel connection",file=sys.stderr,flush=True)
elif sys.argv[-1] == "run":
    Path("config").write_text(Path(sys.argv[sys.argv.index("--config")+1]).read_text())
else:
    print("INF |  https://example-test.trycloudflare.com  |",file=sys.stderr,flush=True)
    if os.getenv("REGISTER"):
        print("INF Registered tunnel connection",file=sys.stderr,flush=True)
Path("ready").touch()
signal.pause()
"""


class SharingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.project = self.home / "project"
        self.project.mkdir()
        self.stub = self.home / "cloudflared"
        self.stub.write_text(f"#!{sys.executable}\n" + TUNNEL)
        self.stub.chmod(0o700)
        self.env = {
            "HOME": str(self.home),
            "PATH": str(self.home),
            "TUNNEL_TOKEN": "unexpected-secret",
        }
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.token = self.home / "token"
        self.token.write_text("named-test-credential")
        self.token.chmod(0o600)

    def cli(self, command, *options):
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "agent_remote_mcp.cli",
                command,
                "--port",
                str(self.port),
                *options,
            ],
            env=self.env,
            cwd=self.project,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        self.addCleanup(self.stop, process)
        return process

    def stop(self, process):
        if process.poll() is None:
            process.terminate()
        try:
            output, _ = process.communicate(timeout=7)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            self.fail("Server did not stop")
        return output

    def ready(self, process, access=Access.READ):
        with httpx.Client(trust_env=False, timeout=2) as client:
            for _ in range(150):
                if process.poll() is not None:
                    self.fail(self.stop(process))
                if (self.project / "ready").exists():
                    url = f"http://127.0.0.1:{self.port}/mcp"
                    self.assertEqual(client.get(url).status_code, 401)
                    key = (
                        (self.home / ".config/agent-remote-mcp" / access.path.name)
                        .read_text()
                        .strip()
                    )
                    result = client.post(
                        url,
                        headers={
                            "x-api-key": key,
                            "accept": "application/json, text/event-stream",
                        },
                        json={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
                    )
                    self.assertEqual(result.headers["cache-control"], "no-store")
                    names = {t["name"] for t in result.json()["result"]["tools"]}
                    self.assertEqual(len(names), 4 if access is Access.READ else 20)
                    self.assertEqual("steer_session" in names, access is Access.CONTROL)
                    self.assertEqual("list_missions" in names, access is not Access.READ)
                    return json.loads((self.project / "args").read_text())
                time.sleep(0.03)
        self.fail("Tunnel did not start")

    def local_server(self, *flags):
        server = self.cli("serve", *flags)
        with httpx.Client(trust_env=False, timeout=2) as client:
            for _ in range(150):
                if server.poll() is not None:
                    self.fail(self.stop(server))
                try:
                    response = client.get(f"http://127.0.0.1:{self.port}/mcp")
                except httpx.ConnectError:
                    time.sleep(0.03)
                    continue
                self.assertEqual(response.status_code, 401)
                self.assertFalse((self.project / "args").exists())
                return server
        self.fail("Local server did not start")

    def configure(self, *options, answer="", success=True):
        result = subprocess.run(
            [sys.executable, "-m", "agent_remote_mcp.cli", "setup", *options],
            input=answer,
            env=self.env,
            cwd=self.project,
            timeout=8,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode == 0, success, result.stdout)
        self.assertNotIn("Traceback", result.stdout)
        self.assertNotIn("private tunnel log", result.stdout)
        self.assertNotIn("test-secret", result.stdout)
        return result.stdout

    def test_setup_once_and_serve_twice_with_the_same_oauth_url(self):
        output = self.configure(answer="MCP.Example.com\n")
        self.assertIn("https://mcp.example.com/mcp", output)
        self.assertIn("ChatGPT icon URL https://mcp.example.com/icon-512.png", output)
        self.assertIn("agent-remote serve --online", output)
        folder = self.home / ".config/agent-remote-mcp/cloudflare"
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual({p.name for p in folder.iterdir()}, {"hostname", "credentials.json"})
        for p in folder.iterdir():
            self.assertEqual(p.stat().st_mode & 0o077, 0)
        self.assertEqual(list(self.project.iterdir()), [])
        self.assertFalse((self.home / ".cloudflared").exists())
        self.configure()
        self.configure("mcp.example.com")
        self.assertEqual(
            (self.home / "steps").read_text().splitlines(), ["login", "create", "route"]
        )
        for access in [Access.READ, Access.CONTROL]:
            flags = [] if access is Access.READ else ["--allow-control"]
            proc = self.cli("serve", "--online", *flags)
            args = self.ready(proc, access)
            config = json.loads((self.project / "config").read_text())
            self.assertEqual(config["credentials-file"], str(folder / "credentials.json"))
            self.assertEqual(config["tunnel"], "86904e90-e882-4267-8a14-614cb24779a7")
            ingress, fallback = config["ingress"]
            self.assertEqual(ingress["hostname"], "mcp.example.com")
            self.assertEqual(fallback, {"service": "http_status:404"})
            self.assertRegex("/login", ingress["path"])
            self.assertNotRegex("/private", ingress["path"])
            with httpx.Client(base_url=f"http://127.0.0.1:{self.port}", trust_env=False) as client:
                self.assertEqual(client.get("/mcp").status_code, 401)
                self.assertEqual(
                    client.get("/.well-known/oauth-authorization-server").json()["issuer"],
                    "https://mcp.example.com/",
                )
            output = self.stop(proc)
            self.assertEqual(proc.returncode, 0, output)
            self.assertIn("https://mcp.example.com/mcp", output)
            self.assertEqual(
                output.count("ChatGPT icon URL https://mcp.example.com/icon-512.png"), 1
            )
            self.assertNotIn("trycloudflare", output)
            self.assertNotIn("test-secret", output)
            self.assertFalse(Path(args[2]).exists())
            (self.project / "stopped").unlink()
            (self.project / "ready").unlink()
        self.assertEqual(
            (self.home / "steps").read_text().splitlines(), ["login", "create", "route"]
        )

    def test_local_agent_notifies_through_server_environment(self):
        config = self.home / ".config/agent-remote-mcp/notifications.toml"
        config.parent.mkdir(parents=True)
        receipt = self.home / "receipt"
        script = self.home / "record.py"
        script.write_text(
            "import json, os, sys\nfrom pathlib import Path\n"
            "Path(sys.argv[1]).write_text(json.dumps([os.environ['EXAMPLE'],sys.argv[2:],sys.stdin.read()]))"
        )
        argv = [sys.executable, str(script), str(receipt), "{title}"]
        config.write_text(
            '[[notifiers]]\ntype="command"\nallow_manual=true\nargv=' + json.dumps(argv)
        )
        config.chmod(0o600)
        self.env["EXAMPLE"] = "server only"
        process = self.local_server("--allow-control")
        del self.env["EXAMPLE"]
        command = [sys.executable, "-m", "agent_remote_mcp.cli", "notify", "--port", str(self.port)]
        message = "Please review {title} before continuing."
        for flags in ([], ["--allow-control"]):
            result = subprocess.run(
                [*command, *flags, "--title", "Action needed"],
                check=False,
                input=message + "\n",
                env=self.env,
                cwd=self.project,
                text=True,
                capture_output=True,
                timeout=10,
            )
            self.assertNotIn(message, result.stdout + result.stderr)
            if not flags:
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(receipt.exists())
            else:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    json.loads(receipt.read_text()), ["server only", ["Action needed"], message]
                )
        output = self.stop(process)
        self.assertIn("notify_user completed", output)
        self.assertNotIn(message, output)

    def test_decision_round_trip_without_terminal_input(self):
        directory = self.home / ".config/agent-remote-mcp"
        directory.mkdir(parents=True)
        config = directory / "notifications.toml"
        receipt = self.home / "alerts"
        argv = [
            sys.executable,
            "-c",
            "import sys; open(sys.argv[1],'a').write(sys.stdin.read()+'\\n')",
            str(receipt),
        ]
        config.write_text(
            '[[notifiers]]\ntype="command"\nallow_manual=true\nargv=' + json.dumps(argv)
        )
        config.chmod(0o600)
        surface = "00000000-0000-4000-8000-000000000002"
        uid = "00000000-0000-4000-8000-000000000001"
        script = f"""#!{sys.executable}
import json,sys
from pathlib import Path
surface={surface!r}
uid={uid!r}
cwd={str(self.project)!r}
args=sys.argv[1:3]
if args==['sessions','list']:
    result={{'sessions':[dict(agent='codex',cwd=cwd,session_id=uid,surface_id=surface,
        stored_pid_exists=True,agent_lifecycle='idle')]}}
elif args==['tree','--all']:
    tab=dict(id=surface,type='terminal')
    result=dict(windows=[dict(workspaces=[dict(panes=[dict(surfaces=[tab])])])])
elif args==['rpc','surface.input_state']:
    result=dict(surface_id=surface,terminal=True,agent=True,state='draft',blocks_typing=True)
elif args==['api','snapshot']:
    agent=dict(agent='codex',agent_status='blocked',cwd=cwd,tab_id='w1:t1',
        pane_id=surface,terminal_id='term_demo',workspace_id='w1',agent_session_id=uid)
    result=dict(result=dict(snapshot=dict(agents=[agent],
        tabs=[dict(tab_id='w1:t1',label='Notes',number=1)],
        workspaces=[dict(workspace_id='w1',label='Example')])))
else:
    Path('unexpected-input').touch()
    sys.exit(1)
print(json.dumps(result))
"""
        for adapter, variable in (("cmux", "CMUX_SURFACE_ID"), ("herdr", "HERDR_PANE_ID")):
            with self.subTest(adapter=adapter):
                stub = self.home / adapter
                stub.write_text(script)
                stub.chmod(0o700)
                server = self.local_server("--allow-control", "--adapter", adapter)
                key = (directory / Access.CONTROL.path.name).read_text().strip()
                headers = {"x-api-key": key, "accept": "application/json, text/event-stream"}
                with httpx.Client(headers=headers, trust_env=False) as client:

                    def call(name, **arguments):
                        response = client.post(
                            f"http://127.0.0.1:{self.port}/mcp",
                            json={
                                "jsonrpc": "2.0",
                                "method": "tools/call",
                                "id": 1,
                                "params": {"name": name, "arguments": arguments},
                            },
                        )
                        return response.json()["result"]["structuredContent"]

                    process = subprocess.Popen(
                        [
                            sys.executable,
                            "-m",
                            "agent_remote_mcp.cli",
                            "decide",
                            "--allow-control",
                            "--port",
                            str(self.port),
                        ],
                        env={**self.env, variable: surface},
                        cwd=self.project,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    self.addCleanup(self.stop, process)
                    assert process.stdin
                    process.stdin.write(
                        json.dumps({"question": "Which format?", "options": ["Text", "JSON"]})
                    )
                    process.stdin.close()
                    process.stdin = None
                    for _ in range(100):
                        if process.poll() is not None:
                            self.fail(process.communicate()[1])
                        rows = call("list_decisions")["decisions"]
                        if rows and rows[0]["notification"] == "command_completed":
                            break
                        time.sleep(0.03)
                    (decision,) = rows
                    self.assertEqual(decision["session_id"], "codex/" + uid)
                    self.assertNotIn("token", decision)
                    (brief,) = call("what_needs_me")["items"]
                    self.assertEqual(
                        (brief["id"], brief["next"]), (decision["id"], "answer_decision")
                    )
                    self.assertNotIn("token", brief)
                    (session,) = call("list_sessions", state="needs_input")["sessions"]
                    self.assertFalse(session["can_send"] or session["can_interrupt"])
                    if adapter == "herdr":
                        self.assertEqual(
                            (session["title"], session["workspace"]), ("Notes", "Example")
                        )
                        self.stop(process)
                        flags = ("--allow-control", "--resume", decision["id"], "--session-id")
                        wrong = self.cli("decide", *flags, "codex/other")
                        output, _ = wrong.communicate(timeout=5)
                        self.assertNotEqual(wrong.returncode, 0)
                        self.assertNotIn(key, output)
                        process = self.cli("decide", *flags, session["id"])
                    confirmed = call("answer_decision", id=decision["id"], answer="Text")
                    self.assertIn(confirmed["status"], ("delivered", "read"))
                    output, err = process.communicate(timeout=5)
                    self.assertEqual(process.returncode, 0, err)
                    self.assertEqual(
                        json.loads(output.splitlines()[-1]),
                        {"id": decision["id"], "answer": "Text", "needs_local_presence": False},
                    )
                    self.assertNotIn(key, output + (err or ""))
                    self.assertEqual(call("list_decisions")["count"], 0)
                    self.assertEqual(
                        call("list_decisions", include_read=True)["decisions"][-1]["status"], "read"
                    )
                    self.assertFalse((self.project / "unexpected-input").exists())
                self.stop(server)
        self.assertEqual(receipt.read_text().splitlines(), ["Which format?"] * 2)

    def test_control_hints_update_over_http_after_restart(self):
        flags = ("--allow-control", "--oauth-hostname", "mcp.example.com")
        server = self.local_server(*flags)
        directory = self.home / ".config/agent-remote-mcp"
        key = (directory / Access.CONTROL.path.name).read_text().strip()
        headers = {
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
        }
        with httpx.Client(headers=headers, trust_env=False) as client:

            def tools():
                response = client.post(
                    f"http://127.0.0.1:{self.port}/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-store")
                return {tool["name"]: tool for tool in response.json()["result"]["tools"]}

            before = tools()
            self.stop(server)
            config = directory / "spawn.toml"
            config.write_text(
                "".join(f"[{a}]\nskip_permissions = true\n" for a in ("claude", "codex", "agy"))
            )
            config.chmod(0o600)
            self.local_server(*flags)
            after = tools()

        for name in (
            "ask_session",
            "send_message",
            "steer_session",
            "spawn_agent",
            "interrupt_session",
            "answer_decision",
            "follow_up",
            "ask_helper",
        ):
            self.assertIs(before[name]["annotations"]["destructiveHint"], True)
            self.assertIs(after[name]["annotations"]["destructiveHint"], False)
            self.assertIs(after[name]["annotations"]["readOnlyHint"], False)
            before[name]["annotations"]["destructiveHint"] = False
        self.assertEqual(before, after)

    def test_oauth_tool_discovery_survives_a_process_restart(self):
        hostname = "mcp.example.com"
        origin = "https://" + hostname
        resource = origin + "/mcp"
        callback = "https://chatgpt.com/connector_platform_oauth_redirect"
        first = self.local_server("--oauth-hostname", hostname)
        key = (self.home / ".config/agent-remote-mcp/read-only-key").read_text().strip()
        with httpx.Client(base_url=f"http://127.0.0.1:{self.port}", trust_env=False) as client:
            registration = client.post(
                "/register",
                json={
                    "redirect_uris": [callback],
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "client_name": "Test client",
                },
            )
            client_id = registration.json()["client_id"]
            verifier = secrets.token_urlsafe(48)
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                .decode()
                .rstrip("=")
            )
            authorization = client.get(
                "/authorize",
                params={
                    "client_id": client_id,
                    "response_type": "code",
                    "redirect_uri": callback,
                    "resource": resource,
                    "code_challenge_method": "S256",
                    "code_challenge": challenge,
                    "scope": "mcp:read",
                    "state": "test",
                },
            )
            handle = parse_qs(urlsplit(authorization.headers["location"]).query)["request"][0]
            approved = client.post(
                "/login",
                headers={"Origin": origin, "Cookie": f"__Host-agent-remote={handle}"},
                data={"request": handle, "key": key, "decision": "approve"},
            )
            code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
            grant = client.post(
                "/token",
                data={
                    "client_id": client_id,
                    "grant_type": "authorization_code",
                    "code": code,
                    "resource": resource,
                    "code_verifier": verifier,
                    "redirect_uri": callback,
                },
            ).json()

            def tools(token):
                response = client.post(
                    "/mcp",
                    headers={
                        "Authorization": "Bearer " + token,
                        "Accept": "application/json, text/event-stream",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                self.assertEqual(response.status_code, 200)
                return response.json()["result"]["tools"]

            before = tools(grant["access_token"])
            self.assertEqual(len(before), 4)
            self.stop(first)
            self.local_server("--oauth-hostname", hostname)
            self.assertEqual(tools(grant["access_token"]), before)
            refreshed = client.post(
                "/token",
                data={
                    "client_id": client_id,
                    "grant_type": "refresh_token",
                    "resource": resource,
                    "refresh_token": grant["refresh_token"],
                },
            ).json()
            self.assertEqual(tools(refreshed["access_token"]), before)
            self.assertNotEqual(refreshed["refresh_token"], grant["refresh_token"])

    def test_setup_resumes_after_dns_error_and_never_falls_back_to_quick(self):
        self.env["TUNNEL_FORCE_PROVISIONING_DNS"] = "true"
        self.env["DNS_CONFLICT"] = "1"
        self.assertIn("Cannot route", self.configure("taken.example.com", success=False))
        proc = self.cli("serve", "--online")
        self.assertIn("Incomplete Cloudflare setup", proc.communicate(timeout=7)[0])
        self.assertFalse((self.project / "args").exists())
        del self.env["DNS_CONFLICT"]
        self.configure("new.example.com", "--origin-cert", str(self.token))
        self.configure("--repair", "--origin-cert", str(self.token))
        self.assertEqual(
            (self.home / "steps").read_text().splitlines(),
            ["login", "create", "route", "route", "route"],
        )
        self.env["WRONG_ZONE"] = "1"
        self.assertIn("did not confirm", self.configure("other.example.com", success=False))
        self.assertIn("https://new.example.com/mcp", self.configure())

    def test_setup_checks_private_files_before_publication(self):
        for host in ("https://mcp.example.com/mcp", "*.example.com", "example.com", "127.0.0.1"):
            self.configure(host, success=False)
        self.token.chmod(0o644)
        self.configure("mcp.example.com", "--origin-cert", str(self.token), success=False)
        self.assertFalse((self.home / "steps").exists())
        self.configure("mcp.example.com")
        folder = self.home / ".config/agent-remote-mcp/cloudflare"
        credentials = folder / "credentials.json"
        credentials.chmod(0o644)
        self.assertIn("private", self.cli("serve", "--online").communicate(timeout=7)[0])
        credentials.unlink()
        credentials.symlink_to(self.token)
        self.assertIn("private", self.cli("serve", "--online").communicate(timeout=7)[0])
        self.assertFalse((self.project / "args").exists())
        self.local_server()

    def test_setup_login_failure_stops_before_tunnel_creation(self):
        self.env["LOGIN_FAILED"] = "1"
        self.assertIn("login failed", self.configure("mcp.example.com", success=False))
        self.assertEqual((self.home / "steps").read_text().splitlines(), ["login"])
        self.stub.unlink()
        self.assertIn("Install cloudflared", self.configure("mcp.example.com", success=False))

    def test_stopping_share_leaves_existing_server_running(self):
        server = self.local_server("--read-only")
        tunnel = self.cli("share")
        self.ready(tunnel)
        output = self.stop(tunnel)
        self.assertEqual(tunnel.returncode, 0, output)
        self.assertNotIn("Traceback", output)
        self.assertTrue((self.project / "stopped").exists())
        self.assertIsNone(server.poll())

    def test_local_only_server_cannot_be_shared(self):
        self.local_server()
        for flags in [(), ("--allow-control",)]:
            tunnel = self.cli("share", *flags)
            output = tunnel.communicate(timeout=7)[0]
            self.assertNotEqual(tunnel.returncode, 0)
            self.assertIn("Refusing", output)
            self.assertFalse((self.project / "args").exists())

    def test_sharing_control_requires_explicit_permission_on_both_commands(self):
        self.local_server("--allow-control")
        denied = self.cli("share")
        self.assertIn("Refusing", denied.communicate(timeout=7)[0])
        self.assertFalse((self.project / "args").exists())
        tunnel = self.cli("share", "--allow-control")
        self.ready(tunnel, Access.CONTROL)

    def test_online_control_requires_its_own_key(self):
        process = self.cli("serve", "--online", "--allow-control")
        self.ready(process, Access.CONTROL)
        output = self.stop(process)
        self.assertIn("agent-remote key --allow-control", output)
        directory = self.home / ".config/agent-remote-mcp"
        self.assertNotIn((directory / "allow-control-key").read_text().strip(), output)
        self.assertFalse((directory / "read-only-key").exists())
        self.assertFalse((directory / "api-key").exists())

    def test_readiness_probe_is_anonymous_and_waits_for_authentication(self):
        with (
            patch("agent_remote_mcp.sharing.HTTPSConnection") as conn,
            patch("asyncio.sleep"),
            redirect_stdout(StringIO()) as out,
        ):
            response = conn.return_value.getresponse.return_value
            response.status = 401
            response.getheader.side_effect = {
                "WWW-Authenticate": CHALLENGE,
                ACCESS_HEADER: "read-only",
            }.get
            conn.return_value.request.side_effect = [OSError(), None]
            asyncio.run(verify_public("sample.trycloudflare.com", Access.READ))
            self.assertIn("Ready.", out.getvalue())
            self.assertEqual(
                out.getvalue().splitlines()[-1],
                "https://claude.ai/customize/connectors?modal=add-custom-connector"
                "&connectorName=Agent+Remote+MCP&connectorUrl=https%3A%2F%2Fsample.trycloudflare.com%2Fmcp",
            )
            self.assertEqual(conn.return_value.request.call_count, 2)
            conn.return_value.request.assert_called_with("GET", "/mcp")

    def test_public_probe_stops_tunnel_if_anonymous_access_succeeds(self):
        self.local_server("--read-only")
        with (
            chdir(self.project),
            patch.dict(os.environ, {**self.env, "REGISTER": "1"}),
            patch("agent_remote_mcp.sharing.HTTPSConnection") as conn,
            patch("asyncio.sleep"),
            redirect_stdout(StringIO()) as out,
            redirect_stderr(StringIO()),
        ):
            conn.return_value.getresponse.return_value.status = 200
            with self.assertRaisesRegex(ValueError, "anonymous"):
                asyncio.run(asyncio.wait_for(share(self.port), timeout=6))
            self.assertNotIn("claude.ai", out.getvalue())
            self.assertEqual(conn.return_value.request.call_count, 1)
            self.assertTrue((self.project / "stopped").is_file())

    def test_standalone_share_closes_when_server_disappears(self):
        server = self.local_server("--read-only")
        tunnel = self.cli("share", "--tunnel-token-file", str(self.token))
        self.ready(tunnel)
        self.stop(server)
        output = tunnel.communicate(timeout=8)[0]
        self.assertNotEqual(tunnel.returncode, 0)
        self.assertIn("No local MCP server", output)
        self.assertTrue((self.project / "stopped").exists())

    def test_missing_cloudflared_reports_an_error(self):
        self.stub.unlink()
        process = self.cli("serve", "--online", "--read-only")
        output = process.communicate(timeout=7)[0]
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("Install cloudflared", output)
        self.assertNotIn("Traceback", output)

    def test_online_defaults_to_cloudflare_and_cleans_up(self):
        process = self.cli("serve", "--online")
        args = self.ready(process)
        host = f"127.0.0.1:{self.port}"
        self.assertEqual(args[0:2], ["tunnel", "--config"])
        self.assertTrue(Path(args[2]).is_file())
        self.assertEqual(args[3:], ["--url", "http://" + host, "--http-host-header", host])
        with httpx.Client(base_url=f"http://{host}", trust_env=False) as client:
            self.assertEqual(client.get("/icon-512.png").headers["content-type"], "image/png")
            self.assertEqual(client.head("/icon-512.png").status_code, 200)
            for path in ["/mcp", "/icon-512.png/extra", "/icon.svg", "/login"]:
                self.assertEqual(client.get(path).status_code, 401)
            self.assertEqual(client.post("/icon-512.png").status_code, 401)
        process.send_signal(signal.SIGINT)
        output = process.communicate(timeout=7)[0]
        self.assertEqual(process.returncode, 0, output)
        self.assertIn("https://example-test.trycloudflare.com/mcp", output)
        self.assertIn(
            "ChatGPT icon URL https://example-test.trycloudflare.com/icon-512.png", output
        )
        self.assertNotIn("claude.ai", output)
        self.assertNotIn("private tunnel log", output)
        self.assertIn("agent-remote key --read-only", output)
        key = (self.home / ".config/agent-remote-mcp/read-only-key").read_text().strip()
        self.assertNotIn(key, output)
        self.assertTrue((self.project / "stopped").exists())

    def test_named_tunnel_uses_private_file_and_follows_server_shutdown(self):
        process = self.cli(
            "serve", "--online", "--read-only", "--tunnel-token-file", str(self.token)
        )
        args = self.ready(process)
        self.assertEqual(args[3:], ["run", "--token-file", str(self.token)])
        output = self.stop(process)
        self.assertEqual(process.returncode, 0, output)
        self.assertNotIn("named-test-credential", str(args) + output)
        self.assertNotIn("unexpected-secret", output)
        self.assertNotIn("trycloudflare.com", output)
        self.assertIn('claude mcp add --web "Agent Remote MCP" https://YOUR-HOSTNAME/mcp', output)
        self.assertTrue((self.project / "stopped").exists())

    def test_invalid_modes_never_start_tunnel(self):
        for flags in [
            ("--online", "--read-only", "--allow-control"),
            ("--vpn", "tailscale", "--online"),
            ("--vpn", ""),
            ("--vpn", "0.0.0.0"),
            ("--tunnel-token-file", str(self.token)),
            ("--vpn", "tailscale"),
        ]:
            with self.subTest(flags=flags):
                process = self.cli("serve", *flags)
                output = process.communicate(timeout=6)[0]
                self.assertNotEqual(process.returncode, 0, output)
                self.assertFalse((self.project / "args").exists())

    def test_local_tunnel_restricts_host_path_and_origin(self):
        self.local_server("--allow-control")
        tunnel_id = "86904e90-e882-4267-8a14-614cb24779a7"
        self.token.write_text(json.dumps({"TunnelID": tunnel_id, "TunnelSecret": "secret-value"}))
        tunnel = self.cli(
            "share",
            "--allow-control",
            "--tunnel-credentials",
            str(self.token),
            "--hostname",
            "mcp.example.com",
        )
        args = self.ready(tunnel, Access.CONTROL)
        self.assertEqual(args[-1], "run")
        config = json.loads((self.project / "config").read_text())
        self.assertEqual(config["tunnel"], tunnel_id)
        self.assertEqual(config["credentials-file"], str(self.token))
        self.assertTrue(config["metrics"].startswith("127.0.0.1:"))
        host = f"127.0.0.1:{self.port}"
        self.assertEqual(
            config["ingress"],
            [
                {
                    "hostname": "mcp.example.com",
                    "path": "^/mcp$",
                    "service": f"http://{host}",
                    "originRequest": {"httpHostHeader": host},
                },
                {"service": "http_status:404"},
            ],
        )
        output = self.stop(tunnel)
        self.assertIn("https://mcp.example.com/mcp", output)
        self.assertNotIn("icon-512.png", output)
        self.assertNotIn("secret-value", output + str(args) + str(config))
        self.assertFalse(Path(args[2]).exists())

    def test_oauth_tunnel_uses_only_its_issuer_and_exact_paths(self):
        server = self.local_server("--oauth-hostname", "mcp.example.com")
        self.token.write_text(json.dumps({"TunnelID": "86904e90-e882-4267-8a14-614cb24779a7"}))
        flags = ("--tunnel-credentials", str(self.token), "--hostname")
        wrong = self.cli("share", *flags, "wrong.example.com")
        self.assertIn("must match", wrong.communicate(timeout=7)[0])
        tunnel = self.cli("share", *flags, "mcp.example.com")
        for _ in range(150):
            if (self.project / "config").is_file() or tunnel.poll() is not None:
                break
            time.sleep(0.03)
        config = json.loads((self.project / "config").read_text())
        pattern = config["ingress"][0]["path"]
        key = (self.home / ".config/agent-remote-mcp/read-only-key").read_text().strip()
        with httpx.Client(base_url=f"http://127.0.0.1:{self.port}", trust_env=False) as client:
            response = client.post(
                "/mcp",
                headers={
                    "X-API-Key": key,
                    "Accept": "application/json, text/event-stream",
                    "X-Forwarded-Host": "untrusted.example",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
            )
            default, *icons = response.json()["result"]["serverInfo"]["icons"]
            self.assertEqual(default["sizes"], ["64x64"])
            self.assertEqual(default["mimeType"], "image/png")
            prefix, data = default["src"].split(",", 1)
            self.assertEqual(prefix, "data:image/png;base64")
            self.assertEqual(
                base64.b64decode(data, validate=True), client.get("/icon-64.png").content
            )
            self.assertEqual({i["sizes"][0] for i in icons}, {"32x32", "192x192", "512x512"})
            for icon in icons:
                self.assertEqual(icon["mimeType"], "image/png")
                self.assertTrue(icon["src"].startswith("https://mcp.example.com/"))
                path = icon["src"].removeprefix("https://mcp.example.com")
                self.assertRegex(path, pattern)
                image = client.get(path)
                self.assertEqual(image.status_code, 200)
                self.assertEqual(image.headers["content-type"], icon["mimeType"])
        for path in [
            "/mcp",
            "/icon-64.png",
            "/icon.svg",
            "/favicon.ico",
            "/apple-touch-icon.png",
            "/token",
            "/authorize",
            "/register",
            "/revoke",
            "/login",
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-authorization-server",
        ]:
            self.assertRegex(path, pattern)
        for path in [
            "/",
            "/login/other",
            "/token/test",
            "/.well-known/other",
            "/mcp/private",
            "/icon-128.png",
            "/iconXsvg",
            "/icons/icon.svg",
        ]:
            self.assertNotRegex(path, pattern)
        self.assertEqual(config["ingress"][1], {"service": "http_status:404"})
        for process in (tunnel, server):
            output = self.stop(process)
            self.assertIn(
                "Public MCP URL https://mcp.example.com/mcp\nChatGPT icon URL https://mcp.example.com/icon-512.png",
                output,
            )

    def test_local_tunnel_never_falls_back_to_quick_tunnel(self):
        self.local_server("--read-only")
        credentials = ("--tunnel-credentials", str(self.token))
        for flags in [
            credentials,
            ("--hostname", "mcp.example.com"),
            (*credentials, "--hostname", "*.example.com"),
            (*credentials, "--hostname", "mcp.example.com/path"),
            (*credentials, "--hostname", "mcp.example.com", "--tunnel-token-file", str(self.token)),
            (*credentials, "--hostname", "mcp.example.com"),
        ]:
            with self.subTest(flags=flags):
                tunnel = self.cli("share", *flags)
                output = tunnel.communicate(timeout=6)[0]
                self.assertNotEqual(tunnel.returncode, 0)
                self.assertNotIn("named-test-credential", output)
                self.assertFalse((self.project / "args").exists())

    def test_readiness_uses_only_the_local_metrics_endpoint(self):
        with patch("agent_remote_mcp.sharing.HTTPConnection") as conn:
            response = conn.return_value.getresponse.return_value
            response.status = 503
            self.assertFalse(tunnel_ready(5001))
            conn.assert_called_once_with("127.0.0.1", 5001, timeout=2)
            conn.return_value.request.assert_called_once_with("GET", "/ready")
            response.status = 200
            self.assertTrue(tunnel_ready(5001))
            conn.return_value.request.side_effect = TimeoutError()
            self.assertFalse(tunnel_ready(5001))
            self.assertEqual(conn.return_value.close.call_count, 3)

    def test_unhealthy_tunnel_exits_after_consecutive_failures_and_leaves_origin_up(self):
        server = self.local_server("--read-only")
        self.token.write_text('{"TunnelID":"86904e90-e882-4267-8a14-614cb24779a7"}')
        outcomes = [False] * 19 + [True] + [False] * 20
        wait = asyncio.wait

        async def short_wait(tasks, timeout):
            return await wait(tasks, timeout=0.01)

        with (
            chdir(self.project),
            patch.dict(os.environ, self.env),
            patch("asyncio.wait", short_wait),
            patch("agent_remote_mcp.sharing.tunnel_ready", side_effect=outcomes) as ready,
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            with self.assertRaisesRegex(ValueError, "offline"):
                asyncio.run(share_named(self.port, Access.READ, self.token, "mcp.example.com"))
            self.assertEqual(ready.call_count, len(outcomes))
            self.assertTrue((self.project / "stopped").exists())
            self.assertIsNone(server.poll())

    def test_failed_start_never_attaches_to_occupied_port(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", self.port))
            listener.listen()
            process = self.cli("serve", "--online")
            output = process.communicate(timeout=6)[0]
            self.assertNotEqual(process.returncode, 0, output)
            self.assertFalse((self.project / "args").exists())

    def test_tunnel_failure_stops_online_mode(self):
        self.env["FAIL"] = "1"
        process = self.cli("serve", "--online")
        output = process.communicate(timeout=8)[0]
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("cloudflared stopped (exit 7)", output)
        self.assertNotIn("private tunnel log", output)
        self.assertNotIn("Traceback", output)

    def test_publicly_readable_or_symlinked_token_is_rejected(self):
        self.token.chmod(0o644)
        with self.assertRaises(ValueError):
            cloudflare_command(self.port, self.token)
        self.token.chmod(0o600)
        link = self.home / "other"
        link.symlink_to(self.token)
        with self.assertRaises(ValueError):
            cloudflare_command(self.port, link)

    def test_preflight_rejects_unprotected_service(self):
        with (
            patch("agent_remote_mcp.sharing.HTTPConnection") as conn,
            patch("asyncio.create_subprocess_exec") as launch,
        ):
            conn.return_value.getresponse.return_value.status = 200
            with self.assertRaisesRegex(ValueError, "Refusing"):
                asyncio.run(share(self.port))
            launch.assert_not_called()
