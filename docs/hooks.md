# Optional session hooks

A standalone Codex or agy terminal can report its last observed state even when no terminal adapter is running. Ringback uses that report for inspection only. Sessions started by Ringback work without hooks.

Merge the relevant entries into your existing configuration. Use the absolute path from `command -v ringback` if the agent has a limited `PATH`. Review the hooks with `/hooks` in each CLI.

## Codex

Use [Codex hooks](https://developers.openai.com/codex/hooks/) in `~/.codex/hooks.json` or in a trusted project's `.codex/hooks.json`. Review and trust the commands in Codex.

```json
{
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "ringback hook codex"}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "ringback hook codex"}]}],
    "PermissionRequest": [{"hooks": [{"type": "command", "command": "ringback hook codex"}]}],
    "Stop": [{"hooks": [{"type": "command", "command": "ringback hook codex"}]}],
    "Interrupt": [{"hooks": [{"type": "command", "command": "ringback hook codex"}]}],
    "SessionEnd": [{"hooks": [{"type": "command", "command": "ringback hook codex"}]}]
  }
}
```

## agy

Use [Antigravity CLI hooks](https://antigravity.google/docs/hooks/?tab=cli) in `~/.gemini/config/hooks.json` or a project's `.agents/hooks.json`. Ringback accepts a single workspace per report.

```json
{
  "ringback": {
    "SessionStart": [{"type": "command", "command": "ringback hook agy"}],
    "PreInvocation": [{"type": "command", "command": "ringback hook agy"}],
    "Stop": [{"type": "command", "command": "ringback hook agy"}]
  }
}
```

## What gets recorded

The hook reads one event on stdin and returns no instructions or approval decisions. Ringback stores the agent and conversation ID in the filename and the working directory, event name and transcript path in a private file under `~/.cache/ringback-mcp`. It discards prompt and tool payloads.

Select the project explicitly with `--project`. Reports are labeled `(last hook)`. They can outlive a closed terminal. Ringback ignores reports older than 24 hours and removes a Codex report on `SessionEnd`. A live session with the same ID takes priority. The hook never adds a project to `--live` or grants permission to send a message.
