"""One-time provisioning of a locally managed Cloudflare Tunnel."""

import fcntl
import os
import stat
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from .branding import public_urls
from .http import validate_hostname
from .sharing import CLOUDFLARED_CONFIG, NamedTunnel, cloudflare_env, private_file, tunnel_id


def directory() -> Path:
    return Path.home() / ".config/agent-remote-mcp/cloudflare"


def check_directory(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"Expected a private directory owned by you at {path} (mode 700).")


def check_subdomain(hostname: str) -> None:
    validate_hostname(hostname)
    if hostname.count(".") < 2 or hostname.rsplit(".", 1)[1].isdigit():
        raise ValueError("Use a dedicated subdomain, e.g. mcp.example.com.")


def saved_tunnel() -> NamedTunnel | None:
    folder = directory()
    try:
        check_directory(folder)
    except FileNotFoundError:
        return None
    try:
        hostname = private_file(folder / "hostname").read_text().strip()
        check_subdomain(hostname)
    except FileNotFoundError:
        raise ValueError("Incomplete Cloudflare setup. Run agent-remote setup to finish.") from None
    credentials = folder / "credentials.json"
    try:
        tunnel_id(credentials)
    except FileNotFoundError:
        raise ValueError(
            f"Restore the missing tunnel credentials from backup at {credentials}."
        ) from None
    return NamedTunnel(hostname, credentials)


def provision(hostname: str, credentials: Path, origin_cert: Path | None) -> None:
    # Keep the account-wide login separate from other tunnels. Only the tunnel secret persists.
    with TemporaryDirectory(dir=credentials.parent) as home:
        env = cloudflare_env()
        env["HOME"] = home
        command = ["cloudflared", "tunnel", "--config", str(CLOUDFLARED_CONFIG)]

        def run(*args: str, error: str, login: bool = False) -> str:
            try:
                result = subprocess.run(
                    [*command, *args],
                    check=False,
                    env=env,
                    cwd=home,
                    stdin=subprocess.DEVNULL,
                    stdout=None if login else subprocess.PIPE,
                    stderr=None if login else subprocess.STDOUT,
                    timeout=300 if login else 60,
                    umask=0o077,
                )
            except FileNotFoundError:
                raise ValueError(
                    "Install cloudflared, then run agent-remote setup again."
                ) from None
            except subprocess.TimeoutExpired:
                raise ValueError("Cloudflare timed out. Run agent-remote setup again.") from None
            if result.returncode:
                raise ValueError(error)
            return (result.stdout or b"").decode(errors="replace")

        if origin_cert is None:
            print(
                f"In the browser, authorize cloudflared for the domain containing {hostname}.",
                flush=True,
            )
            run("login", login=True, error="Cloudflare login failed. Run agent-remote setup again.")
            origin_cert = Path(home) / ".cloudflared/cert.pem"
            if not origin_cert.is_file():
                raise ValueError(
                    "Cloudflare did not save a certificate. Retry or pass --origin-cert FILE."
                )
        command.extend(["--origincert", str(private_file(origin_cert))])
        if not credentials.exists(follow_symlinks=False):
            print("Creating a dedicated Cloudflare Tunnel.", flush=True)
            run(
                "create",
                "--credentials-file",
                str(credentials),
                f"agent-remote-{uuid4().hex[:12]}",
                error="Cannot create the tunnel. Check Cloudflare Tunnel permissions and retry.",
            )
            if not credentials.is_file():
                raise ValueError(
                    "Cloudflare did not save tunnel credentials. Check cloudflared and retry."
                )
        identifier = tunnel_id(credentials)
        print(f"Linking {hostname} to the tunnel.", flush=True)
        output = run(
            "route",
            "dns",
            str(identifier),
            hostname,
            error=f"Cannot route {hostname}. Check the selected domain and DNS permissions or choose an unused hostname. Existing records are never overwritten.",
        )
        if hostname not in output.split():
            raise ValueError(
                f"Cloudflare did not confirm {hostname}. Check the DNS record and selected domain before retrying."
            )


def setup(hostname: str | None, origin_cert: Path | None, repair: bool) -> None:
    folder = directory()
    if hostname is None:
        if (folder / "hostname").exists():
            check_directory(folder)
            hostname = private_file(folder / "hostname").read_text().strip()
        else:
            try:
                hostname = input(
                    "Unused hostname on your Cloudflare domain (e.g. mcp.example.com): "
                )
            except EOFError:
                raise ValueError(
                    "Supply a hostname, e.g. agent-remote setup mcp.example.com."
                ) from None
    hostname = hostname.strip().lower()
    check_subdomain(hostname)
    if origin_cert is not None:
        origin_cert = private_file(origin_cert)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(folder)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another agent-remote setup is running.") from None
        saved = saved_tunnel() if (folder / "hostname").exists() else None
        if not saved or saved.hostname != hostname or repair:
            provision(hostname, folder / "credentials.json", origin_cert)
            with NamedTemporaryFile("w", dir=folder, delete_on_close=False) as temp:
                temp.write(hostname + "\n")
                temp.close()
                os.replace(temp.name, folder / "hostname")
    finally:
        os.close(fd)
    print("Saved Cloudflare settings.")
    print(public_urls(hostname))
    print("Start it from your project with agent-remote serve --online")
