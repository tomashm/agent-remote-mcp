# Optional session hooks

A standalone Codex or agy terminal can report its last observed state even when no terminal adapter is running. Reports are read-only. Sessions started by Agent Remote MCP work without hooks.

Merge the relevant entries into your existing configuration. Use the absolute path from `command -v agent-remote` if the agent has a limited `PATH`. Review the hooks with `/hooks` in each CLI.

## Permission requests

Control servers using cmux read permission events from the local cmux journal. Set `cmux_events = false` in the private `attention.toml` to disable that source. For native terminals or Herdr, use the provider's hooks. For example, configure `agent-remote hook claude` on `PermissionRequest`, `PostToolUse`, `PostToolUseFailure`, `Stop` and `SessionEnd`. Use the corresponding agent name and supported events for other CLIs. A completion of the permission hook alone does not resolve the prompt.

When a completion hook is missing, the server checks the recent local Claude Code transcript for a matching tool result or a later completed turn. Ambiguous calls stay pending until stronger evidence arrives. A finished turn and an ordinary prompt can clear a stale cmux waiting indicator. Controls stay disabled while cmux reports a dialog.

`what_needs_me` and `read_session` show a safe question, action, age and local step. The question is a summary from a fixed list. Review the actual command on the computer. The server cannot grant permission. A manual decision is separate and never approves a permission prompt.

With [attention alerts](notifications.md#attention-alerts) enabled, a confirmed permission event bypasses the two-scan screen check. A private database entry reserves the alert across restarts. A known failure can retry after a minute. An interrupted send stays marked `sending` because delivery is uncertain. Check the device before repeating it. Command success confirms local dispatch only. The log records dispatch, failure, disabled policy or resolution without command arguments.

### Decline a Codex request

This option is off by default. Use an authenticated HTTP server with `--allow-control`, cmux or Herdr, and a private [immediate notification command](notifications.md#immediate-alerts). The command must receive the message only through standard input with `stdin = "{message}"`. Use a destination only you can read. Enable `codex_decline = true` at the top of the private `attention.toml` (mode `600`), restart the server and refresh the connector. Set `decline_permission` to always ask. Leave it disabled if agents can read the notification channel, change the server or control its account.

1. Ask for a briefing. For a recognized Codex dialog, `what_needs_me` returns a `permission_id`. Ask to decline that specific request.
2. The control client calls `decline_permission(session_id, permission_id)`. Check the six-character reference and session in the private notification. Give the eight digits only to the same control client, which repeats the call with `code`. Ignore unexpected requests. Each code permits one attempt within two minutes. Restarting invalidates it.
3. Check `status` and `delivery` separately. The server rechecks the original session, terminal, pending call and displayed question, then sends Escape once. Only after Codex records the matching cancellation does it tell the agent to use a permitted alternative or wait. A draft can leave the follow-up queued. Check the receipt before doing anything else.

Supported dialogs display the complete English command or file edit and explicitly identify Escape as refusal. Grouped calls also require a permission event. Missing transcripts, ambiguous calls, changed prompts and unsupported dialogs require local review. A final screen check and a terminal keypress cannot be atomic. If cancellation is uncertain, the server reports it and never retries automatically.

The control credential identifies a client. The separate notification checks possession of the private channel. This cannot defend against an agent that controls the same operating system account or can read private notifications. Never share notification codes with agents. Keep existing deny rules in place.

### Review a declined command on a phone

This separate macOS policy is off by default. First configure [manual refusal](#decline-a-codex-request) and permission events. Add `codex_handoff_when_locked = true` beside `codex_decline = true` in private `attention.toml`, then restart the HTTP control server. Use a trusted project and Claude Code with [Remote Control](https://code.claude.com/docs/en/remote-control) available on the same account as the Claude app. Enable mobile notifications for decisions.

Once the Mac has been locked for a minute and the request has been waiting at least a minute, the local server can decline without a code. It rechecks the lock, session, permission event, dialog and transcript. After a matching cancellation it tells Codex to wait. A manual confirmation already in progress takes priority. A manual refusal alone never starts a review.

For an exact single-line shell command the same adapter opens a fresh Claude session alongside the source session when possible. Review the command there yourself. The session uses the same directory, manual permissions, Bash only and an explicit ask rule. It ignores general spawn flags. Existing hooks and deny rules still apply. A session hook checks the command and directory and asks once. The server cannot approve. An unavailable adapter, unverified cancellation or uncertain launch never triggers an automatic retry.

The command goes to Claude and can appear in its history. Keep secrets out of commands. The server skips likely credentials, other directories, file edits and commands it cannot recover exactly from original arguments. It uses a private temporary file for the initial handoff. The server's receipts, process arguments and notifications omit the command.

Check `recent_handoffs` in `what_needs_me` for the latest ten attempts within a day. `received` means the Claude hook accepted the command. `submitted` means the exact tool call reached the hook. `review_requested` records a Claude permission event. None confirms phone delivery or execution. If the review is missing or a hook blocked it, check the computer. Remote Control can be unavailable even when Claude starts locally.

### Fewer interruptions

Use stored test results or a local read-only status report for routine checks. Keep temporary output inside the workspace. For repeated requests, identify the operation and give it only the access it needs. An approved test runner can execute changing project code. Keep deployment, credential access and changes outside the workspace under personal review.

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
