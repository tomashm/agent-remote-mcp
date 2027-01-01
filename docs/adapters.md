# Projects and terminal adapters

Run the server from a project you trust. For remote access, use the [fixed URL setup](../README.md#quick-start-with-a-fixed-url) first.

## Select projects

- `--project /path/to/repo` selects a directory. Repeat for more projects. Names must be unique. The default is the current directory.
- `--live` adds projects with active sessions under `~/projects` at startup. The server uses the nearest Git root or the exact directory outside Git. Hook reports alone never add a project.
- `--read-only` exposes four inspection tools. This is the default for `--online` and `--vpn`. Session replies and terminal output can still contain secrets.
- `--allow-control` enables sending, interrupting and launching agents over HTTP with a separate key. Keep the project list small.

## Choose an adapter

| Option | Available sessions |
| --- | --- |
| Native (default) | Background turns, active Claude Code sessions, loaded local Codex threads and optional hook reports. |
| `--adapter cmux` | Native support plus [cmux](https://cmux.com/) terminals. |
| `--adapter herdr` | Native support plus [Herdr](https://herdr.dev/) agent panes. Start inside Herdr. |

Use one adapter at a time. Native support stays on. You can use the same project and adapter flags with `doctor` and `stdio`.

## Launch agents

This example [enables control](oauth.md#enable-control) in cmux for the current project.

```sh
agent-remote serve --online --allow-control --adapter cmux
```

`spawn_agent` opens an unfocused cmux workspace or a background Herdr tab in the selected project. It waits for the agent to register on that terminal and returns the same ID as `list_sessions`. Use it to send a follow-up during a turn, read the screen, wait for replies or request a notification. Interactive sessions stay in the terminal when the server restarts.

The server uses background turns in native mode or when it cannot reach the selected adapter before launch. It keeps the last five replies in memory and uses the conversation ID for follow-ups between turns. Background handles last until the server stops.

| Agent | Background turns | Interactive sessions |
| --- | --- | --- |
| Claude Code | `claude -p` and `--resume` | [`claude agents --json`](https://code.claude.com/docs/en/agent-view) supplies status. Visible replies come from local transcripts. Use a terminal adapter to send or interrupt. |
| Codex | `codex exec --json` and `exec resume` | The [local app server](https://developers.openai.com/codex/app-server/) supplies loaded threads, replies and interrupts. Messages go through `codex queue`. Standalone terminals can report state through hooks or use an adapter. |
| agy | Native JSON streams and `--conversation` | Optional hooks report state and transcript paths. A terminal adapter can send or interrupt. |

Agent Remote MCP checks the live target before sending. Once it requests a terminal, it never resubmits the task automatically. Check `startup` for `workspace_created`, `agent_started` or `registered`. If `launch_id` is null, check `list_sessions` for the new workspace. A missing ID can mean that a hook is still starting.

`waiting_for` identifies recognizable prompts such as workspace trust or sign-in without returning the screen. Check `task_status` before continuing. When it is `not_submitted`, the new agent still needs its task after setup. If it is `unconfirmed`, check for activity before sending anything. [Troubleshoot missing sessions](troubleshooting.md#sessions-or-tools-are-missing).

## Window placement

The server lets the terminal choose display names. It routes by IDs and leaves existing sessions in place. cmux creates a workspace in an existing window. Herdr uses a tab in an existing workspace, or creates a workspace when none is available. Neither operation asks for focus.

The launch receipt includes `placement_id` and `placement_reason`. The server checks these rules in order.

1. `parent` uses the exact `parent_session_id` from `list_sessions`, when supplied. Otherwise `mission` follows the first live, registered member of the same mission.
2. `project` uses the window with the most sessions in this repository, including verified Git worktrees.
3. `related` counts nested projects and project groups listed in the local configuration.
4. `last_active` uses the active window or workspace. Ties go here. With no clear selection, `default` leaves placement to the adapter. Native turns report `background`.

To override placement, create `~/.config/agent-remote-mcp/placement.toml` with mode `600`. The server reads it at each interactive launch. Use `mode = "default"` to skip context matching. A live ID configured for a project takes priority. Use a cmux window UUID from `cmux list-windows --json --id-format uuids` or a Herdr workspace ID from `herdr workspace list`. Stale IDs are ignored.

```toml
mode = "context"
related = [["client", "service"]]

[herdr]
client = "w2"
```

For cmux, use a `[cmux]` table with the same project keys and window UUIDs as values. Placement does not grant access to other projects or worktrees.

## cmux

You can run `--adapter cmux` from a regular terminal or a launchd job. The server checks common CLI install locations and lets cmux discover its socket, respecting `CMUX_SOCKET_PATH` and your socket access settings. Run `agent-remote doctor --adapter cmux` in the same environment to check connectivity.

cmux queues the message once in the recipient's inbox. It can use `agent-msg` for Claude. The server checks the receipt against both surfaces and the message ID. If an idle foreground agent has not picked up the message, the server can paste a short wake-up. Before pressing Enter it rechecks the agent, prompt and queue. A draft, a dialog or an incomplete paste stops the wake-up. Delivery depends on [the receiving agent's hooks](hooks.md).

For Claude Code, the adapter can wake an idle agent even when cmux omits the tty. It verifies the foreground process and its unique surface and workspace. A faint suggestion counts as empty only when the terminal grid shows the cursor at the beginning of an otherwise empty field. The adapter never forces a paste into Claude.

When an agent changes directories, its verified launch project still owns the session. If only the native session can be confirmed, the server keeps it visible without terminal controls. It skips conflicting reports when it cannot verify the launch. The server logs the reason for failed checks, wake-ups, deliveries and screen reads with a short session ID. It omits message text, drafts and screen contents.

In a server-created workspace without a tty report, the adapter matches the top-level process from `cmux top` to its open Codex log using `lsof`. It checks foreground ownership and ignores helper logs. An embedded Codex terminal can receive inbox messages without a shared app server. Immediate steering still requires a loaded app-server thread.

For Codex, the adapter checks the cursor and faint placeholder on the active terminal grid, even with Command Center open. It overrides a false draft warning only after a fresh check of the same agent, foreground process and empty field. An ordinary draft containing the placeholder words stays protected. If the agent picks up a message during paste or Enter leaves the pasted line behind, the adapter clears only its exact, unchanged text in the verified field. It leaves ambiguous or edited input alone. This applies to MCP deliveries. The standalone cmux CLI keeps its own draft check.

If cmux loses track of a restored agent, the server checks the foreground process before allowing screen reads and inbox messages. The agent may read a queued message on its next turn. Slash commands, wake-up keystrokes and terminal interrupts require live cmux tracking.

Sending [`/rename Demo`](tools.md#slash-commands) through MCP also renames the cmux tab. The server renames the workspace only if it created that workspace and the target is its only tab. It remembers workspace IDs in `~/.cache/agent-remote-mcp/cmux-workspaces/` across restarts.

Outside cmux, the first message to a cmux session opens an unfocused workspace for replies. The server saves only its workspace and surface IDs in `~/.cache/agent-remote-mcp/cmux-inbox` with permissions `600`. Reading or waiting never opens a workspace.

## Herdr

Herdr requires a temporary alias for `agent start`. The server checks the new pane and terminal IDs and clears its own alias if unchanged. It addresses `agent prompt` by pane ID. `list_sessions` shows the current agent name, custom tab label or terminal title. On idle agents, it waits for activity after submission. An already working agent can finish an earlier task, so check the reply before assuming pickup. Herdr has no cmux inbox. Use the session ID alone to wait for a reply or request a notification.

[Spawn flags](spawn.md) · [MCP tools](tools.md) · [Troubleshooting](troubleshooting.md)
