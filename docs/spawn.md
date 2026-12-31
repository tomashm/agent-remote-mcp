# Flags for spawned agents

## Missions

Each `spawn_agent` call reserves a `start_id` before launch. Omit `mission_id` for a new mission. Supply the returned mission ID to group additional agents in that project. For retry protection, generate a unique 24-character lowercase hexadecimal `request_id` before calling and reuse it only for the same request. A duplicate returns the existing mission reference without starting another agent.

Use `list_missions` to check progress. When `registration` is `confirmed`, use the session ID with the usual tools. During registration the receipt points to the start ID. A failed registration means the server could not establish control. The process may still be running. Inspect the original terminal and never repeat a task just because confirmation is missing. A task can also be marked `not_submitted`.

A provisional `launch_id` remains usable with `read_session`, `wait_for_session` and `send_message` after confirmation. The server checks that the original terminal still owns the session. A timed-out cmux launch can recover when the foreground Codex process holds a matching interactive session log with a turn started during registration. A helper alone cannot confirm the launch.

The server records terminal identities and checks late registrations against the original cmux surface and workspace or Herdr pane and terminal IDs. See [window placement](adapters.md#window-placement) for grouping related sessions. For shared terminals, the cmux journal can identify additional sessions. Native child processes and Herdr panes can report through [hooks](hooks.md) when they inherit the parent session or pane identifier. A linked Git checkout needs matching forward and reverse metadata. Observation-only entries report the last event. They never add project access or terminal controls. Helpers with no verifiable link are invisible. Prefer explicit mission IDs.

Receipts persist in the private decision database. In `~/.config/agent-remote-mcp/missions.toml` (mode `600`), set `registration_seconds` (default 90) and `retention_days` (default 7). Retention also limits retry protection. Restart after changes.

## Deadlines

Only set a deadline when the user asks for one. Pass an absolute time such as `2030-06-01T18:00:00+02:00` in `spawn_agent.deadline` when starting a new mission. The time must be in the future and within the retention period. New helpers started with that mission ID inherit the deadline. You cannot add or change a deadline later. Existing sessions are unaffected.

The control server checks every four seconds. At the deadline it records its claim before requesting one soft interrupt per verified launch. Direct jobs can receive SIGINT on their original child process. Interactive sessions require the original terminal, a working agent and an empty prompt. cmux also requires the original foreground PID. Herdr verifies the pane, terminal and conversation IDs. Shared or uncertain targets are skipped. The server never force-kills or relaunches agents at a deadline.

In `missions.toml`, set `interrupt_grace_seconds` to control how late the server can act after wake or restart (default 60, maximum 600). Set it to zero for reporting only. Keep the control server running. A restart preserves the deadline and claim but cannot restore handles to native child processes.

Use `list_missions` to compare the interruption attempts and follow-up observation with current activity. A request does not prove that work stopped. Check `what_needs_me` for remaining or uncertain work. With `notify_on_failure` or `notify_on_attention` enabled, unresolved work triggers a single summary through the configured notifiers. The receipt records the alert outcome. A crash during dispatch can leave the outcome unknown. The server never repeats an uncertain interrupt or notification.

## Working rules

The optional file `~/.config/agent-remote-mcp/rules.toml` must be owned by you with permissions `600`. All fields are optional. Without the file, the server adds no working rules.

```toml
autonomy = "normal"
rules = "Report which tests ran."

[projects]
example = "Run the offline suite."
```

| `autonomy` | New agents | [Chief answers](coordination.md#delegated-answers) |
| --- | --- | --- |
| `cautious` | Ask before unrequested changes | Leave all questions to the user |
| `normal` | Handle routine, reversible steps | Require an explicit yes option |
| `independent` | Resolve blockers and continue other work while waiting | Also allow direct yes/no questions without options |

Omit `autonomy` to skip preset wording and keep existing delegation settings. Only `chief.md` can delegate an answer. The chief uses the same rules and omits project additions for cross-project advice.

`spawn_agent` reads the file at launch and puts the preset and rules before the task. It skips lines already in the CLI's global instructions. Use one rule per line and project names from `list_projects`. Keep custom rules within 1,000 characters per project. Invalid settings stop the launch. Keep secrets out of prompts, CLI arguments and transcripts.

## Agent flags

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

Each array item is one literal argument. Leave prompt input, output format, working directory and resume IDs to the server. Flags apply to interactive launches and background turns, including resumed background turns. Automatic screen inspections skip these flags. Existing terminals keep their own settings. MCP clients cannot supply or override these flags.

Keep secrets out of arguments. The initial task for an interactive cmux session can be visible to local process monitors.

## Delivery fallbacks

For unknown state or uncertain delivery, the server checks the bound terminal. If the first view fails, it tries the cmux render grid or Herdr ANSI view for diagnostics. These alternate views stay local. A resumed Codex session without lifecycle tracking can receive a fixed inbox nudge only after the server verifies the queued message, foreground process, workspace, surface and empty composer. It never replays the task or answers a menu.

### Automatic screen helpers

If a send remains inconclusive, the server can start a one-shot inspection in the same project. It tries Claude Code, Codex and agy in that order. It skips missing executables and moves on after a launch failure, an unusable answer or a 60-second timeout. The first recognized observation ends the check. Each CLI needs access to the target terminal in background mode.

To change the order, create `~/.config/agent-remote-mcp/helpers.toml` with permissions `600` and restart the server. This example tries Codex first and omits agy.

```toml
computer_use = true
screen_helpers = ["codex", "claude"]
prefer_claude_chrome = true
guide_agents = false
```

Set `screen_helpers = []` to disable automatic inspection. To use existing sessions exclusively, set `screen_helpers` to exact IDs from `list_sessions`, for example `["claude/example", "codex/review"]`. The server checks idle helpers in the same project in order. A queued or uncertain handoff stops the search to avoid duplicate requests. Keep CLI names and session IDs in separate configurations.

Each attempt can consume agent usage. The server limits inspections to one sequence per target every five minutes. It sends the target identity and instructions to inspect only that terminal, excluding the original message. Helpers are instructed to avoid clicks, typing and approvals. Their own permissions and privacy settings apply. Read-only MCP calls never contact a helper.

Use `wait_for_session` with `session_id=recovery.helper_session_id`. Automatic CLI attempts share this ID. Check `helper_attempts` and the final reply or error. The server returns a fixed status description and discards free-form CLI output. An observation cannot confirm delivery.

### Manual help

With your authorization, `ask_helper(session_id, helper_session_id)` sends a diagnostic request to another idle agent in the same project. Verify that the helper has screen access first. For an ordinary numbered menu, supply the exact `question` and your chosen label as `choice` from `what_needs_me`. The server rechecks the menu and instructs the helper to verify it again before acting. A receipt tracks the request to the helper. Check the original session to confirm the result.

Set `computer_use = false` to disable both automatic checks by helpers and `ask_helper`. Set `prefer_claude_chrome = false` to leave the browser choice open. These settings grant no permissions and install no browser integration.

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
