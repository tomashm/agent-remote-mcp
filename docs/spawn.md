# Flags for spawned agents

By default the server adds no extra arguments. To set per-agent flags, create `~/.config/agent-remote-mcp/spawn.toml` with permissions `600`. Restart `serve` or `stdio` after editing it. Read-only servers ignore this file.

```toml
[claude]
extra_args = ["--model", "sonnet"]
skip_permissions = false

[codex]
extra_args = ["--sandbox", "workspace-write"]

[agy]
extra_args = ["--effort", "medium"]
```

Each array item is one literal argument. Leave prompt input, output format, working directory and resume IDs to the server. Flags apply to interactive launches and background turns, including resumed background turns. Existing terminals keep their own settings. MCP clients cannot supply or override these flags.

Keep secrets out of arguments. The initial task for an interactive cmux session can be visible to local process monitors.

## Delivery fallbacks

The server instructs control clients to try ordinary delivery first, then safe input through the selected terminal adapter if available. No tmux installation is required. If the user is away and the session is still stuck, an authorized assistant can use a helper with computer use. For browser work the default preference is Claude with Chrome integration when available. The assistant must preserve drafts, approvals and local authentication.

Create `~/.config/agent-remote-mcp/helpers.toml` with permissions `600` and restart the server to change these defaults.

```toml
computer_use = true
prefer_claude_chrome = true
guide_agents = false
```

With your authorization, `ask_helper(session_id, helper_session_id)` sends a diagnostic request to another idle agent in the same project. Verify that the helper has screen access first. For an ordinary numbered menu, supply the exact `question` and your chosen label as `choice` from `what_needs_me`. The server rechecks the menu and instructs the helper to verify it again before acting. A receipt tracks the request to the helper. Check the original session to confirm the result.

Set `computer_use = false` to remove the tool and its guidance, or `prefer_claude_chrome = false` to leave the browser choice open. These settings grant no permissions, install no browser integration and start no agents automatically.

Set `guide_agents = true` to append [decision inbox](decisions.md) instructions to new tasks started by a loopback HTTP server. Install `agent-remote` on the agents' path. The hint includes the correct port and access mode without credentials. Existing sessions, stdio and VPN listeners can use the [agent instruction template](decisions.md#agent-instructions).

## One-shot helpers

For a single task, set `one_shot=true` in `spawn_agent`. The server runs one native CLI turn, even when cmux or Herdr is selected. It opens no terminal and the process exits after producing the report. Check that the task's integrations work in background mode. Use an interactive session if the helper needs a terminal.

Use `wait_for_session` or `read_session` with the launch ID for the final report. A finished one-shot agent cannot receive more messages. Its report is available for 60 minutes or until the server stops. To change this, set `one_shot_minutes` in the private `helpers.toml`. Optionally set `idle_minutes` to expire other finished background sessions too. Both accept 1 to 10080 minutes. Ordinary sessions have no expiry by default.

The server drops expired handles from memory on the next access. It never closes interactive tabs, deletes CLI transcripts or interrupts work based on age.

## Permission checks

Use `skip_permissions = true` only in an isolated environment. Every control client can start agents with these permissions. [Claude Code](https://code.claude.com/docs/en/cli-reference) and [agy](https://antigravity.google/docs/cli/headless/) receive `--dangerously-skip-permissions`. [Codex](https://developers.openai.com/codex/cli/reference/) receives `--dangerously-bypass-approvals-and-sandbox`, which also disables sandboxing. Remove any conflicting `--sandbox` setting first.

## MCP approval prompts

By default, `send_message`, `spawn_agent`, `interrupt_session`, `answer_decision`, `follow_up` and `ask_helper` advertise `destructiveHint: true`. The server sets this hint to `false` only when all three agent types skip permission checks through `skip_permissions = true` or the equivalent flags above, including `--yolo` for Codex.

This affects every control client, including actions on existing sessions. These tools can still change files, incur costs or stop work. They keep `readOnlyHint: false`. After restarting, refresh the client's tools. The client decides when to ask for approval.

[Projects and adapters](adapters.md) · [Access and privacy](oauth.md#access-and-privacy)
