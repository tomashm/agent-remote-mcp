# Development

Run the checks from the repository root with [uv](https://docs.astral.sh/uv/getting-started/installation/).

```sh
uv sync --locked
uv run ruff check
uv run ty check
uv run python -m unittest discover -s tests -v
uv build
```

Tests use CLI stand-ins, local sockets and temporary projects. They require no model credentials.

Use synthetic examples in code, tests and documentation. Keep local configuration, credentials and session details outside this public repository.

Inspired by [earlier work on voice control for Claude Code](https://github.com/jantomec).

[Quick start](../README.md)
