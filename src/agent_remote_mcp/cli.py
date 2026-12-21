"""Run coding agents through MCP with or without a terminal multiplexer."""

import argparse
import json
import os
import shutil
import signal
import sys
from collections import Counter
from http.client import HTTPConnection
from pathlib import Path

from . import hooks
from .backend import Adapter
from .http import load_key
from .projects import projects
from .sessions import Sessions, discover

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


def share(port: int) -> None:
    target = f"127.0.0.1:{port}"
    conn = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", "/mcp")
        response = conn.getresponse()
        if (
            response.status != 401
            or response.getheader("WWW-Authenticate") != 'Bearer realm="Agent Remote MCP"'
        ):
            raise ValueError("Refusing to expose a port without Agent Remote MCP authentication.")
    finally:
        conn.close()
    print(
        "Use the generated HTTPS URL with /mcp appended. Stop the tunnel with Ctrl-C.", flush=True
    )
    os.execlp(
        "cloudflared",
        "cloudflared",
        "tunnel",
        "--config",
        str(Path(__file__).with_name("quick-tunnel.yml")),
        "--url",
        f"http://{target}",
        "--http-host-header",
        target,
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="agent-remote", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("key", help="Print the private HTTP API key for the connector")
    hook = commands.add_parser("hook", help="Record a native lifecycle event from stdin")
    hook.add_argument("agent", choices=["agy", "codex"])
    tunnel = commands.add_parser(
        "share", help="Expose a running server through a temporary public Cloudflare URL"
    )
    tunnel.add_argument("--port", type=int, default=DEFAULT_PORT)
    for name, help_text in (
        ("doctor", "Check programs and count live agents without sending messages"),
        ("stdio", "Run a local MCP server over stdin and stdout"),
        ("serve", "Run authenticated Streamable HTTP on localhost"),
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
        if name != "doctor":
            command.add_argument("--read-only", action="store_true", help="Omit all control tools")
        if name == "serve":
            command.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    if hasattr(args, "port") and not 1 <= args.port <= 65535:
        parser.error("Specify a port between 1 and 65535.")

    backend = None
    try:
        if args.command == "hook":
            hooks.record(args.agent, json.load(sys.stdin))
            return
        if args.command == "key":
            print(load_key(), end="\n" if sys.stdout.isatty() else "")
            return
        if args.command == "share":
            share(args.port)
            return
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
                print(tool, shutil.which(tool) or "unavailable")
            print("Projects", ", ".join(roots))
            rows, warnings = backend.list_sessions(False)
            print("Sessions", dict(Counter(s["agent"] for s in rows)))
            print("Accepting messages", sum(s["can_send"] for s in rows))
            for warning in warnings:
                print(warning, file=sys.stderr)
            return

        import uvicorn

        from .http import authenticated
        from .server import build_server

        signal.signal(signal.SIGTERM, terminate)
        signal.signal(signal.SIGHUP, terminate)
        server = build_server(backend, read_only=args.read_only)
        if args.command == "stdio":
            server.run(transport="stdio")
            return
        key = load_key()
        print(
            f"Agent Remote MCP listening on http://127.0.0.1:{args.port}/mcp",
            file=sys.stderr,
            flush=True,
        )
        print(
            "Native CLI with terminal adapter", args.adapter or "off", file=sys.stderr, flush=True
        )
        print("Projects", ", ".join(roots), file=sys.stderr, flush=True)
        uvicorn.run(
            authenticated(server.streamable_http_app(), key),
            host="127.0.0.1",
            port=args.port,
            proxy_headers=False,
            access_log=False,
            log_level="warning",
            ws="none",
            limit_concurrency=20,
        )
    except (OSError, ValueError) as exc:
        parser.exit(1, f"agent-remote: {exc}\n")
    finally:
        if backend is not None:
            backend.direct.close()


if __name__ == "__main__":
    main()
