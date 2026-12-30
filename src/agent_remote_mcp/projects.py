"""Validate the local project roots used for agent discovery and launches."""

from pathlib import Path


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


def checkout(root: Path, cwd: Path) -> bool:
    """Require both directions of the Git link. Never run project code or expand roots."""
    try:
        if not cwd.is_absolute() or cwd.resolve(strict=True) != cwd:
            return False
        owner = next((p for p in (cwd, *cwd.parents) if p == root or (p / ".git").exists()), None)
        if owner == root:
            return True
        if not owner:
            return False
        link = owner / ".git"
        if not link.is_file() or link.is_symlink() or link.stat().st_size > 4096:
            return False
        prefix, _, target = link.read_text().strip().partition(": ")
        admin = (owner / target).resolve(strict=True)
        if prefix != "gitdir" or admin.parent != root / ".git/worktrees":
            return False
        back = admin / "gitdir"
        common = admin / "commondir"
        if any(
            p.is_symlink() or not p.is_file() or p.stat().st_size > 4096 for p in (back, common)
        ):
            return False
        return (admin / back.read_text().strip()).resolve(strict=True) == link and (
            admin / common.read_text().strip()
        ).resolve(strict=True) == root / ".git"
    except (OSError, ValueError, StopIteration):
        return False


def repository(root: Path) -> Path:
    """Use a linked checkout's main directory for placement only."""
    link = root / ".git"
    try:
        if link.is_file() and not link.is_symlink() and link.stat().st_size <= 4096:
            prefix, _, path = link.read_text().strip().partition(": ")
            if prefix == "gitdir":
                admin = (root / path).resolve(strict=True)
                base = admin.parent.parent.parent
                if checkout(base, root):
                    return base
    except (OSError, ValueError):
        pass
    return root
