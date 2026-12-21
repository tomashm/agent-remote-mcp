"""Explicit Cloudflare sharing and address selection for direct VPN clients."""

import asyncio
import os
import re
import stat
import sys
from contextlib import suppress
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from . import SERVER_NAME
from .http import ACCESS_HEADER, CHALLENGE, Access
from .local import run

if TYPE_CHECKING:
    import uvicorn

PRIVATE = tuple(
    ip_network(cidr)
    for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
)
QUICK_URL = re.compile(rb"https://([a-z0-9-]{1,63}\.trycloudflare\.com)(?=[\s/|\"']|$)")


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


def requires_key(conn: HTTPConnection, access: Access) -> bool:
    """Check for this server's authentication challenge without sending a credential."""
    try:
        conn.request("GET", "/mcp")
        response = conn.getresponse()
        if 200 <= response.status < 300:
            raise ValueError("Refusing to share a service that accepts anonymous requests.")
        return (
            response.status == 401
            and response.getheader("WWW-Authenticate") == CHALLENGE
            and response.getheader(ACCESS_HEADER) == access.value
        )
    finally:
        conn.close()


def check_local(port: int, access: Access = Access.READ) -> None:
    if access is Access.LOCAL:
        raise ValueError("Local keys cannot be used for sharing.")
    try:
        if not requires_key(HTTPConnection("127.0.0.1", port, timeout=3), access):
            raise ValueError(
                f"Refusing to expose this port. Start agent-remote serve --{access.value} "
                "and use the same access mode for share."
            )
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


def cloudflare_command(port: int, token_file: Path | None) -> list[str]:
    config = Path(__file__).with_name("cloudflared.yml")
    args = ["cloudflared", "tunnel", "--config", str(config)]
    if token_file is not None:
        path = token_file.expanduser()
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Use a private Cloudflare token file owned by you (mode 600).")
        # A remotely managed tunnel gets its origin and Host header from Cloudflare.
        return [*args, "run", "--token-file", str(path.absolute())]
    target = authority("127.0.0.1", port)
    return [*args, "--url", f"http://{target}", "--http-host-header", target]


async def relay_status(output: asyncio.StreamReader, named: bool, access: Access) -> None:
    """Show the connector address without forwarding potentially private tunnel logs."""
    host = None
    async for line in output:
        if not named and host is None and (match := QUICK_URL.search(line)):
            host = match[1].decode()
            print(f"Public MCP URL https://{host}/mcp", flush=True)
            print("Waiting for Cloudflare and public DNS. This can take a few minutes.", flush=True)
        if b"Registered tunnel connection" in line:
            if named:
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
    command = cloudflare_command(port, token_file)
    await asyncio.to_thread(check_local, port, access)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TUNNEL_")}
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise ValueError("Install cloudflared to use Cloudflare Tunnel.") from None

    assert process.stdout is not None
    logs = asyncio.create_task(relay_status(process.stdout, token_file is not None, access))
    try:
        print(
            "Starting a public Cloudflare Tunnel. Stop sharing with Ctrl-C.",
            file=sys.stderr,
            flush=True,
        )
        while watch_origin and not logs.done():
            done, _ = await asyncio.wait([logs], timeout=3)
            if not done:
                # A separate share command must not keep publishing a recycled port.
                await asyncio.to_thread(check_local, port, access)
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
    server: "uvicorn.Server", port: int, token_file: Path | None, access: Access
) -> None:
    async def tunnel() -> None:
        # A port already held by another process must never be shared on a failed startup.
        while not server.started:
            await asyncio.sleep(0.05)
        try:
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
