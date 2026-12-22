# Optional session hooks

A standalone Codex or agy terminal can report its last observed state even when no terminal adapter is running. Reports are read-only. Sessions started by Agent Remote MCP work without hooks.

Merge the relevant entries into your existing configuration. Use the absolute path from `command -v agent-remote` if the agent has a limited `PATH`. Review the hooks with `/hooks` in each CLI.

## Codex

Use [Codex hooks](https://developers.openai.com/codex/hooks/) in `~/.codex/hooks.json` or in a trusted project's `.codex/hooks.json`. Review and trust the commands in Codex.

```json
{
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "agent-remote hook codex"}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "agent-remote hook codex"}]}],
    "PermissionRequest": [{"hooks": [{"type": "command", "command": "agent-remote hook codex"}]}],
    "Stop": [{"hooks": [{"type": "command", "command": "agent-remote hook codex"}]}],
    "Interrupt": [{"hooks": [{"type": "command", "command": "agent-remote hook codex"}]}],
    "SessionEnd": [{"hooks": [{"type": "command", "command": "agent-remote hook codex"}]}]
  }
}
```

## agy

Use [Antigravity CLI hooks](https://antigravity.google/docs/hooks/?tab=cli) in `~/.gemini/config/hooks.json` or a project's `.agents/hooks.json`. Each report must identify one workspace.

```json
{
  "agent-remote": {
    "SessionStart": [{"type": "command", "command": "agent-remote hook agy"}],
    "PreInvocation": [{"type": "command", "command": "agent-remote hook agy"}],
    "Stop": [{"type": "command", "command": "agent-remote hook agy"}]
  }
}
```

## What gets recorded

The hook reads one event on stdin and returns no instructions or approval decisions. It stores the agent and conversation ID in the filename and the working directory, event name and transcript path in a private file under `~/.cache/agent-remote-mcp`. It discards prompt and tool payloads.

Select the project explicitly with `--project`. Reports are labeled `(last hook)`. They can outlive a closed terminal. The server ignores reports older than 24 hours and removes a Codex report on `SessionEnd`. A live session with the same ID takes priority. The hook never adds a project to `--live` or grants permission to send a message.

[Projects and adapters](adapters.md) · [Quick start](../README.md)
