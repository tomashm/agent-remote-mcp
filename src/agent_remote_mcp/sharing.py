"""Explicit Cloudflare sharing and address selection for direct VPN clients."""

import asyncio
import json
import os
import re
import socket
import stat
import sys
from contextlib import suppress
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from ipaddress import ip_address, ip_network
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING
from urllib.parse import urlencode
from uuid import UUID

from . import SERVER_NAME
from .branding import ICON_PATHS, public_urls
from .http import ACCESS_HEADER, CHALLENGE, Access, oauth_challenge, validate_hostname
from .local import run

if TYPE_CHECKING:
    import uvicorn

PRIVATE = tuple(
    ip_network(cidr)
    for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
)
QUICK_URL = re.compile(rb"https://([a-z0-9-]{1,63}\.trycloudflare\.com)(?=[\s/|\"']|$)")
CLOUDFLARED_CONFIG = Path(__file__).with_name("cloudflared.yml")


@dataclass(frozen=True)
class NamedTunnel:
    hostname: str
    credentials: Path


def cloudflare_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("TUNNEL_")}


def vpn_address(value: str) -> str:
    """Bind a single private address. Never guess which route is the VPN."""
    if value == "tailscale":
        value = run("tailscale", "ip", "-4").strip()
    try:
        address = ip_address(value)
    except ValueError:
        raise ValueError("Use --vpn tailscale or specify this computer's VPN IP address.") from None
    if "%" in value or not any(address in network for network in PRIVATE):
        raise ValueError("The VPN address must be a private IPv4, CGNAT or IPv6 ULA address.")
    return str(address)


def authority(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def probe(conn: HTTPConnection, access: Access) -> str | None:
    """Check for this server's authentication challenge without sending a credential."""
    try:
        conn.request("GET", "/mcp")
        response = conn.getresponse()
        if 200 <= response.status < 300:
            raise ValueError("Refusing to share a service that accepts anonymous requests.")
        if response.status != 401 or response.getheader(ACCESS_HEADER) != access.value:
            return None
        challenge = response.getheader("WWW-Authenticate") or ""
        if challenge == CHALLENGE:
            return ""
        match = re.search(r'resource_metadata="https://([a-z0-9.-]+)/', challenge)
        if match and challenge == oauth_challenge(match[1], access):
            validate_hostname(match[1])
            return match[1]
        return None
    finally:
        conn.close()


def requires_key(conn: HTTPConnection, access: Access) -> bool:
    hostname = probe(conn, access)
    return hostname is not None and (
        not hostname or not isinstance(conn, HTTPSConnection) or hostname == conn.host
    )


def check_local(port: int, access: Access = Access.READ) -> str:
    if access is Access.LOCAL:
        raise ValueError("Local keys cannot be used for sharing.")
    try:
        hostname = probe(HTTPConnection("127.0.0.1", port, timeout=3), access)
        if hostname is None:
            raise ValueError(
                f"Refusing to expose this port. Start agent-remote serve --{access.value} "
                "and use the same access mode for share."
            )
        return hostname
    except (OSError, HTTPException):
        raise ValueError(
            f"No local MCP server on port {port}. Start agent-remote serve --{access.value} first."
        ) from None


def claude_setup_url(host: str) -> str:
    """Match `claude mcp add --web`. Claude collects the API key separately."""
    query = urlencode(
        {
            "modal": "add-custom-connector",
            "connectorName": SERVER_NAME,
            "connectorUrl": f"https://{host}/mcp",
        }
    )
    return f"https://claude.ai/customize/connectors?{query}"


async def verify_public(host: str, access: Access) -> None:
    def check() -> bool:
        return requires_key(HTTPSConnection(host, timeout=4), access)

    for _ in range(24):
        await asyncio.sleep(5)
        with suppress(OSError, HTTPException):
            if await asyncio.to_thread(check):
                print(
                    "Ready. The public URL returned the MCP authentication challenge.\n"
                    f"Add to Claude ({SERVER_NAME})\n{claude_setup_url(host)}",
                    flush=True,
                )
                return
    raise ValueError("Could not verify public authentication. Check DNS and the tunnel connection.")


def private_file(path: Path) -> Path:
    path = path.expanduser().absolute()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Use a private Cloudflare credentials file owned by you (mode 600).")
    return path


def cloudflare_command(port: int, token_file: Path | None) -> list[str]:
    args = ["cloudflared", "tunnel", "--config", str(CLOUDFLARED_CONFIG)]
    if token_file is not None:
        # A remotely managed tunnel gets its origin and Host header from Cloudflare.
        return [*args, "run", "--token-file", str(private_file(token_file))]
    target = authority("127.0.0.1", port)
    return [*args, "--url", f"http://{target}", "--http-host-header", target]


def tunnel_ready(port: int) -> bool:
    conn = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/ready")
        return conn.getresponse().status == 200
    except (OSError, HTTPException):
        return False
    finally:
        conn.close()


def tunnel_id(path: Path) -> UUID:
    path = private_file(path)
    try:
        return UUID(str(json.loads(path.read_bytes())["TunnelID"]))
    except (KeyError, TypeError, ValueError):
        raise ValueError("Expected a Cloudflare tunnel credentials JSON file.") from None


async def share_named(
    port: int, access: Access, credentials: Path, hostname: str, *, watch_origin: bool = True
) -> None:
    """Expose only MCP and the configured OAuth origin's public paths."""
    validate_hostname(hostname)
    path = credentials.expanduser().absolute()
    identifier = tunnel_id(path)
    target = authority("127.0.0.1", port)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        metrics = sock.getsockname()[1]
    oauth_host = await asyncio.to_thread(check_local, port, access)
    route = "^/mcp$"
    if oauth_host:
        if oauth_host != hostname:
            raise ValueError("OAuth hostname must match the tunnel hostname.")
        icons = "|".join(re.escape(path[1:]) for path in ICON_PATHS)
        route = (
            rf"^/(mcp|{icons}|authorize|login|register|token|revoke|"
            r"\.well-known/oauth-(authorization-server|protected-resource(/mcp)?))$"
        )
    config = {
        "tunnel": str(identifier),
        "credentials-file": str(path),
        "metrics": authority("127.0.0.1", metrics),
        "no-autoupdate": True,
        "ingress": [
            {
                "hostname": hostname,
                "path": route,
                "service": f"http://{target}",
                "originRequest": {"httpHostHeader": target},
            },
            {"service": "http_status:404"},
        ],
    }
    with NamedTemporaryFile(mode="w", suffix=".yml") as file:
        json.dump(config, file)
        file.flush()
        command = ["cloudflared", "tunnel", "--config", file.name, "run"]
        await run_tunnel(
            port,
            access,
            command,
            named=True,
            watch_origin=watch_origin,
            metrics=metrics,
            hostname=hostname,
        )


async def relay_status(
    output: asyncio.StreamReader,
    named: bool,
    access: Access,
    host: str | None = None,
    *,
    with_icon: bool = False,
) -> None:
    """Show the connector address without forwarding potentially private tunnel logs."""

    def announce(hostname: str) -> None:
        print(
            public_urls(hostname) if with_icon else f"Public MCP URL https://{hostname}/mcp",
            flush=True,
        )

    if host:
        announce(host)
    async for line in output:
        if not named and host is None and (match := QUICK_URL.search(line)):
            host = match[1].decode()
            announce(host)
            print("Waiting for Cloudflare and public DNS. This can take a few minutes.", flush=True)
        if b"Registered tunnel connection" in line:
            if named and not host:
                print(
                    "Cloudflare connected. Append /mcp to your configured HTTPS hostname.\n"
                    "To add to Claude, replace YOUR-HOSTNAME and run this with Claude Code installed.\n"
                    f'claude mcp add --web "{SERVER_NAME}" https://YOUR-HOSTNAME/mcp',
                    flush=True,
                )
                break
            if host:
                break
    try:
        async with asyncio.TaskGroup() as tasks:
            probe = tasks.create_task(verify_public(host, access)) if host else None
            # Drain output until the tunnel closes, including long configuration messages.
            while await output.read(8192):
                pass
            if probe:
                probe.cancel()
    except* ValueError as errors:
        raise ValueError(str(errors.exceptions[0])) from None


async def share(
    port: int,
    token_file: Path | None = None,
    access: Access = Access.READ,
    *,
    watch_origin: bool = True,
) -> None:
    await run_tunnel(
        port,
        access,
        cloudflare_command(port, token_file),
        named=token_file is not None,
        watch_origin=watch_origin,
    )


async def run_tunnel(
    port: int,
    access: Access,
    command: list[str],
    *,
    named: bool,
    watch_origin: bool,
    metrics: int | None = None,
    hostname: str | None = None,
) -> None:
    issuer = await asyncio.to_thread(check_local, port, access)
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            env=cloudflare_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            # Keep standalone shares in the supervisor's process group for cleanup.
            start_new_session=not watch_origin,
        )
    except FileNotFoundError:
        raise ValueError("Install cloudflared to use Cloudflare Tunnel.") from None

    assert process.stdout is not None
    logs = asyncio.create_task(
        relay_status(
            process.stdout,
            named,
            access,
            hostname,
            with_icon=bool(issuer) or (not named and not watch_origin),
        )
    )
    try:
        print(
            "Starting a public Cloudflare Tunnel. Stop sharing with Ctrl-C.",
            file=sys.stderr,
            flush=True,
        )
        failures = 0
        while (watch_origin or metrics is not None) and not logs.done():
            done, _ = await asyncio.wait([logs], timeout=3)
            if not done:
                # A separate share command must not keep publishing a recycled port.
                if watch_origin:
                    await asyncio.to_thread(check_local, port, access)
                if metrics is not None:
                    failures = 0 if await asyncio.to_thread(tunnel_ready, metrics) else failures + 1
                    if failures >= 20:
                        raise ValueError("Tunnel offline for 20 checks. Restart the tunnel.")
        await logs
        code = await process.wait()
        if code:
            raise ValueError(
                f"cloudflared stopped (exit {code}). Check the network and tunnel configuration."
            )
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=3)
            except TimeoutError:
                process.kill()
                await process.wait()
        await logs


async def serve_online(
    server: "uvicorn.Server",
    port: int,
    token_file: Path | None,
    access: Access,
    *,
    named: NamedTunnel | None = None,
) -> None:
    async def tunnel() -> None:
        # A port already held by another process must never be shared on a failed startup.
        while not server.started:
            await asyncio.sleep(0.05)
        try:
            if named:
                await share_named(
                    port, access, named.credentials, named.hostname, watch_origin=False
                )
            else:
                await share(port, token_file, access, watch_origin=False)
        finally:
            server.should_exit = True

    task = asyncio.create_task(tunnel())
    try:
        await server.serve()
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
