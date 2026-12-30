# Optional session hooks

A standalone Codex or agy terminal can report its last observed state even when no terminal adapter is running. Reports are read-only. Sessions started by Agent Remote MCP work without hooks.

Merge the relevant entries into your existing configuration. Use the absolute path from `command -v agent-remote` if the agent has a limited `PATH`. Review the hooks with `/hooks` in each CLI.

## Permission requests

Control servers using cmux read permission events from the local cmux journal. Set `cmux_events = false` in the private `attention.toml` to disable that source. For native terminals or Herdr, use the provider's hooks. For example, configure `agent-remote hook claude` on `PermissionRequest`, `PostToolUse`, `PostToolUseFailure`, `Stop` and `SessionEnd`. Use the corresponding agent name and supported events for other CLIs. A completion of the permission hook alone does not resolve the prompt.

`what_needs_me` and `read_session` show a safe question, action, age and local step. The question is a summary from a fixed list. Review the actual command on the computer. The server cannot answer these requests. A manual decision is separate and never approves a permission prompt.

With [attention alerts](notifications.md#attention-alerts) enabled, a confirmed permission event bypasses the two-scan screen check. A private database entry reserves the alert across restarts. A known failure can retry after a minute. An interrupted send stays marked `sending` because delivery is uncertain. Check the device before repeating it. Command success confirms local dispatch only. The log records dispatch, failure, disabled policy or resolution without command arguments.

### Optional Claude Remote Control link

For a connected Claude session, copy the session URL from the CLI's Remote Control panel. In private `attention.toml`, add a table named `[remote_control."claude/<local-session-uuid>"]` with `url` set to the exact HTTPS session URL under `claude.ai/code/`. Restart the server. Only a control client can see the link. Setting `native_push = true` in that table delegates permission alerts for that session to Claude. First enable and verify **Push when actions required** in Claude Code. The MCP server cannot check mobile delivery. Remove the mapping when disconnecting. Opening a link never submits an answer.

## Codex

Use [Codex hooks](https://developers.openai.com/codex/hooks/) in `~/.codex/hooks.json` or in a trusted project's `.codex/hooks.json`. Review and trust the commands in Codex.

```json
{
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "agent-remote hook codex"}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "agent-remote hook codex"}]}],
    "PermissionRequest": [{"hooks": [{"type": "command", "command": "agent-remote hook codex"}]}],
    "PostToolUse": [{"hooks": [{"type": "command", "command": "agent-remote hook codex"}]}],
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
