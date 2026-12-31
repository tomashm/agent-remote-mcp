"""Run coding agents through MCP with or without a terminal multiplexer."""

import argparse
import asyncio
import json
import os
import shutil
import signal
import sys
import time
from collections import Counter
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from . import SERVER_NAME, hooks
from .backend import Adapter
from .branding import public_urls
from .http import Access, load_key, read_key
from .local import cmux_path
from .projects import projects
from .sessions import Sessions, discover
from .sharing import authority, requires_key, serve_online, share, share_named, vpn_address

DEFAULT_PORT = 8377


def terminate(signum: int, frame: object) -> None:
    # Uvicorn replays termination signals after shutdown. Unwind the CLI's cleanup block.
    raise SystemExit(0)


def live_projects(adapter: Adapter | None) -> list[Path]:
    base = (Path.home() / "projects").resolve()
    paths = set()
    sessions, warnings = discover(adapter)
    for warning in warnings:
        print(warning, file=sys.stderr)
    for session in sessions:
        cwd = session.cwd
        if not cwd.is_dir() or base not in cwd.parents:
            continue
        repo = next(
            (p for p in [cwd, *cwd.parents] if base in p.parents and (p / ".git").exists()), cwd
        )
        paths.add(repo)
    return sorted(paths)


def http_options(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="MCP port (default %(default)s)."
    )
    command.add_argument(
        "--tunnel-token-file",
        type=Path,
        metavar="FILE",
        help="Use a named Cloudflare Tunnel with this token file instead of a temporary URL.",
    )


def permissions(command: argparse.ArgumentParser) -> None:
    group = command.add_mutually_exclusive_group()
    group.add_argument(
        "--read-only",
        dest="access",
        action="store_const",
        const=Access.READ,
        help="Use inspection tools only (default for remote access).",
    )
    group.add_argument(
        "--allow-control",
        dest="access",
        action="store_const",
        const=Access.CONTROL,
        help="Use the separate control key to send, interrupt and launch agents.",
    )


def local_tool(port: int, access: Access, name: str, arguments: dict) -> dict:
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    # The first request can include a bounded chief review followed by a notification.
    conn = HTTPConnection("127.0.0.1", port, timeout=45 if name == "request_decision" else 15)
    try:
        if not requires_key(HTTPConnection("127.0.0.1", port, timeout=3), access):
            raise ValueError("Check the local server port and --allow-control setting.")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {read_key(access.path)}",
        }
        conn.request("POST", "/mcp", json.dumps(request, ensure_ascii=False).encode(), headers)
        response = conn.getresponse()
        if response.status == 200:
            result = json.loads(response.read(131072)).get("result", {})
            data = result.get("structuredContent")
            if not result.get("isError") and isinstance(data, dict):
                return data
        if response.status >= 500:
            raise ConnectionError
    except (HTTPException, OSError, json.JSONDecodeError, AttributeError):
        raise ConnectionError(f"Cannot confirm {name} with the local server.") from None
    finally:
        conn.close()
    raise ValueError(f"{name} failed. Check the arguments and local server configuration.")


def notify(
    port: int, access: Access, title: str, message: str, session_id: str | None = None
) -> None:
    data = {"title": title, "message": message}
    if session_id:
        data["session_id"] = session_id
    else:
        try:
            data["session_id"] = local_session()
        except ValueError:
            pass
    result = local_tool(port, access, "notify_user", data)
    if result.get("command_completed") is True:
        return
    raise ValueError("Notification failed. Check the message, allow_manual and the server log.")


def local_session() -> str:
    for variable, prefix in (
        ("AGENT_REMOTE_SESSION_ID", ""),
        ("HERDR_PANE_ID", "herdr:"),
        ("CMUX_SURFACE_ID", "cmux:"),
        ("CODEX_THREAD_ID", "codex/"),
        ("CLAUDE_CODE_SESSION_ID", "claude/"),
    ):
        if value := os.getenv(variable):
            return prefix + value
    raise ValueError("Supply --session-id with the exact live session ID.")


def decision_request(port: int, access: Access, session_id: str) -> dict:
    request = json.loads(sys.stdin.read(65537))
    fields = {"question", "options", "recommendation", "needs_local_presence", "details"}
    if not isinstance(request, dict) or request.keys() - fields:
        raise ValueError("Provide one decision request as a JSON object on stdin.")
    request["session_id"] = session_id
    request.setdefault("options", [])
    return local_tool(port, access, "request_decision", request)


def decide(port: int, access: Access, session_id: str, resume: str | None) -> None:
    """Keep the pickup token local. Only print the answer to the requesting agent."""
    if resume:
        # Only the local owner can recover a ticket. Never recover by reusable pane ID.
        from .decisions import database

        with database() as db:
            row = db.execute(
                """SELECT id,session AS session_id,token,notification FROM decisions
                   WHERE id=? AND session=? AND acknowledged IS NULL""",
                (resume, session_id),
            ).fetchone()
            if row is None:
                raise ValueError("No unacknowledged decision for that ID and exact --session-id.")
            ticket = dict(row)
    else:
        ticket = decision_request(port, access, session_id)
    print(
        f"Decision {ticket['id']} for {ticket['session_id']}, notification {ticket['notification']}",
        file=sys.stderr,
        flush=True,
    )
    pickup = {"id": ticket["id"], "token": ticket["token"], "timeout_seconds": 10}
    retries = 0
    while True:
        try:
            result = local_tool(port, access, "wait_for_decision", pickup)
        except ConnectionError:
            # A restart can interrupt a poll. Only retry calls with an existing ticket.
            if retries >= 10:
                raise
            retries += 1
            time.sleep(1)
            continue
        retries = 0
        if pickup.get("acknowledge"):
            return
        if result["answer"] is not None:
            answer = {key: result[key] for key in ("id", "answer", "needs_local_presence")}
            if "answered_by" in result:
                answer["answered_by"] = result["answered_by"]
            print(json.dumps(answer, ensure_ascii=False), flush=True)
            pickup["acknowledge"] = True


def main() -> None:
    parser = argparse.ArgumentParser(prog="agent-remote", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser(
        "setup", help="Set up a persistent Cloudflare URL for serve --online"
    )
    setup.add_argument("hostname", nargs="?", help="Unused hostname on your Cloudflare domain.")
    setup.add_argument(
        "--origin-cert",
        type=Path,
        metavar="FILE",
        help="Use a private cloudflared cert.pem for this domain instead of signing in.",
    )
    setup.add_argument(
        "--repair",
        action="store_true",
        help="Reapply the DNS route for the saved tunnel without overwriting existing records.",
    )
    clients = commands.add_parser("oauth-clients", help="List approved OAuth clients or revoke one")
    clients.add_argument(
        "--revoke", metavar="CLIENT_ID", help="Forget the client and invalidate its tokens."
    )
    key = commands.add_parser("key", help="Print the private HTTP API key for the selected access")
    permissions(key)
    key.add_argument("--rotate", action="store_true", help="Revoke this key and print a new one.")
    alert = commands.add_parser("notify", help="Send an immediate alert from stdin via local MCP")
    alert.add_argument("--title", default=SERVER_NAME)
    alert.add_argument("--session-id", help="Associate an alert with this exact session.")
    decision = commands.add_parser(
        "decide", help="Ask for a decision from JSON on stdin and wait for the answer"
    )
    decision.add_argument(
        "--resume", metavar="ID", help="Resume waiting with an exact --session-id."
    )
    decision.add_argument(
        "--session-id", help="Exact session ID if unavailable in the environment."
    )
    for local in (alert, decision):
        local.add_argument("--port", type=int, default=DEFAULT_PORT)
        local.add_argument(
            "--allow-control", action="store_true", help="Use the server's control key."
        )
    hook = commands.add_parser("hook", help="Record a native lifecycle event from stdin")
    hook.add_argument("agent", choices=["agy", "codex", "claude"])
    tunnel = commands.add_parser(
        "share", help="Share an existing local server through Cloudflare Tunnel"
    )
    http_options(tunnel)
    permissions(tunnel)
    tunnel.add_argument(
        "--tunnel-credentials",
        type=Path,
        metavar="JSON",
        help="Use a locally managed Cloudflare Tunnel with --hostname.",
    )
    tunnel.add_argument("--hostname", help="Public DNS name for --tunnel-credentials.")
    for name, help_text in (
        ("doctor", "Check programs and count live agents without sending messages"),
        ("stdio", "Run a local MCP server over stdin and stdout"),
        ("serve", "Serve MCP locally, online via Cloudflare or on a private VPN IP"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument(
            "--adapter",
            choices=["cmux", "herdr"],
            help="Also connect existing terminal sessions. Native CLI support is always on.",
        )
        command.add_argument(
            "--project",
            type=Path,
            action="append",
            default=[],
            help="Allow a project directory. Repeat for more projects. Default is cwd.",
        )
        command.add_argument(
            "--live",
            action="store_true",
            help="Add projects with active CLI or terminal sessions under ~/projects at startup",
        )
        if name == "stdio":
            command.add_argument("--read-only", action="store_true", help="Omit all control tools")
        if name == "serve":
            http_options(command)
            permissions(command)
            command.add_argument(
                "--oauth-hostname",
                metavar="HOST",
                help="Enable OAuth at this fixed HTTPS hostname. Defaults to read-only.",
            )
            access = command.add_mutually_exclusive_group()
            access.add_argument(
                "--online",
                action="store_true",
                help="Use the fixed Cloudflare URL from setup, or a temporary one before setup.",
            )
            access.add_argument(
                "--vpn",
                metavar="IP|tailscale",
                help="Bind only to a private VPN address (Nebula, WireGuard, etc.) or use tailscale for automatic detection.",
            )
    args = parser.parse_args()
    if hasattr(args, "port") and not 1 <= args.port <= 65535:
        parser.error("Specify a port between 1 and 65535.")

    if args.command == "serve" and args.tunnel_token_file and not args.online:
        parser.error("--tunnel-token-file requires --online when starting the server.")
    if args.command == "serve" and args.oauth_hostname is not None and (args.vpn or args.online):
        parser.error("Use --oauth-hostname with a separate named tunnel or HTTPS proxy.")

    backend = None
    notifications = None
    chief = None
    missions = None
    try:
        if args.command in ("notify", "decide"):
            mode = Access.CONTROL if args.allow_control else Access.LOCAL
            if args.command == "decide":
                if args.resume is not None and (not args.resume or not args.session_id):
                    parser.error("Use --resume ID with the original --session-id.")
                decide(args.port, mode, args.session_id or local_session(), args.resume)
                return
            message = sys.stdin.read(1002).removesuffix("\n")
            if not message.strip() or len(message) > 1000:
                parser.error("Provide 1 to 1000 characters on stdin.")
            notify(args.port, mode, args.title, message, args.session_id)
            print("Notification command completed.")
            return
        if args.command == "oauth-clients":
            from .oauth import manage_clients

            manage_clients(args.revoke)
            return
        if args.command == "hook":
            hooks.record(args.agent, json.load(sys.stdin))
            return
        if args.command == "key":
            value = load_key(args.access or Access.LOCAL, rotate=args.rotate)
            print(value, end="\n" if sys.stdout.isatty() else "")
            return
        signal.signal(signal.SIGTERM, terminate)
        signal.signal(signal.SIGHUP, terminate)
        if args.command == "setup":
            from .setup import setup as configure_tunnel

            configure_tunnel(args.hostname, args.origin_cert, args.repair)
            return
        if args.command == "share":
            mode = args.access or Access.READ
            if args.tunnel_credentials is not None or args.hostname is not None:
                if not args.tunnel_credentials or not args.hostname or args.tunnel_token_file:
                    parser.error(
                        "Use --tunnel-credentials and --hostname together without --tunnel-token-file."
                    )
                asyncio.run(share_named(args.port, mode, args.tunnel_credentials, args.hostname))
            else:
                asyncio.run(share(args.port, args.tunnel_token_file, mode))
            return
        named = None
        if args.command == "serve" and args.online and not args.tunnel_token_file:
            from .setup import saved_tunnel

            named = saved_tunnel()
            if named:
                args.oauth_hostname = named.hostname
        paths = args.project + (live_projects(args.adapter) if args.live else [])
        if args.live and not paths:
            parser.error("No live projects under ~/projects. Specify --project.")
        roots = projects(paths or [Path.cwd()])
        backend = Sessions(roots, args.adapter)
        if args.command == "doctor":
            print("Native CLI with terminal adapter", args.adapter or "off")
            tools = ["git", "claude", "codex", "agy"]
            if args.adapter:
                tools.append(args.adapter)
            if args.adapter == "cmux":
                tools.append("agent-msg")
            for tool in tools:
                path = cmux_path() if tool in ("agent-msg", "cmux") else None
                print(tool, shutil.which(tool, path=path) or "unavailable")
            for tool in ("cloudflared", "tailscale"):
                print(tool, shutil.which(tool) or "unavailable", "(optional)")
            print("Projects", ", ".join(roots))
            rows, warnings = backend.list_sessions(False)
            print("Sessions", dict(Counter(s["agent"] for s in rows)))
            print("Accepting messages", sum(s["can_send"] for s in rows))
            for warning in warnings:
                print(warning, file=sys.stderr)
            return

        import uvicorn

        from .chief import Chief
        from .config import load_spawn_args
        from .http import authenticated
        from .missions import Missions
        from .notifications import Notifications, load_config
        from .server import build_server

        if args.command == "stdio":
            mode = Access.READ if args.read_only else Access.LOCAL
        else:
            host = vpn_address(args.vpn) if args.vpn is not None else "127.0.0.1"
            address = authority(host, args.port)
            remote = args.online or args.vpn is not None or args.oauth_hostname is not None
            mode = args.access or (Access.READ if remote else Access.LOCAL)
        if mode is not Access.READ:
            backend.direct.spawn_args = load_spawn_args()
            chief = Chief()
            missions = Missions(backend)
            if settings := load_config():
                notifications = Notifications(backend, settings)
        server = build_server(
            backend,
            control_http=mode is Access.CONTROL and args.command == "serve",
            read_only=mode is Access.READ,
            oauth_hostname=args.oauth_hostname if args.command == "serve" else None,
            vpn_host=address if args.command == "serve" and args.vpn is not None else None,
            notifications=notifications,
            chief=chief,
            missions=missions,
            decision_cli=(
                f"agent-remote decide --port {args.port}"
                + (" --allow-control" if mode is Access.CONTROL else "")
                if args.command == "serve" and args.vpn is None and mode is not Access.READ
                else None
            ),
        )
        if chief:
            chief.start()
        if missions:
            missions.thread.start()
        if notifications:
            notifications.thread.start()
        if args.command == "stdio":
            server.run(transport="stdio")
            return
        app = authenticated(
            server.streamable_http_app(),
            mode,
            args.oauth_hostname,
            quick_tunnel=args.online and not named and not args.tunnel_token_file,
        )
        print(
            f"Starting {SERVER_NAME} at http://{address}/mcp",
            file=sys.stderr,
            flush=True,
        )
        if args.oauth_hostname and not named:
            print(public_urls(args.oauth_hostname), flush=True)
        print(
            "Native CLI with terminal adapter", args.adapter or "off", file=sys.stderr, flush=True
        )
        print("Projects", ", ".join(roots), file=sys.stderr, flush=True)
        flag = "" if mode is Access.LOCAL else f" --{mode.value}"
        copy = " | pbcopy" if sys.platform == "darwin" else ""
        print(
            f"Access {mode.value}. Get the API key with agent-remote key{flag}{copy}",
            file=sys.stderr,
        )
        config = uvicorn.Config(
            app,
            host=host,
            port=args.port,
            proxy_headers=False,
            access_log=False,
            log_level="warning",
            ws="none",
            limit_concurrency=20,
        )
        http = uvicorn.Server(config)
        if args.online:
            asyncio.run(serve_online(http, args.port, args.tunnel_token_file, mode, named=named))
        else:
            http.run()
    except KeyboardInterrupt:
        return
    except (OSError, ValueError) as exc:
        parser.exit(1, f"agent-remote: {exc}\n")
    finally:
        if missions is not None and missions.thread.is_alive():
            missions.close()
        if chief is not None:
            chief.close()
        if notifications is not None:
            notifications.close()
        if backend is not None:
            backend.direct.close()


if __name__ == "__main__":
    main()
