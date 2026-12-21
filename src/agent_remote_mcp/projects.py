"""Read the working copies of tracked source files in named projects."""

import os
import stat
from pathlib import Path

from .local import run

MAX_BYTES = 1_048_576
PRIVATE = {
    "id_rsa",
    "id_ed25519",
    "credentials",
    "secrets",
    "secret",
    "keychain",
    "api-key",
    "read-only-key",
    "allow-control-key",
}
KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx", ".keystore", ".token")


def projects(directories: list[Path]) -> dict[str, Path]:
    roots: dict[str, Path] = {}
    for directory in directories:
        path = directory.expanduser().resolve(strict=True)
        if not path.is_dir() or not path.name or path == Path.home():
            raise ValueError(f"Expected a project directory: {directory}")
        if roots.setdefault(path.name, path) != path:
            raise ValueError(f"Two projects have the same name: {path.name}")
    return roots


def get_project(roots: dict[str, Path], project: str) -> Path:
    root = roots.get(project)
    if root is None:
        raise ValueError("Unknown project. Use list_projects first.")
    if not root.is_dir() or root.resolve() != root:
        raise ValueError("The project directory moved. Restart Agent Remote MCP.")
    return root


def public_path(path: str) -> bool:
    parts = path.casefold().split("/")
    return (
        all(p and not p.startswith(".") and p.split(".")[0] not in PRIVATE for p in parts)
        and not path.casefold().endswith(KEY_SUFFIXES)
        and path.isprintable()
    )


def git(root: Path, *args: str, ok: tuple[int, ...] = (0,)) -> str:
    if not (root / ".git").exists():
        raise ValueError("Source tools require a Git project root.")
    return run("git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args, cwd=root, ok=ok)


def files(root: Path) -> list[str]:
    names = git(root, "ls-files", "-z", "--cached", "--deduplicate")
    return [name for name in names.split("\0") if public_path(name)]


def read_text(root: Path, path: str) -> str:
    # The index can contain symlinks. Check every component at open time, even
    # when a directory gets replaced between listing and reading a file.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parts = path.split("/")
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        file = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(file, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                raise ValueError("Not a small regular file.")
            data = stream.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES or b"\0" in data:
                raise ValueError("Not a small text file.")
            return data.decode("utf-8")
    finally:
        os.close(fd)


def excerpt(root: Path, path: str, start: int, lines: int) -> dict:
    if not public_path(path) or path not in files(root):
        raise ValueError("Choose a tracked file from list_files.")
    try:
        source = read_text(root, path).splitlines()
    except (OSError, ValueError):
        raise ValueError("Only regular UTF-8 source files up to 1 MiB can be read.") from None
    end = min(start + lines - 1, len(source))
    if start > len(source) + 1:
        raise ValueError(f"This file has {len(source)} lines.")
    text = "\n".join(source[start - 1 : end])
    return {
        "path": path,
        "start_line": start,
        "total_lines": len(source),
        "text": text[:16000],
        "truncated": end < len(source) or len(text) > 16000,
    }


def search(root: Path, query: str, limit: int) -> dict:
    if not query.strip() or any(c in query for c in "\r\n\0"):
        raise ValueError("Search for a single literal line of text.")
    names = git(
        root, "grep", "--no-textconv", "-I", "-i", "-F", "-l", "-z", "-e", query, "--", ok=(0, 1)
    )
    matches = []
    term = query.casefold()
    for path in names.split("\0"):
        if not public_path(path):
            continue
        try:
            lines = read_text(root, path).splitlines()
        except (OSError, ValueError):
            continue
        for number, line in enumerate(lines, 1):
            column = line.casefold().find(term)
            if column >= 0:
                if len(matches) == limit:
                    return {"matches": matches, "truncated": True}
                left = max(0, column - 100)
                matches.append({"path": path, "line": number, "text": line[left : left + 320]})
    return {"matches": matches, "truncated": False}


def changes(root: Path) -> dict:
    output = git(
        root,
        "status",
        "--porcelain=v1",
        "-z",
        "--branch",
        "--no-renames",
        "--ignore-submodules=all",
    )
    branch, *rows = output.split("\0")
    visible = [row for row in rows if public_path(row[3:].rstrip("/"))]
    return {
        "branch": branch.removeprefix("## "),
        "files": visible[:80],
        "truncated": len(visible) > 80,
    }
