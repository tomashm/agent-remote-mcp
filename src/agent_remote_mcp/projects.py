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
