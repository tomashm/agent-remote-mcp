"""Run Ringback from a terminal in cmux."""

import argparse
import os
import shutil
import sys
from collections import Counter
from http.client import HTTPConnection
from pathlib import Path

import uvicorn

from .http import authenticated, load_key
from .projects import projects
from .server import build_server
from .sessions import AGENTS, active_rows, sessions

DEFAULT_PORT = 8377


def live_projects() -> list[Path]:
    base = (Path.home() / "projects").resolve()
    paths = set()
    for row in active_rows():
        if row.get("agent") not in AGENTS or not row.get("cwd"):
            continue
        cwd = Path(row["cwd"]).expanduser().resolve()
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
            or response.getheader("WWW-Authenticate") != 'Bearer realm="Ringback"'
        ):
            raise ValueError("Refusing to expose a port without Ringback authentication.")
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
    parser = argparse.ArgumentParser(prog="ringback", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("key", help="Print the private HTTP API key for the connector")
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
            "--project",
            type=Path,
            action="append",
            default=[],
            help="Allow a project directory. Repeat for more projects. Default is cwd.",
        )
        command.add_argument(
            "--live",
            action="store_true",
            help="Include projects with live sessions under ~/projects at startup",
        )
        if name != "doctor":
            command.add_argument("--read-only", action="store_true", help="Omit all control tools")
        if name == "serve":
            command.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    if hasattr(args, "port") and not 1 <= args.port <= 65535:
        parser.error("Specify a port between 1 and 65535.")

    try:
        if args.command == "key":
            print(load_key(), end="\n" if sys.stdout.isatty() else "")
            return
        if args.command == "share":
            share(args.port)
            return
        paths = args.project + (live_projects() if args.live else [])
        if args.live and not paths:
            parser.error("No live projects under ~/projects. Specify --project.")
        roots = projects(paths or [Path.cwd()])
        if args.command == "doctor":
            missing = []
            for tool in ("cmux", "agent-msg", "git", "claude", "codex", "agy"):
                path = shutil.which(tool)
                print(tool, path or "missing")
                if not path:
                    missing.append(tool)
            print("Projects", ", ".join(roots))
            print("Live sessions", dict(Counter(s.agent for s in sessions(roots))))
            if missing:
                raise SystemExit(1)
            return
        server = build_server(roots, read_only=args.read_only)
        if args.command == "stdio":
            server.run(transport="stdio")
            return
        key = load_key()
        print(
            f"Ringback listening on http://127.0.0.1:{args.port}/mcp", file=sys.stderr, flush=True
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
        parser.exit(1, f"ringback: {exc}\n")


if __name__ == "__main__":
    main()
